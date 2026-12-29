import json
import logging
import math
import os
import re
import sys
import time
import html as h
from datetime import datetime, timezone, timedelta

import requests


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


# Каналы скидок: ключ в data/steam_discounts.json ("channels"."0".."3" — стабильные id,
# их менять нельзя) -> диапазон скидок в процентах.
CHANNEL_RANGES = {
    "0": (100, 100),
    "1": (80, 99),
    "2": (50, 79),
    "3": (0, 49),
}
RANGE_TO_CHANNEL = {rng: key for key, rng in CHANNEL_RANGES.items()}


def _parse_range(text):
    """'100' -> (100, 100); '80-99' -> (80, 99); иначе None."""
    m = re.fullmatch(r"\s*(\d+)\s*(?:[-–—]\s*(\d+)\s*)?", text or "")
    if not m:
        return None
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) is not None else lo
    return (lo, hi)


def _load_webhooks(raw):
    """Пары «диапазон=URL» через ';' или перевод строки -> {ключ канала: URL}.

    Пример: '100=https://...;80-99=https://...;50-79=https://...;0-49=https://...'.
    Вебхук привязан к своему диапазону явно, поэтому пустой секрет просто
    отключает свой канал и не сдвигает адреса остальных.
    """
    out = {}
    for part in re.split(r"[;\n]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        rng_text, sep, url_raw = part.partition("=")
        if not sep:
            log.warning("Webhook без диапазона (%s...) пропущен", part[:30])
            continue
        rng = _parse_range(rng_text)
        key = RANGE_TO_CHANNEL.get(rng)
        if key is None:
            log.warning("Webhook с неизвестным диапазоном %r пропущен", rng_text.strip())
            continue
        url = _clean_url(url_raw)
        if not url:
            log.warning("Диапазон %s: URL пустой — канал не обслуживается", rng_text.strip())
            continue
        if key in out:
            log.warning("Диапазон %s указан дважды — беру первый", rng_text.strip())
            continue
        out[key] = url
    return out


WEBHOOKS = _load_webhooks(os.getenv("WEBHOOK_URLS", ""))

# --- Лимиты ---
MAX_PER_RUN = 5
MAX_PER_DAY = 20
SALE_MULTIPLIER = 2
SALE_MIN_SPECIALS = int(os.getenv("SALE_MIN_SPECIALS", "300"))

# --- Фильтры отбора ---
MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "10"))     # глобальный порог скидки, %
MIN_PRICE_RUB = int(os.getenv("MIN_PRICE_RUB", "0"))    # минимальная обычная цена, ₽ (0 — без фильтра)
REQUIRE_CARDS = os.getenv("REQUIRE_CARDS", "0") == "1"  # требовать карточки Steam
ENRICH_LIMIT = int(os.getenv("ENRICH_LIMIT", "20"))     # сколько кандидатов на канал обогащать данными
SEARCH_PAGES = int(os.getenv("SEARCH_PAGES", "20"))     # сколько страниц раздела «Скидки» обходить

# --- Веса оценки бота (сумма = 100) ---
W_DISCOUNT = 30     # размер скидки
W_REVIEWS = 25      # процент положительных отзывов
W_PLAYERS = 15      # онлайн сейчас
W_REV_COUNT = 10    # количество отзывов (уверенность в оценке)
W_PRICE = 10        # цена (дороже — выше балл)
W_ACHIEV = 5        # количество достижений
W_CARDS = 5         # наличие карточек Steam

TZ = timezone(timedelta(hours=3))  # МСК
SEND_PAUSE = float(os.getenv("SEND_PAUSE", "0.6"))  # пауза между сообщениями, с

API_URL = "https://store.steampowered.com/api/featuredcategories/?l=russian&cc=ru"
SEARCH_URL = "https://store.steampowered.com/search/results/"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"
REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
PLAYERS_URL = ("https://api.steampowered.com/"
               "ISteamUserStats/GetNumberOfCurrentPlayers/v1/")

# Файл состояния лежит рядом со скриптом: в bot/steam/data/ — путь привязан
# к самому скрипту, поэтому не зависит от того, из какого каталога запущен бот.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
STATE_FILE = os.path.join(BASE_DIR, "data", "steam_discounts.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discounts_bot")

_details_cache = {}

# Отзывы из строк поиска: {appid: (описание, %, кол-во)} — запасной источник,
# потому что appreviews на серверных IP часто отдаёт заглушку «Welcome to Steam».
_review_fallback = {}


# ---------- Состояние (один файл на все каналы) ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("channels"), dict):
            raise ValueError
        return data
    except (FileNotFoundError, ValueError, TypeError):
        return {"channels": {}}


SEEN_LIMIT = 5000   # сколько последних записей истории хранить на канал


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def ch_load_seen(ch):
    return set(ch.get("seen") or [])


def ch_save_seen(ch, seen):
    ch["seen"] = sorted(seen)[-SEEN_LIMIT:]


def ch_load_quota(ch):
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    if ch.get("quota_date") == today:
        return int(ch.get("quota_sent", 0))
    return 0


def ch_save_quota(ch, sent):
    ch["quota_date"] = datetime.now(TZ).strftime("%Y-%m-%d")
    ch["quota_sent"] = sent


# ---------- Разбор отзывов из строк поиска ----------

def parse_review_tooltip(text):
    """'Крайне положительные<br>97% из 94,530 обзоров...' → (описание, %, кол-во)."""
    if not text:
        return None
    raw = h.unescape(text)
    m = re.search(r"(\d+)\s*%", raw)
    if not m:
        return None
    pct = int(m.group(1))
    cnt = 0
    m2 = re.search(r"из\s*([\d\s,.]+)\s*обзор", raw)
    if m2:
        digits = re.sub(r"[^\d]", "", m2.group(1))
        cnt = int(digits) if digits else 0
    desc = re.split(r"<", raw)[0].strip()
    return desc, pct, cnt


# ---------- Запросы к Steam ----------

def fetch_specials():
    """Витрина Steam: блок specials из featuredcategories."""
    r = requests.get(API_URL, timeout=30)
    r.raise_for_status()
    data = r.json()
    return (data.get("specials") or {}).get("items") or []


def _price_to_cents(text):
    """'849,50 руб' → 84950; '1350 руб' → 135000; 'Бесплатно' → 0."""
    if not text:
        return None
    t = text.strip()
    if "бесплатно" in t.lower():
        return 0
    digits = re.sub(r"[^\d,]", "", t)
    if not digits:
        return None
    if "," in digits:
        whole, frac = digits.rsplit(",", 1)
        whole = re.sub(r"\D", "", whole) or "0"
        frac = (re.sub(r"\D", "", frac) + "00")[:2]
        return int(whole) * 100 + int(frac)
    return int(digits) * 100


def fetch_search_specials():
    """Раздел «Скидки» в поиске Steam: до SEARCH_PAGES страниц по 50 игр.

    Ответ json=1 содержит результаты в results_html — парсим строки поиска:
    оттуда же берём рейтинг обзоров (запасной источник против блокировки appreviews).
    """
    items = []
    for page in range(SEARCH_PAGES):
        start = page * 50
        try:
            r = requests.get(
                SEARCH_URL,
                params={"query": "", "specials": "1", "category1": "998",
                        "l": "russian", "cc": "ru", "start": str(start),
                        "count": "50", "json": "1", "infinite": "1"},
                timeout=30)
            r.raise_for_status()
            body = r.json().get("results_html") or ""
        except Exception:
            log.warning("Раздел «Скидки»: страница %d недоступна", page + 1)
            continue

        rows = 0
        existing_ids = {it.get("id") for it in items}
        for block in re.split(r"<a href=", body)[1:]:
            m_id = re.search(r'data-ds-appid="(\d+)"', block)
            if not m_id:
                continue
            rows += 1
            appid = int(m_id.group(1))

            m_score = re.search(r'data-tooltip-html="([^"]*)"', block)
            review = parse_review_tooltip(m_score.group(1)) if m_score else None
            if review:
                _review_fallback[appid] = review

            if appid in existing_ids:
                continue
            existing_ids.add(appid)

            m_title = re.search(r"<span class=\"title\">(.*?)</span>", block)
            m_img = re.search(r'<img src="([^"]+)"', block)
            m_pct = re.search(r'data-discount="(\d+)"', block)
            m_final = re.search(r"<div class=\"discount_final_price\">([^<]*)</div>", block)
            m_orig = re.search(r"<div class=\"discount_original_price\">([^<]*)</div>", block)

            item = {
                "id": appid,
                "name": h.unescape(m_title.group(1)).strip() if m_title else "",
                "header_image": h.unescape(m_img.group(1)) if m_img else "",
                "large_capsule_image": h.unescape(m_img.group(1)) if m_img else "",
            }
            if m_pct:
                item["discount_percent"] = int(m_pct.group(1))
                if m_final:
                    item["final_price"] = _price_to_cents(m_final.group(1))
                if m_orig:
                    item["original_price"] = _price_to_cents(m_orig.group(1))
            items.append(item)

        log.info("Раздел «Скидки»: страница %d — %d игр", page + 1, rows)
        if rows < 50:
            break
        time.sleep(0.5)
    return items


def fetch_all_discounts():
    """Объединяет витрину и раздел «Скидки» без дублей по AppID."""
    items = []
    storefront_count = 0

    try:
        items = fetch_specials()
        storefront_count = len(items)
        log.info("Витрина: %d игр со скидками", storefront_count)
    except Exception:
        log.warning("Витрина недоступна — работаем только по разделу «Скидки»")

    try:
        search_items = fetch_search_specials()
    except Exception:
        search_items = []
        log.warning("Раздел «Скидки» недоступен")

    seen_ids = {it.get("id") for it in items if it.get("id")}
    for it in search_items:
        if it.get("id") and it["id"] not in seen_ids:
            items.append(it)

    log.info("Всего уникальных игр со скидками: %d", len(items))
    return items, storefront_count


def fetch_details(appid):
    """Описание, жанры, достижения, дата релиза, категории (карточки). Кешируется."""
    if appid in _details_cache:
        return _details_cache[appid]
    try:
        r = requests.get(DETAILS_URL,
                         params={"appids": appid, "cc": "ru", "l": "russian"},
                         timeout=30)
        r.raise_for_status()
        data = (r.json() or {}).get(str(appid), {})
        info = data.get("data") or {}
    except Exception:
        log.warning("appdetails: не удалось получить данные для %s", appid)
        info = {}
    _details_cache[appid] = info
    time.sleep(0.3)
    return info


def fetch_reviews(appid):
    """Сводка отзывов. Если appreviews отдал заглушку — берём из строк поиска."""
    try:
        r = requests.get(REVIEWS_URL.format(appid=appid),
                         params={"json": "1", "num_per_page": "0",
                                 "l": "russian", "purchase_type": "all"},
                         timeout=30)
        r.raise_for_status()
        summary = r.json().get("query_summary") or {}
        if summary.get("total_reviews"):
            return summary
    except Exception:
        pass
    fb = _review_fallback.get(appid)
    if fb:
        desc, pct, count = fb
        return {"review_score_desc": desc,
                "total_positive": round(pct / 100.0 * count),
                "total_reviews": count}
    return {}


def fetch_players(appid):
    """Сколько людей в игре прямо сейчас. None — если статистика недоступна."""
    try:
        r = requests.get(PLAYERS_URL, params={"appid": appid}, timeout=30)
        r.raise_for_status()
        return int(r.json()["response"].get("player_count", 0))
    except Exception:
        return None


def enrich(items):
    """Догружает подробности, отзывы и он-лайн; дозаполняет цены из appdetails."""
    for it in items:
        appid = it.get("id")
        if not appid:
            it["_details"], it["_reviews"], it["_players"] = {}, {}, None
            continue

        it["_details"] = fetch_details(appid)
        it["_reviews"] = fetch_reviews(appid)
        it["_players"] = fetch_players(appid)

        details = it["_details"]

        # Игры из раздела «Скидки» приходят без цен — добираем из appdetails
        if not it.get("final_price") and not it.get("original_price"):
            po = details.get("price_overview") or {}
            if po.get("final") is not None:
                it["original_price"] = po.get("initial")
                it["final_price"] = po.get("final")
                it["discount_percent"] = po.get("discount_percent",
                                                it.get("discount_percent"))

        if not it.get("name"):
            it["name"] = details.get("name") or "Без названия"

        # Нет цены в appdetails — не игра с прайсом, отбрасываем позже
        if not it.get("final_price"):
            it["_no_price"] = True
    return items


# ---------- Системные требования ----------

def _strip_html(s):
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</li>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = h.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def parse_requirements(min_html):
    """HTML минимальных требований → {'os','cpu','ram','gpu','disk'}."""
    if not min_html:
        return {}
    req = {}
    for line in (l.strip() for l in _strip_html(min_html).split("\n")):
        if not line:
            continue
        if line.startswith("ОС:") and "os" not in req:
            req["os"] = line.split(":", 1)[1].strip()
        elif line.startswith("Процессор") and "cpu" not in req:
            req["cpu"] = line.split(":", 1)[1].strip()
        elif line.startswith("Оперативная память") and "ram" not in req:
            req["ram"] = line.split(":", 1)[1].strip()
        elif line.startswith("Видеокарта") and "gpu" not in req:
            req["gpu"] = line.split(":", 1)[1].strip()
        elif line.startswith("Место на диске") and "disk" not in req:
            req["disk"] = line.split(":", 1)[1].strip()
    return req


# ---------- Оценка бота ----------

def _has_cards(details):
    for cat in details.get("categories") or []:
        if cat.get("id") == 29 or "коллекционные" in (cat.get("description") or "").lower():
            return True
    return False


def compute_score(it):
    """Итоговая оценка 0–100 по совокупности критериев (веса — наверху файла)."""
    details = it.get("_details") or {}
    reviews = it.get("_reviews") or {}

    # 1. Скидка: 0–100%
    discount = min((it.get("discount_percent") or 0), 100)

    # 2. Отзывы: процент позитивных; при отсутствии — нейтральные 50%
    total = reviews.get("total_reviews") or 0
    positive = reviews.get("total_positive") or 0
    reviews_pct = (positive / total * 100) if total else 50.0

    # 3. Онлайн: логарифмическая шкала, 100 000+ игроков = максимум
    players = it.get("_players")
    if players is None:
        players_score = 40.0  # нет данных — чуть ниже среднего
    else:
        players_score = min(math.log10(players + 1) / 5.0, 1.0) * 100

    # 4. Количество отзывов: уверенность в оценке качества
    rev_count_score = min(math.log10(total + 1) / 4.0, 1.0) * 100  # 10 000+ = максимум

    # 5. Цена: дороже игра — выше балл (ориентир: 2000 ₽ = максимум)
    price_rub = _price_rub(it)
    if price_rub > 0:
        price_score = min(math.log10(price_rub + 1) / math.log10(2001), 1.0) * 100
    else:
        price_score = 0.0

    # 6. Достижения: до 100 штук
    try:
        ach = details["achievements"]["total"]
        ach_score = min(ach, 100)
    except (KeyError, TypeError):
        ach_score = 0.0

    # 7. Карточки Steam: бонус 0/100
    cards_score = 100.0 if _has_cards(details) else 0.0

    score = (
        W_DISCOUNT * discount / 100
        + W_REVIEWS * reviews_pct / 100
        + W_PLAYERS * players_score / 100
        + W_REV_COUNT * rev_count_score / 100
        + W_PRICE * price_score / 100
        + W_ACHIEV * ach_score / 100
        + W_CARDS * cards_score / 100
    )
    score = min(score, 100.0)
    it["_score_components"] = {
        "discount": discount, "reviews_pct": reviews_pct,
        "players": players, "cards": cards_score > 0,
    }
    return score


# ---------- Форматирование и карточка ----------

def _fmt_num(n):
    return f"{n:,}".replace(",", " ") if isinstance(n, int) else "нет данных"


def _fmt_price(value):
    try:
        rub = int(value) / 100
    except (TypeError, ValueError):
        return ""
    s = f"{rub:.2f}".rstrip("0").rstrip(".")
    return f"{s} ₽"


def _price_rub(it):
    try:
        return int(it.get("original_price") or 0) / 100
    except (TypeError, ValueError):
        return 0


def _short(s, limit=90):
    s = (s or "").strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def build_embed(it):
    percent = it.get("discount_percent", 0)
    old = _fmt_price(it.get("original_price"))
    new = _fmt_price(it.get("final_price"))

    details = it.get("_details", {})
    reviews = it.get("_reviews", {})
    players = it.get("_players")
    score = min(it.get("_score", 0.0), 100.0)
    comp = it.get("_score_components", {})

    # Ссылка на страницу игры в Steam
    url = f"https://store.steampowered.com/app/{it.get('id')}/"

    # Строка цены
    if old and new:
        price_line = f"~~{old}~~ {new} • скидка −{percent}%"
    elif new:
        price_line = f"{new} • скидка −{percent}%"
    else:
        price_line = f"скидка −{percent}%"

    # Отзывы: описание + процент из числа положительных
    summary = (reviews.get("review_score_desc") or "").strip()
    total_reviews = reviews.get("total_reviews") or 0
    positive = reviews.get("total_positive") or 0
    if summary and total_reviews:
        pct = round(positive / total_reviews * 100)
        reviews_text = f"{summary} — {pct}% из {_fmt_num(total_reviews)}"
    elif summary:
        reviews_text = summary
    else:
        reviews_text = "Нет отзывов"

    # Играют сейчас
    players_text = _fmt_num(players) if players is not None else "нет данных"

    # Карточки Steam
    cards_text = "есть 🃏" if comp.get("cards") else "нет"

    # Достижения
    try:
        achievements = str(details["achievements"]["total"])
    except (KeyError, TypeError):
        achievements = "нет данных"

    # Релиз
    try:
        release = details["release_date"]["date"] or "нет данных"
    except (KeyError, TypeError):
        release = "нет данных"

    # Издатель
    publishers = ", ".join(details.get("publishers") or []) or "нет данных"

    # Жанры
    genres = ", ".join(g.get("description", "") for g in details.get("genres") or [])
    if not genres:
        genres = "нет данных"

    # Системные требования (минимальные)
    req = parse_requirements((details.get("pc_requirements") or {}).get("minimum"))

    # Все метрики — простыми строками «название: значение» в описании.
    # Так список идёт подряд и не разъезжается на колонки.
    descr = (f"🔥 **{price_line}**\n"
             f"🤖 **Оценка бота: {score:.1f}/100**\n"
             f"👍 Отзывы: {reviews_text}\n"
             f"👤 Играют сейчас: {players_text}\n"
             f"🃏 Карточки: {cards_text}\n"
             f"🏆 Достижений: {achievements}\n"
             f"📅 Релиз: {release}\n"
             f"🏢 Издатель: {_short(publishers)}\n"
             f"🧩 Жанры: {_short(genres)}\n"
             f"💻 ОС: {_short(req.get('os', 'нет данных'))}\n"
             f"⚙️ Процессор: {_short(req.get('cpu', 'нет данных'))}\n"
             f"🧠 ОЗУ: {_short(req.get('ram', 'нет данных'))}\n"
             f"🎮 Видеокарта: {_short(req.get('gpu', 'нет данных'))}\n"
             f"💾 Место на диске: {_short(req.get('disk', 'нет данных'))}\n\n"
             f"{(details.get('short_description') or '').strip()[:900]}\n\n"
             f"🔗 [Открыть страницу игры в Steam]({url})")

    embed = {
        "title": it.get("name", "Без названия"),
        "url": url,
        "description": descr[:4096],
        "color": 0x1B1F22,
        "footer": {"text": "Steam"},
    }
    img = it.get("header_image") or it.get("large_capsule_image")
    if img:
        embed["image"] = {"url": img}
    return embed


def build_embeds(items):
    return [build_embed(it) for it in items]


def send(url, embeds):
    # одна карточка — одно сообщение, с паузой между сообщениями
    for i, e in enumerate(embeds):
        if i:
            time.sleep(SEND_PAUSE)
        r = requests.post(url, json={"embeds": [e]}, timeout=30)
        r.raise_for_status()


# ---------- Каналы ----------

def process_channel(key, url, all_items, max_per_run, max_per_day, state):
    """Обработка канала key (ключ CHANNEL_RANGES, он же ключ в state)."""
    ch = state["channels"].setdefault(key, {})
    seen = ch_load_seen(ch)

    min_pct, max_pct = CHANNEL_RANGES[key]
    channel_items = [
        it for it in all_items
        if it.get("discount_percent") is not None
        and min_pct <= it["discount_percent"] <= max_pct
    ]
    fresh = [it for it in channel_items if str(it.get("id")) not in seen]

    sent_today = ch_load_quota(ch)
    remaining_today = max_per_day - sent_today
    log.info("Канал #%s (%d–%d%%): отправлено сегодня %d, осталось %d, новых %d",
             key, min_pct, max_pct, sent_today, remaining_today, len(fresh))

    if remaining_today <= 0:
        log.info("Канал #%s: дневной лимит исчерпан", key)
        return 0

    if not fresh:
        log.info("Канал #%s: новых скидок в диапазоне нет", key)
        return 0

    # Грубая сортировка по скидке — отбираем пул для обогащения
    fresh.sort(key=lambda it: it.get("discount_percent") or 0, reverse=True)
    pool = fresh[:ENRICH_LIMIT]
    enrich(pool)

    # Отбрасываем позиции без цены и фильтруем по минимальной цене
    pool = [it for it in pool if not it.get("_no_price")]
    if MIN_PRICE_RUB > 0:
        pool = [it for it in pool if _price_rub(it) >= MIN_PRICE_RUB]

    # Процент мог уточниться после обогащения — перепроверяем диапазон канала
    pool = [it for it in pool
            if min_pct <= (it.get("discount_percent") or 0) <= max_pct]

    # Фильтр «только игры с карточками» — когда данные уже загружены
    if REQUIRE_CARDS:
        pool = [it for it in pool if _has_cards(it.get("_details") or {})]
        if not pool:
            log.info("Канал #%s: игр с карточками в пуле нет", key)
            return 0

    if not pool:
        log.info("Канал #%s: после фильтров кандидатов не осталось", key)
        return 0

    for it in pool:
        it["_score"] = compute_score(it)

    # Итоговая сортировка — по оценке бота (скидка + отзывы + онлайн + цена + ...)
    pool.sort(key=lambda it: it.get("_score", 0), reverse=True)
    best = pool[0].get("_score", 0)
    log.info("Канал #%s: обогащено %d кандидатов, лучшая оценка %.1f",
             key, len(pool), best)

    take = min(max_per_run, remaining_today, len(pool))
    batch = pool[:take]

    # История и лимит сохраняются после КАЖДОЙ успешной отправки:
    # если очередная карточка не ушла, уже отправленные не продублируются.
    sent_now = 0
    for it in batch:
        if sent_now:
            time.sleep(SEND_PAUSE)
        send(url, [build_embed(it)])
        seen.add(str(it["id"]))
        sent_now += 1
        ch_save_seen(ch, seen)
        ch_save_quota(ch, sent_today + sent_now)
        save_state(state)

    log.info("Канал #%s: отправлено %d, в очереди ещё %d",
             key, sent_now, len(fresh) - sent_now)
    return sent_now


def _passes_global_filters(it):
    percent = it.get("discount_percent")
    if percent is not None and percent < MIN_DISCOUNT:
        return False
    if not it.get("id"):
        return False
    if MIN_PRICE_RUB > 0 and it.get("original_price") is not None:
        if _price_rub(it) < MIN_PRICE_RUB:
            return False
    return True


def job():
    if not WEBHOOKS:
        log.error("Нет WEBHOOK_URLS — проверь секреты!")
        sys.exit(1)

    try:
        items, storefront_count = fetch_all_discounts()

        sale = storefront_count >= SALE_MIN_SPECIALS
        if sale:
            log.info("Похоже, идёт распродажа (%d >= %d) — лимиты x%d",
                     storefront_count, SALE_MIN_SPECIALS, SALE_MULTIPLIER)

        max_per_run = MAX_PER_RUN * (SALE_MULTIPLIER if sale else 1)
        max_per_day = MAX_PER_DAY * (SALE_MULTIPLIER if sale else 1)

        filtered = [it for it in items if _passes_global_filters(it)]
        log.info("После глобальных фильтров (скидка %d%%+, цена %d ₽+): %d",
                 MIN_DISCOUNT, MIN_PRICE_RUB, len(filtered))

        state = load_state()
        total = 0
        for key in CHANNEL_RANGES:
            url = WEBHOOKS.get(key)
            if not url:
                log.warning("Канал #%s (%d–%d%%): вебхук не задан — пропуск",
                            key, *CHANNEL_RANGES[key])
                continue
            total += process_channel(key, url, filtered,
                                     max_per_run, max_per_day, state)

        if total == 0:
            log.info("Ни в один канал отправок не было")
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
