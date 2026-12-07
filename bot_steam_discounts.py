import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

SEEN_FILE = "seen_steam.json"

MISS_LIMIT = 6           # пропусков подряд до удаления из истории (при запуске раз в 30 минут — 3 часа буфера)
MAX_NEW_PER_RUN = 60     # сколько НОВЫХ игр отправляем за один запуск (защита от завала каналов)
MAX_SEARCH_PAGES = 200   # максимум страниц поиска со скидками (по 50 игр на страницу)
PAGE_SIZE = 50

NEGATIVE_RATIO = 0.4     # доля положительных отзывов ниже этой — игра уходит в конец списка

# Диапазоны скидок по твоим каналам: 100, 80, 50, 0
TIER_LEVELS = [100, 80, 50, 0]

TZ = timezone(timedelta(hours=3))  # часовой пояс сообщений (МСК)

HEADERS = {"User-Agent": "Mozilla/5.0 (bot)"}
SEARCH_URL = "https://store.steampowered.com/search/results/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discount_bot")


def tier_of(discount_percent):
    """100 -> 100; 80-99 -> 80; 50-79 -> 50; 0-49 -> 0"""
    if discount_percent == 100:
        return 100
    elif discount_percent >= 80:
        return 80
    elif discount_percent >= 50:
        return 50
    return 0


def tier_label(level):
    if level == 100:
        return "100%"
    elif level == 80:
        return "80–99%"
    elif level == 50:
        return "50–79%"
    return "0–49%"


def load_webhooks():
    webhooks = {}
    for level in TIER_LEVELS:
        url = os.getenv(f"WEBHOOK_STEAM_{level}", "").strip()
        if url:
            webhooks[level] = url
    return webhooks


def load_seen():
    """
    Словарь: appid -> {"tier": уровень, "misses": пропуск_подряд}.
    Старый формат (список строк "ид_уровень") конвертируется автоматически.
    """
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        log.warning("Файл %s пуст или повреждён — начинаю историю с нуля", SEEN_FILE)
        return {}

    seen = {}
    if isinstance(data, list):
        for key in data:
            try:
                appid, level = str(key).rsplit("_", 1)
                seen[str(appid)] = {"tier": int(level), "misses": 0}
            except ValueError:
                continue
        log.info("Старый формат seen-файла конвертирован: %d записей", len(seen))
    elif isinstance(data, dict):
        for appid, val in data.items():
            if isinstance(val, dict) and "tier" in val:
                seen[str(appid)] = {"tier": int(val["tier"]), "misses": int(val.get("misses", 0))}
    return seen


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False)


def fetch_specials_appids():
    """
    Листает поиск Steam с фильтром «только со скидками» и собирает appid.
    При упоре в лимит Steam (429) ждёт и повторяет; если лимит не отпустил —
    возвращает то, что успел собрать, без падения.
    """
    appids = []
    total = None
    start = 0
    while True:
        params = {
            "query": "",
            "start": start,
            "count": PAGE_SIZE,
            "specials": 1,
            "infinite": 1,
            "cc": "ru",
            "l": "russian",
        }

        data = None
        for attempt in range(4):  # до 4 попыток на страницу
            try:
                r = requests.get(SEARCH_URL, params=params, headers=HEADERS, timeout=30)
                if r.status_code == 429:
                    wait = 20 * (attempt + 1)  # 20, 40, 60, 80 секунд
                    log.warning("Steam вернул 429, жду %d сек (попытка %d/4)", wait, attempt + 1)
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                data = r.json()
                break
            except requests.RequestException as e:
                log.warning("Ошибка запроса поиска: %s (попытка %d/4)", e, attempt + 1)
                time.sleep(10 * (attempt + 1))

        if data is None:
            log.warning("Страница %d так и не получена — работаю с уже собранными %d играми",
                        start // PAGE_SIZE + 1, len(appids))
            break
        if not data.get("success"):
            log.warning("Поиск вернул success != 1, остановка на странице %d", start // PAGE_SIZE + 1)
            break

        html = data.get("results_html", "")
        found = re.findall(r'data-ds-appid="(\d+)"', html)
        if not found:
            break
        appids.extend(found)
        if total is None:
            total = int(data.get("total_count", 0))
            log.info("Всего игр со скидками в поиске Steam: %d", total)

        start += PAGE_SIZE
        if total and start >= min(total, MAX_SEARCH_PAGES * PAGE_SIZE):
            break
        time.sleep(3)  # пауза между страницами поиска — защита от 429

    return list(dict.fromkeys(appids))


def fetch_reviews(appid):
    """
    Доля положительных отзывов игры (0.0–1.0) или None, если отзывов нет/ошибка.
    """
    try:
        r = requests.get(
            REVIEWS_URL.format(appid=appid),
            params={"json": "1", "language": "russian", "purchase_type": "all", "num_per_page": 0},
            headers=HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        summary = r.json().get("query_summary") or {}
        total = int(summary.get("total_reviews", 0) or 0)
        pos = int(summary.get("total_positive", 0) or 0)
        if total == 0:
            return None
        return pos / total
    except Exception:
        log.warning("Не удалось получить отзывы игры %s", appid)
        return None


def fetch_details(appid):
    """
    Полные данные игры из appdetails: название, описание, жанры, картинка,
    цены, процент скидки и дата её окончания. None — если скидки нет или ошибка.
    """
    try:
        r = requests.get(
            APPDETAILS_URL,
            params={"appids": appid, "cc": "ru", "l": "russian"},
            headers=HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        info = data.get(str(appid)) or {}
        if not info.get("success"):
            return None
        info = info.get("data") or {}
        po = info.get("price_overview") or {}
        discount = int(po.get("discount_percent", 0) or 0)
        if discount <= 0:
            return None  # по факту без скидки
        pos_ratio = fetch_reviews(appid)
        return {
            "name": info.get("name", "Без названия"),
            "description": info.get("short_description", ""),
            "genres": ", ".join(g.get("description", "") for g in info.get("genres", [])),
            "image": info.get("header_image", ""),
            "expiration": po.get("discount_expiration"),
            "discount": discount,
            "initial": po.get("initial"),
            "final": po.get("final"),
            "pos_ratio": pos_ratio,
        }
    except Exception:
        log.warning("Не удалось получить детали игры %s", appid)
        return None


def review_sort_key(item):
    """
    Ключ сортировки внутри корзины:
    1. Игры со скидкой 100% — всегда первые (top=0), независимо от отзывов.
    2. Отрицательные отзывы (доля позитива < NEGATIVE_RATIO) — в конец списка.
    3. Остальные: сначала большая скидка, затем высокая доля положительных отзывов.
    """
    _, d = item
    ratio = d.get("pos_ratio")
    if ratio is None:
        ratio = 0.5  # нет отзывов — нейтральное место в середине
    top = 0 if d["discount"] == 100 else 1
    negative = 1 if ratio < NEGATIVE_RATIO else 0
    return (top, negative, -d["discount"], -ratio)


def fmt_price(cents):
    if cents is None:
        return "?"
    rub = cents / 100
    if rub == 0:
        return "бесплатно"
    return f"{rub:.0f} ₽"


def fmt_expiration(expiration):
    if not expiration:
        return None
    try:
        dt = datetime.fromtimestamp(int(expiration), tz=timezone.utc).astimezone(TZ)
        return dt.strftime("%d.%m.%Y %H:%M МСК")
    except (ValueError, TypeError, OSError):
        return None


def build_embed(appid, d):
    parts = [f"~~{fmt_price(d['initial'])}~~ **{fmt_price(d['final'])}**  •  скидка **-{d['discount']}%**"]

    ratio = d.get("pos_ratio")
    if ratio is not None:
        parts.append(f"👍 Отзывы: **{round(ratio * 100)}%** положительных")

    ends = fmt_expiration(d["expiration"])
    if ends:
        parts.append(f"⏳ Скидка действует до: **{ends}**")

    if d["genres"]:
        parts.append(f"🎮 Жанры: {d['genres']}")

    desc = d["description"] or "Описание недоступно"
    if len(desc) > 300:
        desc = desc[:297].rstrip() + "…"
    parts.append(f"\n{desc}")
    parts.append(f"\n🔗 https://store.steampowered.com/app/{appid}/")

    embed = {
        "title": d["name"],
        "url": f"https://store.steampowered.com/app/{appid}/",
        "description": "\n".join(parts),
        "color": max(0, 0x57F287 - d["discount"] * 1200) % 0xFFFFFF,
        "footer": {"text": "Steam"},
    }
    if d["image"]:
        embed["image"] = {"url": d["image"]}
    return embed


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
        appids = fetch_specials_appids()
        log.info("Уникальных игр со скидкой найдено: %d", len(appids))
    except Exception:
        log.exception("Не удалось получить список скидок")
        sys.exit(1)

    if not appids:
        log.info("Список пуст — пропуск запуска")
        return

    seen = load_seen()
    current_ids = set(appids)

    # Игры, пропавшие из поиска: копим пропуски, потом удаляем из истории
    removed = 0
    for appid in list(seen.keys()):
        if appid not in current_ids:
            seen[appid]["misses"] = seen[appid].get("misses", 0) + 1
            if seen[appid]["misses"] >= MISS_LIMIT:
                del seen[appid]
                removed += 1
    if removed:
        log.info("Игр со снятой скидкой удалено из истории: %d", removed)

    new_items = [a for a in appids if a not in seen]
    log.info("Новых игр к проверке: %d (лимит на запуск: %d)", len(new_items), MAX_NEW_PER_RUN)

    by_tier = {}
    checked = 0
    for appid in new_items:
        if checked >= MAX_NEW_PER_RUN:
            break
        details = fetch_details(appid)
        time.sleep(1)  # вежливая пауза, чтобы Steam не ограничил запросы
        if details is None:
            continue  # не помечаем как seen — попробуем в следующий раз
        checked += 1
        level = tier_of(details["discount"])
        if level not in webhooks:
            seen[appid] = {"tier": level, "misses": 0}  # канал не настроен — просто помечаем
            continue
        by_tier.setdefault(level, []).append((appid, details))

    # Отправляем по приоритету: 100% сверху, потом скидка и отзывы, минусовые — в конец
    total = 0
    for level in TIER_LEVELS:
        items = by_tier.get(level)
        if not items:
            continue
        items.sort(key=review_sort_key)
        log.info("Отправляю %d игр в канал %s", len(items), tier_label(level))
        send(webhooks[level], [build_embed(appid, d) for appid, d in items])
        for appid, d in items:
            seen[appid] = {"tier": level, "misses": 0}
        total += len(items)

    save_seen(seen)
    if total:
        log.info("Отправлено всего: %d игр", total)
    else:
        log.info("Новых скидок нет (остались в очереди на следующий запуск)")


if __name__ == "__main__":
    job()
