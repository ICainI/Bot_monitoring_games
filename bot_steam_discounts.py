import json
import logging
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

MAX_PER_RUN = 5
MAX_PER_DAY = 20
SALE_MULTIPLIER = 2

SALE_MIN_SPECIALS = int(os.getenv("SALE_MIN_SPECIALS", "300"))

TZ = timezone(timedelta(hours=3))  # МСК

API_URL = "https://store.steampowered.com/api/featuredcategories/?l=russian&cc=ru"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"
REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
PLAYERS_URL = ("https://api.steampowered.com/"
               "ISteamUserStats/GetNumberOfCurrentPlayers/v1/")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discounts_bot")

# Кеш подробностей игр в рамках одного прогона
_details_cache = {}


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


def fetch_specials():
    r = requests.get(API_URL, timeout=30)
    r.raise_for_status()
    data = r.json()
    return (data.get("specials") or {}).get("items") or []


def fetch_details(appid):
    """Описание, жанры, достижения, дата релиза. Кешируется."""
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
    time.sleep(0.3)  # бережём Steam от слишком частых запросов
    return info


def fetch_reviews(appid):
    """Сводка отзывов: например, «Очень положительные»."""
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
    """Собирает карточку одного типа с игрой."""
    percent = it.get("discount_percent", 0)
    old = _fmt_price(it.get("original_price"))
    new = _fmt_price(it.get("final_price"))

    details = it.get("_details", {})
    reviews = it.get("_reviews", {})
    players = it.get("_players")

    # Строка цены: ~~1100 ₽~~ → 550 ₽ • скидка −50%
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
    genres = ", ".join(g.get("description", "") for g in details.get("genres", []))
    if not genres:
        genres = "нет данных"

    descr = f"🔥 **{price_line}**"
    short = (details.get("short_description") or "").strip()
    if short:
        descr += f"\n\n{short[:1000]}"

    return {
        "title": it.get("name", "Без названия"),
        "url": f"https://store.steampowered.com/app/{it.get('id')}/",
        "description": descr,
        "color": 0x1B1F22,
        "fields": [
            {"name": "👍 Отзывы", "value": reviews_text, "inline": True},
            {"name": "👤 Играют сейчас", "value": players_text, "inline": True},
            {"name": "🏆 Достижения", "value": achievements, "inline": True},
            {"name": "📅 Релиз", "value": str(release), "inline": True},
            {"name": "🎮 Жанры", "value": genres, "inline": False},
        ],
        "image": {"url": it.get("header_image") or it.get("large_capsule_image")
                  or ""},
        "footer": {"text": "Steam"},
    }


def enrich(items):
    """Догружает подробности, отзывы и он-лайн только для отправляемых игр."""
    for it in items:
        appid = it.get("id")
        if not appid:
            it["_details"] = {}
            it["_reviews"] = {}
            it["_players"] = None
            continue
        it["_details"] = fetch_details(appid)
        it["_reviews"] = fetch_reviews(appid)
        it["_players"] = fetch_players(appid)
    return items


def build_embeds(items):
    return [build_embed(it) for it in items]


def send(url, embeds):
    r = requests.post(url, json={"embeds": embeds}, timeout=30)
    r.raise_for_status()


def get_channel_discount_range(idx):
    """Диапазон скидок канала: 0 — 100%, 1 — 80–99%, 2 — 50–79%, 3 — до 49%."""
    if idx == 0:
        return (100, 100)
    elif idx == 1:
        return (80, 99)
    elif idx == 2:
        return (50, 79)
    elif idx == 3:
        return (0, 49)
    return (0, 100)  # fallback для дополнительных каналов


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
    log.info("Канал #%d (%d–%d%%): отправлено сегодня %d, осталось %d, новых %d",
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

    fresh.sort(key=lambda it: it.get("discount_percent", 0), reverse=True)
    take = min(max_per_run, remaining_today, len(fresh))
    batch = enrich(fresh[:take])

    send(url, build_embeds(batch))

    save_seen(seen_path, seen | {str(it["id"]) for it in batch})
    save_quota(quota_path, sent_today + take)
    log.info("Канал #%d: отправлено %d, в очереди ещё %d",
             idx + 1, take, len(fresh) - take)
    return take


def job():
    if not WEBHOOKS:
        log.error("Нет WEBHOOK_URLS — проверь секреты!")
        sys.exit(1)

    try:
        items = fetch_specials()
        log.info("Игр со скидками в выдаче Steam: %d", len(items))

        sale = len(items) >= SALE_MIN_SPECIALS
        if sale:
            log.info("Похоже, идёт распродажа (%d >= %d) — лимиты x%d",
                     len(items), SALE_MIN_SPECIALS, SALE_MULTIPLIER)

        max_per_run = MAX_PER_RUN * (SALE_MULTIPLIER if sale else 1)
        max_per_day = MAX_PER_DAY * (SALE_MULTIPLIER if sale else 1)

        total = 0
        for idx, url in enumerate(WEBHOOKS):
            total += process_channel(idx, url, items, max_per_run, max_per_day)

        if total == 0:
            log.info("Ни в один канал отправок не было")
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
