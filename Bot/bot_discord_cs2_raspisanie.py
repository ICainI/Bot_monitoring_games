import json
import logging
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from io import BytesIO

import requests
from PIL import Image, ImageDraw, ImageFont


def _clean(raw):
    parts = re.findall(r"[A-Za-z0-9_-]+", raw or "")
    return max(parts, key=len) if parts else ""


def _clean_url(raw):
    m = re.search(r"https?://[^\s\"'`<>]+", raw or "")
    return m.group(0) if m else ""


API_KEY = _clean(os.getenv("PANDASCORE_TOKEN", ""))
WEBHOOK_URL = _clean_url(os.getenv("WEBHOOK_URL", ""))

SEEN_FILE = "data/seen_tournaments_discord.json"   # история уже отправленных матчей
TZ = timezone(timedelta(hours=3))             # часовой пояс сообщений (МСК)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("cs2_discord_bot")

# Плейсхолдеры, которые PandaScore ставит вместо названий команд
TBD_ALIASES = {"tbd", "tba", "unknown", ""}

LOGO_SIZE = 256          # высота картинки с эмблемами
FONT_CANDIDATES = [
    "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _get_font(size):
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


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
    """Уникальный ключ матча: id матча, с запасным вариантом."""
    if m.get("id") is not None:
        return f"m_{m['id']}"
    begin = m.get("begin_at") or ""
    names = "-".join(
        (o.get("opponent") or {}).get("name", "TBD") for o in m.get("opponents", [])
    )
    return f"raw_{begin}_{names}"


def has_real_teams(m):
    """True, если обе команды определены (не TBD и не пустые)."""
    opponents = [o.get("opponent") or {} for o in m.get("opponents", [])]
    names = [op.get("name", "") for op in opponents]
    if len(names) < 2:
        return False
    return all(n and n.strip().lower() not in TBD_ALIASES for n in names)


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


def _load_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        return Image.open(BytesIO(r.content)).convert("RGBA")
    except Exception:
        return None


def build_vs_image(url1, url2):
    """Склеивает две эмблемы в одну картинку 'лого — VS — лого'.

    Возвращает BytesIO с PNG или None, если хоть одной эмблемы нет.
    """
    img1 = _load_image(url1)
    img2 = _load_image(url2)
    if not img1 or not img2:
        return None

    def prep(img):
        img = img.copy()
        img.thumbnail((LOGO_SIZE, LOGO_SIZE), Image.LANCZOS)
        return img

    img1, img2 = prep(img1), prep(img2)

    margin, gap = 12, 70
    h = LOGO_SIZE + margin * 2
    w = margin + img1.width + gap + img2.width + margin
    canvas = Image.new("RGBA", (w, h), (32, 34, 37, 255))  # тёмный фон Discord

    canvas.paste(img1, (margin, (h - img1.height) // 2), img1)
    canvas.paste(img2, (margin + img1.width + gap, (h - img2.height) // 2), img2)

    d = ImageDraw.Draw(canvas)
    font = _get_font(40)
    text = "VS"
    bbox = d.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    cx = margin + img1.width + gap // 2
    d.text(
        (cx - tw / 2 - bbox[0], h / 2 - th / 2 - bbox[1]),
        text,
        font=font,
        fill=(235, 235, 235, 255),
    )

    buf = BytesIO()
    canvas.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf


def build_cards(matches):
    """Собирает карточки: embed + картинка с эмблемами (или без неё)."""
    cards = []
    for m in matches:
        opponents = [(o.get("opponent") or {}) for o in m.get("opponents", [])]
        names = [op.get("name", "TBD") for op in opponents]
        while len(names) < 2:
            names.append("TBD")
        logos = [op.get("image_url") for op in opponents]

        league = (m.get("league") or {}).get("name", "Неизвестный турнир")
        serie = (m.get("serie") or {}).get("name", "")
        tour = f"{league} — {serie}" if serie else league

        begin = m.get("begin_at")
        if begin:
            when = datetime.fromisoformat(begin.replace("Z", "+00:00")).astimezone(TZ)
            when_str = when.strftime("%d.%m %H:%M") + " МСК"
        else:
            when_str = "время TBD"

        embed = {
            "title": f"{names[0]} 🆚 {names[1]}",
            "color": 0x5865F2,
            "fields": [
                {"name": "🏆 Турнир", "value": tour, "inline": True},
                {"name": "🕒 Начало", "value": when_str, "inline": True},
            ],
            "footer": {"text": "CS2"},
        }

        buf = build_vs_image(logos[0] if logos else None,
                             logos[1] if len(logos) > 1 else None)
        if buf is None:
            # Если обе эмблемы не скачались — хотя бы одна, как раньше
            if logos and logos[0]:
                embed["thumbnail"] = {"url": logos[0]}

        cards.append({"embed": embed, "png": buf})
    return cards


def send(cards):
    # Discord принимает максимум 10 embeds и 10 файлов в одном сообщении
    for i in range(0, len(cards), 10):
        chunk = cards[i:i + 10]
        payload = {"embeds": [c["embed"] for c in chunk]}
        files = []
        attachments = []
        for n, c in enumerate(chunk):
            if c["png"]:
                fn = f"vs_{i + n}.png"
                payload["embeds"][n]["image"] = {"url": f"attachment://{fn}"}
                attachments.append({"id": n, "filename": fn})
                files.append((f"files[{n}]", (fn, c["png"], "image/png")))
        if attachments:
            payload["attachments"] = attachments
            r = requests.post(
                WEBHOOK_URL,
                data={"payload_json": json.dumps(payload)},
                files=files,
                timeout=30,
            )
        else:
            r = requests.post(WEBHOOK_URL, json=payload, timeout=30)
        r.raise_for_status()


def job():
    if not WEBHOOK_URL or not API_KEY:
        log.error("Нет WEBHOOK_URL или PANDASCORE_TOKEN — проверь секреты!")
        sys.exit(1)

    try:
        matches = fetch_upcoming_matches()
        log.info("Получено матчей от API: %d", len(matches))

        matches = [m for m in matches if has_real_teams(m)]
        log.info("Матчей с определёнными командами: %d", len(matches))

        seen = load_seen()

        match_ids = {match_key(m) for m in matches}
        new = match_ids - seen
        if not new:
            log.info("Новых матчей нет")
            return

        fresh = [m for m in matches if match_key(m) in new]
        cards = build_cards(fresh)
        send(cards)
        save_seen(seen | new)
        log.info("Отправлено в Discord: %d новых матчей", len(new))
    except Exception:
        log.exception("Ошибка в цикле")
        sys.exit(1)


if __name__ == "__main__":
    job()
