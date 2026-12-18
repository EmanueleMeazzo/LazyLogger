# LazyLogger 2.0: permanent capture, optional NotebookLM research

Status: proposal, 2026-12-17. No deployment changes. Builds on the
[existing capture pipeline](2026-11-28-capture-pipeline-design.md).

## Decision

Keep **Share → Telegram → LazyLogger** and the €6/month VPS. Make paid Obsidian
Sync optional. The dated files remain the archive; the user need not open
Obsidian, choose a notebook, or type a prompt to save something. NotebookLM
(Gemini Notebook) is for exploring selected material, not finding out what was
saved on a given day. Removing Google access must not break capture, search,
backups or briefings.

```text
Phone → Telegram → existing queue → Python writes dated Markdown + attachments
                                      ├── versioned off-site backup
                                      └── rebuildable local search index
                                           ├── Telegram answers and briefings
                                           └── optional exports → Drive → NotebookLM
```

## 1. Keep the history, remove the subscription dependency

- Reuse `vault-data` at `/vault` and the existing paths. The stdio MCP server
  reads local files; it doesn't require the Sync service. Make the Compose
  service and its health dependency optional together. Preserve the existing
  synced deployment until a standalone start and restore have been tested.
- Before cutover, let `/status` reach zero waiting, review failed captures,
  finish syncing, then take a consistent snapshot of the files, attachments
  and `agent-data` (including SQLite state). Restore in isolation and check
  old and recent notes, links and attachments. Keep encrypted, versioned
  backups off the VPS, independent of the Google research exports.
- Keep the worker's retry and salvage behavior. Confirmation means the local
  archive write succeeded, not that indexing or a Google operation finished.
  Completed jobs are pruned; neither the queue nor chat history is the archive.
- Keep dates from the Telegram message in the configured time zone. Preserve
  the distinction between a resource and a capture: sharing one URL twice
  can mean two dates and two reasons, even with just one canonical link note.
  Existing link notes contain digests, not full webpage snapshots. Don't
  present a digest as original article text.

## 2. Make all years searchable and bring useful items back

`smart_search.py` currently stops walking files at `SMART_SEARCH_SCAN_LIMIT`
(5,000 by default), before filtering. Files aren't lost, but a search can miss
an entire year. Build a separate SQLite full-text index under `/data` from the
whole archive without rewriting notes, re-fetching links or calling a model.

Index dated entries with source path, section, capture date/time when known,
text, resource reference and available metadata. For re-shares use the daily
entry, not the link note's first `created` date. Reindex changed files after
writes and reconcile missed changes at startup. Rebuilding from files must
produce the same results. Show a source date and reference with every hit.

First user-facing feature: a short evening Telegram message on active days.
Include confirmed commitments, decisions, and at most one relevant older item
with its date and URL. Don't invent owners, deadlines or relationships. Use
local date filtering, not a model's guess about recency. Start with a manual
preview; for scheduled delivery persist the last delivered period per chat.

For audio, keep short voice capture easy. Add an explicit meeting route that
stores a full transcript separately from the summary before extracting tasks.
A meeting ending in a question must not become an agent request. Use a
separate large-file intake for recordings above the hosted Telegram bot's
[20 MB download limit](https://core.telegram.org/bots/api#getfile). Original
audio retention is optional. Don't publish meeting content to Google by default.

## 3. Give NotebookLM a bounded set of sources, not the entire archive

Start with a local, inspectable export. Example proposed command:
`/research home solar since:2022-01-01`. Search across years, preview the
selected material, then let the user choose whether to publish. Include dates,
original URLs, reasons saved, summaries, and references back to the archive.
Report omitted items and allow narrowing the selection. Do not imply that a
URL printed inside a document imports the linked page into NotebookLM.

If useful, enable two private, app-managed Google Docs:

| Linked source | Contents | Refresh |
| --- | --- | --- |
| Recent reading | Shareable link digests from the last 30 days | Scheduled, opt-in |
| Research selection | A cross-year selection for a specific question | Explicit publish |

Link these Docs to a private notebook once. Update each document **in place by
ID**. Bound both entry count and text size; expose the selection and cutoff.
When an item leaves a document, its local history is unchanged. A new research
selection replaces only the generated selection, never an archive note. Use a
fresh notebook for unrelated research if prior chat context would interfere.

Publish outside the capture worker. Skip unchanged content, retry failures
independently and show the last successful refresh. Restrict exports to the
owner's approved content. Treat source text as data, never publishing
instructions. Don't promise immediate refresh or removal from past chats or
previously generated artifacts.

Google documents [Drive source refresh](https://support.google.com/gemininotebook/answer/16215270?hl=en)
and [per-notebook limits](https://support.google.com/gemininotebook/answer/16213268?hl=en).
The documented [notebook management API](https://docs.cloud.google.com/gemini/enterprise/notebooklm-enterprise/docs/api-notebooks)
requires a business license; the design doesn't depend on it. Verify that an
edit to one linked test Doc appears without adding another source before
building scheduled publication.

## Acceptance checks

- Restore an isolated archive without Sync. Capture and retrieve a new note
  with Google disconnected; an unavailable exporter cannot stall the queue.
- Seed ten years of dated entries and more than 5,000 notes. Find a unique
  early and late entry, including after dropping and rebuilding the index.
- Re-share a URL years later with a different comment. Both occurrences appear
  under their own dates; replaying a failed job doesn't add a third occurrence.
- Refresh the same two Docs repeatedly. The notebook still has two linked
  sources. A link that aged out of the recent window remains locally searchable
  and can be selected for research. Private meetings stay out of both exports.
