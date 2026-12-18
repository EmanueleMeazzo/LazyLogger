# LazyLogger

A self-hosted Telegram bot that saves links, ideas, and meetings to a searchable Markdown archive.

Send a thought, a voice note, a photo, a file or a link. LazyLogger files it under the date you sent it: tagged, with people and projects linked to their own notes and to-dos added to your task list. Ask it a question and an AI agent answers from your notes. Notes stay in plain Markdown. The installed MCP reader works locally without an Obsidian account.

**Already running LazyLogger?** The existing Compose default still includes Sync. Follow the [verified backup and standalone migration guide](ops/README.md) before switching.

## Features

- **Capture anything from Telegram.** Plain text becomes a timestamped bullet in today's note. Voice notes are transcribed with Whisper. Photos are stored and described, including any visible text. Documents are stored and linked. Links are fetched and summarized into their own note.
- **Connections.** One model call per message extracts tags, people, projects and tasks:
  - people and projects get hub notes with a `## Mentions` backlink for every day they come up;
  - tasks land in today's note and in a central `Tasks/Tasks.md`;
  - tags reuse your existing vocabulary.
- **Durable processing.** Every capture is saved to a durable queue before anything else happens. Failures are retried; if the AI is unavailable for long, the raw text is still written (tagged `#unprocessed`). Restarts pick up where they left off.
- **Ask your vault.** Questions go to a LangChain agent with structured search (by person, project, tag, type, date or section) and read access to your notes through MCP.
- **Predictable writes.** Notes are written by plain Python with targeted, atomic edits. The AI decides *what* to write, never *how*. Existing content and frontmatter are never rewritten wholesale.
- **Private Telegram recaps.** `/brief` and `/brief week` surface recorded tasks, highlights, reading and at most one related older link. No extra model calls.
- **Research exports.** `/research solar since:2022-01-01` returns a Markdown selection for review or manual import to NotebookLM. No Google integration is required to capture or search.
- **Optional [Google Drive publication](ops/README.md#readable-google-drive-and-nightly-zips).** A private, one-way copy of captured files, five rolling Google Docs for Gemini or NotebookLM, and nightly ZIPs that open without a password. Capture and search work even if Google is offline.
- **Self-hosted.** One Docker container, plus an optional Obsidian Sync service. Uses your own Azure OpenAI deployments.

## What lands in your vault

A few messages to the bot ("Met Sara about Project Atlas, the Q3 budget is down 15%. Remember to send her the deck tomorrow.", a photo of a whiteboard, a link) produce:

```markdown
---
type: daily
date: 2026-11-28
tags:
  - daily
  - project-atlas
  - budget
people:
  - Sara
projects:
  - Project Atlas
---
# 🌿 Daily Note — 2026-11-28 (Saturday)

## ✍️ Notes
- [09:41] Met [[Sara]] about [[Project Atlas]]; the Q3 budget is down 15%.
- [10:15] 📷 Sprint 14 board for [[Project Atlas]].
  - In progress: roadmap deck (Sara).

## 🔗 Links
- [11:02] [[20261128-hybrid-retrieval-a1b2c3d4|Hybrid retrieval for PKM]] — Compares BM25, embeddings and hybrid search. — for Atlas research — https://example.com/post

## 📎 Attachments
- [photo_AQAD.jpg](Attachments/2026/11/20261128-091503-photo_aqad-AQAD.jpg)

## ✅ Tasks
- [ ] Send Sara the deck tomorrow  (from [[20261128]])
```

Plus `Entities/People/Sara.md` and `Entities/Projects/Project Atlas.md` (with a `## Mentions` backlink to the day), a link note under `Links/2026/11/`, and the task in `Tasks/Tasks.md`.

## How it works

```
┌──────────────┐        ┌─────────────────────── VPS (Docker Compose) ───────────────────────┐
│  Obsidian    │  Sync  │  obsidian-sync ── ob sync --continuous ──┐                           │
│ (phone, PC)  │◄──────►│                                           │ shared volume /vault      │
└──────────────┘        │  agent                                    ▼                           │
                        │   Telegram handler ─► capture queue ─► worker ─► pipeline             │
┌──────────────┐ HTTPS  │   (auth, enqueue, 👀)   (SQLite,       │        ├─ captures:        │
│  Telegram    │◄──────►│                          agent-data)    │        │   1 model call +   │
└──────────────┘        │                                         │        │   Python writes ──►│ vault
                        │                                         │        └─ questions:        │
                        │                                         │            LangChain agent  │
                        │                                         │            + MCP tools ────►│ vault
                        └─────────────────────────────────────────┴───────────────────────────────┘
```

**Docker services** (omit the Sync row in standalone mode):
- **obsidian-sync** runs [`obsidian-headless`](https://www.npmjs.com/package/obsidian-headless) to keep the vault in a Docker volume continuously synced with Obsidian Sync.
- **agent** is the Python app:
  - the Telegram bot, using long polling;
  - the capture queue and worker;
  - the LangChain agent;
  - the Obsidian MCP server ([`@mauricio.wolff/mcp-obsidian`](https://www.npmjs.com/package/@mauricio.wolff/mcp-obsidian)), run as a local stdio subprocess with one long-lived session;
  - a health endpoint on `:8080`.

**Message flow.** The Telegram handler only checks authorization, stores the raw message in the queue and reacts 👀. A single worker then processes messages in order:

| Message | What happens | Model calls |
|---|---|---|
| Plain statement | Bullet in `## ✍️ Notes`, frontmatter tags/people/projects, entity mentions, tasks | 1 |
| Question / request (ends with `?`, starts with `ask:`/`q:`, or with *what*, *find*, *add*, *create*, …) | Answered by the agent, which can search, read and edit notes | agent |
| Link | Fetched with Crawl4AI and summarized by a call **without tools** (page text is untrusted). One link note per URL; re-sharing updates it | 1 per URL |
| Photo | Stored under `Attachments/YYYY/MM/`, then described and tagged in a single multimodal call | 1 |
| Document | Stored under `Attachments/YYYY/MM/` and linked | 0 |
| Short voice / audio | Transcribed with Whisper, then handled as text | +1 |
| Meeting | Store the transcript under `Meetings/YYYY/MM/`, then produce minutes and a link from the daily note. No agent or URL routing. | Transcription + up to 1 summary |

When a message is stored, the bot reacts ✍ and replies with what it saved. Failed messages are retried after 10 s, 1 min and 5 min. Model output that can't be used falls back to storing your words verbatim.

### Meetings and research

Caption an audio upload `#meeting Project Atlas` or `#riunione Progetto Atlas` to force meeting mode. Voice/audio messages with at least five minutes of reported duration use it automatically. Audio sent as a document may lack a duration: include a caption. Telegram's hosted bot API can download up to 20 MB. For larger recordings send compressed or split audio, labeling each part. Meeting mode archives the full returned transcript, **not** the audio. Minutes distinguish stated decisions, action items and unresolved questions. They don't silently assign another speaker's task to you. Get permission before recording and sending audio through Telegram and Azure.

Use `/brief` or `/brief week` in your private bot chat. To automate, set `BRIEFING_USER_ID` to your authorized numeric ID after reviewing a preview. Weekday and Saturday recaps cover today; Sunday's covers the past seven days. The optional schedule checks about every five minutes, skips empty periods and saves delivery state in `/data`.

`/research` selects matching dated **Links** entries only, including your own comments and URLs. It returns at most 50 matching entries and 80,000 characters, indicating omissions. It's a selection of saved digests, **not full webpages**, and it doesn't send anything to Google. Review the Markdown, then upload or paste it into NotebookLM if desired. The archive remains searchable even when the notebook is full.

## Prerequisites

- Docker + Docker Compose (or Podman)
- Only for synced mode: an [Obsidian Sync](https://obsidian.md/sync) subscription
- An Azure OpenAI resource with:
  - a chat deployment that supports the Responses API, tool calling, structured JSON output and image input;
  - a Whisper deployment for voice notes.
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))

Tested with `gpt-6-luna` (a reasoning deployment) via the Azure OpenAI **v1** API; earlier releases also ran on `gpt-5.6-terra`.

## Quick Start

### 1. Clone and configure

```bash
git clone https://github.com/EmanueleMeazzo/LazyLogger.git && cd LazyLogger
cp .env.example .env
```

Edit `.env` with your credentials (see [Configuration](#configuration) below).

### 2. Create a Telegram bot

1. Open Telegram and start a chat with [@BotFather](https://t.me/BotFather)
2. Send `/newbot` and follow the prompts to choose a name and username
3. BotFather will reply with a **bot token** — copy it into your `.env` as `TELEGRAM_BOT_TOKEN`
4. Put your Telegram username in `TELEGRAM_AUTHORIZED_USERS` for now (see step 6 for switching to your numeric ID)

> For a detailed walkthrough, see the [Telegram Bot API docs](https://core.telegram.org/bots/tutorial).

### 3. Choose a storage mode

**Standalone (new install):** uncomment `COMPOSE_FILE=compose.standalone.yml` in `.env`. Confirm `docker compose config --services` lists only `agent`, then skip to step 4. Existing installations: follow [the migration guide](ops/README.md) instead.

**With Obsidian Sync (existing default):** leave `COMPOSE_FILE` unset and complete this one-time setup.

The obsidian-sync container needs a one-time interactive login to authenticate with Obsidian's servers. The credentials are persisted in a Docker volume (`obsidian-config`) so you only do this once.

```bash
# Step 1: Login to your Obsidian account (interactive — enter email/password)
docker compose run --rm obsidian-sync ob login

# Step 2: List your remote vaults to find the exact name
docker compose run --rm obsidian-sync ob sync-list-remote

# Step 3: Link the container's /vault directory to your remote vault
docker compose run --rm obsidian-sync ob sync-setup --vault "Your Vault Name" --path /vault
```

> **Note:** If you get "permission denied" on the Docker socket, either prefix
> commands with `sudo` or add your user to the docker group:
> ```bash
> sudo usermod -aG docker $USER
> # Log out and back in for this to take effect
> ```

### 4. Launch

```bash
docker compose up -d --build
```

### 5. Verify

```bash
docker compose ps                     # agent healthy; Sync healthy if enabled
docker compose logs -f agent          # "Tools loaded", "Capture queue ready", "is running"
docker compose logs -f obsidian-sync  # synced mode only: reaches "Fully synced"
```

Then send `/start` to your bot, followed by something to remember, e.g. "Bought a new espresso grinder". It should react 👀, then ✍, and reply with what it saved.

### 6. Lock it to your user ID (recommended)

Usernames can be changed and then claimed by someone else. Send `/status` to the bot, copy **Your Telegram user ID** into `TELEGRAM_AUTHORIZED_USER_IDS`, and restart (`docker compose up -d`). Once IDs are set, usernames are ignored.

### 7. Updating / deploying

Push your changes, then on the server:

```bash
cd LazyLogger
git pull --ff-only
docker compose up -d --build   # rebuilds changed images, recreates changed services
```

Your `.env` and the `vault-data` / `obsidian-config` / `agent-data` volumes are untouched. Messages that arrive during the restart wait in Telegram and are picked up when the bot comes back; any message being processed at shutdown resumes from the queue.

To confirm `obsidian-sync` shuts down gracefully (releases its sync session instead of being SIGKILLed):

```bash
docker compose stop obsidian-sync
docker inspect obsidian-sync --format '{{.State.ExitCode}}'   # expect 0, not 137
docker compose up -d obsidian-sync
```

## Telegram Commands

| Command | Description |
|---------|-------------|
| `/start` | Welcome message |
| `/today` | Show or create today's daily note |
| `/search <query>` | Search the vault (structured filters are used when the query implies them) |
| `/brief [week]` | Private recap for today or the last seven days |
| `/research <topic> [since:YYYY-MM-DD]` | Private, reviewable Markdown export of matching links |
| `/read <path>` | Read a specific note |
| `/status` | Loaded tools, capture-queue counts and your Telegram user ID |
| `/help` | List commands |

Anything that isn't a command is handled as described in [How it works](#how-it-works). To force a lookup instead of a capture, end the message with `?` or start it with `ask:` (e.g. `ask: my notes on Atlas`).

## Configuration

All configuration is via environment variables in `.env`; `.env.example` lists every key with comments.

**Required**

| Variable | Description |
|----------|-------------|
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI resource endpoint, e.g. `https://<resource>.openai.azure.com/` |
| `AZURE_OPENAI_API_KEY` | Azure OpenAI API key |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token from @BotFather |
| `TELEGRAM_AUTHORIZED_USER_IDS` *or* `TELEGRAM_AUTHORIZED_USERS` | Comma-separated numeric user IDs (recommended; when set, usernames are ignored), or usernames without `@` |

**Models and behaviour**

| Variable | Default | Description |
|----------|---------|-------------|
| `AZURE_OPENAI_DEPLOYMENT` | `gpt-5.6-terra` | Chat deployment name (as named in the Azure portal) |
| `AZURE_OPENAI_TRANSCRIPTION_DEPLOYMENT` | `whisper-1` | Whisper deployment for voice notes |
| `AZURE_OPENAI_API_VERSION` | `2025-04-01-preview` | Used only for transcription; everything else uses the v1 API |
| `COMPOSE_REASONING_EFFORT` | `low` | `reasoning_effort` for the per-capture call; set empty for deployments that reject the parameter |
| `USER_TIMEZONE` | `UTC` | IANA timezone for daily-note dates and `[HH:MM]` times, e.g. `Europe/Rome` |
| `LLM_MAX_TOKENS` | `4096` | Max output tokens for agent replies |
| `CONVERSATION_IDLE_MINUTES` | `30` | Idle gap after which a chat starts a fresh conversation with the agent |
| `CONVERSATION_MAX_TOKENS` | `60000` | Ceiling on conversation context; older messages are trimmed |
| `LOG_LEVEL` | `INFO` | `DEBUG` shows every tool call and model response |

**Enrichment (tags, people, projects, tasks)**

| Variable | Default | Description |
|----------|---------|-------------|
| `ENRICHMENT_ENABLED` | `true` | Off: text captures are stored verbatim with no model call (photos are still described) |
| `ENRICHMENT_MIN_CHARS` | `12` | Shorter messages are stored verbatim without a model call |
| `TAXONOMY_SCAN_LIMIT` / `TAXONOMY_CACHE_TTL_SECONDS` | `60` / `1800` | How many existing tags are offered for reuse, and how often they are rescanned |
| `ENTITY_LINKING_ENABLED` | `true` | Create/link `People` and `Projects` hub notes |
| `ENTITIES_FOLDER` / `ENTITY_CACHE_TTL_SECONDS` | `Entities` / `1800` | Where hub notes live, and how often their names are rescanned |
| `TASK_EXTRACTION_ENABLED` | `true` | Record to-dos found in captures |
| `TASKS_MOC_PATH` | `Tasks/Tasks.md` | Central task list (`## Open` section) |

**Links, files and search**

| Variable | Default | Description |
|----------|---------|-------------|
| `URL_EXTRACTION_ENABLED` | `true` | Fetch and summarize links in messages |
| `URL_EXTRACTION_MAX_URLS_PER_MESSAGE` | `3` | Links processed per message |
| `URL_FETCH_TIMEOUT_SECONDS` / `URL_FETCH_MAX_CHARS` | `25` / `12000` | Per-link timeout, and how much page text is summarized |
| `URL_ALLOW_PRIVATE_NETS` | `false` | Allow links that resolve to private/local addresses (SSRF guard) |
| `URL_ALLOWED_DOMAINS` / `URL_BLOCKED_DOMAINS` | empty | Optional comma-separated domain allowlist / blocklist |
| `LINK_NOTES_FOLDER` | `Links` | Where link notes are written (`Links/YYYY/MM/`) |
| `ATTACHMENTS_FOLDER` | `Attachments` | Where photos and files are stored (`Attachments/YYYY/MM/`) |
| `SMART_SEARCH_MAX_RESULTS` | `5` | Hits returned per search. The former `SMART_SEARCH_SCAN_LIMIT` no longer truncates the archive. |
| `MEETING_MIN_SECONDS` | `300` | Minimum reported duration to automatically use meeting mode (`0` for caption-only) |
| `BRIEFING_USER_ID` | `0` | Opt in with one positive ID in `TELEGRAM_AUTHORIZED_USER_IDS` |
| `BRIEFING_TIME` | `19:00` | Time to start checking for a recap, in `USER_TIMEZONE` |

**Storage** (normally left as set in `docker-compose.yml`)

| Variable | Default | Description |
|----------|---------|-------------|
| `CAPTURE_QUEUE_DB_PATH` | `/data/captures.sqlite` | Durable capture queue |
| `CHECKPOINTER_DB_PATH` | `/data/checkpoints.sqlite` | Agent conversation history |
| `OBSIDIAN_AUTH_TOKEN` | empty | Optional Obsidian auth token passed to `obsidian-sync` (from `ob login`) |

Bot state lives on `agent-data`, deliberately outside the archive. A separate SQLite FTS5 cache (`knowledge.sqlite` next to the queue) indexes all non-hidden Markdown at startup and reconciles changes before queries. It is rebuildable from files and isn't needed for captures. See [backups and recovery](ops/README.md).

## Development

The agent uses [uv](https://docs.astral.sh/uv/) and Python 3.13.

```bash
cd agent
uv sync --python 3.13       # install locked dependencies
uv run pytest               # run the test suite
uv run python -m src.main   # run the bot locally (needs a .env; stop the deployed bot first,
                            # Telegram allows only one poller per token)
```

The system prompt for the agent lives in `agent/system_prompt.md`.

## Project Structure

```
LazyLogger/
├── docker-compose.yml
├── .env.example
├── docs/superpowers/specs/   # design documents
├── obsidian-sync/
│   ├── Dockerfile
│   └── entrypoint.sh         # supervised `ob sync`, stale-lock cleanup, graceful stop
└── agent/
    ├── Dockerfile
    ├── pyproject.toml
    ├── system_prompt.md      # agent instructions + daily-note template
    ├── src/
    │   ├── main.py           # Entry point, lifecycle
    │   ├── config.py         # Pydantic settings
    │   ├── telegram_bot.py   # Auth, commands, enqueue-only message handler
    │   ├── capture_queue.py  # Durable SQLite queue + worker (retries)
    │   ├── pipeline.py       # Per-message flows: route, compose, write, reply
    │   ├── compose.py        # The one structured model call per capture / link
    │   ├── vault.py          # Deterministic, atomic vault writes
    │   ├── media.py          # Downloads, attachments, transcription
    │   ├── agent.py          # LangChain agent (questions / explicit requests)
    │   ├── mcp_client.py     # MCP session, tool allowlist, watchdog
    │   ├── enrichment.py     # Tag taxonomy, entity catalog + resolution
    │   ├── link_extractor.py # URL extraction, SSRF guard, link-note paths
    │   ├── smart_search.py   # Structured vault search tool
    │   ├── services.py       # Shared services, conversation sessions
    │   └── utils.py          # Helpers
    └── tests/
```

## Security

- **Access.** Only authorized Telegram users can use the bot: numeric user IDs, or usernames as a fallback.
- **Agent tools.** The agent gets an allowlist of MCP tools; `delete_note`, `move_note` and `move_file` are withheld. The MCP server is pinned to a known version and runs as a local subprocess with no network exposure.
- **Web pages.** Page text is summarized by a model call that has no tools, so instructions hidden in a page can't edit your vault.
- **Link fetching.** The SSRF guard blocks non-http(s) links and private, loopback and link-local addresses; it is re-checked after redirects. The browser itself can still reach those addresses; isolating the fetcher in its own network-restricted container is on the roadmap.
- **Secrets and data.** All secrets live in `.env` (gitignored). Bot databases stay off the synced vault.

## Troubleshooting

**Agent crashes with `SettingsError`**: Check your `.env` — all required variables must be set. `TELEGRAM_AUTHORIZED_USERS` should be plain usernames (e.g., `alice,bob`), not JSON; `TELEGRAM_AUTHORIZED_USER_IDS` must be plain numbers (e.g., `123456789`). At least one of the two must be set.

**A message stays at 👀**: It's queued but not processed yet. `/status` shows how many messages are waiting or failed, and `docker compose logs -f agent` shows retries (`Capture failed; will retry`). After the last retry the raw text is saved to today's note tagged `#unprocessed`; search for that tag to find captures that missed enrichment.

**Captures are stored verbatim (no tags or links)**: The model output couldn't be used or enrichment is off. If your deployment rejects `reasoning_effort`, set `COMPOSE_REASONING_EFFORT=` (empty).

**obsidian-sync unhealthy**: Run `docker compose logs obsidian-sync` — it likely needs `ob login` (see step 3 above). Health is based on whether an `ob sync --continuous --path /vault` process is running (it runs as a child of the entrypoint, which supervises and restarts it), with a short startup grace period.

If `docker compose up` stays in `waiting` for a while, run:
- `docker compose ps`
- `docker inspect --format='{{json .State.Health}}' obsidian-sync`
- `docker compose logs -f obsidian-sync`

`waiting` usually means Compose is waiting for the healthcheck gate before starting `agent`.

If logs show `Another sync instance is already running for this vault.` repeatedly, a previous sync session hasn't been released yet (common right after a restart). The entrypoint retries with exponential backoff and forwards stop signals so `ob` disconnects cleanly, so this should self-recover within a minute or two. If it stays stuck, a stale lock is jammed in the `obsidian-config` volume — clear it manually:
- `docker compose down`
- `docker run --rm -v lazylogger_obsidian-config:/cfg alpine sh -lc 'find /cfg \( -name "*.lock" -o -name ".lock" -o -name "lock" \) -print -exec rm -rf {} +'`
- `docker compose up -d --build`

**Agent replies "I'm having trouble right now"**: Set `LOG_LEVEL=DEBUG` and check `docker compose logs -f agent` to see tool calls and model responses.

**Azure OpenAI 404**: `AZURE_OPENAI_DEPLOYMENT` must match the exact deployment name in your Azure portal (not the model name).
