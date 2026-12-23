import html
import json
import logging
import os
import random
import re
import sys
import xml.etree.ElementTree as ET

import requests

STATE_FILE = "daily_content_state.json"

# --- Источники ---
MEME_SUBREDDIT = os.getenv("MEME_SUBREDDIT", "Pikabu")
NEWS_RSS = os.getenv("NEWS_RSS", "https://rss.stopgame.ru/rss_news.xml")
NEWS_RSS_FALLBACK = os.getenv("NEWS_RSS_FALLBACK", "https://www.igromania.ru/rss/news-game.rss")
NEWS_MAX = int(os.getenv("NEWS_MAX", "5"))
WORD_MIN_LEN = int(os.getenv("WORD_MIN_LEN", "120"))

# User-Agent по правилам Wikimedia: имя/версия + кто владелец
USER_AGENT = "DailyContentBot/1.0 (GitHub Actions; Discord roles bot)"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("daily_content_bot")


# ---------- Состояние ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def seen_set(state, key, limit=500):
    return set((state.get(key) or [])[-limit:])


def remember(state, key, ids, limit=500):
    kept = list(state.get(key) or [])
    kept.extend(ids)
    state[key] = kept[-limit:]


# ---------- Отправка ----------

def _parse_target(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if raw.startswith("http"):
        return "webhook", raw
    m = re.match(r"^(\d+):(.*)$", raw)
    if m:
        return "channel", m.group(1)
    return None, None


def send_embed(raw_target, embed, label):
    kind, value = _parse_target(raw_target)
    if kind is None:
        raise ValueError(f"Не задан адрес для {label}")

    if kind == "webhook":
        r = requests.post(value, json={"embeds": [embed]}, timeout=30)
        r.raise_for_status()
        return

    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Задан ID канала, но нет DISCORD_BOT_TOKEN")
    r = requests.post(
        f"https://discord.com/api/v10/channels/{value}/messages",
        headers={"Authorization": f"Bot {token}"},
        json={"embed": embed},
        timeout=30)
    r.raise_for_status()


# ---------- 1. Мем дня ----------

def fetch_reddit_memes():
    r = requests.get(
        f"https://www.reddit.com/r/{MEME_SUBREDDIT}/top.json",
        params={"t": "day", "limit": "50"},
        headers={"User-Agent": USER_AGENT},
        timeout=30)
    r.raise_for_status()
    children = r.json().get("data", {}).get("children") or []
    out = []
    for c in children:
        d = c.get("data") or {}
        if d.get("stickied") or d.get("over_18"):
            continue
        url = d.get("url_overridden_by_dest") or d.get("url") or ""
        if not any(url.lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp")):
            continue
        out.append({
            "id": d.get("id") or "",
            "title": d.get("title") or "Мем",
            "image": url,
            "link": "https://www.reddit.com" + (d.get("permalink") or ""),
            "score": int(d.get("score") or 0),
        })
    return out


def fetch_fallback_memes():
    r = requests.get("https://meme-api.com/gimme/" + MEME_SUBREDDIT + "/50", timeout=30)
    r.raise_for_status()
    out = []
    for m in (r.json().get("memes") or []):
        out.append({
            "id": m.get("postLink") or "",
            "title": m.get("title") or "Мем",
            "image": m.get("url") or "",
            "link": m.get("postLink") or "",
            "score": 0,
        })
    return out


def run_meme(state):
    seen = seen_set(state, "meme_seen")
    memes = []
    try:
        memes = fetch_reddit_memes()
    except Exception as e:
        log.warning("Мемы: Reddit недоступен (%s) — пробую запасной источник", e)
    if not memes:
        memes = fetch_fallback_memes()

    fresh = [m for m in memes if m["id"] not in seen]
    log.info("Мемы: всего %d, новых %d", len(memes), len(fresh))
    if not fresh:
        log.info("Мемы: новых не нашлось")
        return False

    fresh.sort(key=lambda m: m["score"], reverse=True)
    pick = random.choice(fresh[:15])

    embed = {
        "title": pick["title"][:250],
        "url": pick["link"],
        "color": 0x5865F2,
        "image": {"url": pick["image"]},
        "footer": {"text": f"r/{MEME_SUBREDDIT} • мем дня"},
    }
    send_embed(os.getenv("MEME_TARGET", ""), embed, "канал мемов")

    remember(state, "meme_seen", [pick["id"]])
    save_state(state)
    log.info("Мем отправлен: %s", pick["title"][:60])
    return True


# ---------- 2. Слово дня ----------

def fetch_wiki_pages():
    """Один запрос к action API: 50 случайных статей сразу с вводным текстом."""
    r = requests.get(
        "https://ru.wikipedia.org/w/api.php",
        params={"action": "query", "generator": "random",
                "grnnamespace": "0", "grnlimit": "50",
                "prop": "extracts", "exintro": "1", "explaintext": "1",
                "exlimit": "max", "format": "json"},
        headers={"User-Agent": USER_AGENT},
        timeout=30)
    r.raise_for_status()
    pages = (r.json().get("query") or {}).get("pages") or {}
    return list(pages.values())


def _interesting(title, extract):
    if len(extract) < WORD_MIN_LEN:
        return False
    if re.search(r"(список|значения|год\b|\d{3,})", title.lower()):
        return False
    return True


def run_word(state):
    seen = seen_set(state, "word_seen")
    pages = fetch_wiki_pages()
    log.info("Слово дня: Википедия вернула %d статей", len(pages))

    for p in pages:
        title = (p.get("title") or "").strip()
        extract = (p.get("extract") or "").strip()
        if not title or title in seen:
            continue
        if not _interesting(title, extract):
            continue

        word = title.split("(")[0].strip() or title
        page_url = f"https://ru.wikipedia.org/wiki/{requests.utils.quote(title.replace(' ', '_'))}"

        descr = f"📖 {word}\n\n{extract[:1200]}"
        descr += "\n\n🔗 [Читать на Википедии](" + page_url + ")"

        embed = {
            "title": "🎲 Слово дня: " + word[:240],
            "url": page_url,
            "description": descr[:4000],
            "color": 0x57C7A3,
            "footer": {"text": "Википедия • случайная статья"},
        }
        send_embed(os.getenv("WORD_TARGET", ""), embed, "канал слова дня")

        remember(state, "word_seen", [title])
        save_state(state)
        log.info("Слово дня отправлено: %s", word)
        return True

    log.info("Слово дня: подходящих статей не нашлось")
    return False


# ---------- 3. Игровые новости ----------

def _local_tag(tag):
    return tag.rsplit("}", 1)[-1]


def parse_rss(xml_text):
    root = ET.fromstring(xml_text)
    items = []
    for item in root.iter():
        if _local_tag(item.tag) != "item":
            continue
        fields = {}
        for child in item:
            fields.setdefault(_local_tag(child.tag), (child.text or "").strip())
        if fields.get("title") and fields.get("link"):
            items.append({
                "guid": fields.get("guid") or fields["link"],
                "title": re.sub(r"<[^>]+>", "", fields["title"]).strip(),
                "link": fields["link"].split("?", 1)[0],
                "text": html.unescape(re.sub(r"<[^>]+>", "", fields.get("description") or "")).strip(),
            })
    return items


def run_news(state):
    seen = seen_set(state, "news_seen")

    rss_text, source_name, source_url = None, None, None
    for url, name in ((NEWS_RSS, "StopGame"), (NEWS_RSS_FALLBACK, "Игромания")):
        try:
            r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
            r.raise_for_status()
            items = parse_rss(r.text)
            if items:
                rss_text, source_name, source_url = r.text, name, url
                break
            log.warning("Новости: %s вернул 0 позиций", name)
        except Exception as e:
            log.warning("Новости: %s недоступен (%s)", name, e)

    if rss_text is None:
        raise RuntimeError("ни один источник новостей не ответил")

    items = parse_rss(rss_text)
    log.info("Новости: %s вернул %d позиций", source_name, len(items))

    fresh = [it for it in items if it["guid"] not in seen][:NEWS_MAX]
    if not fresh:
        log.info("Новости: ничего нового")
        return False

    for it in fresh:
        embed = {
            "title": it["title"][:250],
            "url": it["link"],
            "color": 0xE67E22,
            "footer": {"text": f"{source_name} • игровые новости"},
        }
        if it["text"]:
            embed["description"] = it["text"][:900]
        send_embed(os.getenv("NEWS_TARGET", ""), embed, "канал новостей")
        remember(state, "news_seen", [it["guid"]])
        save_state(state)

    log.info("Отправлено новостей: %d", len(fresh))
    return True


# ---------- Запуск ----------

def job():
    state = load_state()

    for label, fn in (("Мем дня", run_meme),
                      ("Слово дня", run_word),
                      ("Игровые новости", run_news)):
        try:
            fn(state)
        except Exception:
            log.exception("%s: не удалось выполнить секцию", label)

    log.info("Прогон завершён")


if __name__ == "__main__":
    job()
