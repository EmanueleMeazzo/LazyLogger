# Capture pipeline: deterministic writes, one model call, durable queue

Status: built 2026-11-28, uncommitted (owner said "dive in" — every call below is mine; flagged so they can be checked).

Added during the build (found by the live end-to-end run / self-review):
- Agent prompts get a `time_context()` header (date, time, today's note path): captures no
  longer pass through the agent's thread, and without it the model guessed the wrong date.
- One `agent_lock`: the worker and /commands can both reach the agent; concurrent runs on
  one conversation thread could interleave checkpoints.
- Fetch errors are cut to one short line (Crawl4AI errors can be multi-line ASCII boxes).
- The worker loop survives queue errors instead of dying silently.

From the independent code review (all 10 findings verified and fixed, each with a test):
- Vault writes run once per job (`written` checkpoint); the line-level dedupe applies only
  when resuming a write that crashed midway, so two identical messages are both kept.
- The agent's answer is checkpointed: a failed reply resends it instead of re-running the
  agent (which may have edited the vault). Salvage skips work that already landed.
- Link digests are checkpointed per URL before writing.
- Unresolvable hosts / bad ports are failed extractions, not exceptions (they used to burn
  ~6 minutes of retries). URLs keep balanced parentheses.
- Recaptured tasks that were done before reappear under Open (only open tasks dedupe).
- Frontmatter merge handles an empty `---\n---` block and leaves multi-line flow lists alone;
  rewrites keep CRLF line endings and undecodable bytes.
- Routing reads the first token only ("12 can of beans" is a memory, not a request).

## Why

A memory capture today is one enrichment call plus a LangGraph tool loop on a
reasoning model: read the daily note, create it from the template, patch the
section, merge frontmatter, then per entity and per task more reads and
patches. It is slow (7.7s for a one-liner, even after the MCP session fix),
costly, and its formatting depends on the model following a template that is
duplicated between Python and `system_prompt.md`. Any Azure error or restart
mid-capture loses the message ("please try again"). Link capture also feeds
up to 12k chars of untrusted page text into an agent that holds write tools.

## Goals

- **A — deterministic writes.** Python writes the vault. The model only
  decides content, in **one structured-output call** per capture.
- **C — one pipeline.** Every message becomes a queued job and flows through
  the same steps: extract (transcribe / download / crawl) → route →
  compose → write → confirm.
- **B — never lose a capture.** The raw Telegram update is persisted to
  SQLite before any processing; a worker retries with backoff; after the
  last retry a text capture is written raw (`#unprocessed`) with no model.

## Non-goals (later roadmap items)

Reminders, scheduled jobs, inline buttons, /undo, smarter (LLM) routing,
document text extraction, hybrid search, replacing the MCP server. Questions
and explicit edit requests ("add to…", "create a note…") still go to the
agent exactly as today.

## Anti-goals

- Changing the vault layout: same daily-note path/template/sections, entity
  notes, `Tasks/Tasks.md` `## Open`, link-note paths. Existing notes keep working.
- Rewriting whole files or reformatting existing frontmatter: edits are
  targeted (append a line in a section, merge a list key), written atomically.
- Dropping the user's words: long captures keep the original under the bullet.

## Approaches considered

1. **Higher-level tools for the agent** (append_to_section, add_task…): fewer
   tool calls, but still a multi-step loop on a reasoning model, still
   non-deterministic. Rejected.
2. **Python writes + one compose call** (chosen): fastest, testable with
   plain unit tests, removes tools from the untrusted-content path entirely.
3. **Keep the agent, add the queue only**: fixes loss, not speed/formatting.

## Design

### Modules

| Module | Role |
|---|---|
| `vault.py` | Pure text ops (`append_to_section`, `merge_frontmatter_list`, frontmatter rendering) + `Vault` (daily note, entity mention, task, link note); atomic writes via temp file + `os.replace`. |
| `compose.py` | `compose_capture` (text, optional image) → `Composition(bullet, details, tags, people, projects, tasks)`; `digest_link` → `LinkDigest(title, summary, synopsis, tags)`. Strict JSON schema, `reasoning_effort` from config, no tools. Return `None` on failure. |
| `capture_queue.py` | `CaptureQueue` (stdlib `sqlite3`, `/data/captures.sqlite`) and `CaptureWorker` (single consumer, FIFO, retries 10s/60s/300s, then give up). |
| `pipeline.py` | `process_job`: rebuild the `Update`, route, run the flow, write, confirm. Routing helpers move here. |
| `media.py` | Download / persist attachment / transcribe helpers (moved out of `telegram_bot.py`). |
| `services.py` | `Services` (everything handlers and the worker need) + `SessionTracker` (conversation thread ids; was `_resolve_thread_id` + `chat_data`). |
| `agent.py` | gains `invoke_agent` (moved from `telegram_bot._invoke_agent`). |
| `telegram_bot.py` | auth, commands, `handle_message` = enqueue + 👀 reaction. |

### Flows

- **Memory** (text / voice transcript, not a direct request): compose (unless
  enrichment is off or the text is shorter than `ENRICHMENT_MIN_CHARS` →
  verbatim bullet). Write `- [HH:MM] <bullet>` under `## ✍️ Notes`, `details`
  as sub-bullets, original text as a `>` quote when it is longer than 280
  chars. Merge `tags`/`people`/`projects` into the daily frontmatter. Entities:
  create the hub note if new, append `- [[YYYYMMDD]] — <context>` under
  `## Mentions`. Tasks: daily `## ✅ Tasks` and the MOC `## Open`, deduped.
  Entity names in the bullet are wikilinked **by Python** (first
  case-insensitive match); any `[[…]]` the model emits is stripped first.
- **Photo**: persist the file, one compose call **with the image** (replaces
  the separate vision call + enrichment call), link under `## 📎 Attachments`,
  `📷` bullet under Notes, plus the same entity/task handling.
- **Document**: persist, link under Attachments with the caption. No model call.
- **Link**: crawl (existing extractor + guards), `digest_link` (no tools —
  untrusted page text never reaches a model that can write), write the link
  note (new: full frontmatter + synopsis + `## Captures`; existing: merge tags,
  append a capture line), daily `## 🔗 Links` bullet including the user's
  comment (the non-URL text, previously dropped). A failed fetch still logs
  the bare URL in the daily note.
- **Question / direct request**: unchanged agent call; a failure replies the
  usual "having trouble" message and is **not** retried (a 6-minute-late
  answer is worse than a prompt retry by the user).

### Durability details

- Job = `(chat_id, message_id)` unique → Telegram redelivery after a restart
  is deduped.
- Stage checkpoint: the compose result is saved on the job before writing, so
  a retry after a partial write reuses the same text and the idempotent
  appends (skip identical lines) don't duplicate.
- Daily-note date comes from the **message** time, not processing time (a job
  retried after midnight still lands on the right day).
- Startup: `processing` jobs (crash mid-job) go back to `pending`; `done`
  rows older than 7 days are pruned.
- Shutdown: the worker finishes or is cancelled; an unfinished job is
  recovered on next start.

### Telegram UX

👀 reaction when queued → ✍ when a capture is stored, plus a short
deterministic confirmation (bullet, tags/people/projects/tasks). Reaction
failures are ignored. `/status` shows queue counts.

## My calls (check these)

1. Bullet text is the model's concise rewrite in your words/language; the
   original is quoted underneath when longer than 280 chars (nothing lost).
2. The empty `- [ ]` placeholder in the daily template's Tasks section is not
   written by Python (it shows up as a real open task in Tasks queries).
3. `COMPOSE_REASONING_EFFORT=low` by default (works on gpt-6-luna; set empty
   for deployments that reject the parameter).
4. Link notes gain a `## Captures` section with one `[[YYYYMMDD]]` line per
   share (and the comment, if any).
5. `ENRICHMENT_ENABLED=false` now means "store verbatim, no model call".
6. Questions are not queued for retry; captures are.
