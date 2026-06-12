# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```powershell
# Install dependencies
.\.venv\Scripts\pip install -r requirements.txt

# Run
.\.venv\Scripts\python.exe bot.py

# Syntax check
.\.venv\Scripts\python.exe -m py_compile bot.py
```

Always use `.venv\Scripts\python.exe`, never the system Python (`C:\Python314\python.exe`).

VSCode F5 requires both `.vscode/launch.json` (`"python": "${workspaceFolder}/.venv/Scripts/python.exe"`) and `.vscode/settings.json` (`"python.defaultInterpreterPath": ...`) — one file alone is not enough.

## Environment variables

All variables are loaded from `.env` via `python-dotenv`. **Save `.env` in UTF-8 without BOM** — if the file has a BOM, the first variable (`TELEGRAM_TOKEN`) will be silently skipped by `load_dotenv()`.

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_TOKEN` | yes | Telegram bot token |
| `ALLOWED_USERS` | no | Comma-separated Telegram user IDs whitelist. Empty = allow all. |
| `GROQ_API_KEY` | one of two | Groq API key |
| `GEMINI_API_KEY` | one of two | Google Gemini API key |
| `DEFAULT_MODEL` | no | Default model (default: `llama-3.3-70b-versatile`) |
| `TELEGRAM_PROXY` | no | HTTP proxy for Telegram API only (not LLM calls). Leave empty — not needed for direct connections. |

At least one of `GROQ_API_KEY` / `GEMINI_API_KEY` must be set, otherwise the bot refuses to start.

## Architecture

Single-file bot (`bot.py`). No tests, no packages — everything is in one module.

**Request flow:**
1. Telegram update → `require_allowed` decorator checks whitelist → handler
2. Text messages → `handle_message` → appends to `histories[chat_id]` → `call_llm` (blocking, runs in executor) → reply
3. Photo messages → `handle_photo` → downloads photo → base64-encodes → sends as one-shot vision message (not stored in history) → reply

**State (in-memory, lost on restart):**
- `histories: dict[int, list[dict]]` — per-chat conversation history
- `current_model: dict[int, str]` — per-chat selected model
- `chat_locks: dict[int, asyncio.Lock]` — prevents concurrent requests per chat

**LLM providers** — both use OpenAI-compatible API (`openai.OpenAI` with custom `base_url`):
- **Groq** (`GROQ_API_KEY`) — llama-3.3-70b-versatile, llama-3.1-8b-instant, gemma2-9b-it. Text only.
- **Gemini** (`GEMINI_API_KEY`) — gemini-2.0-flash, gemini-2.5-flash, gemini-2.5-pro. Text + images (`"vision": True`).

Adding a model = one entry in the `MODELS` dict. Vision models require `"vision": True` to receive photos.

**Telegram bot commands:**
- `/start` — greeting + command list
- `/status` — current model, history length, API key presence
- `/new` — clear conversation history for the chat
- `/model` — show model picker (inline keyboard)
