import json
import logging
import os
import re
import sys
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

SEEN_FILE = "seen_tournaments_discord.json"   # история уже отправленных матчей
TZ = timezone(timedelta(hours=3))             # часовой пояс сообщений (МСК)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_discord_bot")

# Плейсхолдеры, которые PandaScore ставит вместо названий команд
TBD_ALIASES = {"tbd", "tba", "unknown", ""}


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


def fetch_upcoming_matches():
    now = datetime.now(timezone.utc).isoformat()
    week_ahead = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    r = requests.get(
        "https://api.pandascore.co/csgo/matches/upcoming",
        params={
            "token": API_KEY,
            "per_page": 50,
            "range[begin_at]": f"{now},{week_ahead}",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def build_embeds(matches):
    """Собирает список Discord-карточек: одна карточка = один матч."""
    embeds = []
    for m in matches:
        opponents = [(o.get("opponent") or {}) for o in m.get("opponents", [])]
        names = [op.get("name", "TBD") for op in opponents]
        while len(names) < 2:
            names.append("TBD")
        logos = [op.get("image_url") for op in opponents]

        league = (m.get("league") or {}).get("name", "Неизвестный турнир")
        serie = (m.get("serie") or {}).get("name", "")
        tour = f"{league} — {serie}" if serie else league

        begin = m.get("begin_at")
        if begin:
            when = datetime.fromisoformat(begin.replace("Z", "+00:00")).astimezone(TZ)
            when_str = when.strftime("%d.%m %H:%M") + " МСК"
        else:
            when_str = "время TBD"

        embed = {
            "title": f"{names[0]} vs {names[1]}",
            "description": f"🎯 {tour}\n🕒 {when_str}",
            "color": 0x5865F2,
        }
        # Логотип первой команды — большая картинка справа
        if logos and logos[0]:
            embed["thumbnail"] = {"url": logos[0]}
        # Логотип второй команды — маленькая иконка внизу рядом с именем
        if len(logos) > 1 and logos[1]:
            embed["footer"] = {"text": names[1], "icon_url": logos[1]}

        embeds.append(embed)
    return embeds


def send(embeds):
    # Discord принимает максимум 10 embeds в одном сообщении
    for i in range(0, len(embeds), 10):
        r = requests.post(WEBHOOK_URL, json={"embeds": embeds[i:i + 10]}, timeout=30)
        r.raise_for_status()


def job():
    if not WEBHOOK_URL or not API_KEY:
        log.error("Нет WEBHOOK_URL или PANDASCORE_TOKEN — проверь секреты!")
        sys.exit(1)

    try:
        matches = fetch_upcoming_matches()
        log.info("Получено матчей от API: %d", len(matches))

        matches = [m for m in matches if has_real_teams(m)]
        log.info("Матчей с определёнными командами: %d", len(matches))

        seen = load_seen()

        match_ids = {match_key(m) for m in matches}
        new = match_ids - seen
        if not new:
            log.info("Новых матчей нет")
            return

        fresh = [m for m in matches if match_key(m) in new]
        send(build_embeds(fresh))
        save_seen(seen | new)
        log.info("Отправлено в Discord: %d новых матчей", len(new))
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
