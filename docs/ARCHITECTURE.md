# pocket-desktop — Architecture

This is the deep-dive companion to `README.md`. The README tells you what
the project does and how to run it; this document explains _how it actually
works_ — the real code paths, the concurrency model, and the trade-offs
behind each design decision. Read it alongside the three source files it
walks through:

- `server/server.py` (single file, Python 3.9+)
- `web/index.html` (single file, the whole phone client)
- `android/app/src/main/java/com/mla/remote/MainActivity.kt` (the WebView wrapper)
- `PROTOCOL.md` (the wire-format source of truth both of the above must match)

Every function name below is a real identifier in the source — grep for it
if you want to jump straight there. Line numbers (`~L...`) were taken at an
earlier revision and have drifted; the code has since gained the Origin check,
the `/notify` endpoint and a larger client (section 11), so search by name.

---

## 1. System overview

Three components, one WebSocket:

```
┌────────────────────┐                                        ┌──────────────────────────┐
│   Phone browser     │                                        │   Windows laptop          │
│   web/index.html     │                                        │   server/server.py         │
│   (PWA, one file)    │                                        │   (aiohttp + pynput)       │
│                       │                                        │                            │
│  touchstart/move/end  │──sendJSON({t:"move"|"click"|...})────▶│ handle_text_message()      │
│   → beginGesture()/    │   JSON text frame over /ws            │   → dispatches by "t"      │
│     updateGesture()    │                                        │   → InputController.move() │
│   → mapPoint()          │                                       │      .click()/.key()/...  │
│                          │                                      │   → pynput.mouse/keyboard  │──▶ Windows desktop
│  handleFrame(blob)      │◀──broadcast_bytes(jpeg_bytes)────────│ capture_loop()             │◀── mss.grab()
│   → createImageBitmap()  │   binary frame over /ws               │   → _grab_frame()          │   (screen pixels)
│   → drawFrame()          │                                       │   → _encode_jpeg()          │
│   → canvas               │                                      │   → broadcast_bytes()       │
└────────────────────┘                                        └──────────────────────────┘
          ▲
          │ loads web/index.html inside a plain WebView, same origin, same protocol
┌─────────┴───────────┐
│  Android wrapper      │
│  MainActivity.kt      │
│  (WebView, no logic    │
│   of its own — it's    │
│   a chrome-less shell) │
└────────────────────────┘
```

Frames flow down (server → phone), input flows up (phone → server), both
over the **same single WebSocket connection at `/ws`**. There is no
separate control channel and no polling — see `PROTOCOL.md` for the exact
JSON shapes. The Android app is not a fourth protocol participant; it is a
`WebView` pointed at the same `web/index.html` the browser PWA path serves,
so everything in sections 2–7 below applies to it unchanged.

---

## 2. The frame pipeline

One frame, start to finish, is driven entirely by `capture_loop()`
(`server.py` ~L399–471), a single `asyncio` task started once at server
startup (`on_startup` → `_start_capture_task`, ~L757–761).

### 2.1 Capture: `_grab_frame` in an executor

```python
def _grab_frame(monitor_idx: int):
    sct = _get_sct()
    monitors = sct.monitors
    idx = monitor_idx if 0 <= monitor_idx < len(monitors) else 1
    shot = sct.grab(monitors[idx])
    checksum = zlib.adler32(shot.raw)
    return shot, monitors[idx], checksum
```

`_grab_frame` (~L364–377) is a **blocking** function — `mss` talks to the
OS's screen-capture API synchronously, and there is no async version. Rather
than block the event loop for the duration of a screen grab, `capture_loop`
calls it via `loop.run_in_executor(None, _grab_frame, app["cfg"].monitor)`,
which runs it on `asyncio`'s default thread-pool executor. Every other
coroutine (WebSocket receive loops, the broadcast helpers) keeps running on
the event loop thread while this happens on a worker thread.

`mss` instances are **not thread-safe to share across threads** — hence
`_get_sct()` (~L353–361) keeps one `mss` instance per thread in
`threading.local()` storage (`_thread_local`). The executor's thread pool
reuses the same worker threads across calls, so each thread creates its
`mss`/`MSS` instance once (lazily, on first use) and keeps it, rather than
constructing a new one per frame.

### 2.2 Checksum: `zlib.adler32`, computed off the event loop

The checksum is computed _inside_ `_grab_frame`, i.e. still on the worker
thread, not after the result comes back to the loop. The comment at
~L369–371 explains why: an adler32 scan over a multi-megabyte raw
framebuffer is real CPU work, and doing it on the event loop thread would
stall every other coroutine for its duration — the same reason the grab
itself is offloaded.

`adler32` (not a cryptographic hash) is the right tool here: it's fast,
built into the standard library, and the only property needed is "did the
bytes change," not tamper-resistance.

### 2.3 Skip-or-encode decision

```python
force = state.force_encode
if checksum == last_checksum and not dims_changed and not force:
    idle_sleep = max(0.25, 2.0 / max(state.fps, 1))
    await asyncio.sleep(idle_sleep)
    continue
state.force_encode = False
last_checksum = checksum
```

(~L435–442) Three conditions gate re-encoding:

- **`checksum == last_checksum`** — frame differencing. If the raw
  framebuffer is byte-identical to last time (nothing moved, cursor blink
  aside — `mss` grabs typically don't capture the cursor), there's nothing
  new to send. The loop sleeps longer instead (`2.0 / fps`, floored at
  `0.25s`) and tries again — this is where CPU/bandwidth is saved on a
  static screen (e.g. someone reading terminal output without typing).
- **`dims_changed`** — the screen resolution or DPI changed (`shot.size`
  differs from `state.screen_dims`). Must force a re-encode + new `info`
  message even if the checksum happens to collide.
- **`force_encode`** — set by `update_stream_params()` (~L525–536) whenever
  the client sends a live `{"t":"q",...}` change. Without this flag, turning
  the quality slider down while looking at a static terminal would appear to
  do nothing until the screen changed — the flag forces one fresh encode at
  the new settings immediately.

### 2.4 Encode: `_encode_jpeg` — BGRA→RGB, downscale-only, JPEG

```python
def _encode_jpeg(raw: bytes, screen_w: int, screen_h: int, target_width: int, quality: int):
    img = Image.frombytes("RGBA", (screen_w, screen_h), raw, "raw", "BGRA")
    img = img.convert("RGB")
    scale = 1.0
    if screen_w > 0 and target_width and target_width < screen_w:
        scale = target_width / float(screen_w)
    if scale < 1.0:
        stream_w = max(1, round(screen_w * scale))
        stream_h = max(1, round(screen_h * scale))
        img = img.resize((stream_w, stream_h), RESAMPLE)
    else:
        stream_w, stream_h = screen_w, screen_h
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), stream_w, stream_h
```

(~L380–396) Also run through `run_in_executor` (~L446–448) for the same
reason as the grab — Pillow's JPEG encode is blocking CPU work.

- **BGRA → RGB**: `mss` returns raw pixels in BGRA order (`shot.raw`);
  `Image.frombytes(..., "raw", "BGRA")` tells Pillow how to interpret the
  buffer, then `.convert("RGB")` drops the alpha channel (a desktop
  screenshot has no meaningful transparency, and JPEG has no alpha channel
  anyway).
- **Downscale-only**: the `if scale < 1.0` guard means `target_width` can
  only shrink the image, never enlarge it (`target_width < screen_w` is the
  only branch that changes `scale` from `1.0`). Upscaling a screenshot adds
  bytes and encode time for zero new information — the phone's own
  CSS/canvas scaling (see §7.3) handles making a smaller stream fill the
  screen, so there's no reason to ask Pillow to blow it up first.
- **JPEG, not a real video codec**: this is a deliberate simplicity
  trade-off. A proper video codec (H.264/VP9 via WebRTC or similar) would
  compress far better for _motion_ — it exploits inter-frame redundancy with
  motion vectors — but it also means a much bigger dependency surface (an
  encoder, a demuxer/muxer, WebRTC's ICE/SDP negotiation, hardware encoder
  quirks) for a project whose entire pitch is "read it top to bottom in a
  few minutes." A desktop UI — text, terminals, browser chrome — is mostly
  static between keystrokes, which is exactly the case the checksum-skip in
  §2.3 already optimizes for independent of the codec. Full independent
  JPEGs also mean any newly-connecting client can be shown a complete,
  correct frame immediately (§5.2) with no keyframe/GOP concept to reason
  about.

### 2.5 Broadcast: `broadcast_bytes`

```python
async def broadcast_bytes(app: web.Application, data: bytes):
    for c in list(app["state"].clients):
        if c.authed:
            await safe_send_bytes(c, data)
```

(~L516–519) Every authenticated client in `state.clients` gets the same
encoded bytes — there is one shared encode per frame, not one per client
(§4 covers why `safe_send_bytes` needs the lock).

### 2.6 Client: `handleFrame` → `createImageBitmap` → canvas

```javascript
function handleFrame(blob) {
  frameEverDrawn = true;
  setHint(null);
  lastFrameKB = blob.size / 1024;
  var seq = ++frameSeq;
  createImageBitmap(blob)
    .then(function (bitmap) {
      if (seq > lastDrawnSeq) {
        lastDrawnSeq = seq;
        drawFrame(bitmap);
      }
      if (bitmap.close) bitmap.close();
    })
    .catch(function () { /* corrupt/partial frame - skip */ });
  ...
}
```

(`index.html` ~L987–1015) The WebSocket's `binaryType` is set to `"blob"`
(~L814), so binary frames arrive as `Blob`s. `createImageBitmap(blob)`
decodes the JPEG off the main thread (the browser does this internally);
`drawFrame(bitmap)` (~L1017–1031) then does one `ctx.drawImage(bitmap, 0, 0,
canvas.width, canvas.height)` onto a 2D canvas context created with `{alpha:
false}` (~L721) — no alpha compositing needed for an opaque screenshot.
The `seq`/`lastDrawnSeq` guard is covered in §5.5.

### 2.7 Where the latency actually goes

Roughly, per frame: `mss.grab()` (OS-level, tens of ms depending on screen
size and driver) → adler32 scan (fast, but scales with framebuffer size) →
Pillow resize + JPEG encode (the biggest CPU cost, scales with both input
and output resolution and JPEG quality) → network send → browser JPEG
decode (`createImageBitmap`, off-main-thread, fast) → one canvas draw. The
three tunable knobs (`quality`, `fps`, `width` — see §9) each affect a
different stage: `width` shrinks the resize+encode+network cost together,
`quality` mostly affects encode time and network bytes, `fps` caps how
often the whole pipeline runs at all. The `target_dt - elapsed` sleep at the
end of `capture_loop` (~L469–471) paces the loop to the configured `fps`
without drifting — it accounts for time already spent in the iteration
rather than sleeping a fixed interval regardless of how long capture+encode
took.

---

## 3. The input pipeline

One tap, start to finish:

### 3.1 Touch event → gesture classification

Touch handling lives in the "Touch gesture state machine" block of
`index.html` (~L1338–1582). `gesture` is a single mutable object holding
exactly one in-flight interpretation; `beginGesture()` (~L1402–1451),
`updateGesture()` (~L1453–1521), `cancelGestureForTransition()`
(~L1524–1532), and `finalizeGesture()` (~L1535–1554) drive it through
`touchstart`/`touchmove`/`touchend`/`touchcancel` listeners registered on
the canvas itself (~L1374–1377), all with `{ passive: false }` so
`e.preventDefault()` can suppress the browser's native scroll/zoom.

Gesture-to-action table (from the code, not the README's user-facing
summary — this is the actual dispatch):

| Input                                                                                   | Classified as (`gesture.mode`/`kind`) | Server message sent                                                         |
| --------------------------------------------------------------------------------------- | ------------------------------------- | --------------------------------------------------------------------------- |
| One finger, released without moving                                                     | `single`, not dragging                | `handleTap()` → `sendClick(norm,"left",false)` (deferred, see below)        |
| Same tap again within `DOUBLETAP_MS`/`DOUBLETAP_PX`                                     | `single`                              | `sendClick(norm,"left",true)` (`double:true`)                               |
| One finger held `LONGPRESS_MS` without moving                                           | `single`, `longFired`                 | `sendClick(startNorm,"right",false)`                                        |
| One finger moved past `DRAG_PX_THRESHOLD`                                               | `single`, `dragging`                  | `sendDown()` once, then `queueMove()` per frame, `sendUp()` on release      |
| Two fingers, released without `gesture.moved`                                           | `two`                                 | `sendClick(startNorm,"right",false)`                                        |
| Two fingers moving, distance roughly constant                                           | `two`, `kind:"scroll"`                | `sendScroll()` via `queueScrollTick()`                                      |
| Two fingers moving, distance changing past `ZOOM_DIST_THRESHOLD` (or already zoomed in) | `two`, `kind:"zoom"`                  | nothing sent to the server — `applyPinchPan()` is purely client-side (§7.3) |

Two-finger gestures classify their `kind` **once**, then stick with it for
the rest of the gesture (comment at ~L1347–1356) — this stops a scroll from
suddenly turning into a zoom mid-gesture just because finger spacing
wobbled slightly. If the view is already zoomed in when a two-finger
gesture starts, `kind` is forced to `"zoom"` immediately (~L1448) so the
user can always pan; scrolling while zoomed uses the Claude Code palette's
PgUp/PgDn keys instead.

The tap-vs-double-tap disambiguation in `handleTap()` (~L1559–1582)
deliberately _delays_ every single tap by `DOUBLETAP_MS` before sending it,
so a fast second tap can cancel the pending single and send one `double:true`
click instead of two separate clicks — the unavoidable cost of
disambiguating on the client: every tap has a small fixed latency floor
before an unambiguous click fires.

### 3.2 `mapPoint` — normalization

```javascript
function mapPoint(clientX, clientY) {
  var r = canvas.getBoundingClientRect();
  var x = r.width > 0 ? (clientX - r.left) / r.width : 0;
  var y = r.height > 0 ? (clientY - r.top) / r.height : 0;
  if (x < 0) x = 0;
  else if (x > 1) x = 1;
  if (y < 0) y = 0;
  else if (y > 1) y = 1;
  return { x: x, y: y };
}
```

(~L1200–1209) Every touch coordinate goes through `mapPoint`, which
converts a raw viewport pixel into `[0,1]` relative to the canvas's
_currently displayed_ CSS box (`getBoundingClientRect()`), clamped to the
canvas edges. Because `getBoundingClientRect()` reflects CSS transforms,
this stays pixel-accurate at any pinch-zoom level with zero extra math in
`mapPoint` itself (see §7.3) — the letterbox fit and the zoom transform are
both baked into the rect this function reads.

**Why normalized coordinates, not pixels:** the client only knows the
_stream's_ encoded dimensions (`sw`/`sh` from the `info` message), which are
downscaled from the real screen and can change live when the user drags the
width slider. Sending `x,y` in `[0,1]` means the server can map straight to
its own authoritative `screen_dims` (the real physical resolution) without
the client ever needing to know or reconcile two different pixel grids.
Per `PROTOCOL.md`: _"Client sends normalized `x,y` in `[0,1]` relative to
the screen. Server maps: `px = round(x * screen_w)`, `py = round(y *
screen_h)`."_

### 3.3 JSON over the WebSocket

`sendMove`/`sendDown`/`sendUp`/`sendClick`/`sendScroll` (~L1214–1236) each
build one JSON object matching `PROTOCOL.md` and hand it to `sendJSON()`
(~L795–801), which no-ops silently if the socket isn't open — dropped input
while disconnected is preferable to throwing.

### 3.4 Server dispatch: `handle_text_message` → `InputController` → `pynput`

```python
elif t == "move":
    ctl.move(float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh, ox=ox, oy=oy)
elif t == "click":
    ctl.click(
        float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh,
        msg.get("button", "left"), bool(msg.get("double", False)), ox=ox, oy=oy,
    )
```

(`server.py` ~L598–658) `handle_text_message` parses the JSON, checks
`client.authed` (§6.1), reads the _current_ `state.screen_dims` and
`state.monitor_origin` fresh on every message (~L624–625), and dispatches on
`msg.get("t")` to one `InputController` method per type. `InputController`
(~L182–272) wraps `pynput.mouse.Controller`/`pynput.keyboard.Controller`
directly:

```python
def move(self, x: float, y: float, w: int, h: int, ox: int = 0, oy: int = 0):
    if not self.available or w <= 0 or h <= 0:
        return
    self.mouse.position = (ox + round(x * w), oy + round(y * h))
```

(~L189–195) This is the exact `px = round(x * screen_w)` mapping
`PROTOCOL.md` specifies, plus the monitor origin offset.

**Multi-monitor origin offset (`ox`, `oy`):** `mss`'s monitor dict carries
`"left"`/`"top"` in _virtual-desktop_ coordinates — on a multi-monitor setup
the captured monitor is very likely not at `(0, 0)`. `_grab_frame` returns
this dict, and `capture_loop` stores it as `state.monitor_origin` (~L428).
Every `InputController` mouse method takes `ox`/`oy` and adds them after the
normalized-to-pixel conversion, so a tap normalized against "the captured
monitor" still lands on the right physical monitor in Windows' single
unified desktop coordinate space, instead of always landing relative to the
primary monitor at `(0, 0)`.

Keyboard messages (`key`, `combo`, `text`) go through `_tap_key`/`combo`/
`text` (~L225–272). `combo()` is worth a look for its cleanup guarantee:

```python
def combo(self, keys):
    if not self.available or not keys:
        return
    *mods, final = keys
    mod_keys = [MODIFIER_MAP[m] for m in mods if m in MODIFIER_MAP]
    pressed = []
    try:
        for mk in mod_keys:
            self.keyboard.press(mk)
            pressed.append(mk)
        self._tap_key(final)
    finally:
        for mk in reversed(pressed):
            self.keyboard.release(mk)
```

(~L249–267) Only the modifiers _actually pressed_ get tracked in `pressed`,
and the `finally` releases them regardless of what happens in between — if
`_tap_key(final)` raises partway through, no modifier is left stuck down
(a stuck Ctrl/Alt/Win would corrupt every subsequent keystroke on the real
desktop until the user notices and taps it again manually).

---

## 4. Concurrency model

The server is a single-process `asyncio` program (`aiohttp`'s
`web.run_app`) with exactly one always-on background task, one task per
client connection, a shared thread-pool executor for blocking work, and two
`asyncio.Lock`s protecting shared mutable resources.

- **The capture task** — `capture_loop()`, started once by `on_startup` via
  `_start_capture_task()` (~L757–761) and supervised (§5.1). It's the only
  code that grabs/encodes/broadcasts frames.
- **Per-connection handlers** — `ws_handler()` (~L661–708) runs once per
  WebSocket connection, in its own task (aiohttp schedules one per
  connection automatically), looping over `async for wmsg in ws` and
  calling `handle_text_message()` for each text frame.
- **The thread-pool executor** — the default `concurrent.futures` executor
  `loop.run_in_executor(None, ...)` reaches for. Both `_grab_frame` and
  `_encode_jpeg` run here, off the event loop thread (§2.1, §2.4).
- **The per-connection send lock** — every `ClientRecord` carries its own
  `asyncio.Lock` (`ClientRecord.lock`, ~L143). `safe_send_json` /
  `safe_send_bytes` / `safe_close` (~L479–507) all acquire it before
  touching `client.ws`.

**What would break without the per-connection lock:** two different
coroutines can both want to write to the _same_ client's socket
concurrently — the broadcast task sending a JPEG frame, and that
connection's own `handle_text_message` sending back a reply (e.g. `pong`,
or an `error`). aiohttp's `WebSocketResponse.send_bytes`/`send_json` are not
safe to call concurrently from two coroutines on the same connection;
interleaved writes would corrupt the WebSocket framing (a client could
receive a mangled JPEG with someone else's JSON spliced into the middle of
its bytes, or a JSON parse failure). The lock serializes every send through
that one connection so this can never happen.

**What would break without the executor:** every `mss.grab()` and every
JPEG encode would run directly on the event loop thread. Since these are
genuinely blocking calls (not `await`-able I/O), the entire server —
including every client's WebSocket receive loop, every input message,
every heartbeat — would freeze for the duration of each grab+encode. On a
large or high-DPI screen this could be long enough that touch input feels
laggy or the WebSocket heartbeat itself starts timing out.

**What would break without the preset lock:** `state.preset_lock`
(`asyncio.Lock`, ~L174) serializes `run_preset()` calls via
`run_preset_safe()` (~L326–344). Presets share one `pynput` keyboard
controller with no internal queuing; two presets running concurrently
(e.g. double-tapping the "claude" preset button, which types `wt` then
`claude` with delays in between) would interleave their `keyboard.type()`
calls into a single garbled string typed into whatever window has focus —
at best a broken command, at worst arbitrary text typed into whatever the
computer happened to have focused. `run_preset_safe` checks `lock.locked()`
and drops the new preset entirely if one is already running rather than
queuing it, so a double-tap becomes a no-op instead of corruption.

**State object vs. `app[key]`:** all runtime-mutable state (`clients`,
`screen_dims`, `last_frame`, `quality`, etc.) lives on one plain `State`
object (~L149–176), constructed once in `build_app()` and stored as
`app["state"]`, rather than as many individual `app[key] = value` entries
mutated after startup. The class docstring explains why directly:

> "Keeping it as attributes on one plain object instead of individual
> `app[key]` entries avoids aiohttp 3.14's 'Changing state of started or
> joined application is deprecated' warning, which fires on every
> `app[key] = value` performed after the Application has started — mutating
> an object's attributes is not affected by that warning."

`app["cfg"]`, `app["ctl"]`, and `app["web_dir"]` stay as `app[...]` entries
because they're set once before `web.run_app` starts and only ever _read_
afterward (~L800–806) — the deprecation only fires on writes post-startup.

---

## 5. Reliability

### 5.1 Capture-task supervisor + per-frame try/except

Two layers guard against the stream dying silently:

1. **Per-frame `try/except`** inside `capture_loop` itself (~L427–467):
   grab failures get a 1s retry-and-continue (~L416–420); encode/broadcast
   failures inside the inner `try` get logged and skipped with a short
   `0.05s` sleep (~L464–467). The comment explains the trigger case
   directly: _"on sleep/resume or a resolution change mid-grab,
   `Image.frombytes` can raise (e.g. buffer size no longer matches
   screen_w/h) and we must not let that propagate out of the loop — that
   would silently kill the capture task forever and freeze the stream for
   every client."_
2. **`_on_capture_task_done`** (~L764–779), attached via
   `task.add_done_callback` in `_start_capture_task` (~L758–759): if the
   task somehow still dies (an exception the per-frame guard didn't
   anticipate), this logs it and respawns the task via
   `call_later(1.0, _start_capture_task, app)` — a 1-second delay
   specifically to avoid a tight crash-respawn-crash loop pegging a CPU
   core. Cancellation during normal shutdown (`task.cancelled()`) and the
   already-stopping case (`state.stop_event.is_set()`) are both left alone.

### 5.2 `last_frame` cache for late joiners

`state.last_frame` (~L171) holds the most recently _encoded_ JPEG. A
newly-authenticated client gets it immediately — both on initial connect
(`ws_handler`, ~L686–687) and right after a successful PIN check
(`handle_auth`, ~L581–582) — so a client that joins while the screen is
static (checksum-skip means no new frame is imminent) still sees the
current desktop instead of a blank canvas until something changes.

### 5.3 Idle when no authenticated clients

```python
if not any(c.authed for c in state.clients):
    last_checksum = None
    await asyncio.sleep(0.3)
    continue
```

(~L406–412) With nobody to stream to, `capture_loop` skips capture entirely
and just polls every `0.3s` — no `mss.grab()`, no encode, no CPU/battery
burned on a laptop nobody's watching. `last_checksum` is reset to `None` so
that the _next_ client to connect always gets treated as "screen changed,"
forcing a fresh encode+broadcast right away rather than waiting for the
checksum-skip logic to decide nothing changed.

### 5.4 WebSocket heartbeat + client reconnect

The server enables aiohttp's built-in heartbeat: `web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)`
(~L665) — aiohttp pings the client every 30s and will close the connection
if pongs stop, detecting a dead TCP connection that never sent a proper
close frame (e.g. phone screen locked, Wi-Fi dropped).

On the client, `connect()` (~L803–828) wires `ws.onclose` to
`scheduleReconnect()` (~L830–838), which retries with **capped exponential
backoff**:

```javascript
var RECONNECT_BASE = 500;
var RECONNECT_MAX = 8000;
var RECONNECT_FACTOR = 1.7;
...
function scheduleReconnect() {
  var delay = fastReconnectNext ? 300 : reconnectDelay;
  fastReconnectNext = false;
  reconnectDelay = Math.min(RECONNECT_MAX, Math.round(reconnectDelay * RECONNECT_FACTOR));
  setTimeout(connect, delay);
}
```

Starting at 500ms and multiplying by 1.7 each attempt, capped at 8000ms —
enough to avoid hammering the server if it's genuinely down, without
leaving the phone waiting a long time after a brief blip. `fastReconnectNext`
is set after an `auth_fail` (~L969) so the PIN-retry prompt reappears
quickly rather than waiting out the backoff. `document.visibilitychange`
also triggers `forceReconnect()` when the tab becomes visible again while
unauthenticated (~L900–904) — e.g. after the phone's screen was locked.

### 5.5 Frame sequence number for out-of-order decodes

```javascript
var seq = ++frameSeq;
createImageBitmap(blob)
  .then(function (bitmap) {
    if (seq > lastDrawnSeq) {
      lastDrawnSeq = seq;
      drawFrame(bitmap);
    }
    ...
  })
```

(~L991–998) `createImageBitmap` decode promises are not guaranteed to
resolve in the order they were created — a later, smaller/simpler frame
could finish decoding before an earlier, more complex one. Tagging each
frame with a monotonically increasing `frameSeq` and only drawing a
decoded bitmap if its `seq` is newer than the last one actually drawn
(`lastDrawnSeq`) discards stale, out-of-order results instead of letting an
old frame flash on top of a newer one.

---

## 6. Security model

### 6.1 Auth handshake state machine

Per `PROTOCOL.md` and `handle_auth()`/`ws_handler()`:

1. Client connects. If `cfg.pin` is set, server immediately sends
   `{"t":"auth_required"}` (~L681–682) and every non-`auth` message is
   ignored until authentication succeeds (`handle_text_message`, ~L613–621
   — see the pre-auth cap below).
2. Client sends `{"t":"auth","pin":"..."}`. `handle_auth()` (~L552–595)
   checks it.
3. Correct PIN → `client.authed = True`, reply `{"t":"auth_ok"}`, and
   (if available) immediately push the current `stream_info` and
   `last_frame` (~L579–582) so the client doesn't wait for the next natural
   broadcast.
4. Wrong PIN → `{"t":"auth_fail"}`, then `safe_close(client)` (~L594–595) —
   the connection is dropped, matching `PROTOCOL.md`'s _"Wrong PIN →
   `auth_fail` then close."_
5. If no PIN is configured at all, any `auth` message (or none — the
   client is marked `authed` at connection time, ~L674) is a no-op success.

### 6.2 Constant-time PIN compare

```python
if hmac.compare_digest(str(msg.get("pin", "")), cfg.pin):
```

(~L575) The comment at ~L572–574 states the reasoning directly: _"`==` on
strings short-circuits on the first mismatched character, which leaks how
many leading digits were correct via response timing over enough attempts.
`hmac.compare_digest` doesn't."_

### 6.3 Per-IP throttle + lockout

```python
count = entry["count"] + 1 if entry else 1
until = entry["until"] if entry else 0.0
if count >= 5:
    until = now + 30.0
fails[ip] = {"count": count, "until": until}
await asyncio.sleep(min(2.0, 0.3 * count))
```

(~L584–593) `state.auth_fails` (~L175) is a plain `dict` keyed by IP (via
`_auth_ip_key`, ~L541–549, which strips a `:<port>` suffix only when the
peer string has exactly one colon — an IPv4 `host:port` pair — leaving bare
IPv4, IPv6, or `"?"` untouched). Each failed attempt adds a growing delay
(`0.3 * count`, capped at `2.0s`) before the `auth_fail` reply, and the 5th
straight failure locks that IP out entirely for 30 seconds
(`until = now + 30.0`) — checked at the top of `handle_auth` (~L565–570)
before even looking at the submitted PIN. Together this turns a short
numeric PIN from a "brute-forceable in seconds" problem into an
"impractical" one, well before the hard lockout even engages.

### 6.4 `max_msg_size` and the pre-auth message cap

`web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)` (~L665) caps
any single WebSocket message aiohttp will accept at 64 KiB — generous for
JSON control messages, but enough to stop someone from flooding the server
with multi-megabyte "frames" pretending to be text control messages.

Separately, `handle_text_message` caps how many messages an
**unauthenticated** connection gets to send before being dropped:

```python
if not client.authed:
    client.preauth_count += 1
    if client.preauth_count > 20:
        log.warning("closing %s: too many pre-auth messages", client.peer)
        await safe_close(client)
    return
```

(~L613–621) Without a PIN configured this path is moot (everyone is
`authed` on connect), but with one configured, this stops an unauthenticated
peer from streaming arbitrary junk at the server indefinitely pre-auth.

### 6.5 What this does NOT protect against

Be precise about the actual threat model here — this is a from-scratch
project, not a hardened remote-access product:

- **Plaintext HTTP on the LAN path.** The server speaks plain `ws://`/
  `http://`, not TLS. On a shared or hostile Wi-Fi network (open guest
  Wi-Fi, a compromised router), the PIN, every keystroke, and every JPEG
  frame of the screen is visible to anyone who can sniff that traffic.
  This is why the README insists on a **trusted** LAN and recommends
  Tailscale (which wraps the connection in WireGuard) rather than trying to
  bolt TLS onto a hobby server.
- **A compromised device on your tailnet.** Tailscale (or any VPN) proves
  the _traffic_ is private in transit between your own devices — it says
  nothing about whether one of those devices is itself compromised. If your
  phone is compromised, so is your laptop, full stop; the PIN doesn't help
  once someone already has a foothold on a device you trust.
- **Physical access.** Anyone with the laptop in front of them doesn't need
  any of this — the PIN and the network story are irrelevant to someone
  who can just use the keyboard directly.
- **The PIN is one factor, checked once per connection**, not a
  session/token system with expiry, rotation, or revocation. It is, as the
  README states, _"a second layer on top of [network-level access
  control], not a substitute for it."_

### 6.6 Origin and Host check on `/ws`

`origin_rejection()` runs in `ws_handler()` before the WebSocket upgrade and
before any PIN handling, so a refused request never counts against the auth
throttle. A request with no `Origin` header (a script or tool) passes. With an
`Origin`, its host and port must equal the `Host` header, and the host must be
an IP literal, `localhost`, the machine's name, or a name given with
`--allow-host` / `ALLOW_HOSTS`. The Host rule is what defeats DNS rebinding,
where an attacker's page and its `Host` carry the same name and would
otherwise match. The reply is HTTP 403.

---

## 7. The mobile client

### 7.1 Why one file, no framework

`web/index.html` is the entire client: markup, CSS, and the IIFE-wrapped
script (`(function () { "use strict"; ... })()`, starting ~L693) in one
file, zero build step, zero external requests (no CDN scripts, no web
fonts, no external images). This matches the project's whole pitch — the
client is small enough to read start to finish, and there is nothing to
`npm install`, bundle, or keep in sync with a separate build pipeline. Every
function referenced in this document (`connect`, `mapPoint`, `handleFrame`,
the gesture state machine, etc.) lives in that one script block.

### 7.2 PWA shell: network-first with cache fallback

> **Reality check:** service workers need a secure context, and the phone
> reaches the server over plain `http://192.168.x.x` or `http://100.x.x.x`.
> On those origins `navigator.serviceWorker` does not exist, so `web/sw.js`
> never runs; it only runs at `http://127.0.0.1:8765` on the laptop. The
> design below is correct for an HTTPS or localhost origin and is kept for
> that case. This is also why phone notifications use ntfy (section 11.3)
> rather than Web Push.

`web/sw.js` registers a cache named `laptop-remote-v2` (`sw.js` L3) and
precaches the app shell (`/`, `/index.html`, `/manifest.webmanifest`,
`/icon.svg`, L4) on `install`. The `fetch` handler is explicit about its
strategy:

```javascript
// Network-first for the app shell: always try to get the latest version so
// a protocol/client change is picked up immediately (a standalone PWA has
// no reload button, so a stale cached shell would otherwise be stuck).
// Fall back to the cache only when the network is unavailable.
event.respondWith(
  fetch(req)
    .then((res) => {
      if (res && res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then((cache) => cache.put(req, copy));
      }
      return res;
    })
    .catch(() =>
      caches.match(req).then((cached) => cached || Response.error()),
    ),
);
```

(`sw.js` L45–57) This matters specifically _because_ this is a self-hosted
app the user's own server serves fresh code from: a **cache-first** service
worker (the more common PWA pattern for offline-first apps) would happily
serve a stale `index.html` after the server's protocol or client code
changes, with the installed PWA shortcut having no reload button to force a
refresh — the user would be stuck talking an old client dialect to a new
server. Network-first means every launch fetches the live file from the
server it's talking to anyway, and only falls back to the cached copy if
the network request itself fails (e.g. briefly offline) — offline
resilience without the staleness risk. The handler also explicitly passes
through the WebSocket endpoint, non-GET requests, and cross-origin requests
untouched (`sw.js` L32–39).

### 7.3 Canvas letterbox fit + pinch-zoom transform

`layoutCanvas()`/`fitCanvas()` (~L1041–1069) size the canvas's _backing
store_ (`canvas.width`/`canvas.height`) to the stream's actual encoded
dimensions (`streamInfo.sw`/`.sh`), then compute a `Math.min(cw/canvas.width,
ch/canvas.height)` scale to fit it inside `#stage` without distortion,
setting `canvas.style.width`/`.height` to the fitted CSS box — `#stage`'s
own background shows through as letterbox bars on the non-fitted axis.

Pinch-zoom (`applyPinchPan()`, ~L1296–1336) stacks an _additional_ CSS
`transform: translate(...) scale(...)` on top of that base box
(`applyViewTransform()`, ~L1132–1145) — it never touches `canvas.width`/
`.height` or re-encodes anything, and it never moves the remote cursor
(comment at ~L1071–1076, ~L1280–1283). This is why `mapPoint()` (§3.2) needs
**no extra math** to stay accurate at any zoom level: `getBoundingClientRect()`
already reflects the live CSS transform, so a tap at zoom level 3x maps to
exactly the right normalized screen point without `mapPoint` needing to know
zoom is even happening.

### 7.4 The IME sentinel trick

The comment block at ~L1757–1779 states the underlying problem precisely:
_"Android IMEs frequently report keydown with keyCode 229 ('composing') for
regular text and even for Backspace, making keydown unreliable for plain
characters."_ Two capture paths run simultaneously on the hidden `kbInput`
field:

1. **`keydown`** (~L1813–1841) — reliable for _named_ keys (`Enter`,
   `Backspace`, arrows, etc., via the `NAMED_KEYS` map, ~L1780–1807) and for
   physical/Bluetooth-keyboard modifier combos (Ctrl+S etc.), both of which
   `preventDefault()` so they never touch the field's value.
2. **`input`** (value diffing, ~L1843–1863) — a sentinel character
   `KB_SENTINEL = "​"` (zero-width space, ~L713) is kept in the field
   at all times via `resetKbField()` (~L1809–1811: `kbInput.value =
KB_SENTINEL`). Every `input` event diffs the current value against that
   sentinel to recover what actually happened, then resets the field back
   to just the sentinel.

**Worked example — typing "h" then pressing backspace:**

- Field starts at `"​"` (just the sentinel) after `resetKbField()`.
- User's soft keyboard produces a composing `keydown` (keyCode 229) that
  `keydown`'s handler doesn't recognize as a named key or a modifier combo,
  so it falls through and does nothing (~L1839–1840).
- The IME updates the field's value to `"​h"`. The `input` event
  fires: `v.charAt(0) === KB_SENTINEL` is true, so
  `typed = v.slice(1).split(KB_SENTINEL).join("")` = `"h"`. Since
  `typed.length > 0`, the client sends `{t:"text", text:"h"}`, then
  `resetKbField()` puts the field back to just `"​"`.
- User taps backspace. The IME deletes the sentinel character (the only
  character present), leaving the field empty. The `input` event fires
  with `v.length === 0`, so the handler sends `{t:"key", key:"backspace"}`
  and calls `resetKbField()` again.

If the sentinel is missing from the _front_ of the value but the field
isn't empty (e.g. the IME replaced text in a way that ate the sentinel but
left other characters), the handler treats that as one backspace plus
whatever remaining text is left (~L1855–1861) — a defensive fallback for
IME behaviors that don't cleanly match either of the two clean cases above.

---

## 8. The Android wrapper

### 8.1 What it is (and isn't)

`MainActivity.kt` is a **plain `android.app.Activity`** (not
`AppCompatActivity`, no Material components — L18: `class MainActivity :
Activity()`) that hosts a single `android.webkit.WebView` pointed at
whatever server URL the user enters. It contains **zero remote-desktop
logic of its own** — no WebSocket code, no touch handling, no JSON
protocol handling. All of that lives in `web/index.html`, loaded as-is
inside the WebView (`wv.loadUrl(url)`, L150). The wrapper's entire job is
presentation: a full-screen, chrome-less, always-on-screen shell around the
exact same web client the browser PWA path uses, plus persisting the
server URL between launches.

### 8.2 WebView settings that matter

```kotlin
wv.settings.apply {
    javaScriptEnabled = true
    domStorageEnabled = true
    mediaPlaybackRequiresUserGesture = false
    setSupportZoom(false)
    builtInZoomControls = false
    displayZoomControls = false
    useWideViewPort = true
    loadWithOverviewMode = false
    cacheMode = android.webkit.WebSettings.LOAD_DEFAULT
    userAgentString = "$userAgentString$EXTRA_UA_SUFFIX"
}
```

(L120–131)

- **`javaScriptEnabled = true`** — required at all; `index.html`'s entire
  client is JavaScript. `WebView` disables JS by default.
- **`domStorageEnabled = true`** — enables `localStorage`, which the client
  uses to remember the PIN across page loads (`getStoredPin`/`setStoredPin`,
  `index.html` ~L855–863, keyed on `PIN_KEY = "mla_pin"`, ~L704). Without
  this flag, `localStorage.getItem`/`setItem` calls inside the WebView would
  silently fail or behave inconsistently, breaking PIN persistence.
- **`setSupportZoom(false)` / `builtInZoomControls = false` /
  `displayZoomControls = false`** — disables the WebView's own native
  pinch-zoom and zoom-control UI, since the client implements its own
  pinch-zoom transform on the canvas (§7.3); two competing zoom
  implementations fighting over the same gesture would be broken.
- **`userAgentString = "$userAgentString$EXTRA_UA_SUFFIX"`** where
  `EXTRA_UA_SUFFIX = " MLARemoteApp"` (L23) — appends a marker to the
  default WebView UA string. Nothing in the server or client currently
  branches on this UA in the read source, but appending a distinct token is
  the standard trick for a page that wants to detect "I'm running inside my
  own wrapper app" (e.g. to hide a PWA install banner meant only for
  regular mobile browsers) via a `navigator.userAgent` check, rather than
  the WebView pretending to be a stock browser indistinguishable from
  Chrome.
- There is **no `usesCleartextTraffic` setting visible in this file** — that
  flag lives in the Android manifest (`AndroidManifest.xml`), not in
  `WebSettings`, and controls whether the OS network stack permits plain
  `http://` traffic (as opposed to requiring `https://`) for the app. Given
  the whole system talks to the server over `http://<lan-ip>:8765` and
  `ws://.../ws` (§6.5), this is what allows the WebView to actually reach
  the server at all on modern Android, which defaults cleartext traffic to
  blocked.

### 8.3 Immersive mode

```kotlin
private fun applyImmersiveMode() {
    @Suppress("DEPRECATION")
    window.decorView.systemUiVisibility = (
        View.SYSTEM_UI_FLAG_LAYOUT_STABLE
            or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
            or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
            or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            or View.SYSTEM_UI_FLAG_FULLSCREEN
            or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
        )
}
```

(L55–65) Called from `onCreate` (L38) and again from
`onWindowFocusChanged` whenever the window regains focus (L48–53) and from
`onResume` (L197–201) — Android tends to let the system bars creep back
after focus changes (e.g. a system dialog appears and dismisses), so this
is re-applied defensively at every point focus could have been lost, not
just once at startup. `@Suppress("DEPRECATION")` acknowledges
`systemUiVisibility` is the older (pre-`WindowInsetsController`) immersive
API — used here since `compileSdk`/`targetSdk` 34 still supports it and it
covers `minSdk 24` uniformly.

### 8.4 Back-button handling — and the real bug class it avoids

```kotlin
@Suppress("DEPRECATION")
override fun onBackPressed() {
    if (isWebViewShown && webView?.canGoBack() == true) {
        webView!!.goBack()
    } else if (isWebViewShown) {
        showExitDialog()
    } else {
        super.onBackPressed()
    }
}
```

(L157–166) The current implementation overrides `onBackPressed()` directly
— there is **no `onKeyDown` override anywhere in this file** (verified: it
does not appear in `MainActivity.kt`). That's a deliberate choice that
sidesteps a well-known Android footgun worth naming explicitly, since it's
the kind of bug this codebase's adversarial-review process (see
`README.md`/project history) exists to catch: a naive implementation might
try to intercept the back button by overriding `onKeyDown()`, checking for
`KeyEvent.KEYCODE_BACK`, and returning `true` to "consume" it. That doesn't
work reliably on its own — Android's default key-dispatch path calls
`onBackPressed()` from the corresponding **`onKeyUp`** event regardless of
what `onKeyDown` decided, unless the app also overrides `onKeyUp` (or
`dispatchKeyEvent`) to swallow the _up_ event with matching logic. Get that
wrong and you get exactly the bug: `onKeyDown` "handles" the press,
`onKeyUp` still runs `onBackPressed()`'s default behavior, which (with no
override, or an incomplete one) calls straight through to `finish()` — the
app silently closes on back press despite the `onKeyDown` code appearing to
intercept it. Overriding `onBackPressed()` itself, as this file does,
avoids that whole class of press/release mismatch — Android guarantees
`onBackPressed()` is the single call site for the gesture, and this
implementation branches from there: go back in WebView history if
possible (`canGoBack()`), otherwise show a confirm/change-server/exit
dialog (`showExitDialog()`, L168–186) rather than exiting immediately on
one back-press.

### 8.5 URL persistence

```kotlin
private var webView: WebView? = null
...
prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
val savedUrl = prefs.getString(PREF_URL, null)
if (savedUrl.isNullOrBlank()) {
    showUrlEntry(null)
} else {
    showWebView(savedUrl)
}
```

(L33, L40–45) `PREFS_NAME = "mla"`, `PREF_URL = "url"` (L21–22). The URL
the user types into `showUrlEntry()`'s `EditText` is normalized by
`normalizeUrl()` (L97–110, defaults to `http://` prefix if missing,
validates with `android.util.Patterns.WEB_URL`) and written via
`prefs.edit().putString(PREF_URL, normalized).apply()` (L91) on tapping
Connect. It's read back on every `onCreate` (L40), so the app goes straight
to the WebView on subsequent launches — the "Change server" path in
`showExitDialog()` (L176–178) is the only way to clear it
(`prefs.edit().remove(PREF_URL).apply()`) and force the entry screen again.

---

## 9. Performance notes

No benchmark numbers are asserted here — they were not measured as part of
producing this document, and would depend heavily on the specific laptop,
screen resolution/DPI, phone, and network. What follows is qualitative,
grounded in what the code actually does.

**Where the bytes go:** every broadcast frame is a full, independent JPEG
of the entire stream-resolution frame (§2.4) — there's no delta-encoding
between frames beyond the binary "send it or don't" decision in §2.3. So
total bandwidth is roughly `(bytes per JPEG at the configured quality/width)
× (frames actually sent, which drops to ~0 on a static screen thanks to the
checksum-skip)`.

**Where the milliseconds go:** see §2.7. In rough order of likely cost per
frame: JPEG encode (Pillow, scales with output pixel count and `quality`)
≳ screen grab (`mss`, scales with input pixel count) > adler32 checksum
(scales with input pixel count, but a much cheaper operation than encoding)

> network transmission (scales with output byte size and link speed) >
> client-side JPEG decode (`createImageBitmap`, browser-native, off main
> thread) > canvas draw (one `drawImage` call).

**The three knobs and their effects:**

- **`quality`** (`--quality`, default `70`, live-adjustable `1`–`95`, `q`
  message) — JPEG compression quality. Lower means smaller frames (less
  network bandwidth, faster encode) at the cost of more visible compression
  artifacts, particularly around text edges — the worst case for JPEG's
  DCT-block compression on a UI/terminal-heavy stream.
- **`fps`** (`--fps`, default `15`, `1`–`30`) — caps how often
  `capture_loop` even attempts a grab+encode+broadcast cycle (the
  `target_dt - elapsed` sleep at ~L469–471). Lower `fps` directly reduces
  both CPU load (fewer encodes) and bandwidth (fewer frames), at the cost
  of a choppier feel on a genuinely moving screen (e.g. scrolling quickly).
  It has no effect on a static screen either way, since the checksum-skip
  already means most iterations don't encode anything.
- **`width`** (`--width`, default `1280`, downscale-only) — the single
  biggest lever on both encode time and network bytes per frame, since
  Pillow's resize + JPEG encode cost and the resulting file size both scale
  with pixel count (roughly quadratically with a proportional width/height
  change). The README's troubleshooting section recommends lowering it
  first on a slow link or older phone, which matches the code: `width`
  affects the _dimensions_ being encoded, where `quality` only affects
  compression of a given dimension.

**Measuring it yourself:** the client already surfaces two live metrics in
its Settings/stats UI — `measuredFps` (computed client-side from actual
frame arrivals, ~L1005–1013) and `lastFrameKB` (`blob.size / 1024` per
frame, ~L990) — bound to `#statFps`/`#statKb`. Watching those while
adjusting the three sliders is the most direct way to see the trade-offs
on your own hardware and network without needing to add any new
instrumentation. For server-side timing, `capture_loop`'s `t0 = loop.time()`
/ `elapsed = loop.time() - t0` bracket (~L414, ~L469) already measures
whole-iteration time; adding a log line there (or timing the two
`run_in_executor` calls individually) would separate the OS-level grab
time from Pillow's encode time.

---

## 10. Extending it

Concrete places to touch for common extensions:

1. **A new client → server message type**: add a case in the `if/elif`
   chain inside `handle_text_message()` (`server.py` ~L627–658), add the
   corresponding sender in `web/index.html` (pattern: `sendMove`/`sendClick`
   etc., ~L1214–1236, or `sendJSON({t:...})` directly), and **update
   `PROTOCOL.md` first** — both files must match it exactly (the module
   docstring at `server.py` L9–10 says this explicitly: _"Wire protocol is
   authoritative in ../PROTOCOL.md - do not rename fields here without
   updating that document and the web client in lockstep."_).
2. **A new preset**: add a branch to `run_preset()` (`server.py`
   ~L282–323, using `ctl.tap_mod`/`ctl.combo`/`ctl.text`/`ctl.key` with
   `asyncio.sleep(d)` between steps as needed), add its row to the
   `PRESETS` table in `PROTOCOL.md`, and add a button with
   `data-preset="your_id"` in `index.html`'s markup (the existing
   `[data-preset]` click handler, ~L1599–1606, already wires any such
   button to `sendJSON({t:"preset", id:...})` with no JS changes needed).
3. **A new Claude Code shortcut-palette button**: add an entry to
   `CC_ESSENTIAL` or `CC_MORE` (`index.html` ~L1639–1677) with a `combo`/
   `key`/`text`/`chord` action — `buildCCRow()` (~L1724–1736) and
   `runCCAction()` (~L1717–1722) already handle rendering and dispatch, no
   other code changes needed for a same-shaped action.
4. **A different image encoder/codec**: replace `_encode_jpeg()`
   (`server.py` ~L380–396) — it's the single function responsible for
   producing the bytes that go out over the wire; anything that returns
   `(bytes, width, height)` in the same shape slots in. You'd also need to
   change the client's assumption that binary frames are JPEG-decodable by
   `createImageBitmap` (`handleFrame`, `index.html` ~L987–1002) if the new
   format isn't natively decodable by the browser, and update
   `PROTOCOL.md`'s _"raw JPEG bytes"_ line.
5. **A new server-side input control primitive** (e.g. a new mouse button,
   a gamepad-style action): add a method to `InputController`
   (`server.py` ~L182–272) alongside `move`/`click`/`down`/`up`/`scroll`/
   `key`/`combo`/`text`, wire a new `elif t == "..."` branch in
   `handle_text_message`, and add the corresponding sender/UI on the
   client.
6. **Changing what the settings panel can live-tune**: `update_stream_params()`
   (`server.py` ~L525–536) is the single place that validates and applies
   `{"t":"q",...}` fields (`width`/`quality`/`fps`, each clamped to a safe
   range) — a new live-tunable server parameter would extend this
   function's `msg.get(...)` checks, plus a matching slider/control and
   `sendQLive()` call (`index.html` ~L1894–1912) on the client.

---

## 11. Added since 1.0

### 11.1 Client

All in `web/index.html`, still one file with no dependencies:

- **Rotation.** `#app` is sized to the viewport swapped and CSS-rotated 90 or
  270 degrees. All view math (letterbox fit, pinch, pan, minimap, dock, edge
  auto-pan) runs in the layer's own unrotated coordinates, so input mapping is
  unchanged. The choice is persisted in `localStorage`.
- **Dock, navigation, modes.** A draggable translucent dock holds the controls.
  A minimap appears while zoomed. Fit, 1:1 and recenter set the view; a
  Pan/Click toggle decides whether a one-finger drag moves the view or the mouse.
- **Liveness watchdog.** A static desktop sends no frames, so frame silence is
  not a death signal. The client sends `ping` every 5 s and expects `pong`; the
  watchdog starts only once the client is past auth, pauses while the page is
  hidden, and sends a fresh `ping` on resume. A dead socket is dropped and
  reconnected.
- **Input polish.** Sticky Ctrl/Alt/Shift, Esc, F1-F12, and a masked in-page
  PIN prompt. The PIN is stored in `localStorage` under `mla_pin`.
- **Keep awake.** Screen Wake Lock, re-acquired on visibility change, disabled
  with an explanation when the browser has no `navigator.wakeLock` (plain HTTP)
  and hidden inside the Android wrapper, which sets `FLAG_KEEP_SCREEN_ON`.

### 11.2 Origin check

See section 6.6.

### 11.3 Notifications

`POST /notify` forwards one line of text to an ntfy topic with a single
outbound HTTP POST. The phone shows it through the ntfy app, so delivery does
not depend on the page, a service worker or a secure context. The endpoint is
for local scripts only: loopback peer, no `Origin`, no proxy headers, loopback
`Host`, and an `X-Notify: 1` header. It is rate limited and size capped. Setup
and limits are in [NOTIFICATIONS.md](NOTIFICATIONS.md).

---

## Self-check

Every function, class, constant, and file/line reference above was
confirmed to exist in the actual source via direct reading and `grep`
against `server/server.py`, `web/index.html`, `web/sw.js`, and
`android/app/src/main/java/com/mla/remote/MainActivity.kt` at the paths
listed at the top of this document, cross-checked against `PROTOCOL.md`.
One notable negative-result check: `MainActivity.kt` was grepped for
`onKeyDown`/`onKeyUp`/`dispatchKeyEvent`/`KEYCODE_BACK` and none of those
appear anywhere in the file — §8.4 is written to reflect that accurately
(the file avoids the bug pattern by using `onBackPressed()` directly, not
by having and then fixing a broken `onKeyDown` override). No benchmark
numbers, timing measurements, or byte-size figures are asserted anywhere in
this document beyond what's stated as verified project fact or directly
computable from the read source (e.g. `blob.size / 1024`, which is a
formula in the code, not a measured result).


## B15 Usage insights: local aggregate only

Usage insights is an optional server-local counter file, enabled only by `--usage-insights PATH` together with a PIN. It is not a machine-activity profile. The server holds seven fixed counters in memory and increments one only after an authenticated optional capability succeeds: previous-window switching, text send, clipboard snapshot, file pull, log snapshot, or event-rule arm/disarm.

The state contains at most three calendar-month buckets and no event records. It deliberately excludes screen data, typed text, clipboard/log/file contents, names, paths, rule details, hosts, timestamps, durations, session metadata, and diagnostics. The store performs no disk I/O on an eligible action. It flushes atomically at most once per 60 seconds when an action has made it dirty, and on graceful shutdown. A malformed or unwritable state disables only insights for that process; desktop control continues.

The authenticated client receives a capability marker when the server was opted in. The Settings card stays absent otherwise. A person presses Refresh to request a compact summary, which contains only fixed display labels, aggregate totals, and a coarse coverage state. Clear usage history sends a pathless authenticated request and atomically writes an empty valid state. The client retains no result in browser storage and performs no polling or background request.
