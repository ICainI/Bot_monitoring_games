import json
import logging
from datetime import datetime, timezone, timedelta

import requests
from apscheduler.schedulers.blocking import BlockingScheduler

# ==================== НАСТРОЙКИ ====================

WEBHOOK_URL = "https://discord.com/api/webhooks/1578131235736256622/7XM9E9czva9eAY5L8kgAbdD_SsNVWFm4KH1J_71vK5nY7SQiEg4-maZ4cM04ciN53cEu"  # <-- вставь свой URL
API_KEY = "YK38CQ8uY45IvTc0uSEdYMKa08TvhzdaKr9M7fDA4hdZvsocMKQ"                       # <-- вставь свой ключ

SEEN_FILE = "seen_results_discord.json"
TZ = timezone(timedelta(hours=3))   # МСК

HOURS_BACK = 3      # окно поиска завершённых матчей, часов
TOP_ONLY = False    # True = только крупные турниры
TEST_MODE = False    # True = каждые 5 минут, False = каждый час

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_results_bot")

# ==================== ИСТОРИЯ ====================


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)


# ==================== API ====================


def match_key(m):
    return str(m.get("id"))


def is_important(m):
    league = ((m.get("league") or {}).get("name") or "").lower()
    keywords = ("major", "blast", "iem", "esl pro", "esl challenger",
                "pera", "starladder", "pgl")
    return any(k in league for k in keywords)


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


# ==================== СЧЁТ МАТЧА ====================


def extract_scores(m):
    """Возвращает (список оппонентов, словарь {id_команды: счёт})."""
    opponents_list = m.get("opponents") or []
    results = m.get("results")
    scores_by_id = {}

    if isinstance(results, list):
        # Формат: [{'team_id': 131505, 'score': 1}, {'team_id': 3218, 'score': 2}]
        for entry in results:
            if isinstance(entry, dict):
                tid = entry.get("team_id")
                if tid is not None:
                    scores_by_id[tid] = entry.get("score")
    elif isinstance(results, dict):
        # Запасной формат: {'score': [1, 2]}
        sc = results.get("score") or []
        for i, item in enumerate(opponents_list[:2]):
            oid = (item.get("opponent") or {}).get("id")
            if oid is not None and i < len(sc):
                scores_by_id[oid] = sc[i]

    return opponents_list, scores_by_id


# ==================== СБОРКА СООБЩЕНИЯ ====================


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

        if s1 == "?" or s2 == "?":
            log.info("Нет счёта у матча %s. Поле results: %r",
                     m.get("id"), m.get("results"))

        verdict = ""
        if isinstance(s1, int) and isinstance(s2, int):
            if s1 > s2:
                verdict = "победа — {}".format(name1)
            elif s2 > s1:
                verdict = "победа — {}".format(name2)
            else:
                verdict = "ничья"

        begin = m.get("begin_at") or m.get("original_scheduled_at")
        if begin:
            try:
                when = datetime.fromisoformat(begin.replace("Z", "+00:00"))
                when_str = when.astimezone(TZ).strftime("%d.%m %H:%M")
            except ValueError:
                when_str = "время неизвестно"
        else:
            when_str = "время неизвестно"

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


# ==================== ОТПРАВКА ====================


def send(text):
    chunks = [text[i:i + 1990] for i in range(0, len(text), 1990)]
    for chunk in chunks:
        r = requests.post(WEBHOOK_URL, json={"content": chunk}, timeout=30)
        if r.status_code != 204:
            print("Ответ Discord:", r.status_code, r.text)
        r.raise_for_status()


# ==================== ОСНОВНОЙ ЦИКЛ ====================


def job():
    try:
        matches = fetch_past_matches()
        log.info("Получено матчей от API: %d", len(matches))

        if TOP_ONLY:
            matches = [m for m in matches if is_important(m)]

        seen = load_seen()
        new = [m for m in matches if match_key(m) not in seen]

        if not new:
            log.info("Новых завершённых матчей нет")
            return

        send(build_results_message(new))
        save_seen(seen | {match_key(m) for m in new})
        log.info("Опубликовано итогов: %d", len(new))
    except Exception:
        log.exception("Ошибка в цикле")


# ==================== ЗАПУСК ====================


if __name__ == "__main__":
    scheduler = BlockingScheduler(timezone="Europe/Moscow")
    if TEST_MODE:
        scheduler.add_job(job, "interval", minutes=5, next_run_time=datetime.now())
        log.info("Бот итогов запущен в ТЕСТ-режиме (каждые 5 минут)")
    else:
        scheduler.add_job(job, "interval", hours=1, next_run_time=datetime.now())
        log.info("Бот итогов запущен (каждый час)")
    scheduler.start()