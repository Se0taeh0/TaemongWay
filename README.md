# TaemongWay

**English** | [한국어](README.ko.md)

A self-hosted, standalone **Telegram agent gateway** that connects Telegram DMs, forum topics, and shared group chats to your local AI coding CLIs — **Claude Code** (`claude`), **OpenAI Codex** (`codex`), and **Google Antigravity** (`agy`, Gemini) — turning each room into an isolated, persistent workspace.

The setup wizard installs the core runtime together with built-in **voice STT (`faster-whisper`), voice TTS (`edge-tts`), and headless browser automation (`playwright`)** in one step.

### Supported AI CLIs

Only **one** CLI needs to be installed and signed in to start. Connecting **two or more** unlocks per-room engine switching and automatic rate-limit failover.

| Engine Key | CLI Tool | AI Models |
|---|---|---|
| `claude` | **Claude Code CLI** (`claude`) | Anthropic Claude (`sonnet`, `opus`, etc.) |
| `codex` | **OpenAI Codex CLI** (`codex`) | OpenAI GPT (`gpt-5`, etc.) |
| `agy` | **Google Antigravity CLI** (`agy`) | Google Gemini (`gemini-4-neon`, `gemini-4-hydrogen`, etc.) |

---

## Key Features

### 1. Multi-Engine Execution & Automatic Failover
- **Per-Room Model & Reasoning Control**: Switch engines/models and reasoning effort per topic via `/model`, `/reasoning`, or quick commands (`/claude`, `/gpt`, `/gemini`).
- **Rate-Limit Failover**: Automatically fails over to an available account or model using synced 5-hour/weekly quotas, cooldowns, and latency — including structured JSON error detection for Codex and Antigravity.
- **Fast Casual Chat**: Routes brief greetings to a lightweight model to save tokens and latency.

### 2. Real-Time Streaming & Task Control
- **In-Place Draft Streaming & Tool-Only Progress Cards**: Streams replies smoothly inside a single message (`core/work_card.py`) and shows progress cards only when tools actually run (`card_tools_only`).
- **Live Interruption & Quality-of-Life**: Supports mid-run steering, `/stop` cancellation, instant status check-ins, and automatic Korean 2-bulsik slash-command typo conversion.
- **Non-Blocking Background Subagents (`/bg`)**: Runs long tasks (1+ min coding, research, media generation) asynchronously in parallel (up to 6 workers, GPT-first with Gemini quota fallback, verified attachment delivery) while keeping chat open.

### 3. Memory, Context & Cross-Room Sharing
- **Topic-Isolated Sessions & Smart Compaction**: SQLite (WAL) history with automatic token-based compaction, minimum recent-turn preservation, and pre-compaction same-room keyword recall.
- **Cross-Room Handoff & Local Note Search**: Shares context across owner topics with FTS5 Korean search (`core/handoff_store.py`), TF-IDF memory ranking (`core/memory_rank.py`), and fast local note lookup (`core/vault_notes.py`).
- **Automatic Shared-Room Context Capture**: Records uncalled owner, teammate, and peer-bot messages (filtering out bot status/progress noise) and automatically injects recent group chatter into owner turns (including resumed sessions).

### 4. Shared-Room Collaboration & Peer Bots
- **Unified Shared-Room Default Policy**: Enabling `shared_room_default_work` gives collaborators and peer bots consistent workspace access across all allowed shared rooms (file ops, room-scoped shell commands, reply photo/document loading, workspace attachment delivery), with per-target overrides via `/grant` and `/grants`.
- **Mention-Only Mode (`/callonly`)**: Responds in shared groups only when explicitly called, tagged, or replied to, while quietly recording room context.
- **Peer-Bot Collaboration & Room Metadata**: Responds to peer bots only on explicit `@` mentions using finalized messages, prevents bot-to-bot loops (`peer_max_turns`), and supports read-only group/topic title & photo lookup (`core/room_info.py`).

### 5. Security, 4-Zone Policy & Password Vault
- **Unified Owner Permissions**: All three engines run with consistent owner privileges — blocking only core secret files (credentials, env files, vault, browser profile, DBs, system account files) and catastrophic destructive commands, with full-path owner attachments up to 50 MB.
- **Shared-Room 4-Zone File Guard (`core/guard.py`)**:
  - **Current Room Workspace**: Full read/write/edit, shell commands, and attachment delivery
  - **Configured Project Roots (`shared_readonly_roots`)**: Read/inspect allowed, writes denied
  - **Other Room Workspaces**: Owner-only approval prompt (1-time or scoped room-pair always-allow)
  - **Owner Home, Personal Memory, External Adapters, Admin Commands & Secret Files**: Always denied
- **Dual-Backed Password Vault & Isolated Browser**: Keyring + encrypted backup (`core/vault_store.py`) paired with an origin-locked browser broker (`core/broker.py`) supporting downloads and no-always-allow vault fills.

### 6. Files, Voice, External Adapters & Reliable Ops
- **Files, Voice, Adapters & On-Demand PC Control**: Direct and reply photo/document attachments, durable asynchronous media queue (`core/delivery.py`), local STT/TTS voice replies, optional owner-only Gmail/Notion/SSH adapters, and an on-demand Windows Session-1 desktop control bridge (`scripts/pc_desktop.py`, `scripts/pc_desktop_bridge.py`) for screenshots, UI Automation trees, mouse/keyboard input, file dialogs, and `ego-browser` with automatic idle shutdown.
- **Graceful Drain Restart, Cron & Web Dashboard**: Waits for active jobs and queued replies before restarting (`scripts/self_restart.sh`, `scripts/restart_guard.py`), plus built-in cron scheduling (`jobs.json` with shared-room owner-only daily reports), non-AI quota sync (`core/quota_sync.py`), a standalone read-only web dashboard (`dashboard.py`), and the vault CLI (`scripts/taemong_vault.py`).
- **Offline Seccomp-Isolated Tests**: `./tests/run.sh` runs the full suite inside temporary copies with network sockets blocked via `libseccomp`.

---

## Architecture

```text
Telegram Updates (messages / edits / reply attachments / voice / peer bots)
   │
   ▼  intake.py (durable SQLite queue) · telethon_listener.py · room_info.py
Room & Permission Router
   │  room_access.py (owner / shared-room default / per-target /grant) · control.py
   ▼
Context & Memory Assembly
   │  store.py (WAL, compaction, redaction) · handoff_store.py (FTS5) · memory_rank.py
   ▼
Multi-AI Execution & 4-Zone Guard
   │  relay.py · engines.py · agy_engine.py · subagents.py · guard.py
   ▼
Streaming & Durable Delivery
   │  work_card.py (progress card & DraftStreamer) · delivery.py · relay_media.py
   ▼
External Integrations & Operations
      broker.py · vault_store.py · adapters.py · quota_sync.py · scripts/self_restart.sh
```

---

## Installation (TaemongWay Setup Wizard)

### Prerequisites
1. **Telegram account + bot token** from [@BotFather](https://t.me/BotFather) (`/newbot` — launchable directly inside the wizard).
2. **At least one AI account** (ChatGPT/Codex, Claude, or Google).
3. *(Optional, for 24/7 Server Mode)* An Ubuntu server IP and **SSH key file (`.key`/`.pem`)**.

### Windows Double-Click Installer (Recommended — No Python Required)
1. Download **`TaemongWay-Setup.exe`** from [GitHub Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest) and double-click it.
   - If Windows SmartScreen appears (*"Windows protected your PC"*), click **More info → Run anyway**.
2. Pick **Language** (한국어 / English) and choose **This PC (WSL)** or **24/7 Ubuntu Server (SSH)**.
3. Follow the prompts: **Install/Sign in to AI → Enter Bot Token & Pair → Save & Start**.

### One-Line Install (Ubuntu · WSL Ubuntu)

```bash
curl -fsSL https://raw.githubusercontent.com/Se0taeh0/TaemongWay/main/install.sh | bash
```

### Manual Install

```bash
git clone https://github.com/Se0taeh0/TaemongWay.git
cd TaemongWay
python3 setup_wizard/wizard.py
```

| Task | Command |
|---|---|
| Open desktop wizard (Linux) | `python3 setup_wizard/wizard.py gui` (requires `python3-tk`) |
| Add/change AIs, renew token, check status | Re-run `python3 setup_wizard/wizard.py` |
| Run directly in terminal | `python3 setup_wizard/wizard.py start` |
| Connect a group/forum | Add the bot as an **admin** and mention `@yourbot hi` once |

---

## Configuration (`data/routes.json`)

Generated automatically by the setup wizard. Key fields:

| Field | Description |
|---|---|
| `owner_id` / `bot_username` | Your numeric Telegram user ID / bot username without `@` |
| `allowed_chats` | Array of allowed Telegram group/supergroup chat IDs |
| `mention_only_chats` | Shared group chat IDs where the bot replies only when called/tagged/replied to |
| `shared_room_default_work` | When `true`, all allowed shared rooms grant default workspace collaboration to humans and peer bots |
| `shared_readonly_roots` | Project directories exposed read-only to shared-room collaborators |
| `peer_rooms` / `peer_max_turns` | Peer bot mapping and per-room 10-minute bot-turn cap (default `12`) |
| `default` / `choices` / `rooms` | Default engine/model, `/model` choices, and per-topic overrides |
| `share_all_topics` / `excluded_share_topics` | Share context across all owner topics and exclude specific topics |
| `card_tools_only` / `keep_done_card` | Show progress cards only when tools run and keep completed cards |
| `auto_compact` / `compact_after_tokens` | Automatic token-threshold compaction (default 90k) |
| `agy_skip_permissions` | When `true`, enables Antigravity (Gemini) tool/shell execution for owner and sandboxed shared-room work |
| `daily_shared_rooms` | When `true`, daily reports also include the owner's own actions in shared rooms (excluding other participants) |
| `allow_external` | Enable optional Gmail / Notion / isolated browser / SSH adapters |

---

## Telegram Commands

| Command | Purpose |
|---|---|
| `/model`, `/reasoning` | Switch engine/model and reasoning effort for the current room |
| `/claude`, `/gpt`, `/gemini` | Switch AI directly (e.g., `/claude opus`) |
| `/new` / `/reset` / `/compact` | Fresh session (keeps 1h) / full reset / summarize & compact |
| `/bg` / `/stop` | Inspect or stop background subagents / cancel current task |
| `/grant`, `/grants` | Grant, revoke, or list per-room permissions (supports replies) |
| `/share`, `/callonly` | Toggle cross-room sharing / toggle mention-only mode |
| `/usage`, `/memory`, `/teach`, `/search` | View usage & quotas / manage memories & skills / search history |
| `/gmail`, `/notion`, `/vault`, `/open`, `/click` | Optional external adapters, vault, and isolated browser (owner-only) |
| `/update`, `/restart` | Pull latest updates and run a drain-safe graceful restart |

---

## Running Tests

```bash
./tests/run.sh
```

> Runs the full suite offline inside temporary copies with network syscalls blocked via `libseccomp.so.2` (standard on Ubuntu/Debian).

---

## Repository Layout

```text
TaemongWay/
├── relay.py                     # Main gateway runtime (polling, routing, context, commands)
├── dashboard.py                 # Standalone zero-dependency read-only web dashboard (127.0.0.1:8787)
├── install.sh                   # Ubuntu / WSL one-line installer
├── jobs.json                    # Built-in cron job definitions
├── requirements-optional.txt    # Optional voice (STT/TTS) & browser packages
├── core/
│   ├── engines.py               # Claude Code / Codex runners & rate-limit/auth detection
│   ├── agy_engine.py            # Antigravity (Gemini) warm pool & persistent sessions
│   ├── live_codex.py            # Interactive Codex stdio app-server (live steering)
│   ├── subagents.py             # Non-blocking parallel background subagents
│   ├── room_access.py           # Owner, shared-room default & per-target /grant ACL
│   ├── guard.py                 # Owner & 4-zone shared-room file/command guard
│   ├── relay_media.py           # Owner & workspace attachment validation + secret redaction
│   ├── intake.py / control.py   # Durable SQLite queue, concurrency, cancellation & steering
│   ├── delivery.py / work_card.py # Checkpointed delivery queue, progress cards & draft streaming
│   ├── store.py / handoff_store.py / memory_rank.py # WAL history, FTS5 handoffs, TF-IDF recall
│   ├── tg_client.py / tg_format.py / room_info.py   # Telegram client, formatting & room metadata
│   ├── telethon_listener.py     # Read-only peer-bot listener & room_info socket server
│   ├── broker.py / vault_store.py / adapters.py     # Browser broker, dual vault & external adapters
│   └── scheduler.py / quota_sync.py / quota_view.py # Cron runner, non-AI quota sync & alerts
├── scripts/                     # Drain-safe restart (self_restart.sh, restart_guard.py), vault CLI (taemong_vault.py), Windows PC desktop control (pc_desktop*.py) & phrases
├── setup_wizard/                # Interactive CLI, Linux GUI & Windows (WSL/SSH) installer
├── tests/                       # Offline seccomp-isolated test suite (tests/run.sh)
└── .github/workflows/           # Windows Setup.exe build & release workflow
```

---

## License

[MIT](LICENSE)
