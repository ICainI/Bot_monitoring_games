#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CS2-бот расписания (PandaScore → Discord).

Формат: карточка на каждый матч. В описании — блок каждой команды:
    Название — HLTV #N · общий WR X% (N матчей) · против соперника Y%
    Состав: ник1, ник2, ... (или «нет данных»)
    Тренер: нет (PandaScore для CS2 тренеров не отдаёт)
Внизу — картинка «лого VS лого», как раньше.

Источники:
  PandaScore  /csgo/matches/upcoming        — будущие матчи, эмблемы команд
              /csgo/teams/{id}/matches      — вин-рейт и очный счёт (H2H)
              /csgo/teams/{id}              — состав (поле players)
              /csgo/teams/{id}/stats        — топ-карта (план Historical; при 403 — «нет данных»)
  HLTV        бесплатный JSON-экспорт мирового рейтинга (номер, состав пятерки)

HLTV-рейтинг: если команда не нашлась в рейтинге — номер не показывается.
Состав берётся из HLTV, если команда в рейтинге; иначе из PandaScore (active=True).
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from io import BytesIO

import requests
from PIL import Image, ImageDraw, ImageFont


def _clean(raw):
    parts = re.findall(r"[A-Za-z0-9_-]+", raw or "")
    return max(parts, key=len) if parts else ""


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


API_KEY = _clean(os.getenv("PANDASCORE_TOKEN", ""))
WEBHOOK_URL = _clean_url(os.getenv("WEBHOOK_URL", ""))

SEEN_FILE = "data/seen_tournaments_discord.json"   # история уже отправленных матчей
TZ = timezone(timedelta(hours=3))                  # часовой пояс сообщений (МСК)

# --- Вин-рейт и H2H ---
WR_RANGE_DAYS = int(os.getenv("WR_RANGE_DAYS", "90"))       # окно расчёта, дней
WR_PER_PAGE = int(os.getenv("WR_PER_PAGE", "100"))          # сколько последних матчей брать
WR_MIN_MATCHES = int(os.getenv("WR_MIN_MATCHES", "3"))      # меньше матчей — «нет данных»
MAX_WR_REQUESTS = int(os.getenv("MAX_WR_REQUESTS", "40"))   # максимум запросов матчей команд за прогон
MAX_ROSTER_REQUESTS = int(os.getenv("MAX_ROSTER_REQUESTS", "20"))  # запросов /teams/{id} за прогон
WR_PAUSE = float(os.getenv("WR_PAUSE", "0.2"))              # пауза между запросами, с

# --- Топ-карта ---
TOP_MAP_GAMES = int(os.getenv("TOP_MAP_GAMES", "50"))        # сколько последних игр анализировать
TOP_MAP_MIN_GAMES = int(os.getenv("TOP_MAP_MIN_MATCHES", "3"))  # минимум игр на карте для показа
MAX_STATS_REQUESTS = int(os.getenv("MAX_STATS_REQUESTS", "40"))  # запросов /csgo/teams/{id}/stats за прогон

# --- HLTV-рейтинг ---
HLTV_URL = os.getenv("HLTV_URL",
                     "https://raw.githubusercontent.com/julienc91/hltv-ranking/rankings/latest.json")

# --- Лимиты поста ---
MAX_MATCHES_PER_RUN = int(os.getenv("MAX_MATCHES_PER_RUN", "0"))  # 0 — без ограничения

# --- Картинка ---
LOGO_SIZE = 256          # высота картинки с эмблемами
FONT_CANDIDATES = [
    "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

TBD_ALIASES = {"tbd", "tba", "unknown", ""}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_discord_bot")


def _get_font(size):
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


def match_key(m):
    """Уникальный ключ матча: id матча, с запасным вариантом."""
    if m.get("id") is not None:
        return f"m_{m['id']}"
    begin = m.get("begin_at") or ""
    names = "-".join(
        (o.get("opponent") or {}).get("name", "TBD") for o in m.get("opponents", [])
    )
    return f"raw_{begin}_{names}"


def has_real_teams(m):
    """True, если обе команды определены (не TBD и не пустые)."""
    opponents = [o.get("opponent") or {} for o in m.get("opponents", [])]
    names = [op.get("name", "") for op in opponents]
    if len(names) < 2:
        return False
    return all(n and n.strip().lower() not in TBD_ALIASES for n in names)


# ----------------------- PandaScore -----------------------

def ps_get(path, params, retries=3):
    headers = {"Authorization": f"Bearer {API_KEY}"}
    for attempt in range(retries):
        try:
            r = requests.get(f"https://api.pandascore.co{path}",
                             params=params, headers=headers, timeout=30)
        except requests.RequestException as e:
            log.warning("PandaScore: %s (%s)", e, path)
            time.sleep(1 + attempt)
            continue
        if r.status_code == 200:
            return r.json()
        log.warning("PandaScore %s → HTTP %s: %s", path, r.status_code, r.text[:150])
        if r.status_code == 429:
            time.sleep(2 * (attempt + 1))
    return None


def fetch_upcoming_matches():
    now = datetime.now(timezone.utc).isoformat()
    week_ahead = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    return ps_get("/csgo/matches/upcoming", {
        "per_page": 50,
        "range[begin_at]": f"{now},{week_ahead}",
    }) or []


def _opponent_ids(m, team_id):
    return {(o.get("opponent") or {}).get("id") for o in m.get("opponents", [])}


def fetch_team_matches(team_id):
    """Последние матчи команды за окно WR_RANGE_DAYS (список или [])."""
    since = (datetime.now(timezone.utc) - timedelta(days=WR_RANGE_DAYS)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    data = ps_get(f"/csgo/teams/{team_id}/matches", {
        "per_page": WR_PER_PAGE,
        "range[begin_at]": f"{since},{now}",
    })
    if not isinstance(data, list):
        return []
    # страховка: матч обязан содержать эту команду
    return [m for m in data if team_id in _opponent_ids(m, team_id)]


def team_wr(team_id, matches):
    """Общий вин-рейт: (pct, всего_матчей) или (None, n)."""
    wins = played = 0
    for m in matches:
        if m.get("status") != "finished":
            continue
        played += 1
        winner = m.get("winner_id") or (m.get("winner") or {}).get("id")
        if winner == team_id:
            wins += 1
    if played < WR_MIN_MATCHES:
        return None, played
    return round(wins / played * 100), played


def h2h(team_a, team_b, matches_a):
    """Очный счёт пары по матчам team_a: (победы_a, победы_b, всего_игр) или None."""
    wins_a = wins_b = played = 0
    for m in matches_a:
        if team_b not in _opponent_ids(m, team_a):
            continue
        if m.get("status") != "finished":
            continue
        played += 1
        winner = m.get("winner_id") or (m.get("winner") or {}).get("id")
        if winner == team_a:
            wins_a += 1
        elif winner == team_b:
            wins_b += 1
    if played < 1:
        return None
    return wins_a, wins_b, played


def fetch_team_detail(team_id):
    """Объект команды с полем players (состав PandaScore)."""
    return ps_get(f"/csgo/teams/{team_id}", {}) or {}


_stats_unavailable = False  # /stats требует план Historical; после 403 больше не дёргаем


def fetch_team_stats(team_id):
    """Статистика команды по играм (/csgo/teams/{id}/stats, план Historical).

    Возвращает объект с last_games (карта, победитель) или None.
    """
    global _stats_unavailable
    if _stats_unavailable:
        return None
    headers = {"Authorization": f"Bearer {API_KEY}"}
    try:
        r = requests.get(f"https://api.pandascore.co/csgo/teams/{team_id}/stats",
                         params={"games_count": TOP_MAP_GAMES}, headers=headers, timeout=30)
    except requests.RequestException as e:
        log.warning("PandaScore stats: %s", e)
        return None
    if r.status_code == 403:
        _stats_unavailable = True
        log.warning("Топ-карты недоступны: план PandaScore не включает /stats (нужен Historical)")
        return None
    if r.status_code != 200:
        log.warning("PandaScore stats → HTTP %s", r.status_code)
        return None
    try:
        return r.json()
    except ValueError:
        return None


def top_map(team_id, stats_data):
    """Лучшая карта: (название, % побед, побед, всего игр) или None.

    Считает по last_games из /csgo/teams/{id}/stats; на карте должно быть
    минимум TOP_MAP_MIN_GAMES игр.
    """
    counts = {}
    wins = {}
    for g in (stats_data or {}).get("last_games") or []:
        if not g.get("finished"):
            continue
        mname = ((g.get("map") or {}).get("name") or "?")
        counts[mname] = counts.get(mname, 0) + 1
        if (g.get("winner") or {}).get("id") == team_id:
            wins[mname] = wins.get(mname, 0) + 1
    best = None
    for name, played in counts.items():
        if played < TOP_MAP_MIN_GAMES:
            continue
        w = wins.get(name, 0)
        pct = w / played * 100
        if best is None or pct > best[1] or (pct == best[1] and played > best[2]):
            best = (name, round(pct), w, played)
    return best


def team_roster_panda(team_detail):
    """Активные игроки из PandaScore: список ников."""
    players = []
    for p in (team_detail or {}).get("players") or []:
        if p.get("active") is False:
            continue
        nick = p.get("name") or ""
        if nick:
            players.append(nick)
    return players


class StatsFetcher:
    """Кеш списков матчей/составов команд + бюджет запросов на прогон."""

    def __init__(self):
        self._matches = {}
        self._wr = {}
        self._roster = {}
        self._stats = {}
        self._topmap = {}
        self.budget = MAX_WR_REQUESTS
        self.roster_budget = MAX_ROSTER_REQUESTS
        self.stats_budget = MAX_STATS_REQUESTS

    def matches(self, team_id):
        if team_id not in self._matches:
            if self.budget <= 0:
                self._matches[team_id] = []
            else:
                self._matches[team_id] = fetch_team_matches(team_id)
                self.budget -= 1
                time.sleep(WR_PAUSE)
        return self._matches[team_id]

    def wr(self, team_id):
        if team_id not in self._wr:
            self._wr[team_id] = team_wr(team_id, self.matches(team_id))
        return self._wr[team_id]

    def h2h(self, a, b):
        return h2h(a, b, self.matches(a))

    def roster(self, team_id):
        if team_id not in self._roster:
            if self.roster_budget <= 0:
                self._roster[team_id] = []
            else:
                self._roster[team_id] = team_roster_panda(fetch_team_detail(team_id))
                self.roster_budget -= 1
                time.sleep(WR_PAUSE)
        return self._roster[team_id]

    def top_map(self, team_id):
        if team_id not in self._topmap:
            if self.stats_budget <= 0:
                self._topmap[team_id] = None
            else:
                self._topmap[team_id] = top_map(team_id, fetch_team_stats(team_id))
                self.stats_budget -= 1
                time.sleep(WR_PAUSE)
        return self._topmap[team_id]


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


def roster_for(team, stats):
    """Состав команды: из HLTV-рейтинга, если там есть; иначе из PandaScore."""
    entry = team.get("_hltv")
    if entry and entry.get("players"):
        nicks = [p.get("name") or "" for p in entry["players"]]
        return [n for n in nicks if n]
    return stats.roster(team["id"]) if team.get("id") is not None else []


# ----------------------- Картинка «лого VS лого» -----------------------

def _load_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        return Image.open(BytesIO(r.content)).convert("RGBA")
    except Exception:
        return None


def build_vs_image(url1, url2):
    """Склеивает две эмблемы в одну картинку 'лого — VS — лого'.

    Возвращает BytesIO с PNG или None, если хоть одной эмблемы нет.
    """
    img1 = _load_image(url1)
    img2 = _load_image(url2)
    if not img1 or not img2:
        return None

    def prep(img):
        img = img.copy()
        img.thumbnail((LOGO_SIZE, LOGO_SIZE), Image.LANCZOS)
        return img

    img1, img2 = prep(img1), prep(img2)

    margin, gap = 12, 70
    h = LOGO_SIZE + margin * 2
    w = margin + img1.width + gap + img2.width + margin
    canvas = Image.new("RGBA", (w, h), (32, 34, 37, 255))  # тёмный фон Discord

    canvas.paste(img1, (margin, (h - img1.height) // 2), img1)
    canvas.paste(img2, (margin + img1.width + gap, (h - img2.height) // 2), img2)

    d = ImageDraw.Draw(canvas)
    font = _get_font(40)
    text = "VS"
    bbox = d.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    cx = margin + img1.width + gap // 2
    d.text(
        (cx - tw / 2 - bbox[0], h / 2 - th / 2 - bbox[1]),
        text,
        font=font,
        fill=(235, 235, 235, 255),
    )

    buf = BytesIO()
    canvas.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf


# ----------------------- Пост -----------------------

def _plural(n, one, few, many):
    n = n % 100
    if 11 <= n <= 14:
        return many
    d = n % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


def when_of(m):
    begin = m.get("begin_at")
    if begin:
        when = datetime.fromisoformat(begin.replace("Z", "+00:00")).astimezone(TZ)
        return when.strftime("%d.%m %H:%M") + " МСК"
    return "время TBD"


def team_block(opp, other_name, stats):
    """Блок одной команды: HLTV №, общий WR, WR против соперника, состав, тренер."""
    name = opp.get("name", "TBD")
    parts = []

    entry = opp.get("_hltv")
    hltv = f" · HLTV #{entry['rank']}" if entry else ""

    wr = opp.get("_wr")
    if wr and wr[0] is not None:
        parts.append(f"общий WR {wr[0]}% из {wr[1]} "
                     f"{_plural(wr[1], 'матча', 'матчей', 'матчей')}")

    hh = opp.get("_h2h")
    if hh:
        wins, played = hh
        parts.append(f"против {other_name} {round(wins / played * 100)}% ({played} "
                     f"{_plural(played, 'матч', 'матча', 'матчей')})")

    head = f"**{name}**{hltv}" + (f" — " + " · ".join(parts) if parts else "")

    roster = roster_for(opp, stats)
    roster_str = ", ".join(roster[:5]) if roster else "нет данных"

    tm = stats.top_map(opp["id"]) if (stats and opp.get("id") is not None) else None
    if tm:
        map_line = (f"Топ-карта: {tm[0]} ({tm[1]}%, {tm[2]} из {tm[3]} "
                    f"{_plural(tm[3], 'игры', 'игр', 'игр')})")
    else:
        map_line = "Топ-карта: нет данных"

    return (f"{head}\n"
            f"Состав: {roster_str}\n"
            f"{map_line}")


def build_card(m, stats):
    """Карточка матча: два блока команд + турнир + время + картинка с эмблемами."""
    opponents = [(o.get("opponent") or {}) for o in m.get("opponents", [])]
    names = [op.get("name", "TBD") for op in opponents]
    while len(names) < 2:
        names.append("TBD")
    logos = [op.get("image_url") for op in opponents]

    league = (m.get("league") or {}).get("name", "Неизвестный турнир")
    serie = (m.get("serie") or {}).get("name", "")
    tour = f"{league} — {serie}" if serie else league

    block1 = team_block(opponents[0] if opponents else {}, names[1], stats)
    block2 = team_block(opponents[1] if len(opponents) > 1 else {}, names[0], stats)

    descr = (f"{block1}\n\n"
             f"{block2}")

    embed = {
        "title": f"{names[0]} 🆚 {names[1]}",
        "color": 0x5865F2,
        "description": descr[:4096],
        "fields": [
            {"name": "🏆 Турнир", "value": tour, "inline": False},
            {"name": "🕒 Начало", "value": when_of(m), "inline": False},
        ],
        "footer": {"text": "CS2"},
    }

    buf = build_vs_image(logos[0] if logos else None,
                         logos[1] if len(logos) > 1 else None)
    if buf is None:
        # Если обе эмблемы не скачались — хотя бы одна, как раньше
        if logos and logos[0]:
            embed["thumbnail"] = {"url": logos[0]}

    return {"embed": embed, "png": buf}


def build_cards(matches, stats):
    return [build_card(m, stats) for m in matches]


def send(cards):
    # Discord принимает максимум 10 embeds и 10 файлов в одном сообщении
    for i in range(0, len(cards), 10):
        chunk = cards[i:i + 10]
        payload = {"embeds": [c["embed"] for c in chunk]}
        files = []
        attachments = []
        for n, c in enumerate(chunk):
            if c["png"]:
                fn = f"vs_{i + n}.png"
                payload["embeds"][n]["image"] = {"url": f"attachment://{fn}"}
                attachments.append({"id": n, "filename": fn})
                files.append((f"files[{n}]", (fn, c["png"], "image/png")))
        if attachments:
            payload["attachments"] = attachments
            r = requests.post(
                WEBHOOK_URL,
                data={"payload_json": json.dumps(payload)},
                files=files,
                timeout=30,
            )
        else:
            r = requests.post(WEBHOOK_URL, json=payload, timeout=30)
        r.raise_for_status()


def enrich(matches):
    """Подтягивает WR, H2H, HLTV-рейтинг и составы для каждого матча."""
    load_hltv_ranking()
    stats = StatsFetcher()
    pairs = {}
    for m in matches:
        opponents = [(o.get("opponent") or {}) for o in m.get("opponents", [])]
        a = opponents[0].get("id") if opponents else None
        b = opponents[1].get("id") if len(opponents) > 1 else None
        for opp in opponents:
            if opp.get("id") is None:
                continue
            opp["_wr"] = stats.wr(opp["id"])
            opp["_hltv"] = hltv_entry(opp)
        if a is not None and b is not None:
            key = frozenset((a, b))
            if key not in pairs:
                res = stats.h2h(a, b)
                if res:
                    wa, wb, played = res
                    pairs[key] = {a: (wa, played), b: (wb, played)}
                else:
                    pairs[key] = None
            res = pairs[key]
            for opp in opponents:
                opp["_h2h"] = (res.get(opp["id"]) if res else None)
        else:
            for opp in opponents:
                opp["_h2h"] = None
    return matches, stats


def job():
    if not WEBHOOK_URL or not API_KEY:
        log.error("Нет WEBHOOK_URL или PANDASCORE_TOKEN — проверь секреты!")
        sys.exit(1)

    try:
        matches = fetch_upcoming_matches()
        log.info("Получено матчей от API: %d", len(matches))

        matches = [m for m in matches if has_real_teams(m)]
        log.info("Матчей с определёнными командами: %d", len(matches))

        if MAX_MATCHES_PER_RUN > 0:
            matches.sort(key=lambda m: m.get("begin_at") or "")
            matches = matches[:MAX_MATCHES_PER_RUN]

        seen = load_seen()

        match_ids = {match_key(m) for m in matches}
        new = match_ids - seen
        if not new:
            log.info("Новых матчей нет")
            return

        fresh = sorted([m for m in matches if match_key(m) in new],
                       key=lambda m: m.get("begin_at") or "")
        log.info("Новых матчей к отправке: %d", len(fresh))

        fresh, stats = enrich(fresh)
        cards = build_cards(fresh, stats)
        send(cards)
        save_seen(seen | new)
        log.info("Отправлено в Discord: %d новых матчей", len(new))
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
