#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Epic Games: бесплатные игры → Discord.

Одна раздача — одно сообщение (с паузой SEND_PAUSE между сообщениями).
"""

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


WEBHOOK_URL = _clean_url(os.getenv("WEBHOOK_URL", ""))

# Файл истории лежит рядом со скриптом: путь не зависит от того,
# из какого каталога запущен бот (локально, cron, GitHub Actions).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
SEEN_FILE = os.path.join(DATA_DIR, "seen_epic_free.json")

TZ = timezone(timedelta(hours=3))   # часовой пояс сообщений (МСК)
SEND_PAUSE = float(os.getenv("SEND_PAUSE", "0.6"))  # пауза между сообщениями, с

API_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"

# Регион запроса к Epic. По умолчанию — как было (ru/RU/RU). Для RU API сейчас
# отдаёт пустой список элементов; страну можно переопределить без правки кода:
#   EPIC_LOCALE=en EPIC_COUNTRY=US EPIC_ALLOW_COUNTRIES=US
EPIC_LOCALE = os.getenv("EPIC_LOCALE", "ru").strip() or "ru"
EPIC_COUNTRY = os.getenv("EPIC_COUNTRY", "RU").strip() or "RU"
EPIC_ALLOW_COUNTRIES = os.getenv("EPIC_ALLOW_COUNTRIES", "RU").strip() or "RU"
API_PARAMS = {
    "locale": EPIC_LOCALE,
    "country": EPIC_COUNTRY,
    "allowCountries": EPIC_ALLOW_COUNTRIES,
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("epic_free_bot")


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


SEEN_LIMIT = 5000   # сколько последних записей хранить в истории


def save_seen(seen):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SEEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(seen)[-SEEN_LIMIT:], f)
    os.replace(tmp, SEEN_FILE)


def _game_id(game):
    """Стабильный идентификатор игры: одинаков при каждом запросе API.

    Именно по нему дедуплицируем — а не по датам оффера, которые Epic
    может сдвинуть на несколько минут и тем самым «создать» дубль.
    """
    return (game.get("id")
            or game.get("productSlug")
            or game.get("urlSlug")
            or game.get("title")
            or "unknown")


def fetch_promotions():
    r = requests.get(API_URL, params=API_PARAMS, timeout=30)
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

    На каждую игру берём ровно одно предложение: среди активных — с самой
    поздней датой окончания, среди будущих — с самым ранним стартом.
    Так одна игра не уйдёт в сообщение дважды за один запуск.
    """
    now = datetime.now(timezone.utc)
    current, upcoming = [], []

    for g in elements:
        active = []
        for o in _offers(g, "promotionalOffers"):
            if not _is_free_offer(o):
                continue
            start = _parse(o.get("startDate"))
            end = _parse(o.get("endDate"))
            if start and end and start <= now <= end:
                active.append((start, end))
        if active:
            current.append((g, *max(active, key=lambda x: x[1])))

        future = []
        for o in _offers(g, "upcomingPromotionalOffers"):
            if not _is_free_offer(o):
                continue
            start = _parse(o.get("startDate"))
            end = _parse(o.get("endDate"))
            if start and start > now:
                future.append((start, end))
        if future:
            upcoming.append((g, *min(future, key=lambda x: x[0])))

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
    return f"https://store.epicgames.com/{EPIC_LOCALE}/p/{slug}" if slug else \
        f"https://store.epicgames.com/{EPIC_LOCALE}/free-games"


def _price(game):
    """Обычная цена из fmtPrice: originalPrice, если её нет — discountPrice.

    Реальный ответ Epic: fmtPrice = {originalPrice, discountPrice, intermediatePrice}
    (числа в центах лежат рядом, в totalPrice). Пустая строка — если цена нулевая
    или не указана (безвозвратно бесплатные игры).
    """
    total = ((game.get("price") or {}).get("totalPrice") or {})
    fmt = total.get("fmtPrice") or {}
    for amount_key in ("originalPrice", "discountPrice"):
        if total.get(amount_key):
            value = (fmt.get(amount_key) or "").strip()
            if value:
                return value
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
    # одна карточка — одно сообщение (с паузой на случай лимитов вебхука)
    for i, e in enumerate(embeds):
        if i:
            time.sleep(SEND_PAUSE)
        r = requests.post(WEBHOOK_URL, json={"embeds": [e]}, timeout=30)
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

        # История хранит id объявленных игр. Игры, которые пропали из раздачи,
        # из истории удаляются: если та же игра появится заново (новая раздача
        # или Epic вернёт оффер) — бот снова пришлёт сообщение. А пока раздача
        # идёт, сдвиг дат оффера дубль не создаст.
        active = {_game_id(g) for g, _, _ in current + upcoming}
        seen = {gid for gid in seen if gid in active}

        # Новое — только то, чего ещё не было в истории: сначала «сейчас»,
        # потом «скоро». История сохраняется после КАЖДОЙ успешной отправки,
        # чтобы сбой на следующей игре не продублировал уже отправленные.
        queue = [(x, "now") for x in current] + [(x, "upcoming") for x in upcoming]
        sent_count = 0
        for (g, start, end), status in queue:
            gid = _game_id(g)
            if gid in seen:
                continue  # уже было в истории или отправлено выше в этом же прогоне
            if sent_count:
                time.sleep(SEND_PAUSE)
            send(build_embeds([(g, start, end)], status))
            seen.add(gid)
            save_seen(seen)
            sent_count += 1

        if sent_count:
            log.info("Отправлено в Discord: %d раздач", sent_count)
        else:
            log.info("Новых раздач нет")

        save_seen(seen)  # зафиксировать чистку неактивных id, даже если отправок не было
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
