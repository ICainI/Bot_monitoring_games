#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Steam-бот «Программы»: мониторит раздел Программы (Software) в Steam и
раз в день отправляет одну программу в Discord (вебхук из секрета
DISCORD_BOT_PROGRAM). Отправка в 8:00 МСК (workflow program_send.yml),
мониторинг — несколько раз в сутки (workflow program_monitor.yml).

Режимы (env MODE):
  monitor — собрать и оценить кандидатов, обновить data/program_state.json
  send    — выбрать лучшего кандидата, отправить карточку, пометить «sent»

Критерии отбора: новизна, полезность (отзывы), доступность (цена/платформы),
нагрузка на систему (ОЗУ), наличие системных требований, наличие видео.
Все поля карточки выводятся отдельными строками сверху вниз.
"""

import os
import re
import sys
import json
import time
import html
import random
from datetime import datetime, timedelta, timezone

import requests

# ----------------------- настройки (можно менять через env) -----------------

WEBHOOK_URL = os.environ.get("DISCORD_BOT_PROGRAM", "").strip()
# Файл состояния — рядом со скриптом (bot/steam/data/); переменной окружения
# STATE_FILE можно задать другой путь, если понадобится.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
STATE_FILE = os.environ.get("STATE_FILE",
                            os.path.join(BASE_DIR, "data", "program_state.json"))
MODE = os.environ.get("MODE", "monitor").strip().lower()

SCAN_PAGES_RECENT = int(os.environ.get("SCAN_PAGES_RECENT", "4"))   # страницы «новинки»
SCAN_PAGES_TOP = int(os.environ.get("SCAN_PAGES_TOP", "2"))         # страницы «популярное»
PER_PAGE = int(os.environ.get("PER_PAGE", "50"))
ENRICH_LIMIT = int(os.environ.get("ENRICH_LIMIT", "30"))            # сколько обогащать appdetails
KEEP_CANDIDATES = int(os.environ.get("KEEP_CANDIDATES", "80"))      # размер пула кандидатов
CANDIDATE_TTL_DAYS = int(os.environ.get("CANDIDATE_TTL_DAYS", "30"))  # сколько жить кандидату в пуле
MIN_SCORE = int(os.environ.get("MIN_SCORE", "40"))                  # минимальная оценка для отправки
PAUSE = float(os.environ.get("PAUSE", "0.35"))                      # пауза между запросами к Steam

STEAM_SEARCH = "https://store.steampowered.com/search/results/"
STEAM_DETAILS = "https://store.steampowered.com/api/appdetails"

# Веса итоговой оценки (0–100)
W_NOVELTY, W_REVIEWS, W_ACCESS, W_LOAD, W_REQ, W_VIDEO = 25, 25, 20, 15, 10, 5

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"})

# сертификаты: по умолчанию системные; в окружениях без CA-бандла — /etc/ssl/certs
def _resolve_verify():
    env = os.environ.get("SSL_VERIFY", "").strip()
    if env:
        return False if env.lower() == "0" else env
    if os.path.exists("/etc/ssl/certs/ca-certificates.crt"):
        return "/etc/ssl/certs/ca-certificates.crt"
    return True

VERIFY = _resolve_verify()


# ------------------------------ HTTP ----------------------------------------

def http_get(url, params=None, retries=3, timeout=30):
    """GET с ретраями; возвращает requests.Response или None."""
    for attempt in range(retries):
        try:
            r = SESSION.get(url, params=params, timeout=timeout, verify=VERIFY)
            if r.status_code == 200:
                return r
            if r.status_code == 429:
                time.sleep(10 + attempt * 10)
                continue
            time.sleep(1 + attempt)
        except requests.RequestException:
            time.sleep(1 + attempt)
    return None


# ------------------------------ поиск в Steam -------------------------------

def fetch_search(sort_by, page, per=PER_PAGE, cc="ru", lang="russian"):
    """Страница поиска раздела Программы (category1=994) → список строк."""
    r = http_get(STEAM_SEARCH, params={
        "query": "", "start": page * per, "count": per,
        "category1": 994, "os": "win", "sort_by": sort_by,
        "infinite": 1, "json": 1, "cc": cc, "l": lang,
    })
    if r is None:
        return []
    try:
        body = r.json().get("results_html", "")
    except ValueError:
        return []
    rows = []
    for b in re.split(r'<a href=', body)[1:]:
        m_id = re.search(r'data-ds-appid="(\d+)"', b)
        m_title = re.search(r'<span class="title">(.*?)</span>', b)
        if not m_id or not m_title:
            continue
        m_rel = re.search(r'<div class="search_released[^"]*">\s*([^<]*)<', b)
        m_score = re.search(r'class="search_review_summary[^"]*"\s*data-tooltip-html="([^"]*)"', b)
        m_price = re.search(r'data-price-final="(\d+)"', b)
        m_final = re.search(r'<div class="discount_final_price">([^<]*)</div>', b)
        rows.append({
            "appid": int(m_id.group(1)),
            "name": html.unescape(m_title.group(1)).strip(),
            "released_str": m_rel.group(1).strip() if m_rel else "",
            "review_text": html.unescape(m_score.group(1)) if m_score else "",
            "price_final": int(m_price.group(1)) if m_price else None,   # в центах
            "price_text": m_final.group(1).strip() if m_final else "",
        })
    return rows


def parse_review(text):
    """'Крайне положительные<br>97% из 94,530 обзоров...' → (описание, %, кол-во)."""
    if not text:
        return None
    pct = re.search(r'(\d+)\s*%', text)
    if not pct:
        return None
    cnt = re.search(r'из\s*([\d\s\xa0,.]+)\s*обзор', text)
    total = 0
    if cnt:
        digits = re.sub(r'[^\d]', '', cnt.group(1))
        total = int(digits) if digits else 0
    desc = html.unescape(re.split(r'<', text)[0].strip())
    return desc, int(pct.group(1)), total


MONTHS_RU = {
    "янв": 1, "февр": 2, "мар": 3, "апр": 4, "мая": 5, "июн": 6,
    "июл": 7, "авг": 8, "сент": 9, "окт": 10, "нояб": 11, "дек": 12,
}


def parse_date_ru(s):
    """'26 дек. 2026 г.' или ISO '2026-01-15' → datetime.date или None."""
    if not s:
        return None
    s = s.strip().lower()
    # ISO-формат: "2026-01-15" или "2026-01-15T00:00:00Z"
    m_iso = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})', s)
    if m_iso:
        try:
            return datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).date()
        except ValueError:
            return None
    m = re.search(r'(\d{1,2})\s+([а-яё]+)\.?\s+(\d{4})', s)
    if not m:
        return None
    mon = MONTHS_RU.get(m.group(2)[:4]) or MONTHS_RU.get(m.group(2)[:3])
    if not mon:
        return None
    try:
        return datetime(int(m.group(3)), mon, int(m.group(1))).date()
    except ValueError:
        return None


# ------------------------------ детали программы ----------------------------

class SteamFetchError(Exception):
    """Steam не ответил (сеть/429/битый JSON): недоступность товара не подтверждена."""


def fetch_details(appid, cc="ru", lang="russian"):
    """appdetails с региональной проверкой доступности (cc=ru).

    Возвращает данные товара; None — Steam ответил, что товар недоступен
    в регионе или удалён (реальная недоступность). Если же ответа нет
    (сеть, исчерпаны ретраи/429, не-JSON) — бросает SteamFetchError:
    это временный сбой, и кандидата нельзя помечать как недоступного.
    """
    r = http_get(STEAM_DETAILS, params={"appids": appid, "cc": cc, "l": lang})
    if r is None:
        raise SteamFetchError(f"appdetails: нет ответа для {appid}")
    try:
        data = r.json().get(str(appid), {})
    except ValueError as e:
        raise SteamFetchError(f"appdetails: некорректный JSON для {appid}: {e}")
    if not data.get("success") or not data.get("data"):
        return None  # недоступно в регионе или удалено
    return data["data"]


def strip_html(s):
    if not s:
        return ""
    s = re.sub(r'<br\s*/?>', '\n', s)
    s = re.sub(r'</li>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s)
    s = re.sub(r'[ \t]+', ' ', s)
    s = re.sub(r'\n\s*\n+', '\n', s)
    return s.strip()


def parse_requirements(req_html):
    """HTML минимальных требований → {'os','cpu','ram','gpu','disk', 'ram_gb': float}."""
    if not req_html:
        return {}
    text = strip_html(req_html)
    lines = [l.strip() for l in text.split('\n') if l.strip()]
    req = {}
    for line in lines:
        if re.match(r'^ОС[:\s]', line) and 'os' not in req:
            req['os'] = line.split(':', 1)[-1].strip()
        elif re.match(r'^Процессор[:\s]', line) and 'cpu' not in req:
            req['cpu'] = line.split(':', 1)[-1].strip()
        elif re.match(r'^Оперативная память[:\s]', line) and 'ram' not in req:
            req['ram'] = line.split(':', 1)[-1].strip()
        elif re.match(r'^(Видеокарта|Видеокарта\*)[:\s]', line) and 'gpu' not in req:
            req['gpu'] = line.split(':', 1)[-1].strip()
        elif re.match(r'^Место на диске[:\s]', line) and 'disk' not in req:
            req['disk'] = line.split(':', 1)[-1].strip()
    m = re.search(r'(\d+)\s*(GB|ГБ|MB|МБ)', req.get('ram', ''), re.I)
    if m:
        req['ram_gb'] = float(m.group(1)) / (1024 if m.group(2).upper().startswith(('M', 'М')) else 1)
    return req


def pick_video(movies):
    """Прямая ссылка mp4/webm если есть; иначе None."""
    for m in movies or []:
        mp4 = (m.get('mp4') or {})
        if mp4.get('max'):
            return mp4['max']
        if mp4.get('480'):
            return mp4['480']
    for m in movies or []:
        webm = (m.get('webm') or {})
        if webm.get('max'):
            return webm['max']
        if webm.get('480'):
            return webm['480']
    return None


def has_russian(langs_html):
    return bool(re.search(r'русский', langs_html or '', re.I))


# ------------------------------ оценка --------------------------------------

def estimate_load(req):
    """Нагрузка на систему по ОЗУ из минимальных требований."""
    gb = req.get('ram_gb')
    if gb is None:
        return "не указано"
    if gb <= 2:
        return "низкая"
    if gb <= 4:
        return "низкая–средняя"
    if gb <= 8:
        return "средняя"
    if gb <= 16:
        return "высокая"
    return "очень высокая"


def score_program(app, released, review_pct, review_count):
    """Итоговая оценка 0–100."""
    req = parse_requirements((app.get('pc_requirements') or {}).get('minimum'))

    # новизна
    if released:
        days = (datetime.now(timezone.utc).date() - released).days
        if days <= 7:
            novelty = 25
        elif days <= 14:
            novelty = 21
        elif days <= 30:
            novelty = 17
        elif days <= 60:
            novelty = 12
        elif days <= 120:
            novelty = 7
        else:
            novelty = 3
    else:
        novelty = 5

    # полезность (отзывы)
    if review_pct is None:
        reviews = 10  # у новых программ отзывов ещё нет — не наказываем
    elif review_pct >= 95:
        reviews = 25
    elif review_pct >= 85:
        reviews = 21
    elif review_pct >= 75:
        reviews = 15
    elif review_pct >= 65:
        reviews = 9
    elif review_pct >= 50:
        reviews = 4
    else:
        reviews = 0

    # доступность: цена
    if app.get('is_free'):
        access = 20
    else:
        final = ((app.get('price_overview') or {}).get('final')) or None
        rub = final / 100.0 if final else None
        if rub is None:
            access = 8
        elif rub <= 300:
            access = 15
        elif rub <= 800:
            access = 11
        elif rub <= 2000:
            access = 6
        else:
            access = 3

    # нагрузка на систему
    gb = req.get('ram_gb')
    if gb is None:
        load_pts = 8
    elif gb <= 2:
        load_pts = 15
    elif gb <= 4:
        load_pts = 13
    elif gb <= 8:
        load_pts = 9
    elif gb <= 16:
        load_pts = 4
    else:
        load_pts = 1

    # системные требования
    known = sum(1 for k in ('os', 'cpu', 'ram', 'gpu', 'disk') if req.get(k))
    req_pts = 10 if known >= 4 else 7 if known >= 3 else 4 if known >= 1 else 1

    # видео
    video = pick_video(app.get('movies') or [])
    video_pts = 5 if video else 0

    total = novelty * W_NOVELTY / 25 + reviews * W_REVIEWS / 25 + access * W_ACCESS / 20 \
            + load_pts * W_LOAD / 15 + req_pts * W_REQ / 10 + video_pts * W_VIDEO / 5
    total = int(round(min(100.0, total)))
    return total, req, video


def pre_score(row):
    """Быстрая оценка по данным поиска (без appdetails) для отбора на обогащение."""
    pts = 0
    rv = parse_review(row['review_text'])
    if rv:
        pts += rv[1] * 0.4
        pts += min(rv[2], 2000) / 2000 * 10
    d = parse_date_ru(row['released_str'])
    if d:
        days = (datetime.now(timezone.utc).date() - d).days
        pts += 10 if days <= 14 else 5 if days <= 60 else 0
    return pts


# ------------------------------ состояние -----------------------------------

def load_state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"sent": {}, "candidates": {}, "last_pick": None, "last_send": None}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE) or '.', exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ------------------------------ мониторинг ----------------------------------

def collect_rows():
    rows = {}
    for sort_by, pages in (("Released_DESC", SCAN_PAGES_RECENT), ("TopSellers", SCAN_PAGES_TOP)):
        for p in range(pages):
            time.sleep(PAUSE + random.uniform(0, 0.2))
            for row in fetch_search(sort_by, p):
                rows[row['appid']] = row
    return list(rows.values())


def monitor():
    st = load_state()
    sent = st.setdefault('sent', {})
    pool = st.setdefault('candidates', {})
    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')

    rows = collect_rows()
    print(f"Собрано строк поиска: {len(rows)}")

    # свежие, не отправленные, с датой выхода
    fresh = [r for r in rows if str(r['appid']) not in sent and r['released_str']
             and 'скоро' not in r['released_str'].lower()]
    fresh.sort(key=pre_score, reverse=True)
    todo = fresh[:ENRICH_LIMIT]
    print(f"Кандидатов на обогащение: {len(todo)}")

    added = 0
    for row in todo:
        time.sleep(PAUSE)
        try:
            app = fetch_details(row['appid'])
        except SteamFetchError as e:
            # временный сбой — не добавляем сейчас, попробуем при следующем мониторинге
            print(f"Пропуск {row['appid']} до следующего мониторинга: {e}")
            continue
        if not app or app.get('type') not in ('game', 'application', 'software'):
            continue
        if not (app.get('platforms') or {}).get('windows'):
            continue
        released = parse_date_ru(app.get('release_date', {}).get('date') or row['released_str'])
        rv = parse_review(row['review_text'])
        review_pct, review_count = (rv[1], rv[2]) if rv else (None, 0)
        score, req, video = score_program(app, released, review_pct, review_count)
        if score < MIN_SCORE:
            continue
        pool[str(row['appid'])] = {
            "score": score, "name": app.get('name') or row['name'],
            "released": released.isoformat() if released else None,
            "review_pct": review_pct, "review_count": review_count,
            "review_desc": rv[0] if rv else None,
            "ts": now_iso,
        }
        added += 1

    # подрезаем пул: выкидываем отправленное, старьё и лишнее
    for appid in list(pool):
        c = pool[appid]
        age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(c['ts'])).days
        if age_days > CANDIDATE_TTL_DAYS or appid in sent:
            del pool[appid]
    if len(pool) > KEEP_CANDIDATES:
        keep = sorted(pool.items(), key=lambda kv: kv[1]['score'], reverse=True)[:KEEP_CANDIDATES]
        st['candidates'] = dict(keep)

    st['last_monitor'] = now_iso
    save_state(st)
    print(f"Добавлено кандидатов: {added}, всего в пуле: {len(st['candidates'])}")


# ------------------------------ отправка ------------------------------------

def fmt_price(app):
    if app.get('is_free'):
        return "Бесплатно"
    po = app.get('price_overview') or {}
    return po.get('final_formatted') or "Цена не указана"


def fmt_reviews(rv):
    if not rv or rv[1] is None:
        return "Отзывов пока нет"
    desc, pct, cnt = rv
    cnt_s = f"{cnt:,}".replace(',', ' ') if cnt else "?"
    return f"{desc} — {pct}% из {cnt_s}"


def build_payload(app, score, review, req, video_url):
    langs = app.get('supported_languages') or ''
    lines = [
        f"📝 Кратко: {(app.get('short_description') or '—').strip()}",
        f"🏢 Разработчик: {', '.join(app.get('developers') or ['—'])}",
        f"📅 Дата выхода: {app.get('release_date', {}).get('date') or '—'}",
        f"💰 Цена: {fmt_price(app)}",
        f"💻 ОС: {req.get('os') or '—'}",
        f"⚙️ Процессор: {req.get('cpu') or '—'}",
        f"🧠 Оперативная память: {req.get('ram') or '—'}",
        f"🎮 Видеокарта: {req.get('gpu') or '—'}",
        f"💾 Место на диске: {req.get('disk') or '—'}",
        f"🔋 Нагрузка на систему: {estimate_load(req)}",
        f"🗣 Русский язык: {'есть' if has_russian(langs) else 'нет'}",
        f"⭐ Отзывы: {fmt_reviews(review)}",
        f"🔗 Страница: https://store.steampowered.com/app/{app['steam_appid']}",
    ]
    description = "\n".join(lines)[:4000]
    embed = {
        "title": (app.get('name') or 'Программа').strip()[:256],
        "url": f"https://store.steampowered.com/app/{app['steam_appid']}",
        "description": description,
        "color": 0x2A475E,
        "footer": {"text": f"Steam · Программы · оценка бота {score}/100"},
    }
    if app.get('header_image'):
        embed["image"] = {"url": app['header_image']}
    payload = {
        "username": "Steam Программы",
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }
    if video_url:
        # прямое mp4/webm Discord покажет отдельным плеером
        payload["content"] = f"🎬 Видео: {video_url}"
    return payload


def send():
    if not WEBHOOK_URL:
        print("Нет секрета DISCORD_BOT_PROGRAM — отправка пропущена")
        return 1
    st = load_state()
    sent = st.setdefault('sent', {})
    pool = st.get('candidates', {})

    # если пула нет/мал — быстрый догоняющий сбор
    if not pool:
        monitor()
        st = load_state()
        pool = st.get('candidates', {})

    avail = sorted(
        [(int(k), v) for k, v in pool.items() if k not in sent],
        key=lambda kv: kv[1]['score'], reverse=True,
    )
    if not avail:
        print("Нет доступных кандидатов — отправка пропущена")
        return 0
    appid, cand = avail[0]

    time.sleep(PAUSE)
    try:
        app = fetch_details(appid)
    except SteamFetchError as e:
        # Сеть/429/битый ответ: недоступность НЕ подтверждена — в sent не пишем,
        # тот же кандидат будет взят при следующем запуске.
        print(f"Steam не ответил для {appid} ({e}) — кандидата оставляю на следующий запуск")
        return 1
    if not app:
        # программа пропала из региона — помечаем и берём следующего
        sent[str(appid)] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        st['last_send'] = {"appid": appid, "name": cand.get('name'), "status": "unavailable", "ts": datetime.now(timezone.utc).isoformat(timespec='seconds')}
        save_state(st)
        print(f"Программа {appid} недоступна — взяли следующего кандидата при следующем запуске")
        return 0

    released = parse_date_ru(app.get('release_date', {}).get('date') or (cand.get('released') or ''))
    review = None
    if cand.get('review_pct') is not None:
        review = (cand.get('review_desc') or 'Обзоры', cand['review_pct'], cand.get('review_count') or 0)
    score, req, video = score_program(app, released, review[1] if review else None, review[2] if review else 0)

    payload = build_payload(app, score, review, req, video)
    r = SESSION.post(WEBHOOK_URL, json=payload, timeout=30, verify=VERIFY)
    ok = r.status_code in (200, 204)
    print(f"Отправка {appid} «{app.get('name')}»: HTTP {r.status_code} {'OK' if ok else r.text[:200]}")

    if ok:
        sent[str(appid)] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        st['last_pick'] = {"appid": appid, "name": app.get('name'), "score": score,
                           "ts": datetime.now(timezone.utc).isoformat(timespec='seconds')}
        st['last_send'] = {"appid": appid, "status": "sent"}
    save_state(st)
    return 0 if ok else 1


# ------------------------------ запуск --------------------------------------

def main():
    mode = MODE
    if len(sys.argv) > 1 and sys.argv[1] in ('monitor', 'send'):
        mode = sys.argv[1]
    if mode == 'monitor':
        monitor()
    elif mode == 'send':
        sys.exit(send())
    else:
        print(f"Неизвестный MODE={mode}; используйте monitor|send")
        sys.exit(2)


if __name__ == '__main__':
    main()
