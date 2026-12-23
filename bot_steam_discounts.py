
import html
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


def _load_webhooks(raw):
    urls = []
    for part in re.split(r"[,\n]+", raw or ""):
        url = _clean_url(part)
        if url and url not in urls:
            urls.append(url)
    return urls


WEBHOOKS = _load_webhooks(os.getenv("WEBHOOK_URLS", ""))

# --- Лимиты ---
MAX_PER_RUN = 5
MAX_PER_DAY = 20
SALE_MULTIPLIER = 2
SALE_MIN_SPECIALS = int(os.getenv("SALE_MIN_SPECIALS", "300"))

# --- Обход раздела «Скидки» в поиске Steam ---
SEARCH_PAGES = int(os.getenv("SEARCH_PAGES", "20"))  # сколько страниц сканировать
SEARCH_PER_PAGE = 50                                  # игр на страницу (максимум Steam)

# --- Фильтры отбора ---
MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "10"))     # глобальный порог скидки, %
MIN_PRICE_RUB = int(os.getenv("MIN_PRICE_RUB", "0"))    # минимальная обычная цена, ₽ (0 — без фильтра)
REQUIRE_CARDS = os.getenv("REQUIRE_CARDS", "0") == "1"  # требовать карточки Steam
ENRICH_LIMIT = int(os.getenv("ENRICH_LIMIT", "20"))     # сколько кандидатов на канал обогащать данными

# --- Веса оценки бота (сумма = 100) ---
W_DISCOUNT = 30     # размер скидки
W_REVIEWS = 25      # процент положительных отзывов
W_PLAYERS = 15      # онлайн сейчас
W_REV_COUNT = 10    # количество отзывов (уверенность в оценке)
W_PRICE = 10        # цена (дороже — выше балл)
W_ACHIEV = 5        # количество достижений
W_CARDS = 5         # наличие карточек Steam

TZ = timezone(timedelta(hours=3))  # МСК

API_URL = "https://store.steampowered.com/api/featuredcategories/?l=russian&cc=ru"
SEARCH_URL = "https://store.steampowered.com/search/results/"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"
REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
PLAYERS_URL = ("https://api.steampowered.com/"
               "ISteamUserStats/GetNumberOfCurrentPlayers/v1/")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/120.0 Safari/537.36")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discounts_bot")

_details_cache = {}


# ---------- Хранилище истории и лимитов ----------

def channel_files(idx):
    return (f"seen_steam_discounts_{idx}.json",
            f"steam_daily_quota_{idx}.json")


def load_seen(path):
    try:
        with open(path, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def save_seen(path, seen):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


def load_quota(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") == datetime.now(TZ).strftime("%Y-%m-%d"):
            return int(data.get("sent", 0))
    except (FileNotFoundError, ValueError, TypeError):
        pass
    return 0


def save_quota(path, sent):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": datetime.now(TZ).strftime("%Y-%m-%d"), "sent": sent}, f)


# ---------- Запросы к Steam ----------

def fetch_specials():
    r = requests.get(API_URL, timeout=30)
    r.raise_for_status()
    data = r.json()
    return (data.get("specials") or {}).get("items") or []


_ROW_RE = re.compile(
    r'<a href="https://store\.steampowered\.com/app/(\d+)[^"]*"[^>]*>(.*?)</a>',
    re.S)
_TITLE_RE = re.compile(r'<span class="title">(.*?)</span>', re.S)
_DISCOUNT_RE = re.compile(r'<span>-(\d+)%</span>')
_IMG_RE = re.compile(r'<img src="([^"]+)"')


def fetch_search_specials(max_pages):
    """Парсит раздел «Скидки» в поиске Steam: до max_pages страниц по 50 игр."""
    items = []
    seen = set()

    for page in range(max_pages):
        start = page * SEARCH_PER_PAGE
        try:
            r = requests.get(
                SEARCH_URL,
                params={
                    "query": "",
                    "start": start,
                    "count": SEARCH_PER_PAGE,
                    "dynamic_data": "",
                    "sort_by": "_ASC",
                    "supportedlang": "russian",
                    "specials": "1",
                    "cc": "ru",
                    "l": "russian",
                    "infinite": "1",
                },
                headers={"User-Agent": USER_AGENT},
                timeout=30)
            r.raise_for_status()
            page_html = r.json().get("results_html") or ""
        except Exception:
            log.warning("Поиск «Скидки»: страница %d не получена", page + 1)
            continue

        rows = _ROW_RE.findall(page_html)
        if not rows:
            log.info("Поиск «Скидки»: страница %d пуста — результаты кончились", page + 1)
            break

        new_count = 0
        for appid, inner in rows:
            if appid in seen:
                continue
            seen.add(appid)

            m_title = _TITLE_RE.search(inner)
            m_disc = _DISCOUNT_RE.search(inner)
            m_img = _IMG_RE.search(inner)
            title = html.unescape(m_title.group(1)).strip() if m_title else ""
            discount = int(m_disc.group(1)) if m_disc else 0
            img = m_img.group(1) if m_img else ""
            if img.startswith("//"):
                img = "https:" + img

            if not title or discount <= 0:
                continue

            items.append({
                "id": appid,
                "name": title,
                "discount_percent": discount,
                "header_image": img,
                "large_capsule_image": img,
                "original_price": None,   # дозаполнится из appdetails при обогащении
                "final_price": None,
            })
            new_count += 1

        log.info("Поиск «Скидки»: страница %d — строк %d, новых игр %d",
                 page + 1, len(rows), new_count)
        time.sleep(0.5)  # пауза между страницами — бережём Steam

    return items


def fetch_all_discounts():
    """Объединяет витрину (featuredcategories) и раздел «Скидки» из поиска."""
    merged = {}

    try:
        specials = fetch_specials()
        log.info("Витрина Steam (featuredcategories): %d игр", len(specials))
        for it in specials:
            if it.get("id"):
                merged[str(it["id"])] = it
    except Exception:
        log.warning("Витрина Steam недоступна — работаем только с поиском")

    try:
        search_items = fetch_search_specials(SEARCH_PAGES)
        log.info("Раздел «Скидки» (%d стр.): %d игр", SEARCH_PAGES, len(search_items))
        for it in search_items:
            merged.setdefault(str(it["id"]), it)
    except Exception:
        log.warning("Раздел «Скидки» недоступен — работаем только с витриной")

    result = list(merged.values())
    log.info("Всего уникальных игр со скидками: %d", len(result))
    return result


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
    """Сводка отзывов: описание («Очень положительные»), число отзывов и позитивных."""
    try:
        r = requests.get(REVIEWS_URL.format(appid=appid),
                         params={"json": "1", "num_per_page": "0",
                                 "l": "russian", "purchase_type": "all"},
                         timeout=30)
        r.raise_for_status()
        return r.json().get("query_summary") or {}
    except Exception:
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

        # Игры из поиска приходят без цен — добираем из appdetails
        if it.get("final_price") is None:
            po = it["_details"].get("price_overview") or {}
            if po:
                it["original_price"] = po.get("initial", it.get("original_price"))
                it["final_price"] = po.get("final")
                if po.get("discount_percent"):
                    it["discount_percent"] = po["discount_percent"]
    return items


# ---------- Оценка бота ----------

def _has_cards(details):
    for cat in details.get("categories") or []:
        if cat.get("id") == 29 or "коллекционные" in (cat.get("description") or "").lower():
            return True
    return False


def compute_score(it):
    """Итоговая оценка 0-100 по совокупности критериев (веса - наверху файла)."""
    details = it.get("_details") or {}
    reviews = it.get("_reviews") or {}

    # 1. Скидка: 0-100%
    discount = min((it.get("discount_percent") or 0), 100)

    # 2. Отзывы: процент позитивных; при отсутствии - нейтральные 50%
    total = reviews.get("total_reviews") or 0
    positive = reviews.get("total_positive") or 0
    reviews_pct = (positive / total * 100) if total else 50.0

    # 3. Онлайн: логарифмическая шкала, 100 000+ игроков = максимум
    players = it.get("_players")
    if players is None:
        players_score = 40.0  # нет данных - чуть ниже среднего
    else:
        players_score = min(math.log10(players + 1) / 5.0, 1.0) * 100

    # 4. Количество отзывов: уверенность в оценке качества
    rev_count_score = min(math.log10(total + 1) / 4.0, 1.0) * 100  # 10 000+ отзывов = максимум

    # 5. Цена: дороже игра - выше балл (ориентир: 2000 руб = максимум)
    try:
        price_rub = int(it.get("original_price") or 0) / 100
    except (TypeError, ValueError):
        price_rub = 0
    price_score = min(math.log10(price_rub + 1) / math.log10(2001), 1.0) * 100 if price_rub > 0 else 0.0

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
    it["_score_components"] = {
        "discount": discount, "reviews_pct": reviews_pct,
        "players": players, "cards": cards_score > 0,
    }
    return min(score, 100.0)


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


def build_embed(it):
    percent = it.get("discount_percent", 0)
    old = _fmt_price(it.get("original_price"))
    new = _fmt_price(it.get("final_price"))

    details = it.get("_details", {})
    reviews = it.get("_reviews", {})
    players = it.get("_players")
    score = min(it.get("_score", 0.0), 100.0)  # страховка: не больше 100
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

    # Отзывы
    summary = (reviews.get("review_score_desc") or "").strip()
    total_reviews = reviews.get("total_reviews")
    if summary and total_reviews:
        reviews_text = f"{summary} ({_fmt_num(total_reviews)})"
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

    # Жанры
    genres = ", ".join(g.get("description", "") for g in details.get("genres") or [])
    if not genres:
        genres = "нет данных"

    # Описание: цена, оценка и видимая ссылка на игру
    descr = (f"🔥 **{price_line}**\n"
             f"🤖 **Оценка бота: {score:.1f}/100**\n\n"
             f"{(details.get('short_description') or '').strip()[:900]}\n\n"
             f"🔗 [Открыть страницу игры в Steam]({url})")

    return {
        "title": it.get("name", "Без названия"),
        "url": url,
        "description": descr,
        "color": 0x1B1F22,
        "fields": [
            {"name": "👍 Отзывы", "value": reviews_text, "inline": True},
            {"name": "👤 Играют сейчас", "value": players_text, "inline": True},
            {"name": "🃏 Карточки", "value": cards_text, "inline": True},
            {"name": "🏆 Достижения", "value": achievements, "inline": True},
            {"name": "📅 Релиз", "value": str(release), "inline": True},
            # Пустышка добивает второй ряд до трёх колонок -
            # без неё Discord иногда перемешивает сетку
            {"name": "\u200b", "value": "\u200b", "inline": True},
            {"name": "🎮 Жанры", "value": genres, "inline": False},
        ],
        "footer": {"text": "Steam"},
        # Обложка добавляется ниже, только если URL есть
    }


def build_embeds(items):
    embeds = []
    for it in items:
        embed = build_embed(it)
        img = it.get("header_image") or it.get("large_capsule_image")
        if img:
            embed["image"] = {"url": img}
        embeds.append(embed)
    return embeds


def send(url, embeds):
    r = requests.post(url, json={"embeds": embeds}, timeout=30)
    r.raise_for_status()


# ---------- Каналы ----------

def get_channel_discount_range(idx):
    """0 - 100%, 1 - 80-99%, 2 - 50-79%, 3 - до 49%."""
    if idx == 0:
        return (100, 100)
    elif idx == 1:
        return (80, 99)
    elif idx == 2:
        return (50, 79)
    elif idx == 3:
        return (0, 49)
    return (0, 100)


def process_channel(idx, url, all_items, max_per_run, max_per_day):
    seen_path, quota_path = channel_files(idx)
    seen = load_seen(seen_path)

    min_pct, max_pct = get_channel_discount_range(idx)
    channel_items = [
        it for it in all_items
        if min_pct <= (it.get("discount_percent") or 0) <= max_pct
    ]
    fresh = [it for it in channel_items if str(it["id"]) not in seen]

    sent_today = load_quota(quota_path)
    remaining_today = max_per_day - sent_today
    log.info("Канал #%d (%d-%d%%): отправлено сегодня %d, осталось %d, новых %d",
             idx + 1, min_pct, max_pct, sent_today, remaining_today, len(fresh))

    if remaining_today <= 0:
        log.info("Канал #%d: дневной лимит исчерпан", idx + 1)
        save_quota(quota_path, sent_today)
        save_seen(seen_path, seen)
        return 0

    if not fresh:
        log.info("Канал #%d: новых скидок в диапазоне нет", idx + 1)
        save_quota(quota_path, sent_today)
        save_seen(seen_path, seen)
        return 0

    # Грубая сортировка по скидке - отбираем пул для обогащения
    fresh.sort(key=lambda it: it.get("discount_percent", 0), reverse=True)
    pool = fresh[:ENRICH_LIMIT]
    enrich(pool)
    for it in pool:
        it["_score"] = compute_score(it)

    # Фильтр "только игры с карточками" - после обогащения, когда данные известны
    if REQUIRE_CARDS:
        pool = [it for it in pool if _has_cards(it.get("_details") or {})]
        if not pool:
            log.info("Канал #%d: игр с карточками в пуле нет", idx + 1)
            save_quota(quota_path, sent_today)
            save_seen(seen_path, seen)
            return 0

    # Итоговая сортировка - по оценке бота (скидка + отзывы + онлайн + цена + ...)
    pool.sort(key=lambda it: it.get("_score", 0), reverse=True)
    best = pool[0].get("_score", 0)
    log.info("Канал #%d: обогащено %d кандидатов, лучшая оценка %.1f",
             idx + 1, len(pool), best)

    take = min(max_per_run, remaining_today, len(pool))
    batch = pool[:take]

    send(url, build_embeds(batch))

    save_seen(seen_path, seen | {str(it["id"]) for it in batch})
    save_quota(quota_path, sent_today + take)
    log.info("Канал #%d: отправлено %d, в очереди ещё %d",
             idx + 1, take, len(fresh) - take)
    return take


def _passes_global_filters(it):
    percent = it.get("discount_percent") or 0
    if percent < MIN_DISCOUNT:
        return False
    if not it.get("id"):
        return False
    if MIN_PRICE_RUB > 0:
        # Цена приходит уже после обогащения; до него фильтр пропускает,
        # а в канале из пула отсеются уже с реальными ценами
        try:
            price_rub = int(it.get("original_price") or 0) / 100
        except (TypeError, ValueError):
            price_rub = 0
        if price_rub < MIN_PRICE_RUB:
            return False
    return True


def job():
    if not WEBHOOKS:
        log.error("Нет WEBHOOK_URLS - проверь секреты!")
        sys.exit(1)

    try:
        items, specials_count = fetch_all_discounts()
        log.info("Игр со скидками в выдаче Steam: %d", len(items))

        # Распродажу определяем только по витрине featuredcategories:
        # в поиске «Скидки» и в обычный день бывают сотни позиций
        sale = specials_count >= SALE_MIN_SPECIALS
        if sale:
            log.info("Похоже, идёт распродажа (витрина: %d >= %d) - лимиты x%d",
                     specials_count, SALE_MIN_SPECIALS, SALE_MULTIPLIER)

        max_per_run = MAX_PER_RUN * (SALE_MULTIPLIER if sale else 1)
        max_per_day = MAX_PER_DAY * (SALE_MULTIPLIER if sale else 1)

        filtered = [it for it in items if _passes_global_filters(it)]
        log.info("После глобальных фильтров (скидка %d%%+): %d",
                 MIN_DISCOUNT, len(filtered))

        total = 0
        for idx, url in enumerate(WEBHOOKS):
            total += process_channel(idx, url, filtered, max_per_run, max_per_day)

        if total == 0:
            log.info("Ни в один канал отправок не было")
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
