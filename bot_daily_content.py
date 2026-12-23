import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timezone

import requests

# ================== ЦЕЛИ ОТПРАВКИ ==================
# Формат значения: либо URL вебхука, либо "ID_КАНАЛА:название".
# Если переменная окружения не задана — берутся каналы по умолчанию ниже.
# Для отправки по ID нужен DISCORD_BOT_TOKEN и бот на сервере.
MEME_TARGET = os.getenv("MEME_TARGET") or "1585099457366851664:мем-дня"
WORD_TARGET = os.getenv("WORD_TARGET") or "1585099421543301172:слово-дня"
NEWS_TARGET = os.getenv("NEWS_TARGET") or "1585099360319045713:игровые-новости"

# ================== НАСТРОЙКИ ==================
MEME_SUBREDDIT = os.getenv("MEME_SUBREDDIT", "memes")
NEWS_RSS = os.getenv("NEWS_RSS", "https://rss.stopgame.ru/rss_news.xml")
NEWS_MAX = int(os.getenv("NEWS_MAX", "5"))   # сколько новостей за прогон

STATE_FILE = "daily_content_state.json"

MEME_API_URL = f"https://www.reddit.com/r/{MEME_SUBREDDIT}/hot.json?limit=15"
MEME_API_HEADERS = {"User-Agent": "discord-daily-bot/1.0"}
MEME_FALLBACK_URL = "https://meme-api.com/gimme/" + MEME_SUBREDDIT
WIKI_RANDOM_URL = ("https://ru.wikipedia.org/api/rest_v1/page/random/summary")
NEWS_TIMEOUT = 30

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("daily_content_bot")


# ---------- Цели: вебхук или канал по ID ----------

def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


def parse_target(raw):
    """Разбирает цель: вебхук (url) или канал по ID ('ID:название')."""
    raw = (raw or "").strip()
    url = _clean_url(raw)
    if url:
        return {"webhook": url, "channel_id": None, "name": "webhook"}
    m = re.match(r"^(\d{5,25})\s*[:\s]\s*(.+)$", raw)
    if m:
        return {"webhook": None, "channel_id": m.group(1), "name": m.group(2).strip()}
    m = re.match(r"^(\d{5,25})$", raw)
    if m:
        return {"webhook": None, "channel_id": m.group(1), "name": m.group(1)}
    return None


TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()


def _api_headers():
    h = {"Authorization": f"Bot {TOKEN}"}
    return h


def send_via_bot(channel_id, payloads):
    """Отправка сообщений в канал по его ID через бота."""
    base = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    for i, payload in enumerate(payloads):
        r = requests.post(base, headers=_api_headers(), json=payload,
                          timeout=NEWS_TIMEOUT)
        r.raise_for_status()
        if i < len(payloads) - 1:
            import time
            time.sleep(0.7)  # рейт-лимит Discord


def send_target(target, payloads):
    """Отправляет payloads в цель: через вебхук или через бота по ID канала."""
    if target is None:
        raise ValueError("Не удалось разобрать цель отправки")
    if target["webhook"]:
        for i, payload in enumerate(payloads):
            r = requests.post(target["webhook"], json=payload, timeout=NEWS_TIMEOUT)
            r.raise_for_status()
            if i < len(payloads) - 1:
                import time
                time.sleep(0.7)
    else:
        if not TOKEN:
            raise RuntimeError(
                f"Канал {target['name']} задан по ID, но не задан DISCORD_BOT_TOKEN")
        send_via_bot(target["channel_id"], payloads)


# ---------- Состояние ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (FileNotFoundError, ValueError, TypeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------- 1. Мем дня ----------

def fetch_meme():
    """Топ за сутки с Reddit, случайный из 15 свежих. Fallback на meme-api."""
    try:
        r = requests.get(MEME_API_URL, headers=MEME_API_HEADERS, timeout=NEWS_TIMEOUT)
        r.raise_for_status()
        posts = r.json().get("data", {}).get("children") or []
        candidates = []
        for p in posts:
            d = p.get("data") or {}
            url = d.get("url") or ""
            title = (d.get("title") or "").strip()
            over18 = bool(d.get("over_18"))
            if not title or over18:
                continue
            # Картинки/гифки, которые Discord умеет показывать в embed
            if url.endswith((".jpg", ".jpeg", ".png", ".gif")):
                candidates.append({"title": title, "image": url, "post": _reddit_link(d)})
            elif d.get("is_gallery"):
                continue
            elif d.get("preview", {}).get("images"):
                img = d["preview"]["images"][0]["source"]["url"].replace("&amp;", "&")
                candidates.append({"title": title, "image": img, "post": _reddit_link(d)})
        if candidates:
            pick = random.choice(candidates[:15])
            return pick
    except Exception:
        log.warning("Reddit недоступен, пробую запасной источник")

    try:
        r = requests.get(MEME_FALLBACK_URL, timeout=NEWS_TIMEOUT)
        r.raise_for_status()
        d = r.json()
        if d.get("url"):
            return {"title": d.get("title") or "Мем дня",
                    "image": d["url"],
                    "post": d.get("postLink") or ""}
    except Exception:
        log.warning("Запасной источник мемов тоже недоступен")
    return None


def _reddit_link(d):
    return "https://www.reddit.com" + (d.get("permalink") or "")


def post_meme(target, state):
    meme = fetch_meme()
    if not meme:
        log.warning("Мем дня: не удалось получить мем")
        return False
    embed = {
        "title": "😂 Мем дня",
        "description": meme["title"][:256] + (f"\n\n[Пост на Reddit]({meme['post']})" if meme["post"] else ""),
        "color": 0xFF4500,
        "image": {"url": meme["image"]},
        "footer": {"text": f"r/{MEME_SUBREDDIT}"},
    }
    send_target(target, [{"embeds": [embed]}])
    state["meme_last_date"] = datetime.now(timezone.utc).isoformat()
    log.info("Мем дня: отправлен «%s»", meme["title"][:60])
    return True


# ---------- 2. Слово дня ----------

def fetch_word():
    """Случайная содержательная статья Википедии (не год, не список)."""
    for _ in range(10):
        try:
            r = requests.get(WIKI_RANDOM_URL, timeout=NEWS_TIMEOUT)
            r.raise_for_status()
            d = r.json()
        except Exception:
            return None
        title = d.get("title") or ""
        if not title:
            continue
        if re.match(r"^\d", title):            # годы и числительные
            continue
        if re.search(r"\(.*\d{3,4}\)", title):  # «... (1985)» и подобные
            continue
        if title.lower().startswith(("список", "категория", "шаблон")):
            continue
        extract = (d.get("extract") or "").strip()
        if len(extract) < 80:                   # пустышки-заглушки
            continue
        return {
            "title": title,
            "description": (d.get("description") or "").strip(),
            "extract": extract[:900],
            "url": d.get("content_urls", {}).get("desktop", {}).get("page") or "",
        }
    return None


def post_word(target, state):
    word = fetch_word()
    if not word:
        log.warning("Слово дня: не удалось получить статью")
        return False
    descr = f"**{word['description']}**\n\n" if word["description"] else ""
    link = f"\n\n🔗 [Читать на Википедии]({word['url']})" if word["url"] else ""
    embed = {
        "title": f"🎲 Слово дня: {word['title']}",
        "description": descr + word["extract"] + link,
        "color": 0x3366CC,
        "footer": {"text": "Википедия"},
    }
    send_target(target, [{"embeds": [embed]}])
    state["word_last_date"] = datetime.now(timezone.utc).isoformat()
    log.info("Слово дня: «%s»", word["title"])
    return True


# ---------- 3. Игровые новости ----------

def fetch_news(state):
    """Свежие новости из RSS-ленты, которых ещё не отправляли."""
    try:
        r = requests.get(NEWS_RSS, timeout=NEWS_TIMEOUT,
                         headers={"User-Agent": "discord-daily-bot/1.0"})
        r.raise_for_status()
    except Exception:
        log.warning("Игровые новости: RSS-лента недоступна")
        return []

    sent = set(state.get("news_sent_guids") or [])

    titles = re.findall(r"<item>(.*?)</item>", r.text, re.S)
    items = []
    for block in titles:
        guid_m = re.search(r"<guid[^>]*>(.*?)</guid>", block, re.S)
        title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", block, re.S)
        link_m = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", block, re.S)
        desc_m = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", block, re.S)
        date_m = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
        if not (guid_m and title_m):
            continue
        guid = guid_m.group(1).strip()
        title = re.sub(r"<[^>]+>", "", title_m.group(1)).strip()
        if guid in sent or not title:
            continue
        desc = re.sub(r"<[^>]+>", "", desc_m.group(1)) if desc_m else ""
        desc = desc.strip()[:400]
        items.append({
            "guid": guid,
            "title": title,
            "link": (link_m.group(1).strip() if link_m else ""),
            "description": desc,
            "date": date_m.group(1).strip() if date_m else "",
        })
    return items[:NEWS_MAX]


def post_news(target, state):
    items = fetch_news(state)
    if not items:
        log.info("Игровые новости: свежих новостей нет")
        return False

    payloads = []
    for it in items:
        descr = f"{it['description']}\n\n" if it["description"] else ""
        link = f"[Читать полностью]({it['link']})" if it["link"] else ""
        payload = {"embeds": [{
            "title": f"📰 {it['title']}"[:256],
            "description": descr + link,
            "color": 0x2ECC71,
            "footer": {"text": it["date"] or "Игровые новости"},
        }]}
        payloads.append(payload)

    send_target(target, payloads)

    sent = set(state.get("news_sent_guids") or [])
    for it in items:
        sent.add(it["guid"])
    # Храним не больше 300 GUID — старые выталкиваются
    state["news_sent_guids"] = sorted(sent)[-300:]
    state["news_last_date"] = datetime.now(timezone.utc).isoformat()
    log.info("Игровые новости: отправлено %d шт.", len(items))
    return True


# ---------- Основной цикл ----------

def job():
    state = load_state()
    results = []

    sections = [
        ("мем дня", parse_target(MEME_TARGET), post_meme),
        ("слово дня", parse_target(WORD_TARGET), post_word),
        ("игровые новости", parse_target(NEWS_TARGET), post_news),
    ]

    for name, target, poster in sections:
        try:
            results.append((name, poster(target, state)))
        except Exception:
            log.exception("Секция «%s»: ошибка", name)
            results.append((name, False))

    save_state(state)
    for name, ok in results:
        log.info("%s: %s", name, "готово" if ok else "не отправлено")


if __name__ == "__main__":
    job()
