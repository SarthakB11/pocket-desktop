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
