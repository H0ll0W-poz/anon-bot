
import asyncio
import hmac
import re
import json
import time
import logging
import os
import secrets
import unicodedata
import asyncpg
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from dotenv import load_dotenv
from aiohttp import web
from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    InputMediaPhoto,
    LinkPreviewOptions,
    InlineQueryResultArticle,
    InputTextMessageContent,
    WebAppInfo,
    LabeledPrice,
    PreCheckoutQuery,
)
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application,
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

load_dotenv()
ADMIN_ID = 5079879936
STAR_PRODUCTS = {
    "alias": {
        "prices": {1: 5, 5: 20, 10: 30},
        "title": "Сообщения с псевдонимом",
        "item_type": "alias_message",
        "balance_column": "alias_messages_balance",
        "purchase_description": "Покупка сообщений с псевдонимом за ",
    },
    "postcard": {
        "prices": {1: 50, 3: 125, 5: 200},
        "title": "Открытки",
        "item_type": "postcard",
        "balance_column": "postcards_balance",
        "purchase_description": "Покупка открыток за ",
    },
}
PAYMENT_SUPPORT_HEADER = "Обращение по оплате Moodly\nTelegram ID: "
LEGACY_PAYMENT_SUPPORT_HEADER = "Обращение по оплате ANON\nTelegram ID: "
PURCHASE_TERMS = (
    "Покупка Moodly оплачивается в Telegram Stars. После подтверждения оплаты "
    "пакет начисляется в кошелёк этого аккаунта. Одна единица даёт право на "
    "одну отправку выбранного типа: открытку или сообщение с псевдонимом. "
    "По вопросам оплаты и возврата "
    "обращайся к владельцу Moodly через /paysupport."
)

TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
WEBHOOK_PATH = "/webhook"

db_pool = None
bot_username = None

if not TOKEN:
    raise ValueError("Не найден BOT_TOKEN")

if not WEBHOOK_SECRET:
    raise ValueError("Не найден WEBHOOK_SECRET")

bot = Bot(token=TOKEN)
dp = Dispatcher()



async def award_alias_referral_reward(
    sender_id: int,
    message_id: int
):
    # Сначала сохраняем факт ожидающей награды отдельно.
    # Если дальнейшее начисление упадёт, этот флаг останется.
    async with db_pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE users AS invited
            SET alias_referral_pending = TRUE
            WHERE invited.telegram_id = $1
              AND invited.referred_by IS NOT NULL
              AND invited.alias_referral_rewarded = FALSE
              AND (
                  invited.alias_referral_pending = TRUE
                  OR (
                      EXISTS (
                          SELECT 1
                          FROM messages AS current_message
                          WHERE current_message.id = $2
                            AND current_message.sender_id = $1
                            AND current_message.is_delivered = TRUE
                            AND current_message.delivery_status = 'delivered'
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM messages AS previous_message
                          WHERE previous_message.sender_id = $1
                            AND previous_message.id != $2
                            AND previous_message.is_delivered = TRUE
                            AND previous_message.delivery_status = 'delivered'
                      )
                  )
              )
            """,
            sender_id,
            message_id
        )

    # Затем пытаемся начислить сохранённую награду.
    async with db_pool.acquire() as connection:
        async with connection.transaction():

            invited = await connection.fetchrow(
                """
                SELECT referred_by, alias_referral_pending,
                       alias_referral_rewarded
                FROM users
                WHERE telegram_id = $1
                FOR UPDATE
                """,
                sender_id
            )

            if not invited:
                return

            referrer_id = invited["referred_by"]

            if (
                not referrer_id
                or not invited["alias_referral_pending"]
                or invited["alias_referral_rewarded"]
            ):
                return

            reward_id = await connection.fetchval(
                """
                INSERT INTO wallet_transactions (
                    telegram_id,
                    item_type,
                    amount,
                    operation,
                    payment_id,
                    description
                )
                VALUES (
                    $1,
                    'alias_message',
                    1,
                    'referral_reward',
                    $2,
                    $3
                )
                ON CONFLICT (payment_id) DO NOTHING
                RETURNING id
                """,
                referrer_id,
                f"referral_alias_{sender_id}",
                f"Реферальная награда за приглашённого {sender_id}"
            )

            if reward_id:
                await connection.execute(
                    """
                    UPDATE users
                    SET alias_messages_balance =
                        alias_messages_balance + 1
                    WHERE telegram_id = $1
                    """,
                    referrer_id
                )

            await connection.execute(
                """
                UPDATE users
                SET alias_referral_rewarded = TRUE,
                    alias_referral_pending = FALSE
                WHERE telegram_id = $1
                """,
                sender_id
            )

async def retry_pending_alias_referrals():
    async with db_pool.acquire() as connection:
        pending_users = await connection.fetch(
            """
            SELECT telegram_id
            FROM users
            WHERE alias_referral_pending = TRUE
              AND alias_referral_rewarded = FALSE
            """
        )

    logging.info(
        "Найдено ожидающих реферальных наград: %s",
        len(pending_users)
    )

    for user in pending_users:
        try:
            await award_alias_referral_reward(
                sender_id=user["telegram_id"],
                message_id=0
            )

            logging.info(
                "Проверена ожидающая реферальная награда пользователя %s",
                user["telegram_id"]
            )

        except Exception:
            logging.exception(
                "Ошибка повторного начисления реферальной награды "
                "для пользователя %s",
                user["telegram_id"]
            )

async def retry_alias_referrals_periodically():
    while True:
        try:
            await retry_pending_alias_referrals()
        except Exception:
            logging.exception("Не удалось проверить ожидающие реферальные награды")

        await asyncio.sleep(60)


async def alias_referral_retry_context(app: web.Application):
    task = asyncio.create_task(retry_alias_referrals_periodically())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# Состояния
class SendMessageState(StatesGroup):
    waiting_for_text = State()
    waiting_for_reply = State()
    waiting_for_username = State()
    waiting_for_bio = State()
    waiting_for_alias = State()
    waiting_for_alias_message = State()



# Главное меню
main_menu = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="✉️ Отправить сообщение"),
            KeyboardButton(text="🎭 С псевдонимом"),
        ],
        [
            KeyboardButton(text="💬 Мои диалоги"),
            KeyboardButton(text="👤 Мой профиль"),
        ],
        [
            KeyboardButton(text="👛 Мой кошелёк"),
            KeyboardButton(text="⚙️ Настройки"),
        ],
        [KeyboardButton(text="💌 Отправить открытку"), KeyboardButton(text="↗️ Открытка в личку")],
    ],
    resize_keyboard=True,
)


# Меню после выбора получателя
anonymous_message_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="✉️ Написать анонимно")],
        [KeyboardButton(text="🎭 С псевдонимом")],
        [KeyboardButton(text="💌 Отправить открытку")],
        [KeyboardButton(text="⬅️ Главное меню")],
    ],
    resize_keyboard=True,
)


send_message_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🔎 Написать по username")],
        [KeyboardButton(text="⬅️ Главное меню")],
    ],
    resize_keyboard=True,
)

menu_button_texts = {
    button.text
    for menu in (main_menu, anonymous_message_menu, send_message_menu)
    for row in menu.keyboard
    for button in row
}


@dp.message.outer_middleware()
async def exit_username_search_on_menu_button(handler, message, data):
    if (
        data.get("raw_state") == SendMessageState.waiting_for_username.state
        and message.text in menu_button_texts
    ):
        await data["state"].clear()
        data["raw_state"] = None

    return await handler(message, data)


@dp.message(lambda message: message.text == "⬅️ Главное меню")
async def back_to_main_menu(
    message: Message,
    state: FSMContext
):
    await state.clear()
    await message.answer(
        "Главное меню Moodly.",
        reply_markup=main_menu
    )


@dp.message(lambda message: message.text == "✉️ Отправить сообщение")
async def choose_message_recipient(message: Message):
    await message.answer(
        "Выбери поиск по username или открой персональную ссылку Moodly получателя.",
        reply_markup=send_message_menu
    )


def star_purchase_package(payload: str, user_id: int, currency: str, total: int, *, paid=False):
    if currency == "XTR":
        for key, product in STAR_PRODUCTS.items():
            for quantity, price in product["prices"].items():
                if total == price and payload == f"{key}_v1:{quantity}:{user_id}":
                    return product, quantity
        if paid:
            for quantity, price in {1: 100, 3: 250, 5: 400}.items():
                if total == price and payload == f"postcard_v1:{quantity}:{user_id}":
                    return STAR_PRODUCTS["postcard"], quantity
    return None


MODERATION_NOTICE = (
    "Сообщение не отправлено: автоматическая проверка отметила возможное нарушение правил Moodly. "
    "Измени текст или посмотри правила в /terms."
)
UNSAFE_TEXT_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"\b(?:я\s+)?(?:убью|зарежу|застрелю|покалечу|изобью|взорву)\s+(?:тебя|вас|твою\s+семью|твой\s+дом)\b",
    r"\b(?:сдохни|убей\s+себя|покончи\s+с\s+собой)\b",
    r"\b(?:скинь|переведи|заплати|плати|пришли)\b[^.!?]{0,70}\b(?:иначе|а\s+то)\b[^.!?]{0,70}\b(?:солью|опубликую|разошлю|выложу|расскажу|убью|изобью)\b",
    r"\b(?:если\s+не\s+(?:заплатишь|переведешь|пришлешь)|не\s+заплатишь)\b[^.!?]{0,90}\b(?:солью|опубликую|разошлю|выложу|убью)\b",
    r"\b(?:i(?:'ll| will)\s+(?:kill|shoot|stab)\s+(?:you|your family)|kill yourself)\b",
    r"\b(?:pay me|send (?:me )?money)\b[^.!?]{0,80}\b(?:or else|or i(?:'ll| will))\b",
))


def violates_message_rules(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").replace("’", "'")
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    normalized = " ".join(normalized.split())
    return any(pattern.search(normalized) for pattern in UNSAFE_TEXT_PATTERNS)


SERVICE_TERMS_DRAFT = (
    "📄 Пользовательское соглашение Moodly · проект\n\n"
    "Moodly позволяет отправлять сообщения, пользоваться псевдонимом и создавать открытки. "
    "Анонимность означает, что бот не показывает получателю Telegram-профиль отправителя "
    "при анонимной отправке. При отправке ссылки из своего личного чата получатель видит твой аккаунт.\n\n"
    "Запрещены угрозы, шантаж, травля, призывы к насилию или самоповреждению, "
    "мошенничество, спам, материалы сексуальной эксплуатации и распространение чужих личных данных без основания. "
    "Это относится и к открыткам. Автоматическая проверка может отклонить текст. "
    "Жалобы на сообщения можно отправить кнопкой «Пожаловаться» в диалоге. "
    "За нарушения доступ может быть ограничен.\n\n"
)
PRIVACY_DRAFT = (
    "🔐 Политика конфиденциальности Moodly · проект\n\n"
    "Для работы сервиса Moodly обрабатывает Telegram ID, имя пользователя, данные профиля и приглашений, "
    "сообщения, сведения о доставке и жалобах, ссылки на открытки и идентификаторы их изображений, "
    "баланс и идентификаторы платежей Telegram Stars. Это нужно для доставки, работы кошелька, "
    "поддержки и модерации. Черновики редактора могут сохраняться на устройстве.\n\n"
    "Текст проверяется в Moodly. Если пользователь подаёт жалобу, сведения из неё могут быть доступны модератору. "
    "Для работы сервиса используются Telegram, Render и Supabase. Правила сервиса — /terms.\n\n"
    "Для вопроса о данных, доступа к ним или удаления отправь /privacy и описание запроса. "
    "Не присылай пароль, код входа или данные банковской карты."
)


@dp.message(Command("privacy"), F.chat.type == "private")
async def privacy_policy(message: Message, command: CommandObject):
    if not command.args:
        await message.answer(PRIVACY_DRAFT)
        return
    try:
        await bot.send_message(
            ADMIN_ID,
            f"Запрос о данных Moodly · Telegram ID {message.from_user.id}\n\n{command.args[:1500]}",
        )
    except TelegramAPIError:
        logging.exception("Не удалось передать запрос о данных Moodly")
        await message.answer("Запрос не доставлен. Попробуй позже.")
        return
    await message.answer("Запрос передан владельцу Moodly.")


@dp.message(Command("terms"))
async def purchase_terms(message: Message):
    await message.answer(SERVICE_TERMS_DRAFT + PURCHASE_TERMS + "\n\nПолитика конфиденциальности — /privacy.")


@dp.callback_query(F.data.startswith(("buy_alias:", "buy_postcard:", "pay_alias:", "pay_postcard:")))
async def open_star_package(callback: CallbackQuery):
    action, _, package = callback.data.partition(":")
    step, _, product_key = action.partition("_")
    product = STAR_PRODUCTS[product_key]
    price = next((price for count, price in product["prices"].items() if str(count) == package), None)
    if price is None or not callback.message or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Пакет недоступен.", show_alert=True)
        return

    title = product["title"]
    await callback.answer()
    if step == "buy":
        await callback.message.answer(
            f"{title} · {package} шт.\nСтоимость: {price} ⭐\n\n{PURCHASE_TERMS}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Принимаю условия · к оплате",
                    callback_data=f"pay_{product_key}:{package}",
                )
            ]]),
        )
        return

    user_id = callback.from_user.id
    await bot.send_invoice(
        chat_id=user_id,
        title=title,
        description=f"{title} в кошелёк Moodly · {package} шт. Помощь с покупкой — /paysupport.",
        payload=f"{product_key}_v1:{package}:{user_id}",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=price)],
    )


@dp.pre_checkout_query()
async def check_star_purchase(query: PreCheckoutQuery):
    user_id = query.from_user.id
    package = star_purchase_package(
        query.invoice_payload, user_id, query.currency, query.total_amount
    )
    if package is not None:
        try:
            async with asyncio.timeout(5):
                async with db_pool.acquire() as connection:
                    wallet_exists = await connection.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM users WHERE telegram_id = $1)", user_id
                    )
        except (TimeoutError, asyncpg.PostgresError, OSError):
            logging.exception("Не удалось проверить кошелёк перед оплатой")
        else:
            if wallet_exists:
                await query.answer(ok=True)
                return

    await query.answer(
        ok=False,
        error_message="Не удалось проверить пакет или кошелёк. Открой /start и попробуй снова.",
    )


@dp.message(F.successful_payment)
async def credit_star_purchase(message: Message):
    payment = message.successful_payment
    user_id = message.from_user.id
    package = star_purchase_package(
        payment.invoice_payload, user_id, payment.currency, payment.total_amount, paid=True
    )
    if package is None:
        logging.error("Неизвестный платёж Telegram Stars: %s", payment.telegram_payment_charge_id)
        await message.answer("Не удалось распознать покупку. Напиши в /paysupport.")
        return

    product, quantity = package
    balance_column = product["balance_column"]
    async with db_pool.acquire() as connection:
        async with connection.transaction():
            transaction_id = await connection.fetchval(
                """
                INSERT INTO wallet_transactions (
                    telegram_id, item_type, amount, operation, payment_id, description
                )
                VALUES ($1, $2, $3, 'purchase', $4, $5)
                ON CONFLICT (payment_id) DO NOTHING
                RETURNING id
                """,
                user_id,
                product["item_type"],
                quantity,
                payment.telegram_payment_charge_id,
                f"{product['purchase_description']}{payment.total_amount} Stars",
            )
            if transaction_id is None:
                return
            balance = await connection.fetchval(
                f"""
                UPDATE users
                SET {balance_column} = {balance_column} + $2
                WHERE telegram_id = $1
                RETURNING {balance_column}
                """,
                user_id,
                quantity,
            )
            if balance is None:
                raise RuntimeError("Кошелёк для оплаченного пакета не найден")

    try:
        await message.answer(f"✅ Покупка оплачена. {product['title']}. Начислено: {quantity}. Баланс: {balance}.")
    except TelegramAPIError:
        logging.warning("Покупка начислена, но уведомление не отправлено", exc_info=True)


@dp.message(Command("paysupport"), F.chat.type == "private")
async def payment_support(message: Message, command: CommandObject):
    if not command.args:
        await message.answer(
            "По покупкам помогает команда Moodly. Telegram Support не обрабатывает покупки в Moodly.\n\n"
            "Чтобы передать обращение владельцу Moodly, отправь /paysupport и описание проблемы."
        )
        return

    user_id = message.from_user.id
    details = command.args[:2000]
    try:
        await bot.send_message(
            ADMIN_ID,
            f"{PAYMENT_SUPPORT_HEADER}{user_id}\n\n"
            f"{details}\n\n"
            "Ответь на это сообщение командой /payhistory для просмотра покупок "
            "или /payreply с текстом для покупателя.",
        )
    except TelegramAPIError:
        logging.exception("Не удалось передать обращение по оплате владельцу Moodly")
        await message.answer("Не удалось передать обращение. Попробуй немного позже.")
        return
    await message.answer("Обращение передано владельцу Moodly.")


def payment_support_customer(message: Message) -> int | None:
    request = message.reply_to_message
    if (
        not request or not request.from_user or request.from_user.id != bot.id
        or not request.text
        or not request.text.startswith((PAYMENT_SUPPORT_HEADER, LEGACY_PAYMENT_SUPPORT_HEADER))
    ):
        return None

    customer_id = request.text.split("\n", 2)[1].removeprefix("Telegram ID: ")
    if not customer_id.isascii() or not customer_id.isdecimal() or len(customer_id) > 16:
        return None
    return int(customer_id)


@dp.message(Command("payhistory"), F.chat.type == "private")
async def show_payment_support_history(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда доступна владельцу Moodly.")
        return

    customer_id = payment_support_customer(message)
    if customer_id is None:
        await message.answer("Ответь командой /payhistory на сообщение с обращением.")
        return

    async with db_pool.acquire() as connection:
        purchases = await connection.fetch(
            """
            SELECT amount, payment_id, description, created_at
            FROM wallet_transactions
            WHERE telegram_id = $1
              AND operation = 'purchase'
              AND item_type IN ('alias_message', 'postcard')
            ORDER BY created_at DESC, id DESC
            LIMIT 5
            """,
            customer_id,
        )

    if not purchases:
        await message.answer("В кошельке покупателя нет записей о покупках.")
        return

    history = "\n\n".join(
        f"{purchase['created_at']:%d.%m.%Y} · Начислено: {purchase['amount']}\n"
        f"{purchase['description'] or 'Покупка сообщений с псевдонимом'}\n"
        f"ID платежа: {purchase['payment_id'] or 'нет данных'}"
        for purchase in purchases
    )
    await message.answer(f"Последние покупки Moodly\nTelegram ID: {customer_id}\n\n{history}")


@dp.message(Command("payreply"), F.chat.type == "private")
async def reply_to_payment_support(message: Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда доступна владельцу Moodly.")
        return

    customer_id = payment_support_customer(message)
    if customer_id is None:
        await message.answer("Ответь командой /payreply на сообщение с обращением.")
        return

    reply = (command.args or "").strip()
    if not reply or len(reply.encode("utf-16-le")) // 2 > 2000:
        await message.answer("Добавь после /payreply текст ответа длиной до 2000 символов.")
        return

    try:
        await bot.send_message(customer_id, f"💬 Поддержка Moodly\n\n{reply}")
    except TelegramAPIError:
        logging.exception("Не удалось доставить ответ поддержки Moodly")
        await message.answer("Ответ не доставлен. Попробуй ещё раз.")
        return

    await message.answer("Ответ отправлен покупателю.")


@dp.message(Command("claim_owner_credits"), F.chat.type == "private")
async def claim_owner_credits(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда доступна владельцу Moodly.")
        return

    try:
        async with asyncio.timeout(8):
            async with db_pool.acquire() as connection:
                async with connection.transaction():
                    wallet = await connection.fetchrow(
                        "SELECT telegram_id FROM users WHERE telegram_id = $1 FOR UPDATE",
                        ADMIN_ID,
                    )
                    if wallet:
                        grants = await connection.fetch(
                            """
                            INSERT INTO owner_wallet_grants (telegram_id, item_type, amount)
                            SELECT $1, credit.item_type, 1000
                            FROM (VALUES ('alias_message', $2::text), ('postcard', $3::text))
                                AS credit(item_type, legacy_id)
                            WHERE NOT EXISTS (
                                SELECT 1 FROM wallet_transactions WHERE payment_id = credit.legacy_id
                            )
                            ON CONFLICT (telegram_id, item_type) DO NOTHING
                            RETURNING item_type
                            """,
                            ADMIN_ID,
                            f"owner_grant_1000:{ADMIN_ID}:alias",
                            f"owner_grant_1000:{ADMIN_ID}:postcard",
                        )
                        if grants:
                            granted_types = {grant["item_type"] for grant in grants}
                            await connection.execute(
                                """
                                UPDATE users
                                SET alias_messages_balance = alias_messages_balance + $2,
                                    postcards_balance = postcards_balance + $3
                                WHERE telegram_id = $1
                                """,
                                ADMIN_ID,
                                1000 if "alias_message" in granted_types else 0,
                                1000 if "postcard" in granted_types else 0,
                            )
    except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
        logging.exception("Сбой при начислении единиц владельцу Moodly")
        await message.answer(
            "Не удалось подтвердить начисление. Проверь кошелёк. "
            "Если баланс не изменился, в логах есть подробности."
        )
        return

    if not wallet:
        await message.answer("Сначала открой кошелёк командой /start.")
    elif not grants:
        await message.answer("Это начисление уже проведено. Проверь историю кошелька.")
    else:
        await message.answer("✅ В кошелёк начислены 1000 сообщений с псевдонимом и 1000 открыток.")


async def register_moodly_user(telegram_id: int, username: str | None):
    async with db_pool.acquire() as connection:
        new_ref_code = secrets.token_urlsafe(9)

        return await connection.fetchrow(
            """
            INSERT INTO users (telegram_id, username, ref_code)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id)
            DO UPDATE SET
                username = EXCLUDED.username,
                ref_code = COALESCE(users.ref_code, EXCLUDED.ref_code)
            RETURNING (xmax = 0) AS is_new, ref_code
            """,
            telegram_id,
            username,
            new_ref_code
        )


@dp.message(CommandStart())
async def start_handler(
    message: Message,
    command: CommandObject,
    state: FSMContext
):
    user = message.from_user
    ref_code = command.args

    await state.clear()

    if ref_code and ref_code.startswith("card_") and len(ref_code) == 37:
        await open_shared_postcard(message, ref_code.removeprefix("card_"))
        return

    # Переход по персональной ссылке
    if ref_code:
        async with db_pool.acquire() as connection:
            recipient = await connection.fetchrow(
                """
                SELECT telegram_id
                FROM users
                WHERE ref_code = $1
                """,
                ref_code
            )

        if not recipient:
            await message.answer(
                "❌ Эта ссылка недействительна или устарела."
            )
            return

        if recipient["telegram_id"] == user.id:
            await message.answer(
                "Это твоя собственная ссылка. "
                "Отправлять сообщения самому себе нельзя."
            )
            return


        async with db_pool.acquire() as connection:
            new_ref_code = secrets.token_urlsafe(9)

            await connection.execute(
                """
                INSERT INTO users (
                    telegram_id,
                    username,
                    ref_code,
                    referred_by
                )
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (telegram_id)
                DO UPDATE SET
                    username = EXCLUDED.username,
                    referred_by = COALESCE(
                        users.referred_by,
                        EXCLUDED.referred_by
                    )
                """,
                user.id,
                user.username,
                new_ref_code,
                recipient["telegram_id"]
            )

        await state.update_data(
            recipient_id=recipient["telegram_id"],
            referrer_id=recipient["telegram_id"]
        )


        await message.answer(
            "✉️ Ты перешёл по персональной ссылке Moodly!\n\n"
            "Нажми кнопку ниже, чтобы написать владельцу ссылки.",
            reply_markup=anonymous_message_menu
        )
        return

    result = await register_moodly_user(user.id, user.username)

    if result["is_new"]:
        link = f"https://t.me/{bot_username}?start={result['ref_code']}" if bot_username else None
        link_hint = f"🔗 Твоя анонимная ссылка:\n{link}" if link else "Твоя анонимная ссылка есть в профиле."
        await message.answer(
            "💜 Добро пожаловать в Moodly!\n\n"
            "Твоё пространство для анонимного общения, искренних эмоций и тайных признаний.\n\n"
            "💬 Анонимные сообщения\n"
            "🎭 Общение под псевдонимом\n"
            "💌 Уникальные открытки\n"
            "🎁 Награды за приглашение друзей\n\n"
            "Скажи то, на что раньше не решался.\n\n"
            "Правила — /terms · Конфиденциальность — /privacy.",
            reply_markup=main_menu,
        )
        await message.answer(
            link_hint,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    else:
        await message.answer(
            "С возвращением в Moodly!\n\n"
            "Твой профиль найден.",
            reply_markup=main_menu
        )

# Начало поиска пользователя по username
@dp.message(lambda message: message.text == "🔎 Написать по username")
async def begin_username_search(
    message: Message,
    state: FSMContext,
    *,
    alias_username_search: bool = False,
    postcard_username_search: bool = False,
):
    await state.clear()
    if alias_username_search:
        await state.update_data(alias_username_search=True)
    if postcard_username_search:
        await state.update_data(postcard_username_search=True)
    await state.set_state(SendMessageState.waiting_for_username)

    await message.answer(
        "🔎 Введи Telegram username пользователя.\n\n"
        "Например: @username"
    )

# Поиск пользователя по username
@dp.message(SendMessageState.waiting_for_username)
async def receive_username(
    message: Message,
    state: FSMContext
):
    if not message.text:
        await message.answer("Введи текстовый username.")
        return

    username = message.text.strip().lstrip("@").lower()

    if not username or len(username) > 32:
        await message.answer("❌ Некорректный username. Попробуй ещё раз.")
        return

    async with db_pool.acquire() as connection:
        recipient = await connection.fetchrow(
            """
            SELECT telegram_id, username
            FROM users
            WHERE LOWER(username) = $1
            """,
            username
        )

    if not recipient:
        await message.answer(
            "❌ Пользователь с таким username не найден в Moodly."
        )
        return

    if recipient["telegram_id"] == message.from_user.id:
        await message.answer(
            "Нельзя отправлять сообщения самому себе. Введи другой username."
        )
        return

    data = await state.get_data()
    await state.set_data({
        "recipient_id": recipient["telegram_id"],
        "referrer_id": None
    })

    if data.get("alias_username_search"):
        await state.set_state(None)
        await begin_alias_message(message, state)
        return

    if data.get("postcard_username_search"):
        await state.set_state(None)
        await begin_postcard(message, state)
        return

    await state.set_state(SendMessageState.waiting_for_text)

    await message.answer(
        "✅ Пользователь найден!\n\n"
        "✍️ Напиши анонимное сообщение или выбери «🎭 С псевдонимом».",
        reply_markup=anonymous_message_menu
    )

@dp.message(F.text == "💌 Отправить открытку")
async def begin_postcard(message: Message, state: FSMContext):
    if message.chat.type != "private":
        await message.answer("Открой редактор открыток в личном чате с Moodly.")
        return

    data = await state.get_data()
    recipient_id = data.get("recipient_id")
    if not recipient_id:
        await begin_username_search(message, state, postcard_username_search=True)
        return

    await open_postcard_editor(message, state, recipient_id)


@dp.message(F.text == "↗️ Открытка в личку", F.chat.type == "private")
async def begin_postcard_share(message: Message, state: FSMContext):
    await open_postcard_editor(message, state, recipient_id=None)


async def open_postcard_editor(message: Message, state: FSMContext, recipient_id: int | None):
    await state.clear()
    draft = secrets.token_urlsafe(9)
    await state.set_data({"recipient_id": recipient_id, "postcard_draft": draft})
    app_url = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
    await message.answer(
        "💌 Открой редактор. Отправка стоит 1 открытку из кошелька.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Открыть редактор открыток",
                web_app=WebAppInfo(url=f"{app_url}/postcards?draft={draft}"),
            )
        ]]),
    )


def postcard_app_user(init_data: str) -> int:
    fields = dict(parse_qsl(init_data, strict_parsing=True))
    signature = fields.pop("hash")
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    expected = hmac.digest(secret, check.encode(), "sha256").hex()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise ValueError("Invalid Telegram signature")
    age = time.time() - int(fields["auth_date"])
    user_id = json.loads(fields["user"])["id"]
    if not -60 <= age <= 3600 or type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid Telegram session")
    return user_id


POSTCARD_MAX_PAGES = 6
POSTCARD_PAGE_BYTES = 3 * 1024 * 1024


def prepare_postcard_page(image: bytes, page: int) -> BufferedInputFile:
    with Image.open(BytesIO(image), formats=["PNG", "JPEG"]) as card:
        if card.size != (900, 600):
            raise ValueError("Invalid canvas size")
        output = BytesIO()
        card.convert("RGB").save(output, format="JPEG", quality=94)
    return BufferedInputFile(output.getvalue(), filename=f"moodly-postcard-{page}.jpg")


async def read_postcard_pages(request: web.Request) -> list[BufferedInputFile]:
    if request.content_type != "multipart/form-data":
        return [prepare_postcard_page(await request.read(), 1)]

    pages = []
    reader = await request.multipart()
    async for field in reader:
        if len(pages) >= POSTCARD_MAX_PAGES or getattr(field, "name", None) != "page":
            raise ValueError("Invalid postcard page")
        content = bytearray()
        while chunk := await field.read_chunk():
            content.extend(chunk)
            if len(content) > POSTCARD_PAGE_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=POSTCARD_PAGE_BYTES, actual_size=len(content))
        pages.append(prepare_postcard_page(bytes(content), len(pages) + 1))
    if not pages:
        raise ValueError("Missing postcard pages")
    return pages


def postcard_album(photos, caption: str):
    return [
        InputMediaPhoto(media=photo, caption=caption if index == 0 else None)
        for index, photo in enumerate(photos)
    ]


async def submit_postcard(request: web.Request):
    try:
        user_id = postcard_app_user(request.headers.get("X-Telegram-Init-Data", ""))
    except (ValueError, TypeError, KeyError):
        raise web.HTTPUnauthorized(text="Открой редактор заново из Telegram.")

    draft = request.query.get("draft", "")
    state = dp.fsm.get_context(bot=bot, chat_id=user_id, user_id=user_id)
    draft_data = await state.get_data()
    if not draft or draft != draft_data.get("postcard_draft"):
        raise web.HTTPConflict(text="Черновик устарел. Открой редактор заново.")

    try:
        pages = await read_postcard_pages(request)
    except (OSError, ValueError, Image.DecompressionBombError):
        raise web.HTTPBadRequest(text="Не удалось прочитать страницы открытки.")

    preview = secrets.token_urlsafe(9)
    sharing = draft_data.get("recipient_id") is None
    send_action = "postcard_share" if sharing else "postcard_send"
    send_label = "↗️ Отправить в личку · 1 💌" if sharing else "✅ Отправить · 1 💌"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=send_label, callback_data=f"{send_action}:{preview}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data=f"postcard_cancel:{preview}"),
    ]])

    try:
        if len(pages) == 1:
            sent = [await bot.send_photo(
                user_id, pages[0], caption="💌 Предпросмотр открытки", protect_content=True,
            )]
        else:
            sent = await bot.send_media_group(
                user_id, postcard_album(pages, "💌 Предпросмотр открытки"), protect_content=True,
            )
        if draft != (await state.get_data()).get("postcard_draft"):
            raise web.HTTPConflict(text="Черновик устарел. Открой редактор заново.")

        await state.update_data(
            postcard_preview=preview,
            postcard_surface=postcard_surface_color(request.query.get("surface", "")),
            postcard_photos=[message.photo[-1].file_id for message in sent],
        )
        await bot.send_message(
            user_id, f"Страниц: {len(pages)}. Отправить открытку?", reply_markup=keyboard,
        )
    except TelegramAPIError:
        logging.exception("Не удалось отправить предпросмотр открытки")
        raise web.HTTPBadGateway(text="Предпросмотр не отправлен. Попробуй ещё раз.")
    return web.Response(status=204)


async def postcard_editor(request: web.Request):
    return web.FileResponse(Path(__file__).with_name("postcards.html"))


def postcard_surface_color(value: str) -> str:
    return value.lower() if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else "#efc9e1"


async def shared_postcard(token: str, user_id: int) -> asyncpg.Record | None:
    if len(token) != 32 or not token.isascii():
        return None
    async with db_pool.acquire() as connection:
        return await connection.fetchrow(
            """
            SELECT photos, surface_color FROM postcard_shares AS card
            WHERE token = $1 AND card.enabled
              AND (card.recipient_id IS NULL OR card.recipient_id = $2)
              AND NOT EXISTS (
                SELECT 1 FROM user_blocks
                WHERE blocker_id = $2 AND blocked_id = card.owner_id
            )
            """,
            token,
            user_id,
        )


async def open_shared_postcard(message: Message, token: str):
    if message.chat.type != "private":
        await message.answer("Открой ссылку на открытку в личном чате с Moodly.")
        return

    card = await shared_postcard(token, message.from_user.id)
    if not card:
        await message.answer("Открытка недоступна.")
        return

    await message.answer("💌 Тебе прислали открытку!", reply_markup=postcard_view_keyboard(token))


def postcard_view_keyboard(token: str) -> InlineKeyboardMarkup:
    app_url = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
    params = urlencode({"card": token})
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть открытку",
            web_app=WebAppInfo(url=f"{app_url}/postcards/view?{params}"),
        )
    ], [
        InlineKeyboardButton(text="Создать свою открытку", callback_data="postcard_create_own"),
    ]])


@dp.callback_query(F.data == "postcard_create_own", F.message.chat.type == "private")
async def create_postcard_from_received_card(callback: CallbackQuery, state: FSMContext):
    user = callback.from_user
    result = await register_moodly_user(user.id, user.username)
    await callback.answer()
    if result["is_new"]:
        await callback.message.answer(
            "Добро пожаловать в Moodly! Создать и посмотреть открытку можно бесплатно. "
            "Для отправки пополни баланс открыток в разделе «Мой кошелёк».",
            reply_markup=main_menu,
        )
    await open_postcard_editor(callback.message, state, recipient_id=None)


async def shared_postcard_viewer(request: web.Request):
    return web.FileResponse(
        Path(__file__).with_name("postcard-viewer.html"),
        headers={"Referrer-Policy": "no-referrer"},
    )


async def shared_postcard_content(request: web.Request):
    headers = {"Cache-Control": "private, no-store"}
    try:
        user_id = postcard_app_user(request.headers.get("X-Telegram-Init-Data", ""))
    except (ValueError, TypeError, KeyError):
        raise web.HTTPUnauthorized(text="Открой открытку из чата с Moodly.", headers=headers)

    token = request.query.get("card", "")
    card = await shared_postcard(token, user_id)
    if not card:
        raise web.HTTPNotFound(text="Доступ к открытке закрыт.", headers=headers)

    photos = card["photos"]
    page = request.query.get("page")
    if page is None:
        return web.json_response(
            {"pages": len(photos), "surface": card["surface_color"]}, headers=headers,
        )
    if len(page) != 1 or page not in "123456" or int(page) > len(photos):
        raise web.HTTPNotFound(text="Страница недоступна.", headers=headers)

    try:
        image = await bot.download(photos[int(page) - 1])
    except TelegramAPIError:
        logging.exception("Не удалось загрузить страницу открытки")
        raise web.HTTPBadGateway(text="Не удалось загрузить страницу.", headers=headers)
    if image is None:
        raise web.HTTPBadGateway(text="Не удалось загрузить страницу.", headers=headers)
    # A closure can occur while Telegram is serving the photo.
    if not await shared_postcard(token, user_id):
        raise web.HTTPNotFound(text="Доступ к открытке закрыт.", headers=headers)
    return web.Response(body=image.read(), content_type="image/jpeg", headers=headers)


@dp.callback_query(
    F.data.startswith(("postcard_share:", "postcard_resend:")),
    F.message.chat.type == "private",
)
async def create_postcard_share(callback: CallbackQuery, state: FSMContext):
    action, _, preview = callback.data.partition(":")
    owner_id = callback.from_user.id
    if not bot_username:
        await callback.answer("Бот ещё запускается. Попробуй позже.", show_alert=True)
        return

    try:
        async with asyncio.timeout(8):
            async with db_pool.acquire() as connection:
                async with connection.transaction():
                    owner = await connection.fetchrow(
                        """
                        SELECT postcards_balance, COALESCE(banned_until > NOW(), FALSE) AS banned
                        FROM users WHERE telegram_id = $1 FOR UPDATE
                        """,
                        owner_id,
                    )
                    if not owner or owner["banned"]:
                        await callback.answer("Отправка открыток недоступна.", show_alert=True)
                        return

                    saved = await connection.fetchrow(
                        "SELECT token, enabled FROM postcard_shares WHERE owner_id = $1 AND preview = $2 AND recipient_id IS NULL",
                        owner_id, preview,
                    )
                    if saved and not saved["enabled"]:
                        await callback.answer("Ссылка закрыта. Открой её в кошельке.", show_alert=True)
                        return
                    token = saved["token"] if saved else None
                    if token is None:
                        if action == "postcard_resend":
                            await callback.answer("Ссылка на открытку недоступна.", show_alert=True)
                            return
                        data = await state.get_data()
                        photos = data.get("postcard_photos")
                        if (not preview or preview != data.get("postcard_preview")
                                or data.get("recipient_id") is not None or not photos):
                            await callback.answer("Этот предпросмотр устарел.", show_alert=True)
                            return

                        balance = await connection.fetchval(
                            """
                            UPDATE users SET postcards_balance = postcards_balance - 1
                            WHERE telegram_id = $1 AND postcards_balance > 0
                            RETURNING postcards_balance
                            """,
                            owner_id,
                        )
                        if balance is None:
                            raise InsufficientPostcards
                        token = secrets.token_urlsafe(24)
                        await connection.execute(
                            "INSERT INTO postcard_shares (owner_id, preview, token, photos, surface_color) VALUES ($1, $2, $3, $4, $5)",
                            owner_id, preview, token, photos,
                            data.get("postcard_surface", "#efc9e1"),
                        )
                        await connection.execute(
                            """
                            INSERT INTO wallet_transactions
                                (telegram_id, item_type, amount, operation, payment_id, description)
                            VALUES ($1, 'postcard', 1, 'spend', $2, 'Ссылка на открытку')
                            """,
                            owner_id, f"postcard_share:{preview}",
                        )
    except InsufficientPostcards:
        await callback.answer("В кошельке нет открыток. Предпросмотр сохранён.", show_alert=True)
        return
    except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
        logging.exception("Не удалось подготовить ссылку на открытку")
        await callback.answer("Не удалось подготовить ссылку. Попробуй ещё раз.", show_alert=True)
        return

    if (await state.get_data()).get("postcard_preview") == preview:
        await state.clear()

    link = f"https://t.me/{bot_username}?start=card_{token}"
    try:
        await callback.answer()
    except TelegramAPIError:
        logging.warning("Не удалось подтвердить нажатие кнопки ссылки на открытку")

    keyboard = None
    try:
        prepared = await bot.save_prepared_inline_message(
            user_id=owner_id,
            result=InlineQueryResultArticle(
                id=token,
                title="Открытка Moodly",
                input_message_content=InputTextMessageContent(
                    message_text=f"💌 Тебе открытка от Moodly!\n{link}",
                ),
            ),
            allow_user_chats=True,
        )
        app_url = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
        params = urlencode({"message": prepared.id})
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Выбрать личный чат",
                web_app=WebAppInfo(url=f"{app_url}/postcards/share?{params}"),
            )
        ]])
    except TelegramAPIError:
        logging.exception("Не удалось открыть выбор чата для ссылки на открытку")

    await callback.message.answer(
        f"💌 Открытка готова. Эту ссылку можно отправить в личку:\n{link}",
        reply_markup=keyboard,
    )


async def postcard_share_page(request: web.Request):
    return web.Response(content_type="text/html", text="""<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Поделиться открыткой Moodly</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<body style="font:16px system-ui;padding:20px;background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#242424)">
<h1>Отправить открытку</h1>
<button type="button" id="choose" style="font:inherit;padding:12px">Выбрать личный чат</button>
<p role="status" id="feedback"></p>
<script>
const app = window.Telegram?.WebApp;
const prepared = new URL(location.href).searchParams.get('message');
const button = document.getElementById('choose');
const feedback = document.getElementById('feedback');
app?.ready();
if (!app?.initData || !prepared || !app.isVersionAtLeast('8.0') || !app.shareMessage) {
  button.disabled = true;
  feedback.textContent = 'Если выбор чата недоступен, скопируй ссылку из чата с Moodly.';
} else {
  button.addEventListener('click', () => {
    app.shareMessage(prepared, sent => {
      if (sent) app.close();
      else feedback.textContent = 'Ссылку также можно скопировать из чата с Moodly.';
    });
  });
}
</script>
</body>
</html>""")


@dp.callback_query(F.data.startswith(("postcard_send:", "postcard_cancel:")))
async def finish_postcard(callback: CallbackQuery, state: FSMContext):
    action, _, preview = callback.data.partition(":")
    data = await state.get_data()
    if not preview or preview != data.get("postcard_preview"):
        await callback.answer("Этот предпросмотр устарел.", show_alert=True)
        return

    if action == "postcard_cancel":
        await state.clear()
        await callback.answer("Отправка отменена. Баланс сохранён.", show_alert=True)
        return

    sender_id = callback.from_user.id
    recipient_id = data.get("recipient_id")
    if recipient_id is None:
        await callback.answer("Выбери «Отправить в личку».", show_alert=True)
        return
    if sender_id == recipient_id:
        await callback.answer("Нельзя отправить открытку себе.", show_alert=True)
        return

    photos = data.get("postcard_photos")
    if not photos and isinstance(callback.message, Message) and callback.message.photo:
        photos = [callback.message.photo[-1].file_id]
    if not photos:
        await callback.answer("Не удалось найти страницы открытки.", show_alert=True)
        return

    token = secrets.token_urlsafe(24)
    try:
        async with db_pool.acquire() as connection:
            async with connection.transaction():
                allowed = await connection.fetchval(
                    """
                    SELECT EXISTS (SELECT 1 FROM users WHERE telegram_id = $2)
                       AND NOT EXISTS (
                           SELECT 1 FROM user_blocks WHERE blocker_id = $2 AND blocked_id = $1
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM users WHERE telegram_id = $1 AND banned_until > NOW()
                       )
                    """,
                    sender_id,
                    recipient_id,
                )
                if not allowed:
                    await callback.answer("Отправка этому получателю недоступна.", show_alert=True)
                    return

                spent = await connection.fetchval(
                    """
                    INSERT INTO wallet_transactions
                        (telegram_id, item_type, amount, operation, payment_id, description)
                    VALUES ($1, 'postcard', 1, 'spend', $2, 'Отправка открытки')
                    ON CONFLICT (payment_id) DO NOTHING
                    RETURNING id
                    """,
                    sender_id,
                    f"postcard_spend:{preview}",
                )
                if spent is None:
                    await callback.answer("Эта открытка уже обработана.", show_alert=True)
                    return
                balance = await connection.fetchval(
                    """
                    UPDATE users SET postcards_balance = postcards_balance - 1
                    WHERE telegram_id = $1 AND postcards_balance > 0
                    RETURNING postcards_balance
                    """,
                    sender_id,
                )
                if balance is None:
                    raise InsufficientPostcards
                await connection.execute(
                    """
                    INSERT INTO postcard_shares
                        (owner_id, preview, token, photos, surface_color, recipient_id)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                    sender_id, preview, token, photos,
                    data.get("postcard_surface", "#efc9e1"), recipient_id,
                )
    except InsufficientPostcards:
        await callback.answer(
            "В кошельке нет открыток. Предпросмотр сохранён. "
            "После пополнения нажми «Отправить» снова.",
            show_alert=True,
        )
        return
    except Exception:
        logging.exception("Не удалось подготовить отправку открытки")
        await callback.answer("Не удалось подготовить отправку открытки.", show_alert=True)
        return

    if (await state.get_data()).get("postcard_preview") == preview:
        await state.clear()

    try:
        await callback.answer("Отправляем открытку…")
    except TelegramAPIError:
        logging.warning("Не удалось подтвердить нажатие для открытки %s", preview)

    try:
        await bot.send_message(
            recipient_id, "💌 Тебе пришла анонимная открытка!",
            reply_markup=postcard_view_keyboard(token),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        try:
            async with db_pool.acquire() as connection:
                async with connection.transaction():
                    refunded = await connection.fetchval(
                        """
                        INSERT INTO wallet_transactions
                            (telegram_id, item_type, amount, operation, payment_id, description)
                        VALUES ($1, 'postcard', 1, 'refund', $2, 'Открытка не доставлена')
                        ON CONFLICT (payment_id) DO NOTHING
                        RETURNING id
                        """,
                        sender_id,
                        f"postcard_refund:{preview}",
                    )
                    if refunded is not None:
                        await connection.execute(
                            "UPDATE postcard_shares SET enabled = FALSE WHERE token = $1", token,
                        )
                        await connection.execute(
                            "UPDATE users SET postcards_balance = postcards_balance + 1 WHERE telegram_id = $1",
                            sender_id,
                        )
        except Exception:
            logging.exception("Не удалось вернуть открытку %s", preview)
            result = "⚠️ Telegram отклонил открытку. Не удалось подтвердить возврат."
        else:
            result = "⚠️ Telegram отклонил открытку. Она возвращена в кошелёк."
    except TelegramAPIError:
        logging.exception("Неизвестен результат отправки открытки %s", preview)
        result = "⚠️ Не удалось определить результат доставки. Проверь у получателя перед повторной отправкой."
    else:
        result = "✅ Открытка отправлена. Списана 1 открытка."

    await callback.message.answer(result, reply_markup=main_menu)


class InsufficientPostcards(Exception):
    pass


# Начало написания анонимного сообщения
@dp.message(lambda message: message.text == "✉️ Написать анонимно")
async def begin_anonymous_message(
    message: Message,
    state: FSMContext
):
    data = await state.get_data()

    if not data.get("recipient_id"):
        await message.answer(
            "Сначала перейди по персональной ссылке Moodly."
        )
        return

    await state.set_state(SendMessageState.waiting_for_text)

    await message.answer(
        "✍️ Напиши текст анонимного сообщения:"
    )


# Начало отправки сообщения с псевдонимом
@dp.message(lambda message: message.text == "🎭 С псевдонимом")
async def begin_alias_message(
    message: Message,
    state: FSMContext
):
    data = await state.get_data()

    if not data.get("recipient_id"):
        await begin_username_search(message, state, alias_username_search=True)
        return

    async with db_pool.acquire() as connection:
        balance = await connection.fetchval(
            """
            SELECT alias_messages_balance
            FROM users
            WHERE telegram_id = $1
            """,
            message.from_user.id
        )

    if not balance or balance < 1:
        await message.answer(
            "🎭 У тебя пока нет сообщений с псевдонимом.\n\n"
            "Пополнить баланс можно в разделе «👛 Мой кошелёк»."
        )
        return

    await state.set_state(
        SendMessageState.waiting_for_alias
    )

    await message.answer(
        "🎭 Введи псевдоним, от имени которого "
        "будет отправлено сообщение:"
    )


# Получение псевдонима
@dp.message(SendMessageState.waiting_for_alias)
async def receive_alias(
    message: Message,
    state: FSMContext
):
    alias = (message.text or "").strip()

    if not alias:
        await message.answer("Введи текстовый псевдоним.")
        return

    if len(alias) > 30:
        await message.answer(
            "Псевдоним слишком длинный. Максимум — 30 символов."
        )
        return

    if violates_message_rules(alias):
        await message.answer(MODERATION_NOTICE)
        return

    await state.update_data(alias=alias)

    await state.set_state(
        SendMessageState.waiting_for_alias_message
    )

    await message.answer(
        f"🎭 Псевдоним: {alias}\n\n"
        "Теперь напиши текст сообщения:"
    )


# Получение текста сообщения с псевдонимом
@dp.message(SendMessageState.waiting_for_alias_message)
async def receive_alias_message(
    message: Message,
    state: FSMContext
):
    text = (message.text or "").strip()

    if not text:
        await message.answer(
            "Сообщение не может быть пустым. Напиши текст."
        )
        return

    if len(text) > 4000:
        await message.answer(
            "Сообщение слишком длинное. Максимум — 4000 символов."
        )
        return

    if violates_message_rules(text):
        await message.answer(MODERATION_NOTICE)
        return

    data = await state.get_data()

    alias = data.get("alias")
    recipient_id = data.get("recipient_id")

    if not alias or not recipient_id:
        await state.clear()
        await message.answer(
            "Не удалось получить данные отправки. "
            "Начни заново по персональной ссылке Moodly."
        )
        return

    preview_text = (
        "📨 Предпросмотр сообщения:\n\n"
        f"🎭 От: {alias}\n"
        f"💬 {text}\n\n"
        "Отправить это сообщение?"
    )
    if len(preview_text.encode("utf-16-le")) // 2 > 4096:
        await message.answer(
            "Предпросмотр не помещается в одно сообщение Telegram. "
            "Сократи текст и отправь его ещё раз."
        )
        return

    preview_id = secrets.token_urlsafe(9)
    await state.update_data(alias_message_text=text, alias_preview_id=preview_id)


    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Отправить",
                    callback_data=f"confirm_alias_send:{preview_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"cancel_alias_send:{preview_id}"
                )
            ]
        ]
    )

    await message.answer(
        preview_text,
        reply_markup=keyboard
    )


# Отмена отправки сообщения с псевдонимом
@dp.callback_query(
    lambda callback: (callback.data or "").partition(":")[0] == "cancel_alias_send"
)
async def cancel_alias_send(
    callback: CallbackQuery,
    state: FSMContext
):
    data = await state.get_data()
    preview_id = callback.data.partition(":")[2]
    if not preview_id or preview_id != data.get("alias_preview_id"):
        await callback.answer("Этот предпросмотр устарел.", show_alert=True)
        return

    await state.clear()

    await callback.message.edit_text(
        "❌ Отправка сообщения с псевдонимом отменена.\n"
        "Баланс не изменён."
    )

    await callback.answer("Отменено")


# Подтверждение отправки сообщения с псевдонимом
@dp.callback_query(
    lambda callback: (callback.data or "").partition(":")[0] == "confirm_alias_send"
)
async def confirm_alias_send(
    callback: CallbackQuery,
    state: FSMContext
):
    data = await state.get_data()
    preview_id = callback.data.partition(":")[2]
    if not preview_id or preview_id != data.get("alias_preview_id"):
        await callback.answer("Этот предпросмотр устарел.", show_alert=True)
        return

    alias = data.get("alias")
    alias_message_text = data.get("alias_message_text")
    recipient_id = data.get("recipient_id")

    if not alias or not alias_message_text or not recipient_id:
        await callback.answer(
            "Данные отправки потерялись. Начни заново.",
            show_alert=True
        )
        return

    if violates_message_rules(alias) or violates_message_rules(alias_message_text):
        await callback.answer(MODERATION_NOTICE, show_alert=True)
        return

    if callback.from_user.id == recipient_id:
        await callback.answer(
            "Нельзя отправить сообщение самому себе.",
            show_alert=True
        )
        return


    sender_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        is_banned = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM users
                WHERE telegram_id = $1
                  AND banned_until > NOW()
            )
            """,
            sender_id
        )

    if is_banned:
        await callback.answer(
            "🚫 Твой аккаунт временно заблокирован "
            "за нарушение правил Moodly.",
            show_alert=True
        )
        return

    async with db_pool.acquire() as connection:
        last_message_sent_at = await connection.fetchval(
            """
            SELECT last_message_sent_at
            FROM users
            WHERE telegram_id = $1
            """,
            sender_id
        )

    if last_message_sent_at:
        seconds_passed = (
            datetime.now(last_message_sent_at.tzinfo)
            - last_message_sent_at
        ).total_seconds()

        if seconds_passed < 10:
            await callback.answer(
                f"⏳ Подожди ещё {int(10 - seconds_passed) + 1} сек.",
                show_alert=True
            )
            return

    async with db_pool.acquire() as connection:
        recent_recipients = await connection.fetchval(
            """
            SELECT COUNT(DISTINCT recipient_id)
            FROM message_rate_limits
            WHERE sender_id = $1
              AND created_at > NOW() - INTERVAL '1 minute'
            """,
            sender_id
        )

    if recent_recipients >= 5:
        await callback.answer(
            "🚫 Лимит отправки достигнут. "
            "Попробуй снова через минуту.",
            show_alert=True
        )
        return

    async with db_pool.acquire() as connection:
        is_blocked = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM user_blocks
                WHERE blocker_id = $1
                  AND blocked_id = $2
            )
            """,
            recipient_id,
            sender_id
        )

    if is_blocked:
        await callback.answer(
            "🚫 Владелец ссылки ограничил возможность "
            "отправлять ему сообщения.",
            show_alert=True
        )
        return

    # Уникальный идентификатор этой отправки
    spend_id = (
        f"alias_spend:{sender_id}:"
        f"{callback.message.chat.id}:"
        f"{callback.message.message_id}"
    )


    try:
        async with db_pool.acquire() as connection:
            async with connection.transaction():

                # Регистрируем уникальное списание
                transaction_id = await connection.fetchval(
                    """
                    INSERT INTO wallet_transactions (
                        telegram_id,
                        item_type,
                        amount,
                        operation,
                        payment_id,
                        description
                    )
                    VALUES (
                        $1,
                        'alias_message',
                        1,
                        'spend',
                        $2,
                        $3
                    )
                    ON CONFLICT (payment_id) DO NOTHING
                    RETURNING id
                    """,
                    sender_id,
                    spend_id,
                    f"Отправка сообщения с псевдонимом: {alias}"
                )

                if transaction_id is None:
                    duplicate_operation = True
                else:
                    duplicate_operation = False

                    # Списываем одну возможность
                    new_balance = await connection.fetchval(
                        """
                        UPDATE users
                        SET alias_messages_balance =
                            alias_messages_balance - 1
                        WHERE telegram_id = $1
                          AND alias_messages_balance > 0
                        RETURNING alias_messages_balance
                        """,
                        sender_id
                    )

                    if new_balance is None:
                        raise ValueError(
                            "INSUFFICIENT_ALIAS_BALANCE"
                        )

                    # Создаём или находим активный диалог
                    user1_id = min(sender_id, recipient_id)
                    user2_id = max(sender_id, recipient_id)

                    dialog_id = await connection.fetchval(
                        """
                        INSERT INTO dialogs (user1_id, user2_id)
                        VALUES ($1, $2)
                        ON CONFLICT (user1_id, user2_id)
                        WHERE is_active = TRUE
                        DO NOTHING
                        RETURNING id
                        """,
                        user1_id,
                        user2_id
                    )

                    if dialog_id is None:
                        dialog_id = await connection.fetchval(
                            """
                            SELECT id
                            FROM dialogs
                            WHERE user1_id = $1
                              AND user2_id = $2
                              AND is_active = TRUE
                            """,
                            user1_id,
                            user2_id
                        )

                    if dialog_id is None:
                        raise RuntimeError(
                            "Не удалось создать или найти диалог"
                        )

                    # Сохраняем сообщение с псевдонимом
                    message_id = await connection.fetchval(
                        """
                        INSERT INTO messages (
                            dialog_id,
                            sender_id,
                            recipient_id,
                            text,
                            sender_alias,
                            delivery_status
                        )
                        VALUES ($1, $2, $3, $4, $5, 'pending')
                        RETURNING id
                        """,
                        dialog_id,
                        sender_id,
                        recipient_id,
                        alias_message_text,
                        alias
                    )

        if duplicate_operation:
            await callback.answer(
                "Эта отправка уже обрабатывается.",
                show_alert=True
            )
            return

    except ValueError:
        await callback.answer(
            "Недостаточно сообщений с псевдонимом.",
            show_alert=True
        )
        return

    except Exception:
        logging.exception(
            "Ошибка подготовки сообщения с псевдонимом"
        )

        await callback.answer(
            "Не удалось подготовить сообщение. "
            "Баланс не должен измениться.",
            show_alert=True
        )
        return



    try:
        await callback.answer("Отправляем сообщение…")
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        logging.warning(
            "Не удалось обновить предпросмотр отправки %s",
            message_id,
            exc_info=True,
        )


    try:
        telegram_message = await bot.send_message(
            chat_id=recipient_id,
            text=(
                f"🎭 Тебе пришло сообщение от «{alias}»!\n\n"
                f"{alias_message_text}"
            )
        )

    except (TelegramBadRequest, TelegramForbiddenError):
        try:
            async with db_pool.acquire() as connection:
                async with connection.transaction():
                    refunded_message = await connection.fetchval(
                        """
                        UPDATE messages
                        SET delivery_status = 'failed'
                        WHERE id = $1 AND sender_id = $2
                          AND delivery_status = 'pending'
                        RETURNING id
                        """,
                        message_id,
                        sender_id,
                    )
                    if refunded_message is not None:
                        await connection.execute(
                            """
                            UPDATE users
                            SET alias_messages_balance = alias_messages_balance + 1
                            WHERE telegram_id = $1
                            """,
                            sender_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO wallet_transactions (
                                telegram_id, item_type, amount, operation,
                                payment_id, description
                            )
                            VALUES ($1, 'alias_message', 1, 'refund', $2, $3)
                            """,
                            sender_id,
                            f"alias_refund:{message_id}",
                            "Возврат за недоставленное сообщение с псевдонимом",
                        )
        except Exception:
            logging.exception("Не удалось вернуть списание за сообщение %s", message_id)
            reply = "⚠️ Telegram отклонил сообщение. Не удалось подтвердить возврат."
        else:
            if refunded_message is not None:
                reply = "⚠️ Telegram отклонил сообщение. 1 возможность возвращена в кошелёк."
            else:
                reply = "⚠️ Telegram отклонил сообщение. Проверь историю в кошельке."

        await state.clear()
        await callback.message.answer(reply)
        return

    except Exception:
        logging.exception(
            "Ошибка доставки сообщения с псевдонимом"
        )

        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE messages
                SET delivery_status = 'unknown'
                WHERE id = $1
                  AND delivery_status = 'pending'
                """,
                message_id
            )

        await callback.message.answer(
            "⚠️ Не удалось определить результат доставки. "
            "Баланс временно не возвращён, чтобы избежать "
            "повторной отправки."
        )
        await state.clear()
        return


    try:
        async with db_pool.acquire() as connection:
            async with connection.transaction():

                await connection.execute(
                    """
                    UPDATE messages
                    SET is_delivered = TRUE,
                        telegram_message_id = $2,
                        delivery_status = 'delivered'
                    WHERE id = $1
                    """,
                    message_id,
                    telegram_message.message_id
                )

                await connection.execute(
                    """
                    UPDATE users AS invited
                    SET alias_referral_pending = TRUE
                    WHERE invited.telegram_id = $1
                      AND invited.referred_by IS NOT NULL
                      AND invited.alias_referral_rewarded = FALSE
                      AND EXISTS (
                          SELECT 1
                          FROM messages AS current_message
                          WHERE current_message.id = $2
                            AND current_message.sender_id = $1
                            AND current_message.is_delivered = TRUE
                            AND current_message.delivery_status = 'delivered'
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM messages AS previous_message
                          WHERE previous_message.sender_id = $1
                            AND previous_message.id != $2
                            AND previous_message.is_delivered = TRUE
                            AND previous_message.delivery_status = 'delivered'
                      )
                    """,
                    sender_id,
                    message_id
                )

                await connection.execute(
                    """
                    UPDATE users
                    SET last_message_sent_at = NOW()
                    WHERE telegram_id = $1
                    """,
                    sender_id
                )

                await connection.execute(
                    """
                    INSERT INTO message_rate_limits (
                        sender_id,
                        recipient_id
                    )
                    VALUES ($1, $2)
                    """,
                    sender_id,
                    recipient_id
                )

    except Exception:
        logging.exception(
            "Сообщение доставлено, но не удалось обновить БД"
        )

        await callback.message.answer(
            "⚠️ Сообщение доставлено, но не удалось "
            "обновить историю и ограничения отправки. "
            "Не отправляй его повторно."
        )
        await state.clear()
        return

    # Начисляем общую реферальную награду
    try:
        await award_alias_referral_reward(
            sender_id=sender_id,
            message_id=message_id
        )
    except Exception:
        logging.exception(
            "Ошибка начисления реферальной награды за псевдоним"
        )


    await callback.message.answer(
        "✅ Сообщение с псевдонимом успешно отправлено!\n\n"
        f"🎭 Псевдоним: {alias}\n"
        "👛 Списана 1 возможность отправки."
    )

    await state.clear()



@dp.message(SendMessageState.waiting_for_text)
async def receive_anonymous_message(
    message: Message,
    state: FSMContext
):
    if not message.text:
        await message.answer(
            "Пожалуйста, отправь текстовое сообщение."
        )
        return

    if violates_message_rules(message.text):
        await message.answer(MODERATION_NOTICE)
        return

    data = await state.get_data()
    recipient_id = data.get("recipient_id")

    if not recipient_id:
        await state.clear()
        await message.answer(
            "Ссылка потерялась. Перейди по персональной ссылке Moodly ещё раз.",
            reply_markup=main_menu
        )
        return

    sender_id = message.from_user.id
    referrer_id = data.get("referrer_id")

    # Проверка интервала между отправками
    async with db_pool.acquire() as connection:
        remaining_seconds = await connection.fetchval(
            """
            SELECT GREATEST(
                0,
                CEIL(
                    EXTRACT(
                        EPOCH FROM (
                            last_message_sent_at
                            + INTERVAL '10 seconds'
                            - NOW()
                        )
                    )
                )::INTEGER
            )
            FROM users
            WHERE telegram_id = $1
            """,
            sender_id
        )

    if remaining_seconds and remaining_seconds > 0:
        await message.answer(
            f"⏳ Не торопись! Следующее сообщение можно отправить "
            f"через {remaining_seconds} сек."
        )
        return

    # Проверка массовой рассылки
    async with db_pool.acquire() as connection:
        sent_count = await connection.fetchval(
            """
            SELECT COUNT(DISTINCT recipient_id)
            FROM message_rate_limits
            WHERE sender_id = $1
              AND sent_at > NOW() - INTERVAL '1 minute'
            """,
            sender_id
        )

    if sent_count >= 5:
        await message.answer(
            "🚫 Ты достиг лимита отправки: "
            "не более 5 сообщений в минуту. "
            "Попробуй немного позже."
        )
        return

    # Проверка временной блокировки
    async with db_pool.acquire() as connection:
        is_banned = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM users
                WHERE telegram_id = $1
                  AND banned_until > NOW()
            )
            """,
            sender_id
        )

    if is_banned:
        await state.clear()
        await message.answer(
            "🚫 Твой аккаунт временно заблокирован "
            "за нарушение правил Moodly.",
            reply_markup=main_menu
        )
        return

    # Проверка блокировки получателем
    async with db_pool.acquire() as connection:
        is_blocked = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM user_blocks
                WHERE blocker_id = $1
                  AND blocked_id = $2
            )
            """,
            recipient_id,
            sender_id
        )

    if is_blocked:
        await state.clear()
        await message.answer(
            "🚫 Владелец ссылки ограничил возможность "
            "отправлять ему сообщения.",
            reply_markup=main_menu
        )
        return

    # Создание диалога и сохранение сообщения
    user1_id = min(sender_id, recipient_id)
    user2_id = max(sender_id, recipient_id)

    async with db_pool.acquire() as connection:
        async with connection.transaction():
            dialog_id = await connection.fetchval(
                """
                INSERT INTO dialogs (user1_id, user2_id)
                VALUES ($1, $2)
                ON CONFLICT (user1_id, user2_id)
                WHERE is_active = TRUE
                DO NOTHING
                RETURNING id
                """,
                user1_id,
                user2_id
            )

            if dialog_id is None:
                dialog_id = await connection.fetchval(
                    """
                    SELECT id
                    FROM dialogs
                    WHERE user1_id = $1
                      AND user2_id = $2
                      AND is_active = TRUE
                    """,
                    user1_id,
                    user2_id
                )

            if dialog_id is None:
                raise RuntimeError(
                    "Не удалось создать или найти активный диалог"
                )

            message_id = await connection.fetchval(
                """
                INSERT INTO messages (
                    dialog_id,
                    sender_id,
                    recipient_id,
                    text
                )
                VALUES ($1, $2, $3, $4)
                RETURNING id
                """,
                dialog_id,
                sender_id,
                recipient_id,
                message.text
            )

    # Отправка сообщения через Telegram
    try:
        telegram_message = await bot.send_message(
            chat_id=recipient_id,
            text=(
                "✉️ Тебе пришло новое анонимное сообщение!\n\n"
                f"{message.text}"
            )
        )

    except Exception:
        logging.exception(
            "Ошибка доставки сообщения через Telegram"
        )

        try:
            async with db_pool.acquire() as connection:
                await connection.execute(
                    """
                    UPDATE messages
                    SET delivery_status = 'failed'
                    WHERE id = $1
                      AND delivery_status = 'pending'
                    """,
                    message_id
                )

        except Exception:
            logging.exception(
                "Не удалось сохранить статус failed в базе данных"
            )

        await message.answer(
            "⚠️ Сообщение сохранено, но доставить его пока не удалось."
        )

        await state.clear()
        return

    # Telegram подтвердил отправку.
    # Сохраняем результат в базе данных.
    database_updated = True

    try:
        async with db_pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    """
                    UPDATE messages
                    SET
                        is_delivered = TRUE,
                        telegram_message_id = $2,
                        delivery_status = 'delivered'
                    WHERE id = $1
                    """,
                    message_id,
                    telegram_message.message_id
                )

                await connection.execute(
                    """
                    UPDATE users AS invited
                    SET alias_referral_pending = TRUE
                    WHERE invited.telegram_id = $1
                      AND invited.referred_by IS NOT NULL
                      AND invited.alias_referral_rewarded = FALSE
                      AND EXISTS (
                          SELECT 1
                          FROM messages AS current_message
                          WHERE current_message.id = $2
                            AND current_message.sender_id = $1
                            AND current_message.is_delivered = TRUE
                            AND current_message.delivery_status = 'delivered'
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM messages AS previous_message
                          WHERE previous_message.sender_id = $1
                            AND previous_message.id != $2
                            AND previous_message.is_delivered = TRUE
                            AND previous_message.delivery_status = 'delivered'
                      )
                    """,
                    sender_id,
                    message_id
                )

                await connection.execute(
                    """
                    UPDATE users
                    SET last_message_sent_at = NOW()
                    WHERE telegram_id = $1
                    """,
                    sender_id
                )

                await connection.execute(
                    """
                    INSERT INTO message_rate_limits (
                        sender_id,
                        recipient_id
                    )
                    VALUES ($1, $2)
                    """,
                    sender_id,
                    recipient_id
                )

    except Exception:
        database_updated = False
        logging.exception(
            "Сообщение доставлено, но не удалось обновить базу данных"
        )

    # Сообщаем отправителю результат
    if database_updated:
        await message.answer(
            "📨 Анонимное сообщение успешно доставлено!"
        )
    else:
        await message.answer(
            "📨 Сообщение доставлено получателю!\n\n"
            "⚠️ Но возникла техническая ошибка при обновлении "
            "данных. Не отправляй сообщение повторно."
        )

    # Начисляем общую реферальную награду
    if database_updated:
        try:
            await award_alias_referral_reward(
                sender_id=sender_id,
                message_id=message_id
            )
        except Exception:
            logging.exception(
                "Ошибка начисления реферальной награды за обычное сообщение"
            )

    await state.clear()






# Возврат в главное меню
# Мои диалоги — список переписок
@dp.message(lambda message: message.text == "💬 Мои диалоги")
async def my_dialogs_handler(message: Message):
    user_id = message.from_user.id

    async with db_pool.acquire() as connection:
        dialogs = await connection.fetch(
            """
            SELECT
                id,
                CASE
                    WHEN user1_id = $1 THEN user2_id
                    ELSE user1_id
                END AS partner_id,
                created_at,
                is_active
            FROM dialogs
            WHERE user1_id = $1 OR user2_id = $1
            ORDER BY created_at DESC
            """,
            user_id
        )

    if not dialogs:
        await message.answer(
            "💬 У тебя пока нет диалогов.",
            reply_markup=main_menu
        )
        return

    await message.answer(
        f"💬 Твои диалоги: {len(dialogs)}"
    )

    for dialog in dialogs:
        status = "🟢 Активный" if dialog["is_active"] else "🔒 Завершённый"

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Открыть диалог",
                        callback_data=f"open_dialog:{dialog['id']}"
                    )
                ]
            ]
        )

        await message.answer(
            f"Диалог №{dialog['id']}\n"
            f"{status}",
            reply_markup=keyboard
        )

# Открытие конкретного диалога
@dp.callback_query(lambda callback: callback.data.startswith("open_dialog:"))
async def open_dialog_handler(callback: CallbackQuery):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    history_limit = 500 if user_id == ADMIN_ID else 50

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow(
            """
            SELECT id, is_active
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
            """,
            dialog_id,
            user_id
        )

        if not dialog:
            await callback.answer(
                "Диалог не найден.",
                show_alert=True
            )
            return

        messages = await connection.fetch(
            """
            SELECT id, sender_id, sender_alias, text, created_at
            FROM (
                SELECT id, sender_id, sender_alias, text, created_at
                FROM messages
                WHERE dialog_id = $1
                ORDER BY created_at DESC
                LIMIT $2
            ) AS recent_messages
            ORDER BY created_at ASC
            """,
            dialog_id,
            history_limit
        )

    await callback.answer()

    if not messages:
        await callback.message.answer(
            "В этом диалоге пока нет сообщений."
        )
        return

    buttons = []

    if dialog["is_active"]:
        buttons.append([
            InlineKeyboardButton(
                text="↩️ Ответить",
                callback_data=f"reply_dialog:{dialog_id}"
            )
        ])

        buttons.append([
            InlineKeyboardButton(
                text="🚫 Заблокировать",
                callback_data=f"block_user:{dialog_id}"
            )
        ])

        buttons.append([
            InlineKeyboardButton(
                text="🔒 Завершить диалог",
                callback_data=f"finish_dialog:{dialog_id}"
            )
        ])

    reply_keyboard = InlineKeyboardMarkup(
        inline_keyboard=buttons
    )

    await callback.message.answer(
        f"💬 История диалога №{dialog_id}",
        reply_markup=reply_keyboard
    )

    for msg in messages:
        date = msg["created_at"].strftime("%d.%m.%Y %H:%M")

        if msg["sender_id"] == user_id:
            author = "Ты"
            keyboard = None
        else:
            author = (
                f"🎭 {msg['sender_alias']}"
                if msg["sender_alias"]
                else "Собеседник"
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🚩 Пожаловаться",
                            callback_data=f"report_message:{msg['id']}"
                        )
                    ]
                ]
            )

        await callback.message.answer(
            f"{author}\n"
            f"🕒 {date}\n\n"
            f"{msg['text']}",
            reply_markup=keyboard
        )

# Выбор причины жалобы
@dp.callback_query(
    lambda callback: callback.data.startswith("report_message:")
)
async def report_message_handler(callback: CallbackQuery):
    message_id = int(callback.data.split(":")[1])

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📢 Спам или реклама",
                    callback_data=f"report_reason:{message_id}:spam"
                )
            ],
            [
                InlineKeyboardButton(
                    text="😡 Оскорбления или травля",
                    callback_data=f"report_reason:{message_id}:harassment"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⚠️ Угрозы",
                    callback_data=f"report_reason:{message_id}:threats"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🚫 Неприемлемое содержание",
                    callback_data=f"report_reason:{message_id}:inappropriate"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📝 Другое",
                    callback_data=f"report_reason:{message_id}:other"
                )
            ]
        ]
    )

    await callback.message.answer(
        "🚩 Выбери причину жалобы:",
        reply_markup=keyboard
    )

    await callback.answer()

# Сохранение жалобы
@dp.callback_query(
    lambda callback: callback.data.startswith("report_reason:")
)
async def report_reason_handler(callback: CallbackQuery):
    _, message_id, reason_code = callback.data.split(":")
    message_id = int(message_id)

    reasons = {
        "spam": "Спам или реклама",
        "harassment": "Оскорбления или травля",
        "threats": "Угрозы",
        "inappropriate": "Неприемлемое содержание",
        "other": "Другое"
    }

    reason = reasons.get(reason_code)

    if not reason:
        await callback.answer("Неизвестная причина.", show_alert=True)
        return

    reporter_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        message = await connection.fetchrow(
            """
            SELECT sender_id, dialog_id, text, created_at
            FROM messages
            WHERE id = $1
            """,
            message_id
        )

        if not message:
            await callback.answer("Сообщение не найдено.", show_alert=True)
            return

        reporter_username = callback.from_user.username or "не указан"
        reported_user_id = message["sender_id"]
        message_text = message["text"]
        message_date = message["created_at"].strftime("%d.%m.%Y %H:%M")

        if message["sender_id"] == reporter_id:
            await callback.answer(
                "Нельзя пожаловаться на своё сообщение.",
                show_alert=True
            )
            return

        participant = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM dialogs
                WHERE id = $1
                  AND (user1_id = $2 OR user2_id = $2)
            )
            """,
            message["dialog_id"],
            reporter_id
        )

        if not participant:
            await callback.answer("Нет доступа к этой жалобе.", show_alert=True)
            return

        try:
            report_id = await connection.fetchval(
                """
                INSERT INTO reports (
                    message_id,
                    reporter_id,
                    reported_user_id,
                    reason
                )
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (message_id, reporter_id) DO NOTHING
                RETURNING id
                """,
                message_id,
                reporter_id,
                message["sender_id"],
                reason
            )
        except Exception:
            logging.exception("Ошибка сохранения жалобы")
            await callback.answer("Не удалось отправить жалобу.", show_alert=True)
            return

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Жалоба отправлена!")
    await callback.message.answer(
        "✅ Спасибо! Жалоба отправлена на рассмотрение."
    )
    try:
        if report_id is None:
            await callback.answer(
                "Эта жалоба уже была отправлена ранее.",
                show_alert=True
            )
            return

        moderation_keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Принять жалобу",
                        callback_data=f"resolve_report:{report_id}:accepted"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="❌ Отклонить жалобу",
                        callback_data=f"resolve_report:{report_id}:rejected"
                    )
                ]
            ]
        )
        await bot.send_message(
            ADMIN_ID,
            f"🚩 НОВАЯ ЖАЛОБА Moodly\n\n"
            f"👤 Кто пожаловался: @{reporter_username}\n"
            f"🆔 ID отправителя жалобы: {reporter_id}\n\n"
            f"⚠️ На кого жалоба: {reported_user_id}\n"
            f"📌 Причина: {reason}\n"
            f"🕒 Дата сообщения: {message_date}\n\n"
            f"💬 Текст сообщения:\n{message_text}",
            reply_markup=moderation_keyboard
        )
    except Exception:
        logging.exception("Не удалось отправить уведомление о жалобе")

# Рассмотрение жалобы
@dp.callback_query(
    lambda callback: callback.data.startswith("resolve_report:")
)
async def resolve_report_handler(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "У тебя нет прав для этого действия.",
            show_alert=True
        )
        return

    _, report_id, status = callback.data.split(":")
    report_id = int(report_id)

    if status not in ("accepted", "rejected"):
        await callback.answer("Неизвестное действие.", show_alert=True)
        return

    async with db_pool.acquire() as connection:
        async with connection.transaction():
            reported_user_id = await connection.fetchval(
                """
                SELECT reported_user_id
                FROM reports
                WHERE id = $1
                  AND status = 'pending'
                """,
                report_id
            )

            if reported_user_id is None:
                result = "UPDATE 0"
            else:
                result = await connection.execute(
                    """
                    UPDATE reports
                    SET status = $1
                    WHERE id = $2
                      AND status = 'pending'
                    """,
                    status,
                    report_id
                )

                if status == "accepted":
                    await connection.execute(
                        """
                        UPDATE users
                        SET
                            warnings = warnings + 1,
                            banned_until = CASE
                                WHEN warnings + 1 = 3
                                    THEN NOW() + INTERVAL '24 hours'
                                WHEN warnings + 1 >= 4
                                    THEN NOW() + INTERVAL '7 days'
                                ELSE banned_until
                            END
                        WHERE telegram_id = $1
                        """,
                        reported_user_id
                    )

    if result == "UPDATE 0":
        await callback.answer(
            "Жалоба уже рассмотрена или не найдена.",
            show_alert=True
        )
        return

    status_text = (
        "✅ Жалоба принята"
        if status == "accepted"
        else "❌ Жалоба отклонена"
    )

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(status_text)
    await callback.answer("Статус жалобы обновлён.")

# Запрос подтверждения завершения диалога
@dp.callback_query(lambda callback: callback.data.startswith("finish_dialog:"))
async def confirm_finish_dialog(callback: CallbackQuery):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow(
            """
            SELECT id
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
              AND is_active = TRUE
            """,
            dialog_id,
            user_id
        )

    if not dialog:
        await callback.answer(
            "Диалог уже завершён или недоступен.",
            show_alert=True
        )
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, завершить",
                    callback_data=f"confirm_finish:{dialog_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"open_dialog:{dialog_id}"
                )
            ]
        ]
    )

    await callback.answer()

    await callback.message.answer(
        "🔒 Ты действительно хочешь завершить этот диалог?\n\n"
        "После завершения вы оба сможете читать историю, "
        "но отправлять новые сообщения уже не получится.",
        reply_markup=keyboard
    )

@dp.callback_query(lambda callback: callback.data.startswith("block_user:"))
async def block_user_handler(callback: CallbackQuery):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow("""
            SELECT user1_id, user2_id
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
        """, dialog_id, user_id)

    if not dialog:
        await callback.answer("Диалог не найден.", show_alert=True)
        return

    blocked_id = (
        dialog["user2_id"]
        if dialog["user1_id"] == user_id
        else dialog["user1_id"]
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚫 Да, заблокировать",
                callback_data=f"confirm_block:{dialog_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Отмена",
                callback_data=f"open_dialog:{dialog_id}"
            )
        ]
    ])

    await callback.message.answer(
        "Заблокировать этого пользователя?\n\n"
        "Он не сможет отправлять тебе новые сообщения.",
        reply_markup=keyboard
    )

    await callback.answer()

@dp.callback_query(lambda callback: callback.data.startswith("confirm_block:"))
async def confirm_block_handler(callback: CallbackQuery):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow("""
            SELECT user1_id, user2_id
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
        """, dialog_id, user_id)

        if not dialog:
            await callback.answer("Диалог не найден.", show_alert=True)
            return

        blocked_id = (
            dialog["user2_id"]
            if dialog["user1_id"] == user_id
            else dialog["user1_id"]
        )

        await connection.execute("""
            INSERT INTO user_blocks (blocker_id, blocked_id)
            VALUES ($1, $2)
            ON CONFLICT (blocker_id, blocked_id) DO NOTHING
        """, user_id, blocked_id)

        await connection.execute("""
            UPDATE dialogs
            SET is_active = FALSE
            WHERE id = $1
        """, dialog_id)

    await callback.message.answer(
        "Пользователь заблокирован. Диалог завершён."
    )

    await callback.answer("Блокировка установлена.")

# Подтверждение завершения диалога
@dp.callback_query(lambda callback: callback.data.startswith("confirm_finish:"))
async def finish_dialog_handler(callback: CallbackQuery):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        result = await connection.execute(
            """
            UPDATE dialogs
            SET is_active = FALSE
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
              AND is_active = TRUE
            """,
            dialog_id,
            user_id
        )

    if result == "UPDATE 0":
        await callback.answer(
            "Диалог уже завершён или недоступен.",
            show_alert=True
        )
        return

    await callback.answer("Диалог завершён!")

    await callback.message.edit_text(
        f"🔒 Диалог №{dialog_id} завершён.\n\n"
        "История переписки сохранена. Новые сообщения отправлять нельзя."
    )

# Начало ответа в существующем диалоге
@dp.callback_query(lambda callback: callback.data.startswith("reply_dialog:"))
async def begin_dialog_reply(
    callback: CallbackQuery,
    state: FSMContext
):
    dialog_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow(
            """
            SELECT id
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
              AND is_active = TRUE
            """,
            dialog_id,
            user_id
        )

    if not dialog:
        await callback.answer(
            "Диалог недоступен или уже завершён.",
            show_alert=True
        )
        return

    await state.update_data(reply_dialog_id=dialog_id)
    await state.set_state(SendMessageState.waiting_for_reply)

    await callback.answer()

    await callback.message.answer(
        "✍️ Напиши текст ответа. Он будет отправлен собеседнику."
    )

# Получение и доставка ответа в диалоге
@dp.message(SendMessageState.waiting_for_reply)
async def receive_dialog_reply(
    message: Message,
    state: FSMContext
):
    if not message.text:
        await message.answer(
            "Пожалуйста, отправь текстовое сообщение."
        )
        return

    if violates_message_rules(message.text):
        await message.answer(MODERATION_NOTICE)
        return

    data = await state.get_data()
    dialog_id = data.get("reply_dialog_id")
    sender_id = message.from_user.id

    if not dialog_id:
        await state.clear()
        await message.answer(
            "Диалог не найден. Открой его заново.",
            reply_markup=main_menu
        )
        return

    async with db_pool.acquire() as connection:
        dialog = await connection.fetchrow(
            """
            SELECT user1_id, user2_id
            FROM dialogs
            WHERE id = $1
              AND (user1_id = $2 OR user2_id = $2)
              AND is_active = TRUE
            """,
            dialog_id,
            sender_id
        )

        if not dialog:
            await state.clear()
            await message.answer(
                "Диалог недоступен или уже завершён.",
                reply_markup=main_menu
            )
            return

        recipient_id = (
            dialog["user2_id"]
            if dialog["user1_id"] == sender_id
            else dialog["user1_id"]
        )

        is_blocked = await connection.fetchval("""
            SELECT EXISTS (
                SELECT 1
                FROM user_blocks
                WHERE blocker_id = $1
                  AND blocked_id = $2
            )
        """, recipient_id, sender_id)

        if is_blocked:
            await state.clear()
            await message.answer(
                "🚫 Собеседник ограничил возможность "
                "отправлять ему сообщения.",
                reply_markup=main_menu
            )
            return

        message_id = await connection.fetchval(
            """
            INSERT INTO messages (
                dialog_id,
                sender_id,
                recipient_id,
                text
            )
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            dialog_id,
            sender_id,
            recipient_id,
            message.text
        )

    try:
        await bot.send_message(
            chat_id=recipient_id,
            text=(
                "💬 Новое сообщение в Moodly!\n\n"
                f"{message.text}"
            )
        )

        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE messages
                SET is_delivered = TRUE
                WHERE id = $1
                """,
                message_id
            )

        await message.answer(
            "📨 Ответ успешно доставлен!"
        )

    except Exception:
        logging.exception("Ошибка доставки ответа")
        await message.answer(
            "⚠️ Ответ сохранён, но доставить его пока не удалось."
        )

    await state.clear()

# Выбор цвета профиля
@dp.callback_query(lambda callback: callback.data == "choose_profile_color")
async def choose_profile_color(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔵 Синий", callback_data="set_color_blue"),
            InlineKeyboardButton(text="🟣 Фиолетовый", callback_data="set_color_purple")
        ],
        [
            InlineKeyboardButton(text="🟢 Зелёный", callback_data="set_color_green"),
            InlineKeyboardButton(text="🔴 Красный", callback_data="set_color_red")
        ],
        [
            InlineKeyboardButton(text="🟡 Золотой", callback_data="set_color_gold"),
            InlineKeyboardButton(text="⚪ Стандартный", callback_data="set_color_default")
        ]
    ])

    await callback.message.edit_text(
        "🎨 Выбери цвет своего профиля:",
        reply_markup=keyboard
    )
    await callback.answer()

# Выбор стиля профиля
@dp.callback_query(lambda callback: callback.data == "choose_profile_style")
async def choose_profile_style(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🌑 Dark",
                callback_data="set_style_dark"
            )
        ],
        [
            InlineKeyboardButton(
                text="💎 Premium",
                callback_data="set_style_premium"
            )
        ],
        [
            InlineKeyboardButton(
                text="✨ Neon",
                callback_data="set_style_neon"
            )
        ]
    ])

    await callback.message.edit_text(
        "🎨 Выбери стиль своего профиля:",
        reply_markup=keyboard
    )
    await callback.answer()

@dp.callback_query(lambda callback: callback.data == "edit_profile_bio")
async def edit_profile_bio(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    await state.set_state(SendMessageState.waiting_for_bio)

    await callback.message.answer(
        "📝 Напиши свою персональную подпись.\n\n"
        "Максимум 80 символов."
    )
    await callback.answer()

@dp.callback_query(lambda callback: callback.data == "choose_badge_color")
async def choose_badge_color(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔵 Синий", callback_data="set_badge_blue")],
        [InlineKeyboardButton(text="🟣 Фиолетовый", callback_data="set_badge_purple")],
        [InlineKeyboardButton(text="🟢 Зелёный", callback_data="set_badge_green")],
        [InlineKeyboardButton(text="🔴 Красный", callback_data="set_badge_red")],
        [InlineKeyboardButton(text="🟡 Золотой", callback_data="set_badge_gold")],
        [InlineKeyboardButton(text="⚪ Стандартный", callback_data="set_badge_default")]
    ])

    await callback.message.answer(
        "🏅 Выбери цвет значка:",
        reply_markup=keyboard
    )
    await callback.answer()

@dp.callback_query(lambda callback: callback.data.startswith("set_badge_"))
async def set_badge_color(callback: CallbackQuery):
    color = callback.data.replace("set_badge_", "")

    allowed_colors = [
        "blue", "purple", "green",
        "red", "gold", "default"
    ]

    if color not in allowed_colors:
        await callback.answer("Неизвестный цвет!", show_alert=True)
        return

    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    async with db_pool.acquire() as connection:

        await connection.execute("""
            UPDATE users
            SET badge_color = $1
            WHERE telegram_id = $2
        """, color, callback.from_user.id)

    await callback.answer("Цвет значка сохранён! 🏅")
    await callback.message.edit_text(
        f"✅ Цвет значка изменён: {color.title()}"
    )

@dp.message(SendMessageState.waiting_for_bio)
async def save_profile_bio(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await state.clear()
        await message.answer("Эта настройка недоступна.")
        return

    if not message.text:
        await message.answer("Отправь текстовую подпись.")
        return

    bio = message.text.strip()

    if len(bio) > 80:
        await message.answer(
            "❌ Подпись слишком длинная. Максимум 80 символов."
        )
        return

    async with db_pool.acquire() as connection:
        await connection.execute("""
            UPDATE users
            SET profile_bio = $1
            WHERE telegram_id = $2
        """, bio, message.from_user.id)

    await state.clear()

    await message.answer(
        "✅ Персональная подпись успешно сохранена!"
    )

# Сохранение стиля профиля
@dp.callback_query(lambda callback: callback.data.startswith("set_style_"))
async def set_profile_style(callback: CallbackQuery):
    style = callback.data.replace("set_style_", "")

    allowed_styles = ["dark", "premium", "neon"]

    if style not in allowed_styles:
        await callback.answer("Неизвестный стиль!", show_alert=True)
        return

    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    async with db_pool.acquire() as connection:

        await connection.execute("""
            UPDATE users
            SET profile_style = $1
            WHERE telegram_id = $2
        """, style, callback.from_user.id)

    await callback.answer("Стиль профиля сохранён! ✨")
    await callback.message.edit_text(
        f"✅ Стиль профиля изменён!\n\nВыбранный стиль: {style.title()}"
    )

# Сохранение цвета профиля
@dp.callback_query(lambda callback: callback.data.startswith("set_color_"))
async def set_profile_color(callback: CallbackQuery):
    color = callback.data.replace("set_color_", "")

    allowed_colors = [
        "blue",
        "purple",
        "green",
        "red",
        "gold",
        "default"
    ]

    if color not in allowed_colors:
        await callback.answer("Неизвестный цвет!", show_alert=True)
        return

    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта настройка недоступна.", show_alert=True)
        return

    async with db_pool.acquire() as connection:

        await connection.execute("""
            UPDATE users
            SET profile_color = $1
            WHERE telegram_id = $2
        """, color, callback.from_user.id)

    await callback.answer("Цвет профиля сохранён! 🎨")
    await callback.message.edit_text(
        f"✅ Цвет профиля изменён!\n\nВыбранный цвет: {color}"
    )

# Настройки
@dp.message(lambda message: message.text == "⚙️ Настройки")
async def settings_handler(message: Message):
    premium_rows = [
        [
            InlineKeyboardButton(
                text="📝 Персональная подпись",
                callback_data="edit_profile_bio"
            )
        ],
        [
            InlineKeyboardButton(
                text="🏅 Цвет значка",
                callback_data="choose_badge_color"
            )
        ],
        [
            InlineKeyboardButton(
                text="✨ Стиль профиля",
                callback_data="choose_profile_style"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎨 Цвет профиля",
                callback_data="choose_profile_color"
            )
        ],
    ] if message.from_user.id == ADMIN_ID else []
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        *premium_rows,
        [
            InlineKeyboardButton(
                text="🚫 Заблокированные пользователи",
                callback_data="show_blocked_users"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Главное меню",
                callback_data="back_to_main_menu"
            )
        ]
    ])

    await message.answer(
        "⚙️ Настройки Moodly",
        reply_markup=keyboard
    )

@dp.callback_query(lambda callback: callback.data == "back_to_main_menu")
async def back_to_main_menu_handler(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "🏠 Главное меню",
        reply_markup=main_menu
    )

    await callback.answer()

@dp.callback_query(lambda callback: callback.data == "show_blocked_users")
async def show_blocked_users_handler(callback: CallbackQuery):
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        blocked_users = await connection.fetch("""
            SELECT blocked_id
            FROM user_blocks
            WHERE blocker_id = $1
            ORDER BY created_at DESC
        """, user_id)

    if not blocked_users:
        await callback.message.answer(
            "🚫 У тебя пока нет заблокированных пользователей."
        )
        await callback.answer()
        return

    buttons = []

    for blocked_user in blocked_users:
        buttons.append([
            InlineKeyboardButton(
                text="🔓 Разблокировать пользователя",
                callback_data=f"unblock_user:{blocked_user['blocked_id']}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="⬅️ Назад к настройкам",
            callback_data="back_to_settings"
        )
    ])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)

    await callback.message.answer(
        f"🚫 Заблокированные пользователи: {len(blocked_users)}",
        reply_markup=keyboard
    )

    await callback.answer()


@dp.callback_query(lambda callback: callback.data == "back_to_settings")
async def back_to_settings_handler(callback: CallbackQuery):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚫 Заблокированные пользователи",
                callback_data="show_blocked_users"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Главное меню",
                callback_data="back_to_main_menu"
            )
        ]
    ])

    await callback.message.answer(
        "⚙️ Настройки Moodly",
        reply_markup=keyboard
    )

    await callback.answer()

@dp.callback_query(lambda callback: callback.data.startswith("unblock_user:"))
async def unblock_user_handler(callback: CallbackQuery):
    blocked_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        block_exists = await connection.fetchval("""
            SELECT EXISTS (
                SELECT 1
                FROM user_blocks
                WHERE blocker_id = $1
                  AND blocked_id = $2
            )
        """, user_id, blocked_id)

    if not block_exists:
        await callback.answer(
            "Этот пользователь уже разблокирован.",
            show_alert=True
        )
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Да, разблокировать",
                callback_data=f"confirm_unblock:{blocked_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Отмена",
                callback_data="show_blocked_users"
            )
        ]
    ])

    await callback.message.answer(
        "🔓 Ты действительно хочешь разблокировать пользователя?",
        reply_markup=keyboard
    )

    await callback.answer()

@dp.callback_query(lambda callback: callback.data.startswith("confirm_unblock:"))
async def confirm_unblock_handler(callback: CallbackQuery):
    blocked_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id

    async with db_pool.acquire() as connection:
        result = await connection.execute("""
            DELETE FROM user_blocks
            WHERE blocker_id = $1
              AND blocked_id = $2
        """, user_id, blocked_id)

    if result == "DELETE 0":
        await callback.answer(
            "Этот пользователь уже разблокирован.",
            show_alert=True
        )
        return

    await callback.message.edit_text(
        "🔓 Пользователь успешно разблокирован!"
    )

    await callback.answer("Блокировка снята.")

# Профиль
@dp.message(lambda message: message.text == "👤 Мой профиль")
async def profile_handler(message: Message):
    user = message.from_user

    async with db_pool.acquire() as connection:
        profile = await connection.fetchrow(
            """
            SELECT username, registered_at, ref_code, warnings, banned_until, profile_style, profile_bio, badge_color
            FROM users
            WHERE telegram_id = $1
            """,
            user.id
        )
        stats = await connection.fetchrow("""
            SELECT
                (
                    SELECT COUNT(*)
                    FROM messages
                    WHERE recipient_id = $1
                ) AS received_messages,

                (
                    SELECT COUNT(*)
                    FROM dialogs
                    WHERE (user1_id = $1 OR user2_id = $1)
                      AND is_active = TRUE
                ) AS active_dialogs,

                (
                    SELECT COUNT(*)
                    FROM user_blocks
                    WHERE blocker_id = $1
                ) AS blocked_users,
                (
                    SELECT COUNT(*)
                    FROM users
                    WHERE referred_by = $1
                      AND referral_counted = TRUE
                ) AS referrals
        """, user.id)

    if not profile:
        await message.answer(
            "Профиль не найден. Напиши /start."
        )
        return

    username = (
        f"@{profile['username']}"
        if profile["username"]
        else "Не установлен"
    )

    registered_at = (
        profile["registered_at"].strftime("%d.%m.%Y")
        if profile["registered_at"]
        else "Неизвестно"
    )

    banned_until = profile["banned_until"]

    if banned_until and banned_until > datetime.now(banned_until.tzinfo):
        account_status = (
            f"🔴 Заблокирован до: "
            f"{banned_until.strftime('%d.%m.%Y %H:%M')}"
        )
    else:
        account_status = "🟢 Статус: Активен"

    referral_count = stats["referrals"]

    owner_premium = user.id == ADMIN_ID
    badge_color = profile["badge_color"] if owner_premium else None

    badge_icons = {
        "blue": "🔵",
        "purple": "🟣",
        "green": "🟢",
        "red": "🔴",
        "gold": "🟡",
        "default": "⚪"
    }

    badge_icon = badge_icons.get(badge_color, "⚪")
    profile_style = profile["profile_style"] if owner_premium else "dark"

    style_designs = {
        "dark": {
            "header": "🌑 Moodly",
            "separator": "━━━━━━━━━━━━━━",
            "badge": "▪️"
        },
        "premium": {
            "header": "💎 Moodly PREMIUM",
            "separator": "══════════════",
            "badge": "◆"
        },
        "neon": {
            "header": "✨ A N O N",
            "separator": "✦ ━━━━━━━━━ ✦",
            "badge": "⚡"
        }
    }

    design = style_designs.get(
        profile_style,
        style_designs["dark"]
    )

    premium_status = (
        f"{design['badge']} {badge_icon} Статус аккаунта: Premium\n"
        if owner_premium else ""
    )

    share_keyboard = None
    profile_link_text = "Персональная ссылка пока недоступна. Попробуй открыть /start."
    if bot_username and profile["ref_code"]:
        profile_link = f"https://t.me/{bot_username}?start={profile['ref_code']}"
        share_query = urlencode({
            "url": profile_link,
            "text": "Напиши мне анонимно в Moodly",
        })
        share_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="↗️ Поделиться ссылкой",
                url=f"https://t.me/share/url?{share_query}",
            )
        ]])
        profile_link_text = f"🔗 Твоя персональная ссылка:\n{profile_link}"

    profile_bio = profile["profile_bio"] if owner_premium else None

    bio_display = (
        f"📝 {profile_bio}\n"
        if profile_bio
        else ""
    )

    await message.answer(
        f"{design['header']}\n"
        f"{design['separator']}\n"
        f"{bio_display}\n"
        f"📅 Дата регистрации: {registered_at}\n"
        f"{account_status}\n"
        f"{premium_status}"
        f"{design['separator']}\n\n"
        f"⚠️ Предупреждения: {profile['warnings']}\n\n"
        "📊 Статистика:\n"
        f"📩 Получено сообщений: {stats['received_messages']}\n"
        f"💬 Активных диалогов: {stats['active_dialogs']}\n"
        f"🚫 Заблокировано пользователей: {stats['blocked_users']}\n\n"
        f"👥 Засчитано рефералов: {referral_count}\n\n"
        f"{profile_link_text}",
        reply_markup=share_keyboard
    )


# Кошелёк
WALLET_PAGE_SIZE = 10


@dp.message(lambda message: message.text == "👛 Мой кошелёк")
async def wallet_handler(message: Message):
    text, keyboard = await wallet_page(message.from_user.id, 0)
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(
    lambda callback: (callback.data or "").startswith("wallet_page:")
)
async def wallet_page_handler(callback: CallbackQuery):
    page_number = callback.data.removeprefix("wallet_page:")
    if not page_number.isascii() or not page_number.isdecimal() or len(page_number) > 8:
        await callback.answer("Страница недоступна.", show_alert=True)
        return

    text, keyboard = await wallet_page(callback.from_user.id, int(page_number))
    await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer()


POSTCARD_LINK_PAGE_SIZE = 10


@dp.callback_query(F.data == "wallet_postcard_links", F.message.chat.type == "private")
async def wallet_postcard_links(callback: CallbackQuery, *, refresh: bool = False, page: int = 0):
    if not bot_username:
        await callback.answer("Бот ещё запускается. Попробуй позже.", show_alert=True)
        return

    owner_id = callback.from_user.id
    async with db_pool.acquire() as connection:
        cards = await connection.fetch(
            """
            SELECT card.token, card.preview, card.enabled, cardinality(card.photos) AS pages
            FROM postcard_shares AS card
            JOIN wallet_transactions AS debit
              ON debit.telegram_id = card.owner_id
             AND debit.payment_id = 'postcard_share:' || card.preview
             AND debit.item_type = 'postcard' AND debit.operation = 'spend'
            WHERE card.owner_id = $1
            ORDER BY debit.created_at DESC, debit.id DESC
            LIMIT $2 OFFSET $3
            """,
            owner_id,
            POSTCARD_LINK_PAGE_SIZE + 1,
            page * POSTCARD_LINK_PAGE_SIZE,
        )

    if not cards:
        message = "Эта страница недоступна." if page else "У тебя пока нет оплаченных ссылок на открытки."
        await callback.answer(message, show_alert=True)
        return

    await callback.answer()
    lines = [f"💌 Оплаченные ссылки на открытки · страница {page + 1}"]
    buttons = []
    for index, card in enumerate(cards[:POSTCARD_LINK_PAGE_SIZE], start=page * POSTCARD_LINK_PAGE_SIZE + 1):
        link = f"https://t.me/{bot_username}?start=card_{card['token']}"
        status = "Открыта" if card["enabled"] else "Закрыта"
        lines.append(f"{index}. {status} · страниц: {card['pages']}\n{link}")
        if card["enabled"]:
            buttons.append([
                InlineKeyboardButton(
                    text=f"↗️ Поделиться №{index}", callback_data=f"postcard_resend:{card['preview']}",
                ),
                InlineKeyboardButton(
                    text=f"Закрыть №{index}", callback_data=f"postcard_close:{card['preview']}:{page}",
                ),
            ])
        else:
            buttons.append([InlineKeyboardButton(
                text=f"Открыть ссылку №{index}", callback_data=f"postcard_reopen:{card['preview']}:{page}",
            )])
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton(
            text="← Новее", callback_data=f"wallet_postcard_links:{page - 1}",
        ))
    if len(cards) > POSTCARD_LINK_PAGE_SIZE:
        navigation.append(InlineKeyboardButton(
            text="Старее →", callback_data=f"wallet_postcard_links:{page + 1}",
        ))
    if navigation:
        buttons.append(navigation)
    respond = callback.message.edit_text if refresh else callback.message.answer
    await respond(
        "\n\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@dp.callback_query(
    F.data.regexp(r"^wallet_postcard_links:\d{1,7}$"),
    F.message.chat.type == "private",
)
async def change_postcard_links_page(callback: CallbackQuery):
    page = int(callback.data.rsplit(":", 1)[1])
    await wallet_postcard_links(callback, refresh=True, page=page)


@dp.callback_query(
    F.data.startswith(("postcard_close:", "postcard_reopen:")),
    F.message.chat.type == "private",
)
async def set_postcard_link_access(callback: CallbackQuery):
    action, _, target = callback.data.partition(":")
    preview, _, page_number = target.partition(":")
    if page_number and not (page_number.isascii() and page_number.isdecimal() and len(page_number) <= 7):
        await callback.answer("Эта страница недоступна.", show_alert=True)
        return
    page = int(page_number) if page_number else 0
    enabled = action == "postcard_reopen"
    async with db_pool.acquire() as connection:
        updated = await connection.fetchval(
            """
            UPDATE postcard_shares SET enabled = $3
            WHERE owner_id = $1 AND preview = $2 AND enabled IS DISTINCT FROM $3
            RETURNING enabled
            """,
            callback.from_user.id,
            preview,
            enabled,
        )
    if updated is None:
        await callback.answer("Настройка уже применена или ссылка недоступна.", show_alert=True)
        return

    await wallet_postcard_links(callback, refresh=True, page=page)


async def wallet_page(user_id: int, page: int):
    async with db_pool.acquire() as connection:
        wallet = await connection.fetchrow(
            """
            SELECT alias_messages_balance, postcards_balance
            FROM users
            WHERE telegram_id = $1
            """,
            user_id
        )
        if not wallet:
            return "Кошелёк не найден. Напиши /start.", None

        transactions = await connection.fetch(
            """
            SELECT item_type, amount, operation, description, created_at
            FROM (
                SELECT item_type::text, amount, operation::text, description, created_at,
                       id AS transaction_id
                FROM wallet_transactions
                WHERE telegram_id = $1
                UNION ALL
                SELECT item_type, amount, 'admin_grant', NULL, created_at, NULL
                FROM owner_wallet_grants
                WHERE telegram_id = $1
            ) AS history
            ORDER BY created_at DESC, transaction_id DESC NULLS LAST, item_type
            LIMIT $2 OFFSET $3
            """,
            user_id,
            WALLET_PAGE_SIZE + 1,
            page * WALLET_PAGE_SIZE,
        )

    text = (
        "👛 МОЙ КОШЕЛЁК\n"
        "━━━━━━━━━━━━━━\n\n"
        f"🎭 Сообщений с псевдонимом: {wallet['alias_messages_balance']}\n"
        f"💌 Открыток: {wallet['postcards_balance']}\n"
    )

    if transactions:
        text += f"\n📜 ИСТОРИЯ ОПЕРАЦИЙ · {page + 1}\n━━━━━━━━━━━━━━\n"

        operation_names = {
            "purchase": "Покупка",
            "admin_grant": "Начисление владельцу",
            "referral_reward": "Реферальная награда",
            "spend": "Использование",
            "refund": "Возврат"
        }

        item_names = {
            "alias_message": "Сообщение с псевдонимом",
            "postcard": "Открытка"
        }

        for transaction in transactions[:WALLET_PAGE_SIZE]:
            sign = "-" if transaction["operation"] == "spend" else "+"
            operation = operation_names.get(
                transaction["operation"],
                transaction["operation"]
            )
            item = item_names.get(
                transaction["item_type"],
                transaction["item_type"]
            )

            date = transaction["created_at"].strftime("%d.%m.%Y")
            price_label = ""
            description = transaction["description"] or ""
            if transaction["operation"] == "purchase" and description.endswith(" Stars"):
                for product in STAR_PRODUCTS.values():
                    prefix = product["purchase_description"]
                    if transaction["item_type"] == product["item_type"] and description.startswith(prefix):
                        stars = description.removeprefix(prefix).removesuffix(" Stars")
                        if stars.isascii() and stars.isdecimal():
                            price_label = f" · {stars} ⭐"
                        break

            text += (
                f"\n{sign}{transaction['amount']} — {item}\n"
                f"{operation}{price_label} · {date}\n"
            )

    elif page == 0:
        text += "\n📜 История операций пока пуста.\n"
    else:
        text += "\n📜 На этой странице больше нет операций.\n"

    text += (
        "\nБаланс пополняется покупками "
        "и реферальными наградами."
    )

    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(
            text="← Новее", callback_data=f"wallet_page:{page - 1}"
        ))
    if len(transactions) > WALLET_PAGE_SIZE:
        buttons.append(InlineKeyboardButton(
            text="Старее →", callback_data=f"wallet_page:{page + 1}"
        ))

    package_buttons = [
        [InlineKeyboardButton(
            text=f"{product['title']} · {quantity} шт. за {price} ⭐",
            callback_data=f"buy_{key}:{quantity}",
        )]
        for key, product in STAR_PRODUCTS.items()
        for quantity, price in product["prices"].items()
    ]
    package_buttons.append([InlineKeyboardButton(
        text="💌 Мои ссылки на открытки", callback_data="wallet_postcard_links",
    )])
    if buttons:
        package_buttons.append(buttons)
    keyboard = InlineKeyboardMarkup(inline_keyboard=package_buttons)
    return text, keyboard


# Запуск webhook
async def on_startup(bot: Bot):
    render_url = os.getenv("RENDER_EXTERNAL_URL")

    if not render_url:
        raise ValueError("Не найден RENDER_EXTERNAL_URL")

    global bot_username

    bot_info = await bot.get_me()
    bot_username = bot_info.username

    await bot.set_webhook(
        url=f"{render_url}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
    )

    logging.info("Moodly webhook установлен")


async def on_shutdown(bot: Bot):
    await bot.delete_webhook()
    await bot.session.close()


# Основной запуск
async def main():
    logging.basicConfig(level=logging.INFO)

    global db_pool

    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise ValueError("Не найден DATABASE_URL")

    db_pool = await asyncpg.create_pool(
        database_url,
        min_size=1,
        max_size=5
    )

    async with db_pool.acquire() as connection:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT UNIQUE NOT NULL,
                username TEXT,
                registered_at TIMESTAMPTZ DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE,
                ref_code TEXT UNIQUE
            )
        """)

        await connection.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS ref_code TEXT UNIQUE
        """)

        await connection.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS alias_messages_balance INTEGER NOT NULL DEFAULT 0
        """)

        await connection.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS postcards_balance INTEGER NOT NULL DEFAULT 0
        """)

        await connection.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS alias_referral_rewarded BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS alias_referral_pending BOOLEAN NOT NULL DEFAULT FALSE
        """)

        await connection.execute("""
            CREATE TABLE IF NOT EXISTS owner_wallet_grants (
                telegram_id BIGINT NOT NULL,
                item_type TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, item_type)
            )
        """)

        await connection.execute("""
            CREATE TABLE IF NOT EXISTS postcard_shares (
                owner_id BIGINT NOT NULL,
                preview TEXT NOT NULL,
                token TEXT UNIQUE NOT NULL,
                photos TEXT[] NOT NULL,
                PRIMARY KEY (owner_id, preview)
            )
        """)
        await connection.execute("""
            ALTER TABLE postcard_shares
            ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE,
            ADD COLUMN IF NOT EXISTS surface_color TEXT NOT NULL DEFAULT '#efc9e1',
            ADD COLUMN IF NOT EXISTS recipient_id BIGINT
        """)

    logging.info("Таблица пользователей готова")
    async with db_pool.acquire() as connection:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id BIGSERIAL PRIMARY KEY,
                sender_id BIGINT NOT NULL,
                recipient_id BIGINT NOT NULL,
                text TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                is_delivered BOOLEAN DEFAULT FALSE
            )
        """)

    logging.info("Таблица сообщений готова")

    async with db_pool.acquire() as connection:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS dialogs (
                id BIGSERIAL PRIMARY KEY,
                user1_id BIGINT NOT NULL,
                user2_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE,
                UNIQUE (user1_id, user2_id)
            )
        """)

    logging.info("Таблица диалогов готова")

    async with db_pool.acquire() as connection:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS user_blocks (
                id BIGSERIAL PRIMARY KEY,
                blocker_id BIGINT NOT NULL,
                blocked_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (blocker_id, blocked_id),
                CHECK (blocker_id != blocked_id)
            )
        """)

    logging.info("Таблица блокировок готова")

    async with db_pool.acquire() as connection:
        await connection.execute("""
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS dialog_id BIGINT
            REFERENCES dialogs(id),
            ADD COLUMN IF NOT EXISTS sender_alias TEXT
        """)

    app = web.Application(client_max_size=3 * 1024 * 1024)
    app.cleanup_ctx.append(alias_referral_retry_context)

    async def health_check(request):
        return web.Response(text="Moodly is running")

    app.router.add_get("/", health_check)
    app.router.add_get("/postcards", postcard_editor)
    app.router.add_get("/postcards/share", postcard_share_page)
    app.router.add_get("/postcards/view", shared_postcard_viewer)
    app.router.add_get("/postcards/content", shared_postcard_content)
    app.router.add_post("/postcards", submit_postcard)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
        handle_in_background=False,
    )

    webhook_handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    port = int(os.getenv("PORT", "10000"))

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(
        runner,
        host="0.0.0.0",
        port=port,
    )

    webhook_task = None

    try:
        await site.start()
        logging.info("Moodly запущен на порту %s", port)

        async def install_webhook():
            try:
                await on_startup(bot)
            except Exception:
                logging.exception("Ошибка установки webhook")

        webhook_task = asyncio.create_task(install_webhook())

        await asyncio.Event().wait()

    finally:
        if webhook_task and not webhook_task.done():
            webhook_task.cancel()
            try:
                await webhook_task
            except asyncio.CancelledError:
                pass

        await runner.cleanup()
        if db_pool:
            await db_pool.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
