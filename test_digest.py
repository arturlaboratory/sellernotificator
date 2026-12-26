"""Тесты для analyze.py и send_digest.py на текущем sales.csv.

Положите рядом analyze.py, send_digest.py, prompt.md и sales.csv, затем:
    python -m unittest -v test_digest
Сеть не нужна: любой сетевой запрос в тестах считается ошибкой.
"""

import contextlib
import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import analyze
import send_digest

HERE = Path(__file__).resolve().parent
SALES = HERE / "sales.csv"

NO_STOCK = {"out_of_stock", "ads_with_low_stock"}
LOW_STOCK = {"low_stock", "ads_with_low_stock"}

# Ожидаемые типы сигналов. Все остальные товары должны быть без сигналов.
EXPECTED = {
    "CANDLE-06": NO_STOCK,
    "MUG-12": LOW_STOCK | {"high_drr"},
    "PAN-05": {"high_drr"},
    "BOX-07": {"orders_drop"},
    "SOAP-14": {"orders_drop"},
    "KNIFE-04": {"ads_no_orders", "high_drr"},
    "LAMP-01": LOW_STOCK,
    "RUG-09": LOW_STOCK | {"orders_growth"},
    "HANGER-11": {"overstock"},
}


def telegram_length(text):
    """Длина в единицах UTF-16, как считает Telegram. Теги тоже считаем, с запасом."""
    return len(text.encode("utf-16-le")) // 2


class NoNetworkTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("urllib.request.urlopen",
                             side_effect=AssertionError("тест полез в сеть"))
        patcher.start()
        self.addCleanup(patcher.stop)


def load_sales_report():
    """sales.csv -> XML во временной папке -> отчёт, как его читает send_digest."""
    if not SALES.exists():
        raise AssertionError(f"нет файла {SALES}")
    tree, _ = analyze.build_xml(analyze.load_rows(str(SALES)))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "result.xml"
        tree.write(path, encoding="utf-8", xml_declaration=True)
        return send_digest.load_report(str(path))


class SignalsTest(NoNetworkTest):
    @classmethod
    def setUpClass(cls):
        report = load_sales_report()
        cls.signals = {p["sku"]: {s["type"] for s in p["signals"]}
                       for p in report["products"]}

    def test_expected_products_are_in_file(self):
        self.assertEqual(set(EXPECTED) - set(self.signals), set())

    def test_expected_signals(self):
        for sku, expected in EXPECTED.items():
            with self.subTest(sku=sku):
                self.assertEqual(self.signals.get(sku), expected)

    def test_other_products_have_no_signals(self):
        for sku in sorted(set(self.signals) - set(EXPECTED)):
            with self.subTest(sku=sku):
                self.assertEqual(self.signals[sku], set())


def product(sku, signal_type="low_stock", name="Товар", stock=5):
    return {
        "sku": sku, "name": name, "status": "critical", "stock": stock,
        "signals": [{
            "type": signal_type, "severity": "critical", "impact": 1000,
            "label": "выручка под угрозой, ₽/день",
            "fact": "Остаток 5 шт., хватит на 1,0 дн.",
            "action": "Срочно отгрузите новую партию",
        }],
    }


class ValidateTest(NoNetworkTest):
    def setUp(self):
        super().setUp()
        self.products = [product("MUG-12"), product("PAN-05", "high_drr")]
        self.answer = {
            "headline": "Проверьте запасы и рекламу.",
            "items": [
                {"sku": sku, "problem": "Есть проблема.", "action": "Проверьте сегодня."}
                for sku in ("MUG-12", "PAN-05")
            ],
        }

    def errors(self, **changes):
        """Ошибки для ответа, где у первого товара заменены указанные поля."""
        answer = copy.deepcopy(self.answer)
        answer["items"][0].update(changes)
        return send_digest.validate(answer, self.products)

    def assertRejected(self, errors, fragment):
        self.assertTrue(any(fragment in e for e in errors),
                        f"нет ошибки «{fragment}», получено: {errors}")

    def test_good_answer_is_accepted(self):
        self.assertEqual(self.errors(), [])

    def test_digits_inside_sku_are_allowed(self):
        self.assertEqual(self.errors(problem="MUG-12 скоро закончится."), [])

    def test_invented_sku(self):
        self.answer["items"].append(
            {"sku": "FAKE-99", "problem": "Есть проблема.", "action": "Проверьте."})
        self.assertRejected(self.errors(), "«FAKE-99» нет в данных")

    def test_missing_sku(self):
        del self.answer["items"][1]
        self.assertRejected(self.errors(), "пропущен артикул PAN-05")

    def test_numbers(self):
        for text in ("Осталось 5 штук.", "Расход вырос на 30%.", "Хватит на два дня."):
            with self.subTest(text=text):
                self.assertRejected(self.errors(problem=text), "есть числа")

    def test_advice_to_boost_ads(self):
        for text in ("Увеличьте бюджет на рекламу.", "Поднимите ставки.",
                     "Запустите новую кампанию.", "Усильте продвижение.",
                     "Не увеличивайте поставку, а поднимите ставки."):
            for sku_index in (0, 1):   # низкий остаток и высокий ДРР
                with self.subTest(text=text, sku=self.products[sku_index]["sku"]):
                    answer = copy.deepcopy(self.answer)
                    answer["items"][sku_index]["action"] = text
                    self.assertRejected(send_digest.validate(answer, self.products),
                                        "совет увеличить рекламу")

    def test_advice_not_to_boost_is_allowed(self):
        for text in ("Не увеличивайте ставки и бюджет.", "Ставки повышать не стоит.",
                     "Увеличьте поставку."):
            with self.subTest(text=text):
                self.assertEqual(self.errors(action=text), [])


class MessageLimitTest(NoNetworkTest):
    def build(self, report, key=""):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return send_digest.build_messages(report, key, "prompt")

    def check(self, messages, products):
        for number, message in enumerate(messages, 1):
            with self.subTest(message=number):
                self.assertLessEqual(telegram_length(message), 4096)
        text = "\n".join(messages)
        for p in products:
            if p["status"] != "ok":
                self.assertEqual(text.count(f"<code>{p['sku']}</code>"), 1, p["sku"])

    def test_current_sales(self):
        report = load_sales_report()
        self.check(self.build(report), report["products"])

    def test_many_products_with_longest_texts(self):
        report = load_sales_report()
        products = [product(f"SKU-{i}", name="Очень длинное <название> & 🔥 " * 10)
                    for i in range(60)]
        report["products"] = products
        long_text = "я" * send_digest.MAX_TEXT
        texts = {p["sku"]: (long_text, long_text) for p in products}
        with mock.patch.object(send_digest, "ask_model", return_value=(long_text, texts)):
            messages = self.build(report, key="test")
        self.assertGreater(len(messages), 1)
        self.check(messages, products)


if __name__ == "__main__":
    unittest.main()
