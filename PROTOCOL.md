# muse-um — Wire Protocol & Contracts (single source of truth)

All components (Relay, Panel, muse-client, hooks, tests) MUST follow this file.
The user guide (`~/workspace/user/files/huong-dan-muse-um-nhieu-tai-khoan.md`)
describes behaviour; this file defines the exact wire format so independently
written parts interoperate. Do NOT invent other message types or field names.

## 0. Transport

- Relay listens on port **8000**. HTTP and WebSocket share the port.
  Use `websockets.serve(..., max_size=1_048_576)` with a `process_request`
  hook for HTTP. WebSocket frame limit is **1_048_576 bytes (1 MB)** — never
  send a larger frame; large files use 256 KB chunks (see §7).
- The client uses `MUSE_UM_RELAY_URL` when set, otherwise the Relay URL
  from connection setup. If neither is available, report
  `MUSE_UM_RELAY_URL is not set`. Never silently default to 127.0.0.1.
  The HTTP(S) URL is converted to ws(s) by replacing the scheme
  (`http` → `ws`, `https` → `wss`).
- Relay bind: `RELAY_HOST` env, default `127.0.0.1`. Only loopback and
  Tailscale IPv4/IPv6 addresses are accepted; no wildcard/public bind.

## 1. IDs (all generated live with `secrets`; never hard-code examples)

| Value | Format |
|---|---|
| account_id | `acc_` + 16 hex chars (`secrets.token_hex(8)`) |
| room_id | `room_conn_` + 16 hex chars |
| session_id | `ses_` + 16 hex chars |
| root_id | `root_` + 8 hex chars |
| message_id | `msg_` + 16 hex chars |
| pair code | 8 chars from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789` (no 0/O/1/I) |
| login token | `secrets.token_urlsafe(32)` (≈43 chars) |

## 2. JSON envelope (every WebSocket message)

```json
{"type": "<type>", "id": "<client-chosen request id, string>", ...fields}
```

Responses echo the request `id`:
- success: `{"type": "<type>_result", "id": ..., ...}`
- error: `{"type": "error", "id": ..., "code": "<CODE>", "message": "<text>"}`

Error codes: `BAD_MESSAGE`, `APP_OFFLINE`, `TASK_NOT_FOUND`,
`AUTH_REQUIRED`, `NOT_FOUND`, `FORBIDDEN`, `STATE_UNAVAILABLE`.
Server pushes (no `id`): `{"type": "room_message", "room_id": ...,
"message": {...}}`.

## 3. Relay state

- `accounts`: account_id → `{name, token_hashes}` (SHA-256 of random
  login tokens; no plaintext login tokens on the Relay's disk).
- `rooms`: room_id → `{name, members: set[account_id], messages: [msg...]}`
  msg = `{id, room_id, author_account_id, author_name, text,
  reply_to: <message_id|null>, ts: <epoch float>}`
- `pair_codes`: code → `{account_id, expires_at (epoch, +300s), used: bool}`
- `sessions`: session_id → `{account_id}`
- `panel`: at most one Panel WS connection, with `root_id` and `root_dir`.

Accounts and rooms load on startup from `RELAY_STATE_FILE` (default:
`relay-state.json` at the checkout root). Changes are written atomically
before a success response; failed writes return `STATE_UNAVAILABLE` (HTTP
500 for HTTP mutations). Use one Relay per state file. A room retains the
newest `RELAY_HISTORY_LIMIT` messages (default 5000), in chronological order.
A room message holds at most `RELAY_MAX_MESSAGE_CHARS` characters
(default 32768), so a long report fits in one message.
Pair codes, live sessions and Panel roots are not persisted.

Snapshot version 2 adds `role` (`owner`, `admin`, `member`), `revoked`
and `created_at` (epoch seconds or null) to accounts. Version 1 accounts
migrate as members with their existing tokens. Startup leaves the file
unchanged; the first write preserves it as `<state-file>.v1.bak`
without overwriting an existing backup. Each room tracks
`last_seq`, a monotonically increasing counter not affected by trimming,
and the per-account `acks` and `idempotency` indexes. Migration numbers
retained messages from 1 in chronological order. The append-only
`audit` list includes action, actor/target IDs and timestamp, never
tokens or pair codes. It retains the latest `RELAY_AUDIT_LIMIT` events
(default 5000). Legacy anonymous HTTP administration has no actor ID.

Pairing issues a fresh token and can recover an account after `close`.
The latest `RELAY_MAX_TOKENS_PER_ACCOUNT` tokens (default 5) stay valid;
the oldest is revoked on overflow. Internally each token has a stable
ID derived separately from its hash, allowing a token to be identified
without exposing the credential or its stored hash.

## 4. Client → Relay messages

| type | fields | result |
|---|---|---|
| `pair` | `code` | `{account_id, account_name, token}` — code is one-time, 5 min expiry; invalid/expired/used → `BAD_MESSAGE`. Redeeming a code issues a fresh token; older tokens are subject to the account cap above. |
| `login` | `token`, `via_account_login` (bool), optional `daemon` (bool) | `{session_id, account_id, account_name, via_account_login}`. Requires Panel online, else `APP_OFFLINE`. Unknown token → `AUTH_REQUIRED`. Only daemon clients send `daemon: true`; it describes presence, not permissions. |
| `room_create` | `name` (optional) | `{room_id}` |
| `room_invite` | `room_id`, `account_id` | `{ok: true}` — `NOT_FOUND` if room/account unknown. |
| `room_join` | `room_id` | `{room_id, members: [{account_id, name}]}` — session joins the room; required before posting. |
| `room_post` | `room_id`, `text` | `{message_id}` — broadcast `room_message` to all joined sessions. Must have joined → else `BAD_MESSAGE`. |
| `room_reply` | `room_id`, `reply_to`, `text` | `{message_id}` — `reply_to` MUST still exist in the room's retained history, else `BAD_MESSAGE`. |
| `room_list` | `room_id`, `limit` | `{messages: [...]}` — **OLDEST `limit` retained messages** (first N chronologically), NOT the newest. |
| `room_members` | `room_id` | `{members: [{account_id, name}]}` |
| `invoke` | `root_id`, `tool`, `args` (object) | See §6. |
| `close` | — | `{ok: true}` — destroys the session and revokes all login tokens for the account, including after a Relay restart. Client must never call this on a live session. |
| `ping` | — | `{type: "pong"}` (result type is `pong`, not `ping_result`). |

Task API: any `task_*` type → error `TASK_NOT_FOUND` (the group locks
work via room messages, never the Task API).

## 5. Panel → Relay messages

- `hello` `{root_dir, name}` → result `{root_id}`. Registers (or replaces)
  the Panel connection and mints a fresh `root_id`. A new hello after a
  restart therefore invalidates the old root_id.
- `invoke_result` `{invoke_id, ok: bool, result: <any>|null,
  error: <string>|null, code: <string>|null}` — answer to a forwarded
  invoke. The Panel includes `code` (e.g. `FORBIDDEN`, `BAD_MESSAGE`)
  on failures; the Relay preserves it and attaches `id` = the original
  invoke request id. ALL tool failures use this one shape
  (`ok: false` + `error` + `code`); the `{"type":"error"}` shape is
  reserved for envelope/transport-level failures (root mismatch,
  APP_OFFLINE, AUTH_REQUIRED, …). The Relay does NOT pre-validate tool
  args (e.g. write_file mode) — the Panel validates and reports.
- Relay → Panel: `invoke_request` `{type:"invoke_request",
  invoke_id, tool, args, root_id, account_id}`.
- If a client `invoke` arrives with no Panel connected → error
  `APP_OFFLINE`. Same for `login` (Relay requires Panel online).

## 6. Invoke

- Relay checks `root_id` against the currently open root:
  - mismatch → error `BAD_MESSAGE` with the EXACT message:
    `root_id '<given>' does not match the open root '<current>'`
    (client parses the current root from this message and retries once).
  - no root open → error `APP_OFFLINE`.
- Panel executes the tool inside `root_dir` (sandbox, §8) and replies
  `invoke_result`. Relay forwards the outcome as `invoke_result`
  `{ok, result}` or `{"type":"error","code":"BAD_MESSAGE","message":...}`.
- The 14 tools: `list_dir`, `read_file`, `file_info`, `search`,
  `write_file`, `edit_file`, `create_dir`, `copy_file`, `move_file`,
  `rename`, `delete_file`, `run_command`, `cancel_command`,
  `organise_preview`.
- `write_file` args REQUIRE `mode`: `create` | `overwrite` | `append`.
  Missing/invalid mode → error `BAD_MESSAGE`.
- `read_file` args: `{path, offset=0, length=null, encoding="text"|"base64"}`
  — byte-range reads; `base64` for binary.
- `run_command` args: `{command, id?}` — runs via PowerShell on Windows,
  `sh -c` fallback on Linux; returns `{id, stdout, stderr, returncode}`.
  A command still running after 5 s returns immediately with
  `{id, status:"running"}` and keeps running in the background.
  Poll it with `run_command` `{id}` and NO `command` field: returns
  `{id, status:"running"}` while going, or the stored finished result
  once done.
- `cancel_command` args: `{id}` — kills the tracked command.
- `organise_preview` args: `{path="."}` — returns a plan grouping files by
  extension; makes NO changes.

## 7. Chunked file transfer (256 KB chunks, 1 MB frame limit)

Upload (`invoke --tool write_file --chunked-file <local-path>`):
1. client → Relay → Panel: `chunked_upload_start`
   `{upload_id, tool:"write_file", args:{path, mode}, total_chunks,
   total_size, sha256}` (args WITHOUT file content).
2. per chunk `chunked_upload_chunk` `{upload_id, index, data_base64}`
   (256 KiB raw per chunk → ≈342 KiB base64, under the 1 MB frame limit).
3. client → `chunked_upload_end` `{upload_id}` → Panel assembles, verifies
   SHA-256, writes the file, replies `invoke_result` for the upload_id.
If the start frame includes `progress_acks: true`, the Panel acknowledges
a successful start and each accepted chunk with `chunked_upload_ack`.
Opted-in clients wait for each acknowledgment with a separate inactivity
timeout. Without opt-in, the only successful reply is the final
`invoke_result`, correlated to the start frame's request ID.
Read-back of large files: repeated `read_file` calls with `offset`/`length`,
concatenate, verify SHA-256 client-side.

## 8. Invoke sandbox (Panel side)

- `root_dir` is configured in the Panel (`MUSE_UM_ROOT_DIR` env, default
  `<repo>/demo-root`).
- REJECT absolute paths and any path containing `..` (after normalisation
  AND after resolving symlinks the target MUST stay inside `root_dir`).
- Violation → error `FORBIDDEN` with message `path escapes sandbox`.

## 9. Relay HTTP API

- `GET /health` → 200 `{"status":"ok","panel_online":bool,
  "accounts":n,"rooms":n}`.
- `GET /` → room UI `index.html`; `GET /static/<file>` → static assets.
- `POST /api/session` accepts either `{code}` or `{token}`, returns an
  HttpOnly, SameSite=Strict session cookie (Secure by default). A browser's
  POST must have the configured Origin. `POST /api/logout` revokes the
  session. Non-browser HTTP clients may use `Authorization: Bearer <token>`.
- Account, pair and room administration requires owner/admin (401 without
  credentials; 403 without the role). Only the owner can create an admin.
- `POST /api/accounts` `{name, role?}` → `{account_id, name, token, role}`
  (token shown ONCE; the UI must tell the operator to copy it now).
- `GET /api/accounts` → `[{account_id, name, role, revoked}]` (never tokens).
- `POST /api/pair` `{account_id, ttl_seconds?, replace_existing?}` →
  `{code, expires_in}`. The default is 300 seconds; administrators may
  request up to 1800 seconds. Set `replace_existing: true` to invalidate all
  outstanding codes for that account without revoking any issued credentials.
  Codes are single-use; the Relay keeps only their keyed hashes in memory.
- `GET /api/rooms` lists rooms the requesting account belongs to.
  Owner/admin may use `?scope=all` to list all room IDs and names for invitations.
- `POST /api/rooms` `{name, member_ids?}` → `{room_id}`.
- `POST /api/rooms/<room_id>/invite` `{account_id}` → `{ok:true}`.
- `POST /api/revoke` accepts `{account_id, token_id?}`. List token IDs
  with `GET /api/tokens?account_id=...` (never returns tokens or hashes).
- Members of a room may read `GET /api/rooms/<id>/members` and
  `GET /api/rooms/<id>/messages` (latest page). Use exclusive
  `before_seq` for older pages or exclusive `since_seq` for new messages;
  `limit` defaults to 50. Messages within a page are in ascending order.
  The page includes `first_seq`, `next_seq`, `last_seq`, `ack_seq`, and
  `reply_context` when a reply's parent is still retained.
  `POST /api/rooms/<id>/ack` with `{seq}` advances the persisted ack.
  `POST /api/rooms/<id>/messages` with `{text, reply_to?, idempotency_key}`
  returns `{id, seq}` and does not duplicate a retry with the same key.
- `GET /api/status` → `{panel_online}` (no root_id or token).

## 10. Client local state (`~/.cache/muse-um/`, or `$MUSE_UM_STATE_DIR`)

- `account.token` — login token encrypted with Fernet
  (`tools/muse_client/token_crypto.py`); key in `token-key` (0600 perms).
  Never print the token; never write it to a plain file.
- `session.json` — `{session_id, account_id, room_id, relay_url}`.
- `room-queue.jsonl` — one JSON message per line, appended by the daemon
  (or `room sync`) in room sequence order for both live and missed
  messages NOT authored by self. `room list` falls back to this file
  when offline (or with `--local`).
- `room-cursors.json` — the last locally delivered sequence per account
  and room. The daemon advances it only after writing the queue page.
  Browser acknowledgments do not advance this local cursor.
- `daemon.sock` — Unix socket for CLI ↔ daemon JSON requests
  `{command, ...}` → `{ok, ...}` / `{ok:false, error}`.
- `daemon.pid`, `daemon.log`, `daemon-status.json`.
- `root-id` (plain file, 0600) — last known root_id, updated whenever an
  invoke succeeds or a BAD_MESSAGE reveals a new root. Root-id is
  sensitive: never print it in logs/chat/room.

## 11. Client CLI (exact commands; run as
`python -m tools.muse_client <cmd>` from the repo root)

- `pair` — prompts for an 8-character code without echo and saves the
  encrypted token. `--code <8-char>` remains available for automation.
- `login` — token ONLY from env `MUSE_UM_ACCOUNT_TOKEN` (never a CLI
  flag); saves encrypted token + session.
- `daemon start|stop|status` — start spawns the background daemon
  (nohup, own log); status prints `daemon: running|stopped`,
  `connected`, `room_joined`, `session`, `room_members`,
  `pending_room_messages`, `root_id` (may be "" even when a root works —
  the real check is a live invoke, §8.3 of the guide).
  JSON status includes PID, heartbeat timestamp and age, liveness, and
  room catch-up readiness. A dead PID, expired heartbeat, or unavailable
  socket overrides saved connection/readiness flags. The daemon writes
  its heartbeat every 10s; it expires after 35s by default.
- `room post --text <t>` — via daemon; prints `post_id`.
- `room reply --id <msg> --text <t>` — via daemon; IDs outside the
  retained history fail with `BAD_MESSAGE`.
- `room list --limit N [--since-seq S] [--local]` — fetches live room
  history (including own messages) via the daemon (or direct WS if the
  daemon is down), returning N OLDEST retained messages (or messages
  with `seq > S`). Falls back to `room-queue.jsonl` with a stderr
  warning when offline; pass `--local` to read the local queue only.
- `room sync [--json]` — syncs missed foreign messages by `seq` into
  `room-queue.jsonl` and advances `room-cursors.json` via the daemon
  (or direct WS if the daemon is down).
- `room create --name <n>` / `room join --room-id <id>` /
  `room invite --room-id <id> --account-id <id>` — via daemon (or direct
  WS if daemon is down; prefer daemon).
- `invoke --tool <t> --args '<JSON>' [--root-id <id>] [--chunked-file <path>]`
  — if `--root-id` is omitted, use the stored root-id; on BAD_MESSAGE
  root mismatch, parse the new root from the message, retry ONCE, update
  the stored root-id. When no root-id is stored yet, the client probes
  with the dummy id `root_00000000`: the Relay answers BAD_MESSAGE
  naming the open root and the retry picks it up (first-invoke
  bootstrap). `--chunked-file` is only valid with
  `--tool write_file` and its `--args` must contain `path` and `mode`.
- `room create` also joins the creator to the room locally, so
  `room post` works right after `room create` without an extra
  `room join`.
- Daemon auto-login: on start, if a saved encrypted token exists, log in
  with `via_account_login: true`; re-join the saved room if present.

## 12. Hooks

- `hooks/muse-room-watch.sh` — poll every 5s (a loop or a cron/scheduler
  entry calling it). When `account.token` exists,
  runs `room sync` (or live `room list` under `--dry-run`) before
  scanning `room-queue.jsonl` so a stale local queue cannot suppress
  wake-ups. If live sync fails, skip waking on that scan. Computes new
  message IDs not authored by self, updates the
  seen-state JSON file with the FIXED formula (keep time order, NO
  `unique`):
  `($seen + ($ids | map(select(. as $id | $seen | index($id) | not)))) | .[-200:]`
  The script MUST contain a comment warning never to replace this with
  `unique` (jq `unique` sorts alphabetically and drops low hex IDs,
  causing repeat wake-ups — guide §9.2). If new foreign messages exist,
  print `WAKE <message-id...>` (and exit 0); else stay silent.
  State file: `~/.cache/muse-um/room-watch-state.json`.
- `hooks/muse-daemon-watch.sh` — every 60s: run `daemon status --json`;
  run recovery (§13) for a dead PID, expired heartbeat or unavailable
  socket. A live daemon retries the Relay itself.
- `hooks/recover-daemon.sh` — the recovery procedure (§13).
- Use `--loop` to apply the built-in cadence, with optional overrides
  `MUSE_UM_ROOM_WATCH_INTERVAL_S` and `MUSE_UM_DAEMON_WATCH_INTERVAL_S`.
  With an external scheduler, configure its one-shot cadence separately.
  Both modes log UTC cycle start, configured interval and measured
  start-to-start interval to `muse-room-watch.log` or
  `muse-daemon-watch.log` under the client state directory.

## 13. Recovery procedure (guide §10)

1. Disable both hooks (touch `~/.cache/muse-um/hooks.disabled`).
2. Run `daemon restart`; an unhealthy session file is backed up before
   relaunch, and restart waits for `connected`, `room_joined` and
   `catchup_complete` over the live socket.
3. Run `room sync` through the restarted daemon before re-enabling wake.
4. Re-enable both hooks (remove the flag file), including on failure.
5. No pair code is needed (saved-account login).

Why restart can still show `room_joined: true` after the session file
was moved away: the daemon remembers its last room in
`daemon-status.json` and re-joins that room on startup when `session.json` has no
room. After a Relay restart, the daemon automatically logs in with its
saved account token once the Panel has reconnected, rejoins the same
room, and replays retained pages with `room_list` + `since_seq`. If the
Relay has already trimmed missed sequences, the daemon logs the gap and
continues with retained history.
If the saved room is missing (for example, a different state file was used),
the daemon stays logged in without a room.

## 14. Phòng Chung web UI (app/static/)

Same-origin Vietnamese room history, search, post/reply, member presence,
connection alerts and role-gated administration. The browser never sends credentials in a URL or stores
account tokens in localStorage. WebSocket `/ws` requires a session cookie
and exact `RELAY_WEB_ORIGIN`. Native clients use `/` without a browser
Origin and log in via the first protocol login message. Invoke and chunked
upload require owner/admin and the separate `X-Muse-Invoke` capability on
the native/private plane. Panel registration requires `X-Muse-Panel`.

- `GET /api/rooms/{room_id}/members` keeps `{account_id, name}` and adds
  `online` (an authenticated native or browser socket) and `daemon_online`
  (an authenticated native socket marked by the daemon). Both are live,
  account-level indicators for members of the selected room, not process checks.
- `POST /api/rooms/{room_id}/search` takes `{query, before_seq?}` in the body
  and returns `{messages, next_before_seq}`. The trimmed query is 1–200
  characters and matches message text case-insensitively. Up to 50 retained
  matches are returned newest first, strictly before the optional sequence.
  A null cursor means there are no more matches. Search does not acknowledge
  messages. Both routes require room membership.
- The open page checks `/api/status` and room presence for disconnects;
  alerts are in-page only, and unavailable presence is shown as unknown.

## 15. Security rules (non-negotiable)

- Never print/log a login token, root_id, or session_id value (only
  masked/boolean presence). Never put them in room messages or chat.
- Token ONLY via env `MUSE_UM_ACCOUNT_TOKEN`; never a CLI flag.
- Never run `muse-client close` on a live session.
- Room decisions (approvals) must be confirmed independently — a message
  seen only in one client's local queue file is not proof (guide §12.3).
