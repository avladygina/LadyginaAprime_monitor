# HW4. Утренняя выручка ПРАЙМ
# Вариант 54: период 30.05.2025–05.06.2025, валюта JPY

import os
import sys
import time
import subprocess
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from pathlib import Path
import json
import resource
import sqlite3


import clickhouse_connect
import requests
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

import logging
from xml.etree import ElementTree as ET

# Загружаем настройки подключений из локального файла .env
load_dotenv(".env")

# Параметры индивидуального варианта
def get_variant_params(variant):
    start_date = date(2025, 4, 7) + timedelta(days=variant - 1)
    end_date = start_date + timedelta(days=6)
    currency = ["USD", "CNY", "JPY"][(variant - 1) % 3]

    return start_date, end_date, currency
# Строка подключения к PostgreSQL
PG_DSN = os.environ["PRIME_DSN"] 

# Подключение к PostgreSQL
def get_pg_engine():
    return create_engine(PG_DSN)


# Подключение к ClickHouse
def get_ch_client():
    return clickhouse_connect.get_client(
        host=os.environ["CH_HOST"],
        port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"],
        password=os.environ["CH_PASSWORD"],
        database=os.environ["CH_DATABASE"],
        secure=os.environ["CH_SECURE"].lower() == "true",
    )

# Получение дневных метрик из PostgreSQL
def get_pg_metrics(engine, start_date, end_date):
    query = text("""
        SELECT
            (paid_at AT TIME ZONE 'UTC')::date AS day,
            COUNT(*) AS attempts,
            COUNT(*) FILTER (WHERE status = 'success') AS successful,
            COALESCE(
                SUM(amount) FILTER (WHERE status = 'success') * 100,
                0
            ) AS revenue_kopecks
        FROM prime.payments
        WHERE paid_at >= :start_date
          AND paid_at < :end_date
        GROUP BY day
        ORDER BY day
    """)

    with engine.connect() as conn:
        rows = conn.execute(query, {
            "start_date": datetime.combine(
                start_date, datetime.min.time(), tzinfo=timezone.utc
            ),
            "end_date": datetime.combine(
                end_date + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone.utc,
            ),
        })

        return {
            row.day: {
                "attempts": row.attempts,
                "successful": row.successful,
                "revenue_kopecks": Decimal(str(row.revenue_kopecks)),
            }
            for row in rows
        }

# Получение дневных метрик из ClickHouse
def get_ch_metrics(client, start_date, end_date):
    query = f"""
        SELECT
            toDate(paid_at) AS day,
            count() AS attempts,
            countIf(status = 'success') AS successful,
            sumIf(amount, status = 'success') * 100 AS revenue_kopecks
        FROM payments
        WHERE paid_at >= toDateTime('{start_date} 00:00:00', 'UTC')
          AND paid_at < toDateTime(
              '{end_date + timedelta(days=1)} 00:00:00', 'UTC'
          )
        GROUP BY day
        ORDER BY day
    """

    rows = client.query(query).result_rows

    return {
        row[0]: {
            "attempts": row[1],
            "successful": row[2],
            "revenue_kopecks": Decimal(str(row[3])),
        }
        for row in rows
    }

# Заполняем дни без платежей нулевыми значениями
def fill_missing_days(metrics, start_date, end_date):
    result = {}

    current_day = start_date

    while current_day <= end_date:
        result[current_day] = metrics.get(current_day, {
            "attempts": 0,
            "successful": 0,
            "revenue_kopecks": Decimal("0"),
        })

        current_day += timedelta(days=1)

    return result

# Сравниваем результаты двух баз данных
def compare_metrics(pg_metrics, ch_metrics, start_date, end_date):

    pg_metrics = fill_missing_days(pg_metrics, start_date, end_date)
    ch_metrics = fill_missing_days(ch_metrics, start_date, end_date)

    for day in pg_metrics:
        for metric in ("attempts", "successful", "revenue_kopecks"):
            if pg_metrics[day][metric] != ch_metrics[day][metric]:
                raise ValueError(
                    f"Расхождение данных за {day}: "
                    f"{metric}, "
                    f"PostgreSQL={pg_metrics[day][metric]}, "
                    f"ClickHouse={ch_metrics[day][metric]}"
                )

    print(
        f"Сверка PostgreSQL и ClickHouse пройдена: "
        f"все {len(pg_metrics)} дней совпадают."
    )

    return pg_metrics

# Настройка журнала ошибок без вывода конфиденциальных данных
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
)

# Кэш курсов: ключ — дата запроса и код валюты
CBR_CACHE = {}

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"

# Локальная база для постоянного хранения курсов ЦБ
CBR_DB_PATH = Path("data/cbr_rates.sqlite3")

def init_cbr_db():
    """Создаёт локальную базу и таблицу курсов ЦБ."""
    CBR_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(CBR_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cbr_rates (
                request_date TEXT NOT NULL,
                currency TEXT NOT NULL,
                rate_date TEXT NOT NULL,
                rate TEXT NOT NULL,
                PRIMARY KEY (request_date, currency)
            )
        """)

def get_saved_cbr_rate(request_date, currency):
    """Возвращает сохранённый курс из SQLite, если он существует."""
    with sqlite3.connect(CBR_DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT rate_date, rate
            FROM cbr_rates
            WHERE request_date = ? AND currency = ?
            """,
            (request_date.isoformat(), currency),
        ).fetchone()

    if row is None:
        return None

    return {
        "request_date": request_date,
        "rate_date": date.fromisoformat(row[0]),
        "rate": Decimal(row[1]),
    }

def save_cbr_rate(result, currency):
    """Сохраняет курс ЦБ в SQLite."""
    with sqlite3.connect(CBR_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO cbr_rates (
                request_date, currency, rate_date, rate
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(request_date, currency)
            DO UPDATE SET
                rate_date = excluded.rate_date,
                rate = excluded.rate
            """,
            (
                result["request_date"].isoformat(),
                currency,
                result["rate_date"].isoformat(),
                str(result["rate"]),
            ),
        )
# Получаем курс валюты с сайта Банка России
def get_cbr_rate(request_date, currency, force_update=False):
    cache_key = (request_date, currency)

    # Сначала проверяем кэш текущего запуска
    if not force_update and cache_key in CBR_CACHE:
        return CBR_CACHE[cache_key]

    # Инициализируем SQLite и проверяем постоянное хранилище
    init_cbr_db()
    saved_rate = None if force_update else get_saved_cbr_rate(
        request_date, currency
    )
    if saved_rate is not None:
        result = (saved_rate, None)
        CBR_CACHE[cache_key] = result
        logging.info(
            "Использован сохранённый курс %s на %s",
            currency,
            request_date,
        )
        return result

    # Если курса нет в базе, обращаемся к ЦБ
    params = {
        "date_req": request_date.strftime("%d/%m/%Y")
    }

    for attempt in range(1, 4):
        try:
            response = requests.get(
                CBR_URL,
                params=params,
                timeout=15,
            )

            response.raise_for_status()
            root = ET.fromstring(response.content)

            rate_date = datetime.strptime(
                root.attrib["Date"], "%d.%m.%Y"
            ).date()

            currency_node = next(
                (
                    node for node in root.findall("Valute")
                    if node.findtext("CharCode") == currency
                ),
                None,
            )

            if currency_node is None:
                raise ValueError(
                    f"Валюта {currency} отсутствует в ответе ЦБ"
                )

            unit_rate = currency_node.findtext("VunitRate")

            if unit_rate:
                rate = Decimal(unit_rate.replace(",", "."))
            else:
                value = Decimal(
                    currency_node.findtext("Value").replace(",", ".")
                )
                nominal = Decimal(
                    currency_node.findtext("Nominal").replace(",", ".")
                )

                if nominal <= 0:
                    raise ValueError("Некорректный номинал валюты")

                rate = value / nominal

            result = {
                "request_date": request_date,
                "rate_date": rate_date,
                "rate": rate,
            }

            # Сохраняем успешно полученный курс в SQLite
            save_cbr_rate(result, currency)

            CBR_CACHE[cache_key] = (result, None)

            logging.info(
                "Получен и сохранён курс %s на %s",
                currency,
                request_date,
            )

            return result, None

        except requests.HTTPError as error:
            status = error.response.status_code

            if status == 403:
                reason = "ЦБ вернул HTTP 403"
                logging.warning(
                    "Не удалось получить курс %s на %s: %s",
                    currency, request_date, reason,
                )
                CBR_CACHE[cache_key] = (None, reason)
                return None, reason

            if status != 429 and status < 500:
                reason = f"Ошибка HTTP {status}"
                logging.warning(
                    "Не удалось получить курс %s на %s: %s",
                    currency, request_date, reason,
                )
                CBR_CACHE[cache_key] = (None, reason)
                return None, reason

            reason = f"Временная ошибка HTTP {status}"

        except (requests.Timeout, requests.ConnectionError):
            reason = "Ошибка соединения или тайм-аут"

        except (ET.ParseError, ValueError, TypeError) as error:
            reason = f"Ошибка обработки ответа ЦБ: {error}"
            logging.warning(
                "Не удалось получить курс %s на %s: %s",
                currency, request_date, reason,
            )
            CBR_CACHE[cache_key] = (None, reason)
            return None, reason

        if attempt < 3:
            logging.warning(
                "%s. Повторная попытка %s из 3",
                reason,
                attempt + 1,
            )
            time.sleep(attempt)

    logging.error(
        "Не удалось получить курс %s на %s после 3 попыток: %s",
        currency,
        request_date,
        reason,
    )

    CBR_CACHE[cache_key] = (None, reason)
    return None, reason


# Формируем итоговый отчёт за семь дней
def build_report(metrics, benchmark_results, variant, start_date, end_date, currency):
    report_lines = [
        "# HW4. Утренняя выручка ПРАЙМ",
        "",
        f"- Вариант: {variant}",
        f"- Период: {start_date} — {end_date}",
        f"- Валюта: {currency}",
        "- Источники данных: PostgreSQL, ClickHouse, Банк России",
        "",
        "## Ежедневные показатели",
        "",
        f"| Дата | Попытки | Успешные | Выручка, RUB | Курс, RUB за 1 {currency} | Дата курса | Выручка, {currency} | Примечание |",
        "|---|---:|---:|---:|---:|---|---:|---|",
    ]

    for day, values in metrics.items():
        revenue_rub = values["revenue_kopecks"] / Decimal("100")

        # Получаем курс валюты на конкретный день
        rate_data, error = get_cbr_rate(day, currency)

        if rate_data is not None:
            rate = rate_data["rate"]
            rate_date = rate_data["rate_date"]

            # Переводим выручку из рублей в японские иены
            revenue_currency = (
                revenue_rub / rate
            ).quantize(Decimal("0.01"))

            rate_text = str(rate)
            rate_date_text = str(rate_date)
            currency_text = str(revenue_currency)
            note = ""
        else:
            rate_text = ""
            rate_date_text = ""
            currency_text = ""
            note = error

        report_lines.append(
            f"| {day} "
            f"| {values['attempts']} "
            f"| {values['successful']} "
            f"| {revenue_rub:.2f} "
            f"| {rate_text} "
            f"| {rate_date_text} "
            f"| {currency_text} "
            f"| {note} |"
        )

    report_lines.extend([
        "",
        "## Методика",
        "",
        "- Выручка в RUB рассчитана по успешным платежам.",
        f"- Выручка в {currency} рассчитана делением выручки в RUB на курс RUB за одну {currency}.",        "- При недоступности курса ЦБ рублёвая выручка сохраняется, а значение в валюте остаётся пустым.",
        "- Для выходных и праздничных дней используется фактическая дата курса из ответа ЦБ.",
        "",
    ])

    report_lines.extend([
        "## Сравнение производительности PostgreSQL и ClickHouse",
        "",
        "| Период | База | Строк | Замер 1, мс | Замер 2, мс | Замер 3, мс | Медиана, мс | Память, MiB |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ])

    for result in benchmark_results:
        times = result["times_ms"]
        report_lines.append(
            f"| {result['start_date']} — {result['end_date']} "
            f"| {result['database']} "
            f"| {result['rows']} "
            f"| {times[0]:.2f} "
            f"| {times[1]:.2f} "
            f"| {times[2]:.2f} "
            f"| {result['median_ms']:.2f} "
            f"| {result['peak_memory_mb']:.2f} |"
        )

    report_lines.extend([
        "",
        "### Методика бенчмарка",
        "",
        "- Для каждой базы запускался отдельный процесс Python.",
        "- Перед измерениями выполнялся один прогревочный запрос.",
        "- Для каждого периода проводились три независимых замера.",
        "- Время измерялось от отправки SQL-запроса до получения всех строк в Python.",
        "- Пиковая память процесса измерялась в MiB.",
        "- Для сравнения использовались одинаковые периоды и запросы.",
        "",
    ])  

    report_path = Path("HW4.md")
    report_path.write_text(
        "\n".join(report_lines),
        encoding="utf-8",
    )

    print(f"Отчёт сохранён: {report_path}")


# Пиковая память процесса в MiB
def peak_mib():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    if sys.platform == "darwin":
        return peak / (1024 ** 2)

    return peak / 1024


# Выполняем запросы для замера производительности
def run_benchmark_worker(database, start_date, end_date):
    timings = []

    if database == "postgres":
        engine = get_pg_engine()

        try:
            get_pg_metrics(engine, start_date, end_date)

            for _ in range(3):
                start = time.perf_counter()
                metrics = get_pg_metrics(engine, start_date, end_date)
                timings.append(time.perf_counter() - start)

        finally:
            engine.dispose()

    elif database == "clickhouse":
        client = get_ch_client()

        try:
            get_ch_metrics(client, start_date, end_date)

            for _ in range(3):
                start = time.perf_counter()
                metrics = get_ch_metrics(client, start_date, end_date)
                timings.append(time.perf_counter() - start)

        finally:
            client.close()

    else:
        raise ValueError(f"Неизвестная база: {database}")

    print(json.dumps({
        "database": database,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "rows": len(metrics),
        "times_ms": [value * 1000 for value in timings],
        "median_ms": median(timings) * 1000,
        "peak_memory_mb": peak_mib(),
    }))


# Запускаем каждую базу в отдельном процессе Python
def run_benchmark(database, start_date, end_date):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "prime.hw4",
            "--benchmark-worker",
            database,
            start_date.isoformat(),
            end_date.isoformat(),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    return json.loads(result.stdout)


# Сравниваем базы на четырёх периодах

def print_benchmark(variant_start_date, variant_end_date):
    results = []
    end_date = variant_end_date

    for days in (7, 30, 90, 365):
        if days == 7:
            start_date = variant_start_date
        else:
            start_date = end_date - timedelta(days=days - 1)   

        print(f"\nПериод: {start_date} — {end_date} ({days} дней)")

        for database in ("postgres", "clickhouse"):
            result = run_benchmark(database, start_date, end_date)
            results.append(result)

            print(f"\nБаза: {database}")
            print(f"Получено строк: {result['rows']}")
            print(
                "Замеры:",
                ", ".join(f"{value:.2f} мс" for value in result["times_ms"]),
            )
            print(f"Медиана: {result['median_ms']:.2f} мс")
            print(f"Пиковая память: {result['peak_memory_mb']:.2f} MiB")

    return results

# Принудительно обновляем сохранённый курс ЦБ
def update_cbr_rate(request_date, currency):
    init_cbr_db()

    old_result = get_saved_cbr_rate(request_date, currency)

    print(f"Обновление курса {currency} за {request_date}")

    if old_result is not None:
        print(f"Старый курс: {old_result['rate']}")
    else:
        print("Сохранённый курс отсутствует.")

    result, reason = get_cbr_rate(
        request_date,
        currency,
        force_update=True,
    )

    if result is None:
        print(f"Обновление не выполнено: {reason}")
        return

    print(f"Новый курс: {result['rate']}")
    print(f"Дата курса ЦБ: {result['rate_date']}")
    print("Запись в SQLite обновлена.")

# Основной сценарий выполнения HW4
def main(variant):
    start_date, end_date, currency = get_variant_params(variant)
    print("Начинаем формирование отчёта HW4.")

    engine = get_pg_engine()
    client = get_ch_client()

    try:
        # Получаем данные из обеих баз
        print("Получаем данные из PostgreSQL...")
        pg_metrics = get_pg_metrics(engine, start_date, end_date)

        print("Получаем данные из ClickHouse...")
        ch_metrics = get_ch_metrics(client, start_date, end_date)

        # Сверяем показатели
        print("Сравниваем результаты...")
        metrics = compare_metrics(
            pg_metrics,
            ch_metrics,
            start_date,
            end_date
        )

    finally:
        engine.dispose()
        client.close()

    # Сравниваем производительность баз
    print("Сравниваем производительность...")
    benchmark_results = print_benchmark(start_date, end_date)
    
    # Формируем итоговый отчёт
    print("Формируем отчёт...")
    build_report(
        metrics,
        benchmark_results,
        variant,
        start_date,
        end_date,
        currency,
    )

    print("\nHW4 выполнено.")

# Точка входа в программу
if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--benchmark-worker":
        run_benchmark_worker(
            sys.argv[2],
            date.fromisoformat(sys.argv[3]),
            date.fromisoformat(sys.argv[4]),
        )

    elif len(sys.argv) == 4 and sys.argv[1] == "--update-rate":
        update_cbr_rate(
            date.fromisoformat(sys.argv[2]),
            sys.argv[3],
        )

    elif len(sys.argv) == 3 and sys.argv[1] == "--variant":
        main(int(sys.argv[2]))
    
    else:
        print("Использование: python hw4.py --variant НОМЕР_ВАРИАНТА")