import json
import logging
import os
import re
import sys
from datetime import datetime, timezone, timedelta

import requests


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


def _load_webhooks(raw):
    """Разбирает переменную со списком вебхуков через запятую или перевод строки."""
    urls = []
    for part in re.split(r"[,\n]+", raw or ""):
        url = _clean_url(part)
        if url and url not in urls:
            urls.append(url)
    return urls


WEBHOOKS = _load_webhooks(os.getenv("WEBHOOK_URLS", ""))

MAX_PER_RUN = 5     # максимум игр за один запуск в каждый канал
MAX_PER_DAY = 20    # максимум игр за сутки в каждый канал
SALE_MULTIPLIER = 2 # во время распродажи лимиты умножаются на это число

# Порог «идёт распродажа»: столько игр со скидками должно быть в выдаче Steam.
# В обычное время specials редко превышает пару сотен, во время распродажи их сотни и тысячи
SALE_MIN_SPECIALS = int(os.getenv("SALE_MIN_SPECIALS", "300"))

MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "20"))   # порог скидки, %

TZ = timezone(timedelta(hours=3))   # часовой пояс сообщений (МСК)

API_URL = "https://store.steampowered.com/api/featuredcategories/?l=russian&cc=ru"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discounts_bot")


def channel_files(idx):
    """Имена файлов истории и дневного лимита для конкретного канала."""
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
    """Сколько игр уже отправлено сегодня в канал. Полночь по МСК обнуляет."""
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


def _fmt_price(value):
    """Цены из API приходят в копейках/центах — приводим к виду «199 ₽»."""
    try:
        rub = int(value) / 100
    except (TypeError, ValueError):
        return ""
    s = f"{rub:.2f}".rstrip("0").rstrip(".")
    return f"{s} ₽"


def build_embeds(items):
    embeds = []
    for it in items:
        percent = it.get("discount_percent", 0)
        old = _fmt_price(it.get("original_price"))
        new = _fmt_price(it.get("final_price"))

        descr = f"🔥 **Скидка {percent}%**"
        if old and new:
            descr += f"\n💰 ~~{old}~~ → **{new}**"

        embed = {
            "title": it.get("name", "Без названия"),
            "url": f"https://store.steampowered.com/app/{it.get('id')}/",
            "description": descr,
            "color": 0x66C0F4,
            "footer": {"text": "Steam"},
        }
        img = it.get("header_image") or it.get("large_capsule_image")
        if img:
            embed["image"] = {"url": img}
        embeds.append(embed)
    return embeds


def send(url, embeds):
    r = requests.post(url, json={"embeds": embeds}, timeout=30)
    r.raise_for_status()


def process_channel(idx, url, fresh, max_per_run, max_per_day):
    """Отправляет в один канал до max_per_run новых игр с учётом его дневного лимита."""
    seen_path, quota_path = channel_files(idx)
    seen = load_seen(seen_path)
    fresh = [it for it in fresh if str(it["id"]) not in seen]

    sent_today = load_quota(quota_path)
    remaining_today = max_per_day - sent_today
    log.info("Канал #%d: отправлено сегодня %d, осталось лимита %d, новых для него %d",
             idx + 1, sent_today, remaining_today, len(fresh))

    if remaining_today <= 0:
        log.info("Канал #%d: дневной лимит исчерпан", idx + 1)
        save_quota(quota_path, sent_today)
        save_seen(seen_path, seen)
        return 0

    if not fresh:
        log.info("Канал #%d: новых скидок нет", idx + 1)
        save_quota(quota_path, sent_today)
        save_seen(seen_path, seen)
        return 0

    take = min(max_per_run, remaining_today, len(fresh))
    batch = fresh[:take]

    send(url, build_embeds(batch))

    save_seen(seen_path, seen | {str(it["id"]) for it in batch})
    save_quota(quota_path, sent_today + take)
    log.info("Канал #%d: отправлено %d, в очереди ещё %d", idx + 1, take, len(fresh) - take)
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

        fresh = [
            it for it in items
            if (it.get("discount_percent") or 0) >= MIN_DISCOUNT and it.get("id")
        ]
        # Самые жирные скидки — первыми
        fresh.sort(key=lambda it: it.get("discount_percent", 0), reverse=True)
        log.info("После порога скидки %d%%: %d", MIN_DISCOUNT, len(fresh))

        total = 0
        for idx, url in enumerate(WEBHOOKS):
            total += process_channel(idx, url, fresh, max_per_run, max_per_day)

        if total == 0:
            log.info("Ни в один канал отправок не было")
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
