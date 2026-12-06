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


def build_message(matches):
    by_tournament = {}
    for m in matches:
        league = (m.get("league") or {}).get("name", "Неизвестный турнир")
        serie = (m.get("serie") or {}).get("name", "")
        title = f"{league} — {serie}" if serie else league

        teams = " vs ".join(
            (o.get("opponent") or {}).get("name", "TBD")
            for o in m.get("opponents", [])
        ) or "TBD"

        begin = m.get("begin_at")
        if begin:
            when = datetime.fromisoformat(begin.replace("Z", "+00:00")).astimezone(TZ)
            when_str = when.strftime("%d.%m %H:%M")
        else:
            when_str = "время TBD"

        by_tournament.setdefault(title, []).append(f"  • {when_str} — {teams}")

    lines = ["🏆 Новые матчи CS2:"]
    for title, games in sorted(by_tournament.items()):
        lines.append("")
        lines.append(f"🎯 {title}")
        lines.extend(games)

    return "\n".join(lines)


def send(text):
    chunks = [text[i:i + 1990] for i in range(0, len(text), 1990)]
    for chunk in chunks:
        r = requests.post(WEBHOOK_URL, json={"content": chunk}, timeout=30)
        r.raise_for_status()


def job():
    if not WEBHOOK_URL or not API_KEY:
        log.error("Нет WEBHOOK_URL или PANDASCORE_TOKEN — проверь секреты!")
        sys.exit(1)

    log.info("Длина ключа после очистки: %d", len(API_KEY))
    log.info("Вебхук: начинается с %s..., длина %d", WEBHOOK_URL[:12], len(WEBHOOK_URL))

    try:
        matches = fetch_upcoming_matches()
        log.info("Получено матчей от API: %d", len(matches))
        seen = load_seen()

        match_ids = {match_key(m) for m in matches}
        new = match_ids - seen
        if not new:
            log.info("Новых матчей нет")
            return

        fresh = [m for m in matches if match_key(m) in new]
        send(build_message(fresh))
        save_seen(seen | new)
        log.info("Отправлено в Discord: %d новых матчей", len(new))
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
