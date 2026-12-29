import html
import json
import logging
import os
import random
import re
import sys
import xml.etree.ElementTree as ET

import requests

# Состояние и библиотека — рядом со скриптом (bot/discord/data/).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
STATE_FILE = os.path.join(BASE_DIR, "data", "daily_content_state.json")
LIBRARY_FILE = os.path.join(BASE_DIR, "data", "word_library.json")

# --- Источники ---
MEME_SUBREDDIT = os.getenv("MEME_SUBREDDIT", "Pikabu")
NEWS_RSS = os.getenv("NEWS_RSS", "https://rss.stopgame.ru/rss_news.xml")
NEWS_RSS_FALLBACK = os.getenv("NEWS_RSS_FALLBACK", "https://www.igromania.ru/rss/news-game.rss")
NEWS_MAX = int(os.getenv("NEWS_MAX", "5"))
NEWS_FULL_LIMIT = 3800          # максимум текста статьи в карточке (лимит embed 4096)

WORDS_PER_DAY = int(os.getenv("WORDS_PER_DAY", "3"))            # всего слов в карточке
EXTERNAL_WORDS_PER_RUN = int(os.getenv("EXTERNAL_WORDS_PER_RUN", "2"))  # сколько из живого словаря
EXTERNAL_MAX_CHECKS = int(os.getenv("EXTERNAL_MAX_CHECKS", "12"))       # сколько кандидатов проверять
LIB_ICON = "\U0001F4D6"                                          # иконка слов из живого словаря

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


def _write_json_atomic(path, data, **dump_kwargs):
    """Атомарная запись JSON: временный файл + os.replace."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, **dump_kwargs)
    os.replace(tmp, path)


def save_state(state):
    _write_json_atomic(STATE_FILE, state, indent=2)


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
        json={"embeds": [embed]},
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


# ---------- 2. Слова дня (библиотека на GitHub + живой Викисловарь) ----------

WIKT_API = "https://ru.wiktionary.org/w/api.php"


def _is_word_title(t):
    if len(t) < 3:
        return False
    if t.isupper():
        return False  # аббревиатуры типа СССР
    if re.search(r"(список|значения|категория|википроект)", t.lower()):
        return False
    # только кириллица, дефисы и пробелы — настоящие русские слова
    return bool(re.fullmatch(r"[А-ЯЁа-яё][А-ЯЁа-яё\- ]{2,}", t))


def _clean_wiki_markup(t):
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)
    while "{{" in t and "}}" in t:
        new = re.sub(r"\{\{[^{}]*\}\}", "", t)
        if new == t:
            break
        t = new
    t = re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]\]", r"\1", t)
    t = re.sub(r"'{1,3}", "", t)   # жирный/курсив вики-разметки
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


# Заголовок русской части: «= {{-ru-}} =» (современный шаблон) или «== Русский ==» (старый).
_RU_HEADER_RE = re.compile(r"^(=+)\s*(?:\{\{\s*-ru-\s*\}\}|Русский)\s*\1\s*$", re.M)


def _definitions_from_wikitext(wikitext, max_defs=3):
    """Определения из русской части статьи: строки списка '#' до конца секции."""
    m = _RU_HEADER_RE.search(wikitext)
    if not m:
        return []
    # Конец русской части — следующий заголовок того же уровня (другой язык).
    end_re = r"^={%d}(?!=)" % len(m.group(1))
    rest = wikitext[m.end():]
    nxt = re.search(end_re, rest, re.M)
    ru_seg = rest[:nxt.start()] if nxt else rest

    defs = []
    for line in ru_seg.split("\n"):
        line = line.strip()
        if not line.startswith("#") or line.startswith(("#:", "#*")):
            continue
        d = _clean_wiki_markup(line.lstrip("#").strip())
        if len(d) >= 10 and d not in defs:
            defs.append(d)
        if len(defs) >= max_defs:
            break
    return defs


def _fetch_wikt(params):
    r = requests.get(WIKT_API, params=params,
                     headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_random_words(rounds=3):
    """Случайные статьи Викисловаря сразу с вики-текстом (лимит random — 20 за запрос)."""
    pages = {}
    for _ in range(rounds):
        try:
            data = _fetch_wikt({
                "action": "query", "generator": "random",
                "grnnamespace": "0", "grnlimit": "20",
                "prop": "revisions", "rvprop": "content", "rvslots": "main",
                "format": "json"})
            for p in ((data.get("query") or {}).get("pages") or {}).values():
                if p.get("title"):
                    rev = (p.get("revisions") or [{}])[0]
                    slots = (rev.get("slots") or {}).get("main") or {}
                    pages[p["title"]] = slots.get("*") or ""
        except Exception as e:
            log.warning("Слово дня: random-запрос не удался (%s)", e)
    return pages


def fetch_category_word():
    """Запасной путь по словарю: случайное слово из категории «Русские существительные»."""
    letter = random.choice("абвгдежзийклмнопрстуфхцчшщыэюя")
    data = _fetch_wikt({
        "action": "query", "list": "categorymembers",
        "cmtitle": "Категория:Русские существительные",
        "cmstartsortkeyprefix": letter, "cmlimit": "100",
        "cmprop": "title", "format": "json"})
    members = [m["title"] for m in
               ((data.get("query") or {}).get("categorymembers") or [])
               if m.get("title")]
    if not members:
        return {}
    title = random.choice(members)
    try:
        data = _fetch_wikt({
            "action": "parse", "page": title,
            "prop": "wikitext", "format": "json"})
        wikitext = ((data.get("parse") or {}).get("wikitext") or {}).get("*") or ""
        return {title: wikitext} if wikitext else {}
    except Exception as e:
        log.warning("Слово дня: страница «%s» не скачалась (%s)", title, e)
        return {}


def fetch_external_words(need, exclude=None):
    """Живые слова из Викисловаря: [(слово, определение)]. Может вернуть меньше, чем need.

    exclude — уже использованные слова (word_seen), их не предлагаем повторно.
    """
    exclude = set(exclude or ())
    out = []
    seen = set()

    # Путь 1: случайные статьи сразу с текстом
    pages = fetch_random_words()
    candidates = []
    for t in pages:
        if not _is_word_title(t) or t in seen:
            continue
        if (t.split("(")[0].strip() or t) in exclude:
            continue
        candidates.append(t)
    random.shuffle(candidates)
    for title in candidates[:EXTERNAL_MAX_CHECKS]:
        defs = _definitions_from_wikitext(pages[title])
        if defs:
            out.append((title.split("(")[0].strip() or title, defs[0]))
            seen.add(title)
        if len(out) >= need:
            return out

    # Путь 2: категория «Русские существительные»
    if len(out) < need:
        for _ in range(3):
            cat_pages = fetch_category_word()
            for title, wikitext in cat_pages.items():
                if title in seen or not _is_word_title(title):
                    continue
                word = title.split("(")[0].strip() or title
                if word in exclude:
                    continue
                defs = _definitions_from_wikitext(wikitext)
                if defs:
                    out.append((word, defs[0]))
                    seen.add(title)
                if len(out) >= need:
                    return out
    return out


# --- Библиотека слов в репозитории ---

def load_library():
    """Библиотека из word_library.json: плоский список записей с категорией и иконкой."""
    try:
        with open(LIBRARY_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        log.warning("Библиотека %s не найдена или битая — работаю без неё", LIBRARY_FILE)
        return []
    entries = []
    for cat in data.get("categories", []):
        name = cat.get("name") or "Прочее"
        icon = cat.get("icon") or "•"
        for w in cat.get("words", []):
            if not w.get("word") or not w.get("meaning"):
                continue
            entries.append({
                "word": w["word"],
                "meaning": w["meaning"],
                "category": name,
                "icon": icon,
                "sent": bool(w.get("sent")),
            })
    return entries


def _load_library_json():
    try:
        with open(LIBRARY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def pick_library_words(state, k):
    """k непомеченных слов из библиотеки. Если все отправлены — второй круг."""
    lib = load_library()
    if not lib:
        return []
    fresh = [e for e in lib if not e["sent"]]
    if not fresh:
        # Круг закончен: снимаем пометки sent в файле библиотеки и начинаем заново.
        log.info("Библиотека исчерпана (%d слов) — сбрасываю пометки, второй круг", len(lib))
        data = _load_library_json()
        if data is not None:
            for cat in data.get("categories", []):
                for w in cat.get("words", []):
                    w["sent"] = False
            _write_json_atomic(LIBRARY_FILE, data, indent=2)
        fresh = list(lib)
    random.shuffle(fresh)
    return fresh[:k]


def mark_library_sent(words):
    """Помечает слова флагом sent: true прямо в word_library.json (коммитится workflow)."""
    data = _load_library_json()
    if data is None:
        return
    targets = set(words)
    for cat in data.get("categories", []):
        for w in cat.get("words", []):
            if w.get("word") in targets:
                w["sent"] = True
    _write_json_atomic(LIBRARY_FILE, data, indent=2)


def _wiktionary_link(word):
    return "https://ru.wiktionary.org/wiki/" + requests.utils.quote(word)


def run_word(state):
    picks = []   # (иконка, слово, значение, ссылка, категория)

    # 1) Живой словарь: может дать 0..EXTERNAL_WORDS_PER_RUN слов,
    #    уже использованные (word_seen) пропускаем.
    ext = []
    try:
        ext = fetch_external_words(EXTERNAL_WORDS_PER_RUN,
                                   exclude=state.get("word_seen") or [])
    except Exception as e:
        log.warning("Слово дня: Викисловарь недоступен (%s) — беру из библиотеки", e)
    ext_words = []
    for word, meaning in ext:
        picks.append((LIB_ICON, word, meaning, _wiktionary_link(word), "Викисловарь"))
        ext_words.append(word)

    # 2) Библиотека добирает остаток (и полностью заменяет словарь при его падении)
    lib_picks = []
    need = WORDS_PER_DAY - len(picks)
    if need > 0:
        lib_picks = pick_library_words(state, need)
        for e in lib_picks:
            picks.append((e["icon"], e["word"], e["meaning"],
                          _wiktionary_link(e["word"]), e["category"]))

    if not picks:
        log.warning("Слова дня: не нашлось ни внешних слов, ни библиотечных")
        return False

    random.shuffle(picks)
    lines = []
    for icon, word, meaning, link, cat in picks:
        lines.append(f"{icon} **{word}** — {cat}\n"
                     f"{meaning}\n"
                     f"🔗 [Найти в Викисловаре]({link})")

    descr = "Выбери своё слово дня — какое откликнулось:\n\n" + "\n\n".join(lines)

    embed = {
        "title": "🎲 Слова дня: выбери своё",
        "description": descr[:4000],
        "color": 0x57C7A3,
        "footer": {"text": f"Слова дня • {len(picks)} варианта, каждый выбирает своё"},
    }
    send_embed(os.getenv("WORD_TARGET", ""), embed, "канал слова дня")

    # История и пометки — только после успешной отправки.
    if ext_words:
        remember(state, "word_seen", ext_words)
    if lib_picks:
        mark_library_sent([e["word"] for e in lib_picks])
        remember(state, "word_used", [e["word"] for e in lib_picks])
        log.info("Слова из библиотеки: %s (помечены sent)",
                 ", ".join(e["word"] for e in lib_picks))

    save_state(state)
    log.info("Слова дня отправлены: %s",
             ", ".join(f"{icon}{word}" for icon, word, *_ in picks))
    return True


# ---------- 3. Игровые новости (полный текст статьи) ----------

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
                "text": html.unescape(re.sub(r"<[^>]+>", "",
                                             fields.get("description") or "")).strip(),
            })
    return items


def _clean_rss_teaser(text):
    """Убирает хвосты «[…]», «Читать далее» из короткого описания RSS."""
    text = re.sub(r"\[…\]\s*$", "", text).strip()
    text = re.sub(r"(Читать далее|Читать полностью|Подробнее).*", "", text, flags=re.I).strip()
    return text


def fetch_full_article(url):
    """Скачивает страницу новости и вытаскивает текст абзацев."""
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()

    paras = []
    for p in re.findall(r"<p\b[^>]*>(.*?)</p>", r.text, re.S | re.I):
        t = re.sub(r"<[^>]+>", "", p)
        t = html.unescape(t).strip()
        if len(t) >= 50:  # отсекаем кнопки, подписи и прочий мусор
            paras.append(t)
    return "\n\n".join(paras)


def run_news(state):
    seen = seen_set(state, "news_seen")

    items, source_name = None, None
    for url, name in ((NEWS_RSS, "StopGame"), (NEWS_RSS_FALLBACK, "Игромания")):
        try:
            r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
            r.raise_for_status()
            parsed = parse_rss(r.text)
            if parsed:
                items, source_name = parsed, name
                break
            log.warning("Новости: %s вернул 0 позиций", name)
        except Exception as e:
            log.warning("Новости: %s недоступен (%s)", name, e)

    if not items:
        raise RuntimeError("ни один источник новостей не ответил")

    log.info("Новости: %s вернул %d позиций", source_name, len(items))

    fresh = [it for it in items if it["guid"] not in seen][:NEWS_MAX]
    if not fresh:
        log.info("Новости: ничего нового")
        return False

    for it in fresh:
        # Полный текст статьи: если страница отдалась — в карточку идёт он,
        # если нет — короткий анонс из ленты
        try:
            full = fetch_full_article(it["link"])
        except Exception as e:
            log.warning("Новости: статья %s не скачалась (%s)", it["link"], e)
            full = ""

        text = full or _clean_rss_teaser(it["text"])
        domain = re.match(r"https?://([^/]+)", it["link"])
        domain = domain.group(1) if domain else source_name

        embed = {
            "title": it["title"][:250],
            "url": it["link"],  # клик по заголовку ведёт на первоисточник
            "color": 0xE67E22,
            "description": text[:NEWS_FULL_LIMIT],
            "footer": {"text": f"{source_name} • {domain}"},
        }
        send_embed(os.getenv("NEWS_TARGET", ""), embed, "канал новостей")
        remember(state, "news_seen", [it["guid"]])
        save_state(state)
        log.info("Новость отправлена: %s (%s текст)",
                 it["title"][:60], "полный" if full else "короткий")

    log.info("Отправлено новостей: %d", len(fresh))
    return True


# ---------- Запуск ----------

def job():
    state = load_state()

    for label, fn in (("Мем дня", run_meme),
                      ("Слова дня", run_word),
                      ("Игровые новости", run_news)):
        try:
            fn(state)
        except Exception:
            log.exception("%s: не удалось выполнить секцию", label)

    log.info("Прогон завершён")


if __name__ == "__main__":
    job()
