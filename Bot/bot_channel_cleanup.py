#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Discord-бот очистки каналов: держит в заданных каналах не более
KEEP_PER_CHANNEL (по умолчанию 50) последних сообщений. Всё, что старше,
удаляется. Чистятся и свежие, и давно отправленные сообщения.

Работает через REST API Discord с токеном бота из секрета DISCORD_BOT_TOKEN
(бот должен быть на сервере и иметь право «Управлять сообщениями»).

Каналы задаются списком CLEANUP_CHANNELS через запятую (env); если не задан —
используется встроенный список DEFAULT_CHANNELS.
"""

import os
import re
import sys
import time
import logging
from datetime import datetime, timezone

import requests

# ----------------------- настройки -----------------------

TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()

DEFAULT_CHANNELS = [
    1579500939268718612,  # скидки-100
    1579501024656363551,  # скидки-80-99
    1579501206936621246,  # скидки-50-79
    1579501306719109263,  # скидки-до-49
    1578119757402476584,  # cs_2_матч
    1578131192807424020,  # cs_2_итог
    1585059662242386060,  # халява
    1585099360319045713,  # игровые-новости
    1585099421543301172,  # слово-дня
    1585099457366851664,  # мем-дня
    1586466277906714795,  # программы
]

KEEP_PER_CHANNEL = int(os.environ.get("KEEP_PER_CHANNEL", "50"))   # сколько сообщений оставлять
MAX_DELETE_PER_RUN = int(os.environ.get("MAX_DELETE_PER_RUN", "200"))  # максимум удалений за прогон на канал
MAX_SCAN = int(os.environ.get("MAX_SCAN", "2000"))                 # потолок сканирования на канал
DELETE_PAUSE = float(os.environ.get("DELETE_PAUSE", "0.5"))        # пауза между одиночными удалениями, с
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "600"))    # бюджет всего прогона, с (0 — без лимита)
BULK_WINDOW_DAYS = 14  # Discord: bulk-delete только для сообщений младше 14 дней

# Сканировать достаточно, чтобы найти первые KEEP_PER_CHANNEL (не трогаем) и
# до MAX_DELETE_PER_RUN лишних. Глубже копать не нужно — остаток подберёт
# следующий прогон (он каждые 3 часа). Экономит десятки запросов на канал.
SCAN_LIMIT = min(MAX_SCAN, KEEP_PER_CHANNEL + MAX_DELETE_PER_RUN + 50)

API = "https://discord.com/api/v10"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("channel_cleanup")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "ChaosCommitteeCleanup/1.0"})


def parse_channels(raw):
    ids = []
    for part in re.split(r"[,\s]+", raw or ""):
        if part.isdigit() and int(part) not in ids:
            ids.append(int(part))
    return ids


CHANNELS = parse_channels(os.environ.get("CLEANUP_CHANNELS", "")) or DEFAULT_CHANNELS


# ----------------------- HTTP -----------------------

def api(method, path, params=None, json_body=None, retries=4):
    """Запрос к Discord API с обработкой 429 и ретраев. Возвращает Response или None."""
    headers = {"Authorization": f"Bot {TOKEN}"}
    for attempt in range(retries):
        try:
            r = SESSION.request(method, API + path, headers=headers,
                                params=params, json=json_body, timeout=30)
        except requests.RequestException as e:
            log.warning("Сеть: %s (%s %s)", e, method, path)
            time.sleep(1 + attempt)
            continue
        if r.status_code == 429:
            try:
                retry = r.json().get("retry_after", 1.0)
            except ValueError:
                retry = 1.0
            time.sleep(float(retry) + 0.5)
            continue
        if r.status_code in (200, 201, 204):
            return r
        log.warning("Discord %s %s → HTTP %s: %s", method, path, r.status_code, r.text[:150])
        time.sleep(1 + attempt)
    return None


def fetch_all_messages(channel_id):
    """Сообщения канала (новые → старые), не глубже SCAN_LIMIT."""
    out = []
    before = None
    while len(out) < SCAN_LIMIT:
        params = {"limit": 100}
        if before:
            params["before"] = before
        r = api("GET", f"/channels/{channel_id}/messages", params=params)
        if r is None:
            break
        batch = r.json()
        if not batch:
            break
        out.extend(batch)
        before = batch[-1]["id"]
        if len(batch) < 100:
            break
        time.sleep(0.4)
    return out[:SCAN_LIMIT]


def msg_age_days(msg):
    try:
        ts = datetime.fromisoformat(msg["timestamp"]).replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0
    except (KeyError, ValueError):
        return 0.0  # неизвестный возраст — считаем свежим (безопаснее для bulk)


# ----------------------- очистка -----------------------

def cleanup_channel(channel_id, deadline=None):
    messages = fetch_all_messages(channel_id)
    total = len(messages)
    if total <= KEEP_PER_CHANNEL:
        log.info("Канал %s: %d сообщений ≤ %d — чистить нечего", channel_id, total, KEEP_PER_CHANNEL)
        return 0

    # messages идут новыми вперёд; всё после первых KEEP_PER_CHANNEL — старьё
    to_delete = messages[KEEP_PER_CHANNEL:]
    overflow = len(to_delete)

    if MAX_DELETE_PER_RUN > 0 and len(to_delete) > MAX_DELETE_PER_RUN:
        # удаляем самую старую часть — ближе к цели «≤50»
        to_delete = to_delete[-MAX_DELETE_PER_RUN:]
        log.info("Канал %s: лишних %d, за прогон возьмём %d (старейшие)",
                 channel_id, overflow, len(to_delete))
    else:
        log.info("Канал %s: лишних %d сообщений", channel_id, overflow)

    now_limit_days = BULK_WINDOW_DAYS
    bulk_ids, single_ids = [], []
    for m in to_delete:
        if msg_age_days(m) < now_limit_days:
            bulk_ids.append(m["id"])
        else:
            single_ids.append(m["id"])

    deleted = 0

    # bulk-delete пачками до 100 (сообщения младше 14 дней)
    for i in range(0, len(bulk_ids), 100):
        if deadline and time.monotonic() > deadline:
            log.info("Канал %s: время прогона вышло — остаток в следующем прогоне", channel_id)
            return deleted
        chunk = bulk_ids[i:i + 100]
        r = api("POST", f"/channels/{channel_id}/messages/bulk-delete",
                json_body={"messages": chunk})
        if r is not None:
            deleted += len(chunk)
            log.info("Канал %s: bulk-delete %d сообщений", channel_id, len(chunk))
        time.sleep(0.6)

    # одиночные удаления (старше 14 дней) — с паузой
    for n, mid in enumerate(single_ids):
        if deadline and time.monotonic() > deadline:
            log.info("Канал %s: время прогона вышло — удалено %d, остальное в следующем прогоне",
                     channel_id, deleted)
            return deleted
        r = api("DELETE", f"/channels/{channel_id}/messages/{mid}")
        if r is not None:
            deleted += 1
        if ((n + 1) % 40) == 0:
            time.sleep(0.5)
        time.sleep(DELETE_PAUSE)

    log.info("Канал %s: удалено %d из %d лишних (осталось вниз до %d при следующих прогонах)",
             channel_id, deleted, overflow, KEEP_PER_CHANNEL)
    return deleted


def main():
    if not TOKEN:
        log.error("Нет DISCORD_BOT_TOKEN — проверь секреты!")
        sys.exit(1)
    if not CHANNELS:
        log.error("Нет каналов для очистки")
        sys.exit(1)

    log.info("Цель: не более %d сообщений в каждом канале из %d", KEEP_PER_CHANNEL, len(CHANNELS))
    deadline = (time.monotonic() + MAX_RUN_SECONDS) if MAX_RUN_SECONDS > 0 else None
    grand = 0
    for ch in CHANNELS:
        if deadline and time.monotonic() > deadline:
            log.info("Бюджет времени (MAX_RUN_SECONDS=%d с) исчерпан — остальные каналы в следующем прогоне",
                     MAX_RUN_SECONDS)
            break
        try:
            grand += cleanup_channel(ch, deadline)
        except Exception:
            log.exception("Ошибка на канале %s — идём дальше", ch)
    log.info("Итого удалено за прогон: %d", grand)


if __name__ == "__main__":
    main()
