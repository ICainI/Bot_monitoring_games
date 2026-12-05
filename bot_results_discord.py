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

SEEN_FILE = "seen_results_discord.json"
TZ = timezone(timedelta(hours=3))
HOURS_BACK = 3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_results_bot")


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
    return str(m.get("id"))


def fetch_past_matches():
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=HOURS_BACK)
    r = requests.get(
        "https://api.pandascore.co/csgo/matches/past",
        params={
            "token": API_KEY,
            "per_page": 100,
            "sort": "begin_at",
            "range[end_at]": "{},{}".format(since.isoformat(), now.isoformat()),
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def extract_scores(m):
    opponents_list = m.get("opponents") or []
    results = m.get("results")
    scores_by_id = {}
    if isinstance(results, list):
        for entry in results:
            if isinstance(entry, dict) and entry.get("team_id") is not None:
                scores_by_id[entry["team_id"]] = entry.get("score")
    elif isinstance(results, dict):
        sc = results.get("score") or []
        for i, item in enumerate(opponents_list[:2]):
            oid = (item.get("opponent") or {}).get("id")
            if oid is not None and i < len(sc):
                scores_by_id[oid] = sc[i]
    return opponents_list, scores_by_id


def build_results_message(matches):
    by_tournament = {}
    for m in matches:
        league = (m.get("league") or {}).get("name") or "Неизвестный турнир"
        serie = (m.get("serie") or {}).get("name") or ""
        title = "{} — {}".format(league, serie) if serie else league

        opponents_list, scores_by_id = extract_scores(m)
        if len(opponents_list) < 2:
            continue

        opp1 = opponents_list[0].get("opponent") or {}
        opp2 = opponents_list[1].get("opponent") or {}
        name1 = opp1.get("name") or "TBD"
        name2 = opp2.get("name") or "TBD"
        id1 = opp1.get("id")
        id2 = opp2.get("id")

        s1 = scores_by_id.get(id1, "?")
        s2 = scores_by_id.get(id2, "?")

        verdict = ""
        if isinstance(s1, int) and isinstance(s2, int):
            if s1 > s2:
                verdict = "победа — {}".format(name1)
            elif s2 > s1:
                verdict = "победа — {}".format(name2)
            else:
                verdict = "ничья"

        begin = m.get("begin_at") or m.get("original_scheduled_at")
        when_str = "время неизвестно"
        if begin:
            try:
                when = datetime.fromisoformat(begin.replace("Z", "+00:00"))
                when_str = when.astimezone(TZ).strftime("%d.%m %H:%M")
            except ValueError:
                pass

        line = "• {} — {} {} : {} {}".format(when_str, name1, s1, s2, name2)
        if verdict:
            line = line + " (🏆 {})".format(verdict)

        by_tournament.setdefault(title, []).append(line)

    lines = ["📊 Итоги матчей CS2 за последние {} ч:".format(HOURS_BACK)]
    for title, results in by_tournament.items():
        lines.append("")
        lines.append("🎯 {}".format(title))
        lines.extend(results)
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
    matches = fetch_past_matches()

    log.info("Получено матчей от API: %d", len(matches))

    seen = load_seen()
    new = [m for m in matches if match_key(m) not in seen]

    if not new:
        log.info("Новых завершённых матчей нет")
        return

    send(build_results_message(new))
    save_seen(seen | {match_key(m) for m in new})
    log.info("Опубликовано итогов: %d", len(new))


if __name__ == "__main__":
    job()
