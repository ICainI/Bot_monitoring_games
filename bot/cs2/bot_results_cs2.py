#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CS2-бот итогов (PandaScore → Discord).

Формат: карточка на завершённый матч. Без логотипов (thumbnail/footer убраны).
В описании — результаты по картам, если PandaScore отдаёт их в games[]:
    🗺 Карты:
    • Inferno — Team Spirit
    • Mirage — Team Spirit
Если карт в ответе нет — строки не добавляются (ничего не выдумываем).

Примечание: заголовок в Discord — обычный текст, ** там не рендерится,
победитель помечается 🏆 и зелёным цветом карточки.
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests


def _clean(raw):
    parts = re.findall(r"[A-Za-z0-9_-]+", raw or "")
    return max(parts, key=len) if parts else ""


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


API_KEY = _clean(os.getenv("PANDASCORE_TOKEN", ""))
WEBHOOK_URL = _clean_url(os.getenv("WEBHOOK_URL", ""))

# --- HLTV-рейтинг (бесплатный еженедельный JSON) ---
HLTV_URL = os.getenv("HLTV_URL",
                     "https://raw.githubusercontent.com/julienc91/hltv-ranking/rankings/latest.json")

# История — рядом со скриптом (bot/cs2/data/); путь привязан к самому скрипту.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
SEEN_FILE = os.path.join(BASE_DIR, "data", "seen_results_cs2.json")   # история уже отправленных итогов
TZ = timezone(timedelta(hours=3))         # часовой пояс сообщений (МСК)
SEND_PAUSE = float(os.getenv("SEND_PAUSE", "0.6"))  # пауза между сообщениями, с

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_discord_bot")


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


SEEN_LIMIT = 5000   # сколько последних записей хранить в истории


def save_seen(seen):
    tmp = SEEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(seen)[-SEEN_LIMIT:], f)
    os.replace(tmp, SEEN_FILE)


def match_key(m):
    """Уникальный ключ матча: id матча, с запасным вариантом."""
    if m.get("id") is not None:
        return f"m_{m['id']}"
    begin = m.get("begin_at") or ""
    names = "-".join(
        (o.get("opponent") or {}).get("name", "TBD") for o in m.get("opponents", [])
    )
    return f"raw_{begin}_{names}"


# ----------------------- HLTV-рейтинг -----------------------

def _norm(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9а-яё ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_hltv_cache = {}


def load_hltv_ranking():
    """Скачивает свежий снапшот рейтинга HLTV и строит индекс по названиям."""
    global _hltv_cache
    if _hltv_cache:
        return _hltv_cache
    try:
        r = requests.get(HLTV_URL, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception:
        log.warning("HLTV-рейтинг недоступен — номера показываться не будут")
        _hltv_cache = {"date": None, "index": {}}
        return _hltv_cache

    index = {}
    for entry in data.get("teams") or []:
        name = _norm(entry.get("name"))
        if name and name not in index:
            index[name] = entry
    _hltv_cache = {"date": data.get("date"), "index": index}
    log.info("HLTV-рейтинг от %s: %d команд", data.get("date"), len(index))
    return _hltv_cache


def hltv_entry(team):
    """Ищет команду в HLTV-рейтинге: точное имя → аббревиатура → подстрока (от 4 символов)."""
    cache = load_hltv_ranking()
    index = cache.get("index") or {}
    name = _norm(team.get("name"))
    acr = _norm(team.get("acronym") or "")
    if name and name in index:
        return index[name]
    if acr and acr in index:
        return index[acr]
    if name:
        for key, entry in index.items():
            if len(key) >= 4 and (key in name or name in key):
                return entry
    if acr and len(acr) >= 4:
        for key, entry in index.items():
            if key == acr:
                return entry
    return None


def hltv_suffix(op):
    """Строка «(HLTV #N)» для команды из рейтинга, иначе пустая строка."""
    entry = hltv_entry(op)
    return f" (HLTV #{entry['rank']})" if entry else ""


def fetch_past_matches():
    """Завершённые матчи за последние 3 часа."""
    now = datetime.now(timezone.utc)
    hours_back = now - timedelta(hours=3)
    r = requests.get(
        "https://api.pandascore.co/csgo/matches/past",
        params={
            "token": API_KEY,
            "per_page": 50,
            "range[end_at]": f"{hours_back.isoformat()},{now.isoformat()}",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def map_results_lines(m, names):
    """Строки результатов по картам из games[].

    Формат: «• Inferno — 13 : 9 — WIN Team Spirit» (первое число — счёт первой
    команды в title). Без счёта, но с победителем: «• Inferno — WIN Team Spirit».
    Если нет ни счёта, ни победителя — просто название карты.
    Если карт и счётов нет вовсе — [] (строки не показываем).
    """
    # id → имя для определения победителя карты
    id2name = {}
    for i, o in enumerate(m.get("opponents") or []):
        op = o.get("opponent") or {}
        if op.get("id") is not None:
            id2name[op["id"]] = names[i] if i < len(names) else op.get("name", "?")
    ids = [o.get("opponent", {}).get("id") for o in m.get("opponents", [])]

    games = [g for g in m.get("games") or [] if g.get("finished")]
    games.sort(key=lambda g: g.get("position") or 0)
    if not games:
        return []

    lines = []
    for g in games:
        gmap = g.get("map") or {}
        mname = gmap.get("name") or gmap.get("slug")
        if not mname:
            pos = g.get("position")
            mname = f"Карта {pos}" if pos else "Карта"

        # счёт по карте из results (список {team_id, score})
        rs = g.get("results") or []
        scores = {}
        for entry in rs if isinstance(rs, list) else []:
            tid = entry.get("team_id", entry.get("teamId"))
            if tid is not None:
                scores[tid] = entry.get("score")
        s1 = scores.get(ids[0]) if ids and ids[0] is not None else None
        s2 = scores.get(ids[1]) if len(ids) > 1 and ids[1] is not None else None

        wid = (g.get("winner") or {}).get("id")
        win_name = id2name.get(wid) if wid is not None else None
        if s1 is not None and s2 is not None:
            base = f"• {mname} — {s1} : {s2}"
            lines.append(f"{base} — WIN {win_name}" if win_name else base)
            continue
        if win_name:
            lines.append(f"• {mname} — WIN {win_name}")
        else:
            lines.append(f"• {mname}")
    return lines


def build_embeds(matches):
    """Собирает карточки итогов: одна карточка = один матч."""
    embeds = []
    for m in matches:
        opponents = [(o.get("opponent") or {}) for o in m.get("opponents", [])]
        names = [op.get("name", "TBD") for op in opponents]
        while len(names) < 2:
            names.append("TBD")
        ranks = [hltv_suffix(op) for op in opponents]
        while len(ranks) < 2:
            ranks.append("")

        league = (m.get("league") or {}).get("name", "Неизвестный турнир")
        serie = (m.get("serie") or {}).get("name", "")
        tour = f"{league} — {serie}" if serie else league

        # Счёт и победитель
        results = m.get("results") or []
        scores = {}
        for r_ in results:
            team_id = r_.get("team_id")
            scores[team_id] = r_.get("score", 0)
        winner_id = m.get("winner_id")

        score_str = ""
        winner_idx = None
        if m.get("opponents") and results:
            ids = [o.get("opponent", {}).get("id") for o in m.get("opponents", [])]
            parts = []
            for i, tid in enumerate(ids):
                s = scores.get(tid, "?")
                if tid is not None and tid == winner_id:
                    winner_idx = i
                parts.append(str(s))
            score_str = " : ".join(parts)

        begin = m.get("begin_at")
        when_str = ""
        if begin:
            when = datetime.fromisoformat(begin.replace("Z", "+00:00")).astimezone(TZ)
            when_str = f"\n🕒 Матч сыгран: {when.strftime('%d.%m %H:%M')} МСК"

        # Результаты по картам (если PandaScore их отдал в games[])
        map_lines = map_results_lines(m, names)
        maps_str = ""
        if map_lines:
            maps_str = "\n🗺 Карты:\n" + "\n".join(map_lines[:5])

        # Заголовок: победитель помечен 🏆 (Discord не рендерит ** в title)
        title = f"{names[0]}{ranks[0]} vs {names[1]}{ranks[1]}"
        if score_str:
            title = f"{names[0]}{ranks[0]} {score_str} {names[1]}{ranks[1]}"
        if winner_idx is not None:
            title = f"🏆 {title}"

        embed = {
            "title": title,
            "description": f"🎯 {tour}{when_str}{maps_str}"[:4096],
            "color": 0x57F287 if winner_idx is not None else 0x5865F2,
        }

        embeds.append(embed)
    return embeds


def send(embeds):
    # один итог — одно сообщение в канал (с паузой на случай лимитов вебхука)
    for i, e in enumerate(embeds):
        if i:
            time.sleep(SEND_PAUSE)
        r = requests.post(WEBHOOK_URL, json={"embeds": [e]}, timeout=30)
        r.raise_for_status()


def job():
    if not WEBHOOK_URL or not API_KEY:
        log.error("Нет WEBHOOK_URL или PANDASCORE_TOKEN — проверь секреты!")
        sys.exit(1)

    try:
        matches = fetch_past_matches()
        log.info("Получено завершённых матчей от API: %d", len(matches))
        seen = load_seen()

        match_ids = {match_key(m) for m in matches}
        new = match_ids - seen
        if not new:
            log.info("Новых завершённых матчей нет")
            return

        fresh = [m for m in matches if match_key(m) in new]
        # История сохраняется после КАЖДОЙ успешной отправки: если очередной
        # итог не ушёл, уже отправленные не продублируются на следующем прогоне.
        sent = 0
        for i, m in enumerate(fresh):
            if i:
                time.sleep(SEND_PAUSE)
            send(build_embeds([m]))
            seen.add(match_key(m))
            save_seen(seen)
            sent += 1
        log.info("Отправлено в Discord: %d итогов", sent)
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
