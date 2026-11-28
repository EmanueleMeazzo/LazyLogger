# LazyLogger

Self-hosted AI agent that integrates an Obsidian vault with Telegram. Send natural language messages via Telegram and the agent reads/writes markdown files in a synced Obsidian vault using MCP tools.

## Architecture

```
┌──────────────┐     ┌──────────────────────────────────────────────┐
│  Obsidian    │     │  VPS (Docker Compose)                        │
│  (phone,     │◄───►│                                              │
│   desktop)   │Sync │  ┌──────────────────────────────────────┐   │
└──────────────┘     │  │  obsidian-sync                        │   │
                     │  │  ob sync --continuous                  │   │
                     │  └──────────┬───────────────────────────┘   │
                     │             │ shared volume: /vault          │
                     │  ┌──────────▼───────────────────────────┐   │
                     │  │  agent                                │   │
                     │  │  - LangChain + Azure OpenAI           │   │
                     │  │  - MCP tools (stdio subprocess)       │   │
                     │  │  - Telegram bot (polling)             │   │
                     │  └──────────┬───────────────────────────┘   │
                     └─────────────┼────────────────────────────────┘
                                   │ HTTPS
                     ┌─────────────▼─────────┐
                     │  Telegram              │
                     └───────────────────────┘
```

**Two Docker services:**
- **obsidian-sync** — runs `obsidian-headless` for continuous vault sync
- **agent** — Python app with LangChain agent, MCP tools (as stdio subprocess), and Telegram bot

## Prerequisites

- Docker + Docker Compose (or Podman)
- An [Obsidian Sync](https://obsidian.md/sync) subscription
- An Azure OpenAI deployment (gpt-5.6-terra recommended)
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))

Tested with gpt-5.6-terra, via the Azure OpenAI **v1** API.

## Quick Start

### 1. Clone and configure

```bash
git clone <repo-url> && cd LazyLogger
cp .env.example .env
```

Edit `.env` with your credentials (see [Configuration](#configuration) below).

### 2. Create a Telegram bot

1. Open Telegram and start a chat with [@BotFather](https://t.me/BotFather)
2. Send `/newbot` and follow the prompts to choose a name and username
3. BotFather will reply with a **bot token** — copy it into your `.env` as `TELEGRAM_BOT_TOKEN`
4. (Optional) Send `/setprivacy` → select your bot → **Disable** if you want the bot to see all messages in groups

> For a detailed walkthrough, see the [Telegram Bot API docs](https://core.telegram.org/bots/tutorial).

### 3. First-time Obsidian Sync setup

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

Check the logs to make sure both services are healthy:

```bash
# All services
docker compose ps

# Follow agent logs
docker compose logs -f agent

# Follow sync logs
docker compose logs -f obsidian-sync
```

Then send `/start` to your bot on Telegram. Try: "Create a note for today: hello world!"

### 6. Updating / Deploying to the VPS

Code changes are deployed by pushing to the repo, then pulling and rebuilding
on the VPS over SSH. From your machine, push the commit:

```bash
git push origin main
```

Then on the VPS:

```bash
ssh <user>@<vps-host>
cd ~/LazyLogger
git pull                       # fetch the new commit(s)
docker compose up -d --build   # rebuild changed images + recreate changed services
```

`docker compose up -d --build` is the whole deploy: it rebuilds any image whose
`Dockerfile`/context changed (e.g. `obsidian-sync` when `entrypoint.sh` changes),
recreates services whose `docker-compose.yml` config changed, and leaves the rest
running. Your `.env` and the `vault-data` / `obsidian-config` volumes are untouched.

Verify the rollout:

```bash
docker compose ps                       # both services Up (healthy)
docker compose logs -f obsidian-sync    # should reach "Fully synced", no error loop
docker compose logs -f agent            # agent started and tools loaded
```

To confirm `obsidian-sync` shuts down gracefully (releases its sync session
instead of being SIGKILLed):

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
| `/search <query>` | Search the vault |
| `/read <path>` | Read a specific note |
| `/status` | Show agent health and loaded tools |
| `/help` | List commands |

Any other text message is treated as a natural language instruction.
Voice notes and audio files are transcribed with Azure OpenAI Whisper and then processed as natural language.
Document attachments (for example PDF and office files) are saved into the vault under `Attachments/YYYY/MM/` and linked from today's daily note in an `## Attachments` section.
Photo messages are also saved into the vault under `Attachments/YYYY/MM/`, parsed by the multimodal model, and summarized into today's daily note (with the photo link under `## Attachments`).

Default natural-language behavior:
- Messages containing one or more URLs are automatically parsed via Crawl4AI and stored as dedicated link notes with backlinks in today's note.
- Messages that are not direct questions/requests are stored as memory entries in today's daily note.
- Transcribed audio is prefixed with `[Transcribed audio]` before normal routing.

## Configuration

All configuration is via environment variables (`.env` file). See `.env.example` for the full list.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `AZURE_OPENAI_ENDPOINT` | Yes | — | Azure OpenAI endpoint URL |
| `AZURE_OPENAI_API_KEY` | Yes | — | Azure OpenAI API key |
| `AZURE_OPENAI_DEPLOYMENT` | No | `gpt-5.6-terra` | Model deployment name |
| `AZURE_OPENAI_TRANSCRIPTION_DEPLOYMENT` | No | `whisper-1` | Whisper transcription deployment name used for audio messages |
| `AZURE_OPENAI_API_VERSION` | No | `2025-04-01-preview` | Applies to audio transcription only; chat and vision use the v1 API |
| `TELEGRAM_BOT_TOKEN` | Yes | — | Telegram bot token from @BotFather |
| `TELEGRAM_AUTHORIZED_USER_IDS` | One of these two | — | Comma-separated numeric Telegram user IDs (recommended; `/status` shows yours). When set, usernames are ignored |
| `TELEGRAM_AUTHORIZED_USERS` | One of these two | — | Comma-separated Telegram usernames (without @). Fallback only: a username can be changed and re-claimed |
| `LOG_LEVEL` | No | `INFO` | Logging level (`DEBUG` for verbose agent tracing) |
| `LLM_MAX_TOKENS` | No | `4096` | LLM max output tokens |
| `CONVERSATION_IDLE_MINUTES` | No | `30` | Idle gap after which a chat starts a new conversation session |
| `CONVERSATION_MAX_TOKENS` | No | `60000` | Hard ceiling on conversation context; older messages are trimmed |
| `URL_EXTRACTION_ENABLED` | No | `true` | Enables automatic URL processing in normal chat messages |
| `URL_EXTRACTOR_BACKEND` | No | `crawl4ai` | URL extraction backend used by the agent |
| `URL_EXTRACTION_MAX_URLS_PER_MESSAGE` | No | `3` | Maximum number of URLs processed per incoming message |
| `URL_FETCH_TIMEOUT_SECONDS` | No | `25` | Per-URL extraction timeout |
| `URL_FETCH_MAX_CHARS` | No | `12000` | Maximum extracted text passed for synopsis generation |
| `URL_ALLOW_PRIVATE_NETS` | No | `false` | Allow links resolving to private/local IP ranges |
| `URL_ALLOWED_DOMAINS` | No | empty | Optional comma-separated allowlist; when set, only these domains are processed |
| `URL_BLOCKED_DOMAINS` | No | empty | Optional comma-separated blocklist for domains |
| `LINK_NOTES_FOLDER` | No | `Links` | Vault folder root where dedicated captured-link notes are written |
| `ATTACHMENTS_FOLDER` | No | `Attachments` | Vault folder root where inbound Telegram document attachments are stored |

## Project Structure

```
LazyLogger/
├── docker-compose.yml
├── .env.example
├── obsidian-sync/
│   ├── Dockerfile
│   └── entrypoint.sh
└── agent/
    ├── Dockerfile
    ├── pyproject.toml
    ├── system_prompt.md
    ├── src/
    │   ├── main.py          # Entry point
    │   ├── config.py         # Pydantic settings
    │   ├── agent.py          # LangChain/LangGraph agent
    │   ├── telegram_bot.py   # Telegram handlers
    │   ├── mcp_client.py     # MCP client setup
    │   └── utils.py          # Helpers
    └── tests/
```

## Security

- Only authorized Telegram users can interact with the bot (by numeric user ID, or by username as a fallback)
- The agent only gets an allowlist of MCP tools: `delete_note`, `move_note` and `move_file` are withheld
- MCP server runs as a local subprocess (no network exposure)
- All secrets in `.env` (gitignored)

## Troubleshooting

**Agent crashes with `SettingsError`**: Check your `.env` — all required variables must be set. `TELEGRAM_AUTHORIZED_USERS` should be plain usernames (e.g., `alice,bob`), not JSON; `TELEGRAM_AUTHORIZED_USER_IDS` must be plain numbers (e.g., `123456789`). At least one of the two must be set.

**obsidian-sync unhealthy**: Run `docker compose logs obsidian-sync` — likely needs `ob login` (see step 2 above). Health is based on whether an `ob sync --continuous --path /vault` process is running (it runs as a child of the entrypoint, which supervises and restarts it), with a short startup grace period.

If `docker compose up` stays in `waiting` for a while, run:
- `docker compose ps`
- `docker inspect --format='{{json .State.Health}}' obsidian-sync`
- `docker compose logs -f obsidian-sync`

`waiting` usually means Compose is waiting for the healthcheck gate before starting `agent`.

If logs show `Another sync instance is already running for this vault.` repeatedly, a previous sync session hasn't been released yet (common right after a restart). The entrypoint now retries with exponential backoff and forwards stop signals so `ob` disconnects cleanly, so this should self-recover within a minute or two rather than hammer-restarting. If it stays stuck, a stale lock is jammed in the `obsidian-config` volume — clear it manually:
- `docker compose down`
- `docker run --rm -v lazylogger_obsidian-config:/cfg alpine sh -lc 'find /cfg \( -name "*.lock" -o -name ".lock" -o -name "lock" \) -print -exec rm -rf {} +'`
- `docker compose up -d --build`

The sync container entrypoint also cleans stale lock files (including lock *directories*) at boot.

**Agent returns "I'm having trouble thinking"**: Set `LOG_LEVEL=DEBUG` and check `docker compose logs -f agent` to see tool calls and LLM responses.

**Azure OpenAI 404**: The `AZURE_OPENAI_DEPLOYMENT` must match the exact deployment name in your Azure portal (not the model name).
