# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Команды

```powershell
# Установка зависимостей
.\.venv\Scripts\pip install -r requirements.txt

# Запуск
.\.venv\Scripts\python.exe bot.py

# Проверка синтаксиса
.\.venv\Scripts\python.exe -m py_compile bot.py
```

Всегда использовать `.venv\Scripts\python.exe`, никогда системный Python (`C:\Python314\python.exe`).

VSCode F5 требует оба файла: `.vscode/launch.json` (`"python": "${workspaceFolder}/.venv/Scripts/python.exe"`) и `.vscode/settings.json` (`"python.defaultInterpreterPath": ...`) — одного файла недостаточно.

Если F5 запускает системный Python вместо `.venv` — выполнить `Ctrl+Shift+P` → **Python: Select Interpreter** → выбрать `.venv\Scripts\python.exe`. Нужно сделать один раз для workspace.

## Переменные окружения

Все переменные загружаются из `.env` через `python-dotenv`. **Сохранять `.env` в UTF-8 без BOM** — если файл с BOM, первая переменная (`TELEGRAM_TOKEN`) будет молча пропущена `load_dotenv()`.

| Переменная | Обязательная | Описание |
|---|---|---|
| `TELEGRAM_TOKEN` | да | Токен Telegram-бота |
| `ALLOWED_USERS` | нет | Белый список user ID через запятую. Пусто = разрешить всем. |
| `GROQ_API_KEY` | один из двух | API-ключ Groq |
| `GEMINI_API_KEY` | один из двух | API-ключ Google Gemini |
| `DEFAULT_MODEL` | нет | Модель по умолчанию (default: `llama-3.3-70b-versatile`) |
| `SYSTEM_PROMPT` | нет | Системный промпт, подставляется в начало каждого запроса к модели. По умолчанию задан в коде (русский язык, честность об отсутствии доступа к реальным данным). Пустая строка — отключить. |
| `TELEGRAM_PROXY` | нет | HTTP-прокси только для Telegram API (не для LLM). Оставить пустым при прямом подключении. |

Хотя бы один из `GROQ_API_KEY` / `GEMINI_API_KEY` должен быть задан, иначе бот не запустится.

## Архитектура

Однофайловый бот (`bot.py`). Без тестов, без пакетов — всё в одном модуле.

**Поток запросов:**
1. Telegram update → декоратор `require_allowed` проверяет белый список → handler
2. Текстовые сообщения → `handle_message` → добавляет в `histories[chat_id]` → `call_llm` (блокирующий, запускается в executor) → ответ
3. Фото → `handle_photo` → скачивает фото → кодирует в base64 → отправляет как одиночное vision-сообщение (не сохраняется в историю) → ответ

**Состояние (в памяти, теряется при перезапуске):**
- `histories: dict[int, list[dict]]` — история диалога на каждый чат
- `current_model: dict[int, str]` — выбранная модель на каждый чат
- `chat_locks: dict[int, asyncio.Lock]` — предотвращает параллельные запросы в одном чате

**LLM-провайдеры** — оба используют OpenAI-совместимый API (`openai.OpenAI` с кастомным `base_url`):
- **Groq** (`GROQ_API_KEY`) — llama-3.3-70b-versatile, llama-3.1-8b-instant, openai/gpt-oss-20b. Только текст.
- **Gemini** (`GEMINI_API_KEY`) — gemini-2.0-flash, gemini-2.5-flash, gemini-2.5-pro. Текст + изображения (`"vision": True`).

Добавить модель = одна запись в словарь `MODELS`. Vision-модели требуют `"vision": True` для приёма фото.

**Команды бота:**
- `/start` — приветствие и список команд
- `/status` — текущая модель, длина истории, наличие API-ключей
- `/new` — сбросить историю диалога в чате
- `/model` — выбор модели (inline-клавиатура)

**Обновление меню команд в Telegram:**
Меню команд регистрируется автоматически при старте через `post_init` → `set_my_commands`. BotFather трогать не нужно.

## Деплой

Бот запущен в Docker-контейнере на сервере **Dev06**.

| Параметр | Значение |
|---|---|
| Сервер | Dev06 · Azure West Europe |
| Хост | `dev-06.westeurope.cloudapp.azure.com` |
| SSH alias | `dev06` (см. `~/.ssh/config`) |
| Директория | `/home/alecadmin/ClaudeTelegramBot/` |
| Контейнер | `telegram-bot` |
| Restart policy | `unless-stopped` |

**Управление контейнером:**

```powershell
# Статус
ssh.exe dev06 "docker ps --filter name=telegram-bot"

# Логи
ssh.exe dev06 "docker logs telegram-bot --tail 50"

# Остановить
ssh.exe dev06 "docker stop telegram-bot"

# Запустить
ssh.exe dev06 "docker start telegram-bot"

# Передеплой после изменений bot.py
scp.exe bot.py dev06:/home/alecadmin/ClaudeTelegramBot/bot.py
ssh.exe dev06 "cd /home/alecadmin/ClaudeTelegramBot && docker compose up --build -d"
```
