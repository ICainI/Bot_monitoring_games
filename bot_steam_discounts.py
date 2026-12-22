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
    urls = 
    for part in re.split(r"[,\n]+", raw or ""):
        url = _clean_url(part)
        if url and url not in urls:
            urls.append(url)
    return urls


WEBHOOKS = _load_webhooks(os.getenv("WEBHOOK_URLS", ""))

# Базовые лимиты (обычные дни)
MAX_PER_RUN = 5
MAX_PER_DAY = 20
SALE_MULTIPLIER = 2

# Порог для детекта распродажи (по количеству позиций в specials)
SALE_MIN_SPECIALS = int(os.getenv("SALE_MIN_SPECIALS", "300"))

# Порог минимальной скидки для попадания в любой канал (глобальный фильтр)
MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "10"))

TZ = timezone(timedelta(hours=3))  # МСК

API_URL = "https://store.steampowered.com/api/featuredcategories/?l=russian&cc=ru"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discounts_bot")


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
    return (data.get("specials") or {}).get("items") or 


def _fmt_price(value):
    try:
        rub = int(value) / 100
    except (TypeError, ValueError):
        return ""
    s = f"{rub:.2f}".rstrip("0").rstrip(".")
    return f"{s} ₽"


def build_embeds(items):
    embeds = 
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


def get_channel_discount_range(idx):
    """
    Возвращает (min_pct, max_pct) для канала по его индексу.
    Соответствие:
      idx 0 -> 100%
      idx 1 -> 80–99%
      idx 2 -> 50–79%
      idx 3 -> до 49%
    Если каналов больше 4 — для остальных ставим диапазон 0–100 (fallback).
    """
    if idx == 0:
        return (100, 100)
    elif idx == 1:
        return (80, 99)
    elif idx == 2:
        return (50, 79)
    elif idx == 3:
        return (0, 49)
    else:
        # fallback для дополнительных каналов
        return (0, 100)


def process_channel(idx, url, all_items, max_per_run, max_per_day):
    seen_path, quota_path = channel_files(idx)
    seen = load_seen(seen_path)

    # 1. Фильтруем по диапазону скидок для этого канала
    min_pct, max_pct = get_channel_discount_range(idx)
    channel_items = [
        it for it in all_items
        if (min_pct <= (it.get("discount_percent") or 0) <= max_pct)
    ]

    # 2. Убираем уже отправленные в этот канал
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

    # Сортируем по скидке внутри канала (чтобы первыми шли самые жирные)
    fresh.sort(key=lambda it: it.get("discount_percent", 0), reverse=True)

    take = min(max_per_run, remaining_today, len(fresh))
    batch = fresh[:take]

    send(url, build_embeds(batch))

    save_seen(seen_path, seen | {str(it["id"]) for it in batch})
    save_quota(quota_path, sent_today + take)
    log.info("Канал #%d: отправлено %d", idx + 1, take)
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

        # Глобальный фильтр: убираем совсем мелкие скидки (например, 5%)
        filtered = [
            it for it in items
            if (it.get("discount_percent") or 0) >= MIN_DISCOUNT and it.get("id")
        ]
        log.info("После глобального фильтра (%d%+) осталось: %d", MIN_DISCOUNT, len(filtered))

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
