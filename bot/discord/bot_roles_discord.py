import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import discord

# Очки участников — рядом со скриптом (bot/discord/data/); путь привязан к самому скрипту.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
STATE_FILE = os.path.join(BASE_DIR, "data", "points_roles.json")

# ================== ПРОГРЕССИЯ ==================
BASE_POINTS = 1400   # порог перехода с роли 1 на роль 2


def step_multiplier(from_idx):
    """Множитель перехода с роли from_idx на следующую."""
    if from_idx <= 5:
        return 2.0    # роли 1-5: х2
    elif from_idx <= 10:
        return 1.5    # роли 6-10: х1.5
    return 1.2        # роли 11-15: х1.2


# Каналы, где управляемые роли НЕ могут писать (ID каналов — не боятся эмодзи и переименований)
DENY_CHANNEL_IDS = [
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

# (название, цвет, описание)
ROLES = [
    ("Заблудший", "#5A6B6C", "Случайно забрёл в пределы гильдии, но древние печати уже заметили его присутствие"),
    ("Ищущий", "#4A5D5E", "Почувствовал, что за дверями обычного мира есть что-то ещё"),
    ("Послушник", "#3E5354", "Допущен во внутренние залы, но пока моет котлы и учит первые знаки"),
    ("Адепт", "#334A4C", "Прочёл первый свиток до конца и не сгорел, уже достижение"),
    ("Ученик Комитета", "#2C4447", "Официально признан гильдией, получил наставника"),
    ("Знаток тайн", "#7B5BA8", "Знает, где спрятаны ключи, но пока не знает, зачем"),
    ("Скиталец меж миров", "#6A4C93", "Путешествует по изломам реальности, возвращается не всегда тем же"),
    ("Служитель Ритуалов", "#5C3D85", "Проводит обряды самостоятельно, свечи уже не гаснут"),
    ("Хранитель Границ", "#4F3078", "Следит, чтобы чужое безумие не просачивалось в наши земли"),
    ("Магистр Узоров", "#43256B", "Плетёт судьбы как паутину, нити слушаются его рук"),
    ("Провидец", "#D35D4E", "Видит события до того, как они случаются, и молчит"),
    ("Архивариус Забытых Имён", "#C0392B", "Знает имена, которые лучше не произносить вслух"),
    ("Советник Комитета", "#A02C20", "Его слово способно склонить чашу весов Хаоса"),
    ("Владыка Туманов", "#801F15", "Власть над самим первозданным беспорядком"),
    ("Воплощение Хаоса", "#611410", "Не служит Комитету и не управляет им: Комитет существует, потому что он существует"),
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("discord_roles_bot")


def build_thresholds():
    """Порог очков для каждой роли: индекс роли -> очков."""
    th = {1: 0}
    points = 0
    for idx in range(2, len(ROLES) + 1):
        points = BASE_POINTS if idx == 2 else points * step_multiplier(idx - 1)
        th[idx] = int(round(points))
    return th


THRESHOLDS = build_thresholds()


def desired_role(points):
    """Наивысшая роль, доступная при данном количестве очков."""
    best = 1
    for idx in sorted(THRESHOLDS):
        if points >= THRESHOLDS[idx]:
            best = idx
    return best


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("message_points", {})
    return data


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# ---------- НИКНЕЙМЫ: только администраторы ----------

def _strip_nickname_permissions(perms):
    """Убирает у набора разрешений смену и управление никнеймами.

    Возвращает (permissions, было_ли_изменение).
    """
    changed = False
    # Смена СВОЕГО никнейма — то самое право, что позволяет юзеру переименовывать себя
    if perms.change_nickname:
        perms.change_nickname = False
        changed = True
    # Управление НИКНЕЙМАМИ ДРУГИХ — тоже отбираем: менять ник другим пусть могут только админы
    if perms.manage_nicknames:
        perms.manage_nicknames = False
        changed = True
    return perms, changed


async def sync_role_permissions(guild, all_roles):
    """У управляемых ролей забирает права менять никнеймы (себе и другим).

    Эти права — серверные: их нельзя закрыть через пермишены канала,
    поэтому правится сама роль. У кого остаётся право — только админские
    роли и роли с флагом «Администратор».
    """
    me = guild.me
    # @everyone — базовая роль: отбираем только право «Изменять никнейм»
    everyone = guild.default_role
    if everyone is not None and everyone.permissions.change_nickname:
        if everyone >= me.top_role:
            log.warning("Роль @everyone не ниже роли бота — не могу менять её разрешения")
        else:
            perms = everyone.permissions
            perms.change_nickname = False
            try:
                await everyone.edit(
                    permissions=perms,
                    reason="Только администраторы могут менять никнеймы",
                )
                log.info("Роль @everyone: запрещена смена никнейма")
            except discord.Forbidden:
                log.warning("Нет прав «Управление ролями» — не смог изменить разрешения роли @everyone")
    for role in all_roles.values():
        if role.is_default():
            continue  # @everyone уже обработана выше
        if role.permissions.administrator:
            log.warning("Роль %s с флагом «Администратор» — запрет никнеймов невозможен", role.name)
            continue
        perms, changed = _strip_nickname_permissions(role.permissions)
        if not changed:
            continue  # права уже сняты раньше — не дёргаем API зря
        if role >= me.top_role:
            log.warning("Роль %s выше роли бота — не могу менять её разрешения", role.name)
            continue
        try:
            await role.edit(
                permissions=perms,
                reason="Только администраторы могут менять никнеймы",
            )
            log.info("Роль %s: запрещена смена никнеймов", role.name)
        except discord.Forbidden:
            log.warning("Нет прав «Управление ролями» — не смог изменить разрешения роли %s", role.name)


async def ensure_roles(guild):
    """Создаёт все 15 ролей, возвращает словарь имя -> роль."""
    existing = {r.name: r for r in guild.roles}
    result = {}
    for name, hexcolor, desc in ROLES:
        role = existing.get(name)
        if role is None:
            role = await guild.create_role(
                name=name,
                colour=discord.Color.from_str(hexcolor),
                reason="Автосоздание ролей гильдии",
            )
            try:
                await role.edit(description=desc, reason="Описание роли")
            except (TypeError, AttributeError):
                log.warning("Библиотека не поддерживает описание роли — задай вручную: %s", name)
            log.info("Создана роль: %s", name)
        else:
            # Обновляем цвет и описание, если роль уже существует
            need_update = False
            kwargs = {"reason": "Синхронизация ролей гильдии"}
            if role.colour != discord.Color.from_str(hexcolor):
                kwargs["colour"] = discord.Color.from_str(hexcolor)
                need_update = True
            try:
                if (role.description or "") != desc:
                    kwargs["description"] = desc
                    need_update = True
                if need_update:
                    await role.edit(**kwargs)
                    log.info("Обновлена роль: %s", name)
            except (TypeError, AttributeError):
                pass
        result[name] = role
    return result


async def scan_messages(guild, state):
    """Считает сообщения участников с прошлого запуска (+1 очко за сообщение).

    Если last_scan пуст (первый запуск или сброс состояния) — сканируем
    всю историю с момента создания сервера.
    """
    last = state.get("last_scan")
    after = datetime.fromisoformat(last) if last else guild.created_at
    counts = {}
    for ch in guild.text_channels:
        try:
            async for msg in ch.history(limit=None, after=after, oldest_first=True):
                if msg.author.bot:
                    continue
                uid = str(msg.author.id)
                counts[uid] = counts.get(uid, 0) + 1
        except discord.Forbidden:
            continue
    for uid, n in counts.items():
        state["message_points"][uid] = state["message_points"].get(uid, 0) + n
    state["last_scan"] = datetime.now(timezone.utc).isoformat()
    return counts


def total_points(member, state):
    """Очки = сообщения + 1 очко за каждую минуту на сервере."""
    msg_pts = state["message_points"].get(str(member.id), 0)
    if member.joined_at:
        minutes = (discord.utils.utcnow() - member.joined_at).total_seconds() / 60
        return msg_pts + minutes * 1.0
    return msg_pts


async def sync_members(guild, all_roles):
    """Выдаёт и снимает роли по количеству очков."""
    state = load_state()
    counts = await scan_messages(guild, state)
    log.info("Новых сообщений учтено: %d", sum(counts.values()))

    me = guild.me
    managed = list(all_roles.values())
    changed = 0
    for member in guild.members:
        if member.bot:
            continue
        pts = total_points(member, state)
        idx = desired_role(pts)
        wanted = all_roles[ROLES[idx - 1][0]]

        to_remove = [r for r in member.roles if r in managed and r is not wanted]
        if to_remove:
            await member.remove_roles(*to_remove, reason="Синхронизация рангов")
            changed += 1

        if wanted not in member.roles:
            if wanted >= me.top_role:
                log.warning("Роль %s выше роли бота — пропускаю %s", wanted.name, member)
                continue
            await member.add_roles(wanted, reason="Синхронизация рангов")
            changed += 1
            log.info("%s -> роль %s (%d очков)", member.display_name, wanted.name, int(pts))

    save_state(state)
    log.info("Изменений ролей: %d", changed)


async def sync_channels(guild, all_roles):
    """Во всех каналах из DENY_CHANNEL_IDS запрещает писать для управляемых ролей."""
    for cid in DENY_CHANNEL_IDS:
        channel = guild.get_channel(cid)
        if channel is None:
            log.warning("Канал с ID %s не найден — проверь ID", cid)
            continue
        for role in all_roles.values():
            overwrite = channel.overwrites_for(role)
            if overwrite.send_messages is False:
                continue
            overwrite.send_messages = False
            await channel.set_permissions(role, overwrite=overwrite, reason="Запрет писать в канал")
        log.info("Канал %s: все роли закрыты на запись", channel.name)


async def main():
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        log.error("Не задан DISCORD_BOT_TOKEN — проверь секреты!")
        sys.exit(1)

    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True  # нужно для подсчёта сообщений — включи в Developer Portal!

    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        try:
            for guild in client.guilds:
                log.info("Сервер: %s (%d участников)", guild.name, len(guild.members))
                roles = await ensure_roles(guild)
                await sync_role_permissions(guild, roles)  # запрет никнеймов для управляемых ролей
                await sync_members(guild, roles)
                await sync_channels(guild, roles)
        except Exception:
            log.exception("Ошибка синхронизации")
        finally:
            await client.close()

    await client.start(token)


if __name__ == "__main__":
    asyncio.run(main())
