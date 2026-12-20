# Hold API

How an outside bot asks the spiking tool server for an **auto hold**: one of our PCs boots the
game, joins the ship you invite it to, and stays there with anti-AFK running until you release it.

You need two things from Max: the **server URL** and your **API key**. Keep the key secret; it
identifies you and every hold you create.

## Connecting

The API is [Socket.IO](https://socket.io/docs/v4/) (protocol v4, any current client library).

| Setting | Value |
|---|---|
| URL | the server URL Max gave you |
| Namespace | `/hold` |
| Auth payload | `{"api_key": "<your key>"}` |

A wrong or missing key is refused at connect time (`connect_error`, message `invalid api key`).
Connect to the `/hold` namespace only; the default namespace is not for bots.

```python
import socketio

sio = socketio.AsyncClient()
await sio.connect(URL, auth={"api_key": API_KEY}, namespaces=["/hold"])
```

```js
import { io } from "socket.io-client";
const socket = io(`${URL}/hold`, { auth: { api_key: API_KEY } });
```

## The flow

```
you: hold_request  ──►  booting  ──►  ready_for_invite  ──►  joining  ──►  holding  ──►  done
                           │                 │                  │             │
                           └─────────────────┴──────────────────┴─────────────┴──►  failed
```

1. You send `hold_request`. The reply tells you straight away whether it was accepted.
2. **`booting`** – a PC is being started and the game is launched. The PC may first be woken
   from power-off, and one that only just shut down is given a minute before it is woken; the
   `message` says which. If that PC fails, another one is tried automatically; `attempt`
   counts up.
3. **`ready_for_invite`** – the game is on the main menu. The update carries the **`gamertag`**
   to invite. Invite that account to the crew before `invite_deadline_at`. The account accepts
   the invite by itself, usually within 15 seconds of it showing up. It only recognises a crew
   invite into **High Seas**; any other invite is left unanswered and the hold fails with
   `invite_timeout`.
4. **`joining`** – the invite was accepted and the client is loading onto the ship.
5. **`holding`** – the client is on the ship with anti-AFK running. It stays there until you
   send `hold_release`. There is no maximum hold time.
6. **`done`** or **`failed`** – the hold is over. Every hold ends with exactly one of these, with
   a `reason`. Nothing further is sent for that `request_id`.

## Events you send

Each one is answered through the Socket.IO acknowledgement (the callback / `call()` return value).

### `hold_request`

```json
{"request_id": "ticket-4821", "for": {"player": "Dana", "ship": "Brig 4"}}
```

| Field | Meaning |
|---|---|
| `request_id` | Your own id for this hold, a string of up to 100 characters. It must be unique among your holds. Sending the same id again never starts a second hold; you get the existing one back with `"duplicate": true`, so retrying after a timeout is safe. |
| `for` | Who or what the hold is for. Shown to our staff. A string, or an object of up to 8 short string values. |

Accepted:

```json
{"accepted": true, "request_id": "ticket-4821", "state": "booting", "attempt": 1,
 "message": "Launching the game", "slot": "pc-3f9a1c",
 "boot_deadline_at": "2026-12-14T20:20:00+00:00", "at": "2026-12-14T20:00:00+00:00"}
```

Refused (no hold exists, nothing more will be sent for it):

```json
{"accepted": false, "reason": "no_free_client", "message": "no hold PC is free or can be woken"}
```

| Refusal `reason` | Meaning |
|---|---|
| `no_free_client` | Every hold PC is busy or unavailable. Try again later. |
| `limit_reached` | Your key already has its maximum number of open holds (2 unless Max told you otherwise). |
| `invalid_request` | `request_id` or `for` is missing or malformed. |
| `rate_limited` | More than 20 requests in a minute. Slow down. |

### `hold_release`

```json
{"request_id": "ticket-4821"}
```

Ends the hold in any state. The client leaves the ship and the hold becomes `done` with reason
`released`. Releasing a hold that is already over is fine and returns its final state.

```json
{"ok": true, "request_id": "ticket-4821", "state": "done", "reason": "released", "...": "..."}
```

`{"ok": false, "reason": "unknown_request"}` means you have no hold with that id.

### `hold_sync`

No payload. Returns every hold of yours the server still knows about (open ones, and ones that
ended within the last hour), each in the same shape as a `hold_update`:

```json
{"ok": true, "holds": [{"request_id": "ticket-4821", "state": "holding", "...": "..."}]}
```

## Event you receive: `hold_update`

Sent on every change of a hold of yours.

```json
{"request_id": "ticket-4821", "state": "ready_for_invite", "attempt": 1,
 "message": "Waiting for the invite", "gamertag": "SomeGamertag", "slot": "pc-3f9a1c",
 "invite_deadline_at": "2026-12-14T20:09:00+00:00", "at": "2026-12-14T20:04:00+00:00"}
```

| Field | Present | Meaning |
|---|---|---|
| `request_id` | always | Your id. |
| `state` | always | `booting`, `ready_for_invite`, `joining`, `holding`, `done` or `failed`. |
| `attempt` | always | Boot attempt, starting at 1. |
| `message` | always | Human-readable progress line. Show it, do not parse it. |
| `at` | always | Time of this update (ISO 8601, UTC). |
| `slot` | always | Opaque label of the PC working on the hold. It changes when a retry moves to another PC. |
| `boot_deadline_at` | `booting` | If no gamertag has been sent by then, the hold fails with `boot_failed`. |
| `gamertag` | from `ready_for_invite` | The account to invite. |
| `invite_deadline_at` | `ready_for_invite` | The invite must have arrived and been accepted by then, so send it at least half a minute earlier. |
| `reason` | `done`, `failed` | Why it ended, see below. |

| `state` | `reason` | Meaning |
|---|---|---|
| `done` | `released` | You released it. |
| `done` | `released_by_operator` | Our staff ended a running hold. |
| `failed` | `boot_failed` | No PC got the game to the main menu (after retries, or the deadline passed). |
| `failed` | `invite_timeout` | No invite arrived in time, or it was not one the account accepts (see `ready_for_invite`). |
| `failed` | `beard_error` | The game showed an error while joining. |
| `failed` | `join_timeout` | The invite was accepted but the client never finished loading. |
| `failed` | `afk_error` | Anti-AFK could not keep the client on the ship. |
| `failed` | `client_disconnected` | The PC lost its connection to our server and did not come back. |
| `failed` | `cancelled_by_operator` | Our staff stopped the hold before it was holding. |

## Timing

Defaults; these might be tuned after testing.

| What | Limit |
|---|---|
| One boot attempt | up to 4 minutes to wake a PC (after up to 1 minute of waiting when it only just shut down), then 5 minutes to reach the main menu |
| Boot attempts | 3, each on a different PC |
| Request to gamertag, in total | 20 minutes |
| Invite window after `ready_for_invite` | 5 minutes |
| Accepted invite to `holding` | 5 minutes |
| Holding | unlimited, until `hold_release` |

Retries only happen before a gamertag has been sent. Once you have a gamertag, a failure ends the
hold and you start a new request.

## Rules worth knowing

- **Updates can arrive before the acknowledgement** of the request that caused them. Key
  everything on `request_id`.
- **A hold does not depend on your connection.** If your bot disconnects, running holds keep
  running. When you reconnect, call `hold_sync` and continue from there.
- **After our server restarts**, holds that were `holding` are picked up again as their PCs
  reconnect, usually within a minute, and you get a `hold_update` for each. Holds that had not
  reached `holding` are lost. So after a reconnect: treat a request that is missing from
  `hold_sync` as failed if it was not yet holding, and give a holding one about two minutes to
  reappear before you give up on it.
- **Always release.** A hold you forget keeps one of our PCs on the ship forever.
- You only ever see and control holds created with your own key.

A complete, runnable example is in [`examples/hold_bot_example.py`](../examples/hold_bot_example.py).
