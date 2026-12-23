import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote, urlparse

import requests

STATE_FILE = "daily_content_state.json"
UA = "DailyContentBot/1.0 (discord bot; github actions)"
DISCORD_API = "https://discord.com/api/v10"

TZ = timezone.utc

# ---------- Цели отправки (env перебивает дефолт) ----------
MEME_TARGET = os.getenv("MEME_TARGET", "1585099457366851664")   # мем-дня
WORD_TARGET = os.getenv("WORD_TARGET", "1585099421543301172")   # слово-дня
NEWS_TARGET = os.getenv("NEWS_TARGET", "1585099360319045713")   # игровые-новости

# ---------- Источники ----------
# Русскоязычные сабреддиты: пробуем по очереди, первый успешный — берём оттуда
MEME_SUBREDDITS = [s.strip() for s in os.getenv("MEME_SUBREDDITS", "Pikabu").split(",") if s.strip()]
NEWS_RSS = os.getenv("NEWS_RSS", "https://rss.stopgame.ru/rss_news.xml")
NEWS_MAX = int(os.getenv("NEWS_MAX", "5"))

NEWS_TEXT_LIMIT = 3500   # максимум символов текста новости (лимит embed — 4096)
WORD_TEXT_LIMIT = 1200

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("daily_content_bot")


# ---------- Состояние ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError
    except (FileNotFoundError, ValueError, TypeError):
        data = {}
    data.setdefault("news_seen", [])
    data.setdefault("word_seen", [])
    return data


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


def remember(state, key, value, keep=500):
    seen = state.get(key) or []
    if value not in seen:
        seen.append(value)
    state[key] = seen[-keep:]


# ---------- HTTP и отправка ----------

def http_get(url, **kw):
    kw.setdefault("headers", {"User-Agent": UA})
    kw.setdefault("timeout", 25)
    return requests.get(url, **kw)


def send(target, embeds):
    """Отправляет embed-сообщения в вебхук или канал по ID (через токен бота)."""
    target = (target or "").strip()
    if not target:
        raise RuntimeError("Не задан канал/вебхук для отправки")
    if target.startswith("http"):
        r = requests.post(target, json={"embeds": embeds}, timeout=30)
    else:
        if not DISCORD_BOT_TOKEN:
            raise RuntimeError("Отправка по ID канала требует DISCORD_BOT_TOKEN")
        r = requests.post(
            f"{DISCORD_API}/channels/{target}/messages",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
            json={"embeds": embeds},
            timeout=30,
        )
    r.raise_for_status()


# ---------- Общая обработка текста ----------

def clean_text(raw):
    s = re.sub(r"<[^>]+>", " ", raw or "")
    s = unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    # RSS часто обрезает текст на «[…]» — убираем хвост
    s = re.sub(r"\s*(\[…\]|\[\.\.\.\])\s*$", "", s)
    return s


def trim(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > limit // 2 else cut) + "…"


def first_sentences(text, limit):
    out = ""
    for part in re.split(r"(?<=[.!?])\s+", text):
        if not part:
            continue
        if len(out) + len(part) + 1 > limit:
            break
        out = f"{out} {part}".strip()
    return out or trim(text, limit)


# ================== МЕМ ДНЯ ==================

def reddit_candidates(sub):
    r = http_get(f"https://www.reddit.com/r/{sub}/hot.json?limit=40")
    r.raise_for_status()
    children = (r.json().get("data") or {}).get("children") or []
    posts = []
    for c in children:
        d = c.get("data") or {}
        if d.get("stickied") or d.get("over_18"):
            continue
        url = d.get("url_overridden_by_dest") or d.get("url") or ""
        if not re.search(r"\.(jpe?g|png|gif)(\?|$)", url, re.I):
            # картинка может быть в preview — берём оттуда
            src = ((d.get("preview") or {}).get("images") or [{}])[0]
            src_url = ((src.get("source") or {}).get("url") or "")
            if not src_url:
                continue
            url = src_url
        posts.append({
            "title": (d.get("title") or "Мем дня").strip()[:250],
            "url": url,
            "post": f"https://www.reddit.com{d.get('permalink', '')}",
            "sub": sub,
        })
    return posts


def fetch_meme():
    for sub in MEME_SUBREDDITS:
        try:
            posts = reddit_candidates(sub)
            if posts:
                p = random.choice(posts[:20])
                log.info("Мем: выбран пост из r/%s", sub)
                return p
        except Exception:
            log.warning("Reddit r/%s недоступен, пробую дальше", sub)

    # Запасной источник (сам ходит на Reddit с чистого IP)
    for sub in MEME_SUBREDDITS:
        try:
            r = http_get(f"https://meme-api.com/gimme/{sub}")
            d = r.json()
            if d.get("url"):
                log.info("Мем: запасной источник, r/%s", d.get("subreddit", sub))
                return {
                    "title": (d.get("title") or "Мем дня").strip()[:250],
                    "url": d["url"],
                    "post": d.get("postLink") or "",
                    "sub": d.get("subreddit", sub),
                }
        except Exception:
            continue
    raise RuntimeError("Ни Reddit, ни запасной источник не отдали мем")


def run_meme(state):
    meme = fetch_meme()
    embed = {
        "title": f"😂 {meme['title']}",
        "color": 0xE67E22,
        "image": {"url": meme["url"]},
        "footer": {"text": f"r/{meme['sub']}"},
    }
    if meme["post"]:
        embed["url"] = meme["post"]
        embed["description"] = f"🔗 [Оригинал поста]({meme['post']})"
    send(MEME_TARGET, [embed])
    log.info("Мем дня отправлен")


# ================== СЛОВО ДНЯ ==================

def wiki_random(limit=50):
    """Случайные статьи Википедии с вводным текстом и ссылкой."""
    out = []
    for start in (0, limit // 2):
        r = http_get("https://ru.wikipedia.org/w/api.php", params={
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "generator": "random",
            "grnnamespace": "0",
            "grnlimit": str(limit // 2),
            "prop": "extracts|info",
            "explaintext": "1",
            "exintro": "1",
            "inprop": "url",
        })
        r.raise_for_status()
        out.extend((r.json().get("query") or {}).get("pages") or [])
        if start:
            time.sleep(0.5)
    return out


def is_bad_title(title):
    t = title.strip().lower()
    if re.fullmatch(r"[\d\s.,·—–\-()]+", t):
        return True
    return t.startswith(("список", "категория", "год ", "год,", "шаблон", "проект:"))


def fetch_word(state):
    pages = wiki_random()
    if not pages:
        raise RuntimeError("Википедия не отдала случайные статьи")

    good, weak = [], []
    for p in pages:
        title = (p.get("title") or "").strip()
        if not title or is_bad_title(title):
            continue
        entry = {
            "title": title,
            "url": p.get("fullurl") or f"https://ru.wikipedia.org/wiki/{quote(title)}",
            "extract": (p.get("extract") or "").strip(),
            "pid": str(p.get("pageid") or title),
        }
        (good if len(entry["extract"]) >= 250 else weak).append(entry)

    pool = good or weak
    if not pool:
        # совсем без текста — берём первую статью как есть, чтобы слово всё же вышло
        p = pages[0]
        pool = [{
            "title": p.get("title", "Слово дня"),
            "url": p.get("fullurl") or f"https://ru.wikipedia.org/wiki/{quote(p.get('title', ''))}",
            "extract": "",
            "pid": str(p.get("pageid") or p.get("title", "")),
        }]

    seen = set(state.get("word_seen") or [])
    fresh = [e for e in pool if e["pid"] not in seen]
    return random.choice(fresh) if fresh else random.choice(pool)


def run_word(state):
    entry = fetch_word(state)
    text = first_sentences(entry["extract"], WORD_TEXT_LIMIT)
    descr = text if text else "Подробности — по ссылке ниже."
    embed = {
        "title": f"🎲 Слово дня: {entry['title']}",
        "url": entry["url"],
        "description": f"{descr}\n\n📖 [Читать на Википедии]({entry['url']})",
        "color": 0x9B59B6,
        "footer": {"text": "Википедия"},
    }
    send(WORD_TARGET, [embed])
    remember(state, "word_seen", entry["pid"])
    log.info("Слово дня отправлено: %s", entry["title"])


# ================== ИГРОВЫЕ НОВОСТИ ==================

def fetch_full_text(url):
    """Выкачивает статью и вытаскивает текст абзацев — чтобы не был анонс с […]."""
    try:
        r = http_get(url)
        r.raise_for_status()
        html = r.text
    except Exception:
        return ""
    html = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    paras = []
    for m in re.findall(r"<p[^>]*>(.*?)</p>", html, flags=re.S | re.I):
        t = clean_text(m)
        if len(t) >= 40:
            paras.append(t)
        if sum(len(x) for x in paras) > 7000:
            break
    return "\n\n".join(paras)


def parse_rss(xml):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    items = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        items.append({
            "title": clean_text(it.findtext("title")),
            "link": link,
            "guid": (it.findtext("guid") or "").strip() or link,
            "desc": clean_text(it.findtext("description")),
            "pub": it.findtext("pubDate") or "",
        })
    return items


def run_news(state):
    r = http_get(NEWS_RSS)
    r.raise_for_status()
    items = parse_rss(r.text)
    seen = set(state.get("news_seen") or [])
    fresh = [it for it in items if it["guid"] and it["guid"] not in seen][:NEWS_MAX]
    log.info("Новостей в ленте: %d, свежих: %d", len(items), len(fresh))
    if not fresh:
        log.info("Все новости уже отправлялись")
        return

    embeds = []
    for it in fresh:
        text = it["desc"]
        # Анонс обрезан или слишком короткий — тянем полный текст со страницы
        if len(text) < 500:
            full = fetch_full_text(it["link"])
            if len(full) > len(text):
                text = full
        text = trim(text, NEWS_TEXT_LIMIT)

        host = urlparse(it["link"]).netloc or "источник"
        embed = {
            "title": it["title"][:250] or "Игровая новость",
            "url": it["link"],
            "description": text if text else "Смотрите первоисточник по ссылке.",
            "color": 0x3498DB,
            "footer": {"text": host},
        }
        if it["pub"]:
            try:
                embed["timestamp"] = parsedate_to_datetime(it["pub"]).astimezone(TZ).isoformat()
            except (ValueError, TypeError):
                pass
        embeds.append(embed)

    send(NEWS_TARGET, embeds)
    for it in fresh:
        remember(state, "news_seen", it["guid"])
    log.info("Отправлено новостей: %d", len(embeds))


# ================== ЗАПУСК ==================

def job():
    state = load_state()
    sections = [
        ("Мем дня", lambda: run_meme(state)),
        ("Слово дня", lambda: run_word(state)),
        ("Игровые новости", lambda: run_news(state)),
    ]
    ok = 0
    for name, fn in sections:
        try:
            fn()
            ok += 1
        except Exception:
            log.exception("Секция «%s» упала — остальные работают дальше", name)
    save_state(state)
    log.info("Готово: успешных секций %d из %d", ok, len(sections))
    if ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    job()
