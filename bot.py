import asyncio
import html
import json
import logging
import os
import random
import re
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode

import aiosqlite
import requests
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    TelegramObject,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден в переменных окружения")

CHANNELS = ["@darinsight"]
CHANNEL_OPEN_STEPS = (
    "Чтобы открыть меню, добавь канал Таро @darinsight:\n"
    "1. Открой канал и нажми «Добавить в новости». "
    "Если видишь кнопку «Подписаться» — нажми её.\n"
    "2. Нажми кнопку ещё раз и выбери «Добавить в чаты».\n"
    "3. Вернись сюда и нажми «Я добавила канал»."
)
DB_PATH = "bot_data.db"
MINI_SPREAD_DAILY_LIMIT = 3  # бесплатных мини-раскладов в сутки
EXPRESS_PRICE = 990  # экспресс: голос 10–15 мин
ARCAN_PRICE = 399
PROFILE_PRICE = 5475
PAYMENT_RETURN_URL = os.getenv("PAYMENT_RETURN_URL", "https://t.me/Darinsight_bot").strip()
YOOMONEY_WALLET = os.getenv("YOOMONEY_WALLET", "").strip().replace(" ", "")
YOOMONEY_TOKEN = os.getenv("YOOMONEY_TOKEN", "").strip()
PAYMENT_DETAILS = os.getenv(
    "PAYMENT_DETAILS",
    "Реквизиты: напиши @taro_darinsight слово «экспресс» — пришлю карту/ссылку.\n"
    "После перевода вернись сюда и нажми «Я оплатил(а)».",
)
# Утреннее напоминание (час по Москве, 0–23)
DAILY_REMINDER_HOUR = int(os.getenv("DAILY_REMINDER_HOUR", "9") or "9")
DAILY_REMINDER_MINUTE = int(os.getenv("DAILY_REMINDER_MINUTE", "0") or "0")

# Короткое описание — страница бота и превью ссылки, до 120 символов.
BOT_SHORT_DESCRIPTION = (
    "Таро и психология. Бесплатно карта дня и мини-расклад. "
    "Экспресс голосом и консультация."
)
# Полное описание — пустой чат до Start, до 512 символов.
BOT_DESCRIPTION = (
    "Я Дарья. Здесь можно спокойно посмотреть на ситуацию через карты "
    "или записаться к психологу.\n\n"
    "Бесплатно — карта дня и мини-расклад.\n"
    "Быстро — экспресс по одной ситуации, ответ голосом за 24 часа.\n"
    "Глубже — аудио-расклад на 60 минут или консультация.\n\n"
    "Нажми Start, чтобы открыть меню."
)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))


class SQLiteStorage(BaseStorage):
    """Шаг анкеты хранится в bot_data.db и переживает перезапуск бота."""

    def _key(self, key: StorageKey) -> str:
        return (
            f"{key.bot_id}:{key.chat_id}:{key.user_id}:"
            f"{key.thread_id or 0}:{key.business_connection_id or ''}:{key.destiny}"
        )

    async def _ensure(self, db) -> None:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS fsm (
                key TEXT PRIMARY KEY,
                state TEXT,
                data TEXT NOT NULL DEFAULT '{}'
            )
        """)

    async def close(self) -> None:
        return None

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        async with aiosqlite.connect(DB_PATH) as db:
            await self._ensure(db)
            await db.execute(
                """
                INSERT INTO fsm (key, state, data) VALUES (?, ?, '{}')
                ON CONFLICT(key) DO UPDATE SET state = excluded.state
                """,
                (self._key(key), value),
            )
            await db.commit()

    async def get_state(self, key: StorageKey) -> str | None:
        async with aiosqlite.connect(DB_PATH) as db:
            await self._ensure(db)
            async with db.execute(
                "SELECT state FROM fsm WHERE key = ?",
                (self._key(key),),
            ) as cur:
                row = await cur.fetchone()
                return row[0] if row else None

    async def set_data(self, key: StorageKey, data) -> None:
        payload = json.dumps(dict(data), ensure_ascii=False)
        async with aiosqlite.connect(DB_PATH) as db:
            await self._ensure(db)
            await db.execute(
                """
                INSERT INTO fsm (key, state, data) VALUES (?, NULL, ?)
                ON CONFLICT(key) DO UPDATE SET data = excluded.data
                """,
                (self._key(key), payload),
            )
            await db.commit()

    async def get_data(self, key: StorageKey) -> dict:
        async with aiosqlite.connect(DB_PATH) as db:
            await self._ensure(db)
            async with db.execute(
                "SELECT data FROM fsm WHERE key = ?",
                (self._key(key),),
            ) as cur:
                row = await cur.fetchone()
        if not row or not row[0]:
            return {}
        try:
            loaded = json.loads(row[0])
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}


dp = Dispatcher(storage=SQLiteStorage())
scheduler = AsyncIOScheduler()


class AdminStates(StatesGroup):
    waiting_broadcast = State()
    waiting_schedule_text = State()
    waiting_schedule_time = State()
    waiting_lead_reply = State()


class LeadStates(StatesGroup):
    # расклад
    topic = State()
    urgency = State()
    request_text = State()
    # аркан / профиль — имя, потом дата
    client_name = State()
    client_birthdate = State()
    # психология / консультация
    consult_topic = State()
    consult_format = State()
    consult_text = State()
    # экспресс-расклад: ситуация → имя → дата → формат → оплата
    express_question = State()
    express_name = State()
    express_birthdate = State()
    express_format = State()
    express_payment = State()


class NyStates(StatesGroup):
    waiting_application = State()


# ================= РИЛС-ВОРОНКИ =================
# Ссылки для Инсты:
# https://t.me/Darinsight_bot?start=rels_trevoga
# https://t.me/Darinsight_bot?start=rels_otnosheniya
# https://t.me/Darinsight_bot?start=rels_vybor
REEL_LANDINGS = {
    "rels_trevoga": {
        "title": "тревога",
        "welcome": (
            "👋 Ты пришла из рилса про тревогу.\n\n"
            "Сначала добавь канал Таро — открою короткий мини-разбор "
            "и покажу, чем могу помочь дальше.\n\n"
            + CHANNEL_OPEN_STEPS
        ),
        "gift_intro": (
            "🕊 <b>Мини-разбор по теме «тревога»</b>\n\n"
            "Держи карту как точку опоры на сегодня:"
        ),
    },
    "rels_otnosheniya": {
        "title": "отношения",
        "welcome": (
            "👋 Ты пришла из рилса про отношения.\n\n"
            "Добавь канал Таро — открою мини-разбор по теме "
            "и варианты, как можно разобрать ситуацию глубже.\n\n"
            + CHANNEL_OPEN_STEPS
        ),
        "gift_intro": (
            "💕 <b>Мини-разбор по теме «отношения»</b>\n\n"
            "Держи карту как мягкую подсказку к ситуации:"
        ),
    },
    "rels_vybor": {
        "title": "выбор",
        "welcome": (
            "👋 Ты пришла из рилса про выбор / решение.\n\n"
            "Добавь канал Таро — открою мини-разбор "
            "и следующий шаг, если захочешь углубиться.\n\n"
            + CHANNEL_OPEN_STEPS
        ),
        "gift_intro": (
            "🧭 <b>Мини-разбор по теме «выбор»</b>\n\n"
            "Держи карту как ориентир, на что опереться:"
        ),
    },
}


# ================= БАЗА ДАННЫХ =================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at TEXT,
                last_activity TEXT,
                source TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS clicks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                button TEXT,
                clicked_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT,
                created_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                broadcast_id INTEGER,
                user_id INTEGER,
                message_id INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS scheduled (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT,
                send_at TEXT,
                status TEXT DEFAULT 'pending'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                first_name TEXT,
                source TEXT,
                topic TEXT,
                urgency TEXT,
                format TEXT,
                request_text TEXT,
                created_at TEXT,
                status TEXT DEFAULT 'new'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                yk_id TEXT UNIQUE,
                user_id INTEGER,
                username TEXT,
                first_name TEXT,
                amount_rub INTEGER,
                description TEXT,
                order_json TEXT,
                status TEXT DEFAULT 'pending',
                lead_id INTEGER,
                created_at TEXT
            )
        """)
        # миграция для старых БД
        try:
            await db.execute("ALTER TABLE users ADD COLUMN source TEXT")
        except Exception:
            pass
        try:
            await db.execute(
                "ALTER TABLE users ADD COLUMN daily_reminder INTEGER DEFAULT 0"
            )
        except Exception:
            pass
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ny_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                first_name TEXT,
                request_text TEXT,
                status TEXT DEFAULT 'awaiting_payment',
                payment_proof TEXT,
                payment_ack_sent INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ny_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        await db.commit()


async def add_user(user_id: int, username: str = None, first_name: str = None, source: str = None):
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, username, first_name, joined_at, last_activity, source)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_activity=excluded.last_activity,
                source=COALESCE(excluded.source, users.source)
        """, (user_id, username, first_name, now, now, source or None))
        await db.commit()


async def set_user_source(user_id: int, source: str):
    if not source:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET source = ? WHERE user_id = ?",
            (source, user_id)
        )
        await db.commit()


async def get_user_source(user_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT source FROM users WHERE user_id = ?",
            (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def log_click(user_id: int, button: str):
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO clicks (user_id, button, clicked_at) VALUES (?, ?, ?)",
            (user_id, button, now)
        )
        await db.commit()


async def count_clicks_today(user_id: int, button: str) -> int:
    today = datetime.now().strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT COUNT(*) FROM clicks
            WHERE user_id = ? AND button = ? AND clicked_at LIKE ?
            """,
            (user_id, button, f"{today}%"),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0


async def mini_spread_remaining(user_id: int) -> int:
    used = await count_clicks_today(user_id, "mini_spread")
    return max(0, MINI_SPREAD_DAILY_LIMIT - used)


async def is_daily_reminder_on(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT daily_reminder FROM users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])


async def set_daily_reminder(user_id: int, enabled: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET daily_reminder = ? WHERE user_id = ?",
            (1 if enabled else 0, user_id),
        )
        await db.commit()


async def list_daily_reminder_users() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id FROM users WHERE daily_reminder = 1"
        ) as cur:
            return [int(r[0]) for r in await cur.fetchall()]


async def list_daily_reminder_details(limit: int = 40) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT user_id, username, first_name, last_activity
            FROM users
            WHERE daily_reminder = 1
            ORDER BY last_activity DESC
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def count_daily_reminders() -> tuple[int, int]:
    """Возвращает (включено, всего пользователей)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE daily_reminder = 1"
        ) as cur:
            on = int((await cur.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(*) FROM users") as cur:
            total = int((await cur.fetchone())[0] or 0)
    return on, total


def daily_reminder_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🃏 Открыть карту дня", callback_data="card_of_day")],
        [InlineKeyboardButton(text="🌟 Гороскоп", callback_data="horoscope")],
        [InlineKeyboardButton(text="🔕 Не напоминать", callback_data="daily_reminder_off")],
    ])


async def save_lead(
    user_id: int,
    username: str | None,
    first_name: str | None,
    source: str | None,
    topic: str,
    urgency: str,
    format_choice: str,
    request_text: str,
) -> int:
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO leads (
                user_id, username, first_name, source,
                topic, urgency, format, request_text, created_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')
            """,
            (
                user_id,
                username,
                first_name,
                source,
                topic,
                urgency,
                format_choice,
                request_text,
                now,
            ),
        )
        await db.commit()
        return cur.lastrowid


def yoomoney_enabled() -> bool:
    return bool(YOOMONEY_WALLET and YOOMONEY_TOKEN)


def payments_enabled() -> bool:
    return yoomoney_enabled()


def h(value) -> str:
    return html.escape(str(value if value is not None else "—"))


class PaymentError(Exception):
    pass


def yoomoney_pay_url(amount: int, description: str, label: str) -> str:
    query = urlencode({
        "receiver": YOOMONEY_WALLET,
        "quickpay-form": "shop",
        "targets": description[:150],
        "sum": f"{amount:.2f}",
        "label": label,
        "successURL": PAYMENT_RETURN_URL,
    })
    return f"https://yoomoney.ru/quickpay/confirm.xml?{query}"


def _ym_history(label: str | None = None) -> dict:
    payload = {"type": "deposition", "records": "30", "details": "true"}
    if label:
        payload["label"] = label
    response = requests.post(
        "https://yoomoney.ru/api/operation-history",
        headers={
            "Authorization": f"Bearer {YOOMONEY_TOKEN}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=payload,
        timeout=20,
    )
    if response.status_code >= 400:
        raise PaymentError(response.text[:500])
    return response.json()


async def yoomoney_label_paid(label: str) -> bool:
    data = await asyncio.to_thread(_ym_history, label)
    for op in data.get("operations") or []:
        if str(op.get("label") or "") == label and op.get("status") == "success":
            return True
    return False


async def save_payment(
    yk_id: str,
    user,
    amount_rub: int,
    description: str,
    order: dict,
) -> None:
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO payments (
                yk_id, user_id, username, first_name,
                amount_rub, description, order_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                yk_id,
                user.id,
                user.username,
                user.first_name,
                amount_rub,
                description,
                json.dumps(order, ensure_ascii=False),
                now,
            ),
        )
        await db.commit()


async def get_payment(yk_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM payments WHERE yk_id = ?", (yk_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def list_pending_payments() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cutoff = (datetime.now() - timedelta(minutes=10)).isoformat()
        await db.execute(
            """
            UPDATE payments SET status = 'pending'
            WHERE status = 'processing' AND created_at < ?
            """,
            (cutoff,),
        )
        await db.commit()
        async with db.execute(
            "SELECT * FROM payments WHERE status = 'pending' ORDER BY id LIMIT 20"
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]


async def claim_payment(yk_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "UPDATE payments SET status = 'processing' WHERE yk_id = ? AND status = 'pending'",
            (yk_id,),
        )
        await db.commit()
        if cur.rowcount != 1:
            return None
        async with db.execute("SELECT * FROM payments WHERE yk_id = ?", (yk_id,)) as q:
            row = await q.fetchone()
            return dict(row) if row else None


async def set_payment_status(yk_id: str, status: str, lead_id: int | None = None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE payments SET status = ?, lead_id = COALESCE(?, lead_id) WHERE yk_id = ?",
            (status, lead_id, yk_id),
        )
        await db.commit()


def payment_kb(url: str, yk_id: str, cancel_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Оплатить", url=url)],
        [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"yk:{yk_id}")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)],
    ])


def paid_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="my_orders")],
        [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")],
        [InlineKeyboardButton(text="Написать", url="https://t.me/taro_darinsight")],
    ])


async def create_payment_offer(user, *, amount: int, description: str, order: dict, details: str, cancel_cb: str):
    order = {**order, "pay_provider": "yoomoney"}
    pay_id = str(uuid.uuid4())
    url = yoomoney_pay_url(amount, description, pay_id)
    await save_payment(pay_id, user, amount, description, order)
    text = (
        f"{details}\n\n"
        f"К оплате: <b>{amount} ₽</b>\n"
        "Нажми «Оплатить» — откроется ЮMoney. Можно картой или из кошелька. "
        "После оплаты заявка подтвердится сама, обычно в течение минуты.\n"
        "Если бот молчит — нажми «Проверить оплату»."
    )
    return text, payment_kb(url, pay_id, cancel_cb)


def success_text_for_order(order: dict, lead_id: int) -> str:
    product = order.get("product")
    if product == "express":
        deadline = express_deadline_str()
        return (
            f"✅ <b>Оплата прошла.</b> Заявка #{lead_id} принята.\n\n"
            f"Голосовой ответ на 10–15 минут будет готов "
            f"<b>до {deadline}</b> (в течение 24 часов).\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )
    if product == "arcan":
        return (
            f"✅ <b>Оплата прошла.</b> Заявка #{lead_id} на Аркан месяца принята.\n\n"
            "PDF пришлю в течение 24 часов.\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )
    if product == "profile":
        return (
            f"✅ <b>Оплата прошла.</b> Заявка #{lead_id} на Таро-профиль принята.\n\n"
            "PDF подготовлю и пришлю сюда в течение нескольких дней.\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )
    if product == "ny2027":
        return (
            f"✅ <b>Оплата прошла.</b> Заявка #{lead_id} принята.\n\n"
            "Расклад «Что взять с собой в 2027».\n"
            "Длительность: голосовое сообщение на 10–15 минут.\n"
            "Пришлю до 30 декабря.\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )
    return f"✅ <b>Оплата прошла.</b> Заявка #{lead_id} принята."


async def complete_if_pending(row: dict) -> str | None:
    claimed = await claim_payment(row["yk_id"])
    if not claimed:
        return None
    order = json.loads(claimed["order_json"])
    try:
        source = await get_user_source(claimed["user_id"])
        if order.get("product") == "ny2027":
            ny_id = int(order["ny_order_id"])
            ny_order = await get_ny_order(ny_id)
            if not ny_order:
                raise PaymentError("Заявка на расклад 2027 не найдена")
            if ny_order["status"] in ("paid", "answer_sent"):
                await set_payment_status(claimed["yk_id"], "succeeded")
                return success_text_for_order(order, ny_id)
            lead_id = await save_lead(
                user_id=claimed["user_id"],
                username=claimed["username"],
                first_name=claimed["first_name"],
                source=source,
                topic="Что взять с собой в 2027",
                urgency="Голос 10–15 минут · до 30 декабря",
                format_choice=f"Голос 10–15 минут · оплачено ЮMoney",
                request_text=order.get("request_text", "—"),
            )
            await set_ny_status(ny_id, "paid")
            await save_ny_proof(ny_id, f"ЮMoney {claimed['yk_id']}")
            await set_payment_status(claimed["yk_id"], "succeeded", lead_id)
            await notify_admin_ny(ny_id, "Оплата прошла, пришли голосовой расклад")
            return success_text_for_order(order, lead_id)
        urgency = order.get("urgency", "—")
        if order.get("product") == "express":
            urgency = f"До 24 часов · отвечу до {express_deadline_str()}"
        provider_name = "ЮMoney"
        lead_id = await save_lead(
            user_id=claimed["user_id"],
            username=claimed["username"],
            first_name=claimed["first_name"],
            source=source,
            topic=order.get("topic", "—"),
            urgency=urgency,
            format_choice=f"{order.get('format_choice', '—')} · оплачено {provider_name}",
            request_text=order.get("request_text", "—"),
        )
        await set_payment_status(claimed["yk_id"], "succeeded", lead_id)
    except Exception:
        logging.exception("Не удалось закрыть оплату %s", claimed["yk_id"])
        await set_payment_status(claimed["yk_id"], "pending")
        return None

    text = success_text_for_order(order, lead_id)
    from types import SimpleNamespace
    payer = SimpleNamespace(
        id=claimed["user_id"],
        username=claimed["username"],
        first_name=claimed["first_name"],
    )
    try:
        await notify_admin_lead(
            lead_id,
            payer,
            source,
            {
                "topic": order.get("topic"),
                "urgency": urgency,
                "format_choice": f"{order.get('format_choice')} · {provider_name} {claimed['yk_id']}",
            },
            order.get("request_text", "—"),
        )
    except Exception:
        logging.exception("Не удалось уведомить админа об оплате %s", claimed["yk_id"])
    return text


async def notify_payment_result(user_id: int, text: str) -> None:
    try:
        await bot.send_message(user_id, text, reply_markup=paid_menu_kb())
    except Exception:
        logging.exception("Не удалось сообщить об оплате %s", user_id)


async def poll_payments():
    if not payments_enabled():
        return
    try:
        rows = await list_pending_payments()
    except Exception:
        logging.exception("Не удалось прочитать платежи")
        return
    if not yoomoney_enabled():
        return
    for row in rows:
        try:
            paid = await yoomoney_label_paid(row["yk_id"])
        except Exception:
            logging.exception("ЮMoney не ответила по %s", row["yk_id"])
            continue
        if not paid:
            continue
        text = await complete_if_pending(row)
        if text:
            await notify_payment_result(row["user_id"], text)


# ================= ПОДПИСКА =================
async def check_subscriptions(user_id: int, *, fail_open: bool = False) -> bool:
    for channel in CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status not in ("member", "administrator", "creator"):
                return False
        except Exception:
            if fail_open:
                logging.exception("Не удалось проверить канал %s для %s", channel, user_id)
                continue
            return False
    return True


def get_subscribe_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Открыть канал @darinsight", url="https://t.me/darinsight")],
        [InlineKeyboardButton(text="✅ Я добавила канал", callback_data="check_sub")]
    ])


async def ask_to_add_channel(event: Message | CallbackQuery) -> None:
    if isinstance(event, CallbackQuery):
        await event.answer(
            "Сначала добавь канал @darinsight: «Добавить в новости», затем «Добавить в чаты»",
            show_alert=True,
        )
        if event.message:
            await event.message.answer(
                CHANNEL_OPEN_STEPS,
                reply_markup=get_subscribe_keyboard(),
            )
        return
    await event.answer(CHANNEL_OPEN_STEPS, reply_markup=get_subscribe_keyboard())


class ChannelGateMiddleware(BaseMiddleware):
    """После входа снова проверяет, что человек остался в канале."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None or user.id == ADMIN_ID:
            return await handler(event, data)

        if isinstance(event, Message):
            text = (event.text or "").strip()
            if text.startswith("/start"):
                return await handler(event, data)
        elif isinstance(event, CallbackQuery) and event.data == "check_sub":
            return await handler(event, data)

        subscribed = await check_subscriptions(user.id, fail_open=True)

        if subscribed:
            return await handler(event, data)

        if isinstance(event, (Message, CallbackQuery)):
            await ask_to_add_channel(event)
        return None


dp.message.outer_middleware(ChannelGateMiddleware())
dp.callback_query.outer_middleware(ChannelGateMiddleware())


def ny_offer_row() -> list[InlineKeyboardButton] | None:
    """Кнопка расклада 2027, пока набор открыт."""
    if not ny_orders_open():
        return None
    return [InlineKeyboardButton(
        text="✨ Что взять с собой в 2027",
        callback_data="ny_offer",
        style="primary",
    )]


def with_ny_offer(rows: list) -> list:
    row = ny_offer_row()
    if row:
        rows.insert(0, row)
    return rows


def after_value_kb(back_callback: str = "tarot_section"):
    """После бесплатной ценности — сначала экспресс, не сразу дорогой расклад."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Экспресс · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data=back_callback)]
    ])


def reel_gift_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Экспресс · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="🎴 В главное меню", callback_data="back_to_main")]
    ])


def lead_chooser_kb():
    """Выбор типа заявки с главного меню."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Экспресс-расклад · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="🎧 Аудио-расклад Таро · от 2500 ₽", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца · 399 ₽", callback_data="lead_arcan")],
        [InlineKeyboardButton(text="🪴 Консультация психолога · от 3000 ₽", callback_data="lead_consult")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_main")]
    ])


def express_format_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🎙 Голос 10–15 мин — {EXPRESS_PRICE} ₽",
            callback_data="express_fmt_voice",
        )],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")],
    ])


def express_deadline_str() -> str:
    """Срок ответа: сейчас + 24 часа, по МСК-стилю без таймзоны в тексте."""
    due = datetime.now() + timedelta(hours=24)
    return due.strftime("%d.%m в %H:%M")


# ================= КАРТА ДНЯ И ГОРОСКОП =================
def get_card_of_the_day():
    try:
        r = requests.get(
            "https://horoscopes.rambler.ru/taro/",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        soup = BeautifulSoup(r.text, "html.parser")
        card = soup.find("h2", string=lambda t: t and "Карта Таро сегодня" in t)
        if card:
            desc = card.find_next("p")
            return f"<b>{card.get_text(strip=True)}</b>\n\n{desc.get_text(strip=True) if desc else ''}"
    except Exception:
        pass
    return "🃏 Не удалось загрузить Карту Дня. Попробуйте позже."


zodiacs = {
    "aries": "♈ Овен", "taurus": "♉ Телец", "gemini": "♊ Близнецы",
    "cancer": "♋ Рак", "leo": "♌ Лев", "virgo": "♍ Дева",
    "libra": "♎ Весы", "scorpio": "♏ Скорпион", "sagittarius": "♐ Стрелец",
    "capricorn": "♑ Козерог", "aquarius": "♒ Водолей", "pisces": "♓ Рыбы"
}


def get_horoscope(sign: str):
    try:
        r = requests.get(
            f"https://horoscopes.rambler.ru/{sign}/",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        soup = BeautifulSoup(r.text, "html.parser")
        for sel in ["div.horoscope__text", "div.article__text", "p"]:
            for el in soup.select(sel):
                text = el.get_text(strip=True)
                if len(text) > 120:
                    return text[:1800]
    except Exception:
        pass
    return "😔 Не удалось загрузить гороскоп. Попробуйте позже."


# ================= КАРТЫ ДЛЯ МИНИ-РАСКЛАДОВ (78 карт) =================
TAROT_CARDS = [
    {
        "name": "Шут",
        "text": (
            "Сейчас хорошее время для начала — даже если маршрут ещё не ясен. "
            "Не обязательно знать все шаги заранее: иногда достаточно сделать первый и смотреть, что откликается. "
            "Эта карта про доверие к себе и лёгкость без наивности. "
            "Спроси себя: где я слишком долго жду «идеальных условий»? "
            "Позволь себе шагнуть — с любопытством, а не с требованием сразу всё сделать правильно."
        ),
    },
    {
        "name": "Маг",
        "text": (
            "У тебя уже есть ресурсы, чтобы начать: внимание, слова, навык, воля. "
            "Важно не ждать идеального момента, а собрать то, что есть, и направить в одну сторону. "
            "Маг говорит о ясном намерении — когда ты называешь, чего хочешь, энергия собирается. "
            "Полезно спросить: что я могу сделать уже сегодня, не откладывая? "
            "Действие маленькое, но осознанное сейчас сильнее больших планов «на потом»."
        ),
    },
    {
        "name": "Верховная Жрица",
        "text": (
            "Ответ уже есть внутри — просто ему нужно пространство, чтобы проявиться. "
            "Сейчас полезнее прислушаться к себе, чем собирать ещё больше чужих мнений. "
            "Жрица просит тишины: паузу, сон, дневник, медленную прогулку без телефона. "
            "Не торопи событие — неясность не всегда ошибка, иногда это созревание. "
            "Доверься тому, что чувствуешь телом, даже если умом ещё нет готовой формулировки."
        ),
    },
    {
        "name": "Императрица",
        "text": (
            "Сейчас важно питающее: тело, отдых, творчество, тёплый контакт с собой и близкими. "
            "Когда ты заботишься о себе без чувства вины, ситуация начинает смягчаться. "
            "Императрица — про рост и созревание: не всё нужно форсировать. "
            "Спроси: что меня наполняет, а что опустошает? "
            "Дай пространству созреть — щедрость к себе открывает больше, чем контроль."
        ),
    },
    {
        "name": "Император",
        "text": (
            "Полезно навести порядок и обозначить границы — свои и чужие. "
            "Не обязательно контролировать всё: достаточно понять, за что ты реально отвечаешь. "
            "Император даёт опору через структуру: сроки, правила, ясное «да» и «нет». "
            "Где сейчас хаос, потому что нет рамки? "
            "Собери каркас — и внутри станет спокойнее действовать."
        ),
    },
    {
        "name": "Иерофант",
        "text": (
            "Посмотри, какие правила и установки ты несёшь из прошлого. "
            "Какие из них поддерживают, а какие уже жмут и мешают жить по-своему? "
            "Иерофант — про учение, традицию и поиск смысла в проверенных формах. "
            "Иногда помогает наставник, книга, сообщество — не всё нужно изобретать с нуля. "
            "Выбери, чему доверяешь осознанно, а не по привычке."
        ),
    },
    {
        "name": "Влюблённые",
        "text": (
            "Сейчас важный выбор — не только внешний, но и внутренний. "
            "Обрати внимание, что для тебя по-настоящему ценно, а что только «надо». "
            "Карта про согласие сердца и ума: решение держится, когда ты честна с собой. "
            "В отношениях — про взаимность и ясный разговор. "
            "Спроси: если бы никто не оценивал — что бы я выбрала?"
        ),
    },
    {
        "name": "Колесница",
        "text": (
            "Ты уже в движении — важно не рассеиваться. "
            "Собери волю и держи направление туда, куда действительно хочешь прийти. "
            "Колесница про дисциплину без жестокости к себе: фокус, а не хаотичный напор. "
            "Если тянет в разные стороны — назови главную цель на ближайшее время. "
            "Победа здесь — в умении вести себя, а не в том, чтобы всех обогнать."
        ),
    },
    {
        "name": "Сила",
        "text": (
            "У тебя достаточно внутренней силы — она мягкая, а не давящая. "
            "Сейчас лучше работают терпение, тепло и бережный контакт с собой, чем усилие через страх. "
            "Сила — про укрощение тревоги без насилия над чувствами. "
            "Можно признать импульс (злость, страх, желание) и не отдавать ему руль. "
            "Спокойствие здесь — не слабость, а зрелая власть над своей реакцией."
        ),
    },
    {
        "name": "Отшельник",
        "text": (
            "Тебе нужно немного времени наедине с собой. "
            "Ответы уже есть, но снаружи слишком много шума, чтобы их услышать. "
            "Отшельник просит честного разговора с собой — без роли «удобной» для других. "
            "Это не бегство, а пауза, чтобы увидеть путь яснее. "
            "Убавь лишние разговоры и советы — и свет внутри станет заметнее."
        ),
    },
    {
        "name": "Колесо Фортуны",
        "text": (
            "Ситуация входит в новый виток — не всё зависит только от тебя. "
            "Иногда полезнее наблюдать и быть готовой к повороту, чем цепляться за старую позицию. "
            "Колесо напоминает: цикл меняется, и это естественно. "
            "Где ты сопротивляешься перемене, которая уже началась? "
            "Используй движение как окно возможностей, а не как повод для паники."
        ),
    },
    {
        "name": "Справедливость",
        "text": (
            "Сейчас важно быть честной с собой и с фактами. "
            "Посмотри спокойно: что ты даёшь, что получаешь, где перекос. "
            "Справедливость — про последствия и равновесие, без самобичевания. "
            "Признай свою долю — и станет легче привести дело к ясному итогу. "
            "Решение, принятое «по правде», даёт больше покоя, чем удобная полуправда."
        ),
    },
    {
        "name": "Повешенный",
        "text": (
            "Иногда полезно остановиться и посмотреть на всё с другой стороны. "
            "То, что казалось тупиком, может оказаться паузой перед новым взглядом. "
            "Повешенный просит отпустить контроль там, где он уже не помогает. "
            "Не торопи исход — смысл проявляется, когда ты перестаёшь давить. "
            "Спроси: чему меня учит эта вынужденная остановка?"
        ),
    },
    {
        "name": "Смерть",
        "text": (
            "Один этап уже завершается — это не конец тебя, а смена формы. "
            "Чем спокойнее ты признаешь, что отжило, тем легче освобождается место новому. "
            "Карта про прощание без драмы: роль, сценарий, привычку, ожидание. "
            "Грусть здесь уместна — и рядом с ней уже есть пространство для следующего шага. "
            "Отпусти то, что держишь только из страха пустоты."
        ),
    },
    {
        "name": "Умеренность",
        "text": (
            "Сейчас важны не крайности, а ритм и середина. "
            "Маленькие шаги и терпеливое смешение противоположностей дают больше, чем рывок. "
            "Умеренность — про исцеление через дозированность: меньше/больше, быстрее/медленнее. "
            "Где ты качаешься между «всё» и «ничего»? "
            "Собери мягкий режим — и напряжение начнёт спадать."
        ),
    },
    {
        "name": "Дьявол",
        "text": (
            "Обрати внимание, за что ты держишься сильнее, чем нужно. "
            "Иногда то, что казалось опорой, уже стало цепью: привычка, зависимость, страх отказа. "
            "Дьявол просит назвать привязанность честно — без стыда, с ясностью. "
            "Свобода начинается с признания: «я выбираю это снова — почему?» "
            "Ты можешь ослабить хватку. Не обязательно рвать всё сразу — достаточно первого осознанного шага."
        ),
    },
    {
        "name": "Башня",
        "text": (
            "Что-то старое рушится, чтобы освободить место правде. "
            "Это может быть резко и неприятно — и всё же часто именно так приходит ясность. "
            "Башня снимает иллюзию, на которой держалась конструкция. "
            "Не пытайся склеить то, что уже не живое. "
            "После обвала можно строить на реальном фундаменте — медленно, но честно."
        ),
    },
    {
        "name": "Звезда",
        "text": (
            "У тебя уже есть внутренний свет и надежда — даже если кажется, что её мало. "
            "После шторма важно бережно поддерживать восстановление: вода, сон, мягкие слова себе. "
            "Звезда — про исцеление без спектакля. "
            "Делись теплом дозированно и принимай поддержку. "
            "Держи курс на то, что питает душу — маленькие ритуалы заботы сейчас работают сильно."
        ),
    },
    {
        "name": "Луна",
        "text": (
            "Сейчас многое не до конца ясно — и это нормально. "
            "Не торопись с выводами: отличай интуицию от тревожной фантазии. "
            "Луна просит идти медленно сквозь туман, опираясь на ощущения тела. "
            "Сны, сомнения, двойственность — часть процесса, а не сигнал «всё плохо». "
            "Дай себе время, пока контуры ситуации станут чётче."
        ),
    },
    {
        "name": "Солнце",
        "text": (
            "Есть повод порадоваться и признать: уже получается. "
            "Даже маленькие успехи имеют значение — их важно замечать, а не обесценивать. "
            "Солнце возвращает тепло, ясность и простую прямоту. "
            "Можно показывать себя без лишней маски. "
            "Позволь себе радость — она тоже ресурс, а не «награда за идеальность»."
        ),
    },
    {
        "name": "Суд",
        "text": (
            "Пришло время честно посмотреть на себя и сделать выводы. "
            "Это не про осуждение, а про пробуждение: что уже готово измениться. "
            "Суд зовёт к обновлению — простить прошлое и услышать внутренний призыв. "
            "Какой старый сценарий ты больше не хочешь повторять? "
            "Ответ «да» себе открывает дорогу к новому этапу."
        ),
    },
    {
        "name": "Мир",
        "text": (
            "Один цикл завершается гармонично. "
            "Ты уже прошла важный этап — можно позволить себе это признать и выдохнуть. "
            "Мир — про целостность: опыт интегрирован, и появляется чувство дома в себе. "
            "Закрой главу без спешки открывать следующую. "
            "Поблагодари путь — и двигайся дальше с ощущением завершённости."
        ),
    },
    {
        "name": "Туз Жезлов",
        "text": (
            "Появилась искра — желание начать, зажечь, попробовать. "
            "Даже небольшой шаг в сторону того, что тебя оживляет, уже имеет значение. "
            "Не гаси импульс сомнениями «а вдруг не получится». "
            "Сейчас важна энергия намерения, а не идеальный план. "
            "Зажги начало — и смотри, куда потянет огонь."
        ),
    },
    {
        "name": "2 Жезлов",
        "text": (
            "Ты на пороге выбора: куда направить силу дальше. "
            "Полезно посмотреть шире, чем на сегодняшний день, и представить желаемую картину. "
            "Двойка жезлов — про планирование без застревания в фантазиях. "
            "Сравни варианты честно: где рост, а где только привычка. "
            "Выбери направление — и сделай один конкретный шаг туда."
        ),
    },
    {
        "name": "3 Жезлов",
        "text": (
            "То, что ты начала, уже набирает ход. "
            "Можно немного подождать и наблюдать, как развивается процесс, — без тревожной суеты. "
            "Тройка жезлов про расширение горизонта: то, что посеяно, начинает отвечать. "
            "Держи курс и доверяй времени. "
            "Проверь: не мешаю ли я росту постоянными правками на ходу?"
        ),
    },
    {
        "name": "4 Жезлов",
        "text": (
            "Есть повод почувствовать опору и «я на своём месте». "
            "Даже небольшая радость, праздник, тёплый дом или поддержка круга сейчас важны. "
            "Четвёрка жезлов — про стабильность в живом, тёплом смысле. "
            "Заметь, что уже создано, и позволь себе это отпраздновать. "
            "Опора рядом — можно на неё опереться."
        ),
    },
    {
        "name": "5 Жезлов",
        "text": (
            "Есть напряжение, спор или стол стол мнений. "
            "Не обязательно побеждать: иногда важнее понять, в чём настоящее разногласие. "
            "Пятёрка жезлов учит выдерживать конфликт без разрушения связи. "
            "Назови свою позицию спокойно и слушай другую. "
            "Соревнование можно превратить в уточнение границ и интересов."
        ),
    },
    {
        "name": "6 Жезлов",
        "text": (
            "Ты уже чего-то достигла — можно это признать. "
            "Даже если внутри звучит «ещё недостаточно», внешний или внутренний успех реален. "
            "Шестёрка жезлов про видимость результата и поддержку. "
            "Позволь себе принять признание — своё или чужое. "
            "Закрепи победу: что сработало и что стоит повторить?"
        ),
    },
    {
        "name": "7 Жезлов",
        "text": (
            "Тебе важно отстоять своё — ценности, границы, выбор. "
            "Не обязательно бороться со всеми: достаточно ясно понимать, за что ты стоишь. "
            "Семёрка жезлов про мужество держать позицию под давлением. "
            "Где ты сдаёшь себя слишком легко? "
            "Защищай важное спокойно и последовательно — это тоже сила."
        ),
    },
    {
        "name": "8 Жезлов",
        "text": (
            "Всё начинает двигаться быстрее — хорошее время для решений, которые откладывала. "
            "Сообщения, возможности, события могут прийти плотно. "
            "Восьмёрка жезлов про скорость без хаоса: выбирай главное и действуй. "
            "Не распыляйся на десять направлений сразу. "
            "Лови момент — и делай шаг, пока окно открыто."
        ),
    },
    {
        "name": "9 Жезлов",
        "text": (
            "Ты уже многое прошла и держишься — это видно. "
            "Важно не только защищаться, но и замечать, где контроль можно чуть ослабить. "
            "Девятка жезлов про усталость бойца и осторожную надежду. "
            "Отдых не отменяет стойкость. "
            "Береги силы: ты близко к завершению этого этапа."
        ),
    },
    {
        "name": "10 Жезлов",
        "text": (
            "На тебе много ответственности — возможно, больше, чем нужно. "
            "Посмотри, что из этого действительно твоё, а что можно отдать, делегировать или отложить. "
            "Десятка жезлов про перегруз и честный разбор ноши. "
            "Ты не обязана нести всё одна. "
            "Сложи часть груза — и дыхание станет свободнее."
        ),
    },
    {
        "name": "Паж Жезлов",
        "text": (
            "Появилось любопытство и желание попробовать что-то новое. "
            "Можно исследовать без давления «сразу должно получиться». "
            "Паж жезлов — про искру ученичества и живой интерес. "
            "Позволь себе черновик, эксперимент, первый неидеальный шаг. "
            "Радость открытия сейчас важнее оценки результата."
        ),
    },
    {
        "name": "Рыцарь Жезлов",
        "text": (
            "Есть энергия и жар действовать — важно не сжечь её всю сразу. "
            "Направь огонь в одно понятное русло, а не во все стороны. "
            "Рыцарь жезлов страстен и смел, но нуждается в руле. "
            "Спроси: куда именно я скачу — и зачем? "
            "Смелость + фокус = движение, о котором не пожалеешь."
        ),
    },
    {
        "name": "Королева Жезлов",
        "text": (
            "Ты в контакте со своей силой и теплом — это чувствуется. "
            "Когда опираешься на себя, рядом с тобой другим тоже становится легче. "
            "Королева жезлов — про харизму без натуги и уверенность без жестокости. "
            "Не прячь свет, чтобы «не выделяться». "
            "Будь собой заметно и тепло — это твоя естественная власть."
        ),
    },
    {
        "name": "Король Жезлов",
        "text": (
            "У тебя есть видение и способность вести — себя или процесс. "
            "Сейчас важно не только зажигать, но и удерживать направление. "
            "Король жезлов сочетает вдохновение с ответственностью. "
            "Прими решение и будь последовательна. "
            "Твоя ясность цели может стать опорой для других — и для тебя самой."
        ),
    },
    {
        "name": "Туз Кубков",
        "text": (
            "Появилось новое чувство или эмоциональный импульс — мягкий, живой. "
            "Можно позволить себе его почувствовать, не торопясь с ярлыками и выводами. "
            "Туз кубков — про открытие сердца и свежую волну. "
            "Не анализируй чувство сразу насмерть. "
            "Просто заметь: что во мне отозвалось — и что этому нужно?"
        ),
    },
    {
        "name": "2 Кубков",
        "text": (
            "Важен контакт и взаимность — равный обмен теплом и вниманием. "
            "Посмотри на отношения: есть ли место честности с обеих сторон? "
            "Двойка кубков про встречу, союз, примирение. "
            "Если перекос — назови его бережно. "
            "Близость растёт там, где оба выбирают быть видимыми."
        ),
    },
    {
        "name": "3 Кубков",
        "text": (
            "Есть повод разделить радость или поддержку с другими. "
            "Даже короткое тёплое общение с близкими может дать силы. "
            "Тройка кубков — про круг, праздник, «мы вместе». "
            "Не изолируйся, если душа просит компании. "
            "Позволь себе быть в поле лёгкости и дружбы."
        ),
    },
    {
        "name": "4 Кубков",
        "text": (
            "Возможно, ты немного закрылась или не замечаешь, что уже есть. "
            "Скука, апатия, отказ от предложения — сигнал посмотреть вокруг спокойнее. "
            "Четвёрка кубков просит: не всё лишнее, что кажется лишним. "
            "Иногда дар стоит рядом, а взгляд ушёл внутрь обиды. "
            "Подними глаза — и проверь, от чего ты отказалась по инерции."
        ),
    },
    {
        "name": "5 Кубков",
        "text": (
            "Есть грусть или сожаление — важно признать это чувство. "
            "И рядом уже есть то, что осталось: опоры, люди, возможности. "
            "Пятёрка кубков учит горевать, не исчезая в потере. "
            "Поплачь то, что нужно — и повернись к тому, что ещё живо. "
            "Ты не обязана делать вид, что «всё нормально», но и не обязана жить только в разбитом."
        ),
    },
    {
        "name": "6 Кубков",
        "text": (
            "Всплывают воспоминания, старые чувства, ностальгия или детская часть. "
            "Можно посмотреть на них с теплом, не застревая в прошлом. "
            "Шестёрка кубков — про нежность, простоту, исцеление через доброе. "
            "Что из прошлого стоит вернуть как ресурс — а что оставить там? "
            "Позволь себе мягкость без регресса."
        ),
    },
    {
        "name": "7 Кубков",
        "text": (
            "Много вариантов, фантазий и «а что если». "
            "Полезно отделить реальное от красивой картинки в голове. "
            "Семёрка кубков предупреждает о рассеянности выбора. "
            "Выпиши варианты и отметь, что можно проверить действием. "
            "Один ясный шаг важнее десяти блестящих иллюзий."
        ),
    },
    {
        "name": "8 Кубков",
        "text": (
            "Что-то уже не наполняет — даже если снаружи «всё прилично». "
            "Возможно, пришло время двигаться дальше, даже если это непросто. "
            "Восьмёрка кубков про честный уход от опустошающего. "
            "Ты имеешь право искать более глубокий смысл. "
            "Прощание здесь — акт заботы о себе, а не предательство."
        ),
    },
    {
        "name": "9 Кубков",
        "text": (
            "Есть удовлетворение и ощущение «мне хорошо» — его можно закрепить. "
            "Позволь себе насладиться достигнутым без чувства вины. "
            "Девятка кубков — про исполнение желания и телесный комфорт. "
            "Заметь, чего ты хотела — и что уже сбылось. "
            "Празднуй тихо и бережно: радость тоже нужно удерживать вниманием."
        ),
    },
    {
        "name": "10 Кубков",
        "text": (
            "Есть гармония, близость и чувство «мы» — важно беречь созданное. "
            "Десятка кубков про эмоциональный дом и устойчивое тепло. "
            "Не считай это само собой разумеющимся. "
            "Вложи немного внимания в то, что уже дорого. "
            "Счастье здесь — в простых совместных моментах, а не в идеале."
        ),
    },
    {
        "name": "Паж Кубков",
        "text": (
            "Появилась мягкость, открытость, творческий или сердечный импульс. "
            "Можно быть чуть более чувствительной — это не слабость. "
            "Паж кубков — про нежные начинания в чувствах. "
            "Не стыдись робкого «мне важно». "
            "Дай этому ростку воду: внимание, дневник, маленький жест заботы."
        ),
    },
    {
        "name": "Рыцарь Кубков",
        "text": (
            "Есть романтический или эмоциональный порыв — красивый и сильный. "
            "Важно не идеализировать: смотри и на чувство, и на реальность человека/ситуации. "
            "Рыцарь кубков ведёт сердцем — и нуждается в земле. "
            "Спроси: я влюблена в человека или в образ? "
            "Чувство ценно, когда оно встречается с правдой."
        ),
    },
    {
        "name": "Королева Кубков",
        "text": (
            "Ты в контакте со своими чувствами и умеешь поддерживать — сейчас это сила. "
            "Королева кубков держит эмоциональное поле бережно и глубоко. "
            "Не забывай при этом наполнять себя. "
            "Эмпатия без границ истощает. "
            "Будь рядом с другими — и оставайся рядом с собой."
        ),
    },
    {
        "name": "Король Кубков",
        "text": (
            "Есть эмоциональная зрелость и спокойствие даже в волнах. "
            "Ты можешь быть опорой для себя и для других, не теряя ясности. "
            "Король кубков чувствует глубоко — и не тонет. "
            "Не подавляй чувство, а веди его. "
            "Зрелость здесь — в праве на эмоцию без потери себя."
        ),
    },
    {
        "name": "Туз Мечей",
        "text": (
            "Появилась ясность — как клинок, который разрезает туман. "
            "Можно сказать правду себе или другому — и от этого станет легче. "
            "Туз мечей про новый умственный импульс, идею, честное слово. "
            "Не бойся ясности: она освобождает. "
            "Назови вещи своими именами — мягко, но точно."
        ),
    },
    {
        "name": "2 Мечей",
        "text": (
            "Ты в паузе и пока не хочешь выбирать — и это тоже информация. "
            "Иногда полезно признать: решение ещё не созрело. "
            "Двойка мечей — про защиту через «закрытые глаза». "
            "Спроси: чего я избегаю увидеть? "
            "Когда будешь готова — сними повязку и посмотри на оба варианта без спешки."
        ),
    },
    {
        "name": "3 Мечей",
        "text": (
            "Есть боль, разочарование или укол правды — дай себе время это прожить. "
            "Не застревай навсегда, но и не обесценивай рану. "
            "Тройка мечей учит горевать ясно, а не в хаосе самообвинений. "
            "Боль говорит о важности. "
            "Поддержи себя так, как поддержала бы близкую: теплом и честностью."
        ),
    },
    {
        "name": "4 Мечей",
        "text": (
            "Тебе нужен отдых и пауза — не обязательно решать всё прямо сейчас. "
            "Четвёрка мечей — про восстановление нервной системы. "
            "Сон, тишина, меньше стимулов — это тоже работа. "
            "Если продолжать в том же темпе, ясность только уйдёт дальше. "
            "Остановись осознанно — чтобы потом двигаться точнее."
        ),
    },
    {
        "name": "5 Мечей",
        "text": (
            "Есть конфликт или ощущение, что кто-то «выиграл» ценой отношений. "
            "Полезно спросить: стоит ли продолжать эту борьбу? "
            "Пятёрка мечей про токсичную победу и последствия слов. "
            "Иногда лучше выйти из поля боя, чем доказывать правоту. "
            "Сохрани достоинство — своё и чужое, где возможно."
        ),
    },
    {
        "name": "6 Мечей",
        "text": (
            "Ты уже двигаешься от старого к новому — процесс идёт, даже если медленно. "
            "Шестёрка мечей — про переход, дорогу к более спокойным водам. "
            "Не требуй от себя мгновенного «уже хорошо». "
            "Переезд внутри занимает время. "
            "Доверься движению: ты уходишь туда, где станет яснее и тише."
        ),
    },
    {
        "name": "7 Мечей",
        "text": (
            "Возможно, ты что-то не договариваешь — себе или другим — или избегаешь прямого разговора. "
            "Честность с собой сейчас поможет больше, чем ловкий обход. "
            "Семёрка мечей про стратегии, скрытность и усталость от масок. "
            "Где ты экономишь правду? "
            "Верни себе прозрачность хотя бы в одном важном месте."
        ),
    },
    {
        "name": "8 Мечей",
        "text": (
            "Кажется, что выхода нет — но ограничения часто сидят в голове и в привычном страхе. "
            "Один маленький шаг уже может изменить ощущение клетки. "
            "Восьмёрка мечей — про замороженность и самосвязывание. "
            "Что ты считаешь невозможным — и кто это сказал? "
            "Сдвинь тело: встать, написать, позвонить — и ум последует."
        ),
    },
    {
        "name": "9 Мечей",
        "text": (
            "Много тревожных мыслей, особенно ночью или по кругу. "
            "Полезно отделить реальные опасения от тех, что крутятся сами по себе. "
            "Девятка мечей просит заботы о нервной системе, а не ещё одного самоанализа до утра. "
            "Запиши страхи на бумагу — и отметь, что можно проверить днём. "
            "Ты не обязана верить каждой мысли, которая приходит в 3 часа ночи."
        ),
    },
    {
        "name": "10 Мечей",
        "text": (
            "Один этап больно и окончательно завершился. "
            "Признание этого помогает начать восстанавливаться, а не цепляться за обломки. "
            "Десятка мечей — дно, после которого возможен только подъём. "
            "Позволь себе усталость и конец истории. "
            "Рассвет уже ближе, чем кажется, когда ты перестаёшь отрицать финал."
        ),
    },
    {
        "name": "Паж Мечей",
        "text": (
            "Есть любопытство ума и желание разобраться. "
            "Можно задавать вопросы, учиться, собирать информацию — без резкости. "
            "Паж мечей острый и быстрый: следи, чтобы слова не ранили. "
            "Исследуй с уважением. "
            "Знание сейчас — твой союзник, если держать его мягко."
        ),
    },
    {
        "name": "Рыцарь Мечей",
        "text": (
            "Есть желание быстро действовать и говорить прямо — почти с наскока. "
            "Важно не поранить себя и других скоростью. "
            "Рыцарь мечей рубит сплеча: иногда это нужно, иногда — рано. "
            "Сделай паузу на один вдох перед резким шагом. "
            "Ясность + такт = сила, а не только скорость."
        ),
    },
    {
        "name": "Королева Мечей",
        "text": (
            "Ты видишь ситуацию ясно и можешь говорить честно — это твоя сила. "
            "Используй её бережно: правда без жестокости. "
            "Королева мечей прошла опыт и умеет отделять суть от шума. "
            "Не извиняйся за ясный ум. "
            "Границы, сказанные спокойно, защищают лучше, чем молчание."
        ),
    },
    {
        "name": "Король Мечей",
        "text": (
            "Есть способность принимать решения на основе ясности и принципов. "
            "Сейчас полезно опираться на факты, логику и честные критерии. "
            "Король мечей не тонет в эмоциях — и не обесценивает их. "
            "Сформулируй правило, по которому выбираешь. "
            "Спокойная строгость к делу вернёт ощущение управления."
        ),
    },
    {
        "name": "Туз Пентаклей",
        "text": (
            "Появилась реальная, осязаемая возможность — в деле, теле, деньгах, быте. "
            "Даже небольшой практический шаг может дать ощущение опоры. "
            "Туз пентаклей — семя, которое нужно посадить в землю действием. "
            "Не держи возможность только в голове. "
            "Сделай что-то конкретное: письмо, платёж, план, забота о теле."
        ),
    },
    {
        "name": "2 Пентаклей",
        "text": (
            "Ты жонглируешь несколькими делами — важно найти ритм, а не идеальность. "
            "Двойка пентаклей про гибкость и приоритеты. "
            "Не всё должно быть сделано одновременно. "
            "Что можно упростить, отложить, делегировать? "
            "Баланс держится движением, а не замиранием от перегруза."
        ),
    },
    {
        "name": "3 Пентаклей",
        "text": (
            "Хорошо работает сотрудничество, обучение, совместный труд. "
            "Не обязательно всё делать в одиночку — мастерство растёт в обмене. "
            "Тройка пентаклей про уважение к ремеслу и вкладу каждого. "
            "Попроси помощь или предложи свою. "
            "Вместе конструкция крепче, чем геройство на износ."
        ),
    },
    {
        "name": "4 Пентаклей",
        "text": (
            "Есть желание сохранить, удержать, проконтролировать. "
            "Полезно проверить: не держишь ли слишком крепко — деньги, человека, статус, привычный порядок? "
            "Четвёрка пентаклей про безопасность, которая может стать сжатием. "
            "Стабильность нужна — и рядом с ней нужна жизнь. "
            "Ослабь хватку чуть-чуть: доверие не отменяет заботу о себе."
        ),
    },
    {
        "name": "5 Пентаклей",
        "text": (
            "Есть ощущение нехватки, холода или изоляции — важно не остаться с этим наедине. "
            "Поддержка может быть ближе, чем кажется, даже если сейчас её не видно. "
            "Пятёрка пентаклей просит попросить помощи и заметить дверь рядом. "
            "Ты не обязана справляться молча. "
            "Шаг к теплу — уже начало выхода из зимы."
        ),
    },
    {
        "name": "6 Пентаклей",
        "text": (
            "Есть возможность давать и получать — баланс в обмене сейчас важен. "
            "Шестёрка пентаклей про щедрость без самоуничтожения и принятие без стыда. "
            "Где ты только отдаёшь? Где не умеешь брать? "
            "Выровняй поток. "
            "Здоровый обмен создаёт чувство справедливости и связи."
        ),
    },
    {
        "name": "7 Пентаклей",
        "text": (
            "Ты уже вложила усилия и ждёшь результата — иногда нужно просто дать времени дозреть. "
            "Семёрка пентаклей про терпение садовника. "
            "Не выдёргивай ростки каждые пять минут. "
            "Оцени, что растёт хорошо, а что стоит пересадить. "
            "Долгосрочный взгляд сейчас мудрее суеты."
        ),
    },
    {
        "name": "8 Пентаклей",
        "text": (
            "Ты в процессе обучения и оттачивания навыка — маленькие регулярные шаги дают результат. "
            "Восьмёрка пентаклей про ремесло, практику, «час за часом». "
            "Не сравнивай свой черновик с чужим итогом. "
            "Повторение — путь к мастерству. "
            "Сядь за дело снова: качество копится незаметно, а потом проявляется."
        ),
    },
    {
        "name": "9 Пентаклей",
        "text": (
            "Есть ощущение самостоятельности и достатка — можно насладиться тем, что создано. "
            "Девятка пентаклей про зрелую опору на себя и вкус к жизни. "
            "Позволь себе комфорт без оправданий. "
            "Ты заслужила плоды своего труда. "
            "Береги это пространство: оно питает уверенность."
        ),
    },
    {
        "name": "10 Пентаклей",
        "text": (
            "Есть стабильность и ощущение «у меня есть основа» — семя, дом, система, наследие. "
            "Десятка пентаклей про долгую опору и чувство принадлежности. "
            "Это можно беречь и развивать дальше. "
            "Посмотри, что ты строишь не только для сегодня. "
            "Корни дают свободу расти выше."
        ),
    },
    {
        "name": "Паж Пентаклей",
        "text": (
            "Появилось желание учиться чему-то практичному — навыку, делу, заботе о теле или финансах. "
            "Даже маленький шаг в эту сторону уже хорош. "
            "Паж пентаклей — прилежный новичок с серьёзным любопытством. "
            "Начни просто: один урок, одна привычка, один файл. "
            "Земля любит конкретику."
        ),
    },
    {
        "name": "Рыцарь Пентаклей",
        "text": (
            "Ты двигаешься медленно, но верно — и это сила, а не недостаток. "
            "Надёжность и последовательность сейчас твои союзники. "
            "Рыцарь пентаклей не блестящий, зато доводит. "
            "Не стыдись темпа. "
            "Держи ритм: сегодня ещё один честный кусок работы — и дорога сложится."
        ),
    },
    {
        "name": "Королева Пентаклей",
        "text": (
            "Ты умеешь создавать уют и заботу — о себе, о пространстве, о близких. "
            "Это твоя сила: практичная любовь. "
            "Королева пентаклей питает мир руками и вниманием. "
            "Не забывай класть заботу и на свою тарелку. "
            "Дом начинается с того, как ты к себе относишься в быту."
        ),
    },
    {
        "name": "Король Пентаклей",
        "text": (
            "Есть устойчивость и способность обеспечивать — держать дело, ресурсы, ответственность. "
            "Ты можешь быть опорой без жёсткости. "
            "Король пентаклей строит надолго и щедро делится результатом. "
            "Прими свою компетентность. "
            "Управляй спокойно: земля под ногами есть — можно стоять уверенно."
        ),
    },
]


# ================= ХЕЛПЕРЫ ОТВЕТА =================
async def safe_edit(message: Message, text: str, reply_markup=None):
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        await message.answer(text, reply_markup=reply_markup)


async def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    reminder_on = await is_daily_reminder_on(user_id)
    reminder_label = (
        "☀️ Утреннее напоминание · вкл"
        if reminder_on
        else "☀️ Утреннее напоминание"
    )
    left = await mini_spread_remaining(user_id)
    rows = []
    if ny_orders_open():
        rows.append([InlineKeyboardButton(
            text="✨ Что взять с собой в 2027",
            callback_data="ny_offer",
            style="primary",
        )])
    rows.extend([
        [InlineKeyboardButton(text="🃏 Карта дня · бесплатно", callback_data="card_of_day")],
        [InlineKeyboardButton(
            text=f"✨ Мини-расклад · бесплатно ({left}/{MINI_SPREAD_DAILY_LIMIT})",
            callback_data="mini_spread_intro",
        )],
        [InlineKeyboardButton(text="⚡️ Экспресс · голос · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="🔮 Все расклады Таро", callback_data="tarot_section")],
        [InlineKeyboardButton(text="🧠 Психология", callback_data="psychology_section")],
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="my_orders")],
        [InlineKeyboardButton(text=reminder_label, callback_data="daily_reminder_settings")],
        [InlineKeyboardButton(text="ℹ️ Обо мне / Помощь", callback_data="about")],
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if user_id == ADMIN_ID:
        kb.inline_keyboard.append(
            [InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")]
        )
    return kb


async def show_main_menu(target: Message, user_id: int, edit: bool = False):
    text = (
        "🎴 <b>Главное меню</b>\n\n"
        "Я Дарья. Здесь можно спокойно посмотреть на ситуацию через карты "
        "или записаться к психологу.\n\n"
        "<b>С чего начать:</b>\n"
        "• бесплатно — карта дня или мини-расклад\n"
        "• быстро — экспресс по одной ситуации, ответ за 24 часа\n"
        "• глубже — аудио-расклад на 60 минут или консультация"
    )
    if ny_orders_open():
        text = (
            "🎴 <b>Главное меню</b>\n\n"
            "✨ <b>До 29 декабря:</b> расклад «Что взять с собой в 2027».\n"
            "Голос на 10–15 минут · ответ до 30 декабря.\n\n"
            "Я Дарья. Здесь можно спокойно посмотреть на ситуацию через карты "
            "или записаться к психологу.\n\n"
            "<b>С чего начать:</b>\n"
            "• расклад на 2027 — кнопка сверху\n"
            "• бесплатно — карта дня или мини-расклад\n"
            "• быстро — экспресс по одной ситуации, ответ за 24 часа\n"
            "• глубже — аудио-расклад на 60 минут или консультация"
        )
    kb = await main_menu_kb(user_id)
    if edit:
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, reply_markup=kb)


async def deliver_reel_gift(message: Message, user_id: int, source: str, edit: bool = False):
    """После подписки: тематический бесплатный подарок → CTA на заявку/оффер."""
    landing = REEL_LANDINGS.get(source)
    card = random.choice(TAROT_CARDS)
    await log_click(user_id, f"reel_gift_{source}")

    if landing:
        text = (
            f"{landing['gift_intro']}\n\n"
            f"<b>Карта: {card['name']}</b>\n\n"
            f"{card['text']}\n\n"
            "Это случайная карта-подсказка по теме, не разбор твоей ситуации.\n\n"
            "Если хочешь ответ именно на свой вопрос — возьми экспресс. "
            "Ответ придёт в течение 24 часов."
        )
    else:
        text = (
            f"✨ <b>Мини-разбор для тебя</b>\n\n"
            f"<b>Карта: {card['name']}</b>\n\n"
            f"{card['text']}\n\n"
            "Это случайная карта-подсказка, не разбор конкретной ситуации.\n"
            "Для своего вопроса есть экспресс — ответ в течение 24 часов."
        )

    kb = reel_gift_kb()
    if edit:
        await safe_edit(message, text, kb)
    else:
        await message.answer(text, reply_markup=kb)


async def after_subscribe_flow(message: Message, user_id: int, edit: bool = False, state: FSMContext | None = None):
    source = await get_user_source(user_id)
    if source == "vzyat":
        await open_ny_offer(message, user_id, state)
    elif source and source in REEL_LANDINGS:
        await deliver_reel_gift(message, user_id, source, edit=edit)
    else:
        await show_main_menu(message, user_id, edit=edit)


# ================= ГЛАВНОЕ МЕНЮ =================
async def main_menu(message: Message):
    await show_main_menu(message, message.chat.id, edit=False)


# ================= ЗАЯВКИ (РАЗНЫЕ ПОТОКИ) =================
def lead_topic_kb(cancel_cb: str = "back_to_main"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💕 Отношения", callback_data="lead_topic_otnosheniya")],
        [InlineKeyboardButton(text="🕊 Тревога / состояние", callback_data="lead_topic_trevoga")],
        [InlineKeyboardButton(text="🧭 Выбор / решение", callback_data="lead_topic_vybor")],
        [InlineKeyboardButton(text="✨ Другое", callback_data="lead_topic_other")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)]
    ])


def lead_urgency_kb(cancel_cb: str = "back_to_main"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Сегодня–завтра", callback_data="lead_urg_soon")],
        [InlineKeyboardButton(text="📅 На этой неделе", callback_data="lead_urg_week")],
        [InlineKeyboardButton(text="🌤 Просто узнать", callback_data="lead_urg_later")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)]
    ])


def consult_topic_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🕊 Тревога / паника", callback_data="c_topic_trevoga")],
        [InlineKeyboardButton(text="💕 Отношения", callback_data="c_topic_otnosheniya")],
        [InlineKeyboardButton(text="🪞 Самооценка / смысл", callback_data="c_topic_self")],
        [InlineKeyboardButton(text="✨ Другое", callback_data="c_topic_other")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="psychology_section")]
    ])


def consult_format_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="50 мин — 3000 ₽", callback_data="c_fmt_one")],
        [InlineKeyboardButton(text="100 мин — 6000 ₽", callback_data="c_fmt_double")],
        [InlineKeyboardButton(text="Кратко · 1–5 сессий", callback_data="c_fmt_short")],
        [InlineKeyboardButton(text="Долгосрочная терапия", callback_data="c_fmt_long")],
        [InlineKeyboardButton(text="🌤 Пока просто узнать", callback_data="c_fmt_info")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="psychology_section")]
    ])


TOPIC_LABELS = {
    "otnosheniya": "Отношения",
    "trevoga": "Тревога / состояние",
    "vybor": "Выбор / решение",
    "other": "Другое",
}
URGENCY_LABELS = {
    "soon": "Сегодня–завтра",
    "week": "На этой неделе",
    "later": "Просто узнать",
}
CONSULT_TOPIC_LABELS = {
    "trevoga": "Тревога / паника",
    "otnosheniya": "Отношения",
    "self": "Самооценка / смысл",
    "other": "Другое",
}
CONSULT_FORMAT_LABELS = {
    "one": "50 мин — 3000 ₽",
    "double": "100 мин — 6000 ₽",
    "short": "Кратко · 1–5 сессий",
    "long": "Долгосрочная терапия",
    "info": "Пока просто узнать",
}


LEAD_STATUS_LABELS = {
    "new": "🆕 Новая",
    "in_progress": "🔄 В работе",
    "done": "✅ Готово",
    "canceled": "❌ Отмена",
}

LEAD_REPLY_TEMPLATES = {
    "accepted": (
        "Приняла твою заявку ✨\n"
        "Уже в работе — скоро вернусь с ответом."
    ),
    "ready": (
        "Расклад / материал готов 🌿\n"
        "Сейчас пришлю сюда или уточню детали, если нужно."
    ),
    "pay": (
        "Чтобы продолжить, нужна оплата.\n"
        "Если ссылка не открылась — напиши мне, пришлю ещё раз."
    ),
    "thanks": (
        "Спасибо за доверие 💛\n"
        "Если появятся вопросы после разбора — я на связи."
    ),
}


async def get_lead(lead_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def list_leads(status: str | None = None, limit: int = 12) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if status and status != "all":
            async with db.execute(
                """
                SELECT * FROM leads WHERE status = ?
                ORDER BY id DESC LIMIT ?
                """,
                (status, limit),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def list_user_leads(user_id: int, limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM leads
            WHERE user_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (user_id, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def list_user_open_payments(user_id: int, limit: int = 5) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM payments
            WHERE user_id = ? AND status = 'pending' AND lead_id IS NULL
            ORDER BY id DESC LIMIT ?
            """,
            (user_id, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_lead_status(lead_id: int, status: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE leads SET status = ? WHERE id = ?",
            (status, lead_id),
        )
        await db.commit()


async def count_leads_by_status() -> dict[str, int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT status, COUNT(*) FROM leads GROUP BY status"
        ) as cur:
            rows = await cur.fetchall()
    counts = {key: 0 for key in LEAD_STATUS_LABELS}
    for status, cnt in rows:
        counts[status or "new"] = int(cnt)
    return counts


async def list_recent_payments(limit: int = 15) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM payments ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


def lead_card_text(lead: dict) -> str:
    status = LEAD_STATUS_LABELS.get(lead.get("status") or "new", lead.get("status"))
    created = (lead.get("created_at") or "")[:16].replace("T", " ")
    uname = f"@{lead['username']}" if lead.get("username") else "—"
    req = lead.get("request_text") or "—"
    if len(req) > 1200:
        req = req[:1200] + "…"
    return (
        f"📥 <b>Заявка #{lead['id']}</b> · {status}\n\n"
        f"👤 <code>{lead['user_id']}</code> {h(uname)} ({h(lead.get('first_name') or '—')})\n"
        f"📣 Источник: {h(lead.get('source') or 'прямой /start')}\n"
        f"🎯 Тема: {h(lead.get('topic') or '—')}\n"
        f"⏱ Срочность: {h(lead.get('urgency') or '—')}\n"
        f"📦 Формат: {h(lead.get('format') or '—')}\n"
        f"🗓 Создана: {h(created)}\n\n"
        f"💬 Запрос:\n{h(req)}"
    )


def lead_card_kb(lead: dict) -> InlineKeyboardMarkup:
    lid = lead["id"]
    uid = lead["user_id"]
    status = lead.get("status") or "new"
    rows = [
        [
            InlineKeyboardButton(text="🆕 Новая", callback_data=f"adm_st:{lid}:new"),
            InlineKeyboardButton(text="🔄 В работе", callback_data=f"adm_st:{lid}:in_progress"),
        ],
        [
            InlineKeyboardButton(text="✅ Готово", callback_data=f"adm_st:{lid}:done"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"adm_st:{lid}:canceled"),
        ],
        [InlineKeyboardButton(text="✉️ Написать клиенту", callback_data=f"adm_reply:{lid}")],
        [InlineKeyboardButton(text="💬 Открыть чат", url=f"tg://user?id={uid}")],
    ]
    back_status = status if status in LEAD_STATUS_LABELS else "all"
    rows.append([InlineKeyboardButton(text="↩️ К списку", callback_data=f"adm_leads:{back_status}")])
    rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lead_reply_kb(lead_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📩 Приняла в работу", callback_data=f"adm_tpl:{lead_id}:accepted")],
        [InlineKeyboardButton(text="🌿 Готово / пришлю", callback_data=f"adm_tpl:{lead_id}:ready")],
        [InlineKeyboardButton(text="💳 Напоминание об оплате", callback_data=f"adm_tpl:{lead_id}:pay")],
        [InlineKeyboardButton(text="💛 Благодарность", callback_data=f"adm_tpl:{lead_id}:thanks")],
        [InlineKeyboardButton(text="✍️ Свой текст", callback_data=f"adm_custom:{lead_id}")],
        [InlineKeyboardButton(text="↩️ К заявке", callback_data=f"adm_lead:{lead_id}")],
    ])


async def notify_admin_lead(lead_id: int, user, source: str | None, data: dict, request_text: str):
    if not ADMIN_ID:
        return
    uname = f"@{user.username}" if user.username else "—"
    try:
        await bot.send_message(
            ADMIN_ID,
            (
                f"🆕 <b>Новая заявка #{lead_id}</b>\n\n"
                f"👤 <code>{user.id}</code> {h(uname)} ({h(user.first_name or '—')})\n"
                f"📣 Источник: <b>{h(source or 'прямой /start')}</b>\n"
                f"🎯 Тема: {h(data.get('topic', '—'))}\n"
                f"⏱ Срочность: {h(data.get('urgency', '—'))}\n"
                f"📦 Формат: {h(data.get('format_choice', '—'))}\n"
                f"💬 Запрос: {h(request_text)}"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📂 Открыть заявку", callback_data=f"adm_lead:{lead_id}")],
                [InlineKeyboardButton(text="✉️ Написать", callback_data=f"adm_reply:{lead_id}")],
            ]),
        )
    except Exception:
        logging.exception("Не удалось отправить заявку админу")


def message_text(message: Message) -> str | None:
    """Текст сообщения. None — если пришло голосовое, фото или стикер."""
    if message.text is None:
        return None
    return message.text.strip()


NEED_TEXT_HINT = (
    "Сейчас нужен текст сообщением. "
    "Голосовые, фото и стикеры я здесь не прочитаю."
)


def orders_menu_kb(*extra_rows) -> InlineKeyboardMarkup:
    rows = [list(row) for row in extra_rows]
    rows.append([InlineKeyboardButton(text="📦 Мои заказы", callback_data="my_orders")])
    rows.append([InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def finish_lead_message(message: Message, lead_id: int, next_step: str, extra_kb=None):
    kb = extra_kb or orders_menu_kb()
    await message.answer(
        f"✅ <b>Заявка #{lead_id} отправлена!</b>\n\n{next_step}",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "lead_chooser")
async def lead_chooser(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await log_click(call.from_user.id, "lead_chooser")
    await safe_edit(
        call.message,
        "📝 <b>Какую заявку оставить?</b>",
        lead_chooser_kb(),
    )
    await call.answer()


# ---------- РАСКЛАД ----------
@dp.callback_query(F.data.in_({"lead_reading", "lead_start"}))
async def lead_reading(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_reading")
    await state.clear()
    await state.update_data(format_choice="Аудио-расклад", flow="reading")
    await state.set_state(LeadStates.topic)
    await safe_edit(
        call.message,
        "🎧 <b>Заявка на аудио-расклад</b> · от 2500 ₽\n\nШаг 1/3 — какая тема?",
        lead_topic_kb("tarot_section"),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("lead_topic_"), LeadStates.topic)
async def lead_topic(call: CallbackQuery, state: FSMContext):
    key = call.data.replace("lead_topic_", "")
    await state.update_data(topic=TOPIC_LABELS.get(key, key))
    await state.set_state(LeadStates.urgency)
    await safe_edit(
        call.message,
        "🎧 <b>Заявка на аудио-расклад</b>\n\nШаг 2/3 — как срочно?",
        lead_urgency_kb("tarot_section"),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("lead_urg_"), LeadStates.urgency)
async def lead_urgency(call: CallbackQuery, state: FSMContext):
    key = call.data.replace("lead_urg_", "")
    await state.update_data(urgency=URGENCY_LABELS.get(key, key))
    await state.set_state(LeadStates.request_text)
    await safe_edit(
        call.message,
        "🎧 <b>Заявка на аудио-расклад</b>\n\n"
        "Шаг 3/3 — коротко опиши запрос (1–2 предложения).\n\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="tarot_section")]
        ]),
    )
    await call.answer()


@dp.message(LeadStates.request_text)
async def lead_request_text(message: Message, state: FSMContext):
    data = await state.get_data()
    request_text = message_text(message)
    if request_text is None:
        await message.answer(NEED_TEXT_HINT)
        return
    if len(request_text) < 3:
        await message.answer("Напиши чуть подробнее — хотя бы несколько слов.")
        return

    source = await get_user_source(message.from_user.id)
    lead_id = await save_lead(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        source=source,
        topic=data.get("topic", "—"),
        urgency=data.get("urgency", "—"),
        format_choice=data.get("format_choice", "Аудио-расклад"),
        request_text=request_text,
    )
    await log_click(message.from_user.id, "lead_submitted_reading")
    await state.clear()
    await finish_lead_message(
        message,
        lead_id,
        "Дальше я посмотрю запрос и напишу, какая сумма и когда смогу записать расклад.\n"
        "Обычно отвечаю в течение дня.\n"
        "Сам расклад — аудио около 60 минут, после оплаты.\n\n"
        "Статус заявки можно смотреть в «Мои заказы».",
    )
    await notify_admin_lead(lead_id, message.from_user, source, data, request_text)


# ---------- АРКАН МЕСЯЦА / ТАРО-ПРОФИЛЬ (имя + дата) ----------
@dp.callback_query(F.data == "lead_arcan")
async def lead_arcan(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_arcan")
    await state.clear()
    await state.update_data(
        topic="Аркан месяца",
        urgency="После оплаты",
        format_choice="Аркан месяца — 399 ₽",
        flow="arcan",
        product="arcan",
        price=ARCAN_PRICE,
        cancel_cb="month_arcan",
    )
    await state.set_state(LeadStates.client_name)
    await safe_edit(
        call.message,
        "📅 <b>Заявка на Аркан месяца — 399 ₽</b>\n\n"
        "Шаг 1/2 — напиши <b>имя</b>.\n\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="month_arcan")]
        ]),
    )
    await call.answer()


@dp.callback_query(F.data == "lead_profile")
async def lead_profile(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_profile")
    await state.clear()
    await state.update_data(
        topic="Таро-профиль",
        urgency="После оплаты",
        format_choice="Таро-профиль — 5475 ₽",
        flow="profile",
        product="profile",
        price=PROFILE_PRICE,
        cancel_cb="birth_profile",
    )
    await state.set_state(LeadStates.client_name)
    await safe_edit(
        call.message,
        "🎂 <b>Заявка на Таро-профиль — 5475 ₽</b>\n\n"
        "Шаг 1/2 — напиши <b>имя</b>.\n\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="birth_profile")]
        ]),
    )
    await call.answer()


@dp.message(LeadStates.client_name)
async def lead_client_name(message: Message, state: FSMContext):
    name = message_text(message)
    if name is None:
        await message.answer(NEED_TEXT_HINT)
        return
    if len(name) < 2:
        await message.answer("Напиши имя целиком — хотя бы 2 буквы.")
        return
    data = await state.get_data()
    flow = data.get("flow", "arcan")
    await state.update_data(client_name=name)
    await state.set_state(LeadStates.client_birthdate)
    title = "Аркан месяца — 399 ₽" if flow == "arcan" else "Таро-профиль — 5475 ₽"
    cancel_cb = data.get("cancel_cb", "back_to_main")
    await message.answer(
        f"📅 <b>Заявка: {title}</b>\n\n"
        f"Имя: <b>{name}</b>\n\n"
        "Шаг 2/2 — дата рождения в формате:\n"
        "<code>ДД.ММ.ГГГГ</code>\n"
        "Пример: <code>14.03.1995</code>\n\n"
        "Отмена: /cancel",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)]
        ]),
    )


@dp.message(LeadStates.client_birthdate)
async def lead_client_birthdate(message: Message, state: FSMContext):
    raw = message_text(message)
    if raw is None:
        await message.answer(NEED_TEXT_HINT)
        return
    try:
        birth = datetime.strptime(raw, "%d.%m.%Y")
        if birth.year < 1930 or birth > datetime.now():
            raise ValueError("range")
    except ValueError:
        await message.answer(
            "Не поняла дату. Пришли в формате <code>ДД.ММ.ГГГГ</code>\n"
            "Пример: <code>14.03.1995</code>"
        )
        return

    data = await state.get_data()
    flow = data.get("flow", "arcan")
    client_name = data.get("client_name", "—")
    source = await get_user_source(message.from_user.id)
    request_text = f"Имя: {client_name}\nДата рождения: {raw}"
    price = int(data.get("price") or (PROFILE_PRICE if flow == "profile" else ARCAN_PRICE))
    title = "Таро-профиль" if flow == "profile" else "Аркан месяца"

    if payments_enabled():
        order = {
            "product": data.get("product", flow),
            "topic": data.get("topic", title),
            "urgency": "После оплаты",
            "format_choice": data.get("format_choice", f"{title} — {price} ₽"),
            "request_text": request_text,
        }
        details = (
            f"💳 <b>{h(title)} — {price} ₽</b>\n\n"
            f"Имя: <b>{h(client_name)}</b>\n"
            f"Дата рождения: <b>{h(raw)}</b>"
        )
        try:
            text, kb = await create_payment_offer(
                message.from_user,
                amount=price,
                description=f"{title} — {client_name}",
                order=order,
                details=details,
                cancel_cb=data.get("cancel_cb", "back_to_main"),
            )
        except PaymentError:
            logging.exception("Не удалось создать платёж ЮMoney")
            await message.answer(
                "Не получилось открыть оплату. Пришли дату ещё раз чуть позже "
                "или напиши @taro_darinsight."
            )
            return
        await state.clear()
        await message.answer(text, reply_markup=kb)
        return

    lead_id = await save_lead(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        source=source,
        topic=data.get("topic", "—"),
        urgency=data.get("urgency", "—"),
        format_choice=data.get("format_choice", "—"),
        request_text=request_text,
    )
    await log_click(message.from_user.id, f"lead_submitted_{flow}")
    await state.clear()

    if flow == "profile":
        ok_text = (
            f"✅ <b>Заявка на Таро-профиль #{lead_id} принята!</b>\n\n"
            f"Имя: <b>{h(client_name)}</b>\n"
            f"Дата рождения: <b>{h(raw)}</b>\n\n"
            "Дальше пришлю способ оплаты.\n"
            "PDF готовлю в течение нескольких дней после оплаты.\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )
    else:
        ok_text = (
            f"✅ <b>Заявка на Аркан месяца #{lead_id} принята!</b>\n\n"
            f"Имя: <b>{h(client_name)}</b>\n"
            f"Дата рождения: <b>{h(raw)}</b>\n\n"
            "Дальше пришлю, как оплатить.\n"
            "PDF будет готов в течение 24 часов после оплаты.\n\n"
            "Статус можно смотреть в «Мои заказы»."
        )

    await message.answer(ok_text, reply_markup=orders_menu_kb())
    await notify_admin_lead(lead_id, message.from_user, source, data, request_text)


# ---------- ПСИХОЛОГИЯ / КОНСУЛЬТАЦИЯ ----------
@dp.callback_query(F.data == "lead_consult")
async def lead_consult(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_consult")
    await state.clear()
    await state.update_data(flow="consult")
    await state.set_state(LeadStates.consult_topic)
    await safe_edit(
        call.message,
        "🪴 <b>Заявка на консультацию психолога</b>\n"
        "50 мин — 3000 ₽ · 100 мин — 6000 ₽\n\n"
        "Это психологическая сессия (гештальт), не расклад Таро.\n\n"
        "Шаг 1/3 — с чем хочешь поработать?",
        consult_topic_kb(),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("c_topic_"), LeadStates.consult_topic)
async def consult_topic(call: CallbackQuery, state: FSMContext):
    key = call.data.replace("c_topic_", "")
    await state.update_data(topic=CONSULT_TOPIC_LABELS.get(key, key))
    await state.set_state(LeadStates.consult_format)
    await safe_edit(
        call.message,
        "🪴 <b>Заявка на консультацию психолога</b>\n\nШаг 2/3 — какой формат ближе?",
        consult_format_kb(),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("c_fmt_"), LeadStates.consult_format)
async def consult_format(call: CallbackQuery, state: FSMContext):
    key = call.data.replace("c_fmt_", "")
    await state.update_data(
        format_choice=CONSULT_FORMAT_LABELS.get(key, key),
        urgency="По записи",
    )
    await state.set_state(LeadStates.consult_text)
    await safe_edit(
        call.message,
        "🪴 <b>Заявка на консультацию психолога</b>\n\n"
        "Шаг 3/3 — коротко опиши запрос (можно парой предложений).\n\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="psychology_section")]
        ]),
    )
    await call.answer()


@dp.message(LeadStates.consult_text)
async def consult_text(message: Message, state: FSMContext):
    data = await state.get_data()
    request_text = message_text(message)
    if request_text is None:
        await message.answer(NEED_TEXT_HINT)
        return
    if len(request_text) < 3:
        await message.answer("Напиши чуть подробнее — хотя бы несколько слов.")
        return

    source = await get_user_source(message.from_user.id)
    lead_id = await save_lead(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        source=source,
        topic=data.get("topic", "—"),
        urgency=data.get("urgency", "По записи"),
        format_choice=data.get("format_choice", "Консультация"),
        request_text=request_text,
    )
    await log_click(message.from_user.id, "lead_submitted_consult")
    await state.clear()
    await finish_lead_message(
        message,
        lead_id,
        "Дальше согласуем время сессии.\n"
        "Обычно отвечаю в течение дня.\n"
        "Сессия онлайн: 50 минут — 3000 ₽ или 100 минут — 6000 ₽.\n\n"
        "Статус заявки можно смотреть в «Мои заказы».",
        orders_menu_kb(
            [InlineKeyboardButton(text="🧠 В психологию", callback_data="psychology_section")]
        ),
    )
    await notify_admin_lead(lead_id, message.from_user, source, data, request_text)


# ================= АДМИН-ПАНЕЛЬ =================
def admin_kb(new_leads: int = 0, pending_pays: int = 0, reminders_on: int = 0, ny_waiting: int = 0):
    leads_label = "📥 Заявки" + (f" · {new_leads} новых" if new_leads else "")
    pays_label = "💳 Оплаты" + (f" · {pending_pays} ждут" if pending_pays else "")
    rem_label = "☀️ Напоминания" + (f" · {reminders_on} вкл" if reminders_on else "")
    ny_label = "🎄 Расклад 2027" + (f" · {ny_waiting} ждут голос" if ny_waiting else "")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=ny_label, callback_data="admin_ny")],
        [InlineKeyboardButton(text=leads_label, callback_data="adm_leads:new")],
        [InlineKeyboardButton(text=pays_label, callback_data="admin_payments")],
        [InlineKeyboardButton(text=rem_label, callback_data="admin_reminders")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="⏰ Отложенная рассылка", callback_data="admin_schedule")],
        [InlineKeyboardButton(text="🗑 Удалить рассылку", callback_data="admin_delete_broadcast")],
        [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
    ])


async def admin_home_kb() -> InlineKeyboardMarkup:
    counts = await count_leads_by_status()
    reminders_on, _ = await count_daily_reminders()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM payments WHERE status = 'pending'"
        ) as cur:
            pending_pays = int((await cur.fetchone())[0] or 0)
    ny_waiting = await count_ny_waiting_voice()
    return admin_kb(counts.get("new", 0), pending_pays, reminders_on, ny_waiting)


@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return await call.answer("Нет доступа", show_alert=True)
    await state.clear()
    counts = await count_leads_by_status()
    text = (
        "🛠 <b>Админ-панель</b>\n\n"
        f"🆕 Новых заявок: <b>{counts.get('new', 0)}</b>\n"
        f"🔄 В работе: <b>{counts.get('in_progress', 0)}</b>\n"
        f"✅ Готово: <b>{counts.get('done', 0)}</b>\n"
        f"🎄 Расклад 2027, ждут голос: <b>{await count_ny_waiting_voice()}</b>"
    )
    await safe_edit(call.message, text, await admin_home_kb())
    await call.answer()


@dp.callback_query((F.data == "admin_leads") | F.data.startswith("adm_leads:"))
async def admin_leads(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    status = "new"
    if call.data.startswith("adm_leads:"):
        status = call.data.split(":", 1)[1]
    elif call.data == "admin_leads":
        status = "all"

    rows = await list_leads(None if status == "all" else status, limit=12)
    title = {
        "new": "🆕 Новые заявки",
        "in_progress": "🔄 В работе",
        "done": "✅ Готовые",
        "canceled": "❌ Отменённые",
        "all": "📥 Все заявки",
    }.get(status, "📥 Заявки")

    if not rows:
        text = f"{title}\n\nПока пусто."
        buttons = []
    else:
        text = f"{title}\n\nНажми номер, чтобы открыть карточку."
        buttons = []
        for lead in rows:
            uname = f"@{lead['username']}" if lead.get("username") else "—"
            topic = (lead.get("topic") or "—")[:18]
            st = LEAD_STATUS_LABELS.get(lead.get("status") or "new", "")
            buttons.append([InlineKeyboardButton(
                text=f"#{lead['id']} · {topic} · {uname}",
                callback_data=f"adm_lead:{lead['id']}",
            )])
            text += f"\n{st} · #{lead['id']}"

    filter_row = [
        InlineKeyboardButton(text="🆕", callback_data="adm_leads:new"),
        InlineKeyboardButton(text="🔄", callback_data="adm_leads:in_progress"),
        InlineKeyboardButton(text="✅", callback_data="adm_leads:done"),
        InlineKeyboardButton(text="Все", callback_data="adm_leads:all"),
    ]
    buttons.append(filter_row)
    buttons.append([InlineKeyboardButton(text="↩️ Админ-панель", callback_data="admin_panel")])
    await safe_edit(call.message, text[:3900], InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_lead:"))
async def admin_lead_card(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.clear()
    lead_id = int(call.data.split(":")[1])
    lead = await get_lead(lead_id)
    if not lead:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await safe_edit(call.message, lead_card_text(lead), lead_card_kb(lead))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_st:"))
async def admin_set_lead_status(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    _, lead_id_s, status = call.data.split(":", 2)
    if status not in LEAD_STATUS_LABELS:
        await call.answer("Неизвестный статус", show_alert=True)
        return
    lead_id = int(lead_id_s)
    await set_lead_status(lead_id, status)
    lead = await get_lead(lead_id)
    if not lead:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await safe_edit(call.message, lead_card_text(lead), lead_card_kb(lead))
    await call.answer(LEAD_STATUS_LABELS[status])


@dp.callback_query(F.data.startswith("adm_reply:"))
async def admin_reply_menu(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.clear()
    lead_id = int(call.data.split(":")[1])
    lead = await get_lead(lead_id)
    if not lead:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await safe_edit(
        call.message,
        f"✉️ <b>Ответ клиенту по заявке #{lead_id}</b>\n\n"
        "Выбери шаблон или напиши свой текст.",
        lead_reply_kb(lead_id),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("adm_tpl:"))
async def admin_send_template(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    _, lead_id_s, key = call.data.split(":", 2)
    lead_id = int(lead_id_s)
    lead = await get_lead(lead_id)
    template = LEAD_REPLY_TEMPLATES.get(key)
    if not lead or not template:
        await call.answer("Не найдено", show_alert=True)
        return
    try:
        await bot.send_message(
            lead["user_id"],
            f"💌 <b>Сообщение от Дарьи</b>\n\n{template}",
        )
    except Exception:
        logging.exception("Не удалось написать клиенту %s", lead["user_id"])
        await call.answer("Не удалось отправить. Возможно, клиент заблокировал бота.", show_alert=True)
        return
    if (lead.get("status") or "new") == "new" and key == "accepted":
        await set_lead_status(lead_id, "in_progress")
        lead = await get_lead(lead_id)
    await safe_edit(
        call.message,
        f"✅ Шаблон отправлен клиенту по заявке #{lead_id}.\n\n" + lead_card_text(lead),
        lead_card_kb(lead),
    )
    await call.answer("Отправлено")


@dp.callback_query(F.data.startswith("adm_custom:"))
async def admin_custom_reply_start(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    lead_id = int(call.data.split(":")[1])
    lead = await get_lead(lead_id)
    if not lead:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_lead_reply)
    await state.update_data(reply_lead_id=lead_id)
    await safe_edit(
        call.message,
        f"✍️ Напиши сообщение для заявки #{lead_id}.\n"
        "Можно с HTML.\n\nОтмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"adm_lead:{lead_id}")]
        ]),
    )
    await call.answer()


@dp.message(AdminStates.waiting_lead_reply)
async def admin_custom_reply_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    lead_id = data.get("reply_lead_id")
    lead = await get_lead(int(lead_id)) if lead_id else None
    if not lead:
        await state.clear()
        await message.answer("Заявка не найдена.", reply_markup=await admin_home_kb())
        return
    text = message.html_text or message.text or ""
    if len(text.strip()) < 1:
        await message.answer("Пустое сообщение. Напиши текст или /cancel.")
        return
    try:
        await bot.send_message(
            lead["user_id"],
            f"💌 <b>Сообщение от Дарьи</b>\n\n{text}",
        )
    except Exception:
        logging.exception("Не удалось написать клиенту %s", lead["user_id"])
        await message.answer("Не удалось отправить. Возможно, клиент заблокировал бота.")
        return
    await state.clear()
    if (lead.get("status") or "new") == "new":
        await set_lead_status(lead["id"], "in_progress")
        lead = await get_lead(lead["id"])
    await message.answer(
        f"✅ Отправлено клиенту по заявке #{lead['id']}.",
        reply_markup=lead_card_kb(lead),
    )


@dp.callback_query(F.data == "admin_reminders")
async def admin_reminders(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    on_count, total = await count_daily_reminders()
    off_count = max(0, total - on_count)
    rows = await list_daily_reminder_details(40)
    parts = [
        "☀️ <b>Утренние напоминания</b>\n\n"
        f"✅ Включено: <b>{on_count}</b>\n"
        f"🔕 Выключено / не включали: <b>{off_count}</b>\n"
        f"👥 Всего пользователей: <b>{total}</b>\n"
        f"⏰ Время рассылки: <b>{DAILY_REMINDER_HOUR:02d}:{DAILY_REMINDER_MINUTE:02d}</b> МСК\n"
    ]
    if rows:
        parts.append("\n<b>Кто включил</b> (последние по активности):")
        for u in rows:
            uname = f"@{u['username']}" if u.get("username") else "—"
            active = (u.get("last_activity") or "")[:16].replace("T", " ")
            parts.append(
                f"• <code>{u['user_id']}</code> {h(uname)} "
                f"({h(u.get('first_name') or '—')}) · {h(active or '—')}"
            )
    else:
        parts.append("\nПока никто не включил напоминания.")
    await safe_edit(
        call.message,
        "\n".join(parts)[:3900],
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_reminders")],
            [InlineKeyboardButton(text="↩️ Админ-панель", callback_data="admin_panel")],
        ]),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_payments")
async def admin_payments(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    rows = await list_recent_payments(15)
    if not rows:
        text = "💳 Оплат пока нет."
    else:
        parts = ["💳 <b>Последние оплаты</b>\n"]
        for p in rows:
            created = (p.get("created_at") or "")[:16].replace("T", " ")
            uname = f"@{p['username']}" if p.get("username") else "—"
            st = p.get("status") or "—"
            lead_bit = f" · заявка #{p['lead_id']}" if p.get("lead_id") else ""
            parts.append(
                f"#{p['id']} · <b>{p.get('amount_rub') or '—'} ₽</b> · {st}{lead_bit}\n"
                f"<code>{p['user_id']}</code> {uname}\n"
                f"{h(p.get('description') or '—')}\n"
                f"{created}\n"
            )
        text = "\n".join(parts)
    await safe_edit(
        call.message,
        text[:3900],
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_payments")],
            [InlineKeyboardButton(text="↩️ Админ-панель", callback_data="admin_panel")],
        ]),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c:
            total = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE joined_at LIKE ?",
            (f"{today}%",),
        ) as c:
            new_today = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE last_activity LIKE ?",
            (f"{today}%",),
        ) as c:
            active_today = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM leads WHERE created_at LIKE ?",
            (f"{today}%",),
        ) as c:
            leads_today = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM leads") as c:
            leads_total = (await c.fetchone())[0]
        async with db.execute(
            """
            SELECT topic, COUNT(*) FROM leads
            WHERE created_at LIKE ?
            GROUP BY topic ORDER BY COUNT(*) DESC
            """,
            (f"{today}%",),
        ) as c:
            topics_today = await c.fetchall()
        async with db.execute(
            """
            SELECT topic, COUNT(*) FROM leads
            GROUP BY topic ORDER BY COUNT(*) DESC LIMIT 8
            """
        ) as c:
            topics_all = await c.fetchall()
        async with db.execute(
            """
            SELECT source, COUNT(*) FROM users
            WHERE source IS NOT NULL AND source != ''
            GROUP BY source ORDER BY COUNT(*) DESC LIMIT 10
            """
        ) as c:
            sources = await c.fetchall()
        async with db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM payments WHERE status='succeeded'"
        ) as c:
            pay_ok_count, pay_ok_sum = await c.fetchone()
        async with db.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM payments
            WHERE status='succeeded' AND created_at LIKE ?
            """,
            (f"{today}%",),
        ) as c:
            pay_today_count, pay_today_sum = await c.fetchone()
        async with db.execute(
            "SELECT COUNT(*) FROM payments WHERE status='pending'"
        ) as c:
            pay_pending = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM clicks WHERE button='mini_spread' AND clicked_at LIKE ?",
            (f"{today}%",),
        ) as c:
            mini_today = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM clicks WHERE button='card_of_day' AND clicked_at LIKE ?",
            (f"{today}%",),
        ) as c:
            card_today = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM clicks WHERE button='express_spread' AND clicked_at LIKE ?",
            (f"{today}%",),
        ) as c:
            express_clicks = (await c.fetchone())[0]

    status_counts = await count_leads_by_status()

    def fmt_pairs(rows):
        if not rows:
            return "нет"
        return "\n".join([f"• {h(name or '—')}: <b>{cnt}</b>" for name, cnt in rows])

    text = f"""📊 <b>Статистика</b>

👥 Пользователи: <b>{total}</b>
🆕 Новые сегодня: <b>{new_today}</b> · активные: <b>{active_today}</b>

📥 Заявки сегодня: <b>{leads_today}</b> · всего: <b>{leads_total}</b>
🆕 {status_counts.get('new', 0)} · 🔄 {status_counts.get('in_progress', 0)} · ✅ {status_counts.get('done', 0)}

💳 Оплаты сегодня: <b>{pay_today_count}</b> / {pay_today_sum} ₽
💳 Успешные всего: <b>{pay_ok_count}</b> / {pay_ok_sum} ₽ · ждут: <b>{pay_pending}</b>

🎯 <b>Темы заявок сегодня:</b>
{fmt_pairs(topics_today)}

📦 <b>Темы всего:</b>
{fmt_pairs(topics_all)}

📣 <b>Источники пользователей:</b>
{fmt_pairs(sources)}

🃏 Карта дня сегодня: <b>{card_today}</b>
✨ Мини-расклад сегодня: <b>{mini_today}</b>
⚡️ Клики в экспресс сегодня: <b>{express_clicks}</b>"""
    rem_on, rem_total = await count_daily_reminders()
    text += (
        f"\n☀️ Напоминания вкл: <b>{rem_on}</b> из {rem_total}"
    )
    await safe_edit(
        call.message,
        text[:3900],
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📥 К заявкам", callback_data="adm_leads:new")],
            [InlineKeyboardButton(text="💳 К оплатам", callback_data="admin_payments")],
            [InlineKeyboardButton(text="☀️ Напоминания", callback_data="admin_reminders")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="admin_panel")],
        ]),
    )
    await call.answer()


# ---------- РАССЫЛКА ----------
@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await safe_edit(
        call.message,
        "📢 Пришлите текст рассылки (можно с HTML).\n\nОтмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="admin_panel")]
        ])
    )


@dp.message(AdminStates.waiting_broadcast)
async def process_broadcast(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.html_text or message.text
    await state.clear()

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO broadcasts (text, created_at) VALUES (?, ?)",
            (text[:200], datetime.now().isoformat())
        )
        broadcast_id = cursor.lastrowid
        await db.commit()

        async with db.execute("SELECT user_id FROM users") as cur:
            users = await cur.fetchall()

    ok, fail = 0, 0
    async with aiosqlite.connect(DB_PATH) as db:
        for (uid,) in users:
            try:
                msg = await bot.send_message(uid, text)
                await db.execute(
                    "INSERT INTO broadcast_messages (broadcast_id, user_id, message_id) VALUES (?, ?, ?)",
                    (broadcast_id, uid, msg.message_id)
                )
                ok += 1
                await asyncio.sleep(0.05)
            except Exception:
                fail += 1
        await db.commit()

    await message.answer(
        f"✅ Рассылка завершена\nУспешно: {ok}\nОшибок: {fail}\nID рассылки: <code>{broadcast_id}</code>",
        reply_markup=await admin_home_kb()
    )


# ---------- УДАЛЕНИЕ РАССЫЛКИ ----------
@dp.callback_query(F.data == "admin_delete_broadcast")
async def admin_delete_broadcast(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, text, created_at FROM broadcasts ORDER BY id DESC LIMIT 10"
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        return await safe_edit(
            call.message,
            "Нет сохранённых рассылок.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="↩️ Назад", callback_data="admin_panel")]
            ])
        )

    buttons = []
    for bid, text, created in rows:
        short = (text[:40] + "…") if len(text) > 40 else text
        date = created[:16].replace("T", " ")
        buttons.append([InlineKeyboardButton(
            text=f"#{bid} | {date} | {short}",
            callback_data=f"del_bc_{bid}"
        )])
    buttons.append([InlineKeyboardButton(text="↩️ Назад", callback_data="admin_panel")])

    await safe_edit(
        call.message,
        "🗑 <b>Выберите рассылку для удаления у всех пользователей:</b>",
        InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@dp.callback_query(F.data.startswith("del_bc_"))
async def delete_selected_broadcast(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    broadcast_id = int(call.data.replace("del_bc_", ""))
    await safe_edit(call.message, f"🗑 Удаляю рассылку #{broadcast_id}...")

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id, message_id FROM broadcast_messages WHERE broadcast_id = ?",
            (broadcast_id,)
        ) as cur:
            msgs = await cur.fetchall()

    deleted = 0
    for uid, mid in msgs:
        try:
            await bot.delete_message(uid, mid)
            deleted += 1
            await asyncio.sleep(0.03)
        except Exception:
            pass

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM broadcast_messages WHERE broadcast_id = ?", (broadcast_id,))
        await db.execute("DELETE FROM broadcasts WHERE id = ?", (broadcast_id,))
        await db.commit()

    await safe_edit(
        call.message,
        f"✅ Рассылка #{broadcast_id} удалена\nУдалено сообщений: <b>{deleted}</b>",
        await admin_home_kb(),
    )


# ---------- ОТЛОЖЕННАЯ РАССЫЛКА ----------
@dp.callback_query(F.data == "admin_schedule")
async def admin_schedule(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_schedule_text)
    await safe_edit(
        call.message,
        "⏰ Пришлите текст отложенной рассылки:",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="admin_panel")]
        ])
    )


@dp.message(AdminStates.waiting_schedule_text)
async def schedule_text(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.update_data(text=message.html_text or message.text)
    await state.set_state(AdminStates.waiting_schedule_time)
    await message.answer(
        "Введите время в формате:\n<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>\n\nПример: <code>30.07.2026 10:00</code>"
    )


@dp.message(AdminStates.waiting_schedule_time)
async def schedule_time(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        send_at = datetime.strptime(message.text.strip(), "%d.%m.%Y %H:%M")
        if send_at < datetime.now():
            return await message.answer("Время уже прошло. Введите будущее время.")
        data = await state.get_data()
        text = data["text"]
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO scheduled (text, send_at, status) VALUES (?, ?, 'pending')",
                (text, send_at.isoformat())
            )
            await db.commit()
        scheduler.add_job(
            do_scheduled_broadcast, "date", run_date=send_at, args=[text],
            id=f"sched_{send_at.timestamp()}"
        )
        await state.clear()
        await message.answer(
            f"✅ Рассылка запланирована на {send_at.strftime('%d.%m.%Y %H:%M')}",
            reply_markup=await admin_home_kb(),
        )
    except ValueError:
        await message.answer("Неверный формат. Пример: 30.07.2026 10:00")


async def do_scheduled_broadcast(text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO broadcasts (text, created_at) VALUES (?, ?)",
            (text[:200], datetime.now().isoformat())
        )
        broadcast_id = cursor.lastrowid
        await db.commit()

        async with db.execute("SELECT user_id FROM users") as cur:
            users = await cur.fetchall()

        for (uid,) in users:
            try:
                msg = await bot.send_message(uid, text)
                await db.execute(
                    "INSERT INTO broadcast_messages (broadcast_id, user_id, message_id) VALUES (?, ?, ?)",
                    (broadcast_id, uid, msg.message_id)
                )
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await db.execute("UPDATE scheduled SET status='done' WHERE text=? AND status='pending'", (text,))
        await db.commit()


# ================= РАЗДЕЛЫ =================
@dp.callback_query(F.data == "tarot_section")
async def tarot_section(call: CallbackQuery):
    left = await mini_spread_remaining(call.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🃏 Карта Дня · бесплатно", callback_data="card_of_day")],
        [InlineKeyboardButton(text="🌟 Гороскоп · бесплатно", callback_data="horoscope")],
        [InlineKeyboardButton(
            text=f"✨ Мини-расклад · бесплатно ({left}/{MINI_SPREAD_DAILY_LIMIT})",
            callback_data="mini_spread_intro"
        )],
        [InlineKeyboardButton(text="⚡️ Экспресс-расклад · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="💳 Личный расклад · от 2500 ₽", callback_data="order_spread")],
        [InlineKeyboardButton(text="🎂 Таро-профиль — 5475 ₽", callback_data="birth_profile")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(
        call.message,
        "🔮 <b>Расклады Таро</b>\n\n"
        "Здесь можно мягко посмотреть на ситуацию через карты — "
        "от короткой бесплатной подсказки до глубокого личного разбора.\n\n"
        f"Бесплатно: карта дня, гороскоп и мини-расклад "
        f"(до {MINI_SPREAD_DAILY_LIMIT} раз в день).\n"
        "Быстро и по делу — экспресс за 24 часа.\n"
        "Глубже — аудио-расклад на 60 минут, Аркан месяца или Таро-профиль.",
        kb,
    )


@dp.callback_query(F.data == "psychology_section")
async def psychology_section(call: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка к психологу", callback_data="lead_consult")],
        [InlineKeyboardButton(text="📅 Подробнее", callback_data="consultation")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(
        call.message,
        "🧠 <b>Психология</b>\n\n"
        "Консультация <b>психолога</b> (гештальт-терапия):\n"
        "50 мин — <b>3000 ₽</b> · 100 мин — <b>6000 ₽</b>",
        kb,
    )
    await call.answer()


@dp.callback_query(F.data == "consultation")
async def consultation(call: CallbackQuery):
    await log_click(call.from_user.id, "consultation")
    text = """🪴 <b>Консультация психолога</b>

Привет, я Дарья — психолог, гештальт-терапевт.

С 2023 года я помогаю взрослым людям обретать ясность, внутреннюю опору и направление в периоды тревоги, эмоционального хаоса и потери смысла. Сама прошла через подобный опыт, поэтому хорошо понимаю, каково это — когда внутри шумит, а снаружи нужно держаться. Продолжаю личную терапию, считая это важной частью профессиональной этики.

<b>Мой подход</b>
Работаю интегративно, подбирая инструменты под конкретного человека и запрос:
• Гештальт-терапия
• МАК-карты
• Элементы арт-терапии

Также предлагаю отдельную услугу — психологические расклады Таро как способ глубже увидеть ситуацию и услышать своё бессознательное (на терапевтических сессиях карты не использую).

<b>Форматы работы</b>
• Долгосрочная терапия по психотерапевтическому контракту (глубокая проработка)
• Краткосрочная поддержка — 1–5 сессий (решение конкретного запроса)

<b>Стоимость и длительность:</b>
• 50 минут — <b>3000 ₽</b> (онлайн по видеосвязи)
• 100 минут — <b>6000 ₽</b> (для более глубокого погружения)

Провожу сессии онлайн и очно в Санкт-Петербурге.

<b>Важные уточнения</b>
Я не работаю со следующими запросами:
• ПТСР
• Расстройства пищевого поведения (РПП)
• Подростки и дети

Регулярно прохожу супервизии, дополнительное обучение и участвую в профессиональных конференциях."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка к психологу", callback_data="lead_consult")],
        [InlineKeyboardButton(text="Написать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="psychology_section")]
    ])
    await safe_edit(call.message, text, kb)
    await call.answer()


@dp.callback_query(F.data == "card_of_day")
async def send_card_of_day(call: CallbackQuery):
    await log_click(call.from_user.id, "card_of_day")
    await safe_edit(call.message, "🃏 Загружаю Карту Дня...")
    text = (
        f"🃏 <b>Карта Дня</b> · бесплатно\n\n{get_card_of_the_day()}\n\n"
        "Если хочешь разобрать свою ситуацию — есть экспресс. Ответ в течение 24 часов."
    )
    kb = after_value_kb("back_to_main")
    if not await is_daily_reminder_on(call.from_user.id):
        kb.inline_keyboard.insert(
            0,
            [InlineKeyboardButton(
                text="☀️ Напоминать мне каждое утро",
                callback_data="daily_reminder_on",
            )],
        )
    kb.inline_keyboard[:] = with_ny_offer(kb.inline_keyboard)
    await safe_edit(call.message, text, kb)
    await call.answer()


async def render_daily_reminder_settings(message: Message, user_id: int):
    on = await is_daily_reminder_on(user_id)
    if on:
        text = (
            "☀️ <b>Утреннее напоминание</b> · включено\n\n"
            f"Каждый день около <b>{DAILY_REMINDER_HOUR:02d}:{DAILY_REMINDER_MINUTE:02d}</b> "
            "(по Москве) пришлю короткое сообщение: карта дня готова.\n\n"
            "Можно выключить в любой момент."
        )
        rows = [
            [InlineKeyboardButton(text="🔕 Выключить", callback_data="daily_reminder_off")],
            [InlineKeyboardButton(text="🃏 Карта дня сейчас", callback_data="card_of_day")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]
    else:
        text = (
            "☀️ <b>Утреннее напоминание</b> · выключено\n\n"
            "Если включишь — раз в день мягко напомню про карту дня и гороскоп.\n"
            f"Время: около <b>{DAILY_REMINDER_HOUR:02d}:{DAILY_REMINDER_MINUTE:02d}</b> по Москве.\n\n"
            "Выключить можно одной кнопкой в любом напоминании."
        )
        rows = [
            [InlineKeyboardButton(text="✅ Включить", callback_data="daily_reminder_on")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]
    await safe_edit(message, text, InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data == "daily_reminder_settings")
async def daily_reminder_settings(call: CallbackQuery):
    await render_daily_reminder_settings(call.message, call.from_user.id)
    await call.answer()


@dp.callback_query(F.data == "daily_reminder_on")
async def daily_reminder_on(call: CallbackQuery):
    await add_user(
        call.from_user.id,
        call.from_user.username,
        call.from_user.first_name,
    )
    await set_daily_reminder(call.from_user.id, True)
    await log_click(call.from_user.id, "daily_reminder_on")
    await call.answer("Напоминание включено", show_alert=True)
    await render_daily_reminder_settings(call.message, call.from_user.id)


@dp.callback_query(F.data == "daily_reminder_off")
async def daily_reminder_off(call: CallbackQuery):
    await set_daily_reminder(call.from_user.id, False)
    await log_click(call.from_user.id, "daily_reminder_off")
    await call.answer("Больше не буду напоминать", show_alert=True)
    text = (
        "☀️ Утренние напоминания выключены.\n\n"
        "Снова включить можно в главном меню → «Утреннее напоминание»."
    )
    await safe_edit(
        call.message,
        text,
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="☀️ Включить снова", callback_data="daily_reminder_on")],
            [InlineKeyboardButton(text="🃏 Карта дня", callback_data="card_of_day")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]),
    )


async def send_daily_reminders():
    users = await list_daily_reminder_users()
    if not users:
        return
    text = (
        "☀️ <b>Доброе утро</b>\n\n"
        "Твоя карта дня готова — мягкий ориентир на сегодня.\n"
        "Можно сразу глянуть и гороскоп."
    )
    kb = daily_reminder_kb()
    for uid in users:
        try:
            await bot.send_message(uid, text, reply_markup=kb)
            await asyncio.sleep(0.05)
        except Exception:
            logging.exception("Не удалось отправить утреннее напоминание %s", uid)


@dp.callback_query(F.data == "horoscope")
async def horoscope_menu(call: CallbackQuery):
    await log_click(call.from_user.id, "horoscope")
    kb = [[InlineKeyboardButton(text=name, callback_data=f"hor_{code}")] for code, name in zodiacs.items()]
    kb.append([InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")])
    await safe_edit(
        call.message,
        "🌟 <b>Гороскоп на сегодня</b> · бесплатно\nВыберите знак:",
        InlineKeyboardMarkup(inline_keyboard=kb)
    )


@dp.callback_query(F.data.startswith("hor_"))
async def send_horoscope(call: CallbackQuery):
    sign = call.data[4:]
    name = zodiacs.get(sign, sign)
    await safe_edit(call.message, f"🌟 Загружаю гороскоп для <b>{name}</b>...")
    text = (
        f"🌟 <b>Гороскоп — {name}</b> · бесплатно\n\n{get_horoscope(sign)}\n\n"
        "Если хочешь разобрать свою ситуацию — есть экспресс. Ответ в течение 24 часов."
    )
    kb = after_value_kb("horoscope")
    kb.inline_keyboard[:] = with_ny_offer(kb.inline_keyboard)
    await safe_edit(call.message, text, kb)
    await call.answer()


@dp.callback_query(F.data == "mini_spread_intro")
async def mini_spread_intro(call: CallbackQuery):
    left = await mini_spread_remaining(call.from_user.id)
    if left <= 0:
        text = (
            f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
            f"На сегодня лимит исчерпан ({MINI_SPREAD_DAILY_LIMIT} из {MINI_SPREAD_DAILY_LIMIT}).\n"
            "Завтра снова будет доступно.\n"
            "Если нужен ответ на свою ситуацию — можно взять экспресс."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=with_ny_offer([
            [InlineKeyboardButton(text="⚡️ Экспресс · 990 ₽", callback_data="express_spread")],
            [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]))
        await safe_edit(call.message, text, kb)
        await call.answer()
        return

    text = (
        f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
        f"Сегодня доступно: <b>{left}</b> из {MINI_SPREAD_DAILY_LIMIT}.\n\n"
        "Это случайная карта-подсказка на сейчас. "
        "Она не отвечает на конкретный вопрос и не разбирает твою ситуацию.\n\n"
        "Если нужен ответ именно на свой вопрос — после карты можно взять экспресс."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔮 Получить карту", callback_data="mini_spread")],
        [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")]
    ])
    await safe_edit(call.message, text, kb)
    await call.answer()


@dp.callback_query(F.data == "mini_spread")
async def mini_spread(call: CallbackQuery):
    left_before = await mini_spread_remaining(call.from_user.id)
    if left_before <= 0:
        await call.answer("Лимит на сегодня закончился", show_alert=True)
        text = (
            f"✨ <b>Мини-расклад</b>\n\n"
            f"Бесплатный лимит на сегодня исчерпан ({MINI_SPREAD_DAILY_LIMIT}/{MINI_SPREAD_DAILY_LIMIT}).\n\n"
            "Если нужен ответ на свою ситуацию — можно взять экспресс."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=with_ny_offer([
            [InlineKeyboardButton(text="⚡️ Экспресс-расклад · 990 ₽", callback_data="express_spread")],
            [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
            [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]))
        await safe_edit(call.message, text, kb)
        return

    await log_click(call.from_user.id, "mini_spread")
    left_after = left_before - 1
    card = random.choice(TAROT_CARDS)
    text = (
        f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
        f"Случайная карта: <b>{card['name']}</b>\n\n"
        f"{card['text']}\n\n"
        "Это общая подсказка, не ответ на конкретный вопрос.\n\n"
        f"Осталось сегодня: <b>{left_after}</b> из {MINI_SPREAD_DAILY_LIMIT}"
    )

    rows = with_ny_offer([
        [InlineKeyboardButton(text="⚡️ Экспресс-расклад · 990 ₽", callback_data="express_spread")],
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
    ])
    if left_after > 0:
        rows.append([InlineKeyboardButton(text="🔄 Ещё один расклад", callback_data="mini_spread")])
    else:
        text += "\n\nЛимит на сегодня закончился. Завтра снова будет доступно."
    rows.append([InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")])

    await safe_edit(call.message, text, InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


# ================= ЭКСПРЕСС-РАСКЛАД =================
@dp.callback_query(F.data == "express_spread")
async def express_spread(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await log_click(call.from_user.id, "express_spread")
    text = (
        "⚡️ <b>Экспресс-расклад</b>\n\n"
        "<b>Что получишь:</b> разбор одной ситуации на 1–3 картах. "
        "Ответ голосом на 10–15 минут. "
        "Это не предсказание судьбы, а ясный взгляд на то, что сейчас важно.\n\n"
        "<b>Как выглядит ответ:</b>\n"
        "«Сейчас ты стоишь между привычным и новым. "
        "Карты показывают, что решение уже почти принято, "
        "а сомнение держит страх ошибиться. "
        "Опора — назвать один следующий шаг, не весь план.»\n\n"
        "<b>4 шага:</b> ситуация → имя → дата рождения → оплата.\n"
        "Чем подробнее ситуация, тем конкретнее ответ.\n\n"
        f"<b>Цена:</b> {EXPRESS_PRICE} ₽\n"
        "<b>Длительность:</b> голосовое сообщение на 10–15 минут\n"
        "<b>Срок:</b> в течение 24 часов после оплаты.\n\n"
        "Если хочется глубже — есть аудио-расклад на 60 минут.\n\n"
        "❌ Не работаю с темами смерти, здоровья и беременности."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Оформить экспресс", callback_data="lead_express")],
        [InlineKeyboardButton(text="💳 Полный расклад · 60 мин", callback_data="order_spread")],
        [InlineKeyboardButton(text="Написать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
    ])
    await safe_edit(call.message, text, kb)
    await call.answer()


@dp.callback_query(F.data == "lead_express")
async def lead_express(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_express")
    await state.clear()
    await state.update_data(flow="express", topic="Экспресс")
    await state.set_state(LeadStates.express_question)
    await safe_edit(
        call.message,
        "⚡️ <b>Экспресс-расклад</b>\n\n"
        "Шаг 1/4 — опиши <b>ситуацию и вопрос</b>.\n\n"
        "Чем подробнее расскажешь контекст — тем конкретнее будет ответ.\n\n"
        "Хорошо: что происходит, кто участвует, что уже пробовала, "
        "какой выбор стоит сейчас.\n"
        "Слабо: «Что меня ждёт?» без деталей.\n\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")]
        ]),
    )
    await call.answer()


@dp.message(LeadStates.express_question)
async def express_question(message: Message, state: FSMContext):
    question = message_text(message)
    if question is None:
        await message.answer(NEED_TEXT_HINT)
        return
    if len(question) < 10:
        await message.answer(
            "Слишком коротко. Добавь деталей: что происходит и о чём именно вопрос."
        )
        return
    if len(question) > 1200:
        await message.answer("Сожми описание примерно до одной–двух страниц чата.")
        return

    await state.update_data(situation=question)
    await state.set_state(LeadStates.express_name)
    await message.answer(
        "⚡️ <b>Экспресс-расклад</b>\n\n"
        "Шаг 2/4 — напиши <b>имя</b>.\n\n"
        "Отмена: /cancel",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")]
        ]),
    )


@dp.message(LeadStates.express_name)
async def express_name(message: Message, state: FSMContext):
    name = message_text(message)
    if name is None:
        await message.answer(NEED_TEXT_HINT)
        return
    if len(name) < 2:
        await message.answer("Напиши имя целиком — хотя бы 2 буквы.")
        return
    await state.update_data(client_name=name)
    await state.set_state(LeadStates.express_birthdate)
    await message.answer(
        "⚡️ <b>Экспресс-расклад</b>\n\n"
        f"Имя: <b>{h(name)}</b>\n\n"
        "Шаг 3/4 — дата рождения в формате:\n"
        "<code>ДД.ММ.ГГГГ</code>\n"
        "Пример: <code>14.03.1995</code>\n\n"
        "Отмена: /cancel",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")]
        ]),
    )


@dp.message(LeadStates.express_birthdate)
async def express_birthdate(message: Message, state: FSMContext):
    raw = message_text(message)
    if raw is None:
        await message.answer(NEED_TEXT_HINT)
        return
    try:
        birth = datetime.strptime(raw, "%d.%m.%Y")
        if birth.year < 1930 or birth > datetime.now():
            raise ValueError("range")
    except ValueError:
        await message.answer(
            "Не поняла дату. Пришли в формате <code>ДД.ММ.ГГГГ</code>\n"
            "Пример: <code>14.03.1995</code>"
        )
        return

    data = await state.get_data()
    situation = data.get("situation", "—")
    client_name = data.get("client_name", "—")
    request_text = (
        f"Имя: {client_name}\n"
        f"Дата рождения: {raw}\n"
        f"Ситуация / вопрос:\n{situation}"
    )
    await state.update_data(
        client_birthdate=raw,
        request_text=request_text,
    )
    await offer_express_payment(message, message.from_user, state)


async def offer_express_payment(message: Message, user, state: FSMContext):
    price = EXPRESS_PRICE
    answer_label = "голосом (10–15 мин)"
    data = await state.get_data()
    request_text = data.get("request_text", "—")
    client_name = data.get("client_name", "—")
    client_birthdate = data.get("client_birthdate", "—")
    situation = data.get("situation", "—")
    order = {
        "product": "express",
        "topic": "Экспресс",
        "urgency": "До 24 часов после оплаты",
        "format_choice": f"Экспресс · голос 10–15 мин · {price} ₽",
        "request_text": request_text,
        "answer_label": answer_label,
    }
    await state.update_data(**order, price=price)
    details = (
        "⚡️ <b>Экспресс-расклад</b>\n\n"
        f"<b>Имя:</b> {h(client_name)}\n"
        f"<b>Дата рождения:</b> {h(client_birthdate)}\n"
        f"<b>Ситуация:</b> {h(situation)}\n"
        f"<b>Формат ответа:</b> {h(answer_label)}\n"
        "<b>Длительность:</b> голосовое сообщение на 10–15 минут\n\n"
        "Расклад будет готов в течение 24 часов после оплаты."
    )

    if payments_enabled():
        try:
            text, kb = await create_payment_offer(
                user,
                amount=price,
                description=f"Экспресс-расклад, {answer_label}",
                order=order,
                details=details,
                cancel_cb="express_spread",
            )
        except PaymentError:
            logging.exception("Не удалось создать платёж ЮMoney")
            await message.answer(
                details + "\n\nНе получилось открыть оплату. Напиши в личку.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="💬 Написать", url="https://t.me/taro_darinsight")],
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")],
                ]),
            )
            return
        await state.clear()
        await message.answer(text, reply_markup=kb)
        return

    await state.set_state(LeadStates.express_payment)
    text = (
        f"{details}\n\n"
        f"Шаг 4/4 — оплата <b>{price} ₽</b>\n\n"
        f"{PAYMENT_DETAILS}\n\n"
        "Когда перевод сделан — нажми кнопку ниже. "
        "Я подтвержу приём и назову срок ответа."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я оплатил(а)", callback_data="express_paid")],
        [InlineKeyboardButton(text="💬 Реквизиты в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="express_spread")],
    ])
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.in_({"express_fmt_text", "express_fmt_voice"}))
async def express_choose_format(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("request_text"):
        await call.answer("Сначала оформи экспресс заново", show_alert=True)
        return
    await call.answer()
    await offer_express_payment(call.message, call.from_user, state)


@dp.callback_query(F.data == "express_paid", LeadStates.express_payment)
async def express_paid(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    question = data.get("request_text", "—")
    price = data.get("price", EXPRESS_PRICE)
    deadline = express_deadline_str()
    source = await get_user_source(call.from_user.id)

    lead_id = await save_lead(
        user_id=call.from_user.id,
        username=call.from_user.username,
        first_name=call.from_user.first_name,
        source=source,
        topic=data.get("topic", "Экспресс"),
        urgency=data.get("urgency", "До 24 часов после оплаты"),
        format_choice=data.get("format_choice", f"Экспресс · {price} ₽"),
        request_text=question,
    )
    await log_click(call.from_user.id, "lead_submitted_express")
    await state.clear()

    text = (
        f"✅ <b>Принято!</b> Заявка #{lead_id}\n\n"
        f"Вопрос зафиксирован. Отвечу <b>до {deadline}</b> "
        "(в пределах 24 часов).\n\n"
        "Если нужно уточнить детали оплаты — напишу в личку."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")],
        [InlineKeyboardButton(text="Написать", url="https://t.me/taro_darinsight")],
    ])
    await safe_edit(call.message, text, kb)
    await call.answer()

    await notify_admin_lead(
        lead_id,
        call.from_user,
        source,
        {
            **data,
            "urgency": f"{data.get('urgency', 'До 24 ч')} · дедлайн до {deadline}",
            "format_choice": f"{data.get('format_choice')} · клиент отметил оплату",
        },
        question,
    )


@dp.callback_query(F.data.startswith("yk:"))
async def yk_check(call: CallbackQuery):
    yk_id = call.data.removeprefix("yk:")
    row = await get_payment(yk_id)
    if not row or (row["user_id"] != call.from_user.id and call.from_user.id != ADMIN_ID):
        await call.answer("Платёж не найден", show_alert=True)
        return
    if row["status"] == "succeeded":
        await call.answer("Оплата уже подтверждена", show_alert=True)
        return
    if not yoomoney_enabled():
        await call.answer("ЮMoney не настроена", show_alert=True)
        return
    try:
        status = "succeeded" if await yoomoney_label_paid(yk_id) else "pending"
    except PaymentError:
        logging.exception("Проверка платежа %s", yk_id)
        await call.answer("Платёж пока не проверить. Попробуй через минуту.", show_alert=True)
        return

    if status == "succeeded":
        text = await complete_if_pending(row)
        if text:
            await safe_edit(call.message, text, paid_menu_kb())
            await call.answer("Оплата прошла")
        else:
            await call.answer("Оплата уже подтверждена", show_alert=True)
        return
    await call.answer("Платёж ещё не поступил. Если только что оплатили — подожди минуту.", show_alert=True)


# ================= ПОЛНЫЕ ТЕКСТЫ УСЛУГ =================
@dp.callback_query(F.data == "order_spread")
async def order_spread(call: CallbackQuery):
    await log_click(call.from_user.id, "order_spread")
    text = """🃏 <b>Заказать личный расклад</b>
<b>Стоимость: от 2500 ₽</b>

Привет! Я занимаюсь Таро уже 5 лет и смотрю на карты не как на магию, а как на мощный инструмент работы с бессознательным.

Это глубокая психологическая работа: карты помогают вытащить на поверхность то, что ты уже знаешь внутри, но пока не можешь сформулировать сам. Я не провожу ритуалы, не работаю с «энергетикой» и не даю «предсказаний судьбы». Только честный разбор ситуации через архетипы и психологию.

<b>Что я предлагаю:</b>
• Помогаю правильно подобрать расклад именно под твой запрос
• Вместе формулируем точные и глубокие вопросы
• Делаю полноценный личный расклад длительностью 60 минут в аудиоформате
• Аудио остаётся у тебя — можно переслушивать и ловить новые инсайты

<b>Стоимость:</b> от 2500 ₽ — зависит от сложности запроса и формата расклада. Точную сумму согласуем после уточнения темы.

<b>Важные ограничения:</b>
❌ Не работаю с темами смерти, здоровья и беременности

<b>Как это происходит:</b>
1. Ты оставляешь заявку в боте
2. Мы вместе уточняем ситуацию и подбираем подходящий расклад
3. Оплачиваешь
4. Я делаю расклад и присылаю тебе подробное аудио (60 минут)

Готова погрузиться в настоящий психологический разбор через Таро?"""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="Написать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "birth_profile")
async def birth_profile(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await log_click(call.from_user.id, "birth_profile")
    text = """🃏 <b>Таро-профиль по дате рождения — 5475 ₽</b>

Персональный психологический портрет на 8–10 страниц в красивом PDF.

Я рассчитываю ваш основной Аркан (и дополнительные карты) по дате рождения и даю глубокий разбор через призму психологии и архетипов Таро. Без магии, ритуалов и «предсказаний» — только работа с бессознательным.

<b>Что внутри PDF:</b>
• Титульная страница с вашим Арканом
• Методика расчёта
• Подробный психологический портрет (2–3 страницы)
• Сильные стороны, таланты, ресурс
• Теневые аспекты и внутренние вызовы
• Как Аркан проявляется в отношениях, карьере, саморазвитии
• Практические рекомендации
• Вопросы для саморефлексии и дальнейшей работы

<b>Стоимость:</b> 5475 ₽

Чтобы оформить — нажми кнопку ниже и укажи имя и дату рождения. После заявки пришлю способ оплаты."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заказать профиль (имя + дата)", callback_data="lead_profile")],
        [InlineKeyboardButton(text="Написать", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "month_arcan")
async def month_arcan(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await log_click(call.from_user.id, "month_arcan")
    text = """🃏 <b>Аркан Месяца по дате рождения — 399 ₽</b>

Аркан Месяца — твой персональный архетип на текущий месяц.

Это короткий, но очень точный и полезный психологический разбор твоей главной энергии месяца по дате рождения.

Я рассчитываю Аркан Месяца (личный архетип, который наиболее сильно проявляется у тебя именно сейчас) и даю глубокий, но практичный разбор с психологической точки зрения.

<b>Что ты получишь в PDF:</b>
• Титульная страница с твоим Арканом Месяца + красивым изображением карты
• Подробный психологический портрет энергии этого месяца
• Что этот Аркан даёт тебе (ресурсы, возможности, таланты)
• Главные вызовы и теневая сторона
• Как лучше всего проживать этот месяц (отношения, работа, саморазвитие)
• Практические рекомендации и вопросы для размышления

Объём: 3–5 страниц — удобно читать за один раз и возвращаться к нему в течение месяца.
Срок подготовки: в течение 24 часов после оплаты и получения даты рождения."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заказать Аркан (имя + дата)", callback_data="lead_arcan")],
        [InlineKeyboardButton(text="Заказать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "about")
async def about(call: CallbackQuery):
    text = """🪴 <b>Обо мне</b>

Привет! Я Дарья — гештальт-терапевт и таролог.

Я создала этот бот, чтобы вся полезная информация, услуги и возможности были собраны в одном удобном месте.

Я работаю на стыке психологии и Таро, но никогда не ухожу в мистику и гадания. Для меня Таро — это мощный психологический инструмент, который помогает мягко подсветить те части нас, которые мы привыкли прятать или не замечать. А гештальт-терапия даёт возможность честно и бережно с этим работать, решать внутренние задачи и двигаться дальше.

Каждый из нас иногда нуждается в безопасном пространстве, где можно наконец посмотреть на то, что раньше было сложно увидеть. Моя главная задача — создать такое пространство: комфортное, мягкое и честное.

Я очень люблю свою работу и подхожу к ней с большой заботой. Здесь нет резких «пробиваний» и травматичных разборок — только уважение к вашему темпу, поддержка и постепенное движение к изменениям.

<b>Что можно заказать в боте:</b>
• <b>Экспресс-расклад</b> — 1 вопрос, голос 10–15 мин, ответ за 24 ч · 990 ₽
• <b>Консультация психолога</b> (гештальт) — 50 мин / 3000 ₽ или 100 мин / 6000 ₽
• <b>Аудио-расклад Таро</b> — от 2500 ₽
• <b>Таро-профиль</b> по дате рождения — 5475 ₽
• <b>Аркан месяца</b> — 399 ₽
• Бесплатно: карта дня, гороскоп, мини-расклад

Если вы здесь — значит, уже сделали важный шаг к себе. Я рада быть рядом на этом пути ✨"""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Оставить заявку", callback_data="lead_chooser")],
        [InlineKeyboardButton(text="Спросить в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(call.message, text, kb)


def payment_order_data(pay: dict) -> dict:
    try:
        data = json.loads(pay.get("order_json") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_ny_lead(lead: dict) -> bool:
    topic = (lead.get("topic") or "").strip().lower()
    return "2027" in topic or "взять с собой" in topic


def lead_voice_wait_line(lead: dict) -> str:
    topic = (lead.get("topic") or "").lower()
    fmt = (lead.get("format") or "").lower()
    is_express = "экспресс" in topic or "экспресс" in fmt
    if not is_express:
        return ""
    status = lead.get("status") or "new"
    if status == "done":
        return "Голос уже отправлен."
    if status == "canceled":
        return ""
    urgency = lead.get("urgency") or ""
    if "отвечу до" in urgency:
        deadline = urgency.split("отвечу до", 1)[1].strip()
        return f"Голос пришлю до {h(deadline)}."
    return "Голос пришлю в течение 24 часов после оплаты."


def ny_order_user_block(order: dict) -> str:
    created = (order.get("created_at") or "")[:16].replace("T", " ")
    status = order.get("status")
    title = "Что взять с собой в 2027"
    if status in ("awaiting_payment", "payment_sent"):
        head = f"⏳ Ждёт оплату · {title} · {NY_PRICE} ₽"
        wait = "После оплаты голос на 10–15 минут пришлю до 30 декабря."
    elif status == "paid":
        head = f"🎙 Оплачено · {title}"
        wait = "Голос на 10–15 минут пришлю до 30 декабря."
    elif status == "answer_sent":
        head = f"✅ Ответ отправлен · {title}"
        wait = "Голос уже отправлен."
    else:
        head = f"{h(NY_STATUS_LABELS.get(status, status))} · {title}"
        wait = ""
    lines = [head]
    if wait:
        lines.append(wait)
    if created:
        lines.append(h(created))
    return "\n".join(lines)


@dp.callback_query(F.data == "my_orders")
async def my_orders(call: CallbackQuery):
    leads = [
        lead for lead in await list_user_leads(call.from_user.id)
        if not is_ny_lead(lead)
    ]
    payments = [
        pay for pay in await list_user_open_payments(call.from_user.id)
        if payment_order_data(pay).get("product") != "ny2027"
    ]
    ny_orders = await list_user_ny_orders(call.from_user.id)
    if not leads and not payments and not ny_orders:
        text = (
            "📦 <b>Мои заказы</b>\n\n"
            "Пока пусто. Когда оформишь экспресс, расклад на 2027, аркан, "
            "профиль, аудио-расклад или консультацию — статус появится здесь.\n\n"
            "Экспресс: голос в течение 24 часов после оплаты.\n"
            "Расклад на 2027: голос до 30 декабря."
        )
    else:
        parts = ["📦 <b>Мои заказы</b>\n"]
        for order in ny_orders:
            parts.append(ny_order_user_block(order))
        for pay in payments:
            created = (pay.get("created_at") or "")[:16].replace("T", " ")
            order = payment_order_data(pay)
            wait = ""
            if order.get("product") == "express":
                wait = "\nПосле оплаты голос пришлю в течение 24 часов."
            parts.append(
                f"⏳ Ожидает оплату · {h(pay.get('description') or 'заказ')} · "
                f"{pay.get('amount_rub') or '—'} ₽"
                f"{wait}\n"
                f"{h(created)}"
            )
        for lead in leads:
            status = LEAD_STATUS_LABELS.get(lead.get("status") or "new", lead.get("status"))
            created = (lead.get("created_at") or "")[:16].replace("T", " ")
            wait = lead_voice_wait_line(lead)
            block = (
                f"{status} · #{lead['id']} · {h(lead.get('topic') or '—')}\n"
                f"{h(lead.get('format') or '—')}"
            )
            if wait:
                block += f"\n{wait}"
            block += f"\n{h(created)}"
            parts.append(block)
        text = "\n\n".join(parts)
    await safe_edit(
        call.message,
        text[:3900],
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="my_orders")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
        ]),
    )
    await call.answer()


@dp.callback_query(F.data == "ny_offer")
async def ny_offer_button(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await open_ny_offer(call.message, call.from_user.id, state, edit=True)


@dp.callback_query(F.data == "back_to_main")
async def back_to_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_main_menu(call.message, call.from_user.id, edit=True)
    await call.answer()


@dp.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery, state: FSMContext):
    if await check_subscriptions(call.from_user.id):
        await call.answer()
        await call.message.edit_text("✅ <b>Канал добавлен.</b>\nДобро пожаловать ❤️")
        await after_subscribe_flow(call.message, call.from_user.id, edit=False, state=state)
    else:
        await call.answer(
            "Сначала добавь канал @darinsight: «Добавить в новости», затем «Добавить в чаты»",
            show_alert=True,
        )


@dp.message(CommandStart())
async def start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    payload = (command.args or "").strip()
    source = payload if payload in REEL_LANDINGS or payload.startswith("rels_") else (payload or None)

    await add_user(
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name,
        source=source if source else None,
    )
    if source:
        await set_user_source(message.from_user.id, source)
        await log_click(message.from_user.id, f"start_{source}")

    subscribed = await check_subscriptions(message.from_user.id)

    if payload == "vzyat":
        await set_user_source(message.from_user.id, "vzyat")
        if not subscribed:
            await message.answer(
                CHANNEL_OPEN_STEPS,
                reply_markup=get_subscribe_keyboard(),
            )
            return
        await open_ny_offer(message, message.from_user.id, state)
        return

    if not subscribed:
        if source in REEL_LANDINGS:
            welcome = REEL_LANDINGS[source]["welcome"]
        else:
            welcome = (
                "👋 Привет, я Дарья — таролог и гештальт-терапевт.\n\n"
                "В боте можно:\n"
                "• бесплатно открыть карту дня и мини-расклад\n"
                "• быстро разобрать одну ситуацию\n"
                "• записаться на консультацию психолога\n\n"
                + CHANNEL_OPEN_STEPS
            )
        await message.answer(
            welcome,
            reply_markup=get_subscribe_keyboard(),
        )
        return

    # Уже подписан
    if source in REEL_LANDINGS:
        await deliver_reel_gift(message, message.from_user.id, source, edit=False)
    else:
        await show_main_menu(message, message.from_user.id, edit=False)


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено")
    await show_main_menu(message, message.from_user.id, edit=False)


@dp.message(Command("admin"))
async def admin_cmd(message: Message):
    if message.from_user.id == ADMIN_ID:
        counts = await count_leads_by_status()
        await message.answer(
            "🛠 <b>Админ-панель</b>\n\n"
            f"🆕 Новых заявок: <b>{counts.get('new', 0)}</b>\n"
            f"🔄 В работе: <b>{counts.get('in_progress', 0)}</b>\n"
            f"✅ Готово: <b>{counts.get('done', 0)}</b>\n"
            f"🎄 Расклад 2027, ждут голос: <b>{await count_ny_waiting_voice()}</b>",
            reply_markup=await admin_home_kb(),
        )


# ================= РАСКЛАД «ЧТО ВЗЯТЬ С СОБОЙ В 2027» =================
NY_PRICE = 1290
NY_CLOSE_AT = datetime(2026, 12, 30, 0, 0)
NY_REPORT_AT = datetime(2026, 12, 30, 12, 0)
NY_STATUS_LABELS = {
    "awaiting_payment": "ждёт оплату",
    "payment_sent": "оплата прислана",
    "paid": "оплачено",
    "answer_sent": "ответ отправлен",
    "closed_unpaid": "закрыто без оплаты",
}
NY_DATE_RE = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b")
NY_OFFER_TEXT = (
    "🎄 Расклад «Что взять с собой в 2027» ✨\n\n"
    "Я смотрю три точки:\n"
    "• что оставить в 2026\n"
    "• на что опереться\n"
    "• какой шаг сделать в январе\n\n"
    "🎙 Голос на 10–15 минут\n"
    "💫 Цена — 1290 ₽\n"
    "📅 Заказы до 29 декабря, ответ до 30 декабря\n\n"
    "✍️ <b>Сейчас напиши одним текстовым сообщением:</b>\n"
    "имя, дату рождения и, если хочешь, одну фразу — "
    "что сейчас важнее: отношения, работа, состояние или другое.\n\n"
    "Пример:\n"
    "<code>Анна, 12.03.1994, сейчас важнее отношения</code>\n\n"
    "Длинное описание года не нужно. Голосовые и фото здесь не подойдут."
)
NY_NO_DATE_TEXT = (
    "✍️ Не вижу дату рождения. Напиши, пожалуйста, одним текстовым сообщением: "
    "имя, дата рождения и, если хочешь, одна фраза.\n"
    "Пример: <code>Анна, 12.03.1994, сейчас важнее отношения</code>\n\n"
    "Дата подходит в виде 12.03.1994, 12/03/1994 или 12-03-1994."
)
NY_PAID_ACK_TEXT = (
    "Подтверждение получила. Проверю оплату и пришлю голосовой ответ до 30 декабря."
)
NY_CLOSED_TEXT = (
    "Набор на расклад «Что взять с собой в 2027» уже закрыт. "
    "Можно задать один короткий вопрос или записаться на полный разбор."
)


def moscow_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Moscow")).replace(tzinfo=None)
    except Exception:
        return datetime.now()


def ny_orders_open(now: datetime | None = None) -> bool:
    return (now or moscow_now()) < NY_CLOSE_AT


def ny_birthdate_ok(text: str) -> bool:
    match = NY_DATE_RE.search(text or "")
    if not match:
        return False
    day, month, year = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return 1900 <= year <= moscow_now().year


def ny_closed_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Полный разбор", url="https://t.me/taro_darinsight")],
    ])


def ny_pay_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Я оплатила", callback_data=f"ny_paid:{order_id}")],
    ])


def ny_admin_kb(order_id: int, user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    if user_id:
        rows.append([InlineKeyboardButton(text="Написать", url=f"tg://user?id={user_id}")])
    rows.extend([
        [InlineKeyboardButton(text="Оплата получена", callback_data=f"ny_adm_paid:{order_id}")],
        [InlineKeyboardButton(text="Ответ отправлен", callback_data=f"ny_adm_sent:{order_id}")],
        [InlineKeyboardButton(text="Закрыть без оплаты", callback_data=f"ny_adm_close:{order_id}")],
        [InlineKeyboardButton(text="К списку 2027", callback_data="admin_ny")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ny_accept_text() -> str:
    return (
        "Приняла.\n\n"
        "Расклад: что взять с собой в 2027.\n"
        "Длительность: голосовое сообщение на 10–15 минут.\n"
        f"Сумма: {NY_PRICE} ₽.\n"
        "Ответ пришлю до 30 декабря."
    )


def ny_offer_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")],
    ])


async def open_ny_offer(
    message: Message,
    user_id: int,
    state: FSMContext | None = None,
    edit: bool = False,
):
    if not ny_orders_open():
        if state:
            await state.clear()
        if edit:
            await safe_edit(message, NY_CLOSED_TEXT, ny_closed_kb())
        else:
            await message.answer(NY_CLOSED_TEXT, reply_markup=ny_closed_kb())
        return
    if state:
        await state.set_state(NyStates.waiting_application)
    if edit:
        await safe_edit(message, NY_OFFER_TEXT, ny_offer_kb())
    else:
        await message.answer(NY_OFFER_TEXT, reply_markup=ny_offer_kb())


async def count_ny_waiting_voice() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM ny_orders WHERE status = 'paid'"
        ) as cur:
            row = await cur.fetchone()
            return int(row[0] or 0) if row else 0


async def list_ny_waiting_voice(limit: int = 20) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM ny_orders
            WHERE status = 'paid'
            ORDER BY id
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]


async def list_user_ny_orders(user_id: int, limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM ny_orders
            WHERE user_id = ?
              AND status IN ('awaiting_payment', 'payment_sent', 'paid', 'answer_sent')
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]


async def get_ny_order(order_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM ny_orders WHERE id = ?", (order_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def latest_ny_order_for_payment(user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM ny_orders
            WHERE user_id = ? AND status IN ('awaiting_payment', 'payment_sent')
            ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_ny_order(user, request_text: str) -> int:
    now = moscow_now().isoformat(timespec="seconds")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO ny_orders (user_id, username, first_name, request_text, status, created_at)
            VALUES (?, ?, ?, ?, 'awaiting_payment', ?)
            """,
            (user.id, user.username, user.first_name, request_text, now),
        )
        await db.commit()
        return cur.lastrowid


async def set_ny_status(order_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE ny_orders SET status = ? WHERE id = ?", (status, order_id))
        await db.commit()


async def save_ny_proof(order_id: int, proof: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT payment_proof FROM ny_orders WHERE id = ?",
            (order_id,),
        ) as cur:
            row = await cur.fetchone()
        previous = row[0] if row and row[0] else ""
        saved = f"{previous}\n{proof}".strip() if previous else proof
        await db.execute(
            """
            UPDATE ny_orders
            SET payment_proof = ?,
                status = CASE WHEN status = 'awaiting_payment' THEN 'payment_sent' ELSE status END
            WHERE id = ?
            """,
            (saved, order_id),
        )
        await db.commit()


async def mark_ny_ack_sent(order_id: int) -> bool:
    """True, если это первое подтверждение и человеку ещё не писали."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE ny_orders
            SET payment_ack_sent = 1
            WHERE id = ? AND payment_ack_sent = 0
            """,
            (order_id,),
        )
        await db.commit()
        return cur.rowcount > 0


def ny_admin_text(order: dict, title: str) -> str:
    uname = f"@{order['username']}" if order.get("username") else "—"
    status = NY_STATUS_LABELS.get(order.get("status"), order.get("status"))
    proof = order.get("payment_proof") or "—"
    return (
        f"{title} #{order['id']}\n\n"
        f"Время: {h(order.get('created_at') or '—')}\n"
        f"Telegram ID: <code>{order['user_id']}</code>\n"
        f"Username: {h(uname)}\n"
        f"Заявка: {h(order.get('request_text') or '—')}\n"
        f"Статус: {h(status)}\n"
        f"Подтверждение оплаты: {h(proof)}"
    )


async def notify_admin_ny(order_id: int, title: str):
    if not ADMIN_ID:
        return
    order = await get_ny_order(order_id)
    if not order:
        return
    try:
        await bot.send_message(
            ADMIN_ID,
            ny_admin_text(order, title),
            reply_markup=ny_admin_kb(order_id, order["user_id"]),
        )
    except Exception:
        logging.exception("Не удалось отправить заявку на расклад 2027 админу")


async def accept_ny_payment_signal(message: Message, order: dict, proof: str):
    await save_ny_proof(order["id"], proof)
    first = await mark_ny_ack_sent(order["id"])
    if first:
        await message.answer(NY_PAID_ACK_TEXT)
        await notify_admin_ny(order["id"], "Оплата прислана по раскладу 2027")


async def send_ny_unanswered_report():
    if not ADMIN_ID:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT value FROM ny_meta WHERE key = 'report_sent'"
        ) as cur:
            row = await cur.fetchone()
        if row:
            return
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM ny_orders
            WHERE status = 'paid'
            ORDER BY id
            """
        ) as cur:
            rows = [dict(item) for item in await cur.fetchall()]
    if not rows:
        text = "30.12: оплаченных заявок на расклад 2027 без отметки ответа нет."
    else:
        lines = ["Оплаченные заявки на расклад 2027, ответ ещё не отмечен:", ""]
        for order in rows:
            uname = f"@{order['username']}" if order.get("username") else "—"
            lines.append(
                f"#{order['id']} · {order['created_at']} · {order['user_id']} · {uname}\n"
                f"{order['request_text']}"
            )
        text = "\n\n".join(lines)
    try:
        await bot.send_message(ADMIN_ID, text[:3900])
    except Exception:
        logging.exception("Не удалось отправить список заявок 2027")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO ny_meta (key, value) VALUES ('report_sent', ?)",
            (moscow_now().isoformat(timespec="seconds"),),
        )
        await db.commit()


@dp.message.outer_middleware()
async def ny_word_middleware(handler, event: Message, data: dict):
    text = event.text or ""
    if text.strip().casefold() == "взять":
        state = data.get("state")
        if not await check_subscriptions(event.from_user.id):
            await set_user_source(event.from_user.id, "vzyat")
            await event.answer(CHANNEL_OPEN_STEPS, reply_markup=get_subscribe_keyboard())
            return
        await open_ny_offer(event, event.from_user.id, state)
        return
    return await handler(event, data)


@dp.message(F.text.func(lambda text: (text or "").strip().casefold() == "взять"))
async def ny_word_entry(message: Message, state: FSMContext):
    if not await check_subscriptions(message.from_user.id):
        await set_user_source(message.from_user.id, "vzyat")
        await message.answer(CHANNEL_OPEN_STEPS, reply_markup=get_subscribe_keyboard())
        return
    await open_ny_offer(message, message.from_user.id, state)


@dp.message(NyStates.waiting_application)
async def ny_application(message: Message, state: FSMContext):
    text = message_text(message)
    if not text:
        await message.answer(NY_NO_DATE_TEXT)
        return
    if not ny_orders_open():
        await state.clear()
        await message.answer(NY_CLOSED_TEXT, reply_markup=ny_closed_kb())
        return
    if not ny_birthdate_ok(text):
        await message.answer(NY_NO_DATE_TEXT)
        return
    order_id = await create_ny_order(message.from_user, text)
    await state.clear()
    await notify_admin_ny(order_id, "Новая заявка на расклад 2027, ждёт оплату")
    if not payments_enabled():
        await message.answer(
            ny_accept_text()
            + "\n\nОплата сейчас не открывается. Напиши @taro_darinsight."
        )
        return
    order = {
        "product": "ny2027",
        "ny_order_id": order_id,
        "topic": "Что взять с собой в 2027",
        "format_choice": "Голос 10–15 минут",
        "request_text": text,
    }
    try:
        pay_text, kb = await create_payment_offer(
            message.from_user,
            amount=NY_PRICE,
            description="Расклад «Что взять с собой в 2027»",
            order=order,
            details=ny_accept_text(),
            cancel_cb="back_to_main",
        )
    except PaymentError:
        logging.exception("Не удалось создать оплату расклада 2027")
        await message.answer(
            ny_accept_text()
            + "\n\nНе получилось открыть оплату. Напиши @taro_darinsight."
        )
        return
    await message.answer(pay_text, reply_markup=kb)


async def ny_admin_set_status(call: CallbackQuery, status: str, title: str):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Недостаточно прав", show_alert=True)
        return
    order_id = int(call.data.split(":")[1])
    order = await get_ny_order(order_id)
    if not order:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await set_ny_status(order_id, status)
    await call.answer(title)
    updated = await get_ny_order(order_id)
    try:
        await call.message.edit_text(
            ny_admin_text(updated, title),
            reply_markup=ny_admin_kb(order_id, updated["user_id"] if updated else None),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data == "admin_ny")
async def admin_ny_list(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    orders = await list_ny_waiting_voice()
    if not orders:
        text = "🎄 <b>Расклад 2027</b>\n\nОплаченных заявок, которые ждут голосовой ответ, нет."
        buttons = [[InlineKeyboardButton(text="↩️ В админку", callback_data="admin_panel")]]
    else:
        lines = [
            "🎄 <b>Расклад 2027</b>",
            "",
            "Оплатили, голос ещё не отмечен:",
            "",
        ]
        buttons = []
        for order in orders:
            uname = f"@{order['username']}" if order.get("username") else "без username"
            lines.append(
                f"#{order['id']} · {h(uname)}\n{h(order.get('request_text') or '—')}"
            )
            buttons.append([
                InlineKeyboardButton(
                    text=f"#{order['id']} · {uname}",
                    callback_data=f"ny_adm_card:{order['id']}",
                ),
                InlineKeyboardButton(
                    text="Написать",
                    url=f"tg://user?id={order['user_id']}",
                ),
            ])
        buttons.append([InlineKeyboardButton(text="↩️ В админку", callback_data="admin_panel")])
        text = "\n\n".join(lines)
    await safe_edit(call.message, text[:3900], InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@dp.callback_query(F.data.startswith("ny_adm_card:"))
async def admin_ny_card(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    order_id = int(call.data.split(":")[1])
    order = await get_ny_order(order_id)
    if not order:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await safe_edit(
        call.message,
        ny_admin_text(order, "Расклад 2027"),
        ny_admin_kb(order_id, order["user_id"]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("ny_adm_paid:"))
async def ny_admin_paid(call: CallbackQuery):
    await ny_admin_set_status(call, "paid", "Оплата получена")


@dp.callback_query(F.data.startswith("ny_adm_sent:"))
async def ny_admin_sent(call: CallbackQuery):
    await ny_admin_set_status(call, "answer_sent", "Ответ отправлен")


@dp.callback_query(F.data.startswith("ny_adm_close:"))
async def ny_admin_close(call: CallbackQuery):
    await ny_admin_set_status(call, "closed_unpaid", "Закрыто без оплаты")


async def apply_bot_profile():
    """Описание на странице бота и в пустом чате. Обновляется при каждом запуске."""
    for language_code in ("", "ru"):
        try:
            await bot.set_my_short_description(
                short_description=BOT_SHORT_DESCRIPTION,
                language_code=language_code,
            )
            await bot.set_my_description(
                description=BOT_DESCRIPTION,
                language_code=language_code,
            )
        except Exception as exc:
            print(f"Не удалось обновить описание бота ({language_code or 'default'}): {exc}")


async def on_startup():
    await init_db()
    await apply_bot_profile()
    scheduler.start()
    if payments_enabled():
        scheduler.add_job(
            poll_payments,
            "interval",
            seconds=30,
            id="yk_poll",
            replace_existing=True,
        )
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Moscow")
    except Exception:
        tz = None
    try:
        from zoneinfo import ZoneInfo
        ny_tz = ZoneInfo("Europe/Moscow")
    except Exception:
        ny_tz = None
    if moscow_now() >= NY_REPORT_AT:
        await send_ny_unanswered_report()
    else:
        scheduler.add_job(
            send_ny_unanswered_report,
            "date",
            run_date=NY_REPORT_AT.replace(tzinfo=ny_tz) if ny_tz else NY_REPORT_AT,
            id="ny_unanswered_report",
            replace_existing=True,
        )
    scheduler.add_job(
        send_daily_reminders,
        "cron",
        hour=max(0, min(23, DAILY_REMINDER_HOUR)),
        minute=max(0, min(59, DAILY_REMINDER_MINUTE)),
        timezone=tz,
        id="daily_card_reminder",
        replace_existing=True,
    )
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT text, send_at FROM scheduled WHERE status='pending'") as cur:
            rows = await cur.fetchall()
    for text, send_at in rows:
        dt = datetime.fromisoformat(send_at)
        if dt > datetime.now():
            scheduler.add_job(do_scheduled_broadcast, "date", run_date=dt, args=[text])


@dp.message()
async def unknown_message(message: Message, state: FSMContext):
    if await state.get_state():
        await message.answer("Продолжи анкету текстом или нажми /cancel.")
        return
    if not await check_subscriptions(message.from_user.id):
        await message.answer(CHANNEL_OPEN_STEPS, reply_markup=get_subscribe_keyboard())
        return
    rows = [
        [InlineKeyboardButton(text="⚡️ Экспресс · голос · 990 ₽", callback_data="express_spread")],
    ]
    if ny_orders_open():
        rows.append([
            InlineKeyboardButton(text="✨ Что взять с собой в 2027", callback_data="ny_offer"),
        ])
    rows.append([InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")])
    await message.answer(
        "Я получила сообщение. Здесь я не разбираю вопрос сразу в переписке.\n\n"
        "Можно открыть меню или сразу взять экспресс — "
        "тогда я отвечу голосом на 10–15 минут в течение 24 часов.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def main():
    logging.basicConfig(level=logging.INFO)
    await on_startup()
    print("🤖 Бот с воронкой рилсов и заявками запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
