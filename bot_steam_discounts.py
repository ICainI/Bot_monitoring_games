import json
import logging
import os
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

SEEN_FILE = "seen_steam.json"

# Диапазоны скидок по твоим каналам: 100, 80, 50, 0
TIER_LEVELS = [100, 80, 50, 0]

TZ = timezone(timedelta(hours=3))  # часовой пояс сообщений (МСК)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discount_bot")


def tier_of(discount_percent):
    """
    Определяет уровень скидки по твоим каналам:
    100 -> 100
    80-99 -> 80
    50-79 -> 50
    0-49 -> 0
    """
    if discount_percent == 100:
        return 100
    elif discount_percent >= 80:
        return 80
    elif discount_percent >= 50:
        return 50
    else:
        return 0


def load_webhooks():
    webhooks = {}
    for level in TIER_LEVELS:
        url = os.getenv(f"WEBHOOK_STEAM_{level}", "").strip()
        if url:
            webhooks[level] = url
    return webhooks


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
            return set(data) if isinstance(data, list) else set()
    except (FileNotFoundError, json.JSONDecodeError):
        log.warning("Файл %s пуст или повреждён — начинаю историю с нуля", SEEN_FILE)
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


def fetch_specials():
    r = requests.get(
        "https://store.steampowered.com/api/featuredcategories",
        params={"cc": "ru", "l": "russian"},
        headers={"User-Agent": "Mozilla/5.0 (bot)"},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    return (data.get("specials") or {}).get("items", [])


def fetch_details(appid):
    """Описание, жанры, картинка и дата окончания скидки из Steam."""
    try:
        r = requests.get(
            "https://store.steampowered.com/api/appdetails",
            params={"appids": appid, "cc": "ru", "l": "russian"},
            headers={"User-Agent": "Mozilla/5.0 (bot)"},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        info = (data.get(str(appid)) or {}).get("data") or {}
        description = info.get("short_description", "")
        genres = ", ".join(g.get("description", "") for g in info.get("genres", []))
        image = info.get("header_image", "")
        expiration = (info.get("price_overview") or {}).get("discount_expiration")
        return description, genres, image, expiration
    except Exception:
        log.warning("Не удалось получить детали игры %s", appid)
        return "", "", "", None


def fmt_price(cents):
    if cents is None:
        return "?"
    rub = cents / 100
    if rub == 0:
        return "бесплатно"
    return f"{rub:.0f} ₽"


def fmt_expiration(expiration):
    """Дата окончания скидки в МСК или None."""
    if not expiration:
        return None
    try:
        dt = datetime.fromtimestamp(int(expiration), tz=timezone.utc).astimezone(TZ)
        return dt.strftime("%d.%m.%Y %H:%M МСК")
    except (ValueError, TypeError, OSError):
        return None


def build_embeds(items):
    embeds = []
    for it in items:
        appid = it.get("id")
        name = it.get("name", "Без названия")
        discount = it.get("discount_percent", 0)
        final = fmt_price(it.get("final_price"))
        original = fmt_price(it.get("original_price"))

        description, genres, image, expiration = fetch_details(appid)
        time.sleep(1)  # Вежливая пауза, чтобы Steam не ругался на частые запросы

        desc = description or "Описание недоступно"
        if len(desc) > 300:
            desc = desc[:297].rstrip() + "…"

        parts = [f"~~{original}~~ **{final}**  •  скидка **-{discount}%**"]

        ends = fmt_expiration(expiration)
        if ends:
            parts.append(f"⏳ Скидка действует до: **{ends}**")

        if genres:
            parts.append(f"🎮 Жанры: {genres}")
        parts.append(f"\n{desc}")
        parts.append(f"\n🔗 https://store.steampowered.com/app/{appid}/")

        embed = {
            "title": name,
            "url": f"https://store.steampowered.com/app/{appid}/",
            "description": "\n".join(parts),
            "color": max(0, 0x57F287 - discount * 1200) % 0xFFFFFF,
            "footer": {"text": "Steam"},
        }
        if image:
            embed["image"] = {"url": image}
        embeds.append(embed)
    return embeds


def send(webhook_url, embeds):
    for i in range(0, len(embeds), 10):
        r = requests.post(webhook_url, json={"embeds": embeds[i:i + 10]}, timeout=30)
        r.raise_for_status()


def job():
    webhooks = load_webhooks()
    if not webhooks:
        log.error("Ни одного WEBHOOK_STEAM_* не задано — проверь секреты!")
        sys.exit(1)

    try:
        specials = fetch_specials()
        log.info("Получено игр со скидкой: %d", len(specials))
    except Exception:
        log.exception("Не удалось получить список скидок")
        sys.exit(1)

    seen = load_seen()
    by_tier = {}
    for it in specials:
        if it.get("discount_percent") is None:
            continue
        level = tier_of(it["discount_percent"])
        if level not in webhooks:
            continue
        key = f"{it.get('id')}_{level}"
        if key in seen:
            continue
        seen.add(key)
        by_tier.setdefault(level, []).append(it)

    total = 0
    for level in TIER_LEVELS:
        items = by_tier.get(level)
        if not items:
            continue
        # Формируем понятное название для логов
        if level == 100:
            label = "100%"
        elif level == 80:
            label = "80–99%"
        elif level == 50:
            label = "50–79%"
        else:
            label = "0–49%"

        log.info("Отправляю %d игр в корзину %s", len(items), label)
        send(webhooks[level], build_embeds(items))
        total += len(items)

    if total:
        save_seen(seen)
        log.info("Отправлено всего: %d игр", total)
    else:
        log.info("Новых скидок нет")


if __name__ == "__main__":
    job()
