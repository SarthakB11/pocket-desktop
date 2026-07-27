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
{"t":"q","width":<int?>,"quality":<1..95?>,"fps":<1..30?>}   // adjust stream; any field optional
{"t":"ping"}
```

## Server → Client

```
<binary JPEG frame>
{"t":"info","w":<screen w px>,"h":<screen h px>,"sw":<stream w>,"sh":<stream h>,"q":{"quality":<1..95>,"fps":<1..30>,"width":<int>}?}  // on connect + on change; "q" reflects live server stream settings so clients can sync their sliders (optional field, may be absent on older servers)
{"t":"auth_required"}    // sent on connect if a PIN is configured; client must auth before frames flow
{"t":"auth_ok"}
{"t":"auth_fail"}        // then server closes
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

## Auth flow

1. Client connects. 2. If server has a PIN, it sends `{"t":"auth_required"}` and ignores all input until a valid `{"t":"auth","pin":...}` arrives, then replies `{"t":"auth_ok"}` and starts sending frames. Wrong PIN → `{"t":"auth_fail"}` then close. If no PIN configured, server streams immediately and treats any `auth` message as a no-op `auth_ok`.
