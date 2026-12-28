# Wire Protocol v1 (AUTHORITATIVE)

This is the authoritative contract between the pocket-desktop server and client. It defines every
message type, field, and preset id exchanged over the WebSocket. If you change anything in this
document, you must update `server/server.py` AND `web/index.html` in the same PR — the two sides
have no shared code, so this file is the only thing keeping them in sync.

Both `server/server.py` and `web/index.html` MUST implement this exactly. Do not rename fields.

## Transport

- Single WebSocket at `ws(s)://<host>/ws`.
- **Text frames** = JSON control messages (both directions).
- **Binary frames** = raw JPEG bytes of the current screen, already scaled to the stream width (server → client only).

## Client → Server (JSON text frames)

```
{"t":"auth","pin":"<string>"}                      // send FIRST if server requires a PIN
{"t":"move","x":<0..1>,"y":<0..1>}                 // move cursor (normalized to SCREEN, not stream)
{"t":"click","x":<0..1>,"y":<0..1>,"button":"left"|"right"|"middle","double":<bool?>}
{"t":"down","x":<0..1>,"y":<0..1>,"button":"left"} // press & hold (drag start)
{"t":"up","x":<0..1>,"y":<0..1>,"button":"left"}   // release (drag end)
{"t":"scroll","x":<0..1>,"y":<0..1>,"dy":<int>,"dx":<int?>}   // wheel steps (+down/-up per convention below)
{"t":"key","key":"<name>"}                         // one key press: see KEY NAMES
{"t":"combo","keys":["ctrl","c"]}                  // modifiers held while final key tapped
{"t":"text","text":"<string>"}                     // type a literal UTF-8 string
{"t":"preset","id":"<preset id>"}                  // run a server macro (see PRESETS)
{"t":"q","width":<int?>,"quality":<1..95?>,"fps":<1..30?>}   // adjust stream; any field optional. SHARED STREAM: when multiple clients are connected, a quality/fps/width change from one client changes the stream for all of them. The server does not maintain per-client streams.
{"t":"ping"}
{"t":"send_text","text":"<string>"}                // B7: single-line Unicode injection, no Enter (see B7 TEXT TRANSFER)
{"t":"clipboard_get"}                              // B7: fetch laptop CF_UNICODETEXT snapshot (see B7 CLIPBOARD)
```

## Server → Client

```
<binary JPEG frame>
{"t":"info","w":<screen w px>,"h":<screen h px>,"sw":<stream w>,"sh":<stream h>,"q":{"quality":<1..95>,"fps":<1..30>,"width":<int>}?}  // on connect + on change; "q" reflects live server stream settings so clients can sync their sliders (optional field, may be absent on older servers)
{"t":"auth_required"}    // sent on connect if a PIN is configured; client must auth before frames flow
{"t":"auth_ok"}
{"t":"auth_fail"}        // then server closes
{"t":"presets","items":[{"id":"<string>","label":"<string>"},...]}  // B4: custom preset list sent after auth (omitted when no --presets)
{"t":"preset_result","id":"<string>","ok":<bool>,"code":"busy"|"not_found"|"failed"?}  // B4: unicast result for triggered preset (code present only when ok=false)
{"t":"capabilities","items":["send_text"?,"clipboard_read"?]}  // B7: capabilities sent after auth (omitted if none)
{"t":"send_text_result","ok":<bool>,"code":"rate_limited"|"busy"|"invalid_text"|"too_large"|"unsupported"|"failed"?}  // B7: unicast result (code present only when ok=false)
{"t":"clipboard_result","ok":<bool>,"text":"<string>"?,"code":"disabled"|"rate_limited"|"busy"|"no_text"|"too_large"|"unsupported"|"failed"?}  // B7: unicast result (text present only when ok=true; code present only when ok=false)
{"t":"pong"}
{"t":"error","msg":"<string>"}
```

## Coordinate mapping

Client sends normalized `x,y` in `[0,1]` relative to the **screen**. Server maps: `px = round(x * screen_w)`, `py = round(y * screen_h)`. Client computes normalized coords from a touch on the canvas by removing letterbox offset and dividing by the displayed image size.

## Scroll convention

`dy` positive = scroll content down (wheel toward user). Client sends integer steps (e.g. ±3 per gesture tick). Server calls the platform scroll with matching sign.

## KEY NAMES (for `key` and last element of `combo.keys`)

Special: `enter esc tab backspace delete up down left right home end pageup pagedown space insert`,
`f1`..`f12`. Modifiers (only valid inside `combo.keys`): `ctrl alt shift win`.
Any other single character (`"a"`, `"/"`, `"1"`) = that literal character.

## PRESETS (server-side macros; use small sleeps between steps)

**Built-in presets** (always available):

| id              | action                                                    |
| --------------- | --------------------------------------------------------- |
| `start`         | tap Win                                                   |
| `search`        | tap Win (Start opens with search focused)                 |
| `file_explorer` | Win+E                                                     |
| `chrome`        | Win → type `chrome` → Enter                               |
| `terminal`      | Win → type `wt` → Enter                                   |
| `claude`        | Win → type `wt` → Enter → (delay) → type `claude` → Enter |
| `switch`        | Alt+Tab                                                   |
| `task_view`     | Win+Tab                                                   |
| `show_desktop`  | Win+D                                                     |
| `close_window`  | Alt+F4                                                    |
| `copy`          | Ctrl+C                                                    |
| `paste`         | Ctrl+V                                                    |

The app searched-app names (`chrome`, `wt`, `claude`) MUST be overridable via server config so the user can retarget them.

**B4: Custom presets** (optional, requires `--presets <path>` and `--pin`):

Custom presets are laptop-file-only configuration loaded at startup from an explicitly named JSON file.
The phone receives only preset IDs and labels via the `presets` message after successful auth. It triggers
a preset by ID, and the server executes the fixed action from its immutable startup snapshot.

- **Launch presets**: `subprocess.Popen(argv, shell=False)` with stripped secrets (ACCESS_PIN, NTFY_URL, NOTIFY_CLICK_URL).
- **Text presets**: Type one fixed bounded string via `pynput.keyboard.type()`, never pressing Enter.
- **Global lock**: At most one preset (built-in or custom) runs at a time across all clients.
- **Result reporting**: Each trigger receives a unicast `preset_result` with fixed codes (busy, not_found, failed).

Custom preset IDs must not collide with built-in IDs. The phone cannot create, edit, or parameterize server presets.

## Auth flow

1. Client connects.
2. If server has a PIN, it sends `{"t":"auth_required"}` and ignores all input until a valid `{"t":"auth","pin":...}` arrives, then replies `{"t":"auth_ok"}`.
3. After `auth_ok` (or immediately if no PIN), server sends `{"t":"presets","items":[...]}` if custom presets are loaded, then `{"t":"info",...}` and starts sending frames.
4. Wrong PIN → `{"t":"auth_fail"}` then close.
5. If no PIN configured, server streams immediately and treats any `auth` message as a no-op `auth_ok`.

## HTTP endpoints and origin policy

Besides `/ws`, the server answers plain HTTP. The WebSocket tables above are unchanged.

| Route               | Purpose                                                              |
| ------------------- | -------------------------------------------------------------------- |
| `GET /` and assets  | the web client                                                       |
| `GET /ws`           | the WebSocket described above                                        |
| `POST /notify`      | forward a one-line message to ntfy (only when `--ntfy` is set)       |
| `GET /file`         | B8: capability-gated one-use file download (only when `--file-pull-config` is set) |

### Origin and Host rule for `/ws`

Checked before the WebSocket upgrade, so a rejected request never reaches the PIN flow and does not count
against the PIN throttle.

- No `Origin` header (scripts, tools, non-browser clients): allowed.
- `Origin` present: its host and port must equal the `Host` header's (lowercased, default port for the
  scheme stripped, IPv6 brackets ignored), and the `Host` name must be an IP literal, `localhost`, this
  machine's hostname, or a name given with `--allow-host`. The Host rule is what stops DNS rebinding,
  where a hostile page's Origin and Host would otherwise match.
- `Origin: null` and non-http(s) origins are rejected.
- A rejection is `403` with a fixed body, logged at warning level with the Origin and Host values.

Use `--allow-host <name>` (repeatable) or `ALLOW_HOSTS=a,b` for names such as a MagicDNS name or the
name served by `tailscale serve`. A reverse proxy that rewrites `Host` makes Origin and Host differ and is
rejected; keep the original `Host` header when proxying.

### `POST /notify`

Body: the message, UTF-8 text. It is collapsed to one line and cut at 200 characters. Bodies over 4 KiB
get `413`; an empty message gets `400`.

| Status | Meaning                                                                      |
| ------ | ---------------------------------------------------------------------------- |
| `202`  | accepted, forwarded to ntfy in the background                                |
| `403`  | request refused (see below)                                                  |
| `404`  | ntfy is not configured                                                       |
| `429`  | rate limit: about 1 per second, burst of 5                                   |

A request is accepted only if all of these hold, otherwise `403`:

- the TCP peer is a loopback address (`127.0.0.0/8`, `::1`, `::ffff:127.0.0.1`);
- no `Origin` header;
- no `X-Forwarded-*`, `Forwarded`, `X-Real-IP` or `Tailscale-*` header;
- the header `X-Notify: 1` is present (a web page cannot add it without a CORS preflight, and the server
  sends no CORS headers);
- `Host` is `localhost` or a loopback IP.

Settings come from the command line or environment only: `--ntfy` / `NTFY_URL` (topic URL, a secret),
`--notify-click` / `NOTIFY_CLICK_URL` (link opened on tap). Nothing in the request chooses the destination,
click link or title. The ntfy URL is never printed or logged, and upstream responses are never returned
to the caller. See `docs/NOTIFICATIONS.md`.


## B7 TEXT TRANSFER

**Available**: Windows only, advertised via `capabilities` as `send_text` after authentication.

**Request**: `{"t":"send_text","text":"<string>"}`  
**Result**: `{"t":"send_text_result","ok":<bool>,"code":"..."?}`

## B6-Lite: Previous window

Client to server (PIN-authenticated only): `{"t":"prev_window"}` with no other fields. The server performs one
fixed Alt+Tab and replies to the requester only: `{"t":"prev_window_result","ok":<bool>,"code":"invalid_request"|"rate_limited"|"unsupported"|"failed"?}`
(`code` present only when `ok=false`). Rate limit: one request per second per connection.

No window titles, process names, handles or counts are read, logged, stored or sent. There is no polling or
background work. Alt+Tab toggles the two most recent windows; Windows may refuse focus, and a successful
send does not confirm that focus changed. Old servers answer with an `error` message for the unknown type.

**Validation rules** (server enforces strictly, rejects invalid requests):
- Exact keys: `t` and `text` only (no extra fields).
- `text` must be a JSON string (not null, number, etc.).
- Strict UTF-8: no lone surrogates.
- Length: 1 to 16,384 UTF-8 bytes.
- No control characters: rejects NUL (0x00), TAB (0x09), CR (0x0D), LF (0x0A), DEL (0x7F), all C0 (0x01-0x1F) and C1 (0x80-0x9F) controls.
- Preserves all accepted characters exactly (no trim, normalization, or whitespace collapse).

**Behavior**:
- Injects text into the focused Windows application via `SendInput` with `KEYEVENTF_UNICODE`.
- **Never presses Enter** before, during, or after the injection.
- Uses UTF-16LE encoding internally, preserving surrogate pairs and emoji.
- Result `ok:true` means Windows accepted all input records, not that the target app displayed them.
- Does not use the Windows clipboard (never clears, reads, writes, or restores it).

**Rate limits**:
- Per-client: 1 operation per second.
- Global: at most 1 `send_text` or `clipboard_get` active across all clients.
- Concurrent attempts receive `busy` or `rate_limited` immediately (no queue).

**Error codes** (unicast, fixed strings, never reflect user data):
- `rate_limited`: client sent <1s after last operation.
- `busy`: global lock held by another operation.
- `invalid_text`: validation failure (wrong keys, control char, empty, non-string).
- `too_large`: exceeds 16 KiB UTF-8.
- `unsupported`: non-Windows platform or pynput unavailable.
- `failed`: Windows rejected input (e.g., UIPI boundary, target doesn't handle VK_PACKET).

**Compatibility**:
- Old client + new server: no `send_text` sent, feature remains hidden.
- New client + old server: no `capabilities` message, transfer panel stays hidden.
- Existing `{"t":"text",...}` (short keyboard typing) unchanged and unaffected.

## B7 CLIPBOARD

**Available**: Windows only when server started with `--clipboard-read` (requires `--pin`). Advertised via `capabilities` as `clipboard_read` after authentication.

**Request**: `{"t":"clipboard_get"}` (exact key set: `t` only, no other fields).  
**Result**: `{"t":"clipboard_result","ok":<bool>,"text":"<string>"?,"code":"..."?}`

**Behavior**:
- Reads one snapshot of `CF_UNICODETEXT` from the Windows clipboard.
- **Read-only**: never opens, clears, writes, or restores the clipboard.
- Bounded retry: attempts `OpenClipboard` up to 5 times over 250ms max if locked.
- Runs in `asyncio.to_thread` so clipboard contention never blocks ping/pong or other clients.
- Result `text` present only when `ok:true`.
- Fetched text never logged, broadcast, or persisted.

**Validation**:
- Rejects if `CF_UNICODETEXT` unavailable (clipboard has image/file/no-Unicode-text).
- Rejects if clipboard text exceeds 16,384 UTF-8 bytes (never truncates).
- Preserves whitespace and line endings exactly as returned by Windows.

**Rate limits**: same as `send_text` (per-client 1s, global lock).

**Error codes**:
- `disabled`: `--clipboard-read` not set (server rejects without touching clipboard).
- `rate_limited`: <1s since last operation.
- `busy`: global lock held.
- `no_text`: clipboard has no `CF_UNICODETEXT` or is empty.
- `too_large`: >16 KiB UTF-8.
- `unsupported`: non-Windows or unavailable.
- `failed`: Windows API error or unexpected exception.

**Security**:
- Requires both `--clipboard-read` flag AND `--pin` (startup fails without PIN).
- Capability sent only after successful authentication.
- One explicit user tap fetches one snapshot (no polling, watcher, automatic fetch, or sync).
- Fetched text clears from phone DOM on panel close, disconnect, page hide, and 60s timeout.
- Plain HTTP warning: PIN and clipboard text travel unencrypted on ordinary LANs. Tailscale encrypts the network path.

**Compatibility**:
- Old client + new server with `--clipboard-read`: no request sent, feature hidden.
- New client + server without `--clipboard-read`: request receives `disabled`, button shows but fails gracefully.

## B7 CONCURRENCY

Both `send_text` and `clipboard_get` share:
- **One global lock**: at most 1 B7 operation in flight server-wide.
- **Per-client rate limit**: 1 operation per second.
- **Unicast results**: only the requesting client receives the response.
- **No queue**: rejected requests return immediately with an error code.

Disconnect during operation discards the result (no delivery to other clients).

## B7 BACKWARDS COMPATIBILITY

Clients and servers from before B7 interoperate fully with B7-capable peers:
- Old client ignores unknown `capabilities`, `send_text_result`, `clipboard_result` messages.
- Old server never sends `capabilities`; new client hides B7 controls.
- Existing mouse, keyboard, text, preset, stream, ping/pong, and authentication unchanged.
- 64 KiB WebSocket `max_msg_size` unchanged.
- Origin/Host rejection, PIN throttle, pre-auth message cap (20) unchanged.

## B9 Log tail (opt-in, manual snapshot)

Enabled only when the server starts with `--log-tail-config PATH` (which requires a PIN). The
config maps opaque IDs to exact local regular files; the phone never supplies a path.

After authentication the server sends the catalog to that client (presence of this message is the
capability signal; old clients ignore it and new clients hide the card until it arrives):

```
{"t":"log_tail_catalog","items":[{"id":"solver","label":"Solver"}]}
```

Client request, exact keys only, `lines` an integer 1..200 (not a boolean):

```
{"t":"log_tail_get","id":"solver","lines":80}
```

Result, sent only to the requesting socket (never broadcast):

```
{"t":"log_tail_result","ok":true,"id":"solver","text":"...","lines":37,"clipped":false}
{"t":"log_tail_result","ok":false,"code":"invalid_request"}
```

Failure codes are fixed: `invalid_request`, `not_found`, `rate_limited`, `busy`, `not_text`,
`read_failed`. No path, OS error or exception text is ever sent.

Limits: at most 8 configured entries, 200 lines, 64 KiB scanned from the end of the file, 8 KiB
returned, one request per client per second, one read at a time server-wide.

Semantics: each request reopens the configured canonical path and checks it is still the same
regular file (no link, same identity), so the next tap follows rename-and-recreate rotation and
truncation. The snapshot is best effort, not a lossless tail. Text must be UTF-8 without NUL;
control and bidi characters are returned as visible escapes (`\x1b`, `\u202e`). There is no
watcher, polling, cache or subscription. Without the flag, no catalog is sent and `log_tail_get`
is an unknown message type.

## B8 File pull (opt-in, exact-file download)

Enabled only when the server starts with `--file-pull-config PATH` (which requires a PIN). The
config maps opaque IDs to **exact** local regular files, each with a safe display alias; the phone
never supplies, sees, or can influence a path or basename. There is no directory browsing: the
manifest is a finite list of pinned files, nothing is enumerated, and no filesystem work happens at
startup beyond validating the config.

Bytes are **never** sent over the WebSocket (that channel's binary frames are JPEG screen frames).
A download is a two-step, capability-gated flow: name a file over the authenticated socket, receive a
one-use token, then redeem that token once over a plain HTTP `GET /file`.

### Step 1 - catalog (server to client, after auth, unicast)

```
{"t":"file_catalog","items":[{"id":"report","alias":"weekly-report.csv","size":null}]}
```

Presence of this message is the capability signal (old clients ignore it; new clients hide the File
button until it arrives). An unauthenticated client never receives it. `alias` is the sanitized
download name; no local path or basename is ever included. `size` is reserved and currently `null`
(the real size is returned with the token).

### Step 2 - mint a capability (client to server, exact keys only)

```
{"t":"file_pull_request","id":"report"}
```

Result, sent only to the requesting socket (never broadcast):

```
{"t":"file_pull_token","id":"report","token":"<opaque>","alias":"weekly-report.csv","size":12345,"ttl":15}
{"t":"file_pull_result","ok":false,"code":"not_found"}
```

On success the server has already opened and identity-verified the file (same opened-handle
discipline as B9: `O_NOFOLLOW`, pre/post `samestat`, realpath match) and is holding that exact file
descriptor bound to the token. The token is high-entropy (~256 bits), single-use, and expires after
`ttl` seconds (~15s). Failure codes are fixed: `invalid_request`, `not_found`, `rate_limited`,
`busy`, `too_large`, `unavailable`. No path, OS error, or exception text is ever sent.

### Step 3 - redeem (client to server, HTTP)

```
GET /file
X-File-Token: <token>
```

The token travels in a request header, not the URL, so it stays out of browser history, the
`Referer`, and access logs. The route is defended like `/ws` (Origin must match Host when present;
Host must be an IP literal, `localhost`, this machine's name, or an `--allow-host` name) and
additionally requires the redeeming peer IP to match the socket that minted the token. The capability
value itself is the primary gate; these are defense in depth.

On a valid, live, single-use token the server streams the already-verified descriptor (never
`FileResponse` or sendfile-by-path, which would reopen by name and reintroduce a TOCTOU window) in
<=64 KiB chunks, stopping at the size captured at mint even if the file has since grown. Response
headers:

```
Content-Type: application/octet-stream
Content-Disposition: attachment; filename="<ascii>"; filename*=UTF-8''<alias>
X-Content-Type-Options: nosniff
Cache-Control: no-store
Content-Security-Policy: default-src 'none'; sandbox
Referrer-Policy: no-referrer
```

Any failure (missing/invalid/expired/replayed token, wrong peer, forbidden Host) returns a single
fixed `403 forbidden` with no body detail, so a caller cannot distinguish "unknown file" from "not
allowed" from "expired". The capability is invalidated on first use, on expiry, and when the minting
socket disconnects; its held descriptor is closed at the same moment.

### Limits and guarantees

- At most 16 configured entries; 5 MiB hard global size cap (a per-entry `max_bytes` may lower it);
  64 KiB stream buffer, so server memory is O(buffer), never the whole file.
- One transfer (and one outstanding capability) at a time, globally; a second request gets `busy`.
- One request per client per second (`rate_limited`).
- Positive passive-type allowlist by extension (`.txt .log .csv .tsv .json .md .markdown .pdf .xlsx
  .xls .docx .png .jpg .jpeg .webp .gif`). Active content (HTML, SVG, XML, JS, WASM) and executables
  are rejected at startup and never served. Bytes always go out as `application/octet-stream` with a
  forced attachment, so nothing renders inline from the app origin.
- The manifest is operator-configured exact regular files only. The phone supplies no path, relative
  path, glob, URL, UNC, or allowlist edit in any field; unknown JSON keys are rejected at startup.
- The service worker (`web/sw.js`) excludes `/file` from its cache so downloaded bytes are never
  persisted in Cache Storage on a secure-context origin (response headers alone cannot prevent that).
- Without the flag, no catalog is sent, `file_pull_request` is an unknown message type, and `GET
  /file` returns `404`.

## B11 Event rules (opt-in, Windows only, one-shot)

Enabled only with `--event-rules-config PATH` (requires a PIN, Windows server). The file is strict JSON,
at most 64 KiB, outside `web/`:

```
{"version":1,"poll_seconds":5,"max_armed_minutes":720,"rules":[
 {"id":"render","label":"Render","kind":"process","image":"ffmpeg.exe"},
 {"id":"agent","label":"Agent","kind":"window","title_contains":"claude","fire_on":"match_ends"}]}
```

1 to 8 rules; `id` is `[a-z][a-z0-9_-]{0,31}`; `label` 1..40 chars without control or bidi characters;
`image` ends in `.exe` or `.com`; `title_contains` is 3..64 chars (NFC, case-insensitive);
`fire_on` is `match_ends` or `match_starts` for a window rule; `poll_seconds` 2..60; `max_armed_minutes` 1..1440.

A third kind watches a local TCP port (B14):

```
{"id":"web","label":"Web app","kind":"port","port":8501,"fire_on":"stops"}
```

`port` is an integer 1024..65535 and may not equal the server's own `--port`; `fire_on` is `stops` (arm only
while something listens on it; fires after two polls with no listener) or `starts` (the opposite). The server
reads Windows' TCP listener table, which covers IPv4 and IPv6 and services forwarded from WSL. It never
connects to the port and never reads an address or process id. The notification text is the label plus
`service stopped listening` or `service started listening`; the port number is never sent to the phone, logged
or echoed in an error. "Listening" does not mean healthy: a hung service keeps its listener.
Unknown keys, duplicate keys and NaN are refused. Error messages never contain configured values.

After authentication the server sends the catalog (its presence is the capability signal), and
re-broadcasts it to every authenticated client whenever it changes (arming is server-wide):

```
{"t":"event_rules","items":[{"id":"render","label":"Render","kind":"process","armed":false}]}
```

Client request, exact keys only, `on` a real boolean, at most one per second per client:

```
{"t":"event_arm","id":"render","on":true}
{"t":"event_arm_result","ok":true,"code":"ok","id":"render"}
{"t":"event_arm_result","ok":false,"code":"not_available"}
```

Codes are fixed: `ok`, `already`, `not_available` (probe failed, or the baseline is wrong: a process rule
needs the image running, `match_ends` needs a match, `match_starts` needs none), `rate`, `busy`,
`unknown_id`, `invalid_request`. `id` is only echoed for a configured id.
When a rule fires, all authenticated clients get `{"t":"event_fired","id":"render","label":"Render"}`
and, if ntfy is configured, one notification (see `docs/NOTIFICATIONS.md`). Without the flag, `event_arm`
gets the usual unknown-message error and no catalog is sent.

## B15 Usage insights (opt-in, local-only aggregate)

Enabled only with `--usage-insights PATH` and a PIN. `PATH` is an absolute local file outside `web/`; it is read and written only by the server process and is never exposed through an HTTP route, WebSocket payload, download, notification, or log field.

After authentication the server advertises the card:

```
{"t":"usage_insights_capability"}
```

The authenticated client can manually request a summary with exact keys only:

```
{"t":"usage_insights"}
```

The successful response contains only fixed labels, integer totals across retained months, and a coarse coverage label. It never includes a month, date, timestamp, request input, path, host, rule ID, content, filename, or diagnostic detail:

```
{"t":"usage_insights_summary","status":"ok","coverage":"partial three-month window","items":[{"label":"Previous window","count":3},...]}
```

The seven fixed labels are Previous window, Send text, Clipboard snapshot, File pull, Log snapshot, Arm event rule, and Disarm event rule. A disabled or unsafe local state returns `{"t":"usage_insights_summary","status":"unavailable"}`.

Clear is authenticated, exact-shape, and pathless:

```
{"t":"usage_insights_clear"}
```

It atomically replaces only the optional usage state with an empty valid document, then replies with `{"t":"usage_insights_clear_result","status":"ok"}` and an empty summary. Invalid request shapes return `{"t":"usage_insights_result","status":"invalid_request"}`. No caller chooses a path, month, counter, label, or retention value.

Counters increment only after an authenticated successful invocation of `prev_window`, `send_text`, `clipboard_get`, `file_pull_request`, `log_tail_get`, or an event-rule arm/disarm. Failed, malformed, unauthenticated, rate-limited, unsupported, and server-error requests do not increment. State contains at most the current calendar month and two preceding month buckets, each with the seven fixed non-negative integer counters. It is capped at 4 KiB; the summary is capped at 1 KiB. There is no polling, automatic summary request, export, telemetry, or external service call.
