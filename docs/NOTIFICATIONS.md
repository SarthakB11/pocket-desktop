# Notifications

Get a push on your phone when something on the laptop finishes. No account, no keys: it uses
[ntfy](https://ntfy.sh), and the topic name is the only secret.

## Setup

1. Install the ntfy app on your phone (Android or iOS).
2. Pick a long random topic and subscribe to it in the app, for example `pocket-k3v9x2q8m4r7w1zt`.
   Anyone who knows the topic can read and send, so make it unguessable.
3. Start the server with the topic URL:

   ```
   python server/server.py --pin 1234 --ntfy https://ntfy.sh/pocket-k3v9x2q8m4r7w1zt
   ```

   Or set `NTFY_URL`. To open the remote client when you tap the notification, add
   `--notify-click http://<laptop-ip>:8765` (or `NOTIFY_CLICK_URL`). The server cannot know its own
   address, so this is configured, never taken from a request.
4. Send a test:

   ```
   curl -H "X-Notify: 1" -d "Build finished" http://127.0.0.1:8765/notify
   ```

   `202` means it was queued. `404` means `--ntfy` is not set. `403` means a safety check refused the
   request (see below).

## Calling it from other tools

Any command can notify when it ends:

```
make build; curl -s -H "X-Notify: 1" -d "Build finished: exit $?" http://127.0.0.1:8765/notify
```

For Claude Code, add a `Stop` hook in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "curl -s -H 'X-Notify: 1' -d 'Claude is done' http://127.0.0.1:8765/notify"
          }
        ]
      }
    ]
  }
}
```

Check the hook format against your Claude Code version. Hooks run on the laptop, so `127.0.0.1` is correct.

## Command-finished wrapper

`tools/pd-notify` (POSIX shell) and `tools/pd-notify.cmd` (Windows) run a command, keep its exit code,
and send one notification when it ends:

```
tools/pd-notify make build
PD_LABEL=nightly tools/pd-notify ./train.sh
```

The message holds only the status, exit code, duration and the optional `PD_LABEL` (40 characters at most),
for example `nightly: Done: exit 0 in 12m 3s`. It never contains the command line, paths, environment
values or output. If the notification cannot be sent, the wrapped command's exit code is unchanged.
The wrapper needs `curl` (`curl.exe` ships with current Windows) and gives up after 5 seconds.

Where it sends:

- `NTFY_URL` set: it posts straight to that URL. The URL is passed to curl on stdin, so it does not show in
  the process list, and the wrapper never prints it. Use this from WSL.
- `NTFY_URL` not set: it posts to this server's `/notify` at `127.0.0.1` (port from `PD_PORT`, default 8765).
  The server must be running with `--ntfy`.

WSL note: in WSL2's default NAT mode, `127.0.0.1` inside WSL is WSL itself, not the Windows host where the
server runs, so the `/notify` path does not reach it, and `/notify` stays loopback-only on purpose. From WSL
set `NTFY_URL` in your shell environment (treat it like a password). With WSL mirrored networking, or in a
native Windows shell, the `/notify` path works.

Ctrl+C: the POSIX wrapper stays alive while the command is interrupted, then sends the notification with the
command's exit code (130 for SIGINT). In `cmd.exe`, Ctrl+C on a batch file asks "Terminate batch job (Y/N)?";
answering yes ends the wrapper before it can notify.

## iOS

The simplest path on iOS is the public `ntfy.sh` server: the app receives pushes through Apple's
notification service with no setup. A self-hosted ntfy server needs `upstream-base-url: https://ntfy.sh`
in its config so iOS devices get woken up; see the ntfy docs.

## Privacy

With public `ntfy.sh`, the service sees the message text and the topic. Keep messages generic ("Build
finished", not file names or code) and treat the topic as a password. The server never puts the PIN or
anything from the remote session into a notification, and never prints or logs the ntfy URL.

## Limits and safety

- `/notify` is for local scripts only. It accepts a request only from a loopback peer, with no `Origin`,
  no proxy headers, a loopback `Host`, and the `X-Notify: 1` header. Do not expose it through a reverse
  proxy or `tailscale serve`; requests arriving that way are refused on purpose.
- Messages are one line, 200 characters at most, 4 KiB request body at most.
- Rate limit: about one per second with a burst of five, then `429`.
- Delivery is fire and forget: a failure to reach ntfy is logged (error class only) but not reported to the caller.

## Event rules (opt-in, Windows only)

`--event-rules-config PATH` (requires a PIN) lets the operator define up to 8 one-shot rules: a
`process` rule fires when every instance of an image name has exited, a `window` rule fires when a
title substring match starts or ends. The phone can only arm or disarm a configured id; it cannot
supply a name, title, path or PID. A rule fires once, then disarms. Jobs running inside WSL are not
visible to these rules.

- The notification text is the operator's label plus a fixed suffix (`process exited` or
  `window state changed`). No title, image name, PID or screen content is ever sent or logged.
- A change must hold for two consecutive polls. A probe error, timeout or empty result counts as
  unknown and never fires; three unknown polls in a row disarm everything silently.
- Limits: at most 3 event notifications in a burst (refill one per minute) and 20 per hour, shared by
  all clients. Armed rules expire after `max_armed_minutes` (default 720, max 1440). Nothing is
  persisted, so a server restart disarms all rules.
- With no armed rule the server does no polling at all.
