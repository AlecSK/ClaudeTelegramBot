import asyncio
import base64
import logging
import os
import sys
from functools import wraps

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

from dotenv import load_dotenv
from openai import (
    OpenAI,
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)
from telegram import BotCommand, BotCommandScopeAllPrivateChats, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "").strip() or None
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "llama-3.3-70b-versatile")

# Системный промпт. Подставляется в начало каждого запроса к модели.
# Можно переопределить через переменную окружения SYSTEM_PROMPT; пустое значение — отключить.
_DEFAULT_SYSTEM_PROMPT = (
    "Ты — полезный ассистент в Telegram. Отвечай на русском языке, если пользователь "
    "пишет по-русски. У тебя нет доступа к интернету и реальным данным (погода, курсы валют, "
    "новости, расписания) — честно говори об этом и не выдумывай факты. Будь кратким и по делу."
)
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", _DEFAULT_SYSTEM_PROMPT).strip()

ALLOWED_USERS: set[int] = set()
_raw = os.getenv("ALLOWED_USERS", "").strip()
if _raw:
    for _uid in _raw.split(","):
        _uid = _uid.strip()
        if _uid.isdigit():
            ALLOWED_USERS.add(int(_uid))

# Все доступные модели. Оба провайдера используют OpenAI-совместимый API.
MODELS: dict[str, dict] = {
    "llama-3.3-70b-versatile": {
        "provider": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "vision": False,
        "description": "Мощная и быстрая, баланс качества и скорости. Только текст.",
    },
    "llama-3.1-8b-instant": {
        "provider": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "vision": False,
        "description": "Лёгкая и очень быстрая. Простые задачи, только текст.",
    },
    "openai/gpt-oss-20b": {
        "provider": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "vision": False,
        "description": "OpenAI GPT-OSS 20B. Компактная, хороша для диалогов. Только текст.",
    },
    "gemini-2.0-flash": {
        "provider": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_env": "GEMINI_API_KEY",
        "vision": True,
        "description": "Быстрая мультимодальная модель. Текст + изображения.",
    },
    "gemini-2.5-flash": {
        "provider": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_env": "GEMINI_API_KEY",
        "vision": True,
        "description": "Улучшенная Flash с расширенным мышлением. Текст + изображения.",
    },
    "gemini-2.5-pro": {
        "provider": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_env": "GEMINI_API_KEY",
        "vision": True,
        "description": "Самая умная модель Gemini. Сложные задачи. Текст + изображения.",
    },
}

# per-chat state
histories: dict[int, list[dict]] = {}
current_model: dict[int, str] = {}
chat_locks: dict[int, asyncio.Lock] = {}

TELEGRAM_MAX_LENGTH = 4096


def get_model(chat_id: int) -> str:
    return current_model.get(chat_id, DEFAULT_MODEL)


def _error_code(exc: Exception) -> str | None:
    """Достаёт error.code из тела ответа провайдера, если SDK не выставил атрибут."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("code")
    return None


def call_llm(model: str, messages: list[dict]) -> str:
    cfg = MODELS[model]
    api_key = os.getenv(cfg["key_env"], "")
    if not api_key:
        return f"Ошибка: переменная окружения {cfg['key_env']} не задана."
    client = OpenAI(api_key=api_key, base_url=cfg["base_url"])
    if SYSTEM_PROMPT:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *messages]
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            timeout=60,
        )
        return resp.choices[0].message.content or "Пустой ответ от модели."
    except (NotFoundError, BadRequestError) as exc:
        # 404 — модели нет; 400 model_decommissioned — выведена из эксплуатации.
        code = getattr(exc, "code", None) or _error_code(exc)
        logger.warning("Модель недоступна model=%s code=%s", model, code)
        if code == "model_decommissioned":
            return (
                f"Модель «{model}» выведена из эксплуатации провайдером и больше не работает.\n"
                "Выбери другую: /model"
            )
        if isinstance(exc, NotFoundError):
            return (
                f"Модель «{model}» недоступна (не найдена у провайдера).\n"
                "Выбери другую: /model"
            )
        return f"Запрос отклонён провайдером ({code or 'bad_request'}). Попробуй /new или другую модель: /model"
    except RateLimitError:
        logger.warning("Лимит запросов исчерпан model=%s", model)
        return (
            f"Лимит запросов к «{model}» исчерпан (rate limit / квота).\n"
            "Подожди немного или выбери другую модель: /model"
        )
    except (AuthenticationError, PermissionDeniedError):
        logger.error("Ошибка авторизации model=%s key_env=%s", model, cfg["key_env"])
        return f"Ошибка авторизации у провайдера: проверь {cfg['key_env']}."
    except APITimeoutError:
        logger.warning("Таймаут запроса model=%s", model)
        return "Провайдер не ответил вовремя (таймаут). Попробуй ещё раз."
    except APIConnectionError:
        logger.warning("Нет связи с провайдером model=%s", model)
        return "Не удалось связаться с провайдером. Проверь сеть и попробуй ещё раз."
    except Exception as exc:
        logger.exception("Ошибка вызова LLM model=%s", model)
        return f"Ошибка: {exc}"


def require_allowed(handler):
    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user:
            return
        if ALLOWED_USERS and user.id not in ALLOWED_USERS:
            logger.warning("Unauthorized user_id=%d username=%s", user.id, user.username)
            if update.message:
                await update.message.reply_text(
                    f"Access denied.\nYour user_id: {user.id}\n"
                    "Add it to ALLOWED_USERS in .env and restart the bot."
                )
            return
        return await handler(update, context)
    return wrapper


async def typing_loop(chat_id: int, context: ContextTypes.DEFAULT_TYPE, stop_event: asyncio.Event):
    while not stop_event.is_set():
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        await asyncio.sleep(4)


def model_keyboard(current: str) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for model_id, cfg in MODELS.items():
        vision_mark = " 👁" if cfg.get("vision") else ""
        selected_mark = "✓ " if model_id == current else ""
        label = f"{selected_mark}{model_id}{vision_mark}"
        row.append(InlineKeyboardButton(label, callback_data=f"model:{model_id}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    return InlineKeyboardMarkup(buttons)


@require_allowed
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    model = get_model(chat_id)
    await update.message.reply_text(
        f"Привет! Я бот с доступом к LLM.\n\n"
        f"Текущая модель: {model}\n\n"
        "Просто напиши вопрос — отвечу.\n"
        "Бот помнит историю разговора в рамках одного чата.\n\n"
        "Команды:\n"
        "  /status — статус бота и текущей модели\n"
        "  /new — сбросить историю диалога\n"
        "  /model — выбрать модель"
    )


@require_allowed
async def cmd_status(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    model = get_model(chat_id)
    provider = MODELS[model]["provider"]
    history_len = len(histories.get(chat_id, []))
    groq_ok = "✓" if os.getenv("GROQ_API_KEY") else "✗"
    gemini_ok = "✓" if os.getenv("GEMINI_API_KEY") else "✗"
    await update.message.reply_text(
        f"<b>Статус бота</b>\n\n"
        f"Модель: <code>{model}</code> ({provider})\n"
        f"Сообщений в истории: {history_len}\n\n"
        f"API ключи:\n"
        f"  Groq: {groq_ok}\n"
        f"  Gemini: {gemini_ok}",
        parse_mode="HTML",
    )


@require_allowed
async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    histories.pop(chat_id, None)
    await update.message.reply_text("История сброшена. Начинаем новый диалог.")


@require_allowed
async def cmd_model(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    current = get_model(chat_id)

    lines = ["<b>Выбор модели</b>", f"Текущая: <code>{current}</code>", ""]
    for model_id, cfg in MODELS.items():
        vision_mark = " 👁" if cfg.get("vision") else ""
        lines.append(f"<b>{model_id}</b>{vision_mark}")
        lines.append(f"  {cfg['provider']} · {cfg['description']}")
        lines.append("")
    lines.append("👁 — поддержка изображений")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=model_keyboard(current),
    )


@require_allowed
async def callback_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = update.effective_chat.id
    model_id = query.data.split(":", 1)[1]

    if model_id not in MODELS:
        await query.edit_message_text("Неизвестная модель.")
        return

    current_model[chat_id] = model_id
    provider = MODELS[model_id]["provider"]
    logger.info("chat_id=%d switched to model=%s", chat_id, model_id)

    await query.edit_message_text(
        f"Модель переключена: {model_id} ({provider}).\nИстория диалога сохранена.",
        reply_markup=model_keyboard(model_id),
    )


@require_allowed
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    chat_id = update.effective_chat.id
    prompt = update.message.text.strip()
    if not prompt:
        return

    if chat_id not in chat_locks:
        chat_locks[chat_id] = asyncio.Lock()
    lock = chat_locks[chat_id]

    if lock.locked():
        await update.message.reply_text("⏳ Ещё обрабатываю предыдущий запрос, подожди...")
        return

    async with lock:
        model = get_model(chat_id)

        if chat_id not in histories:
            histories[chat_id] = []
        histories[chat_id].append({"role": "user", "content": prompt})

        logger.info("chat_id=%d model=%s prompt=%r", chat_id, model, prompt[:80])

        waiting_msg = await update.message.reply_text("⏳")
        stop_event = asyncio.Event()
        typing_task = asyncio.create_task(typing_loop(chat_id, context, stop_event))

        loop = asyncio.get_running_loop()
        try:
            response = await loop.run_in_executor(None, call_llm, model, list(histories[chat_id]))
        finally:
            stop_event.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

        histories[chat_id].append({"role": "assistant", "content": response})

        chunks = [response[i:i + TELEGRAM_MAX_LENGTH] for i in range(0, len(response), TELEGRAM_MAX_LENGTH)]
        await waiting_msg.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)

        logger.info("chat_id=%d response_len=%d", chat_id, len(response))


@require_allowed
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return
    chat_id = update.effective_chat.id
    model = get_model(chat_id)

    if not MODELS[model].get("vision"):
        await update.message.reply_text(
            f"Модель <code>{model}</code> не поддерживает изображения.\n"
            "Переключись на Gemini: /model",
            parse_mode="HTML",
        )
        return

    if chat_id not in chat_locks:
        chat_locks[chat_id] = asyncio.Lock()
    lock = chat_locks[chat_id]

    if lock.locked():
        await update.message.reply_text("⏳ Ещё обрабатываю предыдущий запрос, подожди...")
        return

    async with lock:
        caption = (update.message.caption or "").strip() or "Опиши это изображение"

        tg_file = await context.bot.get_file(update.message.photo[-1].file_id)
        photo_bytes = await tg_file.download_as_bytearray()
        b64 = base64.b64encode(photo_bytes).decode()

        vision_message = {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": caption},
            ],
        }
        messages = list(histories.get(chat_id, [])) + [vision_message]

        logger.info("chat_id=%d model=%s photo caption=%r", chat_id, model, caption)

        waiting_msg = await update.message.reply_text("⏳")
        stop_event = asyncio.Event()
        typing_task = asyncio.create_task(typing_loop(chat_id, context, stop_event))

        loop = asyncio.get_running_loop()
        try:
            response = await loop.run_in_executor(None, call_llm, model, messages)
        finally:
            stop_event.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

        chunks = [response[i:i + TELEGRAM_MAX_LENGTH] for i in range(0, len(response), TELEGRAM_MAX_LENGTH)]
        await waiting_msg.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)

        logger.info("chat_id=%d response_len=%d", chat_id, len(response))


async def post_init(application: Application) -> None:
    commands = [
        BotCommand("start", "Приветствие и список команд"),
        BotCommand("status", "Статус бота и текущей модели"),
        BotCommand("new", "Сбросить историю диалога"),
        BotCommand("model", "Выбрать модель"),
    ]
    await application.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())


async def error_handler(_update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, (TimedOut, NetworkError)):
        logger.warning("Сетевая ошибка (прокси): %s", context.error)
    else:
        logger.exception("Необработанная ошибка", exc_info=context.error)


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN не задан в .env")
    if not GROQ_API_KEY and not GEMINI_API_KEY:
        raise RuntimeError("Нужен хотя бы один API ключ: GROQ_API_KEY или GEMINI_API_KEY")

    logger.info("Whitelist: %s", sorted(ALLOWED_USERS))
    logger.info("Default model: %s", DEFAULT_MODEL)
    logger.info("Telegram proxy: %s", TELEGRAM_PROXY or "system default")

    request = HTTPXRequest(
        proxy=TELEGRAM_PROXY,
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
    )
    app = Application.builder().token(TELEGRAM_TOKEN).request(request).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CallbackQueryHandler(callback_model, pattern=r"^model:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_error_handler(error_handler)

    logger.info("Бот запущен (polling)")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
