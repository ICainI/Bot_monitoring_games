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


WEBHOOK_URL = _clean_url(os.getenv("WEBHOOK_URL", ""))

SEEN_FILE = "data/seen_epic_free.json"   # история уже отправленных раздач
TZ = timezone(timedelta(hours=3))   # часовой пояс сообщений (МСК)

API_URL = ("https://store-site-backend-static.ak.epicgames.com/"
           "freeGamesPromotions?locale=ru&country=RU&allowCountries=RU")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("epic_free_bot")


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


def fetch_promotions():
    r = requests.get(API_URL, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data["data"]["Catalog"]["searchStore"]["elements"]


def _parse(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None


def _offers(game, key):
    promos = game.get("promotions") or {}
    out = []
    for block in promos.get(key) or []:
        out.extend(block.get("promotionalOffers") or [])
    return out


def _is_free_offer(o):
    """Раздача настоящая: скидка 0% (бесплатно) и цена «0» (если приходит)."""
    if (o.get("discountSetting") or {}).get("discountPercentage") != 0:
        return False
    try:
        fmt = o["discountSetting"]["fmtPrice"]
        return fmt.get("discountPrice", "0") == "0"
    except (KeyError, TypeError):
        return True


def collect_free_games(elements):
    """Возвращает кортеж: (бесплатно сейчас, будут бесплатными позже).

    Нюанс Epic: у бесплатной игры discountPercentage == 0 (итоговая цена —
    0% от обычной), поэтому проверяем именно ноль, а не 100.
    """
    now = datetime.now(timezone.utc)
    current, upcoming = [], []

    for g in elements:
        active = [o for o in _offers(g, "promotionalOffers") if _is_free_offer(o)]
        future = [o for o in _offers(g, "upcomingPromotionalOffers") if _is_free_offer(o)]

        for o in active:
            start = _parse(o.get("startDate"))
            end = _parse(o.get("endDate"))
            if start and end and start <= now <= end:
                current.append((g, start, end))
        for o in future:
            start = _parse(o.get("startDate"))
            if start and start > now:
                # если раздача ещё не началась — берём ближайшую будущую
                if not any(x[0].get("id") == g.get("id") for x in upcoming):
                    upcoming.append((g, start, _parse(o.get("endDate"))))

    return current, upcoming


def _fmt(dt):
    return dt.astimezone(TZ).strftime("%d.%m %H:%M") + " МСК" if dt else "неизвестно"


def _image(game):
    # Приоритет: широкая витрина -> фоновая -> любая
    priority = ("OfferImageWide", "DieselStoreFrontWide", "OfferImageTall", "Thumbnail")
    images = sorted(
        game.get("keyImages") or [],
        key=lambda img: (priority.index(img.get("type", ""))
                         if img.get("type", "") in priority else len(priority)),
    )
    return images[0]["url"] if images else None


def _link(game):
    ns = (game.get("catalogNs") or {}).get("mappings") or []
    slug = next((x.get("pageSlug") for x in ns if x.get("pageSlug")), None)
    if not slug:
        slug = game.get("productSlug")
    if not slug:
        url = game.get("urlSlug")
        slug = url.split("/")[0] if url else None
    return f"https://store.epicgames.com/ru/p/{slug}" if slug else \
        "https://store.epicgames.com/ru/free-games"


def _price(game):
    try:
        return game["price"]["totalPrice"]["fmtPrice"]["0"] or ""
    except (KeyError, TypeError):
        return ""


def build_embeds(pairs, status):
    """status: 'now' или 'upcoming' — влияет на заголовок и цвет."""
    embeds = []
    for g, start, end in pairs:
        title = g.get("title", "Без названия")
        descr = (g.get("description") or "").strip()
        if len(descr) > 300:
            descr = descr[:297] + "..."

        if status == "now":
            heading = "🎁 Бесплатно сейчас"
            period = f"До **{_fmt(end)}**"
            color = 0x2ECC71
        else:
            heading = "📅 Следующая раздача"
            period = f"С **{_fmt(start)}** до **{_fmt(end)}**"
            color = 0xF1C40F

        embed = {
            "title": title,
            "url": _link(g),
            "description": f"**{heading}**\n⏳ {period}\n\n{descr}",
            "color": color,
            "footer": {"text": "Epic Games Store"},
        }
        price = _price(g)
        if price:
            embed["fields"] = [{"name": "💰 Обычная цена", "value": price, "inline": True}]
        img = _image(g)
        if img:
            embed["image"] = {"url": img}
        embeds.append(embed)
    return embeds


def send(embeds):
    for i in range(0, len(embeds), 10):
        r = requests.post(WEBHOOK_URL, json={"embeds": embeds[i:i + 10]}, timeout=30)
        r.raise_for_status()


def job():
    if not WEBHOOK_URL:
        log.error("Нет WEBHOOK_URL — проверь секреты!")
        sys.exit(1)

    try:
        elements = fetch_promotions()
        current, upcoming = collect_free_games(elements)
        log.info("Бесплатно сейчас: %d, ожидается: %d", len(current), len(upcoming))

        seen = load_seen()
        new_keys = set()
        for g, start, end in current + upcoming:
            key = f"{g.get('id')}_{start}_{end}"
            if key not in seen:
                new_keys.add(key)

        if not new_keys:
            log.info("Новых раздач нет")
            save_seen(seen)   # создаём/обновляем файл истории в любом случае
            return

        fresh_current = [(g, s, e) for g, s, e in current
                         if f"{g.get('id')}_{s}_{e}" in new_keys]
        fresh_upcoming = [(g, s, e) for g, s, e in upcoming
                          if f"{g.get('id')}_{s}_{e}" in new_keys]

        embeds = build_embeds(fresh_current, "now") + build_embeds(fresh_upcoming, "upcoming")
        send(embeds)
        save_seen(seen | new_keys)
        log.info("Отправлено в Discord: %d раздач", len(new_keys))
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
