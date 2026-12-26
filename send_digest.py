#!/usr/bin/env python3
"""Отправляет утреннюю сводку из result.xml в Telegram.

Все цифры берутся из XML, модель Gemini пишет только формулировки.

  python send_digest.py                  обычный запуск
  python send_digest.py --dry-run        показать сообщение, ничего не отправляя
  python send_digest.py --xml result.xml --username ivan

Секреты: переменные GEMINI_API_KEY и TELEGRAM_BOT_TOKEN или скрытый ввод.
"""

import argparse
import getpass
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from http.client import HTTPException
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROMPT_FILE = HERE / "prompt.md"
CACHE_FILE = HERE / "chat_cache.json"

MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/{method}"

ATTEMPTS = 4
MAX_PAUSE = 60          # секунд между повторами, не дольше
START_TIMEOUT = 600     # сколько ждать нажатия Start
MESSAGE_LIMIT = 4096
MAX_TEXT = 400          # длина одной формулировки модели

SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sku": {"type": "string"},
                    "problem": {"type": "string"},
                    "action": {"type": "string"},
                },
                "required": ["sku", "problem", "action"],
            },
        },
    },
    "required": ["headline", "items"],
}

# Числа цифрами и самые частые числа словами.
NUMBERS_RE = re.compile(
    r"\d|[%₽]|процент|тысяч|миллион|вдвое|втрое|вчетверо|половин|"
    r"\b(два|две|двух|двое|три|трёх|трех|трое|четыре|пять|шесть|семь|восемь|девять|десять)\b",
    re.IGNORECASE)

# Совет усилить рекламу: глагол усиления и слово о рекламе в одной части фразы.
# \b обязателен: без него «ставк» находится внутри слова «поставку».
ADS_RE = re.compile(r"\b(?:реклам|ставк|ставок|бюджет|кампан|продвиж)", re.IGNORECASE)
BOOST_RE = re.compile(
    r"\b(?:увелич|усил|повы[сш]|подним|подня|расшир|(?:пере|раз)?запус[тк]|нарас[тщ]|"
    r"добав(?!\w*\s+минус)|масштаб|разгон|разогн|влож|(?:выдел|трат|дайт?)\w*\s+больше)"
    r"(?!\w*(?:нн|л[аои]?(?:сь|ся)?\b))\w*",   # «повышенный», «увеличилась» не советы
    re.IGNORECASE)
NOT_BEFORE_RE = re.compile(
    r"\b(?:не|без|нельзя)\s+(?:(?:стоит|нужно|надо|следует|рекомендуется|сейчас|пока|больше)\s+){0,3}$",
    re.IGNORECASE)
NOT_AFTER_RE = re.compile(
    r"\s+(?:пока\s+|сейчас\s+)?не\s+(?:стоит|нужно|надо|следует|рекомендуется)", re.IGNORECASE)
CLAUSE_RE = re.compile(r"[.!?;:,]|\s(?:а|но|и)\s", re.IGNORECASE)

# Советы по рекламе, которые могут противоречить друг другу.
STOP_ADS_RE = re.compile(
    r"\b(?:останов|приостанов|отключ|выключ)\w*\s+(?:(?:всю|все|эту)\s+)?(?:реклам|кампани)",
    re.IGNORECASE)
TUNE_ADS_RE = re.compile(
    r"\b(?:сни[зж]|уменьш)\w*\s+(?:ставк|бюджет|реклам)|\bотключ\w*\s+неэффективн", re.IGNORECASE)
LOWER_BIDS_RE = re.compile(r"\b(?:сни[зж]|уменьш)\w*\s+(?:\w+\s+)?ставк", re.IGNORECASE)
AD_PRIORITY = {"ads_with_low_stock": 0, "ads_no_orders": 1, "high_drr": 2}
NO_BOOST_TYPES = {"low_stock", "out_of_stock", "ads_with_low_stock", "high_drr", "ads_no_orders"}


class Fatal(Exception):
    """Ошибка, после которой продолжать нельзя."""


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------- HTTP ----------

def retry_pause(error_body, headers, attempt):
    """Пауза из ответа сервера, а если её нет, то 2, 4, 8 секунд."""
    hint = None
    try:
        data = json.loads(error_body)
        hint = data.get("parameters", {}).get("retry_after")      # Telegram
        for detail in data.get("error", {}).get("details", []):   # Gemini
            if "retryDelay" in detail:
                hint = float(detail["retryDelay"].rstrip("s"))
    except (ValueError, AttributeError, TypeError):
        pass
    if hint is None and headers is not None:
        hint = headers.get("Retry-After")
    try:
        return min(max(float(hint), 1), MAX_PAUSE)
    except (TypeError, ValueError):
        return 2 ** attempt


def post_json(url, payload, headers=None, timeout=60, retry_network=True, service="API"):
    """POST с повтором на 429 и 5xx. URL в ошибки не попадает: в нём токен."""
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(1, ATTEMPTS + 1):
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json", **(headers or {})})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            if service == "Gemini":
                data["_elapsed"] = time.monotonic() - started
            return data
        except urllib.error.HTTPError as e:
            try:
                error_body = e.read().decode("utf-8", "replace")
            except (OSError, HTTPException):
                error_body = ""
            try:
                data = json.loads(error_body)
                reason = data.get("description") or data["error"]["message"]
            except (ValueError, KeyError, TypeError, AttributeError):
                reason = "без описания"
            failure = ApiError(f"{service}: HTTP {e.code}, {reason}", e.code)
            if e.code != 429 and e.code < 500:
                raise failure
            pause = retry_pause(error_body, e.headers, attempt)
        except (OSError, HTTPException) as e:
            failure = ApiError(f"{service}: нет связи ({getattr(e, 'reason', type(e).__name__)})")
            if not retry_network:
                raise failure
            pause = 2 ** attempt
        except ValueError:
            raise ApiError(f"{service}: сервер вернул не JSON")
        if attempt == ATTEMPTS:
            raise failure
        print(f"{failure}. Повтор через {pause:.0f} с.", file=sys.stderr)
        time.sleep(pause)


# ---------- XML ----------

def load_report(path):
    try:
        root = ET.parse(path).getroot()
        totals = root.find("totals").attrib
        products = []
        for p in root.find("products").findall("product"):
            signals = [{
                "type": s.get("type"),
                "severity": s.attrib["severity"],
                "impact": int(s.attrib["impact_rub"]),
                "label": s.attrib["impact_label"],
                "fact": s.findtext("fact", ""),
                "action": s.findtext("action", ""),
            } for s in p.findall("signal")]
            products.append({
                "sku": p.attrib["sku"],
                "name": p.attrib["name"],
                "status": p.attrib["status"],
                "stock": int(p.find("metrics").attrib["stock"]),
                "signals": signals,
            })
        return {
            "date_from": date.fromisoformat(root.attrib["date_from"]),
            "date_to": date.fromisoformat(root.attrib["date_to"]),
            "totals": totals,
            "products": products,
        }
    except OSError as e:
        raise Fatal(f"не удалось открыть {path}: {e.strerror}")
    except (ET.ParseError, AttributeError, KeyError, ValueError) as e:
        raise Fatal(f"{path} не похож на отчёт analyze.py ({type(e).__name__}: {e})")


# ---------- Telegram ----------

def telegram(token, method, payload, timeout=30, retry_network=True):
    data = post_json(TELEGRAM_URL.format(token=token, method=method), payload,
                     timeout=timeout, retry_network=retry_network, service="Telegram")
    if not data.get("ok"):
        raise ApiError(f"Telegram: {data.get('description', 'запрос отклонён')}")
    return data["result"]


def load_cache():
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    temp = CACHE_FILE.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, CACHE_FILE)
    except OSError as e:
        print(f"Не удалось сохранить кэш chat_id: {e.strerror}", file=sys.stderr)


def find_chat_id(token, bot_name, username):
    """Ищет личный чат по username в getUpdates и ждёт, если человек ещё не написал."""
    bot_id = token.split(":")[0]
    wanted = f"{bot_id}:{username}"
    cache = load_cache()
    if wanted in cache:
        return cache[wanted]
    offset, hinted = None, False
    deadline = time.monotonic() + START_TIMEOUT

    while True:
        payload = {"timeout": 20 if hinted else 0, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            updates = telegram(token, "getUpdates", payload, timeout=40)
        except ApiError as e:
            if e.status == 409:
                raise Fatal("getUpdates занят: у бота включён webhook или запущена другая копия скрипта")
            raise
        # Запоминаем всех написавших: сдвиг offset удаляет обновления на сервере.
        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message", {})
            chat = message.get("chat", {})
            if chat.get("type") == "private" and chat.get("username"):
                cache[f"{bot_id}:{chat['username'].lower()}"] = chat["id"]
        if updates:
            save_cache(cache)
        if wanted in cache:
            return cache[wanted]
        if len(updates) == 100:
            continue
        if not hinted:
            print(f"@{username} пока не писал боту. Откройте https://t.me/{bot_name} "
                  "и нажмите Start (если уже нажимали, отправьте боту любое сообщение). "
                  "Жду, Ctrl+C для отмены.")
            hinted = True
        if time.monotonic() > deadline:
            raise Fatal(f"не дождался сообщения от @{username}")


def connect_telegram(token, username):
    """Проверяет токен и доступность чата. Выполняется до запроса к модели."""
    try:
        bot = telegram(token, "getMe", {})
    except ApiError as e:
        if e.status in (401, 404):
            raise Fatal("Telegram не принял токен бота")
        raise
    for second_try in (False, True):
        chat_id = find_chat_id(token, bot["username"], username)
        try:
            telegram(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
            return chat_id
        except ApiError as e:
            if e.status not in (400, 403) or second_try:
                raise
            cache = load_cache()
            cache.pop(f"{token.split(':')[0]}:{username}", None)
            save_cache(cache)
            print("Сохранённый чат недоступен (бот остановлен или чат удалён).")


# ---------- модель ----------

def meaning(signal_type, stock):
    return {
        "out_of_stock": "товар закончился",
        "low_stock": "товар заканчивается",
        "ads_with_low_stock": "реклама идёт, а товара " + ("нет" if stock == 0 else "мало"),
        "high_drr": "расход на рекламу слишком велик по сравнению с выручкой",
        "ads_no_orders": "реклама тратит деньги, а заказов за последний день нет",
        "orders_drop": "заказы заметно упали по сравнению с обычным уровнем",
    }.get(signal_type, "есть отклонение")


def urgent_signals(product):
    return [s for s in product["signals"] if s["severity"] in ("critical", "warning")]


def plan_actions(signals):
    """Пары (сигнал, совет). Лишний рекламный совет заменяется на None.

    Остаётся один совет по рекламе. «Остановить» всегда сильнее, чем «снизить ставки».
    """
    ads = [s for s in signals if STOP_ADS_RE.search(s["action"]) or TUNE_ADS_RE.search(s["action"])]
    stops = [s for s in ads if STOP_ADS_RE.search(s["action"])]
    keep = min(stops or ads, key=lambda s: AD_PRIORITY.get(s["type"], 9), default=None)
    return [(s, None if s in ads and s is not keep else s["action"]) for s in signals]


def advises_boost(text):
    """True, если советуют увеличить рекламу. «Не увеличивать» допустимо."""
    for clause in CLAUSE_RE.split(text):
        if not ADS_RE.search(clause):
            continue
        for match in BOOST_RE.finditer(clause):
            if not (NOT_BEFORE_RE.search(clause[:match.start()])
                    or NOT_AFTER_RE.match(clause[match.end():])):
                return True
    return False


def validate(answer, products):
    """Возвращает список ошибок. Пустой список значит, что ответ можно отправлять."""
    if not isinstance(answer, dict) or not isinstance(answer.get("items"), list):
        return ["ответ должен быть JSON-объектом с полями headline и items"]

    known = {p["sku"]: p for p in products}
    errors, seen = [], set()

    def check(where, value, no_boost, stop_ads):
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{where}: пустое поле")
            return
        if len(value) > MAX_TEXT:
            errors.append(f"{where}: длиннее {MAX_TEXT} символов")
        rest = value
        for sku in sorted(known, key=len, reverse=True):   # цифры в артикулах разрешены
            rest = re.sub(rf"(?<![\w-]){re.escape(sku)}(?![\w-])", "", rest)
        if NUMBERS_RE.search(rest):
            errors.append(f"{where}: есть числа")
        if no_boost and advises_boost(value):
            errors.append(f"{where}: совет увеличить рекламу, ставки или бюджет недопустим")
        if stop_ads and LOWER_BIDS_RE.search(value):
            errors.append(f"{where}: рекламу нужно остановить, совет про ставки противоречит этому")

    any_risky = False
    for number_, item in enumerate(answer["items"], 1):
        sku = item.get("sku") if isinstance(item, dict) else None
        if not isinstance(sku, str) or not sku.strip():
            errors.append(f"items, элемент {number_}: пустой sku")
            continue
        if sku not in known:
            errors.append(f"артикула «{sku[:60]}» нет в данных")
            continue
        if sku in seen:
            errors.append(f"артикул {sku} повторяется")
            continue
        seen.add(sku)
        signals = urgent_signals(known[sku])
        no_boost = any(s["type"] in NO_BOOST_TYPES for s in signals)
        stop_ads = any(a and STOP_ADS_RE.search(a) for _, a in plan_actions(signals))
        any_risky = any_risky or no_boost
        for field in ("problem", "action"):
            check(f"{sku}, {field}", item.get(field), no_boost, stop_ads)

    errors += [f"пропущен артикул {sku}" for sku in known if sku not in seen]
    any_risky = any(s["type"] in NO_BOOST_TYPES for p in products for s in urgent_signals(p))
    check("headline", answer.get("headline"), any_risky, False)
    return errors


def build_task(products):
    """В запрос не попадают ни метрики, ни факты, ни названия, ни лишние советы."""
    items = []
    for p in products:
        signals = []
        for s, action in plan_actions(urgent_signals(p)):
            entry = {"type": s["type"], "severity": s["severity"],
                     "meaning": meaning(s["type"], p["stock"])}
            if action:
                entry["base_action"] = action
            signals.append(entry)
        items.append({"sku": p["sku"], "status": p["status"], "signals": signals})
    return json.dumps({"products": items}, ensure_ascii=False)


def call_model(key, prompt, contents):
    """Один запрос. Возвращает (разобранный ответ или None, реплика модели или None)."""
    payload = {
        "systemInstruction": {"parts": [{"text": prompt}]},
        "contents": contents,
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": SCHEMA,
        },
    }
    data = post_json(GEMINI_URL, payload, headers={"x-goog-api-key": key},
                     timeout=90, service="Gemini")
    usage = data.get("usageMetadata", {})
    print(f"Gemini: ответ за {data['_elapsed']:.1f} с; токены: "
          f"запрос {usage.get('promptTokenCount', 'н/д')}, "
          f"ответ {usage.get('candidatesTokenCount', 'н/д')}, "
          f"размышления {usage.get('thoughtsTokenCount', 0)}, "
          f"всего {usage.get('totalTokenCount', 'н/д')}")
    try:
        content = data["candidates"][0]["content"]
        text = "".join(p.get("text", "") for p in content["parts"] if not p.get("thought"))
    except (KeyError, IndexError, TypeError, AttributeError):
        return None, None
    try:
        return json.loads(text), content
    except ValueError:
        return None, content


def ask_model(key, prompt, products):
    """Запрос, проверка и один повтор. None, если оба ответа отклонены."""
    task = {"role": "user", "parts": [{"text": build_task(products)}]}
    contents = [task]
    for attempt in (1, 2):
        answer, reply = call_model(key, prompt, contents)
        errors = validate(answer, products)
        if not errors:
            texts = {i["sku"]: (" ".join(i["problem"].split()), " ".join(i["action"].split()))
                     for i in answer["items"]}
            return " ".join(answer["headline"].split()), texts
        print(f"Ответ модели отклонён (попытка {attempt} из 2):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        if attempt == 1:
            fix = {"text": "Ответ отклонён проверкой. Исправь ошибки и верни весь JSON заново:\n"
                           + "\n".join(errors[:30])}
            if reply:
                contents = [task, reply, {"role": "user", "parts": [fix]}]
            else:
                contents = [{"role": "user", "parts": task["parts"] + [fix]}]
    return None


# ---------- сообщение ----------

def esc(text):
    return html.escape(str(text), quote=False)


def number(value, digits=0):
    if value == "n/a":
        return "н/д"
    return f"{float(value):,.{digits}f}".replace(",", " ").replace(".", ",")


def money_line(signal):
    line = f"• {esc(signal['fact'])}"
    if signal["impact"]:
        label = signal["label"].removesuffix(", ₽/день")
        line += f" · {esc(label)}: <b>{number(signal['impact'])} ₽/день</b>"
    return line


def title(product):
    return f"<b>{esc(product['name'][:150])}</b> (<code>{esc(product['sku'][:60])}</code>)"


def product_card(product, text):
    signals = urgent_signals(product)
    lines = [title(product)]
    if text:
        lines.append(esc(text[0]))
    lines += [money_line(s) for s in signals]
    lines += [f"ℹ️ {esc(s['fact'])}" for s in product["signals"] if s["severity"] == "info"]
    if text:
        action = text[1]
    else:
        kept = [a.rstrip(". ") for _, a in plan_actions(signals) if a]
        action = ". ".join(dict.fromkeys(kept)) + "."
    lines.append(f"👉 {esc(action)}")
    return "\n".join(lines)


def header(report, headline, warning):
    t = report["totals"]
    change = t["revenue_change_pct"]
    change = "" if change == "n/a" else f" ({float(change):+.1f}% к прошлому дню)".replace(".", ",")
    lines = [
        f"<b>Итоги дня {report['date_to']:%d.%m.%Y}</b>",
        f"Заказы: {number(t['orders'])}",
        f"Выручка: {number(t['revenue'])} ₽{change}",
        f"Реклама: {number(t['ad_spend'])} ₽, ДРР "
        + ("н/д" if t["drr_pct"] == "n/a" else number(t["drr_pct"], 1) + "%"),
    ]
    if report["date_to"] < date.today() - timedelta(days=1):
        lines.append("⚠️ Данные не свежие: проверьте выгрузку.")
    if warning:
        lines.append(f"⚠️ {warning}")
    lines.append("")
    lines.append(esc(headline))
    return "\n".join(lines)


def tg_length(text):
    """Telegram считает в единицах UTF-16. Теги считаем тоже, с запасом."""
    return len(text.encode("utf-16-le")) // 2


def split_messages(head, sections):
    """Делит только между товарами, заголовок блока не отрывается от товара."""
    messages, current = [], head
    for section_title, cards in sections:
        opened = False
        for card in cards:
            block = card if opened else f"<b>{section_title}</b>\n{card}"
            if tg_length(current) + tg_length(block) + 2 > MESSAGE_LIMIT:
                messages.append(current)
                current = f"<b>{section_title}</b>{' (продолжение)' if opened else ''}\n{card}"
            else:
                current += "\n\n" + block
            opened = True
    messages.append(current)
    return messages


def build_messages(report, key, prompt):
    products = report["products"]
    urgent = [p for p in products if p["status"] in ("critical", "warning")]
    headline, texts, warning = None, {}, ""

    if urgent:
        try:
            if not key:
                raise ApiError("ключ Google AI Studio не задан")
            result = ask_model(key, prompt, urgent)
        except ApiError as e:
            print(f"Модель недоступна. {e}", file=sys.stderr)
            warning = "Сводка без AI: тексты по шаблону."
        else:
            if result:
                headline, texts = result
            else:
                warning = "Сводка без AI: ответ модели не прошёл проверку."

    if not headline:
        critical = sum(p["status"] == "critical" for p in urgent)
        headline = (f"Срочных товаров: {critical}, проверить: {len(urgent) - critical}."
                    if urgent else "Срочных проблем сегодня нет.")

    def cards(status):
        return [product_card(p, texts.get(p["sku"])) for p in products if p["status"] == status]

    notes = ["\n".join([title(p)] + [f"• {esc(s['fact'])} — {esc(s['action'])}" for s in p["signals"]])
             for p in products if p["status"] == "info"]
    sections = [("🔴 Срочно", cards("critical")),
                ("🟡 Проверить", cards("warning")),
                ("🔵 На заметку", notes)]
    return split_messages(header(report, headline, warning), sections)


# ---------- запуск ----------

def ask(prompt, secret=False):
    try:
        return (getpass.getpass if secret else input)(prompt).strip()
    except EOFError:
        raise Fatal(f"нет ввода для «{prompt.strip(': ')}»: задайте переменную окружения или аргумент")


def read_secret(env_name, prompt):
    value = os.environ.get(env_name, "").strip() or ask(prompt, secret=True)
    if value and not re.fullmatch(r"[\x21-\x7e]+", value):
        raise Fatal(f"{env_name}: в значении есть пробелы или посторонние символы")
    return value


def run(args):
    try:
        prompt = PROMPT_FILE.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        raise Fatal(f"не читается {PROMPT_FILE}")

    key = read_secret("GEMINI_API_KEY", "Ключ Google AI Studio: ")
    token = ""
    if not args.dry_run:
        token = read_secret("TELEGRAM_BOT_TOKEN", "Токен Telegram-бота: ")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise Fatal("токен бота должен иметь вид 123456:ABC...")

    path = args.xml or ask("Путь к result.xml [result.xml]: ").strip("\"'") or "result.xml"
    report = load_report(path)

    if args.dry_run:
        messages = build_messages(report, key, prompt)
        for i, message in enumerate(messages, 1):
            print(f"\n----- сообщение {i} из {len(messages)}, {tg_length(message)} симв. -----")
            print(message)
        return

    username = (args.username or ask("Username получателя: ")).lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{3,32}", username):
        raise Fatal("username: латинские буквы, цифры и _, например @ivan_petrov")

    chat_id = connect_telegram(token, username)
    messages = build_messages(report, key, prompt)
    for i, message in enumerate(messages, 1):
        try:
            # Без повтора при обрыве связи: сообщение могло уже уйти.
            telegram(token, "sendMessage",
                     {"chat_id": chat_id, "text": message, "parse_mode": "HTML"},
                     retry_network=False)
        except ApiError as e:
            raise Fatal(f"отправлено {i - 1} из {len(messages)}. {e}")
    print(f"Отправлено сообщений: {len(messages)} для @{username}")


def main():
    parser = argparse.ArgumentParser(description="Сводка из result.xml в Telegram")
    parser.add_argument("--dry-run", action="store_true", help="только показать сообщение")
    parser.add_argument("--xml", help="путь к result.xml")
    parser.add_argument("--username", help="username получателя")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")   # эмодзи в старой консоли Windows
    try:
        run(args)
    except (Fatal, ApiError) as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nОтменено.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
