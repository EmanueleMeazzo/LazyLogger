# Running LazyLogger without Obsidian Sync

New install: set `COMPOSE_FILE=compose.standalone.yml` in the root `.env` and
follow the normal launch instructions. No Obsidian account is needed. **For an
existing installation, don't switch until the recovery check below passes.**
Except for the desktop launcher, commands here run on the Docker host, in the original project directory.
A local test and a live deployment must never poll the same Telegram bot.

## Guided migration from a Linux desktop

`deploy.py` is for a **one-time migration**, not a routine updater. Only use it
for an existing healthy, default-named synced stack on a trusted Docker host
with Python 3.12+, systemd, Compose v2.20+ and a previously verified OpenSSH
host key. Run `python3 ops/deploy.py operator@host` from a visible local terminal
using the server administrator (needs root on that host). It does not attach to
an existing shell, modify SSH access, or prompt for passwords itself. Press
**Enter** when ready to start the connection; sign in only at OpenSSH's prompt.
After staging and preflight, approve rclone in your browser. If the desktop
browser doesn't launch, use the local link in the same terminal while it's open.
An SSH exit of 255 before staging means Google consent never started. Start a
fresh run instead of reusing an old authorization link. The
SSH connection carries rclone's temporary Google callback on loopback port
53682 only. No interactive credentials belong in this repository or chat.

This path **replaces** manual steps 1–3 below and the manual timer install. It
leaves the existing checkout and `.env` in place. The release has a symlink to
that `.env`; do not remove or move the original. It uses the original Compose
project, agent-data and vault-data, pins the old image for rollback and stops
Sync without deleting it. A failed pre-migration check prevents switching.
Health, search or snapshot verification failure after switching triggers a
restart with the original checkout and image. Keep the window open until exit.
Don't cancel Sync before verifying a real capture from your phone.

- Active standalone release: `/opt/lazylogger-v2/current`. Use this directory
  and `docker compose -f compose.yaml` when managing the deployed release.
  Using the old checkout's `up` command would launch the previous services.
- Backup destination: `LazyLogger-Backups/restic` on the approved Google
  account. The private server-side rclone config uses `drive.file`, not broad
  Drive access. Keep the same Google account and rclone OAuth client when
  recovering: `drive.file` access is tied to that client.
- Backup service: `lazylogger-backup.timer` at 04:15 **server local time**.
  Its private environment is `/etc/lazylogger-v2/backup.env`; the checksum-
  pinned tools live under `/opt/lazylogger-v2/bin`. Schedule retention
  separately; no snapshots are pruned automatically. Monitor service failures.
- New recovery password: `~/.local/share/lazylogger/recovery-<release>.key`
  **on the desktop that ran the successful initial repository creation**. Store
  an independent copy offline, separate from Drive and the VPS. Keep the key
  for the first repository even if a subsequent release retries activation.
  Don't upload it to Drive. If the server is lost, configure a new rclone Drive
  remote named `lazylogger` with the same account/client, point Restic at
  `rclone:lazylogger:LazyLogger-Backups/restic` with that password file and use
  `ops/archive.py verify` or `restore` as described below. Back up the original
  application `.env` separately in your own password manager.
- A private 19:00 recap is enabled only with exactly one authorized numeric
  Telegram user, using the app's existing time zone. No Google notebook or
  share link is created. This initial migration uploads encrypted snapshots only.
  Use the optional second step below for a readable library.

## Readable Google Drive and nightly ZIPs

Optional second step **after** the guided standalone migration: on the same
Linux desktop, run `python3 ops/deploy.py --drive operator@host` with your VPS
administrator login. Press Enter when ready; authenticate only at the OpenSSH
prompt. This uses the existing `drive.file` authorization without a browser,
uploads only deployment code, and does not restart the agent. It expects an
active `lazylogger-backup.timer` and a new, unused `LazyLogger` destination.

- **`My Drive/LazyLogger/`** is a generated, **one-way** reading copy, not
  an editing interface. `<year>/<month>/YYYYMMDD.md` is grouped under
  `Daily Notes/`; other Markdown notes (including full meeting transcripts)
  keep their paths. Captured files in the configured attachments directory
  are included. Hidden paths, symbolic links, known key/config/database
  extensions, and the entire bot data volume are excluded. Only publish to a
  trusted private account: note and attachment contents are **not redacted**.
  Google can process the files. Do not share the generated folders.
- **`My Drive/LazyLogger/Knowledge/`** contains native Google Docs. Attach
  them once using NotebookLM's **Add sources → Google Drive**. In Gemini,
  enable Google Workspace/Drive for the same account and ask about the Docs
  by name. Refresh sources if an app still shows an older version. The
  publisher updates the same document IDs. It does not create a notebook,
  require an enterprise API, or change your Google app settings.
- **Recent Reading**, **Recent Notes** and **Meeting Minutes** cover 30 local
  calendar days. **Weekly Review** covers seven, including today. **Open
  Tasks** uses the task index. Selections are bounded (500 entries or 180k
  body characters per Doc); full transcripts and quoted originals are not
  included in those selections. See the dated files for complete records.
- `lazylogger-drive@publish.timer` checks for changes about two minutes after
  the previous run. It skips unchanged generations, updates files but never
  propagates deletions. Remote edits may be overwritten. Don't move or rename
  generated Docs. The bot does not wait for Drive.
- **`My Drive/LazyLogger-Backups/<UTC timestamp>-<suffix>.zip`** is a
  full content snapshot. At **04:15 server time** `lazylogger-drive@zip.timer`
  creates a new ZIP, verifies its uncompressed bytes against staged files,
  downloads the upload and compares SHA-256. No password, Restic, or other
  special restore tool is needed. Download a chosen ZIP, extract into a fresh
  folder and inspect `vault/` (original relative paths) before restoring to
  an empty vault volume. Do not overwrite an active volume. There is **no
  automatic pruning**: monitor Drive capacity. Allow local scratch space for
  one vault copy and two full ZIPs.

New ZIPs recover **content only**, not queued updates, conversation history,
application configuration, or credentials. The old encrypted Restic snapshots
remain under `LazyLogger-Backups/restic/`. Keep their original recovery key if
those earlier backups matter. The new schedule replaces the Restic timer
only after verifying the ZIP, file copies, five Docs and both timers.
Installation failure may leave partial Drive copies. No remote objects are
removed on rollback. If the previous installer exited before enabling the
new timers, use the same `--drive` launcher again. Keep the publisher state
and the existing folders in place. The installer checks ownership and folder
IDs, rechecks the earlier ZIP when a byte-identical copy exists from today
(UTC), and copies only files differing by checksum. Drive throttling on reads
is retried with increasing delays. Final Doc identity checks are limited to
`Knowledge/`; uploads still check the entire destination tree first.
For service failures check `journalctl -u
lazylogger-drive@publish.service -u lazylogger-drive@zip.service` on the VPS.
State (folder IDs, Doc IDs and change hashes only) lives outside the repo
under `/etc/lazylogger-v2/drive-state.json`. The publisher release is
`/opt/lazylogger-v2/drive`, independent of `current`. To return to the prior
schedule, first enable and start `lazylogger-backup.timer`, then disable and
stop the two Drive timers. Existing Drive copies are unaffected.

## 1. Prepare recovery storage

Use Docker Compose v2 or newer, Linux with Python 3.10+ and the [Restic CLI](https://restic.readthedocs.io/en/stable/020_installation.html)
(tested with 0.20.0). Choose a **dedicated off-host repository**, e.g. on a
backup server or object storage. A folder on the VPS alone won't protect
your archive if you lose that server. Keep an independent copy of the Restic
password and the app configuration in a password manager. Neither the project's
`.env` nor the `obsidian-config` login volume is included in these snapshots.

Set the following in a private host environment, **outside this checkout**:

- `RESTIC_REPOSITORY`: the backup destination, e.g. `sftp:backup-host:/backups/lazylogger`.
- `RESTIC_PASSWORD_FILE`: absolute path to a private file containing the repository
  password. Never paste it in chat, use the app's `.env`, or store it with the backup.
- Any additional settings [required by the destination](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html).
- `COMPOSE_PROJECT_NAME` if the original stack used a custom `-p` name.
- Optional: `TMPDIR` on a private, local disk **outside** both volumes with
  space for an uncompressed copy of `/vault` and `/data`. The staging copy is
  plaintext while the command runs. Don't place it on the backup destination.

Make the repository accessible non-interactively to the backup service account.
For a **new, empty** destination only, initialize it once with `restic init`.
For an existing destination use `restic snapshots` to confirm access instead.

## 2. Snapshot and verify before switching

Copy the updated code into the existing checkout without recreating any
containers yet. Check that `docker compose ps -a` shows the **existing** agent,
`/status` reports zero waiting jobs, and investigate any failures. Let Sync
finish, then pause edits from other devices until the cutover is complete.

```sh
docker compose ps -a
docker compose config --volumes
docker compose -f compose.standalone.yml build agent
python3 ops/archive.py backup
restic snapshots --tag lazylogger
python3 ops/archive.py verify
```

`backup` first checks Restic access, then briefly stops the running writers,
copies `/vault` and `/data` from the existing agent container, and restarts
only services that were running, even if the copy fails. Upload occurs after
restart. Telegram queues new messages during short stops. Run off-peak and
allow time for the size of your vault. The first snapshot requires an
existing Markdown note and both nonempty SQLite databases.

`python3 ops/archive.py checked-backup` performs both steps for the new snapshot
ID, comparing the restored files against the staged files by SHA-256 (not
SQLite's rebuildable shared-memory files). Allow room for **two** plaintext
copies when running it, including during the guided migration.

`verify` actually restores the latest tagged snapshot to a temporary directory,
verifies the restored content with Restic, checks that Markdown is present,
and runs SQLite `quick_check` on the queue and checkpointer. It never writes
into the live volumes. **Also** inspect a specific snapshot before cutover:

```sh
# Use a real snapshot ID and a private, nonexistent destination, not a live volume.
python3 ops/archive.py restore --snapshot SNAPSHOT_ID --target /srv/lazylogger-recovery-test
```

Check `vault/` for an old and recent daily note, a link digest, and an attachment
against the original. The restored `data/` includes SQLite, any sidecars, and
briefing state. The `knowledge.sqlite` cache can be regenerated. Remove the
plaintext test copy after verifying it. In a disaster, restore into a new
directory first, provision **empty** replacement volumes with no writers,
then copy `vault/.` and `data/.` into their respective volumes before starting
the agent. Restore the app configuration separately. Never merge an old SQLite
database into a running stack.

## 3. Switch and verify

Keep the same Compose project name and volume names. Don't use `down -v`,
`--remove-orphans` or a second bot instance. Use an unchanged `.env` up to this
point, then:

```sh
# Both writers must finish on the original project.
docker compose -f docker-compose.yml stop agent obsidian-sync
# In the existing .env set exactly: COMPOSE_FILE=compose.standalone.yml
# Keep the existing project name, bot credentials, user IDs and database paths.
docker compose config --services    # agent only
docker compose config --volumes     # vault-data and agent-data
docker compose up -d --wait --wait-timeout 180
docker compose ps
```

An orphan warning about the **stopped** Sync container is expected. If an
exported shell variable or automation sets `COMPOSE_FILE` or passes `-f`,
ensure it also selects standalone. Check `/status`, read a known old note,
save a test link, and check `/brief`, `/research <topic>` and `/search` in
Telegram. Take and verify another snapshot. Leave the old Sync service and
`obsidian-config` volume in place until satisfied. Obsidian devices will no
longer receive new writes, and changes on those devices will not reach the bot.
Only consider cancelling paid Sync after testing both data recovery and capture.

**Rollback:** stop the standalone agent, remove `COMPOSE_FILE=compose.standalone.yml`
from `.env`, then run `docker compose -f docker-compose.yml up -d --wait --wait-timeout 240`.
This reuses the same data and restarts Sync; it does not overwrite newer notes
with a backup. Resolve any edits made elsewhere before re-enabling Sync.

## Optional nightly backups

First test a manual backup and restore. For a systemd host, review the sample
units in `ops/` and adjust `WorkingDirectory` to the actual trusted checkout.
The service runs as root by default; keep that checkout writable only by the
operator, or select a dedicated user with Docker and Restic access. Use a
private `/etc/lazylogger/backup.env` (mode `0600`) containing the same backup
settings as above, `KEY=value` per line, with no `export`. Use absolute paths.
Set `OnCalendar` to a quiet hour in **host local time** (default 04:15).

```sh
sudo install -m 0644 ops/lazylogger-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start lazylogger-backup.service
sudo systemctl status lazylogger-backup.service
sudo systemctl enable --now lazylogger-backup.timer
systemctl list-timers lazylogger-backup.timer
```

Check service failures and repository space regularly. Snapshots accumulate:
the script never prunes them. Define a retention policy separately and run
`verify` periodically. No timer is activated just by updating the code.
