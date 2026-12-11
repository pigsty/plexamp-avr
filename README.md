# Plexamp AVR

A small systemd service that long-polls a local Plexamp instance and controls a Denon AVR. Playback powers the AVR on; idle playback starts a configurable standby timer. The AVR is only put into standby when its current input exactly matches the configured input.

The service keeps a single persistent telnet connection to the AVR (reconnecting
automatically if it drops) and tracks the power, input, volume and mute state of
zones 1–3 from the events the AVR sends. A mobile-first web UI and an HTTP API
expose basic controls for each zone.

AVR power is refreshed for all three zones every `avr_poll_interval_seconds`
(default `30`). Input and volume are refreshed for zones confirmed on. Z1 uses
separate `ZM?`, `SI?` and `MV?` queries; Z2/Z3 use bundled status replies, with
input/volume ignored while off. Polling discovers missed input changes and fires
the normal input hooks once; initial/reconnected state and unchanged polls do
not fire hooks. Set the interval to `0` to disable periodic polling; startup
synchronization, explicit queries and idle connection-health probes remain active.

All AVR traffic shares one bounded scheduler and one TCP socket. Foreground
commands take priority over follow-ups/restores and background refreshes, with
at least 50 ms between writes. Busy polling ticks are skipped, never queued or
replayed in a catch-up burst; a foreground command abandons the remainder of
an active poll after its current query finishes. The power-on/input-selection
delay also counts as busy. The queue holds at most 100 pending requests;
overflow, expiry and send failures are logged and reported as failures.

Safe status queries and guarded volume restores make at most three attempts
with exponential backoff and jitter, capped at 30 seconds. Queries use
`request_timeout_seconds` per attempt. Reconnects also back off up to 30 seconds.
User commands are never blindly replayed after a failed TCP write, because the
receiver might already have acted on part or all of it. A successful command
result means the write succeeded, not that an AVR echo was received. Queries
are serialized and matched to valid replies after their send boundary; Denon's
protocol has no request IDs, so a late identical reply or unsolicited event
cannot be distinguished perfectly from a solicited response.

## Install

On the Linux host running Plexamp and able to reach the AVR:

```sh
docker compose up -d --build
```

or

```sh
docker build -t plexamp-avr .
docker run -d \
  --name plexamp-avr \
  --network host \
  --restart unless-stopped \
  -v /etc/plexamp-avr.conf:/etc/plexamp-avr.conf:ro \
  -v "$PWD/data":/data \
  plexamp-avr
```

The container runs as UID/GID `1000:1000` by default. Prepare a bind-mounted
data directory so this user can write to it:

```sh
mkdir -p ./data
sudo chown -R 1000:1000 ./data
```

To run as your host account instead, pass `--user "$(id -u):$(id -g)"` to
`docker run` and make sure the mounted data directory is writable by that UID.

The installer uses only Python's standard library. Configure `plexamp_host`, `plexamp_port`, `avr_host`, `avr_input`, and `off_timer_seconds`. The Plexamp defaults are `localhost:32500`.

The last volume reported by the AVR is remembered separately for each zone and
input. After an input-selection or power-on command, the remembered volume is
restored when the AVR reports the matching status, or after five seconds,
whichever comes first. If the AVR does not confirm the restored volume, it is
retried with backoff, for at most three attempts in total. Inputs without a
remembered volume are left unchanged.
This applies to playback automation and API/web UI commands. A newer or
reported input change, power-off or manual volume command cancels an
outstanding restore, including pending retries.
Volumes are saved as `volumes.json` in `data_dir` and survive service restarts.
The old `preset_volume` setting is no longer used and can be removed.

Set the `MAX_VOLUME` environment variable to an integer from 0 to 98 (default
`75`) to cap app-controlled volume for all zones, including API commands,
the +/- buttons and remembered-volume restores. For Compose, for example,
run `MAX_VOLUME=65 docker compose up -d`; with `docker run`, add `-e MAX_VOLUME=65`.
The slider retains its full range while dragging and snaps to the limit on
release. AVR-reported volume is still displayed as-is; changes made on the
receiver itself are not limited. Increasing volume requires a known current
volume; otherwise the API returns `400`.

Denon encodes half-step volumes without a decimal point: `MV285` means **28.5**
on its 0-98 scale, not 285. `MAX_VOLUME` uses the decoded scale, so a limit of
`28` caps this command (and a remembered-volume restore) to `MV28`.
Startup logs show the effective `MAX_VOLUME`; volume-command debug logs also
show the decoded value alongside the raw command.

Web UI/API settings: `web_enabled` (default `true`), `web_host` (default `0.0.0.0`),
`web_port` (default `8080`), `avr_inputs`, a comma-separated list of inputs
offered in the web UI (defaults to common Denon sources), and optional
`avr_input_aliases`, a comma-separated list of `INPUT=Label` pairs for display
only. For example, `MPLAY=Apple TV` displays `MPLAY (Apple TV)` in the input
pickers; the AVR command and webhook value remain `MPLAY`.

Settings made in the web UI (currently webhooks) are saved in a config store
directory, `data_dir` (default `/data`), as `webhooks.json`. The Docker image
declares `/data` as a volume; mount a local directory there (as above, or
`./data` in `docker-compose.yml`) to keep webhooks across container re-creation
and to back them up or edit them on the host. A new `webhooks.json` is created
with mode `0600` because webhook URLs may contain tokens; if you change its mode,
it is preserved on later saves.

## Web UI

Open `http://<host>:8080/` on a phone or desktop. Tabs Z1, Z2 and Z3 select the
zone; each zone has power, input, volume (slider and −/+) and mute controls.
The power control shows the current state separately from its **Turn on** or
**Turn off** action. Controls pulse while a command awaits AVR confirmation;
errors appear beside the AVR connection status, which turns orange if a command
fails while the AVR remains connected. If volume is unknown, the slider and
volume-up control are disabled until the AVR reports a level; volume down
remains available. State updates arrive in realtime over a WebSocket.

![Main zone controls](docs/images/main-zone.png)

<details>
<summary>More views: webhook management and saved volumes</summary>

![Webhook management](docs/images/webhooks.png)

![Debug and saved volumes](docs/images/debug.png)

</details>

The Sound Mode card shows the current AVR sound mode above its buttons.
The input shortcut chips show the last four distinct inputs successfully selected
in this browser tab, most recent first, shared across zones. History survives
reloads for the browser session and is not shared with other browsers.
The **Debug** link at the bottom opens a page showing the saved volume levels for
each zone and input. Its Plexamp tile shows playback state and, while the
standby timer is active, a live countdown such as “Idle timer 33s remaining…”.
The countdown reserves space for its digits so updates do not shift the text.
The **Recent activity** card has tabs for the last 25 relevant AVR updates
(power, input, volume and mute), AVR commands, and webhook calls with their
results. Entries are newest first, refresh every two seconds while Debug is
open, and are kept in memory until displaced by newer entries or the service
restarts; there is no time-based expiry. The activity filter shows all entries,
successful activity (Info), or failed commands and webhook calls (Errors).
This is not the application log; application log retention depends on the
deployment's logging configuration.
Power-off clears the published input state. After a power-on, an input webhook
can fire only after the AVR reports its current input; a stale pre-power-off
input is never reused. Saved volume restoration is logged at INFO level, with
echo, timing and cancellation details at DEBUG level.

The **Hooks** tab lists the configured webhooks sorted by zone, event and value, and lets you add, edit,
**duplicate** (opens a pre-filled copy, handy for webhooks with similar URLs)
and delete them.
The **Input tags** card on the Hooks tab lets you tag inputs with comma-separated
labels (for example `CD` and `NET` tagged `music`), saved as `input_tags.json` in
`data_dir`. For an input-change webhook, choose **Tag: music** as the value to fire
whenever the zone switches to any input carrying that tag.
Mark a webhook as **Favorite** when adding or editing it to show a button in the
**Favorite webhooks** card on every zone page. Tap a button to queue
a manual call; it does not send an AVR command or require the AVR to be connected.
The UI outlines the button green for a successful HTTP result or red for a
failed result, with hook error details below the buttons. Feedback is
specific to the initiating browser tab and survives a reload in that tab.
If delivery cannot be determined, the UI reports that rather than claiming
success. The HTTP result is also recorded in the server logs.
Set an optional **Display name** for a favorite button; otherwise it uses the
webhook name, or the zone, event and value when no name is set.
Tap **Edit** on the Favorites card to drag hooks into order (or use **Move up/down**),
change display names, and choose a half-row or full-row width for each button.
Add existing hooks with the picker or **Remove** them from favorites without deleting
the hook or changing its automatic actions. **Save favorites** persists the layout
in `webhooks.json` for all browsers and zone pages; **Cancel** discards your edits.
Create new hook definitions in the Hooks tab.

On iPhone or iPad, open the web UI in Safari, tap **Share**, then **Add to Home
Screen**. The app opens without Safari chrome and has a dedicated home-screen
icon. Service-worker caching requires a secure context; use HTTPS for offline
app-shell support. On plain HTTP, the controls still require a live connection
to the server and AVR.

## Webhooks

Each webhook maps an AVR event to an HTTP call:

- **Zone**: `z1`, `z2` or `z3`.
- **Event** and **value**: `power` (`on`/`off`), `mute` (`on`/`off`) or
  `input` (a Denon source name such as `CD`, or empty for any input change).
- **Method**: `GET`, `PUT` or `POST`, with an absolute `http://` or `https://`
  **URL** and an optional **body** (sent for `PUT`/`POST` only, as
  `application/json` when it is valid JSON, otherwise `text/plain`).
- **Headers**: optional JSON object of HTTP header names and string values,
  for example `{"Authorization": "Bearer token"}`. Leave it empty for no
  custom headers. Existing webhooks without this field continue to work.
- **Enabled**: controls automatic event calls; disabled webhooks can still be called manually.
- **Favorite**: shows the webhook on the main page for manual calls (defaults to `false`).
- **Display name** (`displayName`): optional favorite button label, up to 100 characters.
- **Favorite order** (`favoriteOrder`): non-negative integer, defaults to `0`; ties retain creation order.
- **Favorite width** (`favoriteWidth`): `1` for half a row (default), `2` for a full row.

Webhooks fire for accepted power, input and mute commands sent through the API
or web UI, even if the AVR does not echo the command, and for independent state
changes reported by the AVR (e.g. `Z1 power off`, `Z2 input CD`). A matching AVR
echo of an API command is not sent twice. The state learned when first
connecting to the AVR does not trigger webhooks.
Calls are made in the background using `request_timeout_seconds`. Up to four
calls to the same hostname and effective port can run concurrently, while calls
for an individual webhook remain ordered; distinct hooks on the same host may
overlap. Hostnames are case-insensitive, and omitted ports use 80 for HTTP and
443 for HTTPS. A newer event replaces a pending call for the same webhook, and
queued calls older than 30 seconds are dropped, so not every event is guaranteed
to be delivered. The shared backlog holds up to 100 waiting calls, with a limit
of 20 per host.
Each call is logged at info level with its response code, for example:

```
INFO Webhook 'Lights off' (Z1 power off): POST http://192.168.1.5/api/scene -> 200
```

Connection failures are logged as warnings.

## API

The API is served under `/api` on the web port. **There is no authentication**;
only expose it on a trusted network. Zones are `z1` (main zone), `z2` and `z3`
(`1`, `2`, `3` and upper-case forms are also accepted). Request bodies must be
JSON with `Content-Type: application/json`.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/status` | Connection status, state of all zones, saved volumes per zone/input (`saved_volumes`) and Plexamp playback/idle timer |
| `GET` | `/api/debug/history` | Recent `avr_updates`, `avr_commands`, and `webhooks`, up to 25 entries each, newest first |
| `GET` | `/api/zones/{zone}` | State of a single zone |
| `GET` | `/api/inputs` | Inputs offered by the web UI |
| `POST` | `/api/zones/{zone}/power` | `{"power": "on"}` or `{"power": "off"}` |
| `POST` | `/api/zones/{zone}/input` | `{"input": "CD"}` (Denon source name; `SOURCE` follows the main zone in Z2/Z3) |
| `POST` | `/api/zones/{zone}/volume` | `{"volume": 45.5}` (0–98, capped at `MAX_VOLUME`, half steps on Z1, whole steps on Z2/Z3) or `{"volume": "up"}` / `{"volume": "down"}` |
| `POST` | `/api/zones/{zone}/mute` | `{"muted": true}` or `{"muted": false}` |
| `GET` | `/api/webhooks` | `{"webhooks": [...]}` |
| `POST` | `/api/webhooks` | Create a webhook (`201`) |
| `PUT` | `/api/webhooks/favorites` | Atomically replace favorites with `{"favorites": [{"id": "...", "displayName": "Lights", "favoriteWidth": 2}]}` in display order; omitted hooks are unfavorited, not deleted. Returns `{"webhooks": [...]}` |
| `GET` | `/api/webhooks/{id}` | A single webhook |
| `PUT` | `/api/webhooks/{id}` | Replace a webhook |
| `DELETE` | `/api/webhooks/{id}` | Delete a webhook |
| `POST` | `/api/webhooks/{id}/trigger` | Queue a manual call with `{}` as the JSON body (`202`); works regardless of enabled/favorite flags |
| `GET` | `/api/webhook-results/{requestId}` | Retrieve a tracked manual call's pending or completed result |
| `GET` | `/api/ws` | WebSocket status stream |

To track a manual call, send `{"requestId": "<32 lowercase hex characters>"}`
to its trigger endpoint. The 202 response echoes the ID; poll the result
endpoint for `{"state": "pending", "server_time": ...}` or
`{"state": "completed", "status": <HTTP status or null>, "completed_at": ...,
"server_time": ...}`. Times are Unix seconds; null status means the request
failed without an HTTP response. Completed results are retained in memory for
five minutes, subject to service restart; unknown or expired IDs return 404.
Tracking has a bounded capacity and rejected submissions return 503.

Status shape (`volume` uses Denon's 0–98 scale, where 80 is 0 dB; fields are
`null` until the AVR has reported them):

```json
{
  "connected": true,
  "max_volume": 75,
  "playback": {"state": "paused", "idle_remaining_seconds": 33.0},
  "zones": {
    "z1": {"power": "on", "input": "MPLAY", "volume": 45.5, "muted": false},
    "z2": {"power": "off", "input": "SOURCE", "volume": 30.0, "muted": false},
    "z3": {"power": "off", "input": "TUNER", "volume": 25.0, "muted": true}
  }
}
```

`GET /api/zones/{zone}` returns `{"zone": "z1", "connected": true, "power": ..., "input": ..., "volume": ..., "muted": ...}`.
Status responses and WebSocket messages include the configured `max_volume`.
`playback.state` is `unknown` until Plexamp reports a state or when polling fails.
`idle_remaining_seconds` is `null` when no idle timer is active, otherwise the
non-negative seconds remaining. Playback updates do not change the existing
standby rules; a failed poll leaves the automation timer unchanged.

Commands are sent to the AVR and acknowledged with `202 Accepted`:

```sh
curl -X POST -H 'Content-Type: application/json' -d '{"power": "on"}' http://localhost:8080/api/zones/z2/power
# {"zone": "z2", "command": "Z2ON"}
```

Webhook shape (`name`, `displayName`, `enabled`, `favorite`, `body` and `headers` are optional when creating):

```json
{"id": "6b977e6c58cf4d0d85782cc1b26a4bf4", "name": "Z2 CD", "displayName": "CD", "enabled": true, "favorite": false, "zone": "z2",
 "event": "input", "value": "CD", "method": "POST", "url": "http://192.168.1.5/hook", "body": "{\"on\": true}",
 "headers": {"Authorization": "Bearer token"}}
```

Because webhooks make the service send HTTP requests to arbitrary URLs, only
expose the API on a trusted network.

The resulting state change is reported by the AVR and published on the
WebSocket and in `/api/status`. Errors return JSON `{"error": "..."}` with
`400` (invalid value), `404` (unknown zone or path), `405` (wrong method),
`411` (missing `Content-Length`), `413` (body larger than 4 KiB, 64 KiB for
webhooks), `415` (not JSON), `426` (`/api/ws` without a WebSocket upgrade),
`500` (webhooks could not be saved to the config store) or `503` (AVR command
could not be sent, including disconnection, queue overflow or expiry; webhook
dispatcher unavailable or its queue full).

### WebSocket

Connect to `ws://<host>:8080/api/ws`. The server immediately sends the current
status and then a message whenever the state or AVR connection changes,
including changes made on the AVR itself or by another client:

```json
{"type": "status", "connected": true, "max_volume": 75, "playback": {"state": "paused", "idle_remaining_seconds": 33.0}, "zones": {"z1": {...}, "z2": {...}, "z3": {...}}}
```

Messages sent by the client are ignored; the server sends periodic pings.
Playback transitions and idle timer start/cancellation/expiry also publish status
messages. Clients can count down locally between messages without extra polling.
Browser connections whose `Origin` does not match the `Host` header are rejected
with `403`, so a reverse proxy must preserve the `Host` header.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The Docker end-to-end tests run the image's default entrypoint against local
mock Plexamp HTTP and Denon AVR TCP servers. They verify playback powers on the
AVR, selects the configured input and restores its remembered volume, and idle playback triggers standby;
that the telnet connection is persistent; the HTTP API commands for all zones;
WebSocket status updates; webhooks saved to a mounted config store and called on
AVR events; and that the website loads.
Run it on Linux with Docker available (the test uses host networking):

```sh
docker build -t plexamp-avr:e2e .
python3 -m unittest discover -s e2e -v
```

### Real-system smoke test

To check input webhooks and saved-volume restore against a real AVR, run the
opt-in smoke test from a machine that can reach both the API and a callback
address reachable by the API server:

```sh
python3 e2e/smoke_test.py http://vault:8090 --confirm
```

It temporarily creates input/power webhooks and tests only `CD` and `AUX`
(`AUX` maps to the first configured AUX input). Volume commands are
capped at 50, and the saved-volume check uses 48. The test removes its
webhooks and leaves the AVR off; it does not restore the starting input or
volume, and it updates saved volumes for the tested inputs. Existing webhooks
still run during the test, so their normal external side effects will occur.
Use `--inputs` to test only one of those two inputs or `--callback-host` if
the callback address cannot be auto-detected; pass `--help` for details.

GitHub Actions runs both the unit tests and the Docker end-to-end test on pushes
and pull requests.
