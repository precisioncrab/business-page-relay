# business-page-relay

Forward new messages and comments from Facebook business Pages (and linked
Instagram accounts) to Discord, Telegram, XMPP or Matrix, so they show up in the
chat app you already use, labeled with the Page's name and with a link that
opens the conversation in Meta Business Suite.

Early development. This build polls Messenger for one or more Pages on an
interval, forwards each new message to a Discord webhook, retries what a route
did not take, and alerts the alert routes when a token or a route stops working.
Comment and Instagram sources come next.

MIT licensed.

## How it works

```
Meta (Page inbox, comments)
   |
   v
relay (Python 3.12, one container, SQLite file of already sent IDs)
   |  normalize -> dedupe -> label with the Page name
   v
Routes: Discord webhook | Telegram | XMPP | Matrix
```

Secrets live in environment variables (`.env` on the host), never in the YAML.
The YAML only names the variable that holds each secret.

## Configuration

Two layers:

1. `relay.yaml`, pointing at what to watch and where to send it.
2. A `.env` file holding the secrets that `relay.yaml` names.

Copy `relay.example.yaml` to `relay.yaml` and `.env.example` to `.env`, then edit
both:

```yaml
graph_api_version: v26.0
poll_interval_seconds: 60          # 30 to 3600
pages:
  - id: "100000000000001"
    name: Example Farm
    token_env: PAGE_TOKEN_EXAMPLE_FARM
    sources: [messenger]   # messenger, comments, instagram_dm, instagram_comments
    routes: [discord_farm]
routes:
  discord_farm:
    type: discord                  # discord, telegram, xmpp, matrix
    webhook_env: DISCORD_WEBHOOK_FARM
alerts:
  routes: [discord_farm]
```

Route types and the settings each one takes:

| Type | Settings |
|---|---|
| `discord` | `webhook_env` |
| `telegram` | `token_env`, `chat_id` |
| `xmpp` | `jid`, `password_env`, `to` |
| `matrix` | `homeserver`, `token_env`, `room_id` |

Process settings come from the environment with the `RELAY_` prefix:
`RELAY_CONFIG_PATH` (default `/data/relay.yaml`), `RELAY_DB_PATH` (default
`/data/relay.db`) and `RELAY_LOG_LEVEL` (default `INFO`).

## Check the config

```bash
business-page-relay check-config
```

It prints one line per check, `OK  ...` or `FAIL ...`:

- Page IDs are unique and all digits, Page names are unique;
- every route a Page or `alerts` names exists under `routes`;
- every Page names at least one source and one route;
- every environment variable named in the YAML is set and not empty.

Secrets are read from the environment and from `.env` in the current folder;
a real environment variable wins over the file.

It exits 0 when everything is OK, 1 when a check fails, and 2 when the YAML
cannot be read or does not validate. It reports "set" or "missing" per variable
and never prints a secret.

## Commands

| Command | What it does |
|---|---|
| `business-page-relay check-config` | validate the YAML and the secrets it names |
| `business-page-relay once` | poll every source once, send, then exit |
| `business-page-relay run` | poll forever, with backoff, alerts and a heartbeat |
| `business-page-relay health` | exit 0 when the run loop is alive (for Docker) |
| `business-page-relay --version` | print the version |

`once` is for setup and for a look at what the next pass would do; `run` is what
the container starts. The first `once` on a Page marks its current inbox as seen
and sends nothing, so old conversations do not arrive as a burst. `--backfill N`
sends that Page's newest N messages on its first run instead.

## Install with Docker

On a Linux host with Docker and the Compose plugin:

```bash
git clone <repository URL> business-page-relay
cd business-page-relay
mkdir data
cp relay.example.yaml data/relay.yaml
cp .env.example .env
```

Edit `data/relay.yaml` (Pages, routes, `alerts`) and `.env` (the secrets the YAML
names). The container runs as uid 10001, so give it the data folder:

```bash
sudo chown 10001:10001 data
```

Build it, check it, take a first look, then start it:

```bash
docker compose build
docker compose run --rm relay check-config
docker compose run --rm relay once
docker compose up -d
docker compose logs -f
```

`check-config` exits 1 with a `FAIL` line when a secret is missing, and `run`
does the same at startup, so a misconfigured container fails loudly instead of
sitting there quietly.

The container restarts unless stopped and writes two files to `data/`:

- `relay.db`: SQLite, holding sent IDs, cursors, failure counts and alert state;
- `heartbeat`: the time of the last cycle, which the healthcheck reads.

Docker runs `business-page-relay health` every two minutes; it exits 0 when the
heartbeat is younger than three poll intervals plus a minute, so `docker ps`
shows a stuck loop as unhealthy. If the process itself exits,
`restart: unless-stopped` starts it again.

## Update

```bash
git pull
docker compose build
docker compose up -d
```

`data/` is outside the image, so the database and the config survive an update.

## Alerts

Alerts go to the routes named under `alerts.routes`, formatted like a message
but with a `**Business Page Relay** · alert` header. Each one is sent once per
outage, and a "works again" note follows when the outage is over. No alert
carries a customer's name, a message text or a secret.

| Alert | What it means |
|---|---|
| `Token for page '...' stopped working` | The Page token expired, was revoked or lost a permission. Renew it (below). Sent at once. |
| `Meta has failed for page '...' for over 15 minutes` | Meta answered with an error or not at all. The relay keeps retrying with a growing pause. Sent after 15 minutes. |
| `Route '...' is broken` | The webhook is deleted or wrong (Discord 401, 403 or 404). Fix or replace it. Sent at once. |
| `Route '...' has failed for over 15 minutes` | The route keeps failing for a reason that may pass: 5xx, timeouts, rate limits. Sent after 15 minutes. |
| `A Messenger message ... could not be posted ... and was skipped` | Discord refused one message for good (400 or 413), so the relay stopped retrying it after three tries. Open the inbox link in the alert to read it. Sent at once. |

A failing route holds the cursor back, so retrying it catches up on what it
missed. Only a message Discord refuses for good is skipped, and that keeps a
single bad message from blocking the Page forever.

## Renewing a token

A Page token lasts about 60 days; the token alert is the reminder. This build
needs `pages_show_list`, `pages_read_engagement` and `pages_messaging`.

1. Open the Graph API Explorer, choose the app the relay uses, and pick
   "User Token".
2. Add the permissions above and press "Generate Access Token".
3. Exchange that token for a long-lived one: `GET /oauth/access_token` with
   `grant_type=fb_exchange_token`, the app ID and secret, and the token.
4. `GET /me/accounts` now lists each Page with its own token; copy the one for
   the Page that needs it.
5. Put that token in `.env` next to the Page's `token_env` name, then run
   `docker compose up -d` so the relay reads it.

The next fetch of that Page clears the token problem and sends the "works again"
note.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip
.venv/bin/pytest                       # Windows: .venv\Scripts\pytest
```

Tests make no network calls and use `tmp_path` for files.

