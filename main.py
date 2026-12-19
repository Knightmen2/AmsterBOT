"""AmsterBOT — выдача файлов после проверки подписки на каналы.

Техдок и обслуживание: TECH.md (рядом с этим файлом).
Бэкап старой версии: папка «амстерчит бот бэкап» в Downloads.

Кратко по механикам:
  • Обязательный канал AmsterCheats задан ID (_AMSTER_CHANNEL_ID) + invite.
  • Доп. каналы в таблице channels; у субадмин-файлов — file_channels.
  • Задание «набрать N подписчиков»: subscriber_goal + invite «amster bot»
    БЕЗ member_limit (лимит считает бот, не Telegram-ссылка).
  • Прогресс: channel_joins + прирост get_chat_member_count к members_baseline.
  • Цель достигнута → purge_channel_everywhere (БД + revoke invite).
  • Админка /admin — одно редактируемое сообщение + inline-кнопки.
  • /get <file_hash> — статистика и готовая ссылка на файл.

Запуск локально: pip install -r requirements.txt && python main.py
Прод: Bothost ← GitHub Knightmen2/AmsterBOT, БД Turso (TURSO_* env).
Бот должен быть админом каналов (для заданий — право «пригласительные ссылки»).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

try:
    import turso_serverless
except ImportError:  # локально без пакета — только sqlite-файл
    turso_serverless = None  # type: ignore

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import StateFilter, BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    User,
)
from aiogram.utils.text_decorations import html_decoration
import html as html_lib
from collections import defaultdict, deque
from time import monotonic
import io
import tempfile

BOT_TOKEN = os.getenv("BOT_TOKEN", "8573398640:AAELCe9o54NX2Tm0Dsewcxln2ytDhHpuA_I").strip()
_DEFAULT_ADMINS = "7479229021,823427049"
_ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", os.getenv("ADMIN_ID", _DEFAULT_ADMINS))
ADMIN_IDS = frozenset(
    int(part.strip())
    for part in _ADMIN_IDS_RAW.split(",")
    if part.strip().lstrip("-").isdigit()
)
_PRIMARY_ADMIN_DEFAULT = next(
    (int(part.strip()) for part in _ADMIN_IDS_RAW.split(",")
     if part.strip().lstrip("-").isdigit()),
    7479229021,
)
PRIMARY_ADMIN_ID = int(os.getenv("MAIN_ADMIN_ID", str(_PRIMARY_ADMIN_DEFAULT)))
ADMIN_IDS = ADMIN_IDS | {PRIMARY_ADMIN_ID}
# Обязательный AmsterCheats: проверка подписки по ID (канал может быть закрыт).
# Кнопка пользователю — отдельный invite (_CORRECT_AMSTER_INVITE ниже).
_AMSTER_CHANNEL_ID = "-1001200332719"
_DEFAULT_MANDATORY = _AMSTER_CHANNEL_ID
# Юзернеймы, которые нельзя снова добавить как «доп. канал» (обязательный — по ID).
_REMOVED_CHANNELS = frozenset({"@dfgames2", "@amstercheats"})


def _parse_channel_list(raw: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        value = part.strip()
        if not value:
            continue
        if not value.startswith("@") and not value.lstrip("-").isdigit():
            value = f"@{value}"
        key = value.lower()
        if key in seen or key in _REMOVED_CHANNELS:
            continue
        seen.add(key)
        result.append(value)
    return result


# Обязательный канал: ID (не @), т.к. канал могут закрыть/сделать приватным.
MANDATORY_CHANNELS = [_AMSTER_CHANNEL_ID]

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "bot.db"
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "").strip()
USE_TURSO = bool(TURSO_DATABASE_URL and TURSO_AUTH_TOKEN)
ALLOWED_MEMBER_STATUSES = frozenset({"member", "creator", "administrator"})
HASH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
CHANNEL_ID_RE = re.compile(r"^-?\d{5,20}$")
INVITE_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)/?$",
    re.IGNORECASE,
)
NO_LINK = LinkPreviewOptions(is_disabled=True)
MANDATORY_LOOKUP = {item.lower() for item in MANDATORY_CHANNELS}


def normalize_invite_url(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    match = INVITE_RE.fullmatch(value)
    if not match:
        return None
    code = match.group(1)
    return f"https://t.me/+{code}"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("file_bot")

router = Router(name="users")
admin_router = Router(name="admin")
subadmin_router = Router(name="subadmin")


class BotStopMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and user.id != PRIMARY_ADMIN_ID:
            stopped = await meta_get("bot_stopped", "0")
            if stopped == "1":
                return None
        return await handler(event, data)


class AdminFilter(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        return user is not None and user.id in ADMIN_IDS


class SubAdminFilter(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        if user is None or user.id in ADMIN_IDS:
            return False
        return await is_sub_admin(user.id)


admin_router.message.filter(AdminFilter(), F.chat.type == ChatType.PRIVATE)
admin_router.callback_query.filter(AdminFilter())
subadmin_router.message.filter(SubAdminFilter(), F.chat.type == ChatType.PRIVATE)
subadmin_router.callback_query.filter(SubAdminFilter())


class AdminStates(StatesGroup):
    add_channel = State()
    add_channel_resolve = State()
    add_channel_goal = State()
    add_channel_title = State()
    delete_channel = State()
    pause_channel = State()
    resume_channel = State()
    set_link_channel = State()
    set_link_url = State()
    wait_ad_post = State()
    wait_sub_add = State()
    wait_sub_del = State()
    wait_sub_limit_user = State()
    wait_sub_limit_value = State()
    wait_flood_value = State()
    wait_channel_goal_edit = State()
    wait_premium_add = State()
    wait_premium_del = State()
    wait_premium_file = State()
    wait_support = State()


class SubAdminStates(StatesGroup):
    wait_file = State()
    wait_file_channels = State()  # legacy, больше не используется для новых загрузок
    add_channel = State()
    add_channel_resolve = State()
    add_channel_goal = State()
    add_channel_title = State()
    wait_channel_goal_edit = State()
    wait_premium_add = State()
    wait_premium_del = State()
    wait_premium_file = State()
    wait_support = State()


def chat_target(channel: str) -> int | str:
    if channel.lstrip("-").isdigit():
        return int(channel)
    return channel


def normalize_channel(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None

    # Если в строке есть и канал, и invite — берём первый токен как канал.
    if " " in value or "\n" in value:
        first = re.split(r"\s+", value, maxsplit=1)[0]
        return normalize_channel(first)

    lowered = value.lower()
    for prefix in ("https://t.me/", "http://t.me/", "https://telegram.me/", "t.me/"):
        if lowered.startswith(prefix):
            value = value[len(prefix):].split("?", 1)[0].strip("/")
            value = value.split("/", 1)[0]
            if not value or value.startswith("+") or value.lower().startswith("joinchat"):
                return None
            value = value if value.startswith("@") else f"@{value}"
            break

    if value.startswith("@"):
        name = value[1:]
        if USERNAME_RE.fullmatch(name):
            return f"@{name}"
        return None
    if CHANNEL_ID_RE.fullmatch(value):
        return str(int(value))
    if USERNAME_RE.fullmatch(value):
        return f"@{value}"
    return None


def split_channel_and_invite(raw: str) -> tuple[str | None, str | None]:
    """Разбор: '@channel' | '@channel https://t.me/+xxx' | 'https://t.me/+xxx' | '-100… +ссылка'."""
    text = (raw or "").strip()
    if not text:
        return None, None

    # Одна invite-ссылка без @.
    if len(re.split(r"\s+", text)) == 1:
        invite_only = normalize_invite_url(text)
        if invite_only:
            return None, invite_only
        return normalize_channel(text), None

    parts = re.split(r"\s+", text, maxsplit=1)
    first_invite = normalize_invite_url(parts[0])
    if first_invite:
        # https://t.me/+xxx @channel  или  +ссылка -100id
        return normalize_channel(parts[1]), first_invite

    channel = normalize_channel(parts[0])
    invite = normalize_invite_url(parts[1]) if len(parts) > 1 else None
    return channel, invite


def channel_from_forward(message: Message) -> str | None:
    """Достаём канал из пересланного поста (для приватных без @)."""
    chat = getattr(message, "forward_from_chat", None)
    if chat is not None and getattr(chat, "type", None) in {"channel", "supergroup"}:
        if getattr(chat, "username", None):
            return f"@{chat.username}"
        return str(chat.id)

    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        origin_chat = getattr(origin, "chat", None)
        if origin_chat is not None and getattr(origin_chat, "type", None) in {
            "channel",
            "supergroup",
        }:
            if getattr(origin_chat, "username", None):
                return f"@{origin_chat.username}"
            return str(origin_chat.id)
    return None


def _parse_button_links(raw: str) -> dict[str, str]:
    """Формат: @channel=https://t.me/+xxx,@other=https://t.me/+yyy"""
    result: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        left, right = part.split("=", 1)
        channel = normalize_channel(left.strip())
        invite = normalize_invite_url(right.strip())
        if channel and invite:
            result[channel.lower()] = invite
    return result


# Ссылки на кнопках (invite/трекинг). Проверка подписки идёт по @каналу.
# Invite заказчика для кнопки обязательного канала.
_CORRECT_AMSTER_INVITE = "https://t.me/+d3oWQQlocNMzM2Uy"
_DEFAULT_BUTTON_LINKS = f"{_AMSTER_CHANNEL_ID}={_CORRECT_AMSTER_INVITE}"
BUTTON_LINKS: dict[str, str] = _parse_button_links(
    os.getenv("CHANNEL_BUTTON_LINKS", _DEFAULT_BUTTON_LINKS)
)

# Опечатки / чужие invite (сравнение без учёта регистра).
_WRONG_INVITE_CODES = frozenset(
    code.lower()
    for code in (
        "9OI-NIb-CPozNDg6",
        "9OI-NIb-CpozNDg6",
        "9OI-Nlb-CPozNDg6",
        "9OI-Nlb-CpozNDg6",
        "6P6DJz-GP6dhYmMy",  # techno smart
        "6P6DjZ-GP6dhYmMy",
        "C1cA4N9MfrhmM2Zi",  # старый неверный канал
        "d3oWQOlocNMzM2Uy",  # O вместо Q
    )
)


def _invite_code(url: str) -> str | None:
    match = INVITE_RE.fullmatch((url or "").strip())
    return match.group(1) if match else None


def _is_wrong_invite(url: str) -> bool:
    code = _invite_code(url)
    if not code:
        return False
    lowered = code.lower()
    if lowered in _WRONG_INVITE_CODES:
        return True
    # На случай другой раскладки того же techno-smart хеша.
    if "6p6d" in lowered and "ymmy" in lowered:
        return True
    return False


# Жёстко: кнопка обязательного канала = invite заказчика.
for _k, _v in list(BUTTON_LINKS.items()):
    if _is_wrong_invite(_v):
        BUTTON_LINKS.pop(_k, None)
BUTTON_LINKS.pop("-1004381271887", None)  # старый неверный ID
BUTTON_LINKS[_AMSTER_CHANNEL_ID] = _CORRECT_AMSTER_INVITE
BUTTON_LINKS["@amstercheats"] = _CORRECT_AMSTER_INVITE


def member_status(member: object) -> str:
    status = getattr(member, "status", "")
    if hasattr(status, "value"):
        return str(status.value)
    return str(status)


class _AsyncCursor:
    """Обёртка sync-курсора Turso под await fetchone/fetchall."""

    def __init__(self, cursor: object) -> None:
        self._cursor = cursor

    async def fetchone(self):
        return await asyncio.to_thread(self._cursor.fetchone)

    async def fetchall(self):
        return await asyncio.to_thread(self._cursor.fetchall)


class _AsyncTursoConn:
    """Async-обёртка над turso_serverless (HTTP), API как у aiosqlite."""

    def __init__(self, conn: object) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: tuple | list = ()):
        cursor = await asyncio.to_thread(self._conn.execute, sql, params)
        return _AsyncCursor(cursor)

    async def commit(self) -> None:
        await asyncio.to_thread(self._conn.commit)

    async def close(self) -> None:
        close = getattr(self._conn, "close", None)
        if callable(close):
            await asyncio.to_thread(close)


def _open_turso_sync():
    if turso_serverless is None:
        raise RuntimeError("Установите turso_serverless: pip install turso_serverless")
    conn = turso_serverless.connect(
        TURSO_DATABASE_URL,
        auth_token=TURSO_AUTH_TOKEN,
    )
    # Row по имени колонки, как aiosqlite.Row
    try:
        conn.row_factory = turso_serverless.Row
    except Exception:
        pass
    return conn


async def db_conn():
    if USE_TURSO:
        conn = await asyncio.to_thread(_open_turso_sync)
        return _AsyncTursoConn(conn)
    db = await aiosqlite.connect(DB_PATH, timeout=30)
    db.row_factory = aiosqlite.Row
    return db


def _invite_meta_key(channel: str) -> str:
    return f"invite:{channel.lower()}"


async def init_db() -> None:
    db = await db_conn()
    try:
        if not USE_TURSO:
            await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY,
                channel_id TEXT,
                invite_url TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                file_id TEXT,
                file_hash TEXT UNIQUE,
                file_type TEXT,
                caption TEXT
            )
            """
        )
        await db.commit()
        _alter_errors: tuple = (sqlite3.OperationalError,)
        if turso_serverless is not None:
            _alter_errors = (sqlite3.OperationalError, turso_serverless.OperationalError)
        try:
            await db.execute("ALTER TABLE files ADD COLUMN caption TEXT")
            await db.commit()
        except _alter_errors:
            pass
        try:
            await db.execute("ALTER TABLE channels ADD COLUMN invite_url TEXT")
            await db.commit()
        except _alter_errors:
            pass
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_seen TEXT,
                last_seen TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS sub_admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                file_limit INTEGER NOT NULL DEFAULT 0,
                files_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS file_channels (
                file_hash TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                PRIMARY KEY (file_hash, channel_id)
            )
            """
        )
        await db.commit()
        try:
            await db.execute("ALTER TABLE files ADD COLUMN owner_id INTEGER")
            await db.commit()
        except _alter_errors:
            pass
        try:
            await db.execute(
                "ALTER TABLE files ADD COLUMN use_global_channels INTEGER NOT NULL DEFAULT 1"
            )
            await db.commit()
        except _alter_errors:
            pass
        for col_sql in (
            "ALTER TABLE files ADD COLUMN source_chat_id INTEGER",
            "ALTER TABLE files ADD COLUMN source_message_id INTEGER",
            "ALTER TABLE files ADD COLUMN caption_html TEXT",
            "ALTER TABLE channels ADD COLUMN subscriber_goal INTEGER",
            "ALTER TABLE channels ADD COLUMN joined_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE channels ADD COLUMN members_baseline INTEGER",
            "ALTER TABLE channels ADD COLUMN button_title TEXT",
            "ALTER TABLE channels ADD COLUMN is_paused INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE channels ADD COLUMN added_by INTEGER",
            "ALTER TABLE channels ADD COLUMN owner_id INTEGER",
            "ALTER TABLE file_channels ADD COLUMN subscriber_goal INTEGER",
            "ALTER TABLE file_channels ADD COLUMN joined_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE file_channels ADD COLUMN invite_url TEXT",
            "ALTER TABLE file_channels ADD COLUMN members_baseline INTEGER",
            "ALTER TABLE file_channels ADD COLUMN button_title TEXT",
            "ALTER TABLE file_channels ADD COLUMN is_paused INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE file_channels ADD COLUMN added_by INTEGER",
        ):
            try:
                await db.execute(col_sql)
                await db.commit()
            except _alter_errors:
                pass
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS file_downloads (
                file_hash TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                downloaded_at TEXT,
                PRIMARY KEY (file_hash, user_id)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_joins (
                channel_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                joined_at TEXT,
                PRIMARY KEY (channel_id, user_id)
            )
            """
        )
        await db.commit()
        for col_sql in (
            "ALTER TABLE channel_joins ADD COLUMN invite_url TEXT",
            "ALTER TABLE channel_joins ADD COLUMN join_source TEXT",
            "ALTER TABLE files ADD COLUMN is_premium INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await db.execute(col_sql)
                await db.commit()
            except _alter_errors:
                pass
        # У старой схемы ключ не учитывал invite: разные ссылки одного канала
        # могли перезаписывать вступление одного и того же пользователя.
        try:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS channel_joins_v2 ("
                "channel_id TEXT NOT NULL, user_id INTEGER NOT NULL, joined_at TEXT, "
                "invite_url TEXT, join_source TEXT, "
                "PRIMARY KEY (channel_id, user_id, invite_url))"
            )
            await db.execute(
                "INSERT OR IGNORE INTO channel_joins_v2 "
                "SELECT channel_id, user_id, joined_at, invite_url, join_source FROM channel_joins"
            )
            await db.execute("DROP TABLE channel_joins")
            await db.execute("ALTER TABLE channel_joins_v2 RENAME TO channel_joins")
            await db.commit()
        except _alter_errors:
            pass
        await db.execute(
            "CREATE TABLE IF NOT EXISTS premium_users ("
            "user_id INTEGER PRIMARY KEY, username TEXT, expires_at TEXT NOT NULL, added_by INTEGER)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS premium_files (file_id TEXT PRIMARY KEY)"
        )
        await db.commit()
        # Одноразовая очистка тестовых загрузок админов (wipe_files_v1).
        cursor = await db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("wipe_files_v1",),
        )
        wiped = await cursor.fetchone()
        if wiped is None:
            await db.execute("DELETE FROM files")
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                ("wipe_files_v1", "done"),
            )
            await db.commit()
            logger.info("Очищены старые записи files (wipe_files_v1)")
        # Удаляем старые обязательные и дубликаты текущих обязательных из таблицы.
        cursor = await db.execute("SELECT id, channel_id FROM channels")
        rows = await cursor.fetchall()
        for row in rows:
            channel_id = (row["channel_id"] or "").strip().lower()
            if channel_id in _REMOVED_CHANNELS or channel_id in MANDATORY_LOOKUP:
                await db.execute("DELETE FROM channels WHERE id = ?", (row["id"],))
        await db.commit()
        # Invite из env/дефолта — только если ещё не заданы в meta.
        for channel, invite in BUTTON_LINKS.items():
            key = _invite_meta_key(channel)
            cursor = await db.execute("SELECT value FROM meta WHERE key = ?", (key,))
            if await cursor.fetchone() is None:
                await db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    (key, invite),
                )
        await db.commit()
        # Одноразово поправить опечатку в invite @amstercheats (I→l).
        cursor = await db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("fix_amster_invite_v2",),
        )
        if await cursor.fetchone() is None:
            amster_key = _invite_meta_key("@amstercheats")
            cursor = await db.execute(
                "SELECT value FROM meta WHERE key = ?",
                (amster_key,),
            )
            row = await cursor.fetchone()
            current = (row["value"] if row else "") or ""
            match = INVITE_RE.fullmatch(current.strip()) if current else None
            code = match.group(1) if match else ""
            if not current or code in _WRONG_INVITE_CODES:
                await db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (amster_key, _CORRECT_AMSTER_INVITE),
                )
                logger.info("Исправлен invite @amstercheats → %s", _CORRECT_AMSTER_INVITE)
                BUTTON_LINKS["@amstercheats"] = _CORRECT_AMSTER_INVITE
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                ("fix_amster_invite_v2", "done"),
            )
            await db.commit()
        # Каждый старт: вычистить techno-smart и зафиксировать ссылку заказчика.
        await repair_channel_invites(db)
        # Разово: каналы из file_channels → общие каналы субадмина (owner_id).
        cursor = await db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("migrate_owner_channels_v1",),
        )
        if await cursor.fetchone() is None:
            cursor = await db.execute(
                """
                SELECT DISTINCT f.owner_id AS owner_id, fc.channel_id AS channel_id,
                       fc.invite_url AS invite_url, fc.subscriber_goal AS subscriber_goal,
                       fc.joined_count AS joined_count, fc.members_baseline AS members_baseline,
                       fc.button_title AS button_title, fc.is_paused AS is_paused
                FROM file_channels fc
                JOIN files f ON f.file_hash = fc.file_hash
                WHERE f.owner_id IS NOT NULL AND f.use_global_channels = 0
                """
            )
            migrated = 0
            for row in await cursor.fetchall():
                owner_id = int(row["owner_id"])
                channel_id = str(row["channel_id"])
                cur2 = await db.execute(
                    """
                    SELECT id FROM channels
                    WHERE lower(channel_id) = ? AND owner_id = ?
                    """,
                    (channel_id.lower(), owner_id),
                )
                if await cur2.fetchone() is not None:
                    continue
                await db.execute(
                    """
                    INSERT INTO channels (
                        channel_id, invite_url, subscriber_goal, joined_count,
                        members_baseline, button_title, is_paused, added_by, owner_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        channel_id,
                        _row_get(row, "invite_url"),
                        _row_get(row, "subscriber_goal"),
                        int(_row_get(row, "joined_count", 0) or 0),
                        _row_get(row, "members_baseline"),
                        _row_get(row, "button_title"),
                        int(_row_get(row, "is_paused", 0) or 0),
                        owner_id,
                        owner_id,
                    ),
                )
                migrated += 1
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                ("migrate_owner_channels_v1", "done"),
            )
            await db.commit()
            logger.info("migrate_owner_channels_v1: перенесено %s каналов субадминов", migrated)
    finally:
        await db.close()


async def refresh_goal_invites_unlimited(bot: Bot) -> int:
    """Пересоздаёт invite БЕЗ member_limit для доп. каналов (чинит сгоревшие ссылки)."""
    fixed = 0
    rows = await list_channels()
    for row in rows:
        channel_id = str(row["channel_id"])
        if channel_id.lower() in MANDATORY_LOOKUP:
            continue
        old = _row_get(row, "invite_url")
        created, err = await create_amster_invite(bot, channel_id)
        if created is None:
            logger.warning("Не пересоздал invite для %s: %s", channel_id, err)
            continue
        if old and str(old) != created:
            await revoke_channel_invite(bot, channel_id, str(old))
        await set_invite_url(channel_id, created)
        db = await db_conn()
        try:
            await db.execute(
                "UPDATE channels SET invite_url = ? WHERE lower(channel_id) = ?",
                (created, channel_id.lower()),
            )
            await db.execute(
                "UPDATE file_channels SET invite_url = ? WHERE lower(channel_id) = ?",
                (created, channel_id.lower()),
            )
            if _row_get(row, "members_baseline") is None:
                baseline = await get_chat_member_count_safe(bot, channel_id)
                if baseline is not None:
                    await db.execute(
                        "UPDATE channels SET members_baseline = ? WHERE lower(channel_id) = ?",
                        (baseline, channel_id.lower()),
                    )
                    await db.execute(
                        """
                        UPDATE file_channels SET members_baseline = ?
                        WHERE lower(channel_id) = ? AND members_baseline IS NULL
                        """,
                        (baseline, channel_id.lower()),
                    )
            await db.commit()
        finally:
            await db.close()
        fixed += 1
    return fixed


async def repair_channel_invites(db=None) -> str:
    """Удаляет чужие invite и ставит invite заказчика на обязательный канал (по ID)."""
    own_conn = db is None
    if own_conn:
        db = await db_conn()
    removed = 0
    try:
        cursor = await db.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'invite:%'"
        )
        for row in await cursor.fetchall():
            value = (row["value"] or "").strip()
            if _is_wrong_invite(value):
                await db.execute("DELETE FROM meta WHERE key = ?", (row["key"],))
                removed += 1
        cursor = await db.execute(
            "SELECT id, invite_url FROM channels WHERE invite_url IS NOT NULL"
        )
        for row in await cursor.fetchall():
            value = (row["invite_url"] or "").strip()
            if _is_wrong_invite(value):
                await db.execute(
                    "UPDATE channels SET invite_url = NULL WHERE id = ?",
                    (row["id"],),
                )
                removed += 1
        for channel_key in (_AMSTER_CHANNEL_ID, "@amstercheats"):
            amster_key = _invite_meta_key(channel_key)
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (amster_key, _CORRECT_AMSTER_INVITE),
            )
            BUTTON_LINKS[channel_key.lower() if channel_key.startswith("@") else channel_key] = (
                _CORRECT_AMSTER_INVITE
            )
        BUTTON_LINKS[_AMSTER_CHANNEL_ID] = _CORRECT_AMSTER_INVITE
        BUTTON_LINKS["@amstercheats"] = _CORRECT_AMSTER_INVITE
        for key, url in list(BUTTON_LINKS.items()):
            if _is_wrong_invite(url):
                BUTTON_LINKS.pop(key, None)
        BUTTON_LINKS[_AMSTER_CHANNEL_ID] = _CORRECT_AMSTER_INVITE
        await db.commit()
        logger.info(
            "repair invites: removed=%s channel=%s invite=%s",
            removed,
            _AMSTER_CHANNEL_ID,
            _CORRECT_AMSTER_INVITE,
        )
        return (
            f"Готово. Удалено битых ссылок: {removed}.\n"
            f"Обязательный канал: {_AMSTER_CHANNEL_ID}\n"
            f"Кнопка: {_CORRECT_AMSTER_INVITE}"
        )
    finally:
        if own_conn:
            await db.close()


async def get_invite_url(channel: str) -> str | None:
    key = (channel or "").strip().lower()
    if key in {_AMSTER_CHANNEL_ID.lower(), "@amstercheats"}:
        return _CORRECT_AMSTER_INVITE

    if key in BUTTON_LINKS:
        cached = BUTTON_LINKS[key]
        if cached and not _is_wrong_invite(cached):
            return cached
    else:
        cached = None
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT value FROM meta WHERE key = ?",
            (_invite_meta_key(channel),),
        )
        row = await cursor.fetchone()
        if row and row["value"]:
            value = str(row["value"])
            if not _is_wrong_invite(value):
                return value
        cursor = await db.execute(
            "SELECT invite_url FROM channels WHERE lower(channel_id) = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if row and row["invite_url"]:
            value = str(row["invite_url"])
            if not _is_wrong_invite(value):
                return value
    finally:
        await db.close()
    return cached if cached and not _is_wrong_invite(cached) else None


async def set_invite_url(channel: str, invite: str | None) -> tuple[bool, str]:
    channel_norm = normalize_channel(channel)
    if channel_norm is None:
        return False, "Отправьте юзернейм канала (с @) или числовой ID."
    invite_norm = normalize_invite_url(invite) if invite else None
    if invite and invite_norm is None:
        return False, "Нужна invite-ссылка вида https://t.me/+XXXX"

    key = channel_norm.lower()
    meta_key = _invite_meta_key(channel_norm)
    db = await db_conn()
    try:
        # Всегда в meta — чтобы кнопки работали и для каналов субадминов.
        if invite_norm:
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (meta_key, invite_norm),
            )
            BUTTON_LINKS[key] = invite_norm
        else:
            await db.execute("DELETE FROM meta WHERE key = ?", (meta_key,))
            BUTTON_LINKS.pop(key, None)

        cursor = await db.execute(
            "SELECT id FROM channels WHERE lower(channel_id) = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if row is not None:
            await db.execute(
                "UPDATE channels SET invite_url = ? WHERE id = ?",
                (invite_norm, row["id"]),
            )
        await db.commit()
    finally:
        await db.close()

    if invite_norm:
        return True, f"Для {channel_norm} кнопка: {invite_norm}"
    return True, f"Invite-ссылка для {channel_norm} снята."


async def required_channels(
    *,
    include_paused: bool = False,
    owner_id: int | None = None,
) -> list[str]:
    """Каналы для проверки. owner_id=None — пул главного админа; иначе каналы субадмина."""
    channels = list(MANDATORY_CHANNELS)
    seen = set(MANDATORY_LOOKUP)
    db = await db_conn()
    try:
        if owner_id is None:
            cursor = await db.execute(
                """
                SELECT channel_id, is_paused FROM channels
                WHERE owner_id IS NULL
                ORDER BY id
                """
            )
        else:
            cursor = await db.execute(
                """
                SELECT channel_id, is_paused FROM channels
                WHERE owner_id = ?
                ORDER BY id
                """,
                (owner_id,),
            )
        rows = await cursor.fetchall()
    finally:
        await db.close()
    for row in rows:
        channel_id = (row["channel_id"] or "").strip()
        key = channel_id.lower()
        paused = int(_row_get(row, "is_paused", 0) or 0)
        if not include_paused and paused:
            continue
        if channel_id and key not in seen and key not in _REMOVED_CHANNELS:
            seen.add(key)
            channels.append(channel_id)
    return channels


async def list_channels(owner_id: int | None = None) -> list[sqlite3.Row]:
    """owner_id=None — каналы главного админа; иначе общие каналы этого субадмина."""
    db = await db_conn()
    try:
        if owner_id is None:
            cursor = await db.execute(
                """
                SELECT id, channel_id, invite_url, subscriber_goal, joined_count,
                       members_baseline, button_title, is_paused, added_by, owner_id
                FROM channels
                WHERE owner_id IS NULL
                ORDER BY id
                """
            )
        else:
            cursor = await db.execute(
                """
                SELECT id, channel_id, invite_url, subscriber_goal, joined_count,
                       members_baseline, button_title, is_paused, added_by, owner_id
                FROM channels
                WHERE owner_id = ?
                ORDER BY id
                """,
                (owner_id,),
            )
        return await cursor.fetchall()
    finally:
        await db.close()


async def clear_channel_join_history(channel_id: str) -> None:
    """Сброс счётчика при повторном добавлении того же канала."""
    key = (channel_id or "").strip().lower()
    if not key:
        return
    db = await db_conn()
    try:
        await db.execute(
            "DELETE FROM channel_joins WHERE lower(channel_id) = ?",
            (key,),
        )
        await db.commit()
    finally:
        await db.close()


async def set_channel_paused(channel_pk: int, paused: bool) -> str | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT channel_id FROM channels WHERE id = ?",
            (channel_pk,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        await db.execute(
            "UPDATE channels SET is_paused = ? WHERE id = ?",
            (1 if paused else 0, channel_pk),
        )
        await db.commit()
        return str(row["channel_id"])
    finally:
        await db.close()


async def get_button_title(channel: str) -> str | None:
    key = (channel or "").strip().lower()
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT button_title FROM channels WHERE lower(channel_id) = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if row and _row_get(row, "button_title"):
            return str(row["button_title"]).strip() or None
        cursor = await db.execute(
            """
            SELECT button_title FROM file_channels
            WHERE lower(channel_id) = ? AND button_title IS NOT NULL
            LIMIT 1
            """,
            (key,),
        )
        row = await cursor.fetchone()
        if row and _row_get(row, "button_title"):
            return str(row["button_title"]).strip() or None
    finally:
        await db.close()
    return None


# --- Flood / anti-overload -------------------------------------------------
_FLOOD_DEFAULTS = {
    "flood_enabled": "1",
    "flood_user_max": "8",
    "flood_user_window": "10",
    "flood_user_ban": "60",
    "flood_global_max": "45",
    "flood_global_window": "10",
}
_user_hit_times: dict[int, deque[float]] = defaultdict(deque)
_user_blocked_until: dict[int, float] = {}
_global_hit_times: deque[float] = deque()


async def meta_get(key: str, default: str | None = None) -> str | None:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = await cursor.fetchone()
        if row is None:
            return default
        return str(row["value"])
    finally:
        await db.close()


async def meta_set(key: str, value: str) -> None:
    db = await db_conn()
    try:
        await db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await db.commit()
    finally:
        await db.close()


async def get_flood_settings() -> dict[str, int]:
    out: dict[str, int] = {}
    for key, default in _FLOOD_DEFAULTS.items():
        raw = await meta_get(key, default)
        try:
            out[key] = int(str(raw).strip())
        except (TypeError, ValueError):
            out[key] = int(default)
    return out


async def flood_guard(user_id: int, bot: Bot | None = None) -> str | None:
    """None = ок; иначе причина блокировки (запрос игнорируем)."""
    cfg = await get_flood_settings()
    if not cfg.get("flood_enabled", 1):
        return None
    now = monotonic()
    ban_until = _user_blocked_until.get(user_id, 0.0)
    if ban_until > now:
        return "flood_user"
    # global
    gwin = max(1, cfg["flood_global_window"])
    gmax = max(1, cfg["flood_global_max"])
    while _global_hit_times and now - _global_hit_times[0] > gwin:
        _global_hit_times.popleft()
    if len(_global_hit_times) >= gmax:
        return "flood_global"
    _global_hit_times.append(now)
    # per-user
    uwin = max(1, cfg["flood_user_window"])
    umax = max(1, cfg["flood_user_max"])
    uban = max(1, cfg["flood_user_ban"])
    hits = _user_hit_times[user_id]
    while hits and now - hits[0] > uwin:
        hits.popleft()
    hits.append(now)
    if len(hits) > umax:
        if bot is not None:
            try:
                await bot.send_message(
                    user_id,
                    "🚫 Вы были заблокированы за нарушение правил.",
                )
            except Exception:
                pass
        _user_blocked_until[user_id] = now + uban
        hits.clear()
        return "flood_user"
    return None


def _row_get(row: sqlite3.Row | dict, key: str, default=None):
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def format_goal_progress(joined: int | None, goal) -> str:
    joined_n = int(joined or 0)
    if goal is None:
        return f"{joined_n}/∞"
    try:
        goal_n = int(goal)
    except (TypeError, ValueError):
        return f"{joined_n}/∞"
    return f"{joined_n}/{goal_n}"


async def count_channel_joins(channel_id: str, invite_url: str | None = None) -> int:
    key = (channel_id or "").strip().lower()
    if not key:
        return 0
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS c FROM channel_joins WHERE lower(channel_id) = ? "
            "AND invite_url = ? AND join_source = 'invite'",
            (key, invite_url),
        )
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def record_channel_join(channel_id: str, user_id: int, invite_url: str | None) -> bool:
    """True если это новый подписчик в учёте бота."""
    key = (channel_id or "").strip()
    if not key or not invite_url:
        return False
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT 1 FROM channel_joins WHERE lower(channel_id) = ? AND user_id = ? "
            "AND invite_url = ? AND join_source = 'invite'",
            (key.lower(), user_id, invite_url),
        )
        if await cursor.fetchone() is not None:
            return False
        await db.execute(
            "INSERT OR REPLACE INTO channel_joins (channel_id, user_id, joined_at, invite_url, join_source) "
            "VALUES (?, ?, ?, ?, 'invite')",
            (key, user_id, now, invite_url),
        )
        cursor = await db.execute(
            "SELECT COUNT(*) AS c FROM channel_joins WHERE lower(channel_id) = ? AND invite_url = ? AND join_source = 'invite'",
            (key.lower(), invite_url),
        )
        joined = int((await cursor.fetchone())["c"])
        await db.execute(
            "UPDATE channels SET joined_count = ? WHERE lower(channel_id) = ? AND invite_url = ?",
            (joined, key.lower(), invite_url),
        )
        await db.execute(
            "UPDATE file_channels SET joined_count = ? WHERE lower(channel_id) = ? AND invite_url = ?",
            (joined, key.lower(), invite_url),
        )
        await db.commit()
        return True
    finally:
        await db.close()


async def record_file_download(file_hash: str, user_id: int) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db = await db_conn()
    try:
        await db.execute(
            """
            INSERT OR IGNORE INTO file_downloads (file_hash, user_id, downloaded_at)
            VALUES (?, ?, ?)
            """,
            (file_hash, user_id, now),
        )
        await db.commit()
    finally:
        await db.close()


async def count_file_downloads(file_hash: str) -> int:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS c FROM file_downloads WHERE file_hash = ?",
            (file_hash,),
        )
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def most_popular_file() -> tuple[str | None, int]:
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT file_hash, COUNT(*) AS c
            FROM file_downloads
            GROUP BY file_hash
            ORDER BY c DESC
            LIMIT 1
            """
        )
        row = await cursor.fetchone()
        if not row:
            return None, 0
        return str(row["file_hash"]), int(row["c"])
    finally:
        await db.close()


async def list_sub_admins() -> list[sqlite3.Row]:
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT user_id, username, file_limit, files_count
            FROM sub_admins
            ORDER BY user_id
            """
        )
        return await cursor.fetchall()
    finally:
        await db.close()


async def bot_can_invite(bot: Bot, channel: str) -> tuple[bool, str]:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=chat_target(channel), user_id=me.id)
    except Exception as exc:
        return False, f"Бот не видит канал {channel}: {exc}"
    status = member_status(member)
    if status == "creator":
        return True, "ok"
    if status != "administrator":
        return False, f"Бот не администратор канала {channel}."
    can_invite = bool(getattr(member, "can_invite_users", False))
    if not can_invite:
        return (
            False,
            f"Нужны права «пригласительные ссылки» для бота в канале {channel}.",
        )
    return True, "ok"


async def create_amster_invite(bot: Bot, channel: str) -> tuple[str | None, str]:
    """Создаёт invite без member_limit — лимит задания считает бот, а не Telegram-ссылка."""
    ok, reason = await bot_can_invite(bot, channel)
    if not ok:
        return None, reason
    try:
        # Важно: member_limit НЕ задаём. Иначе ссылка «сгорает» раньше цели задания.
        # Нельзя потом edit_chat_invite_link только ради счётчика — Telegram портит лимит.
        created = await bot.create_chat_invite_link(
            chat_id=chat_target(channel),
            name="amster bot",
            creates_join_request=False,
        )
    except Exception as exc:
        return None, f"Не удалось создать invite в {channel}: {exc}"
    url = normalize_invite_url(created.invite_link) or created.invite_link
    return url, "ok"


async def get_chat_member_count_safe(bot: Bot, channel: str) -> int | None:
    try:
        return int(await bot.get_chat_member_count(chat_id=chat_target(channel)))
    except Exception as exc:
        logger.warning("get_chat_member_count %s: %s", channel, exc)
        return None


async def clear_channel_invite_storage(channel_id: str) -> None:
    key = (channel_id or "").strip().lower()
    if not key:
        return
    BUTTON_LINKS.pop(key, None)
    meta_key = _invite_meta_key(channel_id)
    db = await db_conn()
    try:
        await db.execute("DELETE FROM meta WHERE key = ?", (meta_key,))
        await db.commit()
    finally:
        await db.close()


async def revoke_channel_invite(bot: Bot | None, channel_id: str, invite_url: str | None) -> None:
    if bot is None or not invite_url:
        return
    try:
        await bot.revoke_chat_invite_link(
            chat_id=chat_target(channel_id),
            invite_link=invite_url,
        )
    except Exception as exc:
        logger.warning("revoke invite %s: %s", channel_id, exc)


async def purge_channel_everywhere(
    bot: Bot | None,
    channel_id: str,
    *,
    invite_url: str | None = None,
    notify_joined: int | None = None,
    notify_goal: int | None = None,
    channel_pk: int | None = None,
) -> None:
    """Убрать одну запись канала (по pk или channel_id), meta и отозвать invite."""
    invite = invite_url
    added_by = None
    button_title = None
    if invite is None:
        invite = await get_invite_url(channel_id)
    db = await db_conn()
    try:
        if channel_pk is not None:
            cursor = await db.execute(
                """
                SELECT invite_url, added_by, button_title, joined_count, subscriber_goal
                FROM channels WHERE id = ?
                """,
                (channel_pk,),
            )
        else:
            cursor = await db.execute(
                """
                SELECT invite_url, added_by, button_title, joined_count, subscriber_goal
                FROM channels WHERE lower(channel_id) = ?
                """,
                (channel_id.lower(),),
            )
        row = await cursor.fetchone()
        if row is not None:
            if invite is None:
                invite = _row_get(row, "invite_url")
            added_by = _row_get(row, "added_by")
            button_title = _row_get(row, "button_title")
            if notify_joined is None:
                notify_joined = _row_get(row, "joined_count")
            if notify_goal is None:
                notify_goal = _row_get(row, "subscriber_goal")
        if channel_pk is not None:
            await db.execute("DELETE FROM channels WHERE id = ?", (channel_pk,))
        else:
            await db.execute(
                "DELETE FROM channels WHERE lower(channel_id) = ?",
                (channel_id.lower(),),
            )
        await db.execute(
            "DELETE FROM file_channels WHERE lower(channel_id) = ? AND invite_url = ?",
            (channel_id.lower(), invite),
        )
        await db.execute(
            "DELETE FROM channel_joins WHERE lower(channel_id) = ? AND invite_url = ?",
            (channel_id.lower(), invite),
        )
        await db.commit()
    finally:
        await db.close()
    await revoke_channel_invite(bot, channel_id, str(invite) if invite else None)
    await clear_channel_invite_storage(channel_id)
    if bot is not None and notify_goal is not None:
        await notify_channel_completed(
            bot,
            channel_id=channel_id,
            invite=str(invite) if invite else None,
            title=str(button_title) if button_title else None,
            joined=int(notify_joined or notify_goal or 0),
            goal=int(notify_goal),
            added_by=int(added_by) if added_by else None,
        )


async def notify_channel_completed(
    bot: Bot,
    *,
    channel_id: str,
    invite: str | None,
    title: str | None,
    joined: int,
    goal: int,
    added_by: int | None,
) -> None:
    name = title or channel_id
    link = invite or channel_id
    text = (
        f"✅ Задание выполнено.\n"
        f"Канал «{name}» ({link}) достиг {joined}/{goal} подписчиков "
        f"и удалён из списка."
    )
    # Только тому, кто добавил задание (канал), не всем админам.
    if not added_by:
        logger.info("notify complete: нет added_by для %s — пропуск", channel_id)
        return
    uid = int(added_by)
    try:
        await bot.send_message(uid, text, link_preview_options=NO_LINK)
    except Exception as exc:
        logger.warning("notify complete → %s: %s", uid, exc)


async def refresh_channel_joined(
    bot: Bot | None,
    channel_id: str,
    invite_url: str | None = None,
    members_baseline: int | None = None,
) -> int:
    """Считает только участников, зафиксированных по invite этой записи."""
    if invite_url is None:
        db = await db_conn()
        try:
            cursor = await db.execute(
                "SELECT invite_url FROM channels WHERE lower(channel_id) = ? LIMIT 1",
                (channel_id.lower(),),
            )
            row = await cursor.fetchone()
            invite_url = _row_get(row, "invite_url") if row else None
            if invite_url is None:
                cursor = await db.execute(
                    "SELECT invite_url FROM file_channels WHERE lower(channel_id) = ? LIMIT 1",
                    (channel_id.lower(),),
                )
                row = await cursor.fetchone()
                invite_url = _row_get(row, "invite_url") if row else None
        finally:
            await db.close()
    joined = await count_channel_joins(channel_id, invite_url) if invite_url else 0
    db = await db_conn()
    try:
        await db.execute(
            "UPDATE channels SET joined_count = ? WHERE lower(channel_id) = ? AND invite_url = ?",
            (joined, channel_id.lower(), invite_url),
        )
        await db.execute(
            "UPDATE file_channels SET joined_count = ? WHERE lower(channel_id) = ? AND invite_url = ?",
            (joined, channel_id.lower(), invite_url),
        )
        await db.commit()
    finally:
        await db.close()
    return joined


async def list_all_channels() -> list[sqlite3.Row]:
    """Все управляемые каналы (админ + субадмины) для prune."""
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT id, channel_id, invite_url, subscriber_goal, joined_count,
                   members_baseline, button_title, is_paused, added_by, owner_id
            FROM channels ORDER BY id
            """
        )
        return await cursor.fetchall()
    finally:
        await db.close()


async def update_channel_goal(channel_pk: int, goal: int | None) -> sqlite3.Row | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT * FROM channels WHERE id = ?",
            (channel_pk,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        await db.execute(
            "UPDATE channels SET subscriber_goal = ? WHERE id = ?",
            (goal, channel_pk),
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM channels WHERE id = ?", (channel_pk,))
        return await cursor.fetchone()
    finally:
        await db.close()


async def prune_completed_global_channels(bot: Bot | None = None) -> list[str]:
    """Удаляет доп. каналы с выполненным заданием: из проверки, file_channels и revoke invite."""
    removed: list[str] = []
    rows = await list_all_channels()
    for row in rows:
        channel_id = str(row["channel_id"])
        if channel_id.lower() in MANDATORY_LOOKUP:
            continue
        goal = _row_get(row, "subscriber_goal")
        if goal is None:
            continue
        try:
            goal_n = int(goal)
        except (TypeError, ValueError):
            continue
        invite = _row_get(row, "invite_url")
        baseline = _row_get(row, "members_baseline")
        joined = await refresh_channel_joined(
            bot,
            channel_id,
            str(invite) if invite else None,
            int(baseline) if baseline is not None else None,
        )
        if joined >= goal_n:
            await purge_channel_everywhere(
                bot,
                channel_id,
                invite_url=str(invite) if invite else None,
                notify_joined=joined,
                notify_goal=goal_n,
                channel_pk=int(row["id"]),
            )
            removed.append(channel_id)
            logger.info(
                "Канал %s выполнен (%s/%s) — убран из проверки и отозван invite",
                channel_id,
                joined,
                goal_n,
            )
    return removed


async def prune_completed_file_channels(bot: Bot | None, file_hash: str | None = None) -> list[str]:
    removed: list[str] = []
    db = await db_conn()
    try:
        if file_hash:
            cursor = await db.execute(
                """
                SELECT file_hash, channel_id, subscriber_goal, joined_count,
                       invite_url, members_baseline, button_title, added_by
                FROM file_channels WHERE file_hash = ?
                """,
                (file_hash,),
            )
        else:
            cursor = await db.execute(
                """
                SELECT file_hash, channel_id, subscriber_goal, joined_count,
                       invite_url, members_baseline, button_title, added_by
                FROM file_channels
                """
            )
        rows = await cursor.fetchall()
    finally:
        await db.close()

    for row in rows:
        goal = _row_get(row, "subscriber_goal")
        if goal is None:
            continue
        try:
            goal_n = int(goal)
        except (TypeError, ValueError):
            continue
        channel_id = str(row["channel_id"])
        invite = _row_get(row, "invite_url")
        baseline = _row_get(row, "members_baseline")
        joined = await refresh_channel_joined(
            bot,
            channel_id,
            str(invite) if invite else None,
            int(baseline) if baseline is not None else None,
        )
        if joined >= goal_n:
            added_by = _row_get(row, "added_by")
            button_title = _row_get(row, "button_title")
            db = await db_conn()
            try:
                await db.execute(
                    "DELETE FROM file_channels WHERE file_hash = ? AND lower(channel_id) = ?",
                    (row["file_hash"], channel_id.lower()),
                )
                await db.commit()
                cursor = await db.execute(
                    "SELECT 1 FROM file_channels WHERE lower(channel_id) = ? LIMIT 1",
                    (channel_id.lower(),),
                )
                still_used = await cursor.fetchone() is not None
                cursor = await db.execute(
                    "SELECT 1 FROM channels WHERE lower(channel_id) = ? LIMIT 1",
                    (channel_id.lower(),),
                )
                still_global = await cursor.fetchone() is not None
            finally:
                await db.close()
            if not still_used and not still_global:
                await revoke_channel_invite(
                    bot, channel_id, str(invite) if invite else None
                )
                await clear_channel_invite_storage(channel_id)
                await clear_channel_join_history(channel_id)
            if bot is not None:
                await notify_channel_completed(
                    bot,
                    channel_id=channel_id,
                    invite=str(invite) if invite else None,
                    title=str(button_title) if button_title else None,
                    joined=joined,
                    goal=goal_n,
                    added_by=int(added_by) if added_by else None,
                )
            removed.append(channel_id)
            logger.info(
                "file_channels %s / %s выполнен (%s/%s)",
                row["file_hash"],
                channel_id,
                joined,
                goal_n,
            )
    return removed


async def get_owner_previous_channels(owner_id: int) -> list[dict]:
    """Каналы последнего файла субадмина (для автоподстановки)."""
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT file_hash FROM files
            WHERE owner_id = ? AND use_global_channels = 0
            ORDER BY id DESC LIMIT 1
            """,
            (owner_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return []
        file_hash = str(row["file_hash"])
        cursor = await db.execute(
            """
            SELECT channel_id, invite_url, subscriber_goal, joined_count, members_baseline
            FROM file_channels WHERE file_hash = ? ORDER BY channel_id
            """,
            (file_hash,),
        )
        rows = await cursor.fetchall()
        result = []
        for item in rows:
            result.append(
                {
                    "channel_id": str(item["channel_id"]),
                    "invite_url": _row_get(item, "invite_url"),
                    "subscriber_goal": _row_get(item, "subscriber_goal"),
                    "joined_count": int(_row_get(item, "joined_count", 0) or 0),
                    "members_baseline": _row_get(item, "members_baseline"),
                }
            )
        return result
    finally:
        await db.close()


async def try_resolve_channel(bot: Bot, channel: str | None, invite: str | None) -> str | None:
    """Пытаемся получить @username или numeric id для проверки подписки."""
    if channel:
        return channel
    if not invite:
        return None
    for candidate in (invite, invite.removeprefix("https://"), invite.removeprefix("http://")):
        try:
            chat = await bot.get_chat(candidate)
        except Exception:
            continue
        if getattr(chat, "username", None):
            return f"@{chat.username}"
        chat_id = getattr(chat, "id", None)
        if chat_id is not None:
            return str(chat_id)
    return None


async def insert_channel(
    channel: str,
    invite: str | None,
    bot: Bot | None = None,
    subscriber_goal: int | None = None,
    *,
    create_bot_invite: bool = True,
    button_title: str | None = None,
    added_by: int | None = None,
    owner_id: int | None = None,
) -> tuple[bool, str]:
    # Повторное добавление в том же пуле: чистим joins и старую строку пула.
    await clear_channel_join_history(channel)
    db = await db_conn()
    try:
        if owner_id is None:
            await db.execute(
                "DELETE FROM channels WHERE lower(channel_id) = ? AND owner_id IS NULL",
                (channel.lower(),),
            )
        else:
            await db.execute(
                "DELETE FROM channels WHERE lower(channel_id) = ? AND owner_id = ?",
                (channel.lower(), owner_id),
            )
        await db.commit()
    finally:
        await db.close()

    current = await required_channels(include_paused=True, owner_id=owner_id)
    if any(channel.lower() == item.lower() for item in current):
        if invite:
            ok, text = await set_invite_url(channel, invite)
            return ok, ("Канал уже есть. " + text) if ok else text
        return False, "Этот канал уже есть в списке проверки."

    invite_url = invite
    if create_bot_invite and bot is not None:
        created, err = await create_amster_invite(bot, channel)
        if created is None:
            return False, err
        invite_url = created

    baseline = None
    if bot is not None:
        baseline = await get_chat_member_count_safe(bot, channel)

    title = (button_title or "").strip() or None
    db = await db_conn()
    try:
        await db.execute(
            """
            INSERT INTO channels (
                channel_id, invite_url, subscriber_goal, joined_count,
                members_baseline, button_title, is_paused, added_by, owner_id
            )
            VALUES (?, ?, ?, 0, ?, ?, 0, ?, ?)
            """,
            (channel, invite_url, subscriber_goal, baseline, title, added_by, owner_id),
        )
        await db.commit()
    finally:
        await db.close()

    if invite_url:
        await set_invite_url(channel, invite_url)

    goal_text = "без лимита" if subscriber_goal is None else str(subscriber_goal)
    text = f"Канал {channel} добавлен.\nЦель подписок: {goal_text}"
    if title:
        text += f"\nНазвание кнопки: {title}"
    if invite_url:
        text += f"\nКнопка (amster bot): {invite_url}"
    probe_user = next(iter(ADMIN_IDS), 0)
    if bot is not None and probe_user and await is_subscribed(bot, probe_user, channel) is None:
        text += (
            "\nПредупреждение: бот не может проверить этот канал. "
            "Добавьте бота администратором канала."
        )
    return True, text


async def add_channel(raw: str, bot: Bot | None = None) -> tuple[bool, str, str | None]:
    """
    Возвращает (ok, text, pending_invite).
    pending_invite != None — нужна вторая шага (forward/ID), канал ещё не записан.
    """
    channel, invite = split_channel_and_invite(raw)
    if channel is None and invite is None:
        return (
            False,
            "Форматы:\n"
            "• @channel\n"
            "• @channel https://t.me/+XXXX\n"
            "• https://t.me/+XXXX  (только invite)\n"
            "• -100… https://t.me/+XXXX",
            None,
        )
    if channel is None and invite is not None:
        if bot is None:
            return (
                False,
                "Для invite без @ нужен бот: перешлите пост из канала или укажите ID.",
                invite,
            )
        resolved = await try_resolve_channel(bot, None, invite)
        if resolved is None:
            return (
                False,
                "Ссылка принята. Бот должен быть админом канала.\n"
                "Перешлите сюда любой пост из этого канала\n"
                "или отправьте числовой ID (-100…).\n"
                "Отмена — /cancel",
                invite,
            )
        channel = resolved

    assert channel is not None
    ok, text = await insert_channel(channel, invite, bot)
    return ok, text, None


async def delete_channel_by_ref(raw: str, bot: Bot | None = None) -> tuple[bool, str]:
    channel = normalize_channel(raw)
    if channel is None:
        return False, "Отправьте юзернейм канала (с @) или числовой ID."
    if channel.lower() in MANDATORY_LOOKUP:
        return False, "Обязательный канал удалить нельзя."

    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT id, channel_id, invite_url FROM channels WHERE lower(channel_id) = ?",
            (channel.lower(),),
        )
        row = await cursor.fetchone()
        if row is None:
            return False, "Канал не найден."
        invite = _row_get(row, "invite_url")
    finally:
        await db.close()
    await purge_channel_everywhere(
        bot, channel, invite_url=str(invite) if invite else None
    )
    return True, f"Канал {channel} удалён."


async def delete_channel_by_id(channel_pk: int, bot: Bot | None = None) -> str | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT channel_id, invite_url FROM channels WHERE id = ?",
            (channel_pk,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        channel_id = str(row["channel_id"])
        invite = _row_get(row, "invite_url")
    finally:
        await db.close()
    await purge_channel_everywhere(
        bot, channel_id, invite_url=str(invite) if invite else None
    )
    return channel_id

async def save_content(
    file_type: str,
    *,
    file_id: str | None = None,
    caption: str | None = None,
    caption_html: str | None = None,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
    owner_id: int | None = None,
    use_global_channels: bool = True,
    extra_channels: list[str] | None = None,
    extra_channel_meta: list[dict] | None = None,
) -> str:
    caption_value = (caption or "").strip() or None
    caption_html_value = (caption_html or "").strip() or None
    file_value = (file_id or "").strip() or None
    if file_type == "text":
        if not caption_value and not caption_html_value:
            raise ValueError("Пустой текст")
        file_value = None
    elif not file_value:
        raise ValueError("Нет file_id")

    saved_hash: str | None = None
    saved_metas: list[dict] = []
    db = await db_conn()
    try:
        for _ in range(8):
            file_hash = secrets.token_urlsafe(6)
            try:
                await db.execute(
                    """
                    INSERT INTO files (
                        file_id, file_hash, file_type, caption, caption_html,
                        source_chat_id, source_message_id,
                        owner_id, use_global_channels
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        file_value,
                        file_hash,
                        file_type,
                        caption_value,
                        caption_html_value,
                        source_chat_id,
                        source_message_id,
                        owner_id,
                        1 if use_global_channels else 0,
                    ),
                )
                metas: list[dict] = list(extra_channel_meta or [])
                if not metas and extra_channels:
                    metas = [{"channel_id": ch} for ch in extra_channels]
                for meta in metas:
                    channel = str(meta.get("channel_id") or "").strip()
                    if not channel:
                        continue
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO file_channels (
                            file_hash, channel_id, invite_url, subscriber_goal,
                            joined_count, members_baseline, button_title,
                            is_paused, added_by
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            file_hash,
                            channel,
                            meta.get("invite_url"),
                            meta.get("subscriber_goal"),
                            int(meta.get("joined_count") or 0),
                            meta.get("members_baseline"),
                            meta.get("button_title"),
                            int(meta.get("is_paused") or 0),
                            meta.get("added_by"),
                        ),
                    )
                await db.commit()
                saved_hash = file_hash
                saved_metas = metas
                break
            except sqlite3.IntegrityError:
                continue
            except Exception as exc:
                if turso_serverless is not None and isinstance(
                    exc, turso_serverless.IntegrityError
                ):
                    continue
                raise
    finally:
        await db.close()
    if not saved_hash:
        raise RuntimeError("Не удалось создать уникальный хэш")
    for meta in saved_metas:
        invite = meta.get("invite_url")
        channel = str(meta.get("channel_id") or "").strip()
        if channel and invite:
            await set_invite_url(channel, str(invite))
    return saved_hash


async def get_file(file_hash: str) -> sqlite3.Row | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT file_id, file_type, caption, caption_html,
                   source_chat_id, source_message_id,
                   owner_id, use_global_channels, is_premium
            FROM files WHERE file_hash = ?
            """,
            (file_hash,),
        )
        return await cursor.fetchone()
    finally:
        await db.close()


async def get_file_channels(file_hash: str, *, include_paused: bool = False) -> list[str]:
    db = await db_conn()
    try:
        cursor = await db.execute(
            """
            SELECT channel_id, is_paused FROM file_channels
            WHERE file_hash = ? ORDER BY channel_id
            """,
            (file_hash,),
        )
        rows = await cursor.fetchall()
        out: list[str] = []
        for row in rows:
            if not include_paused and int(_row_get(row, "is_paused", 0) or 0):
                continue
            cid = (row["channel_id"] or "").strip()
            if cid:
                out.append(cid)
        return out
    finally:
        await db.close()


async def channels_for_file(file_hash: str) -> list[str]:
    """Обязательные + пул админа ИЛИ общие каналы субадмина-автора файла."""
    row = await get_file(file_hash)
    if row is None:
        return await required_channels()
    try:
        use_global = int(row["use_global_channels"] if row["use_global_channels"] is not None else 1)
    except (KeyError, IndexError, TypeError, ValueError):
        use_global = 1

    channels = list(MANDATORY_CHANNELS)
    seen = set(MANDATORY_LOOKUP)
    if use_global:
        extra = await required_channels()
    else:
        owner_id = _row_get(row, "owner_id")
        if owner_id is not None:
            extra = await required_channels(owner_id=int(owner_id))
        else:
            # старые файлы без owner — fallback на file_channels
            extra = [
                c
                for c in await get_file_channels(file_hash)
                if c.lower() not in MANDATORY_LOOKUP
            ]
            # get_file_channels already without mandatory
            channels = list(MANDATORY_CHANNELS)
            seen = set(MANDATORY_LOOKUP)
            for channel in extra:
                key = channel.lower()
                if channel and key not in seen:
                    seen.add(key)
                    channels.append(channel)
            return channels
    for channel in extra:
        key = channel.lower()
        if key not in seen:
            seen.add(key)
            channels.append(channel)
    return channels


async def is_sub_admin(user_id: int) -> bool:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM sub_admins WHERE user_id = ?",
            (user_id,),
        )
        return await cursor.fetchone() is not None
    finally:
        await db.close()


async def get_sub_admin(user_id: int) -> sqlite3.Row | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id, username, file_limit, files_count FROM sub_admins WHERE user_id = ?",
            (user_id,),
        )
        return await cursor.fetchone()
    finally:
        await db.close()


async def find_user_id_by_username(username: str) -> int | None:
    name = username.lstrip("@").strip().lower()
    if not name:
        return None
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM users WHERE lower(username) = ?",
            (name,),
        )
        row = await cursor.fetchone()
        if row:
            return int(row["user_id"])
        cursor = await db.execute(
            "SELECT user_id FROM sub_admins WHERE lower(username) = ?",
            (name,),
        )
        row = await cursor.fetchone()
        if row:
            return int(row["user_id"])
    finally:
        await db.close()
    return None


async def resolve_user_ref(message: Message, raw: str) -> tuple[int | None, str]:
    """@username / id / reply → user_id. Юзер должен хотя бы раз написать боту."""
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        return u.id, (u.username or str(u.id))

    text = (raw or "").strip()
    if not text:
        return None, "Укажите @username, числовой ID или ответьте реплаем на сообщение пользователя."

    if text.lstrip("-").isdigit():
        return int(text), text

    if text.startswith("@") or USERNAME_RE.fullmatch(text):
        uid = await find_user_id_by_username(text)
        if uid is None:
            return (
                None,
                f"Не знаю {text}: пусть человек сначала нажмёт /start у бота, "
                "либо укажите числовой ID / сделайте реплай.",
            )
        return uid, text if text.startswith("@") else f"@{text}"

    return None, "Формат: @username или числовой ID (или реплай)."


async def upsert_sub_admin(user_id: int, username: str | None = None) -> None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM sub_admins WHERE user_id = ?",
            (user_id,),
        )
        if await cursor.fetchone() is None:
            await db.execute(
                """
                INSERT INTO sub_admins (user_id, username, file_limit, files_count)
                VALUES (?, ?, 0, 0)
                """,
                (user_id, username),
            )
        elif username:
            await db.execute(
                "UPDATE sub_admins SET username = ? WHERE user_id = ?",
                (username, user_id),
            )
        await db.commit()
    finally:
        await db.close()


async def delete_sub_admin(user_id: int) -> bool:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM sub_admins WHERE user_id = ?",
            (user_id,),
        )
        if await cursor.fetchone() is None:
            return False
        await db.execute("DELETE FROM sub_admins WHERE user_id = ?", (user_id,))
        await db.commit()
        return True
    finally:
        await db.close()


async def set_sub_admin_limit(user_id: int, limit: int) -> bool:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM sub_admins WHERE user_id = ?",
            (user_id,),
        )
        if await cursor.fetchone() is None:
            return False
        await db.execute(
            "UPDATE sub_admins SET file_limit = ? WHERE user_id = ?",
            (limit, user_id),
        )
        await db.commit()
        return True
    finally:
        await db.close()


async def bump_sub_admin_files(user_id: int) -> None:
    db = await db_conn()
    try:
        await db.execute(
            "UPDATE sub_admins SET files_count = files_count + 1 WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()
    finally:
        await db.close()


async def bot_is_channel_admin(bot: Bot, channel: str) -> bool:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=chat_target(channel), user_id=me.id)
    except Exception as exc:
        logger.warning("Бот не видит канал %s (%s).", channel, exc)
        return False
    return member_status(member) in {"administrator", "creator"}


def parse_channels_list(
    raw: str,
) -> tuple[list[str], dict[str, str], str | None]:
    """Список каналов для субадмина.

    Поддержка:
    • @channel
    • https://t.me/channel  /  t.me/channel
    • @channel https://t.me/+XXXX  (проверка по @, кнопка по invite)
    • -100… https://t.me/+XXXX
    """
    text = (raw or "").strip()
    if not text:
        return [], {}, "Пришлите список каналов через пробел."

    tokens = re.split(r"\s+", text)
    channels: list[str] = []
    invites: dict[str, str] = {}
    seen: set[str] = set()
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if normalize_invite_url(token):
            return (
                [],
                {},
                "Одна invite-ссылка без канала не подходит.\n"
                "Пишите так:\n"
                "@channel\n"
                "или @channel https://t.me/+XXXX\n"
                "или https://t.me/channelname",
            )
        channel = normalize_channel(token)
        if channel is None:
            return [], {}, f"Не понял канал: {token}"

        invite: str | None = None
        if i + 1 < len(tokens):
            maybe_invite = normalize_invite_url(tokens[i + 1])
            if maybe_invite:
                invite = maybe_invite
                i += 1

        key = channel.lower()
        if key not in seen:
            seen.add(key)
            channels.append(channel)
        if invite:
            invites[key] = invite
        i += 1

    if not channels:
        return [], {}, "Нужен хотя бы один канал (@username, t.me/name или ID)."
    return channels, invites, None


async def touch_user(user: User | None) -> None:
    """Запоминаем пользователя для /info и рассылки /ad (хранится в Turso)."""
    if user is None:
        return
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    username = (user.username or "").strip() or None
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (user.id,),
        )
        exists = await cursor.fetchone()
        if exists is None:
            await db.execute(
                """
                INSERT INTO users (user_id, username, first_seen, last_seen)
                VALUES (?, ?, ?, ?)
                """,
                (user.id, username, now, now),
            )
        else:
            await db.execute(
                """
                UPDATE users SET username = ?, last_seen = ? WHERE user_id = ?
                """,
                (username, now, user.id),
            )
        await db.commit()
    finally:
        await db.close()


async def count_files() -> int:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT COUNT(*) AS c FROM files")
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def count_users() -> int:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT COUNT(*) AS c FROM users")
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def list_user_ids() -> list[int]:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT user_id FROM users ORDER BY user_id")
        rows = await cursor.fetchall()
        return [int(row["user_id"]) for row in rows]
    finally:
        await db.close()


async def delete_user(user_id: int) -> None:
    db = await db_conn()
    try:
        await db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        await db.commit()
    finally:
        await db.close()


async def count_users_today() -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    cutoff_s = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT COUNT(*) AS c FROM users WHERE first_seen >= ?",
            (cutoff_s,),
        )
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def purge_expired_premium() -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db = await db_conn()
    try:
        await db.execute("DELETE FROM premium_users WHERE expires_at <= ?", (now,))
        await db.commit()
    finally:
        await db.close()


async def is_premium_user(user_id: int) -> bool:
    await purge_expired_premium()
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT 1 FROM premium_users WHERE user_id = ? AND expires_at > ?",
            (user_id, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        return await cursor.fetchone() is not None
    finally:
        await db.close()


async def is_premium_file(file_hash: str) -> bool:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT is_premium FROM files WHERE file_hash = ?", (file_hash,)
        )
        row = await cursor.fetchone()
        return bool(row and int(_row_get(row, "is_premium", 0) or 0))
    finally:
        await db.close()


async def premium_users_list() -> list[sqlite3.Row]:
    await purge_expired_premium()
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT user_id, username, expires_at FROM premium_users ORDER BY expires_at"
        )
        return await cursor.fetchall()
    finally:
        await db.close()


async def set_premium_user(user_id: int, username: str | None, added_by: int) -> None:
    expires = datetime.now(timezone.utc) + timedelta(days=30)
    db = await db_conn()
    try:
        await db.execute(
            "INSERT INTO premium_users (user_id, username, expires_at, added_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, expires_at=excluded.expires_at, added_by=excluded.added_by",
            (user_id, username, expires.strftime("%Y-%m-%dT%H:%M:%SZ"), added_by),
        )
        await db.commit()
    finally:
        await db.close()


async def remove_premium_user(user_id: int) -> bool:
    db = await db_conn()
    try:
        cursor = await db.execute("DELETE FROM premium_users WHERE user_id = ?", (user_id,))
        await db.commit()
        return bool(cursor.rowcount)
    finally:
        await db.close()


async def toggle_premium_file(file_hash: str) -> bool | None:
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT file_hash FROM files WHERE file_hash = ? OR file_id = ? LIMIT 1",
            (file_hash, file_hash),
        )
        file_row = await cursor.fetchone()
        if file_row is None:
            return None
        file_hash = str(file_row["file_hash"])
        cursor = await db.execute("SELECT 1 FROM premium_files WHERE file_id = ?", (file_hash,))
        if await cursor.fetchone() is None:
            await db.execute("INSERT INTO premium_files (file_id) VALUES (?)", (file_hash,))
            await db.execute("UPDATE files SET is_premium = 1 WHERE file_hash = ?", (file_hash,))
            value = True
        else:
            await db.execute("DELETE FROM premium_files WHERE file_id = ?", (file_hash,))
            await db.execute("UPDATE files SET is_premium = 0 WHERE file_hash = ?", (file_hash,))
            value = False
        await db.commit()
        return value
    finally:
        await db.close()


async def support_username(user_id: int | None = None) -> str:
    if user_id is not None:
        local = await meta_get(f"support_username:{user_id}")
        if local:
            return local
    return (await meta_get("support_username")) or "smirnoff_dmi"


async def premium_panel_text() -> str:
    rows = await premium_users_list()
    if not rows:
        return "💎 Премиум-подписчики: список пуст."
    now = datetime.now(timezone.utc)
    lines = ["💎 Премиум-подписчики:"]
    for row in rows:
        expires = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
        days = max(0, (expires - now).days + (1 if expires > now else 0))
        label = f"@{row['username']}" if row["username"] else f"id {row['user_id']}"
        lines.append(f"• {label} — осталось дней: {days}")
    return "\n".join(lines)


def premium_keyboard(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить", callback_data=f"{prefix}:premium:add"),
         InlineKeyboardButton(text="➖ Удалить", callback_data=f"{prefix}:premium:del")],
        [InlineKeyboardButton(text="📄 Изменить статус файла", callback_data=f"{prefix}:premium:file")],
        [InlineKeyboardButton(text="« Назад", callback_data=f"{prefix}:home")],
    ])


async def show_premium_panel(event: Message | CallbackQuery, state: FSMContext, prefix: str) -> None:
    text = await premium_panel_text()
    kb = premium_keyboard(prefix)
    if isinstance(event, CallbackQuery):
        await event.answer()
        if isinstance(event.message, Message):
            try:
                await event.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
                await store_panel(state, event.message)
                return
            except TelegramBadRequest:
                pass
        msg = await event.bot.send_message(event.from_user.id, text, reply_markup=kb)
        await store_panel(state, msg)
    else:
        msg = await event.answer(text, reply_markup=kb, link_preview_options=NO_LINK)
        await store_panel(state, msg)


def premium_buy_keyboard(support: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💎 Купить премиум", url=f"https://t.me/{support.lstrip('@')}")
    ]])


async def count_sub_admins() -> int:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT COUNT(*) AS c FROM sub_admins")
        row = await cursor.fetchone()
        return int(row["c"] if row else 0)
    finally:
        await db.close()


async def bot_stats_text(bot: Bot | None = None) -> str:
    files_n = await count_files()
    channels_n = len(await required_channels(include_paused=True))
    users_n = await count_users()
    users_today = await count_users_today()
    subs_n = await count_sub_admins()
    popular_hash, popular_n = await most_popular_file()
    if popular_hash:
        if bot is not None:
            try:
                username = await ensure_username(bot)
                url = f"https://t.me/{username}?start={popular_hash}"
                popular_line = (
                    f'Самый популярный файл: <a href="{url}">{popular_hash}</a> '
                    f"({popular_n} получений)"
                )
            except Exception:
                popular_line = (
                    f"Самый популярный файл: {popular_hash} ({popular_n} получений)"
                )
        else:
            popular_line = (
                f"Самый популярный файл: {popular_hash} ({popular_n} получений)"
            )
    else:
        popular_line = "Самый популярный файл: пока нет скачиваний"
    return (
        "📊 Статистика бота:\n"
        f"👥 Пользователей: {users_n}\n"
        f"🆕 За сегодня: {users_today}\n"
        f"🤝 Субадминов: {subs_n}\n"
        f"📢 Каналов: {channels_n}\n"
        f"📁 Файлов: {files_n}\n"
        f"⭐ {popular_line}"
    )


async def subadmin_home_text(user_id: int) -> str:
    row = await get_sub_admin(user_id)
    limit = int(row["file_limit"]) if row else 0
    used = int(row["files_count"]) if row else 0
    if limit <= 0:
        limit_line = f"Доступных файлов для публикации: {used}/∞"
    else:
        limit_line = f"Доступных файлов для публикации: {used}/{limit}"
        if used >= limit:
            limit_line += " (лимит достигнут, обратитесь к главному админу)"
    return (
        "Вы — партнёр канала AmsterCheats.\n"
        f"{limit_line}\n\n"
        "📁 Просто пришлите файл / фото / видео / текст — бот создаст ссылку.\n"
        "📢 Каналы для всех ваших файлов — в разделе ниже."
    )


async def is_subscribed(bot: Bot, user_id: int, channel: str) -> bool | None:
    try:
        member = await bot.get_chat_member(chat_id=chat_target(channel), user_id=user_id)
    except Exception as exc:
        logger.warning(
            "Предупреждение: не удалось проверить подписку user_id=%s на %s (%s). "
            "Добавьте бота администратором этого канала.",
            user_id,
            channel,
            exc,
        )
        return None
    return member_status(member) in ALLOWED_MEMBER_STATUSES


async def check_subscriptions(
    bot: Bot,
    user_id: int,
    file_hash: str | None = None,
) -> tuple[list[str], list[str]]:
    # 1) Сначала снимаем выполненные задания — иначе юзер увидит мёртвую кнопку.
    await prune_completed_global_channels(bot)
    if file_hash:
        await prune_completed_file_channels(bot, file_hash)
    # 2) Актуальный список после prune.
    channels = (
        await channels_for_file(file_hash)
        if file_hash
        else await required_channels()
    )
    results = await asyncio.gather(
        *(is_subscribed(bot, user_id, channel) for channel in channels)
    )
    missing: list[str] = []
    failed: list[str] = []
    for channel, result in zip(channels, results):
        if result is None:
            failed.append(channel)
        elif not result:
            missing.append(channel)
    # 3) Повторный prune: этот юзер мог закрыть цель.
    await prune_completed_global_channels(bot)
    if file_hash:
        await prune_completed_file_channels(bot, file_hash)
    # 4) Ещё раз отфильтровать missing/failed на случай только что снятого канала.
    alive = {
        c.lower()
        for c in (
            await channels_for_file(file_hash)
            if file_hash
            else await required_channels()
        )
    }
    missing = [c for c in missing if c.lower() in alive]
    failed = [c for c in failed if c.lower() in alive]
    return missing, failed


def gate_text(failed: list[str]) -> str:
    text = "Подпишитесь на каналы, чтобы получить файл"
    if not failed:
        return text
    names = ", ".join(failed)
    return (
        f"{text}\n\n"
        f"Предупреждение: не удалось проверить {names}. "
        "Бот должен быть администратором этих каналов."
    )


async def channel_list_text(
    rows: list[sqlite3.Row],
    bot: Bot | None = None,
    *,
    owner_id: int | None = None,
) -> str:
    await prune_completed_global_channels(bot)
    rows = await list_channels(owner_id)
    lines = ["📌 Обязательный канал AmsterCheats (всегда):"]
    for channel in MANDATORY_CHANNELS:
        if channel.lower() in _REMOVED_CHANNELS:
            continue
        invite = await get_invite_url(channel)
        lines.append(f"• {channel}" + (f"\n  кнопка: {invite}" if invite else ""))
    if not rows:
        lines.append("\nДополнительные каналы не добавлены.")
        return "\n".join(lines)
    lines.append("\n📋 Дополнительные каналы:")
    for idx, row in enumerate(rows, start=1):
        channel_id = str(row["channel_id"])
        invite = _row_get(row, "invite_url") or await get_invite_url(channel_id)
        baseline = _row_get(row, "members_baseline")
        joined = await refresh_channel_joined(
            bot,
            channel_id,
            str(invite) if invite else None,
            int(baseline) if baseline is not None else None,
        )
        goal = _row_get(row, "subscriber_goal")
        progress = format_goal_progress(joined, goal)
        paused = int(_row_get(row, "is_paused", 0) or 0)
        title = _row_get(row, "button_title")
        mark = "⏸ " if paused else ""
        name = f"{title} ({channel_id})" if title else channel_id
        line = f"{idx}. {mark}{name} {progress}"
        if invite:
            line += f"\n   ссылка: {invite}"
        lines.append(line)
    return "\n".join(lines)


def _chunk_buttons(
    buttons: list[InlineKeyboardButton], per_row: int = 2
) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(buttons), per_row):
        rows.append(buttons[i : i + per_row])
    return rows


def admin_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📣 Рассылка", callback_data="a:ad"),
                InlineKeyboardButton(text="👥 Субадмины", callback_data="a:subs"),
            ],
            [
                InlineKeyboardButton(text="📢 Каналы", callback_data="a:chs"),
                InlineKeyboardButton(text="🛡 Антифлуд", callback_data="a:flood"),
            ],
            [InlineKeyboardButton(text="💾 Экспорт БД", callback_data="a:exportdb")],
            [
                InlineKeyboardButton(text="💎 Премиум", callback_data="a:premium"),
                InlineKeyboardButton(text="🛑 Стоп", callback_data="a:stop"),
            ],
            [InlineKeyboardButton(text="🛠 Назначить техподдержку", callback_data="a:support")],
        ]
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    """Совместимость со старыми вызовами."""
    return admin_home_keyboard()


def admin_channels_keyboard(
    rows: list[sqlite3.Row],
    *,
    back_cb: str = "a:home",
    prefix: str = "a",
) -> InlineKeyboardMarkup:
    del rows  # список каналов только в тексте панели
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Добавить", callback_data=f"{prefix}:ch:add"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"{prefix}:ch:del"),
            ],
            [
                InlineKeyboardButton(text="⏸ Пауза", callback_data=f"{prefix}:ch:pause"),
                InlineKeyboardButton(text="▶️ Включить", callback_data=f"{prefix}:ch:resume"),
            ],
            [
                InlineKeyboardButton(text="✏️ Изменить", callback_data=f"{prefix}:ch:edit"),
            ],
            [InlineKeyboardButton(text="« Назад", callback_data=back_cb)],
        ]
    )


def channel_manage_keyboard(channel_pk: int, *, prefix: str = "a", paused: bool = False) -> InlineKeyboardMarkup:
    pause_btn = (
        InlineKeyboardButton(text="▶️ Включить", callback_data=f"{prefix}:ch:r:{channel_pk}")
        if paused
        else InlineKeyboardButton(text="⏸ Пауза", callback_data=f"{prefix}:ch:p:{channel_pk}")
    )
    back = f"{prefix}:chs"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Изменить", callback_data=f"{prefix}:ch:edit:{channel_pk}"
                ),
                pause_btn,
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить", callback_data=f"{prefix}:ch:d:{channel_pk}"
                ),
            ],
            [InlineKeyboardButton(text="« Назад", callback_data=back)],
        ]
    )


def admin_subadmins_keyboard(rows: list[sqlite3.Row]) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Добавить субадмина", callback_data="a:sub:add")],
    ]
    pick: list[InlineKeyboardButton] = []
    for row in rows[:20]:
        uname = _row_get(row, "username")
        label = f"@{uname}" if uname else str(row["user_id"])
        limit = int(_row_get(row, "file_limit", 0) or 0)
        used = int(_row_get(row, "files_count", 0) or 0)
        lim = "∞" if limit <= 0 else str(limit)
        text = f"👤 {label} {used}/{lim}"
        if len(text) > 64:
            text = text[:61] + "..."
        pick.append(
            InlineKeyboardButton(text=text, callback_data=f"a:sub:i:{row['user_id']}")
        )
    buttons.extend(_chunk_buttons(pick, 1))
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data="a:home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def subadmin_manage_keyboard(uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"a:sub:d:{uid}"),
                InlineKeyboardButton(text="🔢 Лимит", callback_data=f"a:sub:l:{uid}"),
            ],
            [InlineKeyboardButton(text="« Назад", callback_data="a:subs")],
        ]
    )


def goal_keyboard(back_cb: str = "a:chs") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="♾ Без лимита", callback_data="a:goal:u")],
            [InlineKeyboardButton(text="« Назад", callback_data=back_cb)],
        ]
    )


def title_keyboard(back_cb: str = "a:chs") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📛 Имя канала", callback_data="a:title:default"
                )
            ],
            [InlineKeyboardButton(text="« Назад", callback_data=back_cb)],
        ]
    )


def subadmin_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Каналы", callback_data="sa:chs")],
            [InlineKeyboardButton(text="💎 Премиум", callback_data="sa:premium")],
            [InlineKeyboardButton(text="🛠 Назначить техподдержку", callback_data="sa:support")],
        ]
    )


def reuse_channels_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Те же каналы", callback_data="sa:reuse:y"),
                InlineKeyboardButton(text="🆕 Новые", callback_data="sa:reuse:n"),
            ]
        ]
    )


def pause_keyboard(
    rows: list[sqlite3.Row],
    *,
    resume: bool = False,
    prefix: str = "a",
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    for row in rows:
        paused = int(_row_get(row, "is_paused", 0) or 0)
        if resume and not paused:
            continue
        if not resume and paused:
            continue
        mark = "▶️ " if resume else "⏸ "
        title = _row_get(row, "button_title") or row["channel_id"]
        label = f"{mark}{title}"
        if len(label) > 64:
            label = label[:61] + "..."
        cb = f"{prefix}:ch:r:{row['id']}" if resume else f"{prefix}:ch:p:{row['id']}"
        buttons.append(InlineKeyboardButton(text=label, callback_data=cb))
    rows_kb = _chunk_buttons(buttons, 1)
    rows_kb.append([InlineKeyboardButton(text="« Назад", callback_data=f"{prefix}:chs")])
    return InlineKeyboardMarkup(inline_keyboard=rows_kb)


def delete_keyboard(
    rows: list[sqlite3.Row],
    *,
    prefix: str = "a",
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    for row in rows:
        title = _row_get(row, "button_title") or row["channel_id"]
        label = f"🗑 {title}"
        if len(label) > 64:
            label = label[:61] + "..."
        buttons.append(
            InlineKeyboardButton(text=label, callback_data=f"{prefix}:ch:d:{row['id']}")
        )
    rows_kb = _chunk_buttons(buttons, 1)
    rows_kb.append([InlineKeyboardButton(text="« Назад", callback_data=f"{prefix}:chs")])
    return InlineKeyboardMarkup(inline_keyboard=rows_kb)


def edit_goal_keyboard(
    rows: list[sqlite3.Row],
    *,
    prefix: str = "a",
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    for row in rows:
        title = _row_get(row, "button_title") or row["channel_id"]
        label = f"✏️ {title}"
        if len(label) > 64:
            label = label[:61] + "..."
        buttons.append(
            InlineKeyboardButton(text=label, callback_data=f"{prefix}:ch:edit:{row['id']}")
        )
    rows_kb = _chunk_buttons(buttons, 1)
    rows_kb.append([InlineKeyboardButton(text="« Назад", callback_data=f"{prefix}:chs")])
    return InlineKeyboardMarkup(inline_keyboard=rows_kb)


async def flood_panel_text() -> str:
    cfg = await get_flood_settings()
    on = "включён" if cfg["flood_enabled"] else "выключен"
    return (
        "🛡 Антифлуд\n\n"
        f"Статус: <b>{on}</b>\n\n"
        "Защита работает автоматически.\n"
        "Можно только включить или выключить."
    )


def flood_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔌 Вкл / Выкл", callback_data="a:flood:toggle")],
            [InlineKeyboardButton(text="« Назад", callback_data="a:home")],
        ]
    )


async def export_database_file() -> tuple[bytes, str]:
    """Выгрузка всей БД в sqlite-файл (в т.ч. из Turso)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    name = f"amsterbot_export_{stamp}.db"
    if not USE_TURSO and DB_PATH.exists():
        return DB_PATH.read_bytes(), name

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        conn = sqlite3.connect(tmp_path)
        try:
            src = await db_conn()
            try:
                tables = [
                    "channels",
                    "files",
                    "meta",
                    "users",
                    "sub_admins",
                    "file_channels",
                    "file_downloads",
                    "channel_joins",
                ]
                for table in tables:
                    try:
                        cursor = await src.execute(f"SELECT * FROM {table}")
                        rows = await cursor.fetchall()
                    except Exception:
                        continue
                    if not rows:
                        # create empty shell if possible
                        continue
                    cols = list(rows[0].keys()) if hasattr(rows[0], "keys") else []
                    if not cols:
                        continue
                    col_sql = ", ".join(cols)
                    conn.execute(
                        f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(c + ' TEXT' for c in cols)})"
                    )
                    for row in rows:
                        values = [row[c] for c in cols]
                        placeholders = ", ".join("?" for _ in cols)
                        conn.execute(
                            f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                            values,
                        )
                conn.commit()
            finally:
                await src.close()
        finally:
            conn.close()
        data = tmp_path.read_bytes()
        return data, name
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


async def store_panel(state: FSMContext, message: Message) -> None:
    await state.update_data(
        panel_chat_id=message.chat.id,
        panel_message_id=message.message_id,
    )


async def edit_panel(
    bot: Bot,
    state: FSMContext,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    message_id = data.get("panel_message_id")
    if chat_id and message_id:
        try:
            await bot.edit_message_text(
                text,
                chat_id=int(chat_id),
                message_id=int(message_id),
                reply_markup=reply_markup,
                link_preview_options=NO_LINK,
            )
            return None
        except TelegramBadRequest:
            pass
    msg = await bot.send_message(
        chat_id=int(chat_id) if chat_id else 0,
        text=text,
        reply_markup=reply_markup,
        link_preview_options=NO_LINK,
    ) if chat_id else None
    if msg is None:
        return None
    await store_panel(state, msg)
    return msg


async def show_admin_home(
    event: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    text = await bot_stats_text(bot)
    kb = admin_home_keyboard()
    kwargs = {
        "reply_markup": kb,
        "link_preview_options": NO_LINK,
        "parse_mode": ParseMode.HTML,
    }
    if isinstance(event, CallbackQuery):
        await event.answer()
        if isinstance(event.message, Message):
            try:
                await event.message.edit_text(text, **kwargs)
                await store_panel(state, event.message)
                return
            except TelegramBadRequest:
                pass
        msg = await bot.send_message(event.from_user.id, text, **kwargs)
        await store_panel(state, msg)
        return
    msg = await event.answer(text, **kwargs)
    await store_panel(state, msg)


async def show_channels_panel(
    event: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
    *,
    owner_id: int | None = None,
    prefix: str = "a",
    back_cb: str = "a:home",
) -> None:
    await state.update_data(channels_owner_id=owner_id, channels_prefix=prefix)
    rows = await list_channels(owner_id)
    text = await channel_list_text(rows, bot, owner_id=owner_id)
    kb = admin_channels_keyboard(rows, back_cb=back_cb, prefix=prefix)
    if isinstance(event, CallbackQuery):
        await event.answer()
        if isinstance(event.message, Message):
            try:
                await event.message.edit_text(
                    text, reply_markup=kb, link_preview_options=NO_LINK
                )
                await store_panel(state, event.message)
                return
            except TelegramBadRequest:
                pass
        msg = await bot.send_message(
            event.from_user.id, text, reply_markup=kb, link_preview_options=NO_LINK
        )
        await store_panel(state, msg)
        return
    msg = await event.answer(text, reply_markup=kb, link_preview_options=NO_LINK)
    await store_panel(state, msg)


async def show_subadmins_panel(
    event: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    rows = await list_sub_admins()
    if not rows:
        body = "Субадминов пока нет."
    else:
        lines = ["Субадмины:"]
        for row in rows:
            uname = _row_get(row, "username")
            label = f"@{uname}" if uname else f"id {row['user_id']}"
            limit = int(_row_get(row, "file_limit", 0) or 0)
            used = int(_row_get(row, "files_count", 0) or 0)
            lim = "∞" if limit <= 0 else str(limit)
            lines.append(f"• {label} — файлы {used}/{lim}")
        body = "\n".join(lines)
    kb = admin_subadmins_keyboard(rows)
    if isinstance(event, CallbackQuery):
        await event.answer()
        if isinstance(event.message, Message):
            try:
                await event.message.edit_text(
                    body, reply_markup=kb, link_preview_options=NO_LINK
                )
                await store_panel(state, event.message)
                return
            except TelegramBadRequest:
                pass
        msg = await bot.send_message(
            event.from_user.id, body, reply_markup=kb, link_preview_options=NO_LINK
        )
        await store_panel(state, msg)
        return
    msg = await event.answer(body, reply_markup=kb, link_preview_options=NO_LINK)
    await store_panel(state, msg)


async def show_subadmin_home(
    event: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    uid = event.from_user.id if event.from_user else 0
    text = await subadmin_home_text(uid)
    kb = subadmin_home_keyboard()
    if isinstance(event, CallbackQuery):
        await event.answer()
        if isinstance(event.message, Message):
            try:
                await event.message.edit_text(
                    text, reply_markup=kb, link_preview_options=NO_LINK
                )
                await store_panel(state, event.message)
                return
            except TelegramBadRequest:
                pass
        msg = await bot.send_message(
            uid, text, reply_markup=kb, link_preview_options=NO_LINK
        )
        await store_panel(state, msg)
        return
    msg = await event.answer(text, reply_markup=kb, link_preview_options=NO_LINK)
    await store_panel(state, msg)


async def file_stats_text(
    file_hash: str,
    *,
    file_channels_only: bool = False,
    bot: Bot | None = None,
) -> str | None:
    """file_channels_only=True — только каналы файла (для субадмина), без каналов всего бота."""
    row = await get_file(file_hash)
    if row is None:
        return None
    downloads = await count_file_downloads(file_hash)
    owner_id = _row_get(row, "owner_id")
    owner_label = "неизвестен"
    if owner_id:
        db = await db_conn()
        try:
            cursor = await db.execute(
                "SELECT username FROM users WHERE user_id = ?",
                (int(owner_id),),
            )
            urow = await cursor.fetchone()
            if urow and urow["username"]:
                owner_label = f"@{urow['username']} (id {owner_id})"
            else:
                cursor = await db.execute(
                    "SELECT username FROM sub_admins WHERE user_id = ?",
                    (int(owner_id),),
                )
                srow = await cursor.fetchone()
                if srow and srow["username"]:
                    owner_label = f"@{srow['username']} (id {owner_id})"
                else:
                    owner_label = f"id {owner_id}"
        finally:
            await db.close()

    share_line = f"Ссылка: (не удалось собрать, file_id={file_hash})"
    if bot is not None:
        try:
            username = await ensure_username(bot)
            share_line = (
                f"Ссылка: https://t.me/{username}?start={file_hash}\n"
                f"t.me/{username}?start={file_hash}"
            )
        except Exception:
            share_line = f"Ссылка: ?start={file_hash}"

    lines = [
        f"Файл: {file_hash}",
        share_line,
        f"Получили: {downloads}",
        f"Автор: {owner_label}",
        "Каналы подписки:",
    ]
    try:
        use_global = int(_row_get(row, "use_global_channels", 1) or 1)
    except (TypeError, ValueError):
        use_global = 1

    async def _append_owner_or_file_channels(pool_owner: int | None) -> None:
        # Общий пул субадмина (новые файлы) или legacy file_channels.
        if pool_owner is not None:
            lines.append(f"• {_AMSTER_CHANNEL_ID} (обязательный AmsterCheats)")
            pool = await list_channels(int(pool_owner))
            if not pool:
                lines.append("• дополнительных каналов субадмина нет")
                return
            for crow in pool:
                channel = str(crow["channel_id"])
                goal = _row_get(crow, "subscriber_goal")
                joined = int(_row_get(crow, "joined_count", 0) or 0)
                paused = int(_row_get(crow, "is_paused", 0) or 0)
                mark = "⏸ " if paused else ""
                title = _row_get(crow, "button_title")
                name = f"{title} ({channel})" if title else channel
                lines.append(f"• {mark}{name} {format_goal_progress(joined, goal)}")
            return
        db = await db_conn()
        try:
            cursor = await db.execute(
                """
                SELECT channel_id, invite_url, subscriber_goal, joined_count
                FROM file_channels WHERE file_hash = ? ORDER BY channel_id
                """,
                (file_hash,),
            )
            ch_rows = await cursor.fetchall()
        finally:
            await db.close()
        if not ch_rows:
            lines.append("• каналы для файла не заданы")
            return
        for crow in ch_rows:
            channel = str(crow["channel_id"])
            goal = _row_get(crow, "subscriber_goal")
            joined = await count_channel_joins(channel)
            stored = int(_row_get(crow, "joined_count", 0) or 0)
            joined = max(joined, stored)
            lines.append(f"• {channel} {format_goal_progress(joined, goal)}")

    if not use_global:
        await _append_owner_or_file_channels(
            int(owner_id) if owner_id is not None else None
        )
    elif file_channels_only and owner_id is not None:
        await _append_owner_or_file_channels(int(owner_id))
    else:
        for channel in await required_channels():
            if channel.lower() in MANDATORY_LOOKUP:
                lines.append(f"• {channel} (обязательный)")
                continue
            joined = await count_channel_joins(channel)
            goal = None
            for crow in await list_channels():
                if str(crow["channel_id"]).lower() == channel.lower():
                    goal = _row_get(crow, "subscriber_goal")
                    joined = max(
                        joined,
                        int(_row_get(crow, "joined_count", joined) or joined),
                    )
                    break
            lines.append(f"• {channel} {format_goal_progress(joined, goal)}")
    return "\n".join(lines)


async def channel_button(bot: Bot, channel: str) -> InlineKeyboardButton:
    custom_title = await get_button_title(channel)
    title = custom_title or channel
    stored_invite = await get_invite_url(channel)
    chat = None
    try:
        chat = await bot.get_chat(chat_target(channel))
    except Exception as exc:
        logger.warning(
            "Предупреждение: не удалось получить данные канала %s (%s).",
            channel,
            exc,
        )
    url: str | None = None
    if chat is not None:
        if not custom_title:
            title = chat.title or channel
        if stored_invite:
            url = stored_invite
        elif chat.username:
            url = f"https://t.me/{chat.username}"
        elif chat.invite_link:
            url = chat.invite_link
        else:
            try:
                url = await bot.export_chat_invite_link(chat.id)
            except Exception:
                try:
                    created = await bot.create_chat_invite_link(
                        chat_id=chat.id,
                        name="amster bot",
                        creates_join_request=False,
                    )
                    url = created.invite_link
                except Exception as exc:
                    logger.warning(
                        "Не удалось создать invite для %s (%s).",
                        channel,
                        exc,
                    )
    else:
        if stored_invite:
            url = stored_invite
        elif channel.startswith("@"):
            url = f"https://t.me/{channel[1:]}"
    title = (title or channel).strip()
    if len(title) > 60:
        title = title[:57] + "..."
    if url:
        return InlineKeyboardButton(text=title, url=url)
    return InlineKeyboardButton(text=title, callback_data="channel:nolink")


async def build_subscribe_keyboard(
    bot: Bot,
    file_hash: str,
    channels: list[str] | None = None,
) -> InlineKeyboardMarkup:
    # Только каналы, на которые ещё не подписан (и те, что не удалось проверить).
    targets = channels if channels is not None else await required_channels()
    rows = [[await channel_button(bot, channel)] for channel in targets]
    rows.append(
        [InlineKeyboardButton(text="Проверить подписку", callback_data=f"check_sub:{file_hash}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def extract_file(message: Message) -> tuple[str, str] | None:
    if message.document:
        return message.document.file_id, "document"
    if message.video:
        return message.video.file_id, "video"
    if message.photo:
        return message.photo[-1].file_id, "photo"
    return None


def row_caption(row: sqlite3.Row) -> str | None:
    """HTML-подпись предпочтительнее plain."""
    for key in ("caption_html", "caption"):
        try:
            value = row[key]
        except (KeyError, IndexError):
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def entities_to_html(text: str, entities: list[MessageEntity] | None) -> str:
    """Сохраняем bold/italic/ссылки/премиум-эмодзи как HTML."""
    if not text:
        return ""
    if entities:
        return html_decoration.unparse(text, entities)
    return html_lib.escape(text)


def html_from_message_caption(message: Message) -> str | None:
    caption = (message.caption or "").strip()
    if not caption:
        return None
    return entities_to_html(caption, list(message.caption_entities or []))


def html_from_message_text(message: Message) -> str | None:
    text = (message.text or "").strip()
    if not text:
        return None
    return entities_to_html(text, list(message.entities or []))


def plain_from_message_caption(message: Message) -> str | None:
    caption = (message.caption or "").strip()
    return caption or None


def plain_from_message_text(message: Message) -> str | None:
    text = (message.text or "").strip()
    return text or None


async def _send_html_text(bot: Bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, protect_content=True)
    except TelegramBadRequest:
        await bot.send_message(chat_id, text, protect_content=True)


async def send_stored_content(bot: Bot, chat_id: int, row: sqlite3.Row) -> None:
    file_type = (row["file_type"] or "document").strip()
    caption = row_caption(row)
    file_id = (row["file_id"] or "").strip()

    # Как /ad: копируем исходное сообщение целиком (HTML + премиум-эмодзи).
    try:
        source_chat_id = row["source_chat_id"]
        source_message_id = row["source_message_id"]
    except (KeyError, IndexError):
        source_chat_id = None
        source_message_id = None
    if source_chat_id and source_message_id:
        try:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=int(source_chat_id),
                message_id=int(source_message_id),
                protect_content=True,
            )
            return
        except Exception as exc:
            logger.warning(
                "copy_message не удался (chat=%s msg=%s): %s — fallback",
                source_chat_id,
                source_message_id,
                exc,
            )

    if file_type == "text":
        if not caption:
            raise RuntimeError("Пустой текст в записи")
        await _send_html_text(bot, chat_id, caption)
        return

    if not file_id:
        raise RuntimeError("Пустой file_id")

    # Подпись у медиа в Telegram до 1024 символов; длинный текст шлём отдельно.
    media_caption = caption if caption and len(caption) <= 1024 else None
    overflow = caption if caption and len(caption) > 1024 else None

    async def _send_media(caption_text: str | None) -> None:
        kwargs = {"caption": caption_text, "parse_mode": ParseMode.HTML}
        try:
            if file_type == "photo":
                await bot.send_photo(chat_id, file_id, protect_content=True, **kwargs)
            elif file_type == "video":
                await bot.send_video(chat_id, file_id, protect_content=True, **kwargs)
            else:
                await bot.send_document(chat_id, file_id, protect_content=True, **kwargs)
        except TelegramBadRequest:
            if file_type == "photo":
                    await bot.send_photo(chat_id, file_id, caption=caption_text, protect_content=True)
            elif file_type == "video":
                    await bot.send_video(chat_id, file_id, caption=caption_text, protect_content=True)
            else:
                    await bot.send_document(chat_id, file_id, caption=caption_text, protect_content=True)

    await _send_media(media_caption)

    if overflow:
        await _send_html_text(bot, chat_id, overflow)
    elif caption and media_caption is None:
        await _send_html_text(bot, chat_id, caption)


async def reply_with_share_link(message: Message, bot: Bot, file_hash: str, kind: str) -> None:
    username = await ensure_username(bot)
    shown = f"t.me/{username}?start={file_hash}"
    url = f"https://t.me/{username}?start={file_hash}"
    label = "Ссылка на текст" if kind == "text" else "Ссылка на файл"
    await message.answer(
        f'{label}:\n<a href="{url}">{shown}</a>',
        parse_mode=ParseMode.HTML,
        link_preview_options=NO_LINK,
    )


async def ensure_username(bot: Bot) -> str:
    me = await bot.get_me()
    if not me.username:
        raise RuntimeError("У бота нет username")
    return me.username


async def notify(event: Message | CallbackQuery, text: str, **kwargs: object) -> None:
    if isinstance(event, CallbackQuery):
        if isinstance(event.message, Message):
            await event.message.answer(text, **kwargs)
            return
        await event.bot.send_message(event.from_user.id, text, **kwargs)
        return
    await event.answer(text, **kwargs)


async def deliver_or_gate(bot: Bot, chat_id: int, user_id: int, file_hash: str, row: sqlite3.Row) -> tuple[str, InlineKeyboardMarkup] | None:
    if bool(_row_get(row, "is_premium", 0)) and not await is_premium_user(user_id):
        owner_id = _row_get(row, "owner_id")
        support = await support_username(int(owner_id) if owner_id else None)
        return (
            "Чтобы получить файл, нужно иметь премиум статус.",
            premium_buy_keyboard(support),
        )
    if await is_premium_user(user_id):
        await send_stored_content(bot, chat_id, row)
        await record_file_download(file_hash, user_id)
        return None
    missing, failed = await check_subscriptions(bot, user_id, file_hash)
    if not missing and not failed:
        await send_stored_content(bot, chat_id, row)
        await record_file_download(file_hash, user_id)
        return None
    keyboard = await build_subscribe_keyboard(bot, file_hash, missing + failed)
    return gate_text(failed), keyboard


@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    payload = ""
    if command.args:
        payload = command.args.strip().split(maxsplit=1)[0]

    if message.from_user is None:
        return

    if message.from_user.id not in ADMIN_IDS:
        flood = await flood_guard(message.from_user.id, bot)
        if flood == "flood_global":
            return
        if flood == "flood_user":
            return

    await touch_user(message.from_user)

    if not payload:
        if message.from_user.id in ADMIN_IDS:
            await show_admin_home(message, state, bot)
            return
        if await is_sub_admin(message.from_user.id):
            await show_subadmin_home(message, state, bot)
            return
        users_n = await count_users()
        files_n = await count_files()
        await message.answer(
            "🙏 Благодарим за использование @amstercheats.\n\n"
            "📥 Чтобы скачать файл, перейдите по ссылке бота с публикацией файла.\n\n"
            f"👥 Ботом воспользовались: {users_n}\n"
            f"📁 Выложено файлов: {files_n}",
            link_preview_options=NO_LINK,
        )
        return

    if not HASH_RE.fullmatch(payload):
        await message.answer("Файл не найден")
        return

    row = await get_file(payload)
    if row is None:
        await message.answer("Файл не найден")
        return

    try:
        gate = await deliver_or_gate(bot, message.chat.id, message.from_user.id, payload, row)
    except Exception as exc:
        logger.warning("Предупреждение: не удалось отправить контент %s (%s).", payload, exc)
        await message.answer("Не удалось отправить. Попробуйте позже.")
        return
    if gate is not None:
        text, keyboard = gate
        await message.answer(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("check_sub:"))
async def cb_check_sub(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user and callback.from_user.id not in ADMIN_IDS:
        flood = await flood_guard(callback.from_user.id, bot)
        if flood:
            await callback.answer("Слишком много запросов, подождите.", show_alert=True)
            return
    file_hash = callback.data.split(":", 1)[1]
    if not HASH_RE.fullmatch(file_hash):
        await callback.answer("Файл не найден", show_alert=True)
        return

    row = await get_file(file_hash)
    if row is None:
        await callback.answer("Файл не найден", show_alert=True)
        return

    await touch_user(callback.from_user)
    try:
        missing, failed = await check_subscriptions(bot, callback.from_user.id, file_hash)
    except Exception as exc:
        logger.warning("Ошибка проверки подписки (%s).", exc)
        await callback.answer("Ошибка проверки. Попробуйте ещё раз.", show_alert=True)
        return

    if missing or failed:
        keyboard = await build_subscribe_keyboard(bot, file_hash, missing + failed)
        text = gate_text(failed)
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(text, reply_markup=keyboard)
            except TelegramBadRequest:
                try:
                    await callback.message.edit_reply_markup(reply_markup=keyboard)
                except TelegramBadRequest:
                    try:
                        await callback.message.answer(text, reply_markup=keyboard)
                    except Exception:
                        pass
        if missing:
            await callback.answer("Подпишитесь на оставшиеся каналы", show_alert=True)
        else:
            await callback.answer(
                "Не удалось проверить канал — бот должен быть его админом.",
                show_alert=True,
            )
        return

    await callback.answer("Готово!")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
    try:
        await send_stored_content(bot, callback.from_user.id, row)
        await record_file_download(file_hash, callback.from_user.id)
    except Exception as exc:
        logger.warning("Предупреждение: не удалось отправить контент %s (%s).", file_hash, exc)
        await bot.send_message(callback.from_user.id, "Не удалось отправить. Попробуйте позже.")


@router.message(Command("support"), F.chat.type == ChatType.PRIVATE)
async def cmd_support(message: Message) -> None:
    support = await support_username(message.from_user.id if message.from_user else None)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👤 Написать администратору",
                    url=f"https://t.me/{support.lstrip('@')}",
                )
            ]
        ]
    )
    await message.answer(
        "🆘 Поддержка\n\n"
        "Если у вас возникли ошибки или есть вопросы — обратитесь к администратору.\n\n"
        "🔓 Чтобы качать файлы с бота без подписок, нужно приобрести доступ "
        "в приватный канал — напишите администратору.",
        reply_markup=kb,
        link_preview_options=NO_LINK,
    )


@router.callback_query(F.data == "channel:nolink")
async def cb_channel_without_link(callback: CallbackQuery) -> None:
    await callback.answer("Ссылка на этот канал недоступна.", show_alert=True)


@router.callback_query(F.data.startswith("admin:"))
@router.callback_query(F.data.startswith("delch:"))
@router.callback_query(F.data.startswith("a:"))
@router.callback_query(F.data.startswith("sa:"))
async def reject_admin_callback(callback: CallbackQuery) -> None:
    await callback.answer("Недоступно", show_alert=True)


@admin_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_admin_home(message, state, bot)


@admin_router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_admin_home(message, state, bot)


@admin_router.message(Command("info"))
async def cmd_info(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_admin_home(message, state, bot)


@admin_router.message(Command("get"))
async def cmd_get(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    file_hash = command_argument(command)
    if not file_hash or not HASH_RE.fullmatch(file_hash):
        await message.answer("Формат: /get file_id")
        return
    text = await file_stats_text(file_hash, bot=bot)
    if text is None:
        await message.answer("Файл не найден.")
        return
    await message.answer(text, link_preview_options=NO_LINK)


@admin_router.message(Command("ad"))
async def cmd_ad(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.set_state(AdminStates.wait_ad_post)
    text = (
        "Отправьте пост для рассылки.\n"
        "Копируется как есть (текст/медиа/премиум-эмодзи).\n"
        "Отмена — /cancel"
    )
    msg = await message.answer(text)
    await store_panel(state, msg)


@admin_router.message(Command("setadmin"))
async def cmd_setadmin(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    bot: Bot,
) -> None:
    await state.clear()
    uid, label = await resolve_user_ref(message, command_full_args(command))
    if uid is None:
        await message.answer(
            label + "\nПример: /setadmin @user или /setadmin 123456"
        )
        return
    if uid in ADMIN_IDS:
        await message.answer("Это уже главный админ.")
        return
    uname = label.lstrip("@") if label.startswith("@") else None
    await upsert_sub_admin(uid, uname)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="admin", description="Кабинет партнёра"),
                BotCommand(command="get", description="Статистика своего файла"),
                BotCommand(command="cancel", description="Отмена"),
                BotCommand(command="start", description="Старт"),
            ],
            scope=BotCommandScopeChat(chat_id=uid),
        )
    except Exception as exc:
        logger.warning("Команды субадмина %s: %s", uid, exc)
    await message.answer(f"Субадмин назначен: {label} (id {uid}).")
    await show_subadmins_panel(message, state, bot)


@admin_router.message(Command("deladmin"))
async def cmd_deladmin(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    uid, label = await resolve_user_ref(message, command_full_args(command))
    if uid is None:
        await message.answer(label + "\nПример: /deladmin @user")
        return
    if await delete_sub_admin(uid):
        await message.answer(f"Субадмин снят: {label}")
    else:
        await message.answer("Этот пользователь не субадмин.")
    await show_subadmins_panel(message, state, bot)


@admin_router.message(Command("setlimit"))
async def cmd_setlimit(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    args = command_full_args(command).split()
    if len(args) < 2:
        await message.answer("Формат: /setlimit @user 50\n0 = без лимита")
        return
    limit_raw = args[-1]
    if not limit_raw.isdigit():
        await message.answer("Лимит должен быть числом (0 = без лимита).")
        return
    limit = int(limit_raw)
    uid, label = await resolve_user_ref(message, " ".join(args[:-1]))
    if uid is None:
        await message.answer(label)
        return
    if not await set_sub_admin_limit(uid, limit):
        await message.answer("Сначала назначьте субадмина.")
        return
    text = (
        f"Лимит для {label}: без ограничений"
        if limit == 0
        else f"Лимит для {label}: {limit} файлов"
    )
    await message.answer(text)
    await show_subadmins_panel(message, state, bot)


@admin_router.message(Command("channels"))
async def cmd_channels(message: Message, state: FSMContext, bot: Bot) -> None:
    await show_channels_panel(message, state, bot)


@admin_router.message(Command("addchannel"))
async def cmd_addchannel(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    argument = command_full_args(command)
    if argument:
        await state.clear()
        channel, invite = split_channel_and_invite(argument)
        if channel is None and invite:
            resolved = await try_resolve_channel(bot, None, invite)
            if resolved is None:
                await state.update_data(pending_invite=invite, pending_channel=None)
                await state.set_state(AdminStates.add_channel_resolve)
                await message.answer(
                    "Перешлите пост из канала или пришлите ID (-100…).\nОтмена — /cancel"
                )
                return
            channel = resolved
        if channel is None:
            await message.answer(_ADD_CHANNEL_HELP)
            return
        ok_rights, reason = await bot_can_invite(bot, channel)
        if not ok_rights:
            await message.answer(reason)
            return
        await state.update_data(pending_channel=channel, pending_invite=invite)
        await state.set_state(AdminStates.add_channel_goal)
        msg = await message.answer(
            f"Канал {channel}.\n"
            "Сколько подписчиков нужно набрать?\n"
            "Число, либо «Без лимита».",
            reply_markup=goal_keyboard("a:chs"),
        )
        await store_panel(state, msg)
        return
    await state.set_state(AdminStates.add_channel)
    msg = await message.answer(_ADD_CHANNEL_HELP, reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data="a:chs")]]
    ))
    await store_panel(state, msg)


@admin_router.message(Command("delchannel"))
async def cmd_delchannel(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    argument = command_argument(command)
    if argument:
        await state.clear()
        ok, text = await delete_channel_by_ref(argument, bot)
        await message.answer(text)
        await show_channels_panel(message, state, bot)
        return
    rows = await list_channels()
    if not rows:
        await message.answer("Дополнительных каналов нет. Обязательный AmsterCheats удалить нельзя.")
        await show_channels_panel(message, state, bot)
        return
    await state.set_state(AdminStates.delete_channel)
    msg = await message.answer(
        "Выберите канал или пришлите @/ID.\nОбязательный AmsterCheats удалить нельзя.",
        reply_markup=delete_keyboard(rows),
    )
    await store_panel(state, msg)


@admin_router.message(Command("setlink"))
async def cmd_setlink(message: Message, command: CommandObject, state: FSMContext) -> None:
    argument = command_full_args(command)
    if argument:
        channel, invite = split_channel_and_invite(argument)
        if channel and invite:
            await state.clear()
            ok, text = await set_invite_url(channel, invite)
            await message.answer(text)
            return
    await message.answer(
        "Для новых каналов invite создаёт бот сам (amster bot).\n"
        "Старый формат: /setlink @channel https://t.me/+XXXX"
    )


def command_argument(command: CommandObject) -> str:
    if not command.args:
        return ""
    return command.args.strip().split(maxsplit=1)[0].strip(",;")


def command_full_args(command: CommandObject) -> str:
    return (command.args or "").strip()


_ADD_CHANNEL_HELP = (
    "Добавление канала:\n"
    "• @channel / -100… / пересланный пост / invite\n"
    "Бот должен быть админом с правом «пригласительные ссылки».\n"
    "После этого укажите цель подписок или безлимит.\n"
    "Отмена — /cancel"
)


def _parse_goal_text(raw: str) -> tuple[bool, int | None, str]:
    text = (raw or "").strip().lower()
    if text in {"безлимит", "без лимита", "unlimited", "-", "∞", "inf", "infinite"}:
        return True, None, "ok"
    if text.isdigit():
        value = int(text)
        if value <= 0:
            return True, None, "ok"
        return True, value, "ok"
    return False, None, "Пришлите число подписчиков или нажмите «Без лимита»."


async def _ask_button_title(
    target: Message | CallbackQuery,
    state: FSMContext,
    channel: str,
    goal: int | None,
) -> None:
    await state.update_data(pending_channel=channel, pending_goal=goal)
    await state.set_state(AdminStates.add_channel_title)
    text = (
        f"Канал {channel}.\n"
        "Отправьте своё название кнопки\n"
        "или нажмите «Имя канала»."
    )
    kb = title_keyboard("a:chs")
    if isinstance(target, CallbackQuery):
        if isinstance(target.message, Message):
            try:
                await target.message.edit_text(
                    text, reply_markup=kb, link_preview_options=NO_LINK
                )
                await store_panel(state, target.message)
                return
            except TelegramBadRequest:
                pass
        await notify(target, text, reply_markup=kb)
        return
    msg = await target.answer(text, reply_markup=kb)
    await store_panel(state, msg)


async def _finish_add_global_channel(
    message: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
    channel: str,
    goal: int | None,
    button_title: str | None = None,
) -> None:
    uid = message.from_user.id if message.from_user else None
    data = await state.get_data()
    owner_id = data.get("channels_owner_id")
    if owner_id is not None:
        owner_id = int(owner_id)
    prefix = str(data.get("channels_prefix") or "a")
    back = "sa:home" if prefix == "sa" else "a:home"
    ok, text = await insert_channel(
        channel,
        None,
        bot,
        subscriber_goal=goal,
        create_bot_invite=True,
        button_title=button_title,
        added_by=uid,
        owner_id=owner_id,
    )
    await state.clear()
    if isinstance(message, CallbackQuery):
        await notify(message, text)
        await show_channels_panel(
            message, state, bot, owner_id=owner_id, prefix=prefix, back_cb=back
        )
        return
    await message.answer(text)
    await show_channels_panel(
        message, state, bot, owner_id=owner_id, prefix=prefix, back_cb=back
    )


@admin_router.message(AdminStates.wait_ad_post, F.content_type.in_({
    "text", "photo", "video", "document", "animation", "audio", "voice", "video_note", "sticker",
}))
async def on_ad_post(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        return
    await state.clear()
    user_ids = await list_user_ids()
    if not user_ids:
        await message.answer("Некому рассылать: пока никто не запускал бота.")
        await show_admin_home(message, state, bot)
        return

    await message.answer(f"Рассылка началась ({len(user_ids)} получателей)…")
    ok = 0
    fail = 0
    for uid in user_ids:
        if await meta_get("bot_stopped", "0") == "1" and uid != PRIMARY_ADMIN_ID:
            continue
        if uid == message.from_user.id or await is_premium_user(uid):
            continue
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            ok += 1
        except TelegramForbiddenError:
            fail += 1
            await delete_user(uid)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            try:
                await bot.copy_message(
                    chat_id=uid,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
                ok += 1
            except Exception:
                fail += 1
        except Exception as exc:
            fail += 1
            logger.warning("Рассылка user_id=%s не удалась (%s).", uid, exc)
        await asyncio.sleep(0.05)

    await message.answer(f"Рассылка завершена.\nДоставлено: {ok}\nНе доставлено: {fail}")
    await show_admin_home(message, state, bot)


@router.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated, bot: Bot) -> None:
    """Учитываем только новые вступления по invite, созданному этой записью."""
    old = member_status(event.old_chat_member)
    new = member_status(event.new_chat_member)
    if old in ALLOWED_MEMBER_STATUSES or new not in ALLOWED_MEMBER_STATUSES:
        return
    invite = getattr(event, "invite_link", None)
    if invite is None or invite.creator.id != bot.id:
        return
    invite_url = normalize_invite_url(getattr(invite, "invite_link", "")) if invite else None
    if not invite_url or not event.new_chat_member.user:
        return
    channel_id = str(event.chat.id)
    alias = f"@{event.chat.username}".lower() if event.chat.username else channel_id
    db = await db_conn()
    try:
        cursor = await db.execute(
            "SELECT channel_id FROM channels WHERE lower(channel_id) IN (?, ?) AND invite_url = ? "
            "UNION SELECT channel_id FROM file_channels WHERE lower(channel_id) IN (?, ?) AND invite_url = ?",
            (channel_id, alias, invite_url, channel_id, alias, invite_url),
        )
        rows = await cursor.fetchall()
    finally:
        await db.close()
    for row in rows:
        await record_channel_join(str(row["channel_id"]), event.new_chat_member.user.id, invite_url)


@admin_router.message(AdminStates.add_channel, F.text, ~F.text.startswith("/"))
async def on_add_channel_text(message: Message, state: FSMContext, bot: Bot) -> None:
    channel, invite = split_channel_and_invite(message.text or "")
    if channel is None and invite:
        resolved = await try_resolve_channel(bot, None, invite)
        if resolved is None:
            await state.update_data(pending_invite=invite, pending_channel=None)
            await state.set_state(AdminStates.add_channel_resolve)
            await message.answer(
                "Перешлите пост из канала или пришлите ID (-100…).\nОтмена — /cancel"
            )
            return
        channel = resolved
    if channel is None:
        forwarded = channel_from_forward(message)
        if forwarded:
            channel = forwarded
    if channel is None:
        await message.answer(_ADD_CHANNEL_HELP)
        return
    ok_rights, reason = await bot_can_invite(bot, channel)
    if not ok_rights:
        await message.answer(reason)
        return
    await state.update_data(pending_channel=channel, pending_invite=invite)
    await state.set_state(AdminStates.add_channel_goal)
    msg = await message.answer(
        f"Канал {channel}.\nСколько подписчиков нужно?\nЧисло или «Без лимита».",
        reply_markup=goal_keyboard("a:chs"),
    )
    await store_panel(state, msg)


@admin_router.message(AdminStates.add_channel)
async def on_add_channel_forward(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        return
    if message.text:
        return
    channel = channel_from_forward(message)
    if channel is None:
        await message.answer("Нужен @/ID/пост канала.\nОтмена — /cancel")
        return
    ok_rights, reason = await bot_can_invite(bot, channel)
    if not ok_rights:
        await message.answer(reason)
        return
    await state.update_data(pending_channel=channel)
    await state.set_state(AdminStates.add_channel_goal)
    msg = await message.answer(
        f"Канал {channel}.\nСколько подписчиков нужно?\nЧисло или «Без лимита».",
        reply_markup=goal_keyboard("a:chs"),
    )
    await store_panel(state, msg)


@admin_router.message(AdminStates.add_channel_resolve)
async def on_add_channel_resolve(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        return
    channel = channel_from_forward(message)
    if channel is None and message.text:
        channel = normalize_channel(message.text.strip())
    if channel is None:
        await message.answer("Нужен пересланный пост или ID (-100…).\nОтмена — /cancel")
        return
    ok_rights, reason = await bot_can_invite(bot, channel)
    if not ok_rights:
        await message.answer(reason)
        return
    await state.update_data(pending_channel=channel)
    await state.set_state(AdminStates.add_channel_goal)
    msg = await message.answer(
        f"Канал {channel}.\nСколько подписчиков нужно?\nЧисло или «Без лимита».",
        reply_markup=goal_keyboard("a:chs"),
    )
    await store_panel(state, msg)


@admin_router.message(AdminStates.add_channel_goal, F.text, ~F.text.startswith("/"))
async def on_add_channel_goal(message: Message, state: FSMContext, bot: Bot) -> None:
    ok, goal, err = _parse_goal_text(message.text or "")
    if not ok:
        await message.answer(err, reply_markup=goal_keyboard("a:chs"))
        return
    data = await state.get_data()
    channel = data.get("pending_channel")
    if not channel:
        await state.clear()
        await message.answer("Начните заново: Каналы → Добавить")
        return
    await _ask_button_title(message, state, str(channel), goal)


@admin_router.message(AdminStates.add_channel_title, F.text, ~F.text.startswith("/"))
async def on_add_channel_title(message: Message, state: FSMContext, bot: Bot) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("Пустое название. Пришлите текст или «Имя канала».")
        return
    if len(title) > 60:
        title = title[:60]
    data = await state.get_data()
    channel = data.get("pending_channel")
    goal = data.get("pending_goal")
    if not channel:
        await state.clear()
        await message.answer("Начните заново.")
        return
    goal_n = int(goal) if isinstance(goal, int) else None
    await _finish_add_global_channel(
        message, state, bot, str(channel), goal_n, button_title=title
    )


@admin_router.message(AdminStates.wait_sub_add, F.text, ~F.text.startswith("/"))
async def on_wait_sub_add(message: Message, state: FSMContext, bot: Bot) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    if uid in ADMIN_IDS:
        await message.answer("Это уже главный админ.")
        return
    uname = label.lstrip("@") if label.startswith("@") else None
    await upsert_sub_admin(uid, uname)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="admin", description="Кабинет партнёра"),
                BotCommand(command="get", description="Статистика своего файла"),
                BotCommand(command="cancel", description="Отмена"),
                BotCommand(command="start", description="Старт"),
            ],
            scope=BotCommandScopeChat(chat_id=uid),
        )
    except Exception as exc:
        logger.warning("Команды субадмина %s: %s", uid, exc)
    await state.clear()
    await message.answer(f"Субадмин назначен: {label} (id {uid}).")
    await show_subadmins_panel(message, state, bot)


@admin_router.message(AdminStates.wait_sub_del, F.text, ~F.text.startswith("/"))
async def on_wait_sub_del(message: Message, state: FSMContext, bot: Bot) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    if await delete_sub_admin(uid):
        await message.answer(f"Субадмин снят: {label}")
    else:
        await message.answer("Этот пользователь не субадмин.")
    await state.clear()
    await show_subadmins_panel(message, state, bot)


@admin_router.message(AdminStates.wait_sub_limit_user, F.text, ~F.text.startswith("/"))
async def on_wait_sub_limit_user(message: Message, state: FSMContext) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    if not await is_sub_admin(uid):
        await message.answer("Сначала добавьте субадмина.")
        return
    await state.update_data(pending_sub_uid=uid, pending_sub_label=label)
    await state.set_state(AdminStates.wait_sub_limit_value)
    await message.answer(
        f"Лимит для {label}.\nПришлите число (0 = без лимита)."
    )


@admin_router.message(AdminStates.wait_sub_limit_value, F.text, ~F.text.startswith("/"))
async def on_wait_sub_limit_value(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Нужно число (0 = без лимита).")
        return
    data = await state.get_data()
    uid = data.get("pending_sub_uid")
    label = data.get("pending_sub_label") or str(uid)
    if not uid:
        await state.clear()
        await message.answer("Начните заново.")
        return
    if int(raw) > 2147483647:
        await message.answer("Максимальный лимит: 2147483647.")
        return
    if not await set_sub_admin_limit(int(uid), int(raw)):
        await message.answer("Субадмин не найден. Откройте список заново.")
        return
    await state.clear()
    lim = "без ограничений" if int(raw) == 0 else f"{raw} файлов"
    await message.answer(f"Лимит для {label}: {lim}")
    await show_subadmins_panel(message, state, bot)


@admin_router.message(AdminStates.delete_channel, F.text, ~F.text.startswith("/"))
async def on_delete_channel_text(message: Message, state: FSMContext, bot: Bot) -> None:
    ok, text = await delete_channel_by_ref(message.text or "", bot)
    await message.answer(text)
    if ok:
        await state.clear()
        await show_channels_panel(message, state, bot)


@admin_router.message(
    StateFilter(None), F.content_type.in_({"document", "video", "photo"}),
)
async def admin_file(message: Message, bot: Bot, state: FSMContext) -> None:
    current = await state.get_state()
    if current is not None:
        return
    extracted = extract_file(message)
    if extracted is None:
        return
    file_id, file_type = extracted
    caption_plain = plain_from_message_caption(message)
    caption_html = html_from_message_caption(message)
    try:
        file_hash = await save_content(
            file_type,
            file_id=file_id,
            caption=caption_plain,
            caption_html=caption_html,
            source_chat_id=message.chat.id,
            source_message_id=message.message_id,
            owner_id=message.from_user.id if message.from_user else None,
        )
        await reply_with_share_link(message, bot, file_hash, "file")
    except Exception as exc:
        logger.warning("Предупреждение: не удалось сохранить файл (%s).", exc)
        await message.answer("Не удалось создать ссылку. Отправьте файл ещё раз.")
        return
    logger.info("Файл сохранён: type=%s hash=%s", file_type, file_hash)


@admin_router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def admin_text(message: Message, bot: Bot, state: FSMContext) -> None:
    current = await state.get_state()
    if current is not None:
        return
    text_plain = plain_from_message_text(message)
    text_html = html_from_message_text(message)
    if not text_plain and not text_html:
        return
    try:
        file_hash = await save_content(
            "text",
            caption=text_plain,
            caption_html=text_html,
            source_chat_id=message.chat.id,
            source_message_id=message.message_id,
            owner_id=message.from_user.id if message.from_user else None,
        )
        await reply_with_share_link(message, bot, file_hash, "text")
    except Exception as exc:
        logger.warning("Предупреждение: не удалось сохранить текст (%s).", exc)
        await message.answer("Не удалось создать ссылку. Отправьте текст ещё раз.")
        return


@admin_router.callback_query(F.data == "a:home")
async def cb_a_home(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_admin_home(callback, state, bot)


@admin_router.callback_query(F.data == "a:ad")
async def cb_a_ad(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_ad_post)
    await callback.answer()
    text = (
        "Отправьте пост для рассылки.\n"
        "Отмена — /cancel"
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    msg = await callback.bot.send_message(callback.from_user.id, text)
    await store_panel(state, msg)


@admin_router.callback_query(F.data == "a:subs")
async def cb_a_subs(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_subadmins_panel(callback, state, bot)


@admin_router.callback_query(F.data == "a:chs")
async def cb_a_chs(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_channels_panel(callback, state, bot)


@admin_router.callback_query(F.data == "a:ch:add")
async def cb_a_ch_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.add_channel)
    await state.update_data(channels_owner_id=None, channels_prefix="a")
    await callback.answer()
    text = _ADD_CHANNEL_HELP
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data="a:chs")]]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data == "a:ch:del")
async def cb_a_ch_del(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels()
    if not rows:
        await callback.answer("Дополнительных каналов нет.", show_alert=True)
        return
    await state.set_state(AdminStates.delete_channel)
    await callback.answer()
    text = "Выберите канал для удаления.\nОбязательный AmsterCheats удалить нельзя."
    kb = delete_keyboard(rows)
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("a:ch:d:"))
async def cb_a_ch_delete(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Канал не найден", show_alert=True)
        return
    deleted = await delete_channel_by_id(int(raw_id), bot)
    if deleted is None:
        await callback.answer("Канал не найден", show_alert=True)
        return
    data = await state.get_data()
    owner_id = data.get("channels_owner_id")
    prefix = str(data.get("channels_prefix") or "a")
    back = "sa:home" if prefix == "sa" else "a:home"
    await state.clear()
    await callback.answer(f"Удалён {deleted}")
    await show_channels_panel(
        callback,
        state,
        bot,
        owner_id=int(owner_id) if owner_id is not None else None,
        prefix=prefix,
        back_cb=back,
    )


@admin_router.callback_query(F.data.startswith("a:ch:m:"))
async def cb_a_ch_manage(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT * FROM channels WHERE id = ?", (int(raw_id),))
        row = await cursor.fetchone()
    finally:
        await db.close()
    if row is None or _row_get(row, "owner_id") is not None:
        await callback.answer("Не найден", show_alert=True)
        return
    channel_id = str(row["channel_id"])
    invite = _row_get(row, "invite_url")
    baseline = _row_get(row, "members_baseline")
    joined = await refresh_channel_joined(
        bot,
        channel_id,
        str(invite) if invite else None,
        int(baseline) if baseline is not None else None,
    )
    goal = _row_get(row, "subscriber_goal")
    paused = int(_row_get(row, "is_paused", 0) or 0)
    title = _row_get(row, "button_title") or channel_id
    text = (
        f"📢 Канал: {title}\n"
        f"ID: {channel_id}\n"
        f"Прогресс: {format_goal_progress(joined, goal)}\n"
        f"{'⏸ На паузе' if paused else '▶️ Активен'}"
    )
    await callback.answer()
    kb = channel_manage_keyboard(int(raw_id), prefix="a", paused=bool(paused))
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data == "a:ch:edit")
async def cb_a_ch_edit_pick(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels()
    if not rows:
        await callback.answer("Дополнительных каналов нет.", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал, чтобы изменить число подписок:"
    kb = edit_goal_keyboard(rows, prefix="a")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("a:ch:edit:"))
async def cb_a_ch_edit(callback: CallbackQuery, state: FSMContext) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    await state.set_state(AdminStates.wait_channel_goal_edit)
    await state.update_data(edit_channel_pk=int(raw_id), channels_prefix="a")
    await callback.answer()
    await notify(
        callback,
        "✏️ Новое число подписчиков (или «безлимит» / 0).\nОтмена — /cancel",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="« Назад", callback_data="a:ch:edit")]
            ]
        ),
    )


@admin_router.message(AdminStates.wait_channel_goal_edit, F.text, ~F.text.startswith("/"))
async def on_admin_channel_goal_edit(message: Message, state: FSMContext, bot: Bot) -> None:
    ok, goal, err = _parse_goal_text(message.text or "")
    if not ok:
        await message.answer(err)
        return
    data = await state.get_data()
    pk = data.get("edit_channel_pk")
    if not pk:
        await state.clear()
        return
    row = await update_channel_goal(int(pk), goal)
    if row is None:
        await state.clear()
        await message.answer("Канал не найден.")
        return
    channel_id = str(row["channel_id"])
    invite = _row_get(row, "invite_url")
    baseline = _row_get(row, "members_baseline")
    joined = await refresh_channel_joined(
        bot,
        channel_id,
        str(invite) if invite else None,
        int(baseline) if baseline is not None else None,
    )
    await state.clear()
    if goal is not None and joined >= int(goal):
        await purge_channel_everywhere(
            bot,
            channel_id,
            invite_url=str(invite) if invite else None,
            notify_joined=joined,
            notify_goal=int(goal),
            channel_pk=int(pk),
        )
        await message.answer("✅ Цель уже достигнута — канал удалён, уведомление отправлено.")
    else:
        await message.answer(
            f"Цель обновлена: {format_goal_progress(joined, goal)}"
        )
    await show_channels_panel(message, state, bot)


@admin_router.callback_query(F.data == "a:goal:u")
async def cb_a_goal_unlimited(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    channel = data.get("pending_channel")
    scope = data.get("channel_scope") or "global"
    if not channel:
        await callback.answer("Нет канала", show_alert=True)
        return
    await callback.answer("Без лимита")
    await state.update_data(pending_goal=None)
    if scope == "subadmin":
        await state.set_state(SubAdminStates.add_channel_title)
        text = (
            f"Канал {channel}.\n"
            "Отправьте название кнопки или «Имя канала»."
        )
        kb = title_keyboard("sa:addch")
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(
                    text, reply_markup=kb, link_preview_options=NO_LINK
                )
                await store_panel(state, callback.message)
                return
            except TelegramBadRequest:
                pass
        await notify(callback, text, reply_markup=kb)
        return
    await _ask_button_title(callback, state, str(channel), None)


@admin_router.callback_query(F.data == "a:title:default")
async def cb_a_title_default(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    channel = data.get("pending_channel")
    goal = data.get("pending_goal")
    scope = data.get("channel_scope") or "global"
    if not channel:
        await callback.answer("Нет канала", show_alert=True)
        return
    await callback.answer("Имя канала")
    goal_n = int(goal) if isinstance(goal, int) else None
    if scope == "subadmin":
        await _subadmin_append_pending_channel(
            callback, state, bot, str(channel), goal_n, button_title=None
        )
        return
    await _finish_add_global_channel(
        callback, state, bot, str(channel), goal_n, button_title=None
    )


@admin_router.callback_query(F.data == "a:ch:pause")
async def cb_a_ch_pause(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels()
    active = [r for r in rows if not int(_row_get(r, "is_paused", 0) or 0)]
    if not active:
        await callback.answer("Нет активных каналов", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал для паузы (не будет в проверке подписки):"
    kb = pause_keyboard(rows, resume=False)
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data == "a:ch:resume")
async def cb_a_ch_resume(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels()
    paused = [r for r in rows if int(_row_get(r, "is_paused", 0) or 0)]
    if not paused:
        await callback.answer("Нет каналов на паузе", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал, чтобы снова включить в проверку:"
    kb = pause_keyboard(rows, resume=True)
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("a:ch:p:"))
async def cb_a_ch_do_pause(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    name = await set_channel_paused(int(raw), True)
    if not name:
        await callback.answer("Не найден", show_alert=True)
        return
    await callback.answer(f"Пауза: {name}")
    await show_channels_panel(callback, state, bot)


@admin_router.callback_query(F.data.startswith("a:ch:r:"))
async def cb_a_ch_do_resume(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    name = await set_channel_paused(int(raw), False)
    if not name:
        await callback.answer("Не найден", show_alert=True)
        return
    await callback.answer(f"Включён: {name}")
    await show_channels_panel(callback, state, bot)


@admin_router.callback_query(F.data == "a:flood")
async def cb_a_flood(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    text = await flood_panel_text()
    kb = flood_keyboard()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text, reply_markup=kb, parse_mode=ParseMode.HTML, link_preview_options=NO_LINK
            )
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)


@admin_router.callback_query(F.data == "a:flood:toggle")
async def cb_a_flood_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    cfg = await get_flood_settings()
    new_val = "0" if cfg["flood_enabled"] else "1"
    await meta_set("flood_enabled", new_val)
    await callback.answer("Сохранено")
    await cb_a_flood(callback, state)


@admin_router.callback_query(F.data.startswith("a:flood:e:"))
async def cb_a_flood_edit_legacy(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer("Параметры фиксированы — только вкл/выкл.", show_alert=True)
    await cb_a_flood(callback, state)


@admin_router.callback_query(F.data == "a:exportdb")
async def cb_a_export_db(callback: CallbackQuery, bot: Bot) -> None:
    await callback.answer("Готовлю экспорт…")
    try:
        data, filename = await export_database_file()
        await bot.send_document(
            callback.from_user.id,
            BufferedInputFile(data, filename=filename),
            caption="💾 Экспорт базы AmsterBOT",
        )
    except Exception as exc:
        logger.warning("export db: %s", exc)
        await notify(callback, f"Не удалось выгрузить БД: {exc}")


@admin_router.callback_query(F.data == "a:stop")
async def cb_a_stop(callback: CallbackQuery) -> None:
    if callback.from_user.id != PRIMARY_ADMIN_ID:
        await callback.answer("Только для главного администратора", show_alert=True)
        return
    value = "0" if await meta_get("bot_stopped", "0") == "1" else "1"
    await meta_set("bot_stopped", value)
    await callback.answer("Бот снова отвечает всем" if value == "0" else "Бот остановлен для пользователей")


@admin_router.callback_query(F.data == "a:premium")
async def cb_a_premium(callback: CallbackQuery, state: FSMContext) -> None:
    await show_premium_panel(callback, state, "a")


@admin_router.callback_query(F.data == "a:premium:add")
async def cb_a_premium_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_premium_add)
    await callback.answer()
    await notify(callback, "Пришлите @username премиум-подписчика.")


@admin_router.callback_query(F.data == "a:premium:del")
async def cb_a_premium_del(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_premium_del)
    await callback.answer()
    await notify(callback, "Пришлите @username или ID для удаления премиума.")


@admin_router.callback_query(F.data == "a:premium:file")
async def cb_a_premium_file(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_premium_file)
    await callback.answer()
    await notify(callback, "Пришлите file_id файла. Повторная отправка переключит статус обратно на общий.")


@admin_router.callback_query(F.data == "a:support")
async def cb_a_support(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_support)
    await callback.answer()
    await notify(callback, "Пришлите @username аккаунта техподдержки.")


@admin_router.message(AdminStates.wait_premium_add, F.text)
async def on_a_premium_add(message: Message, state: FSMContext, bot: Bot) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    await set_premium_user(uid, label.lstrip("@") if label.startswith("@") else None, message.from_user.id)
    await state.clear()
    await message.answer(f"Премиум назначен: {label} на 30 дней.")
    await show_premium_panel(message, state, "a")


@admin_router.message(AdminStates.wait_premium_del, F.text)
async def on_a_premium_del(message: Message, state: FSMContext, bot: Bot) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    await remove_premium_user(uid)
    await state.clear()
    await message.answer(f"Премиум удалён: {label}")
    await show_premium_panel(message, state, "a")


@admin_router.message(AdminStates.wait_premium_file, F.text)
async def on_a_premium_file(message: Message, state: FSMContext, bot: Bot) -> None:
    file_hash = (message.text or "").strip()
    if not file_hash:
        await message.answer("Пришлите корректный file_id.")
        return
    value = await toggle_premium_file(file_hash)
    await state.clear()
    await message.answer("Файл теперь премиум." if value else ("Файл снова общий." if value is False else "Файл не найден."))
    await show_premium_panel(message, state, "a")


@admin_router.message(AdminStates.wait_support, F.text)
async def on_a_support(message: Message, state: FSMContext, bot: Bot) -> None:
    username = (message.text or "").strip().lstrip("@")
    if not USERNAME_RE.fullmatch(username):
        await message.answer("Нужен username Telegram без пробелов.")
        return
    await meta_set("support_username", username)
    await state.clear()
    await message.answer(f"Техподдержка назначена: @{username}")
    await show_admin_home(message, state, bot)


@admin_router.callback_query(F.data == "a:sub:add")
async def cb_a_sub_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.wait_sub_add)
    await callback.answer()
    text = (
        "Отправьте @username или ID пользователя.\n"
        "Он должен хотя бы раз нажать /start у бота.\n"
        "Отмена — /cancel"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data="a:subs")]]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("a:sub:i:"))
async def cb_a_sub_info(callback: CallbackQuery, state: FSMContext) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await get_sub_admin(int(raw))
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    uname = _row_get(row, "username")
    label = f"@{uname}" if uname else f"id {raw}"
    limit = int(_row_get(row, "file_limit", 0) or 0)
    used = int(_row_get(row, "files_count", 0) or 0)
    lim = "∞" if limit <= 0 else str(limit)
    await callback.answer()
    text = f"Субадмин {label}\nФайлы: {used}/{lim}"
    kb = subadmin_manage_keyboard(int(raw))
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("a:sub:d:"))
async def cb_a_sub_delete_uid(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    uid = int(raw)
    if await delete_sub_admin(uid):
        await callback.answer("Удалён")
    else:
        await callback.answer("Не субадмин", show_alert=True)
    await show_subadmins_panel(callback, state, bot)


@admin_router.callback_query(F.data.startswith("a:sub:l:"))
async def cb_a_sub_limit_uid(callback: CallbackQuery, state: FSMContext) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    uid = int(raw)
    row = await get_sub_admin(uid)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    uname = _row_get(row, "username")
    label = f"@{uname}" if uname else f"id {uid}"
    await state.update_data(pending_sub_uid=uid, pending_sub_label=label)
    await state.set_state(AdminStates.wait_sub_limit_value)
    await callback.answer()
    text = f"Лимит для {label}.\nПришлите число (0 = без лимита)."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data=f"a:sub:i:{uid}")]]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


# --- legacy callback aliases ---
@admin_router.callback_query(F.data == "admin:add")
async def cb_admin_add_legacy(callback: CallbackQuery, state: FSMContext) -> None:
    await cb_a_ch_add(callback, state)


@admin_router.callback_query(F.data == "admin:list")
async def cb_admin_list_legacy(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await show_channels_panel(callback, state, bot)


@admin_router.callback_query(F.data == "admin:del")
async def cb_admin_del_legacy(callback: CallbackQuery, state: FSMContext) -> None:
    await cb_a_ch_del(callback, state)


@admin_router.callback_query(F.data.startswith("delch:"))
async def cb_delete_channel_legacy(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw_id = callback.data.split(":", 1)[1]
    if not raw_id.isdigit():
        await callback.answer("Канал не найден", show_alert=True)
        return
    deleted = await delete_channel_by_id(int(raw_id), bot)
    if deleted is None:
        await callback.answer("Канал не найден", show_alert=True)
        return
    await state.clear()
    await callback.answer(f"Удалён {deleted}")
    await show_channels_panel(callback, state, bot)


# ===================== SUBADMIN =====================

async def _subadmin_append_pending_channel(
    event: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
    channel: str,
    goal: int | None,
    button_title: str | None = None,
) -> None:
    """Добавляет канал в общий пул субадмина (для всех его файлов)."""
    uid = event.from_user.id if event.from_user else None
    if uid is None:
        return
    await state.update_data(channels_owner_id=uid, channels_prefix="sa")
    ok, text = await insert_channel(
        channel,
        None,
        bot,
        subscriber_goal=goal,
        create_bot_invite=True,
        button_title=button_title,
        added_by=uid,
        owner_id=uid,
    )
    await state.clear()
    if isinstance(event, CallbackQuery):
        await notify(event, text)
        await show_channels_panel(
            event, state, bot, owner_id=uid, prefix="sa", back_cb="sa:home"
        )
        return
    await event.answer(text)
    await show_channels_panel(
        event, state, bot, owner_id=uid, prefix="sa", back_cb="sa:home"
    )


async def _subadmin_save_pending_file(
    message: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    data = await state.get_data()
    file_type = str(data.get("pending_file_type") or "")
    if not file_type:
        await state.clear()
        if isinstance(message, Message):
            await message.answer("Сессия сброшена. /admin")
        else:
            await notify(message, "Сессия сброшена. /admin")
        return
    uid = message.from_user.id if message.from_user else 0
    row = await get_sub_admin(uid)
    if row is None:
        await state.clear()
        return
    limit = int(row["file_limit"] or 0)
    used = int(row["files_count"] or 0)
    if limit > 0 and used >= limit:
        await state.clear()
        text = f"Лимит исчерпан ({used}/{limit})."
        if isinstance(message, Message):
            await message.answer(text)
        else:
            await notify(message, text)
        return

    channels = list(data.get("pending_channels") or [])
    try:
        file_hash = await save_content(
            file_type,
            file_id=str(data["pending_file_id"]) if data.get("pending_file_id") else None,
            caption=str(data["pending_caption"]) if data.get("pending_caption") else None,
            caption_html=str(data["pending_caption_html"]) if data.get("pending_caption_html") else None,
            source_chat_id=int(data["pending_source_chat_id"]) if data.get("pending_source_chat_id") else None,
            source_message_id=int(data["pending_source_message_id"]) if data.get("pending_source_message_id") else None,
            owner_id=uid,
            use_global_channels=False,
            extra_channel_meta=channels,
        )
        await bump_sub_admin_files(uid)
    except Exception as exc:
        logger.warning("Субадмин: не удалось сохранить (%s).", exc)
        if isinstance(message, Message):
            await message.answer("Не удалось создать ссылку.")
        else:
            await notify(message, "Не удалось создать ссылку.")
        return

    await state.clear()
    kind = "text" if file_type == "text" else "file"
    if isinstance(message, Message):
        await reply_with_share_link(message, bot, file_hash, kind)
        await show_subadmin_home(message, state, bot)
    else:
        await notify(message, f"Файл сохранён: {file_hash}")
        # share link
        try:
            username = await ensure_username(bot)
            url = f"https://t.me/{username}?start={file_hash}"
            await notify(message, f"Ссылка: {url}")
        except Exception:
            pass
        await show_subadmin_home(message, state, bot)


@subadmin_router.message(Command("cancel"))
async def sub_cmd_cancel(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_subadmin_home(message, state, bot)


@subadmin_router.message(Command("admin"))
@subadmin_router.message(CommandStart())
async def sub_cmd_admin(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    bot: Bot,
) -> None:
    await touch_user(message.from_user)
    payload = ""
    if command.args:
        payload = command.args.strip().split(maxsplit=1)[0]
    if payload and HASH_RE.fullmatch(payload):
        row = await get_file(payload)
        if row is None:
            await message.answer("Файл не найден")
            return
        try:
            gate = await deliver_or_gate(
                bot, message.chat.id, message.from_user.id, payload, row
            )
        except Exception as exc:
            logger.warning("Субадмин start deliver (%s).", exc)
            await message.answer("Не удалось отправить. Попробуйте позже.")
            return
        if gate is not None:
            text, keyboard = gate
            await message.answer(text, reply_markup=keyboard)
        return
    await state.clear()
    await show_subadmin_home(message, state, bot)


@subadmin_router.message(Command("get"))
async def sub_cmd_get(message: Message, command: CommandObject) -> None:
    file_hash = command_argument(command)
    if not file_hash or not HASH_RE.fullmatch(file_hash):
        await message.answer("Формат: /get file_id")
        return
    row = await get_file(file_hash)
    if row is None:
        await message.answer("Файл не найден.")
        return
    owner_id = _row_get(row, "owner_id")
    if owner_id is None or int(owner_id) != message.from_user.id:
        await message.answer("Доступна только статистика ваших файлов.")
        return
    await prune_completed_file_channels(message.bot, file_hash)
    text = await file_stats_text(
        file_hash, file_channels_only=True, bot=message.bot
    )
    await message.answer(text or "Файл не найден.", link_preview_options=NO_LINK)


@subadmin_router.callback_query(F.data == "sa:premium")
async def cb_sa_premium(callback: CallbackQuery, state: FSMContext) -> None:
    await show_premium_panel(callback, state, "sa")


@subadmin_router.callback_query(F.data == "sa:premium:add")
async def cb_sa_premium_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SubAdminStates.wait_premium_add)
    await callback.answer()
    await notify(callback, "Пришлите @username премиум-подписчика.")


@subadmin_router.callback_query(F.data == "sa:premium:del")
async def cb_sa_premium_del(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SubAdminStates.wait_premium_del)
    await callback.answer()
    await notify(callback, "Пришлите @username или ID для удаления премиума.")


@subadmin_router.callback_query(F.data == "sa:premium:file")
async def cb_sa_premium_file(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SubAdminStates.wait_premium_file)
    await callback.answer()
    await notify(callback, "Пришлите file_id файла. Повторная отправка переключит статус обратно на общий.")


@subadmin_router.callback_query(F.data == "sa:support")
async def cb_sa_support(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SubAdminStates.wait_support)
    await callback.answer()
    await notify(callback, "Пришлите @username аккаунта техподдержки.")


@subadmin_router.message(SubAdminStates.wait_premium_add, F.text)
async def on_sa_premium_add(message: Message, state: FSMContext) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    await set_premium_user(uid, label.lstrip("@") if label.startswith("@") else None, message.from_user.id)
    await state.clear()
    await message.answer(f"Премиум назначен: {label} на 30 дней.")
    await show_premium_panel(message, state, "sa")


@subadmin_router.message(SubAdminStates.wait_premium_del, F.text)
async def on_sa_premium_del(message: Message, state: FSMContext) -> None:
    uid, label = await resolve_user_ref(message, message.text or "")
    if uid is None:
        await message.answer(label)
        return
    await remove_premium_user(uid)
    await state.clear()
    await message.answer(f"Премиум удалён: {label}")
    await show_premium_panel(message, state, "sa")


@subadmin_router.message(SubAdminStates.wait_premium_file, F.text)
async def on_sa_premium_file(message: Message, state: FSMContext) -> None:
    file_hash = (message.text or "").strip()
    if not file_hash:
        await message.answer("Пришлите корректный file_id.")
        return
    value = await toggle_premium_file(file_hash)
    await state.clear()
    await message.answer("Файл теперь премиум." if value else ("Файл снова общий." if value is False else "Файл не найден."))
    await show_premium_panel(message, state, "sa")


@subadmin_router.message(SubAdminStates.wait_support, F.text)
async def on_sa_support(message: Message, state: FSMContext, bot: Bot) -> None:
    username = (message.text or "").strip().lstrip("@")
    if not USERNAME_RE.fullmatch(username):
        await message.answer("Нужен username Telegram без пробелов.")
        return
    await meta_set(f"support_username:{message.from_user.id}", username)
    await state.clear()
    await message.answer(f"Ваша техподдержка: @{username}")
    await show_subadmin_home(message, state, bot)


@subadmin_router.callback_query(F.data == "sa:home")
async def cb_sa_home(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await show_subadmin_home(callback, state, bot)


@subadmin_router.callback_query(F.data == "sa:addfile")
async def cb_sa_addfile(callback: CallbackQuery, state: FSMContext) -> None:
    row = await get_sub_admin(callback.from_user.id)
    if row is None:
        await callback.answer("Нет прав", show_alert=True)
        return
    limit = int(row["file_limit"] or 0)
    used = int(row["files_count"] or 0)
    if limit > 0 and used >= limit:
        await callback.answer(f"Лимит {used}/{limit}", show_alert=True)
        return
    await state.set_state(SubAdminStates.wait_file)
    await callback.answer()
    text = (
        "📁 Пришлите файл / фото / видео / текст для публикации.\n"
        "Каналы берутся из раздела «Каналы» вашего кабинета.\n"
        "Отмена — /cancel"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data="sa:home")]]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "sa:chs")
async def cb_sa_chs(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await show_channels_panel(
        callback,
        state,
        bot,
        owner_id=callback.from_user.id,
        prefix="sa",
        back_cb="sa:home",
    )


@subadmin_router.callback_query(F.data == "sa:ch:add")
async def cb_sa_ch_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SubAdminStates.add_channel)
    await state.update_data(
        channel_scope="subadmin",
        channels_owner_id=callback.from_user.id,
        channels_prefix="sa",
    )
    await callback.answer()
    text = _ADD_CHANNEL_HELP
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="« Назад", callback_data="sa:chs")]]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "sa:addch")
async def cb_sa_addch(callback: CallbackQuery, state: FSMContext) -> None:
    await cb_sa_ch_add(callback, state)


@subadmin_router.callback_query(F.data == "sa:ch:del")
async def cb_sa_ch_del(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels(callback.from_user.id)
    if not rows:
        await callback.answer("Дополнительных каналов нет.", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал для удаления.\nAmsterCheats удалить нельзя."
    kb = delete_keyboard(rows, prefix="sa")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "sa:ch:pause")
async def cb_sa_ch_pause(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels(callback.from_user.id)
    active = [r for r in rows if not int(_row_get(r, "is_paused", 0) or 0)]
    if not active:
        await callback.answer("Нет активных каналов", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал для паузы:"
    kb = pause_keyboard(rows, resume=False, prefix="sa")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "sa:ch:resume")
async def cb_sa_ch_resume(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels(callback.from_user.id)
    paused = [r for r in rows if int(_row_get(r, "is_paused", 0) or 0)]
    if not paused:
        await callback.answer("Нет каналов на паузе", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал, чтобы включить:"
    kb = pause_keyboard(rows, resume=True, prefix="sa")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


async def _sa_owned_channel(pk: int, user_id: int) -> sqlite3.Row | None:
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT * FROM channels WHERE id = ?", (pk,))
        row = await cursor.fetchone()
    finally:
        await db.close()
    if row is None:
        return None
    owner = _row_get(row, "owner_id")
    if owner is None or int(owner) != int(user_id):
        return None
    return row


@subadmin_router.callback_query(F.data.startswith("sa:ch:d:"))
async def cb_sa_ch_delete(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await _sa_owned_channel(int(raw_id), callback.from_user.id)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    deleted = await delete_channel_by_id(int(raw_id), bot)
    await callback.answer(f"Удалён {deleted or ''}")
    await show_channels_panel(
        callback, state, bot, owner_id=callback.from_user.id, prefix="sa", back_cb="sa:home"
    )


@subadmin_router.callback_query(F.data.startswith("sa:ch:p:"))
async def cb_sa_ch_do_pause(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await _sa_owned_channel(int(raw), callback.from_user.id)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    name = await set_channel_paused(int(raw), True)
    await callback.answer(f"Пауза: {name}")
    await show_channels_panel(
        callback, state, bot, owner_id=callback.from_user.id, prefix="sa", back_cb="sa:home"
    )


@subadmin_router.callback_query(F.data.startswith("sa:ch:r:"))
async def cb_sa_ch_do_resume(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw = callback.data.split(":")[-1]
    if not raw.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await _sa_owned_channel(int(raw), callback.from_user.id)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    name = await set_channel_paused(int(raw), False)
    await callback.answer(f"Включён: {name}")
    await show_channels_panel(
        callback, state, bot, owner_id=callback.from_user.id, prefix="sa", back_cb="sa:home"
    )


@subadmin_router.callback_query(F.data.startswith("sa:ch:m:"))
async def cb_sa_ch_manage(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await _sa_owned_channel(int(raw_id), callback.from_user.id)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    channel_id = str(row["channel_id"])
    invite = _row_get(row, "invite_url")
    baseline = _row_get(row, "members_baseline")
    joined = await refresh_channel_joined(
        bot,
        channel_id,
        str(invite) if invite else None,
        int(baseline) if baseline is not None else None,
    )
    goal = _row_get(row, "subscriber_goal")
    paused = int(_row_get(row, "is_paused", 0) or 0)
    title = _row_get(row, "button_title") or channel_id
    text = (
        f"📢 Канал: {title}\n"
        f"ID: {channel_id}\n"
        f"Прогресс: {format_goal_progress(joined, goal)}\n"
        f"{'⏸ На паузе' if paused else '▶️ Активен'}"
    )
    await callback.answer()
    kb = channel_manage_keyboard(int(raw_id), prefix="sa", paused=bool(paused))
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "sa:ch:edit")
async def cb_sa_ch_edit_pick(callback: CallbackQuery, state: FSMContext) -> None:
    rows = await list_channels(callback.from_user.id)
    if not rows:
        await callback.answer("Дополнительных каналов нет.", show_alert=True)
        return
    await callback.answer()
    text = "Выберите канал, чтобы изменить число подписок:"
    kb = edit_goal_keyboard(rows, prefix="sa")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data.startswith("sa:ch:edit:"))
async def cb_sa_ch_edit(callback: CallbackQuery, state: FSMContext) -> None:
    raw_id = callback.data.split(":")[-1]
    if not raw_id.isdigit():
        await callback.answer("Не найден", show_alert=True)
        return
    row = await _sa_owned_channel(int(raw_id), callback.from_user.id)
    if row is None:
        await callback.answer("Не найден", show_alert=True)
        return
    await state.set_state(SubAdminStates.wait_channel_goal_edit)
    await state.update_data(
        edit_channel_pk=int(raw_id),
        channels_owner_id=callback.from_user.id,
        channels_prefix="sa",
    )
    await callback.answer()
    await notify(
        callback,
        "✏️ Новое число подписчиков (или «безлимит» / 0).\nОтмена — /cancel",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="« Назад", callback_data="sa:ch:edit")]
            ]
        ),
    )


@subadmin_router.message(SubAdminStates.wait_channel_goal_edit, F.text, ~F.text.startswith("/"))
async def on_sa_channel_goal_edit(message: Message, state: FSMContext, bot: Bot) -> None:
    ok, goal, err = _parse_goal_text(message.text or "")
    if not ok:
        await message.answer(err)
        return
    data = await state.get_data()
    pk = data.get("edit_channel_pk")
    if not pk:
        await state.clear()
        return
    row = await _sa_owned_channel(int(pk), message.from_user.id)
    if row is None:
        await state.clear()
        await message.answer("Канал не найден.")
        return
    row = await update_channel_goal(int(pk), goal)
    if row is None:
        await state.clear()
        await message.answer("Канал не найден.")
        return
    channel_id = str(row["channel_id"])
    invite = _row_get(row, "invite_url")
    baseline = _row_get(row, "members_baseline")
    joined = await refresh_channel_joined(
        bot,
        channel_id,
        str(invite) if invite else None,
        int(baseline) if baseline is not None else None,
    )
    await state.clear()
    if goal is not None and joined >= int(goal):
        await purge_channel_everywhere(
            bot,
            channel_id,
            invite_url=str(invite) if invite else None,
            notify_joined=joined,
            notify_goal=int(goal),
            channel_pk=int(pk),
        )
        await message.answer("✅ Цель уже достигнута — канал удалён, уведомление отправлено.")
    else:
        await message.answer(f"Цель обновлена: {format_goal_progress(joined, goal)}")
    await show_channels_panel(
        message, state, bot, owner_id=message.from_user.id, prefix="sa", back_cb="sa:home"
    )


@subadmin_router.callback_query(F.data == "sa:done")
async def cb_sa_done(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer("Сохраняю…")
    await _subadmin_save_pending_file(callback, state, bot)


@subadmin_router.callback_query(F.data == "sa:reuse:y")
async def cb_sa_reuse_y(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prev = await get_owner_previous_channels(callback.from_user.id)
    await state.update_data(pending_channels=prev)
    await callback.answer("Каналы подставлены")
    await _subadmin_save_pending_file(callback, state, bot)


@subadmin_router.callback_query(F.data == "sa:reuse:n")
async def cb_sa_reuse_n(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(pending_channels=[])
    await state.set_state(SubAdminStates.wait_file_channels)
    await callback.answer()
    text = "Добавьте каналы для этого файла."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Добавить канал", callback_data="sa:addch")],
            [InlineKeyboardButton(text="Готово", callback_data="sa:done")],
        ]
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=kb, link_preview_options=NO_LINK)
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "a:goal:u")
async def cb_sa_goal_u(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    if data.get("channel_scope") != "subadmin":
        await callback.answer()
        return
    channel = data.get("pending_channel")
    if not channel:
        await callback.answer("Нет канала", show_alert=True)
        return
    await callback.answer("Без лимита")
    await state.update_data(pending_goal=None)
    await state.set_state(SubAdminStates.add_channel_title)
    text = f"Канал {channel}.\nОтправьте название кнопки или «Имя канала»."
    kb = title_keyboard("sa:chs")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text, reply_markup=kb, link_preview_options=NO_LINK
            )
            await store_panel(state, callback.message)
            return
        except TelegramBadRequest:
            pass
    await notify(callback, text, reply_markup=kb)


@subadmin_router.callback_query(F.data == "a:title:default")
async def cb_sa_title_default(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    if data.get("channel_scope") != "subadmin":
        await callback.answer()
        return
    channel = data.get("pending_channel")
    goal = data.get("pending_goal")
    if not channel:
        await callback.answer("Нет канала", show_alert=True)
        return
    await callback.answer("Имя канала")
    goal_n = int(goal) if isinstance(goal, int) else None
    await _subadmin_append_pending_channel(
        callback, state, bot, str(channel), goal_n, button_title=None
    )


async def _subadmin_begin_upload(
    message: Message,
    state: FSMContext,
    bot: Bot,
    *,
    file_type: str,
    file_id: str | None,
    caption: str | None,
    caption_html: str | None,
) -> None:
    row = await get_sub_admin(message.from_user.id)
    if row is None:
        await message.answer("Нет прав субадмина.")
        return
    limit = int(row["file_limit"] or 0)
    used = int(row["files_count"] or 0)
    if limit > 0 and used >= limit:
        await message.answer(
            f"Лимит исчерпан ({used}/{limit}). Обратитесь к главному админу."
        )
        return
    # Каналы общие у субадмина — при загрузке файла больше не спрашиваем.
    try:
        file_hash = await save_content(
            file_type,
            file_id=file_id,
            caption=caption,
            caption_html=caption_html,
            source_chat_id=message.chat.id,
            source_message_id=message.message_id,
            owner_id=message.from_user.id,
            use_global_channels=False,
            extra_channel_meta=None,
        )
        await bump_sub_admin_files(message.from_user.id)
    except Exception as exc:
        logger.warning("Субадмин: не удалось сохранить (%s).", exc)
        await message.answer("Не удалось создать ссылку.")
        return
    await state.clear()
    kind = "text" if file_type == "text" else "file"
    await reply_with_share_link(message, bot, file_hash, kind)
    await show_subadmin_home(message, state, bot)


@subadmin_router.message(F.content_type.in_({"document", "video", "photo"}))
async def sub_admin_file(message: Message, state: FSMContext, bot: Bot) -> None:
    current = await state.get_state()
    if current not in {None, SubAdminStates.wait_file.state}:
        return
    extracted = extract_file(message)
    if extracted is None:
        return
    file_id, file_type = extracted
    await touch_user(message.from_user)
    await _subadmin_begin_upload(
        message,
        state,
        bot,
        file_type=file_type,
        file_id=file_id,
        caption=plain_from_message_caption(message),
        caption_html=html_from_message_caption(message),
    )


@subadmin_router.message(SubAdminStates.add_channel, F.text, ~F.text.startswith("/"))
@subadmin_router.message(SubAdminStates.add_channel_resolve)
@subadmin_router.message(SubAdminStates.add_channel_goal, F.text, ~F.text.startswith("/"))
@subadmin_router.message(SubAdminStates.add_channel_title, F.text, ~F.text.startswith("/"))
async def sub_channel_flow(message: Message, state: FSMContext, bot: Bot) -> None:
    current = await state.get_state()
    if current == SubAdminStates.add_channel_title.state:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Пришлите название или нажмите «Имя канала».")
            return
        if len(title) > 60:
            title = title[:60]
        data = await state.get_data()
        channel = data.get("pending_channel")
        goal = data.get("pending_goal")
        if not channel:
            await message.answer("Начните заново.")
            return
        goal_n = int(goal) if isinstance(goal, int) else None
        await _subadmin_append_pending_channel(
            message, state, bot, str(channel), goal_n, button_title=title
        )
        return
    if current == SubAdminStates.add_channel_goal.state:
        ok, goal, err = _parse_goal_text(message.text or "")
        if not ok:
            await message.answer(err, reply_markup=goal_keyboard("sa:chs"))
            return
        data = await state.get_data()
        channel = data.get("pending_channel")
        if not channel:
            await message.answer("Начните добавление канала заново.")
            return
        await state.update_data(pending_goal=goal, channel_scope="subadmin")
        await state.set_state(SubAdminStates.add_channel_title)
        await message.answer(
            f"Канал {channel}.\nОтправьте название кнопки или нажмите «Имя канала».",
            reply_markup=title_keyboard("sa:chs"),
        )
        return

    if current == SubAdminStates.add_channel_resolve.state:
        channel = channel_from_forward(message)
        if channel is None and message.text and not message.text.startswith("/"):
            channel = normalize_channel(message.text.strip())
        if channel is None:
            await message.answer("Нужен пост или ID канала.")
            return
        ok_rights, reason = await bot_can_invite(bot, channel)
        if not ok_rights:
            await message.answer(reason)
            return
        await state.update_data(pending_channel=channel)
        await state.set_state(SubAdminStates.add_channel_goal)
        await message.answer(
            f"Канал {channel}.\nСколько подписчиков нужно?",
            reply_markup=goal_keyboard("sa:chs"),
        )
        return

    # add_channel
    if message.text and message.text.startswith("/"):
        return
    channel, invite = split_channel_and_invite(message.text or "") if message.text else (None, None)
    if channel is None:
        channel = channel_from_forward(message)
    if channel is None and invite:
        resolved = await try_resolve_channel(bot, None, invite)
        if resolved is None:
            await state.update_data(pending_invite=invite)
            await state.set_state(SubAdminStates.add_channel_resolve)
            await message.answer("Перешлите пост или ID канала.")
            return
        channel = resolved
    if channel is None:
        await message.answer(_ADD_CHANNEL_HELP)
        return
    ok_rights, reason = await bot_can_invite(bot, channel)
    if not ok_rights:
        await message.answer(reason)
        return
    await state.update_data(pending_channel=channel)
    await state.set_state(SubAdminStates.add_channel_goal)
    await message.answer(
        f"Канал {channel}.\nСколько подписчиков нужно?",
        reply_markup=goal_keyboard("sa:chs"),
    )


@subadmin_router.message(F.text, ~F.text.startswith("/"))
async def sub_admin_text_or_channels(message: Message, state: FSMContext, bot: Bot) -> None:
    current = await state.get_state()
    text = (message.text or "").strip()
    if not text:
        return
    await touch_user(message.from_user)

    # Файл добавляется автоматически при отправке в бота (вне FSM каналов).
    if current in {None, SubAdminStates.wait_file.state}:
        await _subadmin_begin_upload(
            message,
            state,
            bot,
            file_type="text",
            file_id=None,
            caption=plain_from_message_text(message),
            caption_html=html_from_message_text(message),
        )
        return


async def setup_admin_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Старт"),
                BotCommand(command="support", description="Поддержка"),
            ]
        )
    except Exception as exc:
        logger.warning("Не удалось установить команды по умолчанию (%s).", exc)

    commands = [
        BotCommand(command="start", description="Получить файл"),
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="get", description="Статистика файла"),
        BotCommand(command="ad", description="Рассылка поста"),
        BotCommand(command="support", description="Поддержка"),
        BotCommand(command="cancel", description="Отмена"),
    ]
    for admin_id in ADMIN_IDS:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as exc:
            logger.warning(
                "Предупреждение: не удалось установить команды админа %s (%s).",
                admin_id,
                exc,
            )

    sub_commands = [
        BotCommand(command="start", description="Старт"),
        BotCommand(command="admin", description="Кабинет партнёра"),
        BotCommand(command="get", description="Статистика своего файла"),
        BotCommand(command="support", description="Поддержка"),
        BotCommand(command="cancel", description="Отмена"),
    ]
    db = await db_conn()
    try:
        cursor = await db.execute("SELECT user_id FROM sub_admins")
        rows = await cursor.fetchall()
    finally:
        await db.close()
    for row in rows:
        try:
            await bot.set_my_commands(
                sub_commands,
                scope=BotCommandScopeChat(chat_id=int(row["user_id"])),
            )
        except Exception as exc:
            logger.warning(
                "Не удалось установить команды субадмина %s (%s).",
                row["user_id"],
                exc,
            )


def health_port() -> int | None:
    """Render и подобные хосты ждут HTTP на PORT, иначе считают сервис мёртвым."""
    raw = os.getenv("PORT")
    if raw and raw.isdigit():
        return int(raw)
    if os.getenv("RENDER") or os.getenv("SPACE_ID"):
        return 10000 if os.getenv("RENDER") else 7860
    return None


async def keep_health_server() -> None:
    port = health_port()
    if port is None:
        return

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=1.0)
        except Exception:
            pass
        body = b"ok"
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: 2\r\n"
            b"Connection: close\r\n\r\n"
            + body
        )
        try:
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "0.0.0.0", port)
    logger.info("Health-check слушает 0.0.0.0:%s", port)
    async with server:
        await server.serve_forever()


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Задайте BOT_TOKEN в переменных окружения")

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(protect_content=True))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(BotStopMiddleware())
    dp.callback_query.outer_middleware(BotStopMiddleware())
    # Порядок важен: сначала админы/субадмины, потом обычные пользователи.
    dp.include_router(admin_router)
    dp.include_router(subadmin_router)
    dp.include_router(router)
    health_task = asyncio.create_task(keep_health_server())
    try:
        me = await bot.get_me()
        await setup_admin_commands(bot)
        try:
            fixed = await refresh_goal_invites_unlimited(bot)
            if fixed:
                logger.info("Пересозданы invite без лимита: %s каналов", fixed)
        except Exception as exc:
            logger.warning("refresh_goal_invites_unlimited: %s", exc)
        db_label = (
            f"turso:{TURSO_DATABASE_URL}" if USE_TURSO else f"sqlite:{DB_PATH}"
        )
        logger.info("Бот @%s запущен (db=%s)", me.username, db_label)
        await dp.start_polling(bot)
    finally:
        health_task.cancel()
        try:
            await health_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        policy = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if policy is not None:
            asyncio.set_event_loop_policy(policy())
    asyncio.run(main())
