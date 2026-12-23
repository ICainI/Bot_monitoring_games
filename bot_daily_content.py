import html
import json
import logging
import os
import random
import re
import xml.etree.ElementTree as ET

import requests

STATE_FILE = "daily_content_state.json"

# --- Источники ---
MEME_SUBREDDIT = os.getenv("MEME_SUBREDDIT", "Pikabu")
NEWS_RSS = os.getenv("NEWS_RSS", "https://rss.stopgame.ru/rss_news.xml")
NEWS_RSS_FALLBACK = os.getenv("NEWS_RSS_FALLBACK", "https://www.igromania.ru/rss/news-game.rss")
NEWS_MAX = int(os.getenv("NEWS_MAX", "5"))
NEWS_FULL_LIMIT = 3800          # максимум текста статьи в карточке (лимит embed 4096)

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


# ---------- 2. Слова дня (встроенная база: три слова на выбор) ----------

WORDS_PER_DAY = 3  # сколько слов выдаётся за прогон

CATEGORY_ICONS = {
    "Древняя Русь": "🏛",
    "Культуры мира": "🏮",
    "Молодёжный сленг": "🔥",
}

# (слово, значение). Базу легко расширять — просто добавляй кортежи в списки.
WORD_BANK = {
    "Древняя Русь": [
        ("Свиток", "лист пергамента или бумаги, свёрнутый в трубку: так хранили книги и документы до появления переплёта"),
        ("Вече", "народное собрание в древнерусских городах: решали вопросы войны, мира и выборы князя"),
        ("Волхв", "мудрец и прорицатель у древних славян — гадал, лечил и толковал знамения"),
        ("Оберег", "предмет или узор, который по поверьям защищал хозяина от зла и болезней"),
        ("Капище", "языческий храм: площадка со статуями богов, где проводили обряды"),
        ("Ратай", "пахарь — крестьянин, работающий за сохой"),
        ("Колчан", "футляр для стрел, который носили у пояса или за спиной"),
        ("Длань", "ладонь, рука (устаревшее) — часто встречается в летописях и фольклоре"),
        ("Выя", "шея (устаревшее): «не гнуть выи» — не покоряться"),
        ("Перст", "палец — отсюда «перстень» и выражение «указующий перст»"),
        ("Чело", "лоб: отсюда «очелье» и «челом бить» — упрямо просить о чём-то"),
        ("Верея", "столб, на который навешиваются створки ворот"),
        ("Гридница", "парадный зал в княжеском дворце, где дружина пировала и принимала гостей"),
        ("Гридень", "младший дружинник князя — его воин и слуга"),
        ("Посадник", "выборный глава города в Древней Руси, например в Новгороде"),
        ("Оброк", "годовой платёж крестьянина феодалу деньгами или продуктами"),
        ("Тягло", "подати и повинности, возложенные на крестьянский двор"),
        ("Вира", "штраф за преступление в пользу князя по законам «Русской Правды»"),
        ("Смерд", "крестьянин в Древней Руси: зависимый от князя, но свободный"),
        ("Закуп", "полусвободный крестьянин, отрабатывавший взятую в долг ссуду («купу»)"),
        ("Городище", "остатки древнего укреплённого поселения, сохранившиеся до наших дней"),
        ("Изба", "бревенчатый крестьянский дом с печью-каменкой"),
        ("Целовальник", "должностной человек, присягавший на верность: «целовал крест»"),
        ("Окоем", "горизонт, всё, что видно вокруг (книжно-архаичное)"),
        ("Заступ", "лопата или покровитель, защитник (архаичное, библейский оттенок)"),
    ],
    "Культуры мира": [
        ("Дао", "«путь» — всеобщий закон вещей в китайской философии: до конца словами не описать"),
        ("Ци", "жизненная энергия, пронизывающая всё сущее в китайском учении"),
        ("Инь и Ян", "две противоположные силы мироздания: тёмное и светлое, мягкое и твёрдое"),
        ("Фэншуй", "китайское учение о том, как располагать дом и вещи, чтобы «ветер и вода» приносили удачу"),
        ("Дзен", "направление буддизма из Китая и Японии: истину постигают не словами, а созерцанием"),
        ("Кицунэ", "лиса-оборотень из японских сказаний: хитрая, но не всегда злая"),
        ("Хикикомори", "человек, добровольно изолировавшийся от общества и почти не выходящий из дома (Япония)"),
        ("Мандала", "сакральная схема-символ вселенной в буддизме и индуизме (Индия)"),
        ("Мокша", "освобождение души от бесконечного круговорота перерождений (Индия)"),
        ("Дхарма", "вечный закон и личный долг человека в индийской философии"),
        ("Бунгало", "одноэтажный дом с террасой; слово пришло из хинди (Индия)"),
        ("Суфий", "последователь мистического течения ислама, ищущий близости к богу (Персия, Аравия)"),
        ("Караван", "обоз людей и вьючных животных, идущий через пустыню (из персидского)"),
        ("Хаммам", "восточная баня с паром и мраморными лежаками (арабский Восток)"),
        ("Медресе", "духовная школа при мечети: учили грамоте, праву и богословию (арабский Восток)"),
        ("Курултай", "съезд монгольской знати, на котором провозглашали ханов"),
        ("Тамга", "родовой знак-печать у тюркских и монгольских народов; отсюда «таможня»"),
        ("Батыр", "богатырь, герой-воин у тюркских народов"),
        ("Джигит", "искусный и смелый наездник (из тюркских языков)"),
        ("Юрта", "разборное войлочное жилище кочевников Средней Азии"),
        ("Чум", "конический шалаш из жердей и оленьих шкур у народов Севера"),
        ("Тотем", "животное или растение, которое род считает своим предком и символом (Северная Америка)"),
        ("Вигвам", "куполообразное жилище индейцев из гнущихся стволов и коры (Северная Америка)"),
        ("Сакля", "каменное жилище горцев Кавказа и Крыма"),
        ("Сансара", "круговорот рождений и смертей, через который проходит душа (Индия)"),
    ],
    "Молодёжный сленг": [
        ("Кринж", "что-то настолько неловкое, что стыдно за другого"),
        ("Рофл", "что-то смешное; «рофлить» — ржать, смеяться"),
        ("База", "короткое одобрение: «сказал как есть, согласен»"),
        ("Вайб", "атмосфера, настроение места или человека"),
        ("Флексить", "нарочито хвастаться, щеголять перед другими"),
        ("Чилить", "расслабляться, отдыхать без дел"),
        ("Краш", "человек, который нравится; взаимность не обязательна"),
        ("Хайп", "шумиха вокруг чего-то; «хайпить» — раскручивать"),
        ("Байт", "контент, созданный чтобы спровоцировать реакцию и внимание"),
        ("Душнила", "зануда, который придирается к мелочам"),
        ("Сигма", "независимый одиночка, который держится сам по себе (интернет-мем)"),
        ("Тильт", "состояние, когда из-за злости и раздражения играешь всё хуже"),
        ("Имба", "что-то неоправданно сильное, несбалансированное (из игр)"),
        ("Кд", "перезарядка умения в игре (cooldown): «на кд» — временно недоступно"),
        ("Дпс", "урон в секунду; так называют и роль урона в команде"),
        ("Тиммейт", "напарник по команде в сетевой игре"),
        ("Нуб", "новичок или неумелый игрок"),
        ("Афк", "«отошёл от клавиатуры»: сейчас отсутствую"),
        ("Го", "«поехали, давай»: зов начинать"),
        ("Изи", "легко, без усилий"),
        ("Гг", "«хорошая игра», вежливое завершение матча"),
        ("Скам", "мошенничество, обман (особенно с деньгами и криптой)"),
        ("Рил", "«реально», правда"),
        ("Слэй", "«сделано блестяще»: поддержка чужого успеха"),
        ("Пруф", "доказательство, подтверждение слов скрином или ссылкой"),
    ],
}


def _wiktionary_link(word):
    return "https://ru.wiktionary.org/wiki/" + requests.utils.quote(word)


def pick_words(state):
    """WORDS_PER_DAY слов из разных категорий, без повторов, пока база не исчерпается."""
    used = set(state.get("word_used") or [])
    picks = []
    for cat in random.sample(list(WORD_BANK), k=len(WORD_BANK)):
        pool = [entry for entry in WORD_BANK[cat] if entry[0] not in used]
        if not pool:
            # категория исчерпана — забываем её слова и продолжаем
            used -= {w for w, _ in WORD_BANK[cat]}
            pool = list(WORD_BANK[cat])
        pick = random.choice(pool)
        used.add(pick[0])
        picks.append((cat, pick))
    return picks


def run_word(state):
    picks = pick_words(state)

    lines = []
    for cat, (word, meaning) in picks:
        icon = CATEGORY_ICONS.get(cat, "•")
        lines.append(f"{icon} **{word}** — {cat}\n"
                     f"{meaning}\n"
                     f"🔗 [Найти в Викисловаре]({_wiktionary_link(word)})")

    descr = "Выбери своё слово дня — какое откликнулось:\n\n" + "\n\n".join(lines)

    embed = {
        "title": "🎲 Слова дня: выбери своё",
        "description": descr[:4000],
        "color": 0x57C7A3,
        "footer": {"text": "Слова дня • три варианта, каждый выбирает своё"},
    }
    send_embed(os.getenv("WORD_TARGET", ""), embed, "канал слова дня")

    remember(state, "word_used", [word for _, (word, _) in picks])
    save_state(state)
    log.info("Слова дня отправлены: %s", ", ".join(w for _, (w, _) in picks))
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
