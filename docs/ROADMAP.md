# Roadmap

Product audit, UX research and a prioritized feature list for pocket-desktop.

Scope of this document: what is clunky today, why, and what to build next, in order. It is based on
reading `server/server.py`, `web/index.html`, `web/sw.js`, `web/manifest.webmanifest`, the Android
wrapper config, `README.md` and `docs/PROTOCOL.md` at `main`. Nothing here was measured on a
physical phone unless it says so; claims that need a device repro are marked **(verify on device)**.

Guiding rule, unchanged: stay small. Single-file client, zero client dependencies, a server that is
still one readable file. Anything that would break that is flagged **BLOAT** and kept out of Tier A.
Trust model, unchanged: LAN or Tailscale only. Nothing below involves exposing the server to the
public internet.

## 1. Audit

### 1.1 Does the Service Worker, PWA install or Web Push work today?

Short answer: **not over the plain-HTTP URLs this project tells you to use.**

- Service workers and the Push API are available only in secure contexts. A secure context is HTTPS
  or `localhost`/`127.0.0.1`
  ([MDN: Service Worker API](https://developer.mozilla.org/en-US/docs/Web/API/Service_Worker_API),
  [MDN: Secure contexts](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Secure_Contexts)).
- The server serves plain HTTP/WS (the README says so under Security). The phone opens
  `http://192.168.x.x:8765` or `http://100.x.x.x:8765`. Neither is `localhost`, so neither is a secure
  context. On a non-secure origin `navigator.serviceWorker` is simply absent.
- `web/index.html` guards the registration with `if ("serviceWorker" in navigator)`, so the failure
  is silent: no error, no SW, `web/sw.js` never runs. The "offline shell" and the network-first
  fetch handler in it are dead code on the real deployment. The only place it runs is
  `http://127.0.0.1:8765` on the laptop itself.
- Consequences:
  - **Web Push cannot work** on these origins. It needs a registered service worker plus a push
    subscription, and the subscription step is also secure-context only.
  - **Installability is weaker than the README implies.** Chrome's install flow and `display:
    standalone` from the manifest are tied to secure-context PWAs. Over HTTP, "Add to Home Screen"
    most likely produces a plain shortcut that opens in a normal browser tab with an address bar, so
    the screen budget in landscape is worse than intended **(verify on device)**. iOS Safari's
    "Add to Home Screen" with `apple-mobile-web-app-capable` is a separate legacy path and may still
    give a standalone window **(verify on device)**.
  - Other secure-context-only APIs we would want are also unavailable over HTTP: Screen Wake Lock
    ([MDN](https://developer.mozilla.org/en-US/docs/Web/API/Screen_Wake_Lock_API)) and the async
    Clipboard API. `requestFullscreen()` does not need a secure context, which matters for rotation
    (section 2).
  - The Android wrapper loads the same HTTP origin in a WebView with `usesCleartextTraffic="true"`,
    so it has the same limits. It does set `FLAG_KEEP_SCREEN_ON`, which is why wake lock is already
    solved there and not in the browser.
- **What this decides:** phone notifications cannot be delivered by the PWA itself. They must come
  from a channel that does not depend on the page's origin (section 3).
- The one way to make the PWA path real is HTTPS on a trusted hostname. Tailscale can issue a real
  Let's Encrypt certificate for the laptop's `*.ts.net` name
  ([Tailscale: Enabling HTTPS](https://tailscale.com/kb/1153/enabling-https)). Tradeoff, per that
  page: the machine name is published in the public Certificate Transparency log, and certs from
  `tailscale cert` need renewing every 90 days. This is an optional upgrade, not a prerequisite.

### 1.2 Experience gaps in the client

Grouped by how they hurt. Items 1 to 3 are the confirmed pain points.

**Orientation**

1. No rotate control. The manifest says `"orientation": "any"` and the CSS has a landscape media
   query, but orientation follows the OS. If auto-rotate is off (common), the only way to get
   landscape is to change a phone setting. There is no lock, no toggle, and no fallback.
2. The landscape layout is a squeeze, not a design. The top bar and toolbar shrink to 26px-high
   buttons and the toolbar is capped at `45vh`, so the phone's ~330-400px of height is shared between
   chrome and the stream. 26px is well under the usual 44-48px touch-target guidance.

**Controls and zoom**

3. Controls get lost around zoom. In the normal layout the bars live outside `#stage`, so zooming
   the canvas does not move them. The loss happens in immersive mode: `setImmersive(true)` hides
   `#topbar` and `#toolbar`, and the only way back is one 38px, 55%-opacity round button at the top
   right (`#immersiveRestore`). Keyboard toggle, Esc, arrows, `1:1` reset and settings all live in
   the hidden bars, so reaching any of them while zoomed means: tap restore, wait for the stage to
   resize and `clampView()` to re-clamp, use the control, then hide again. In practice that is the
   "zoom out to find the panel" loop. **(verify on device)** The fix does not depend on the exact
   trigger: controls must be a floating layer that never reflows the stage.
4. The restore handle sits over the remote screen's top-right corner, which is where window
   close/minimize buttons are, so it can hide what you are trying to tap.

**Navigation**

5. Direct absolute touch is the only mode. One finger always means "click or drag the mouse at that
   spot", so one finger can never pan the view. Panning needs two fingers, and while zoomed, two
   fingers are always zoom/pan, so two-finger scroll is disabled (the code comment points users to
   PgUp/PgDn).
6. No sense of where you are. There is no minimap, no viewport indicator, no "recenter", no fit /
   1:1 / fit-width presets. The only zoom control is `1:1` (reset to 1x), shown in the top bar.
7. Dragging a window while zoomed cannot cross the visible edge. There is no edge auto-pan during a
   drag, so moving anything across the zoomed area is a series of drag, release, pan, repeat.
8. The view never follows activity. Typing, a new dialog or the cursor moving off-view do not pan
   the view.
9. Zoom is a CSS transform of a 1280px-wide JPEG (`--width` default), up to 6x. Zooming in to read
   small text magnifies a downscaled image; there is no way to ask the server for a native-resolution
   crop. Reading text via zoom is blurry, so users zoom more and lose more context.
10. The remote cursor is not visible. To my knowledge `mss` does not capture the mouse pointer, and
    the protocol has no cursor message, so in direct-touch mode you cannot see where the pointer is
    or what it is hovering. This also blocks a trackpad-style mode, which needs a pointer to steer.
11. Double-tap is already double-click, so the common "double-tap to zoom" gesture is unavailable
    without a mode switch.

**Input**

12. Keyboard: no way to hold Ctrl/Alt/Shift/Win and then tap a letter from the soft keyboard. Only
    Ctrl+C and Ctrl+V are on the quick bar; everything else is in the Claude Code palette. F-keys,
    Ctrl+A/Z/X/S, Win+L and similar need a modifier row or sticky modifiers.
13. No clipboard path in either direction. "Type text" via the soft keyboard works, but there is
    no send-this-text field, and read-back of the laptop clipboard is not possible.
14. Presets are Start-menu typing (`win`, type `chrome`, `enter`) with 120ms sleeps. They break if
    search results shift, the Start menu is slow, or the locale differs. Fine for a demo, brittle
    for daily use.

**Connection and status**

15. Silent HTTP-only failures: no SW, install is a shortcut, wake lock missing. None of this is
    surfaced to the user.
16. Connection state is a 11px dot plus an `-- fps` label. There is no "server unreachable, are you
    on the right network?" message; a dead address shows "Connecting..." indefinitely.
17. No stale-connection watchdog. The client never sends `ping`. If the phone sleeps and the TCP
    session dies quietly, the dot can stay green until the OS notices; `visibilitychange` only
    reconnects when not authenticated.
18. PIN entry uses `window.prompt` (unmasked, unstyled, not reliably supported in every WebView) and
    the PIN is stored in `localStorage` as plain text. Acceptable under the LAN trust model, but
    not "ready for market".
19. Accessibility: icon-only buttons rely on `title`, with no `aria-label`; `user-scalable=no`
    disables browser zoom for low-vision users. Cheap to fix.

### 1.3 Correctness and robustness (server and protocol)

- **No Origin check on `/ws`.** With no PIN set, any web page open in a browser that can reach the
  server can open a WebSocket to it (cross-site WebSocket hijacking) and drive the machine. With a
  PIN it still lets a hostile page try PINs from the user's network position, subject to the 30s
  lockout. A one-line `Origin`/`Host` match check is the fix.
- **Slow client slows capture for everyone.** `broadcast_bytes` awaits each client's send inside the
  capture loop. There is no frame dropping or adaptive quality, so a weak cellular link raises
  latency for the stream rather than lowering fidelity. Tolerable for one phone; worth a
  skip-if-send-pending rule.
- **Windows secure surfaces.** UAC prompts, the lock screen and Ctrl+Alt+Del run on a secure
  desktop that normal-user capture and injection cannot reach; expect a frozen or black stream there
  **(verify on device)**. Document it rather than promise it.
- **Single-monitor selection is a CLI flag** (`--monitor`), not a client control.
- The protocol is small and consistent with the code (`docs/PROTOCOL.md` matches `handle_text_message`).
  Any feature that touches it (cursor position, region-of-interest crop, notify) must update both
  files and the doc in one PR, as the doc already requires.

## 2. UX research

Six practices from shipping remote-desktop and screen-streaming apps and from the web platform,
each mapped to this project.

1. **Offer two input models and let the user switch: touch (direct) and cursor/trackpad.**
   Microsoft's Remote Desktop client has Touch mode and Mouse Pointer mode, and reports from its
   users show people want the choice remembered between sessions rather than reset
   ([Microsoft Q&A: Android RD client mode](https://learn.microsoft.com/en-us/answers/questions/64204/is-there-anyway-to-make-the-android-rd-client-auto)).
   RealVNC Viewer's mobile app defaults to a trackpad where dragging moves the remote cursor and a
   tap clicks ([Google Play listing](https://play.google.com/store/apps/details?id=com.realvnc.viewer.android));
   StarDesk documents the same split as Touch Mode versus Cursor Mode
   ([StarDesk](https://www.stardesk.net/blog/stardesk-touch-cursor-mode.html)).
   *Here:* keep direct touch as the default, add a persisted Pan/Click toggle first (cheap), and a
   trackpad mode later (needs a cursor-position message).

2. **Give zoomed-in panning a dedicated, always-reachable affordance.** Microsoft's iOS client added
   a "pan knob": press it and drag to move around a zoomed session, and in pointer mode pushing the
   cursor against an edge pans the view
   ([Techworm on the 10.1.3 release](https://www.techworm.net/2020/08/microsoft-remote-desktop-mobile-app-ios.html)).
   *Here:* a minimap plus edge auto-pan during drag, so panning never competes with click/drag
   gestures.

3. **Keep the control surface as a floating layer that survives zoom and never reflows the stage.**
   Splashtop's Android app defaults to touch mode, where tapping clicks and drag scrolls or pans, so
   navigation gestures are kept distinct from clicking
   ([Splashtop Business: pan and scroll in touch mode](https://support-splashtopbusiness.splashtop.com/hc/en-us/articles/360054372752-Screen-Pan-and-Scrolling-on-Android-Business-App-using-Touch-Mode)).
   RealVNC likewise keeps the interaction mode switch (Mouse or Touch panel) on a toolbar button
   rather than inside the session surface
   ([RealVNC Help Center](https://help.realvnc.com/hc/en-us/articles/360018541231-Using-RealVNC-Viewer-for-Mobile-to-control-a-remote-device)).
   *Here:* one small draggable dock (collapsed to a single translucent button, expanded to the six
   actions people use) as a `position: fixed` layer above the stage. Toggling it must not resize
   `#stage`, so `clampView()` is never re-run and zoom state is untouched.

4. **Rotation: lock via the Screen Orientation API after fullscreen, and provide a non-API
   fallback.** `screen.orientation.lock()` can lock to portrait or landscape, but the MDN example
   requires entering fullscreen first, and it rejects when the document is hidden or the browser
   does not support the requested lock
   ([MDN: ScreenOrientation.lock()](https://developer.mozilla.org/en-US/docs/Web/API/ScreenOrientation/lock)).
   The project already has a Fullscreen button, and `requestFullscreen()` does not require HTTPS.
   iOS Safari does not, to my knowledge, support orientation lock at all **(verify on device)**.
   *Here:* a Rotate button that tries fullscreen plus `lock()`, and falls back to rotating the
   client's own layer 90 degrees with a CSS transform. The fallback needs `mapPoint()` to apply the
   inverse rotation, because `getBoundingClientRect()` returns an axis-aligned box that no longer
   matches the canvas axes.

5. **Keep the screen awake while the session is active, and tell the user.** The Wake Lock API
   exists for this and MDN recommends showing its state and a way to turn it off, re-requesting it
   when the page becomes visible again
   ([MDN: Screen Wake Lock API](https://developer.mozilla.org/en-US/docs/Web/API/Screen_Wake_Lock_API)).
   It is secure-context only, so it works on the Android app (already keeps the screen on) and over
   Tailscale HTTPS, not on plain-HTTP browser tabs.
   *Here:* feature-detect, show a lock icon state, and say honestly when it is unavailable. Do not
   ship a hidden-video "NoSleep" workaround (BLOAT, battery cost).

6. **Make notification payloads the topic's only contract and treat the topic as a secret.** ntfy's
   publish model is a plain HTTP POST to a topic with optional title, priority, tags and a click-URL
   header, with no sign-up; the docs state that the topic is effectively the password
   ([ntfy: publishing](https://docs.ntfy.sh/publish/)). *Here:* a notification is a one-line event
   plus a tap-to-open link back to the client URL, never screen content.

## 3. Phone notifications: options for plain HTTP, no paid account, lightweight

What the owner needs: "something finished or needs me" on the phone while the laptop is elsewhere.
Because the PWA cannot receive Web Push (1.1), delivery has to be independent of the page.

| Option | Works over plain HTTP origin? | Server-side cost | One-time user setup | Third party sees | Verdict |
| --- | --- | --- | --- | --- | --- |
| **ntfy** (public `ntfy.sh` topic, or self-hosted) | Yes. The phone uses the ntfy app, not the page. | One HTTP POST using `aiohttp` (already a dependency). No keys, no SDK. | Install the ntfy app (Play Store, F-Droid or App Store), subscribe to one random topic. | Public `ntfy.sh`: the message text and topic name. Self-hosted: nothing leaves your network, but see iOS note. | **Recommended** |
| Web Push (VAPID) | **No.** Needs a service worker and push subscription, both secure-context only. Works only after adding HTTPS (e.g. Tailscale cert). | Adds `pywebpush` plus a crypto dependency, key generation, subscription storage and an endpoint. | HTTPS, then permission prompt per device; iOS also needs the PWA installed. | The browser vendor's push service (Google/Apple/Mozilla). | Reject for now: **BLOAT**, and blocked by 1.1. |
| Telegram bot | Yes. The phone uses the Telegram app. | One HTTPS call to the Bot API, but needs a bot token and chat id in server config. | Create a bot via BotFather, find chat id, paste token. | Telegram sees every message; messages are not end-to-end encrypted for bots. | Viable fallback, heavier setup, a long-lived credential on the laptop. |
| Native Android FCM | Yes, from the Android wrapper. | Service account credential on the laptop or a relay, plus `google-services.json`, Firebase SDK and Gradle changes in the wrapper. | Create a Firebase project. | Google. | Reject: **BLOAT**, ties the wrapper to Google, and iOS is not covered. |

Notes on ntfy specifically:

- Android: the app uses a foreground service for instant delivery. The Play Store flavor uses
  Firebase only for the `ntfy.sh` host; the F-Droid flavor does not use Firebase at all, and
  self-hosted servers use the foreground-service path
  ([ntfy: subscribe from your phone](https://docs.ntfy.sh/subscribe/phone/)). There is a permanent
  low-priority notification when instant delivery is on, which the user can hide.
- iOS: the ntfy docs say a self-hosted server needs `upstream-base-url` pointed at `ntfy.sh` to get
  iOS push, otherwise delivery can lag by tens of minutes
  ([ntfy: configuration](https://docs.ntfy.sh/config/)). On iOS the zero-effort path is the public
  `ntfy.sh` topic.
- Privacy: with public `ntfy.sh` a third party relays the text you send. Mitigations: use a long
  random topic (the topic is the secret), keep messages generic ("Build finished", "Claude is
  waiting"), never include screen content, file paths with sensitive names, or the PIN. Self-hosting
  on the laptop or a tailnet box removes the relay on Android.
- Trust model: this is outbound-only from the laptop (one POST per event). It does not open any
  inbound port and does not change the LAN/Tailscale exposure.

**Recommendation: ntfy, public topic by default, self-hosted as the privacy option.** It is the
only option that needs no account, no keys, no client code and no new dependency, and it works
today on the HTTP origin. Staged plan:

1. Docs-only (zero code): README recipe, "notify me when a command or an agent finishes".
   `curl -H "Click: http://<tailscale-ip>:8765" -d "Claude finished" ntfy.sh/<random-topic>` from
   a Claude Code hook or the end of any long command. The `Click` header makes tapping the
   notification open the client.
2. Small server convenience: a `--ntfy <url>` flag plus a loopback-only `POST /notify`
   (reject any peer that is not `127.0.0.1`/`::1`) so local scripts and hooks do not each need the
   topic URL. About 25 lines. Added to `docs/PROTOCOL.md` as an HTTP endpoint.
3. Optional later: notify on "client connected" for security awareness. Still no inbound exposure.

One-time user setup: install the ntfy app, subscribe to the topic, set `NTFY_URL` (or `--ntfy`).

## 4. Prioritized features

Ordering is by user impact on the confirmed pain points first, then market-readiness. "Done looks
like" is the acceptance bar a reviewer can test on a phone.

### Tier A -- market-ready core

| # | Feature | Done looks like | Size and bloat check |
| --- | --- | --- | --- |
| A1 | **Rotate button** (pain point 1) | One tap switches portrait/landscape with OS auto-rotate off. Tries fullscreen plus `screen.orientation.lock()`; on failure (including plain HTTP or iOS) falls back to a 90-degree CSS rotation of the app layer. Taps land on the right pixel in both. Choice persists across reloads. | Client only, ~40 lines. The inverse-rotation in `mapPoint()` is the risk; needs a test pass at 1x and at 4x zoom. |
| A2 | **Floating control dock** (pain point 2) | A draggable, translucent `position: fixed` pill with: keyboard, Esc, rotate, fit/1:1, recenter, settings. Opening or closing it does not resize `#stage` or change zoom. At 4x zoom, in immersive mode, the on-screen keyboard and Esc are reachable in at most two taps with no zoom change. Buttons at least 44px. Position persists. Immersive mode becomes "dock only", not "hide all". | Client only, ~80 lines of CSS and JS, replaces the single `#immersiveRestore` handle. No dependency. |
| A3 | **Navigation set** (pain point 3) | (a) Minimap in a corner while zoomed, showing the viewport rectangle; dragging it pans, tapping it jumps. (b) Fit, 1:1, and recenter actions. (c) Edge auto-pan while dragging at zoom greater than 1. (d) A persisted Pan/Click toggle: in Pan, one finger pans and never clicks; in Click it is today's behavior. Moving a window across a 3x-zoomed screen takes one drag. | Client only, ~120 lines. The minimap reuses the last decoded frame (a second small canvas, no extra network). Watch the line budget. |
| A4 | **Phone notifications via ntfy** | Stage 1 and 2 of section 3 shipped: README recipe, `--ntfy`, loopback-only `POST /notify`, protocol doc entry. A `curl` or hook on the laptop produces a phone notification in seconds; tapping it opens the client URL. Server rejects non-loopback callers. | ~25 server lines, no new dependency. No client change. |
| A5 | **Honest connection and install story** | README states plainly that SW/install/Web Push need HTTPS and that notifications use ntfy. The client shows what is true: "unreachable: check you are on the same Wi-Fi or Tailscale", reconnect state, and a stale-stream watchdog (no frame or pong for N seconds triggers reconnect). Optional documented `tailscale serve`/`tailscale cert` HTTPS recipe, labelled as an upgrade. | Client ~30 lines, README only otherwise. Do not add a TLS stack to the server. |
| A6 | **Security: `Origin` check on `/ws`** | A WebSocket upgrade from a page whose `Origin` host does not match the `Host` header is refused. A test shows a cross-origin attempt is rejected and same-origin works. | ~8 server lines. |
| A7 | **Input polish** | A modifier row (sticky Ctrl, Alt, Shift, Win) that combines with the next soft-keyboard key, plus F-keys and Ctrl+A/Z/X/S. In-page masked PIN entry replaces `window.prompt`. Icon buttons get `aria-label`. | Client ~60 lines. Remove `user-scalable=no` only if it does not break the gesture layer; otherwise note why it stays. |
| A8 | **Keep-awake toggle** | A visible on/off Wake Lock toggle where the API exists; a one-line explanation where it does not (plain HTTP). No hidden-video hack. | Client ~20 lines. |

Order of work: A2 first (it removes the day-to-day friction and A1/A3 hang off it), then A1, A3,
A4, A6, A5, A7, A8. A4 and A6 are independent server-side items and can ship in parallel.

### Good to have (backlog)

- Trackpad mode: one finger moves a visible cursor, tap clicks. Needs a `{"t":"cursor","x","y"}`
  server message (a few lines using `pynput`) and an overlay in the client. Medium; schema change.
- Native-resolution zoom: a `{"t":"view", ...}` crop request so zoomed text is sharp. Medium;
  protocol and encoder change; skip if width slider is enough.
- Follow-cursor / follow-caret auto-pan.
- Frame dropping and adaptive quality for slow links (skip send when the previous is pending).
- Multi-monitor switcher in the client instead of `--monitor`.
- Clipboard: send-text field now DONE (B7: single-line Unicode injection, no Enter). Clipboard readback DONE (B7: opt-in with --clipboard-read, one snapshot per explicit tap, read-only). Continuous two-way sync deferred (would need polling or watcher, plus phone clipboard permission, plus auto-copy on result).
- Presets: user-defined DONE (B4: `--presets <path>` loads laptop-file-only JSON). Per-app launch and phone editing deferred.
- Connection quality indicator (RTT from `ping`/`pong`, bandwidth).
- Reconnect backoff reset on network change (`online` event).
- Haptic tap feedback via `navigator.vibrate` where supported.
- Notify on client connect / disconnect for awareness.
- Android wrapper: fix orientation setting, notification-tap deep link, Gradle release signing.
- Windows secure-desktop caveats documented (UAC, lock screen).

### Explicitly not recommended (BLOAT or off-ethos)

- Web Push and a service-worker caching strategy: blocked by plain HTTP, and `sw.js` has no job
  on this deployment. Consider deleting the registration or leaving it for the HTTPS path.
- WebRTC, H.264/WebCodecs streaming: large rewrite, different project.
- FCM or any Firebase SDK in the wrapper.
- A client framework, bundler, minimap or gesture library: all of the above are doable in plain JS.
- A TLS or certificate manager in the server. If HTTPS is wanted, put Tailscale in front.
- Accounts, a relay or cloud service of our own.
- Any public-internet exposure, port forwarding or tunneling service.

## 5. Tier B -- personalized (experimental)

These are inferred from the owner's own usage over roughly the last two months. They are ideas to
test, not commitments, and each one must still pass the "lightweight" bar of section 4.

### What the data was, and was not

Sources, all local and read-only: shell history (about 1.6k lines), commit timestamps and changed
file types across 47 local repositories, the assistant workspace's dated work summaries, recently
modified file types, and which dev tools are installed. Only counts and categories were used; no
file contents, names, hosts or credentials are recorded here.

What it could not tell me:

- This machine is a Linux (WSL2) environment. The Windows laptop that pocket-desktop actually
  controls is probably the host of this WSL instance, but its own app launches, window usage,
  browser history and shortcuts are invisible from here. Anything about Windows-side apps (Excel,
  a browser, PDF viewers) is inferred from the files produced, not observed.
- No notification history exists, so "what deserves a ping" is a guess from job types.
- Shell history has no timestamps, so command counts show mix, not when things ran.
- Nothing shows what the owner does from the phone today, as that has not run on a real phone yet.

### Usage profile (aggregate)

- Terminal work is dominated by AI coding CLIs: about 450 of 1.6k history lines (roughly 28%) start
  or resume an agent session; `cd` is the next largest at about 530 lines, then package-manager
  commands (about 170, mostly npm) and `tmux` (9 lines).
- Commits (about 335 in 60 days, spread over a handful of the 47 repos, with one dominating) land in every part of the
  day: about 12% before 06:00, 30% in the morning, 26% in the afternoon, 32% in the evening. Thursday
  is busiest (about 25%); Monday is quietest (about 3%). Weekends are used (about 31%).
- Languages by changed files: Python far ahead (about 2.4k files), then Markdown, JSON, YAML and
  some JS/TS. Other file types in recent work: HTML (about 35), PDF (about 25), CSV (about 18),
  XLSX (about 8), plus many `.log` files (about 40).
- Recent assistant summaries are mostly long optimization or data-processing runs, spreadsheet
  deliverables, HTML review pages, and merge-request work.
- Memory is routinely tight on this machine, so a remote viewer that stays cheap matters.

### Ranked features

| Rank | Feature | Evidence from usage | Effort | Lightweight impact |
| --- | --- | --- | --- | --- |
| B1 | **"Command finished" notifier**: a one-line `pd-notify -- <command>` wrapper (and a shell function) that runs a command and sends the exit status and duration through the existing `/notify` | Long solver and data runs are the dominant recent workload; work happens at all hours, including evenings and weekends, so the owner is often away from the screen while a job runs | S | Zero client change, zero new dependency; builds on shipped ntfy support |
| B2 | **Terminal-first view**: a "text mode" that crops and zooms to the active terminal window and re-sends it at higher JPEG quality and lower FPS | About 28% of shell history is agent CLIs and a large share is plain `cd`/`ls`/`git`; the phone is mostly reading scrolling text | M | Lower bandwidth than full-screen streaming; one crop request in the protocol |
| B3 | **Soft keys for agent CLIs**: configurable preset row with Enter, Esc, Tab, Shift+Tab, Ctrl+C, Up/Down, "y", "n", "continue" | Agent CLIs are the most frequent terminal command; they need approval keystrokes and interrupts that phone keyboards make awkward | S | Client only, a few dozen lines on top of the sticky-modifier work |
| B4 | ~~**User-defined presets stored on the server** (JSON file): app launchers and text macros~~ **SHIPPED** (narrowed: laptop-file-only, startup load, read-only phone surface) | Repeated actions are narrow and personal (a handful of tools, repeated prompts); hard-coded presets cannot follow that | S-M | Small server endpoint and client list; replaces hard-coded macros. **Shipped without phone editing, hot reload, long paste and programmable macros; those deferred.** |
| B5 | **Follow mode** (narrowed): opt-in, client-local; keeps the last-changed screen region in view while zoomed, plus a one-tap Jump to latest | Reading scrolling output at high zoom means constant manual panning. The server only skips identical frames and sends no changed-region data, so detection is a coarse 96x54 luma diff in the browser (max 4 Hz) | M | No server or protocol change; no OCR or caret tracking |
| B6 | **Window switcher list**: a list of open windows with tap-to-focus, instead of Alt+Tab guessing | Work spans several terminals, an editor and a browser at once, usually in different tmux or window contexts | M | One `EnumWindows` call on demand; no polling |
| B7 | ~~**Two-way clipboard / send text**~~: **DONE** — single-line Unicode send via SendInput (no Enter), opt-in clipboard snapshot with `--clipboard-read` | Frequent long prompts and commands are typed or pasted; typing them on a touch keyboard is the slowest part | S (send only), M (two-way) | Send-text works over plain HTTP; clipboard readback implemented as read-only snapshot, no continuous sync |
| B8 | **Quick file pull**: tap to download a recent file from a pinned folder (a CSV, XLSX, PDF or HTML report) to the phone | Deliverables are mostly spreadsheets, PDFs and HTML pages; the recurring need is to check or forward one, not edit it | M | One read-only endpoint on a whitelisted folder; no remote editing |
| B9 | **Log tail card**: tail the last N lines of a chosen log file as plain text in a panel, without streaming the screen | Many `.log` files appear in recent work; checking "is it still running, did it error" rarely needs pixels | M | Text only, a few KB per refresh; much cheaper than video for status checks |
| B10 | **Battery-friendly low-power mode**: auto-drop to 2 FPS and small width after 30 s of no input, return on touch | Sessions are long and spread over the day; most are watching, not driving | S | Client-side timer plus an existing quality message; saves phone and laptop battery |
| B11 | **Per-event notification rules** (narrowed, Windows-only): one-shot rules for a process image exiting or a window title state flipping, defined by the operator at startup and armed or disarmed from the phone by id; the idle-to-active screen rule was dropped | Needed to cover jobs not started through B1 (for example one begun in an agent session) | L | Bounded polling only while a rule is armed (zero cost when idle); WSL jobs are invisible to it by design |

Order of work: B1 and B3 first (smallest, highest daily payoff), then B10, B4 and B7, then B2 and
B9, then B5, B6 and B8. B11 only if B1 turns out not to be enough.

### 5.1 Three-month aggregate insights (round 2)

A second pass over roughly the last 92 days, read-only, run from WSL with access to the Windows
user profile. Only counts and categories were kept: no file names, paths, hosts, command arguments,
commit messages or contents are recorded here. Numbers are approximate.

What changed since the first pass: the Windows side is now visible. That adds a PowerShell history
(about 3.0k lines, larger than the 1.6k-line WSL bash history), the Windows "recent files" list, and
a view of which Windows apps are installed. It still cannot show window usage or when things ran,
because neither shell history has timestamps.

**Profile**

- **Two shells, not one.** Of about 4.6k history lines, roughly a third are WSL bash and two thirds
  PowerShell. PowerShell is dominated by Python (about 23%), `cd` (20%), `git` (9%), agent CLIs
  (6%), `docker` (5%) and virtualenv activation; it also launches local web dev servers (Streamlit
  and uvicorn, about 115 lines) and hops into WSL (about 80 lines). In WSL bash, agent CLIs are
  about 29% of lines (including one personal alias), then `cd` and `npm`.
- **Agents run long and often unattended.** About 260 Claude Code session files over 11 projects and
  125 Kiro sessions in the window, some of which ran for hours and one that sat waiting for a
  human decision for about a week without anyone noticing. That last case is the strongest
  evidence in this document that "an agent needs me" is the notification that matters most.
- **Commits.** About 474 in 92 days on 41 active days across 15 active repositories; the top three
  hold about two thirds. Volume was uneven: about 423 in September and October, about 51 since
  (one project dominated recently). Time of day: evening 37%, morning 31%, afternoon 23%, overnight
  9%. Wednesday and Thursday together are 46%; weekends are 22%.
- **Changed files by type:** Python (about 870), Markdown (about 530), TypeScript (about 260), then
  JSON, PHP and HTML.
- **WSL file churn is data-shaped.** About 273k files modified in the window: JSON about 50%, CSV
  15%, Python 6%, PHP 6%, logs 5.5%, Go 4.5%. One top-level directory holds about 60% of them. This is
  batch data work, not hand-edited code.
- **Windows deliverables** (recent files): spreadsheets (about 20), archives (about 20), PDFs (17),
  HTML pages (16), Markdown (13), CSV (10), Word (4).
- **Tooling present:** Docker, Tailscale, Zoom and VS Code on Windows; Docker, Playwright, several
  agent CLIs, Go, Java, LaTeX and Pandoc in WSL. `tmux` is installed but barely used (9 history
  lines, no live sessions) and there are no cron jobs, so nothing is scheduled; work is started by
  hand.
- WSL gets about 7 GB of RAM and was repeatedly tight, so the "stay cheap" rule stands.

**Corrections to the first pass**

- B6 was justified partly by "different tmux contexts". The data does not support tmux as a
  workflow. B6-Lite (previous window) is still reasonable, but it is a window-switching feature, not
  a tmux one.
- B1 was built as a bash wrapper plus a `.cmd`. Since PowerShell is the bigger shell, the wrapper
  must be checked from a PowerShell prompt with a virtualenv active (B12).
- B8 allows `.xlsx`, `.pdf`, `.csv`, `.docx` and images. Archives and HTML show up in recent files
  but stay excluded on purpose: HTML is active content on the app origin, and archives would
  usually exceed the 5 MiB cap. No change.

**New candidates**

| Rank | Feature | Evidence | Effort | Lightweight impact |
| --- | --- | --- | --- | --- |
| B12 | ~~**PowerShell-native `pd-notify`**~~ **DONE, no new script needed**: tested from Windows PowerShell with a venv-style `PATH`; `pd-notify` resolves to the `.cmd`, exit codes and `--say` work. The test found and fixed a real bug: a wrapped `.cmd` (`npm`, `npx`) never returned, so it never notified | PowerShell is two thirds of shell history; Python is its top command | S | One `call` branch in the `.cmd` |
| B13 | ~~**"Agent is waiting" event-rule recipe**~~ **SHIPPED as B13-Lite, redirected** from a B11 window-title rule (a terminal window reports only its selected tab's title, and a WSL agent's title is unverified) to the agent's own hook: `pd-notify --say TEXT` sends one fixed text, never the hook payload, with a per-text cooldown; documented `Notification`, `Stop` and `StopFailure` hooks; fixed the NOTIFICATIONS hook example that could not work from WSL | Long unattended agent sessions; one stalled about a week | S | No server or client change |
| B14 | ~~**Local port watch**~~ **SHIPPED** as a B11 rule kind, with a different probe than first proposed: it reads Windows' TCP listener table instead of connecting, because a closed loopback port takes about 2 s to refuse on Windows, longer than the probe timeout. Measured: a service killed inside WSL leaves the table about 0.5 s later | About 115 launches of local web dev servers and about 170 Docker commands | M | Table read while armed only; no connection, no dependency, no client change; server +2.9 KB |

Order of work: B13 and B12 first (smallest, highest payoff), then B14. None of these changes the
single-file client or adds a dependency; B12, B13 and B14 are built (see above); each needs its own plan review
before code, as the earlier rounds did. Real-device checks (Windows, phone, ntfy) are still open
for everything in Tier B.

## Sources

- MDN, [Service Worker API](https://developer.mozilla.org/en-US/docs/Web/API/Service_Worker_API)
- MDN, [Secure contexts](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Secure_Contexts)
- MDN, [ScreenOrientation.lock()](https://developer.mozilla.org/en-US/docs/Web/API/ScreenOrientation/lock)
- MDN, [Screen Wake Lock API](https://developer.mozilla.org/en-US/docs/Web/API/Screen_Wake_Lock_API)
- Tailscale, [Enabling HTTPS](https://tailscale.com/kb/1153/enabling-https)
- ntfy, [Publishing](https://docs.ntfy.sh/publish/), [Phone app](https://docs.ntfy.sh/subscribe/phone/),
  [Configuration](https://docs.ntfy.sh/config/)
- Microsoft Q&A, [Android RD client input mode](https://learn.microsoft.com/en-us/answers/questions/64204/is-there-anyway-to-make-the-android-rd-client-auto)
- Techworm, [Remote Desktop iOS 10.1.3 (pan knob)](https://www.techworm.net/2020/08/microsoft-remote-desktop-mobile-app-ios.html)
- StarDesk, [Touch and Cursor mode](https://www.stardesk.net/blog/stardesk-touch-cursor-mode.html)
- Splashtop, [Pan and scroll in touch mode](https://support-splashtopbusiness.splashtop.com/hc/en-us/articles/360054372752-Screen-Pan-and-Scrolling-on-Android-Business-App-using-Touch-Mode)
- RealVNC, [Viewer for mobile](https://help.realvnc.com/hc/en-us/articles/360018541231-Using-RealVNC-Viewer-for-Mobile-to-control-a-remote-device),
  [Google Play listing](https://play.google.com/store/apps/details?id=com.realvnc.viewer.android)
