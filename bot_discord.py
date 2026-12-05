import json, logging
from datetime import datetime, timezone, timedelta
import requests
from apscheduler.schedulers.blocking import BlockingScheduler

# ==================== НАСТРОЙКИ ====================

# URL вебхука из Discord (Настройки сервера -> Интеграции -> Вебхуки)
WEBHOOK_URL = "https://discord.com/api/webhooks/1578121086329946213/UttGMo5xK6wqSJLccmW_I-iaYMg8ujuaQ_WKf_P6TsJj2-0Ke-hnycBjSDKW8BEOaCU4"   # <-- вставь свой URL

# API-ключ с сайта pandascore.co (раздел API key в личном кабинете)
API_KEY = "YK38CQ8uY45IvTc0uSEdYMKa08TvhzdaKr9M7fDA4hdZvsocMKQ"                        # <-- вставь свой ключ

SEEN_FILE = "seen_tournaments_discord.json"   # история уже отправленных турниров
TZ = timezone(timedelta(hours=3))             # часовой пояс сообщений (МСК)

# Тест-режим: True = проверка каждые 60 секунд, False = каждый час
TEST_MODE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_discord_bot")

# ==================== ИСТОРИЯ ТУРНИРОВ ====================

def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()

def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f)

# ==================== ПОЛУЧЕНИЕ МАТЧЕЙ ====================

def tournament_key(m):
    """Уникальный ключ турнира: id лиги + id серии."""
    league_id = (m.get("league") or {}).get("id")
    serie_id = (m.get("serie") or {}).get("id")
    return f"{league_id}_{serie_id}"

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

# ==================== СБОРКА СООБЩЕНИЯ ====================

def build_message(matches):
    """Возвращает обычную строку (str). Никаких .encode() — requests сам закодирует в UTF-8."""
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

    lines = ["🏆 Ближайшие матчи CS2:"]
    for title, games in sorted(by_tournament.items()):
        lines.append("")
        lines.append(f"🎯 {title}")
        lines.extend(games)

    return "\n".join(lines)   # <-- именно str, без encode()

# ==================== ОТПРАВКА ====================

def send(text):
    """Шлёт сообщение в Discord, длинные тексты режет на части по 2000 символов."""
    chunks = [text[i:i + 1990] for i in range(0, len(text), 1990)]
    for chunk in chunks:
        r = requests.post(WEBHOOK_URL, json={"content": chunk}, timeout=30)
        if r.status_code != 204:
            print("Ответ Discord:", r.status_code, r.text)   # диагностика
        r.raise_for_status()

# ==================== ОСНОВНОЙ ЦИКЛ ====================

def job():
    try:
        matches = fetch_upcoming_matches()
        seen = load_seen()

        tour_ids = {tournament_key(m) for m in matches}
        new = tour_ids - seen
        if not new:
            log.info("Новых турниров нет")
            return

        fresh = [m for m in matches if tournament_key(m) in new]
        message = build_message(fresh)

        # --- Отладка: убери, когда всё заработает ---
        log.info("Тип сообщения: %s, длина: %d символов", type(message).__name__, len(message))
        log.info("Начало сообщения: %r", message[:120])
        # --------------------------------------------

        send(message)
        save_seen(seen | new)
        log.info("Отправлено в Discord: %d новых турниров", len(new))
    except Exception:
        log.exception("Ошибка в цикле")

# ==================== ЗАПУСК ====================

if __name__ == "__main__":
    scheduler = BlockingScheduler(timezone="Europe/Moscow")
    if TEST_MODE:
        scheduler.add_job(job, "interval", minutes=1, next_run_time=datetime.now())
        log.info("Discord-бот запущен в ТЕСТ-режиме (проверка каждую минуту)")
    else:
        scheduler.add_job(job, "interval", hours=1, next_run_time=datetime.now())
        log.info("Discord-бот запущен (проверка каждый час)")
    scheduler.start()
