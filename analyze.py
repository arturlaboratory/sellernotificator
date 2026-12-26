#!/usr/bin/env python3
"""Утренний анализ продаж магазина: sales.csv -> result.xml.

Запуск: python analyze.py [sales.csv] [result.xml]
Только стандартная библиотека. Все расчёты делает код.
"""

import csv
import io
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from fractions import Fraction

THRESHOLDS = {
    "drr_warning_pct": 15,       # ДРР строго больше
    "drr_critical_pct": 25,      # ДРР строго больше
    "stock_days_warning": 7,     # запас в днях строго меньше
    "stock_days_critical": 3,    # запас в днях строго меньше
    "drop_warning_pct": 30,      # падение заказов от этого значения
    "drop_critical_pct": 50,     # падение заказов от этого значения
    "drop_min_avg_orders": 5,    # при меньшем среднем динамику не считаем
    "growth_info_pct": 30,       # рост заказов от этого значения
    "overstock_days": 90,        # запас в днях строго больше
}

COLUMNS = ["DATE", "SKU", "НАЗВАНИЕ", "ЗАКАЗЫ", "ВЫРУЧКА", "РЕКЛАМА", "ОСТАТОК"]
SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2, "ok": 3}

INT_RE = re.compile(r"[0-9]+")
MONEY_RE = re.compile(r"[0-9]+([.,][0-9]{1,2})?")
DATE_RE = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


class DataError(Exception):
    def __init__(self, line, message):
        super().__init__(f"строка {line}: {message}" if line else message)


# ---------- чтение и проверка CSV ----------

def parse_int(value, column, line):
    if not INT_RE.fullmatch(value):
        raise DataError(line, f"в колонке {column} ожидается целое число от 0, а стоит «{value}»")
    return int(value)


def parse_money(value, column, line):
    if not MONEY_RE.fullmatch(value):
        raise DataError(line, f"в колонке {column} ожидается сумма вида 1234 или 1234,50, а стоит «{value}»")
    return Fraction(value.replace(",", "."))


def parse_date(value, line):
    if DATE_RE.fullmatch(value):
        try:
            return datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            pass
    raise DataError(line, f"неверная дата «{value}», нужен формат ДД.ММ.ГГГГ")


def parse_text(value, column, line):
    if not value:
        raise DataError(line, f"пустое значение в колонке {column}")
    if CONTROL_RE.search(value):
        raise DataError(line, f"перенос строки или служебный символ в колонке {column}")
    return value


def load_rows(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise DataError(None, f"не удалось открыть файл {path}: {e.strerror}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = raw[:e.start].count(b"\n") + 1
        raise DataError(line, "файл не в кодировке UTF-8. Сохраните его как «CSV UTF-8»")

    first_line = text.split("\n", 1)[0]
    delimiter = ";" if ";" in first_line else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)

    try:
        header = [h.strip().upper() for h in next(reader, [])]
        missing = [c for c in COLUMNS if c not in header]
        if missing:
            raise DataError(1, "в заголовке нет колонок: " + ", ".join(missing))
        repeated = [c for c in COLUMNS if header.count(c) > 1]
        if repeated:
            raise DataError(1, "колонки указаны дважды: " + ", ".join(repeated))
        index = {c: header.index(c) for c in COLUMNS}

        rows, seen = [], {}
        previous_end = reader.line_num
        for cells in reader:
            line, previous_end = previous_end + 1, reader.line_num
            cells = [c.strip() for c in cells]
            if not any(cells):
                continue  # полностью пустая строка не содержит данных
            if len(cells) != len(header):
                raise DataError(line, f"полей {len(cells)}, а в заголовке {len(header)}")
            get = lambda column: cells[index[column]]
            row = {
                "line": line,
                "date": parse_date(get("DATE"), line),
                "sku": parse_text(get("SKU"), "SKU", line),
                "name": parse_text(get("НАЗВАНИЕ"), "НАЗВАНИЕ", line),
                "orders": parse_int(get("ЗАКАЗЫ"), "ЗАКАЗЫ", line),
                "revenue": parse_money(get("ВЫРУЧКА"), "ВЫРУЧКА", line),
                "ad": parse_money(get("РЕКЛАМА"), "РЕКЛАМА", line),
                "stock": parse_int(get("ОСТАТОК"), "ОСТАТОК", line),
            }
            key = (row["date"], row["sku"])
            if key in seen:
                raise DataError(line, f"дубль: {row['sku']} за {get('DATE')} уже есть в строке {seen[key]}")
            seen[key] = line
            rows.append(row)
    except csv.Error as e:
        raise DataError(reader.line_num, f"повреждённый CSV ({e})")

    if not rows:
        raise DataError(None, "в файле нет ни одной строки с данными")
    return rows


def group_by_sku(rows):
    """Группирует по SKU и не допускает пропущенных дней.

    Товар может появиться позже начала периода (новинка), но дальше
    должен быть в каждом дне до последней даты файла.
    """
    date_to = max(r["date"] for r in rows)
    products = {}
    for row in rows:
        products.setdefault(row["sku"], []).append(row)
    for sku, items in products.items():
        items.sort(key=lambda r: r["date"])
        for prev, cur in zip(items, items[1:]):
            if cur["date"] - prev["date"] != timedelta(days=1):
                missed = prev["date"] + timedelta(days=1)
                raise DataError(cur["line"], f"у {sku} пропущен день {missed:%d.%m.%Y} (перед этой строкой)")
        if items[-1]["date"] != date_to:
            raise DataError(items[-1]["line"],
                            f"у {sku} это последняя строка, нет данных за {date_to:%d.%m.%Y}")
    return products


# ---------- форматирование ----------

def fmt_money(value):
    return f"{round(value):,}".replace(",", " ")


def fmt_down(value):
    """Один знак с округлением вниз: 2,96 дня не превратится в 3,0."""
    return f"{math.floor(value * 10) / 10:.1f}".replace(".", ",")


def fmt_up(value):
    """Один знак с округлением вверх: ДРР 15,04% не превратится в 15,0%."""
    return f"{math.ceil(value * 10) / 10:.1f}".replace(".", ",")


def attr(value, digits=2):
    if value is None:
        return "n/a"
    if isinstance(value, int):
        return str(value)
    return f"{float(value):.{digits}f}"


def ratio_pct(part, whole):
    return part / whole * 100 if whole else None


# ---------- правила ----------

def signal(kind, severity, impact, label, fact, action):
    return {"type": kind, "severity": severity, "impact": Fraction(impact),
            "label": label, "fact": fact, "action": action}


def analyze_product(sku, items):
    t = THRESHOLDS
    last, previous = items[-1], items[:-1]
    days = len(items)

    orders = sum(r["orders"] for r in items)
    revenue = sum(r["revenue"] for r in items)
    ad = sum(r["ad"] for r in items)
    stock = last["stock"]

    avg_orders = Fraction(orders, days)
    demand = max(avg_orders, last["orders"])
    days_left = Fraction(0) if stock == 0 else (stock / demand if demand else None)
    drr = ratio_pct(ad, revenue)

    prev_orders = sum(r["orders"] for r in previous)
    avg_prev = Fraction(prev_orders, len(previous)) if previous else None
    change = ratio_pct(last["orders"] - avg_prev, avg_prev) if avg_prev else None

    # Для оценки потерь спрос считаем только по дням, когда товар был в наличии,
    # иначе дни с пустым складом занижают потерянную выручку.
    available = [r for r in items if r["stock"] > 0 or r["orders"] > 0]
    lost_per_day = (sum(r["revenue"] for r in available) / len(available)) if available else 0

    signals = []

    # 1. Остаток
    stock_severity = None
    if stock == 0 or (days_left is not None and days_left < t["stock_days_critical"]):
        stock_severity = "critical"
    elif days_left is not None and days_left < t["stock_days_warning"]:
        stock_severity = "warning"

    if stock == 0:
        signals.append(signal(
            "out_of_stock", "critical", lost_per_day, "потерянная выручка, ₽/день",
            "Товар закончился", "Срочно оформите поставку"))
    elif stock_severity:
        signals.append(signal(
            "low_stock", stock_severity, lost_per_day, "выручка под угрозой, ₽/день",
            f"Остаток {stock} шт., хватит на {fmt_down(days_left)} дн.",
            "Срочно отгрузите новую партию" if stock_severity == "critical"
            else "Запланируйте поставку на этой неделе"))

    # 2. Реклама на товар, которого мало или нет
    if stock_severity and last["ad"] > 0:
        if stock == 0:
            label, action = "расход впустую, ₽/день", "Отключите рекламу до поступления товара"
        else:
            label, action = "расход рекламы под риском, ₽/день", "Снизьте ставки, пока не приедет поставка"
        signals.append(signal(
            "ads_with_low_stock", stock_severity, last["ad"], label,
            f"Реклама идёт ({fmt_money(last['ad'])} ₽ за день), а товара "
            + ("нет" if stock == 0 else "мало"),
            action))

    # 3. ДРР за период
    drr_severity = None
    if ad > 0:
        if not revenue or drr > t["drr_critical_pct"]:
            drr_severity = "critical"
        elif drr > t["drr_warning_pct"]:
            drr_severity = "warning"
    if drr_severity:
        if revenue:
            overspend = (ad - revenue * Fraction(t["drr_warning_pct"], 100)) / days
            label = f"перерасход рекламы сверх {t['drr_warning_pct']}%, ₽/день"
            fact = f"ДРР {fmt_up(drr)}% при норме до {t['drr_warning_pct']}%"
            action = "Снизьте ставки и отключите неэффективные кампании"
        else:
            overspend = ad / days
            label = "расход впустую, ₽/день"
            fact = f"Реклама {fmt_money(ad)} ₽ за период без выручки"
            action = "Остановите рекламу и проверьте карточку"
        signals.append(signal("high_drr", drr_severity, overspend, label, fact, action))

    # 4. Реклама без заказов за последний день
    if last["ad"] > 0 and last["orders"] == 0 and stock > 0:
        signals.append(signal(
            "ads_no_orders", "critical", last["ad"], "расход впустую, ₽/день",
            f"Потрачено {fmt_money(last['ad'])} ₽ на рекламу, заказов нет",
            "Проверьте цену и карточку, приостановите кампанию"))

    # 5. Динамика заказов
    if change is not None and stock > 0 and avg_prev >= t["drop_min_avg_orders"]:
        avg_text = fmt_down(avg_prev)
        if change <= -t["drop_warning_pct"]:
            prev_price = sum(r["revenue"] for r in previous) / prev_orders
            severity = "critical" if change <= -t["drop_critical_pct"] else "warning"
            signals.append(signal(
                "orders_drop", severity, (avg_prev - last["orders"]) * prev_price,
                "потерянная выручка, ₽/день",
                f"Заказов {last['orders']} против {avg_text} в среднем ({fmt_down(change)}%)",
                "Проверьте цену, отзывы, позиции в поиске и рекламу"))
        elif change >= t["growth_info_pct"]:
            signals.append(signal(
                "orders_growth", "info", 0, "потерь нет",
                f"Заказов {last['orders']} против {avg_text} в среднем (+{fmt_down(change)}%)",
                "Проверьте, хватит ли запаса на такой спрос"))

    # 6. Залежавшийся товар
    if stock > 0 and (days_left is None or days_left > t["overstock_days"]):
        fact = (f"{stock} шт. на складе, за период нет заказов" if days_left is None
                else f"Запаса хватит на {math.ceil(days_left)} дн.")
        signals.append(signal(
            "overstock", "info", 0, "потерь нет", fact,
            "Не дозаказывайте, подумайте об акции"))

    signals.sort(key=lambda s: (SEVERITY_RANK[s["severity"]], -s["impact"]))

    return {
        "sku": sku,
        "name": last["name"],
        "status": signals[0]["severity"] if signals else "ok",
        # Берём максимум, а не сумму: сигналы часто считают одни и те же рубли.
        "money": max((s["impact"] for s in signals), default=Fraction(0)),
        "signals": signals,
        "metrics": {
            "days": days,
            "orders": orders,
            "revenue": attr(revenue),
            "ad_spend": attr(ad),
            "drr_pct": attr(drr),
            "avg_orders_per_day": attr(avg_orders),
            "avg_orders_previous": attr(avg_prev),
            "orders_last_day": last["orders"],
            "orders_change_pct": attr(change),
            "revenue_last_day": attr(last["revenue"]),
            "ad_spend_last_day": attr(last["ad"]),
            "stock": stock,
            "days_of_stock": attr(days_left),
        },
    }


def analyze_totals(rows, date_to):
    last = [r for r in rows if r["date"] == date_to]
    prev = [r for r in rows if r["date"] == date_to - timedelta(days=1)]
    revenue = sum(r["revenue"] for r in last)
    ad = sum(r["ad"] for r in last)
    prev_revenue = sum(r["revenue"] for r in prev)
    return {
        "orders": sum(r["orders"] for r in last),
        "revenue": attr(revenue),
        "ad_spend": attr(ad),
        "drr_pct": attr(ratio_pct(ad, revenue)),
        "revenue_change_pct": attr(ratio_pct(revenue - prev_revenue, prev_revenue)),
    }


# ---------- XML ----------

def str_attrs(mapping):
    return {key: str(value) for key, value in mapping.items()}


def build_xml(rows):
    by_sku = group_by_sku(rows)
    date_from = min(r["date"] for r in rows)
    date_to = max(r["date"] for r in rows)

    products = [analyze_product(sku, items) for sku, items in by_sku.items()]
    products.sort(key=lambda p: (SEVERITY_RANK[p["status"]], -p["money"], p["sku"]))

    root = ET.Element("report", date_from=date_from.isoformat(), date_to=date_to.isoformat())
    ET.SubElement(root, "totals", str_attrs(analyze_totals(rows, date_to)))
    ET.SubElement(root, "rules", str_attrs(THRESHOLDS))
    products_el = ET.SubElement(root, "products")

    for priority, product in enumerate(products, start=1):
        product_el = ET.SubElement(
            products_el, "product", sku=product["sku"], name=product["name"],
            status=product["status"], priority=str(priority))
        ET.SubElement(product_el, "metrics", str_attrs(product["metrics"]))
        for s in product["signals"]:
            signal_el = ET.SubElement(
                product_el, "signal", type=s["type"], severity=s["severity"],
                impact_rub=str(round(s["impact"])), impact_label=s["label"])
            ET.SubElement(signal_el, "fact").text = s["fact"]
            ET.SubElement(signal_el, "action").text = s["action"]

    ET.indent(root)  # Python 3.9+
    return ET.ElementTree(root), products


def main(argv):
    source = argv[1] if len(argv) > 1 else "sales.csv"
    target = argv[2] if len(argv) > 2 else "result.xml"
    try:
        tree, products = build_xml(load_rows(source))
        temp = target + ".tmp"
        tree.write(temp, encoding="utf-8", xml_declaration=True)
        os.replace(temp, target)  # не оставляет наполовину записанный файл
    except DataError as e:
        print(f"Ошибка в данных: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"Не удалось записать {target}: {e.strerror}", file=sys.stderr)
        return 1

    counts = {level: sum(p["status"] == level for p in products) for level in SEVERITY_RANK}
    print(f"Готово: {target}. Товаров: {len(products)}, "
          + ", ".join(f"{level}: {n}" for level, n in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
