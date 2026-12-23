# TaemongWay

English | [한국어](README.ko.md)

A self-hosted, standalone **Telegram agent relay** that connects Telegram DMs and forum topics to your local AI coding CLIs — **Claude Code** (`claude`), **OpenAI Codex** (`codex`), and **Google Antigravity** (`agy`, Gemini) — turning each chat topic into an isolated, persistent workspace.

The setup wizard automatically installs both the lightweight core runtime and built-in **voice STT (`faster-whisper`), voice TTS (`edge-tts`), and headless browser automation (`playwright`)** in one step.

### Supported AI CLIs

You only need **any one** of the following CLIs installed and signed in on your host. Installing **two or more** unlocks per-room switching and automatic rate-limit failover.

| Engine Key | CLI Tool | AI Models |
|---|---|---|
| `claude` | **Claude Code CLI** (`claude`) | Anthropic Claude (`sonnet`, `opus`, etc.) |
| `codex` | **OpenAI Codex CLI** (`codex`) | OpenAI GPT (`gpt-5`, etc.) |
| `agy` | **Google Antigravity CLI** (`agy`) | Google Gemini (`gemini-4-neon`, `gemini-4-hydrogen`, etc.) |

---

## Key Features

- **Multi-Engine Switching & Rate-Limit Failover**: Works with 1 CLI out of the box. When 2+ CLIs (or A/B accounts) are configured, switch per room via `/model` and automatically fail over on rate limits using synced remaining quota, configured usage limits, cooldowns, and observed latency.
- **Non-Blocking Background Subagents (`/bg`)**: Long tasks (1+ min coding, research, media generation) run asynchronously in the background (up to 1 hour, automatic engine balancing, concise completion reports, and automatic media upload) so your main chat stays responsive.
- **Topic-Isolated Sessions & Workspaces**: Every Telegram forum topic gets its own persistent conversation history, memory, skills, model selection, and isolated file workspace (`core/edits.py`), with 30-minute recent verbatim preservation across compaction and seamless in-session continuity for scheduled reports and subagent results.
- **Cross-Room Memory & Search**: SQLite (WAL) history + FTS5 cross-room handoff ledger (`core/handoff_store.py`) + Korean-aware TF-IDF recall (`core/memory_rank.py`) + automatic turn compaction.
- **Permission & Guest Isolation**:
  - Owner private rooms vs. shared/guest rooms (`guest_chat`) strictly separated.
  - Unified tool/sandbox policy across all 3 engines (`_native_access`) + positive-grammar command guard (`core/guard.py`).
  - Guest rooms run in read-only sandbox with isolated environments so owner files, memory, and credentials never leak.
- **Real-Time UX & Durable Delivery**:
  - Live progress cards and async draft streaming (`core/work_card.py`) with per-chat Telegram 429 flood backoff.
  - Checkpoint-based durable reply queue (`core/delivery.py`) and edit/cancel handling (`core/control.py`).
- **Safe Self-Restart & Cron Automation**:
  - Graceful drain + lock-protected restart worker (`scripts/self_restart.sh`, `scripts/restart_guard.py`) so in-flight jobs finish before restart.
  - Built-in cron scheduler (`jobs.json`) and non-AI quota sync (`core/quota_sync.py`).
- **Offline Seccomp-Isolated Tests**: `tests/run.sh` runs the full test suite inside temporary copies with network sockets blocked via `libseccomp`.

---

## Architecture

```text
Telegram Updates (messages / edits / files / voice)
   │
   ▼  intake.py (durable SQLite queue) + optional faster-whisper STT
Room & Permission Router
   │  control.py (owner topic / shared room / guest room, cancel & parallel dispatch)
   ▼
Context & Memory Assembly
   │  store.py (WAL history, summaries, ctx dedup) + handoff_store.py (FTS5) + memory_rank.py
   ▼
Multi-AI Execution & Security Guard
   │  relay.py (Claude / Codex / AGY, warm pool, auto-compact, failover) + guard.py
   ▼
Streaming & Durable Delivery
   │  work_card.py (progress card + DraftStreamer) + delivery.py (checkpointed queue)
   ▼
Background Operations
      quota_sync.py (/usage) · jobs.json (cron) · scripts/self_restart.sh (graceful restart)
```

---

## Prerequisites

1. **Telegram account + dedicated bot token** created with `/newbot` in [@BotFather](https://t.me/BotFather) (the wizard includes a one-click `@BotFather` button).
2. **At least one AI account** (ChatGPT/Codex, Claude, or Google — both CLI installation and sign-in can be done inside the wizard).
3. *(Optional, for 24/7 Server Mode)* An Ubuntu server IP address and **SSH private key file (`.key`/`.pem`)**.

---

## Installation (TaemongWay Setup Wizard)

### Windows Double-Click Installer (Recommended — No Python Required)

1. Download **`TaemongWay-Setup.exe`** from [GitHub Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest) and double-click it.
   - If Windows Defender SmartScreen shows a blue prompt (*"Windows protected your PC"*), click **More info → Run anyway**.
2. Pick your **Language** (한국어 / English) and installation mode:
   - **Use on this PC only**: installs required runtime, voice, and browser support automatically on Windows (WSL Ubuntu).
   - **Install on a 24/7 Ubuntu server**: enter server IP + SSH key file (`.key`/`.pem`) to set up remotely with one click.
3. Follow the wizard: **Install/Sign in to AI → Paste Bot Token & Pair → Save & Start**.

### One-line install (Ubuntu · WSL Ubuntu)

Works on a fresh Ubuntu. It installs base packages, downloads the project to `~/TaemongWay`, and opens the setup window when a desktop is available.

```bash
curl -fsSL https://raw.githubusercontent.com/Se0taeh0/TaemongWay/main/install.sh | bash
```

### Manual install

```bash
git clone https://github.com/Se0taeh0/TaemongWay.git
cd TaemongWay
python3 setup_wizard/wizard.py
```

Follow the prompts (the terminal wizard is in Korean; the desktop window also offers English):

1. **Choose and log in to an AI**: the wizard finds installed CLIs and lets you pick models.
2. **Connect Telegram**: enter the bot token, then send the one-time code to your bot to verify it is you. No need to look up your numeric ID.
3. **Review and save**: settings are stored in `data/`, readable only by you.
4. **Test and run**: start now, or register the bot to start at login (`systemd --user`).

When it finishes, send "hi" to your bot in a private chat and check that it replies.

### Desktop window

| Environment | How to run |
|---|---|
| Windows (double-click) | Download and run **`TaemongWay-Setup.exe`** from [GitHub Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest) |
| Linux desktop | `python3 setup_wizard/wizard.py gui` (needs Tkinter: `sudo apt install python3-tk`) |
| Windows + WSL | Clone into your WSL home folder, then run `\\wsl.localhost\Ubuntu\home\<user>\TaemongWay\setup_wizard\wizard_windows.py` with Windows Python |

### After installing

| To do this | Do this |
|---|---|
| Add or change AIs, renew the token, check status, disable autostart | Run `python3 setup_wizard/wizard.py` again |
| Run in a terminal | `python3 setup_wizard/wizard.py start` |
| Use groups and topics | Add your bot as an **admin** to a Telegram forum group and mention `@yourbot hi` once — it auto-registers the group and shares recent context across all topics |

---

## Configuration (`data/routes.json`)

The setup wizard creates `data/routes.json` automatically. Key fields you can tune:

| Field | Description |
|---|---|
| `owner_id` | Your numeric Telegram user ID (full control in private rooms) |
| `bot_username` | Bot username without `@` |
| `allowed_chats` | Array of allowed Telegram group/supergroup chat IDs |
| `guest_chat` | Optional shared/guest group chat ID (strictly read-only & isolated; set `0` to disable) |
| `wake_words` | Trigger keywords in guest/group rooms (e.g., `["relay"]`) |
| `default` | Default engine & model (`{"engine": "claude", "model": "sonnet"}`) |
| `choices` | Engines/models selectable via `/model` |
| `rooms` | Optional per-topic model overrides and display names |
| `share_all_topics` | `true` shares recent questions and answers between all of the owner's group topics, new ones included (guest rooms never) |
| `share_rooms` | Rooms to share when `share_all_topics` is off (`["<chat_id>:<topic_id>"]`) |
| `excluded_share_topics` | Topic IDs that never share (`["<topic_id>"]`) |
| `switch_history_chars` | Conversation passed on when the model changes, in characters (max 40000, `0` disables) |
| `reply_style` | Optional custom reply tone/formatting instruction for private rooms |
| `max_task_tokens` | Token cap per message. Cached rereads count as a tenth; work stops above the cap (`0` disables) |
| `auto_compact` / `compact_after_turns` | Automatically summarize & reset sessions after N turns |
| `allow_external` | Enable optional Gmail / Notion / Browser / SSH adapters |

---

## Telegram Commands

| Command | Purpose |
|---|---|
| `/model` | Switch AI engine/model for the current room |
| `/new` / `/reset` | Start a fresh session in the current room (shows model, reasoning and remaining quota) |
| `/compact` | Summarize current context and compress session history |
| `/claude`, `/gpt`, `/gemini` | Switch this room's AI directly (e.g. `/claude opus`) |
| `/usage` | Show total token usage and synced provider quotas |
| `/memory` | Inspect or save memories shared across the owner's rooms |
| `/teach` / `/erase` | Save a shared skill (plain-language requests also work) / erase this room's local history |
| `/common` | Inspect or toggle cross-room shared context |
| `/search` | Search room history / shared handoffs |
| `/gmail` / `/notion` / `/vault` | Optional external search adapters (owner-only, requires `allow_external: true`) |
| `/open` / `/click` | Optional isolated browser broker commands |
| `/restart` | Trigger a graceful, drain-protected restart |

Compare token use with the same model, tasks and starting context. Divide total input and output tokens by the number of measured requests. Report cached reads separately when available. A smaller source tree alone does not establish runtime savings.

---

## Running Tests

The test suite runs offline in isolated temporary copies with network syscalls blocked via `libseccomp`:

```bash
./tests/run.sh
```

> Note: `tests/run.sh` requires `libseccomp.so.2` (standard on Ubuntu/Debian).

---

## Repository Layout

| Path | Role |
|---|---|
| `relay.py` | Main runtime: polling, routing, multi-AI execution, caching, compaction |
| `core/intake.py` / `core/control.py` | Durable inbound queue, room concurrency, task cancellation & modes |
| `core/store.py` / `core/handoff_store.py` / `core/memory_rank.py` | SQLite history, FTS5 cross-room handoffs, TF-IDF memory ranking |
| `core/work_card.py` / `core/delivery.py` | Progress cards, async draft streaming, checkpointed reply queue |
| `core/guard.py` / `core/edits.py` / `core/broker.py` | Positive-grammar command guard, per-room workspaces, isolated browser broker |
| `core/adapters.py` / `core/quota_sync.py` / `core/lane_rank.py` | External adapters, non-AI quota sync, failover lane ranking |
| `core/recovery.py` / `scripts/` | Post-restart recovery notifications, drain-safe restart (`self_restart.sh`, `restart_guard.py`), phrase refresh |
| `setup_wizard/` | Interactive installer: language picker, PC (WSL) & 24/7 server (SSH) setup, AI sign-in, Telegram pairing |
| `install.sh` | Ubuntu one-line installer |
| `tests/` | Offline seccomp-isolated test suite and runner (`tests/run.sh`) |

---

## License

[MIT](LICENSE)

