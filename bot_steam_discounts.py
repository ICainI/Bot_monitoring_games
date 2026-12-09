import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

SEEN_FILE = "seen_steam.json"

MISS_LIMIT = 6           # пропусков подряд до удаления из истории (при запуске раз в 30 минут — 3 часа буфера)
MAX_NEW_PER_RUN = 60     # сколько НОВЫХ игр отправляем за один запуск
MAX_SEARCH_PAGES = 200   # максимум страниц поиска со скидками (по 50 игр на страницу)
PAGE_SIZE = 50

MIN_REVIEWS_SEND = 10    # меньше отзывов — игра уходит в конец списка
SKIP_LOW_REVIEWS = False # True = такие игры вообще не отправлять
ENDING_HOURS = 48        # скидка кончается в пределах N часов — «горящая», буст

MIN_PLAYERS = 10         # меньше играющих сейчас — игру НЕ отправляем
ONLINE_RETRY_LIMIT = 16  # перепроверок онлайна до исключения (16 прогонов ≈ 8 часов)

EMBED_BATCH_LIMIT = 5500 # суммарный лимит символов пачки карточек (лимит Discord — 6000)
MAX_PER_TIER = 10        # не более N лучших игр на каждую вкладку (канал)

# Диапазоны скидок по твоим каналам: 100, 80, 50, 0
TIER_LEVELS = [100, 80, 50, 0]

TZ = timezone(timedelta(hours=3))  # часовой пояс сообщений (МСК)

HEADERS = {"User-Agent": "Mozilla/5.0 (bot)"}
SEARCH_URL = "https://store.steampowered.com/search/results/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"

# Русские месяцы в датах релиза Steam ("8 окт. 2024")
MONTHS_RU = {
    "янв": 1, "февр": 2, "мар": 3, "апр": 4, "мая": 5, "июн": 6,
    "июл": 7, "авг": 8, "сент": 9, "окт": 10, "ноя": 11, "дек": 12,
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("steam_discount_bot")

# Специальные tier-метки в истории:
# -1 — не игра (DLC, саундтрек, набор) — не отправляем
# -2 — мало онлайна, перепроверяем при следующих запусках
# -3 — исключена: бесплатная без цены или онлайн так и не вырос — не отправляем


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
    Словарь: appid -> {"tier", "misses", "since", "online_fails"}.
    Старый формат (список строк "ид_уровень") конвертируется автоматически.
    """
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        log.warning("Файл %s пуст или повреждён — начинаю историю с нуля", SEEN_FILE)
        return {}

    now = time.time()
    seen = {}
    if isinstance(data, list):
        for key in data:
            try:
                appid, level = str(key).rsplit("_", 1)
                seen[str(appid)] = {"tier": int(level), "misses": 0, "since": now, "online_fails": 0}
            except ValueError:
                continue
        log.info("Старый формат seen-файла конвертирован: %d записей", len(seen))
    elif isinstance(data, dict):
        for appid, val in data.items():
            if isinstance(val, dict) and "tier" in val:
                seen[str(appid)] = {
                    "tier": int(val["tier"]),
                    "misses": int(val.get("misses", 0)),
                    "since": float(val.get("since", now)),
                    "online_fails": int(val.get("online_fails", 0)),
                }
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
        for attempt in range(4):
            try:
                r = requests.get(SEARCH_URL, params=params, headers=HEADERS, timeout=30)
                if r.status_code == 429:
                    wait = 20 * (attempt + 1)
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


def fetch_players(appid):
    """Сколько людей играют сейчас. None при ошибке."""
    try:
        r = requests.get(PLAYERS_URL, params={"appid": appid}, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return int(r.json().get("response", {}).get("player_count", 0) or 0)
    except Exception:
        log.warning("Не удалось получить онлайн игры %s", appid)
        return None


def fetch_reviews(appid):
    """
    (доля_положительных, всего_отзывов) или (None, 0).
    При 429 повторяет попытку с паузой — эндпоинт отзывов часто ограничивает частоту.
    language="all" — сводка по всем языкам сразу: Steam считает счётчики
    с учётом фильтра языка, и с language="russian" у игр без русских отзывов
    возвращался 0, хотя отзывы есть.
    """
    for attempt in range(3):
        try:
            r = requests.get(
                REVIEWS_URL.format(appid=appid),
                params={"json": "1", "language": "all", "purchase_type": "all", "num_per_page": 0},
                headers=HEADERS,
                timeout=30,
            )
            if r.status_code == 429:
                wait = 10 * (attempt + 1)  # 10, 20, 30 секунд
                log.warning("Отзывы %s: 429, жду %d сек (попытка %d/3)", appid, wait, attempt + 1)
                time.sleep(wait)
                continue
            r.raise_for_status()
            summary = r.json().get("query_summary") or {}
            total = int(summary.get("total_reviews", 0) or 0)
            pos = int(summary.get("total_positive", 0) or 0)
            if total == 0:
                return None, 0
            return pos / total, total
        except requests.RequestException as e:
            log.warning("Ошибка запроса отзывов %s: %s (попытка %d/3)", appid, e, attempt + 1)
            time.sleep(5 * (attempt + 1))
        except (ValueError, KeyError):
            log.warning("Некорректный ответ отзывов %s (попытка %d/3)", appid, attempt + 1)
            time.sleep(5 * (attempt + 1))
    log.warning("Не удалось получить отзывы игры %s — пропускаю", appid)
    return None, 0


def parse_release_date(date_str, coming_soon):
    """Русскую дату Steam ('8 окт. 2024') в timestamp или None."""
    if coming_soon or not date_str:
        return None
    s = date_str.strip().lower().replace(".", " ")
    m = re.match(r"(\d{1,2})\s+([а-я]+)\s+(\d{4})", s)
    if not m:
        return None
    day, mon, year = int(m.group(1)), m.group(2), int(m.group(3))
    if mon not in MONTHS_RU:
        return None
    try:
        dt = datetime(year, MONTHS_RU[mon], day, tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def fetch_details(appid, players=None):
    """
    Полные данные игры: тип, название, описание, жанры, картинка, цены, скидка,
    окончание скидки, дата релиза, число достижений. None — если скидки нет.
    players — уже полученный онлайн (чтобы не запрашивать повторно).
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

        app_type = info.get("type", "")
        if app_type != "game":  # отсекаем DLC, саундтреки, наборы и прочее
            return {"type": app_type or "unknown"}

        po = info.get("price_overview") or {}
        discount = int(po.get("discount_percent", 0) or 0)
        if discount <= 0:
            return None  # по факту без скидки

        release = info.get("release_date") or {}
        pos_ratio, total_reviews = fetch_reviews(appid)
        if players is None:
            players = fetch_players(appid)

        return {
            "type": "game",
            "name": info.get("name", "Без названия"),
            "description": info.get("short_description", ""),
            "genres": ", ".join(g.get("description", "") for g in info.get("genres", [])),
            "image": info.get("header_image", ""),
            "expiration": po.get("discount_expiration"),
            "discount": discount,
            "initial": po.get("initial"),
            "final": po.get("final"),
            "pos_ratio": pos_ratio,
            "total_reviews": total_reviews,
            "players": players,
            "achievements": int((info.get("achievements") or {}).get("total", 0) or 0),
            "release_ts": parse_release_date(release.get("date", ""), release.get("coming_soon", False)),
            "coming_soon": release.get("coming_soon", False),
        }
    except Exception:
        log.warning("Не удалось получить детали игры %s", appid)
        return None


def review_label(ratio, total):
    """Категория отзывов в формулировках Steam."""
    if not total or ratio is None:
        return "Нет отзывов"
    if ratio >= 0.95:
        return "Крайне положительные"
    if ratio >= 0.80:
        return "Очень положительные"
    if ratio >= 0.70:
        return "Положительные"
    if ratio >= 0.40:
        return "Смешанные"
    if ratio >= 0.20:
        return "Отрицательные"
    return "Крайне отрицательные"


def compute_score(d, since_ts, now_ts):
    """
    Оценка игры 0–100:
    скидка (25), отзывы (25, с поправкой на число отзывов), цена (20),
    онлайн (10), свежесть релиза (10), свежесть скидки (5),
    горящая скидка (8), достижения (5).
    """
    score = d["discount"] / 100.0 * 25.0

    total = d["total_reviews"]
    pos_ratio = d["pos_ratio"]
    if total and pos_ratio is not None:
        bayes = (pos_ratio * total + 10 * 0.5) / (total + 10)  # IMDb-поправка
    else:
        bayes = 0.5
    score += bayes * 25.0

    final = d["final"] / 100.0 if d["final"] is not None else None
    if final is None or final == 0:
        score += 20.0
    else:
        score += (1.0 - min(final, 1000.0) / 1000.0) * 10.0

    players = d.get("players") or 0
    score += min(math.log10(players + 1) / 6.0, 1.0) * 10.0  # 10 000 играющих ≈ +6,7

    ts = d.get("release_ts")
    if ts:
        age_years = max(0.0, (now_ts - ts) / (365.25 * 86400))
        score += (1.0 - min(age_years, 10.0) / 10.0) * 10.0

    if since_ts:
        age_days = max(0.0, (now_ts - since_ts) / 86400.0)
        score += max(0.0, 5.0 - age_days)  # новая скидка: +5, спадает за 5 дней

    exp = d.get("expiration")
    if exp:
        hours_left = (int(exp) - now_ts) / 3600.0
        if 0 < hours_left <= ENDING_HOURS:
            score += 8.0

    ach = d.get("achievements") or 0
    score += min(math.log10(ach + 1) / 3.0, 1.0) * 5.0  # 100 достижений ≈ максимум

    return round(score, 1)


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


def embed_size(embed):
    """Приблизительный вес карточки в символах (для лимита Discord 6000 на сообщение)."""
    size = len(embed.get("title", "")) + len(embed.get("description", "")) + len(embed.get("url", ""))
    size += len((embed.get("image") or {}).get("url", ""))
    size += len((embed.get("footer") or {}).get("text", ""))
    return size


def build_embed(appid, d, score):
    parts = [f"~~{fmt_price(d['initial'])}~~ **{fmt_price(d['final'])}**  •  скидка **-{d['discount']}%**  •  оценка бота: **{score}**"]

    total = d["total_reviews"]
    ratio = d["pos_ratio"]
    label = review_label(ratio, total)
    if total:
        parts.append(f"👍 Отзывы: **{label}** ({round((ratio or 0) * 100)}% из {total:,})".replace(",", " "))
    else:
        parts.append("👍 Отзывы: **Нет отзывов**")

    players = d.get("players")
    if players is not None:
        parts.append(f"👥 Играют сейчас: **{players:,}**".replace(",", " "))

    if d.get("achievements"):
        parts.append(f"🏆 Достижений: **{d['achievements']}**")

    if d.get("coming_soon"):
        parts.append("📅 Ещё не вышла — скидка на предзаказ")
    elif d.get("release_ts"):
        rd = datetime.fromtimestamp(d["release_ts"], tz=timezone.utc).astimezone(TZ)
        parts.append(f"📅 Релиз: {rd.strftime('%d.%m.%Y')}")

    ends = fmt_expiration(d["expiration"])
    if ends:
        parts.append(f"⏳ Скидка действует до: **{ends}**")

    if d["genres"]:
        parts.append(f"🎮 Жанры: {d['genres']}")

    parts.append(f"\n{d['description'] or 'Описание недоступно'}")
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


def post_batch(webhook_url, embeds):
    """Одна отправка в Discord с ретраями на 429 и временных ошибок."""
    for attempt in range(3):
        try:
            r = requests.post(webhook_url, json={"embeds": embeds}, timeout=30)
            if r.status_code == 429:
                wait = 10 * (attempt + 1)
                log.warning("Discord вернул 429, жду %d сек (попытка %d/3)", wait, attempt + 1)
                time.sleep(wait)
                continue
            r.raise_for_status()
            return
        except requests.RequestException as e:
            log.warning("Ошибка отправки в Discord: %s (попытка %d/3)", e, attempt + 1)
            time.sleep(5 * (attempt + 1))
    log.warning("Не удалось отправить пачку из %d карточек — пропускаю", len(embeds))


def send(webhook_url, embeds):
    """
    Отправка карточек пачками с ограничением по суммарной длине.
    Лимит Discord — 6000 символов на сообщение, поэтому держим запас 5500:
    пачка набирается, пока влезает, и уходит целиком.
    С полными описаниями в одно сообщение обычно помещается 3–4 карточки.
    """
    batch = []
    size = 0
    for e in embeds:
        ln = embed_size(e)
        if batch and (size + ln > EMBED_BATCH_LIMIT or len(batch) >= 10):
            post_batch(webhook_url, batch)
            batch = []
            size = 0
        batch.append(e)
        size += ln
    if batch:
        post_batch(webhook_url, batch)


def sort_key(item):
    """
    Группы: 0 — обычные игры; 1 — пустышки (меньше MIN_REVIEWS_SEND отзывов) — всегда в конце.
    Внутри группы — по убыванию оценки бота.
    """
    appid, (d, score) = item
    if (d["total_reviews"] or 0) < MIN_REVIEWS_SEND:
        group = 1
    else:
        group = 0
    return (group, -score)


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
    now_ts = time.time()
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

    # Кандидаты: новые игры + те, у кого мало онлайна (перепроверяем)
    retry_ids = [a for a, v in seen.items() if v["tier"] == -2]
    new_items = [a for a in appids if a not in seen]
    log.info("Новых игр к проверке: %d, перепроверка онлайна: %d (лимит новых: %d)",
             len(new_items), len(retry_ids), MAX_NEW_PER_RUN)

    by_tier = {}
    checked = 0
    skipped_online = 0
    skipped_free = 0
    for appid in new_items + retry_ids:
        if checked >= MAX_NEW_PER_RUN:
            break

        # Быстрая проверка онлайна ДО дорогих запросов
        players = fetch_players(appid)
        time.sleep(0.5)
        if players is None or players < MIN_PLAYERS:
            entry = seen.get(appid) or {"tier": -2, "misses": 0, "since": now_ts}
            entry["tier"] = -2
            entry["online_fails"] = entry.get("online_fails", 0) + 1
            if entry["online_fails"] >= ONLINE_RETRY_LIMIT:
                # Перепроверки кончились — помечаем как исключённую, больше не дёргаем
                entry["tier"] = -3
                skipped_online += 1
                log.info("Онлайн мал и не вырос (%s: %s) — больше не проверяю", appid, players)
            seen[appid] = entry
            continue

        details = fetch_details(appid, players=players)
        time.sleep(1)
        if details is None:
            continue  # не помечаем как seen — попробуем в следующий раз

        if details.get("type") != "game":
            seen[appid] = {"tier": -1, "misses": 0, "since": now_ts, "online_fails": 0}
            continue

        # Бесплатные без цены (free-to-play, промо без прайса) — не отправляем.
        # Скидка 100% отправляется: цена у неё есть (была initial, стала 0).
        if details["final"] is None or (details["final"] == 0 and details["discount"] != 100):
            seen[appid] = {"tier": -3, "misses": 0, "since": now_ts, "online_fails": 0}
            skipped_free += 1
            continue

        checked += 1
        level = tier_of(details["discount"])
        if level not in webhooks:
            seen[appid] = {"tier": level, "misses": 0, "since": now_ts, "online_fails": 0}
            continue

        score = compute_score(details, seen.get(appid, {}).get("since"), now_ts)
        by_tier.setdefault(level, []).append((appid, details, score))

    if skipped_free:
        log.info("Пропущено бесплатных без цены: %d", skipped_free)
    if skipped_online:
        log.info("Исключено после перепроверок онлайна: %d", skipped_online)

    # Отбираем лучшие игры по каждой вкладке: топ MAX_PER_TIER по оценке,
    # игры без отзывов отправляем только если мест не хватило.
    # Неотобранные игры НЕ помечаются как отправленные: на следующем прогоне
    # они снова смогут попасть в топ.
    total = 0
    for level in TIER_LEVELS:
        items = by_tier.get(level)
        if not items:
            continue

        good = [it for it in items if (it[1]["total_reviews"] or 0) >= MIN_REVIEWS_SEND]
        empty = [it for it in items if (it[1]["total_reviews"] or 0) < MIN_REVIEWS_SEND]
        good.sort(key=lambda x: -x[2])
        empty.sort(key=lambda x: -x[2])
        selected = good[:MAX_PER_TIER]
        if len(selected) < MAX_PER_TIER:
            selected += empty[:MAX_PER_TIER - len(selected)]

        log.info("Вкладка %s: отсканировано %d, отправляю топ-%d по оценке",
                 tier_label(level), len(items), len(selected))
        send(webhooks[level], [build_embed(appid, d, score) for appid, d, score in selected])
        for appid, d, score in selected:
            seen[appid] = {"tier": level, "misses": 0,
                           "since": seen.get(appid, {}).get("since", now_ts),
                           "online_fails": 0}
        total += len(selected)

    save_seen(seen)
    if total:
        log.info("Отправлено всего: %d игр", total)
    else:
        log.info("Новых скидок нет (остались в очереди на следующий запуск)")


if __name__ == "__main__":
    job()
