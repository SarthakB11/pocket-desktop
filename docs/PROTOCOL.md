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
