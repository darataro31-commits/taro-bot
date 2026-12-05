import asyncio
import logging
import os
import random
from datetime import datetime

import aiosqlite
import requests
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден в переменных окружения")

CHANNELS = ["@darinsight_psy", "@darinsight"]
DB_PATH = "bot_data.db"
MINI_SPREAD_DAILY_LIMIT = 3  # бесплатных мини-раскладов в сутки

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher(storage=MemoryStorage())
scheduler = AsyncIOScheduler()


class AdminStates(StatesGroup):
    waiting_broadcast = State()
    waiting_schedule_text = State()
    waiting_schedule_time = State()


class LeadStates(StatesGroup):
    # расклад
    topic = State()
    urgency = State()
    request_text = State()
    # аркан месяца
    arcan_birthdate = State()
    # психология / консультация
    consult_topic = State()
    consult_format = State()
    consult_text = State()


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
            "Сначала подпишись на 2 канала — открою короткий мини-разбор "
            "и покажу, чем могу помочь дальше."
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
            "Подпишись на 2 канала — открою мини-разбор по теме "
            "и варианты, как можно разобрать ситуацию глубже."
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
            "Подпишись на 2 канала — открою мини-разбор "
            "и следующий шаг, если захочешь углубиться."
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
        # миграция для старых БД
        try:
            await db.execute("ALTER TABLE users ADD COLUMN source TEXT")
        except Exception:
            pass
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


# ================= ПОДПИСКА =================
async def check_subscriptions(user_id: int) -> bool:
    for channel in CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status not in ("member", "administrator", "creator"):
                return False
        except Exception:
            return False
    return True


def get_subscribe_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 @darinsight_psy", url="https://t.me/darinsight_psy")],
        [InlineKeyboardButton(text="📢 @darinsight", url="https://t.me/darinsight")],
        [InlineKeyboardButton(text="✅ Я подписался(ась)", callback_data="check_sub")]
    ])


def after_value_kb(back_callback: str = "tarot_section"):
    """CTA после бесплатной ценности — заявка на расклад / оффер / назад."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data=back_callback)]
    ])


def reel_gift_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="🎴 В главное меню", callback_data="back_to_main")]
    ])


def lead_chooser_kb():
    """Выбор типа заявки с главного меню."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎧 Аудио-расклад · от 2500 ₽", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="lead_arcan")],
        [InlineKeyboardButton(text="🪴 Консультация · от 3000 ₽", callback_data="lead_consult")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_main")]
    ])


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
    {"name": "Шут", "text": "Сейчас хорошее время для чего-то нового. Не обязательно знать все шаги заранее — иногда важно просто сделать первый. Доверься себе чуть больше, чем обычно."},
    {"name": "Маг", "text": "У тебя уже есть всё необходимое, чтобы начать. Важно не ждать идеального момента, а собрать то, что есть, и направить это в одно направление."},
    {"name": "Верховная Жрица", "text": "Ответ уже есть внутри тебя. Сейчас полезнее прислушаться к себе, чем искать подтверждения снаружи. Дай себе немного тишины."},
    {"name": "Императрица", "text": "Тебе важно заботиться о себе и о том, что тебя питает. Когда ты в контакте с собой, многое начинает складываться мягче."},
    {"name": "Император", "text": "Сейчас полезно навести порядок и определить границы. Не обязательно контролировать всё — достаточно понять, за что ты отвечаешь, а за что нет."},
    {"name": "Иерофант", "text": "Посмотри, какие правила и установки ты несёшь из прошлого. Какие из них тебе помогают, а какие уже можно отпустить."},
    {"name": "Влюблённые", "text": "Сейчас важный выбор — не только внешний, но и внутренний. Обрати внимание, что для тебя по-настоящему ценно."},
    {"name": "Колесница", "text": "Ты уже в движении. Важно не рассеиваться, а держать фокус на том, куда ты действительно хочешь прийти."},
    {"name": "Сила", "text": "У тебя достаточно внутренней силы. Не нужно давить — мягкость и спокойствие сейчас работают лучше, чем усилие через силу."},
    {"name": "Отшельник", "text": "Тебе нужно немного времени наедине с собой. Ответы уже есть, просто сейчас слишком много внешнего шума."},
    {"name": "Колесо Фортуны", "text": "Ситуация находится в движении. Не всё зависит от тебя — иногда важно просто наблюдать и быть готовой к повороту."},
    {"name": "Справедливость", "text": "Сейчас важно быть честной с собой. Посмотри на ситуацию спокойно: что ты даёшь и что получаешь взамен."},
    {"name": "Повешенный", "text": "Иногда полезно остановиться и посмотреть на всё с другой стороны. То, что казалось тупиком, может оказаться паузой перед новым взглядом."},
    {"name": "Смерть", "text": "Один этап уже завершается. Чем спокойнее ты это признаешь, тем легче будет место для нового."},
    {"name": "Умеренность", "text": "Сейчас важно не крайности, а баланс. Маленькие шаги и умеренность дадут больше, чем резкие движения."},
    {"name": "Дьявол", "text": "Обрати внимание, за что ты держишься сильнее, чем нужно. Иногда то, что кажется опорой, уже стало ограничением."},
    {"name": "Башня", "text": "Что-то старое рушится, чтобы освободить место. Это может быть неприятно, но часто именно так приходит ясность."},
    {"name": "Звезда", "text": "У тебя уже есть внутренний свет и надежда. Важно бережно поддерживать это состояние, даже если сейчас кажется, что его мало."},
    {"name": "Луна", "text": "Сейчас многое не до конца ясно. Не торопись с выводами — дай себе время увидеть ситуацию спокойнее."},
    {"name": "Солнце", "text": "Есть повод порадоваться и признать, что уже получается. Даже маленькие успехи имеют значение."},
    {"name": "Суд", "text": "Пришло время честно посмотреть на себя и сделать выводы. Это не про осуждение, а про возможность начать по-другому."},
    {"name": "Мир", "text": "Один цикл завершается. Ты уже прошла важный этап — можно позволить себе это признать и двигаться дальше."},
    {"name": "Туз Жезлов", "text": "Появилась искра и желание что-то начать. Даже небольшой шаг в сторону того, что зажигает, уже имеет значение."},
    {"name": "2 Жезлов", "text": "Ты на пороге выбора. Полезно посмотреть чуть дальше, чем на сегодняшний день, и понять, куда тебе хочется."},
    {"name": "3 Жезлов", "text": "То, что ты начала, уже набирает ход. Можно немного подождать и посмотреть, как оно развивается."},
    {"name": "4 Жезлов", "text": "Есть повод почувствовать опору и стабильность. Даже небольшая радость и ощущение «я на своём месте» сейчас важны."},
    {"name": "5 Жезлов", "text": "Есть напряжение или разные мнения. Не обязательно побеждать — иногда полезнее понять, в чём на самом деле разногласие."},
    {"name": "6 Жезлов", "text": "Ты уже чего-то достигла. Можно позволить себе это признать, даже если внутри кажется, что «ещё недостаточно»."},
    {"name": "7 Жезлов", "text": "Тебе важно отстоять своё. Не обязательно бороться со всеми — достаточно ясно понимать, за что ты стоишь."},
    {"name": "8 Жезлов", "text": "Всё начинает двигаться быстрее. Хорошее время для действий и решений, которые давно откладывала."},
    {"name": "9 Жезлов", "text": "Ты уже многое прошла и держишься. Важно не только защищаться, но и замечать, где можно немного отпустить контроль."},
    {"name": "10 Жезлов", "text": "На тебе много ответственности. Посмотри, что из этого действительно твоё, а что можно отдать или отложить."},
    {"name": "Паж Жезлов", "text": "Появилось любопытство и желание попробовать что-то новое. Можно позволить себе исследовать без давления «должно получиться»."},
    {"name": "Рыцарь Жезлов", "text": "Есть энергия и желание действовать. Важно не сжечь её всю сразу, а направить в одно понятное русло."},
    {"name": "Королева Жезлов", "text": "Ты в контакте со своей силой и теплом. Когда ты опираешься на себя, другим тоже становится легче рядом."},
    {"name": "Король Жезлов", "text": "У тебя есть видение и способность вести. Сейчас важно не только зажигать, но и держать направление."},
    {"name": "Туз Кубков", "text": "Появилось новое чувство или эмоциональный импульс. Можно позволить себе его почувствовать, не торопясь с выводами."},
    {"name": "2 Кубков", "text": "Важен контакт и взаимность. Обрати внимание, как ты сейчас в отношениях — есть ли место для честного обмена."},
    {"name": "3 Кубков", "text": "Есть повод разделить радость или поддержку с другими. Даже небольшое общение с близкими может дать силы."},
    {"name": "4 Кубков", "text": "Возможно, ты немного закрылась или не замечаешь, что уже есть. Полезно посмотреть вокруг спокойнее."},
    {"name": "5 Кубков", "text": "Есть грусть или сожаление о чём-то. Важно признать это чувство, но и увидеть, что ещё осталось."},
    {"name": "6 Кубков", "text": "Всплывают воспоминания или старые чувства. Можно посмотреть на них с теплом, не застревая в прошлом."},
    {"name": "7 Кубков", "text": "Много вариантов и фантазий. Полезно отделить, что реально, а что пока только в голове."},
    {"name": "8 Кубков", "text": "Что-то уже не наполняет. Возможно, пришло время двигаться дальше, даже если это непросто."},
    {"name": "9 Кубков", "text": "Есть удовлетворение и ощущение «мне хорошо». Можно позволить себе это почувствовать и закрепить."},
    {"name": "10 Кубков", "text": "Есть гармония и ощущение близости. Важно беречь то, что уже создано."},
    {"name": "Паж Кубков", "text": "Появилась мягкость и открытость. Можно позволить себе быть чуть более чувствительной и творческой."},
    {"name": "Рыцарь Кубков", "text": "Есть романтический или эмоциональный импульс. Важно не идеализировать, а смотреть на реальность тоже."},
    {"name": "Королева Кубков", "text": "Ты в контакте со своими чувствами и умеешь поддерживать. Сейчас это твоя сила."},
    {"name": "Король Кубков", "text": "Есть эмоциональная зрелость и спокойствие. Ты можешь быть опорой и для себя, и для других."},
    {"name": "Туз Мечей", "text": "Появилась ясность. Можно сказать правду — себе или другим — и от этого станет легче."},
    {"name": "2 Мечей", "text": "Ты в паузе и не хочешь выбирать. Иногда полезно признать, что решение пока не готово."},
    {"name": "3 Мечей", "text": "Есть боль или разочарование. Важно дать себе время прожить это, не застревая надолго."},
    {"name": "4 Мечей", "text": "Тебе нужен отдых и пауза. Не обязательно решать всё прямо сейчас."},
    {"name": "5 Мечей", "text": "Есть конфликт или ощущение, что кто-то выиграл. Полезно посмотреть, стоит ли продолжать эту борьбу."},
    {"name": "6 Мечей", "text": "Ты уже двигаешься от старого к новому. Процесс идёт, даже если пока не очень быстро."},
    {"name": "7 Мечей", "text": "Возможно, ты что-то не договариваешь или избегаешь прямого разговора. Честность с собой сейчас поможет."},
    {"name": "8 Мечей", "text": "Кажется, что выхода нет, но ограничения часто в голове. Один маленький шаг уже может изменить ощущение."},
    {"name": "9 Мечей", "text": "Много тревожных мыслей. Полезно отделить реальные опасения от тех, что крутятся по кругу."},
    {"name": "10 Мечей", "text": "Один этап больно завершился. Признание этого помогает начать восстанавливаться."},
    {"name": "Паж Мечей", "text": "Есть любопытство и желание разобраться. Можно задавать вопросы и искать информацию."},
    {"name": "Рыцарь Мечей", "text": "Есть желание быстро действовать и говорить прямо. Важно не поранить себя и других скоростью."},
    {"name": "Королева Мечей", "text": "Ты видишь ситуацию ясно и можешь говорить честно. Это твоя сила, если использовать её бережно."},
    {"name": "Король Мечей", "text": "Есть способность принимать решения на основе ясности. Сейчас полезно опираться на факты и логику."},
    {"name": "Туз Пентаклей", "text": "Появилась реальная возможность. Даже небольшой практический шаг может дать ощущение опоры."},
    {"name": "2 Пентаклей", "text": "Ты жонглируешь несколькими делами. Важно найти баланс и не пытаться успеть всё идеально."},
    {"name": "3 Пентаклей", "text": "Хорошо работает сотрудничество и обучение. Не обязательно всё делать в одиночку."},
    {"name": "4 Пентаклей", "text": "Есть желание сохранить и контролировать. Полезно проверить, не держишь ли ты слишком крепко."},
    {"name": "5 Пентаклей", "text": "Есть ощущение нехватки или изоляции. Важно помнить, что поддержка может быть рядом, даже если сейчас её не видно."},
    {"name": "6 Пентаклей", "text": "Есть возможность давать и получать. Баланс в обмене сейчас важен."},
    {"name": "7 Пентаклей", "text": "Ты уже вложила усилия и ждёшь результата. Иногда нужно просто дать времени сделать своё."},
    {"name": "8 Пентаклей", "text": "Ты в процессе обучения и оттачивания навыка. Маленькие регулярные шаги дают результат."},
    {"name": "9 Пентаклей", "text": "Есть ощущение самостоятельности и достатка. Можно позволить себе наслаждаться тем, что уже создано."},
    {"name": "10 Пентаклей", "text": "Есть стабильность и ощущение «у меня есть основа». Это можно беречь и развивать."},
    {"name": "Паж Пентаклей", "text": "Появилось желание учиться чему-то практичному. Даже маленький шаг в эту сторону уже хорош."},
    {"name": "Рыцарь Пентаклей", "text": "Ты двигаешься медленно, но верно. Надёжность и последовательность сейчас твои союзники."},
    {"name": "Королева Пентаклей", "text": "Ты умеешь создавать уют и заботу — и о себе, и о других. Это твоя сила."},
    {"name": "Король Пентаклей", "text": "Есть устойчивость и способность обеспечивать. Ты можешь быть опорой."}
]


# ================= ХЕЛПЕРЫ ОТВЕТА =================
async def safe_edit(message: Message, text: str, reply_markup=None):
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        await message.answer(text, reply_markup=reply_markup)


def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Оставить заявку", callback_data="lead_chooser")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="🔮 Расклады Таро", callback_data="tarot_section")],
        [InlineKeyboardButton(text="🧠 Психология", callback_data="psychology_section")],
        [InlineKeyboardButton(text="ℹ️ Обо мне / Помощь", callback_data="about")]
    ])
    if user_id == ADMIN_ID:
        kb.inline_keyboard.append(
            [InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")]
        )
    return kb


async def show_main_menu(target: Message, user_id: int, edit: bool = False):
    text = "🎴 <b>Главное меню Таро и Психологии от Дарьи</b>"
    kb = main_menu_kb(user_id)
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
            "Если откликнулось — оставь заявку. Я увижу её в боте и отвечу.\n"
            "Или возьми <b>Аркан месяца за 399 ₽</b> — короткий PDF-разбор энергии месяца."
        )
    else:
        text = (
            f"✨ <b>Мини-разбор для тебя</b>\n\n"
            f"<b>Карта: {card['name']}</b>\n\n"
            f"{card['text']}\n\n"
            "Если хочешь углубиться — оставь заявку или посмотри Аркан месяца."
        )

    kb = reel_gift_kb()
    if edit:
        await safe_edit(message, text, kb)
    else:
        await message.answer(text, reply_markup=kb)


async def after_subscribe_flow(message: Message, user_id: int, edit: bool = False):
    source = await get_user_source(user_id)
    if source and source in REEL_LANDINGS:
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


async def notify_admin_lead(lead_id: int, user, source: str | None, data: dict, request_text: str):
    if not ADMIN_ID:
        return
    uname = f"@{user.username}" if user.username else "—"
    try:
        await bot.send_message(
            ADMIN_ID,
            (
                f"🆕 <b>Новая заявка #{lead_id}</b>\n\n"
                f"👤 <code>{user.id}</code> {uname} ({user.first_name or '—'})\n"
                f"📣 Источник: <b>{source or 'прямой /start'}</b>\n"
                f"🎯 Тема: {data.get('topic', '—')}\n"
                f"⏱ Срочность: {data.get('urgency', '—')}\n"
                f"📦 Формат: {data.get('format_choice', '—')}\n"
                f"💬 Запрос: {request_text}"
            ),
        )
    except Exception:
        logging.exception("Не удалось отправить заявку админу")


async def finish_lead_message(message: Message, lead_id: int, extra_kb=None):
    kb = extra_kb or InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")]
    ])
    await message.answer(
        f"✅ <b>Заявка #{lead_id} отправлена!</b>\n\n"
        "Я увидела её и скоро отвечу.",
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
    request_text = (message.text or "").strip()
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
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")]
        ]),
    )
    await notify_admin_lead(lead_id, message.from_user, source, data, request_text)


# ---------- АРКАН МЕСЯЦА ----------
@dp.callback_query(F.data == "lead_arcan")
async def lead_arcan(call: CallbackQuery, state: FSMContext):
    await log_click(call.from_user.id, "lead_arcan")
    await state.clear()
    await state.update_data(
        topic="Аркан месяца",
        urgency="После оплаты / дата рождения",
        format_choice="Аркан месяца — 399 ₽",
        flow="arcan",
    )
    await state.set_state(LeadStates.arcan_birthdate)
    await safe_edit(
        call.message,
        "📅 <b>Заявка на Аркан месяца — 399 ₽</b>\n\n"
        "Напиши дату рождения в формате:\n"
        "<code>ДД.ММ.ГГГГ</code>\n\n"
        "Пример: <code>14.03.1995</code>\n\n"
        "После заявки я пришлю реквизиты / ссылку на оплату.\n"
        "Отмена: /cancel",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="month_arcan")]
        ]),
    )
    await call.answer()


@dp.message(LeadStates.arcan_birthdate)
async def lead_arcan_birthdate(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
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
    source = await get_user_source(message.from_user.id)
    request_text = f"Дата рождения: {raw}"
    lead_id = await save_lead(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        source=source,
        topic=data.get("topic", "Аркан месяца"),
        urgency=data.get("urgency", "—"),
        format_choice=data.get("format_choice", "Аркан месяца — 399 ₽"),
        request_text=request_text,
    )
    await log_click(message.from_user.id, "lead_submitted_arcan")
    await state.clear()
    await message.answer(
        f"✅ <b>Заявка на Аркан месяца #{lead_id} принята!</b>\n\n"
        f"Дата рождения: <b>{raw}</b>\n\n"
        "Скоро пришлю, как оплатить. PDF будет в течение 24 часов после оплаты.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")]
        ]),
    )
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
        "🪴 <b>Заявка на консультацию</b>\n"
        "50 мин — 3000 ₽ · 100 мин — 6000 ₽\n\n"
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
        "🪴 <b>Заявка на консультацию</b>\n\nШаг 2/3 — какой формат ближе?",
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
        "🪴 <b>Заявка на консультацию</b>\n\n"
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
    request_text = (message.text or "").strip()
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
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧠 В психологию", callback_data="psychology_section")],
            [InlineKeyboardButton(text="🎴 В меню", callback_data="back_to_main")]
        ]),
    )
    await notify_admin_lead(lead_id, message.from_user, source, data, request_text)


# ================= АДМИН-ПАНЕЛЬ =================
def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📥 Заявки", callback_data="admin_leads")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="⏰ Отложенная рассылка", callback_data="admin_schedule")],
        [InlineKeyboardButton(text="🗑 Удалить рассылку", callback_data="admin_delete_broadcast")],
        [InlineKeyboardButton(text="↩️ В меню", callback_data="back_to_main")]
    ])


@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return await call.answer("Нет доступа", show_alert=True)
    await safe_edit(call.message, "🛠 <b>Админ-панель</b>", admin_kb())


@dp.callback_query(F.data == "admin_leads")
async def admin_leads(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, user_id, username, topic, urgency, format, request_text, source, created_at
            FROM leads ORDER BY id DESC LIMIT 15
            """
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        text = "📥 Заявок пока нет."
    else:
        parts = ["📥 <b>Последние заявки</b>\n"]
        for r in rows:
            lid, uid, uname, topic, urg, fmt, req, source, created = r
            parts.append(
                f"#{lid} | <code>{uid}</code> @{uname or '—'}\n"
                f"{topic} · {urg} · {fmt}\n"
                f"источник: {source or '—'} | {created[:16].replace('T', ' ')}\n"
                f"{req[:180]}\n"
            )
        text = "\n".join(parts)

    await safe_edit(
        call.message,
        text[:4000],
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Назад", callback_data="admin_panel")]
        ]),
    )


@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c:
            total = (await c.fetchone())[0]
        async with db.execute(
            "SELECT user_id, username, first_name FROM users WHERE joined_at LIKE ? ORDER BY joined_at DESC LIMIT 20",
            (f"{today}%",)
        ) as c:
            new_users = await c.fetchall()
        async with db.execute(
            "SELECT user_id, username, first_name FROM users WHERE last_activity LIKE ? ORDER BY last_activity DESC LIMIT 20",
            (f"{today}%",)
        ) as c:
            active_users = await c.fetchall()
        async with db.execute("""
            SELECT u.user_id, u.username, u.first_name, COUNT(*)
            FROM clicks c JOIN users u ON c.user_id = u.user_id
            WHERE c.button = 'card_of_day' AND c.clicked_at LIKE ?
            GROUP BY u.user_id ORDER BY COUNT(*) DESC LIMIT 20
        """, (f"{today}%",)) as c:
            card_clicks = await c.fetchall()
        async with db.execute("""
            SELECT u.user_id, u.username, u.first_name, COUNT(*)
            FROM clicks c JOIN users u ON c.user_id = u.user_id
            WHERE c.button = 'horoscope' AND c.clicked_at LIKE ?
            GROUP BY u.user_id ORDER BY COUNT(*) DESC LIMIT 20
        """, (f"{today}%",)) as c:
            horo_clicks = await c.fetchall()
        async with db.execute(
            "SELECT COUNT(*) FROM leads WHERE created_at LIKE ?",
            (f"{today}%",)
        ) as c:
            leads_today = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM leads") as c:
            leads_total = (await c.fetchone())[0]

    def fmt_users(rows):
        if not rows:
            return "нет"
        return "\n".join([
            f"• <code>{r[0]}</code> @{r[1] or '—'} ({r[2] or '—'})" for r in rows
        ])

    def fmt_clicks(rows):
        if not rows:
            return "нет"
        return "\n".join([
            f"• <code>{r[0]}</code> @{r[1] or '—'} — {r[3]} раз" for r in rows
        ])

    text = f"""📊 <b>Статистика</b>

👥 Всего пользователей: <b>{total}</b>
📥 Заявок сегодня: <b>{leads_today}</b> | всего: <b>{leads_total}</b>

🆕 <b>Новые сегодня:</b>
{fmt_users(new_users)}

📅 <b>Активные сегодня:</b>
{fmt_users(active_users)}

🃏 <b>Карта Дня сегодня:</b>
{fmt_clicks(card_clicks)}

🌟 <b>Гороскоп сегодня:</b>
{fmt_clicks(horo_clicks)}"""
    await safe_edit(call.message, text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="↩️ Назад", callback_data="admin_panel")]
    ]))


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
        reply_markup=admin_kb()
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
        admin_kb()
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
            reply_markup=admin_kb()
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
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
        [InlineKeyboardButton(text="💳 Личный расклад · от 2500 ₽", callback_data="order_spread")],
        [InlineKeyboardButton(text="🎂 Таро-профиль — 5475 ₽", callback_data="birth_profile")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(
        call.message,
        "🔮 <b>Расклады Таро</b>\n\n"
        "Бесплатно: карта дня, гороскоп и мини-расклад "
        f"(до {MINI_SPREAD_DAILY_LIMIT} раз в день).\n"
        "Глубже — через заявку или Аркан месяца.",
        kb,
    )


@dp.callback_query(F.data == "psychology_section")
async def psychology_section(call: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Получить мини-гайд · бесплатно", callback_data="checklist")],
        [InlineKeyboardButton(text="📝 Заявка на консультацию", callback_data="lead_consult")],
        [InlineKeyboardButton(text="📅 Подробнее · от 3000 ₽", callback_data="consultation")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(
        call.message,
        "🧠 <b>Психология</b>\n\n"
        "Консультация: 50 мин — <b>3000 ₽</b> · 100 мин — <b>6000 ₽</b>",
        kb,
    )


@dp.callback_query(F.data == "card_of_day")
async def send_card_of_day(call: CallbackQuery):
    await log_click(call.from_user.id, "card_of_day")
    await safe_edit(call.message, "🃏 Загружаю Карту Дня...")
    text = (
        f"🃏 <b>Карта Дня</b> · бесплатно\n\n{get_card_of_the_day()}\n\n"
        "Если откликнулось — оставь заявку на расклад или возьми Аркан месяца."
    )
    await safe_edit(call.message, text, after_value_kb("tarot_section"))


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
        "Если хочешь разобрать ситуацию глубже — оставь заявку."
    )
    await safe_edit(call.message, text, after_value_kb("horoscope"))


@dp.callback_query(F.data == "mini_spread_intro")
async def mini_spread_intro(call: CallbackQuery):
    left = await mini_spread_remaining(call.from_user.id)
    if left <= 0:
        text = (
            f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
            f"На сегодня лимит исчерпан ({MINI_SPREAD_DAILY_LIMIT} из {MINI_SPREAD_DAILY_LIMIT}).\n"
            "Завтра снова будет доступно — или оставь заявку на полный разбор сейчас."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
            [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
        ])
        await safe_edit(call.message, text, kb)
        await call.answer()
        return

    text = (
        f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
        f"Сегодня доступно: <b>{left}</b> из {MINI_SPREAD_DAILY_LIMIT}.\n\n"
        "Подумай о ситуации или вопросе, который тебя сейчас беспокоит.\n\n"
        "Когда будешь готова — нажми кнопку ниже."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔮 Получить расклад", callback_data="mini_spread")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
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
            "Можно оставить заявку на полный расклад или взять Аркан месяца."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
            [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
        ])
        await safe_edit(call.message, text, kb)
        return

    await log_click(call.from_user.id, "mini_spread")
    left_after = left_before - 1
    card = random.choice(TAROT_CARDS)
    text = (
        f"✨ <b>Мини-расклад</b> · бесплатно\n\n"
        f"Карта: <b>{card['name']}</b>\n\n"
        f"{card['text']}\n\n"
        f"Осталось сегодня: <b>{left_after}</b> из {MINI_SPREAD_DAILY_LIMIT}"
    )

    rows = [
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="📅 Аркан месяца — 399 ₽", callback_data="month_arcan")],
    ]
    if left_after > 0:
        rows.append([InlineKeyboardButton(text="🔄 Ещё один расклад", callback_data="mini_spread")])
    else:
        text += "\n\nЛимит на сегодня закончился. Завтра снова будет доступно."
    rows.append([InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")])

    await safe_edit(call.message, text, InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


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

Готов погрузиться в настоящий психологический разбор через Таро?"""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка на расклад", callback_data="lead_reading")],
        [InlineKeyboardButton(text="Написать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "birth_profile")
async def birth_profile(call: CallbackQuery):
    await log_click(call.from_user.id, "birth_profile")
    text = """🃏 <b>Таро-профиль по дате рождения за 5475 ₽</b>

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

Оставь заявку — и мы согласуем оплату и дату рождения."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Заявка на расклад / профиль", callback_data="lead_reading")],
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
        [InlineKeyboardButton(text="📝 Заказать Аркан (дата рождения)", callback_data="lead_arcan")],
        [InlineKeyboardButton(text="Заказать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="tarot_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "checklist")
async def checklist(call: CallbackQuery):
    await log_click(call.from_user.id, "checklist")
    text = """📋 <b>Получить мини-гайд</b>

Бесплатный мини-гайд «Тревога под контролем» 📘🕊

Забери гайд — и если откликнется, оставь заявку на консультацию."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Получить мини-гайд", url="https://t.me/darinsight_psy/43")],
        [InlineKeyboardButton(text="📝 Заявка на консультацию", callback_data="lead_consult")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="psychology_section")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "consultation")
async def consultation(call: CallbackQuery):
    await log_click(call.from_user.id, "consultation")
    text = """🪴 <b>Записаться на консультацию</b>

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
        [InlineKeyboardButton(text="📝 Заявка на консультацию", callback_data="lead_consult")],
        [InlineKeyboardButton(text="Написать в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ Назад", callback_data="psychology_section")]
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

В этом боте вы можете:
• Оставить заявку на консультацию (от 3000 ₽) или расклад (от 2500 ₽)
• Заказать личный расклад Таро
• Получить Таро-профиль по дате рождения (5475 ₽)
• Получить Аркан Месяца (399 ₽)
• И просто найти полезные материалы

Если вы здесь — значит, уже сделали важный шаг к себе. Я рада быть рядом на этом пути ✨"""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Оставить заявку", callback_data="lead_chooser")],
        [InlineKeyboardButton(text="Спросить в личку", url="https://t.me/taro_darinsight")],
        [InlineKeyboardButton(text="↩️ В главное меню", callback_data="back_to_main")]
    ])
    await safe_edit(call.message, text, kb)


@dp.callback_query(F.data == "back_to_main")
async def back_to_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_main_menu(call.message, call.from_user.id, edit=True)
    await call.answer()


@dp.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery):
    if await check_subscriptions(call.from_user.id):
        await call.answer()
        await call.message.edit_text("✅ <b>Подписка подтверждена!</b>\nДобро пожаловать ❤️")
        await after_subscribe_flow(call.message, call.from_user.id, edit=False)
    else:
        await call.answer("❌ Вы ещё не подписаны на все каналы!", show_alert=True)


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

    # Убираем старую reply-клавиатуру
    cleaner = await message.answer(".", reply_markup=ReplyKeyboardRemove())
    try:
        await cleaner.delete()
    except Exception:
        pass
    try:
        await message.delete()
    except Exception:
        pass

    subscribed = await check_subscriptions(message.from_user.id)

    if not subscribed:
        if source in REEL_LANDINGS:
            welcome = REEL_LANDINGS[source]["welcome"]
        else:
            welcome = (
                "👋 <b>Добро пожаловать в бот Таро и Психологии от Дарьи!</b>\n\n"
                "Для доступа к контенту подпишитесь на два канала:"
            )
        await message.answer(welcome, reply_markup=get_subscribe_keyboard())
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
        await message.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())


async def on_startup():
    await init_db()
    scheduler.start()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT text, send_at FROM scheduled WHERE status='pending'") as cur:
            rows = await cur.fetchall()
    for text, send_at in rows:
        dt = datetime.fromisoformat(send_at)
        if dt > datetime.now():
            scheduler.add_job(do_scheduled_broadcast, "date", run_date=dt, args=[text])


async def main():
    logging.basicConfig(level=logging.INFO)
    await on_startup()
    print("🤖 Бот с воронкой рилсов и заявками запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
