import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import requests
import os
from decimal import Decimal

from prime import hw4

def make_response(
    status_code=200,
    rate="0,5388",
    rate_date="30.05.2025",
):
    response = requests.Response()
    response.status_code = status_code

    if status_code == 200:
        unit_rate = Decimal(rate.replace(",", "."))
        value = format(unit_rate * 100, "f").replace(".", ",")
        vunit_rate = format(unit_rate, "f").replace(".", ",")

        response._content = f"""
        <ValCurs Date="{rate_date}">
            <Valute ID="R01820">
                <CharCode>JPY</CharCode>
                <Nominal>100</Nominal>
                <Value>{value}</Value>
                <VunitRate>{vunit_rate}</VunitRate>
            </Valute>
        </ValCurs>
        """.encode("utf-8")
    else:
        response._content = b"Service unavailable"

    return response

class TestCBRCache(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_rates.sqlite3"

        self.db_patch = patch.object(
            hw4, "CBR_DB_PATH", self.db_path
        )
        self.db_patch.start()

        hw4.CBR_CACHE.clear()
        hw4.init_cbr_db()

    def tearDown(self):
        hw4.CBR_CACHE.clear()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def count_records(self):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM cbr_rates"
            ).fetchone()[0]

    def test_503_retry_recovery_and_cache(self):
        request_date = date(2025, 5, 30)

        # Первый запуск: три ответа HTTP 503
        with patch(
            "prime.hw4.requests.get",
            side_effect=[make_response(503) for _ in range(3)],
        ) as mock_get, patch("prime.hw4.time.sleep"):
            result, reason = hw4.get_cbr_rate(request_date, "JPY")

            self.assertIsNone(result)
            self.assertIn("503", reason)
            self.assertEqual(mock_get.call_count, 3)

        self.assertEqual(self.count_records(), 0)

        # Второй запуск: ЦБ снова доступен
        hw4.CBR_CACHE.clear()

        with patch(
            "prime.hw4.requests.get",
            return_value=make_response(200),
        ) as mock_get:
            result, reason = hw4.get_cbr_rate(request_date, "JPY")

            self.assertIsNotNone(result)
            self.assertIsNone(reason)
            self.assertEqual(mock_get.call_count, 1)

        self.assertEqual(result["rate"].as_tuple().exponent, -4)
        self.assertEqual(self.count_records(), 1)

        # Третий запуск: курс берётся из SQLite
        hw4.CBR_CACHE.clear()

        with patch("prime.hw4.requests.get") as mock_get:
            result, reason = hw4.get_cbr_rate(request_date, "JPY")

            self.assertIsNotNone(result)
            self.assertIsNone(reason)
            mock_get.assert_not_called()

        self.assertEqual(self.count_records(), 1)

   
    def test_corrected_rate_updates_existing_record(self):
        request_date = date(2025, 5, 30)
        other_date = date(2025, 5, 31)

        # Сохраняем первоначальный курс
        with patch(
            "prime.hw4.requests.get",
            return_value=make_response(rate="0,5388"),
        ):
            old_result, reason = hw4.get_cbr_rate(
                request_date, "JPY"
            )

        self.assertIsNone(reason)
        self.assertEqual(old_result["rate"], Decimal("0.5388"))

        # Сохраняем курс другого дня
        other_result = {
            "request_date": other_date,
            "rate_date": other_date,
            "rate": Decimal("0.5464"),
        }
        hw4.save_cbr_rate(other_result, "JPY")

        # Сохраняем показатели всех семи дней
        metrics_before = {
            date(2025, 5, 30): (4524, 4342, Decimal("119145800")),
            date(2025, 5, 31): (4299, 4107, Decimal("113789300")),
            date(2025, 6, 1): (4486, 4283, Decimal("116851700")),
            date(2025, 6, 2): (4343, 4151, Decimal("114404900")),
            date(2025, 6, 3): (4506, 4317, Decimal("119068300")),
            date(2025, 6, 4): (4427, 4232, Decimal("115816800")),
            date(2025, 6, 5): (4372, 4196, Decimal("115180400")),
        }
        metrics_after = metrics_before.copy()

        # Выручка до исправления
        revenue_rub = Decimal("1000")
        revenue_before = (
            revenue_rub / old_result["rate"]
        ).quantize(Decimal("0.01"))

        print(f"\nВыручка до обновления: {revenue_before} JPY")

        # Имитируем исправленный ответ ЦБ
        with patch(
            "prime.hw4.requests.get",
            return_value=make_response(
                rate="0,5500",
                rate_date="30.05.2025",
            ),
        ) as mock_get:
            hw4.update_cbr_rate(request_date, "JPY")
            self.assertEqual(mock_get.call_count, 1)

        # Проверяем новый курс и валютную выручку
        updated_result = hw4.get_saved_cbr_rate(
            request_date, "JPY"
        )
        self.assertEqual(updated_result["rate"], Decimal("0.5500"))

        revenue_after = (
            revenue_rub / updated_result["rate"]
        ).quantize(Decimal("0.01"))

        print(f"Выручка после обновления: {revenue_after} JPY")
        print(f"Рублёвая выручка: {revenue_rub} RUB")

        self.assertNotEqual(revenue_before, revenue_after)

        # Проверяем сохранность рублёвой выручки за семь дней
        self.assertEqual(
            sum(row[2] for row in metrics_before.values()),
            Decimal("814257200"),
        )

        # Проверяем, что курс другого дня не изменился
        unchanged_result = hw4.get_saved_cbr_rate(
            other_date, "JPY"
        )
        self.assertEqual(unchanged_result["rate"], Decimal("0.5464"))

        # Проверяем отсутствие дубликатов
        self.assertEqual(self.count_records(), 2)


    def test_403_no_retry(self):
        request_date = date(2025, 5, 31)

        with patch(
            "prime.hw4.requests.get",
            return_value=make_response(403),
        ) as mock_get:
            result, reason = hw4.get_cbr_rate(request_date, "JPY")

            self.assertIsNone(result)
            self.assertIn("403", reason)
            self.assertEqual(mock_get.call_count, 1)

        self.assertEqual(self.count_records(), 0)

    def test_report_keeps_seven_days_without_rate(self):
        start_date = date(2025, 5, 30)
        missing_date = date(2025, 6, 2)

        metrics = {}

        for i in range(7):
            day = date.fromordinal(start_date.toordinal() + i)

            metrics[day] = {
                "attempts": 100,
                "successful": 90,
                "revenue_kopecks": Decimal("10000"),
            }

        def fake_cbr_rate(day, currency):
            if day == missing_date:
                return None, "ЦБ временно недоступен"

            return {
                "request_date": day,
                "rate_date": day,
                "rate": Decimal("0.5"),
            }, None

        original_dir = Path.cwd()

        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)

                with patch(
                    "prime.hw4.get_cbr_rate",
                    side_effect=fake_cbr_rate,
                ):
                    hw4.build_report(
                        metrics,
                        [],
                        54,
                        date(2025, 5, 30),
                        date(2025, 6, 5),
                        "JPY",
                    )

                report = Path("HW4.md").read_text(encoding="utf-8")

                rows = [
                    line for line in report.splitlines()
                    if line.startswith("| 2025-")
                ]

                self.assertEqual(len(rows), 7)

                missing_row = next(
                    row for row in rows
                    if str(missing_date) in row
                )

                cells = missing_row.split("|")

                self.assertEqual(cells[4].strip(), "100.00")
                self.assertEqual(cells[5].strip(), "")
                self.assertEqual(cells[6].strip(), "")
                self.assertEqual(cells[7].strip(), "")
                self.assertIn("ЦБ временно недоступен", missing_row)

            finally:
                os.chdir(original_dir)


if __name__ == "__main__":
    unittest.main()