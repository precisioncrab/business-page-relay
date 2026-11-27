# business-page-relay

Forward new messages and comments from Facebook business Pages (and linked
Instagram accounts) to Discord, Telegram, XMPP or Matrix, so they show up in the
chat app you already use, labeled with the Page's name and with a link that
opens the conversation in Meta Business Suite.

Early development. This build has the configuration loader, the event model, the
SQLite seen-store and the command line; the pollers and routes come next.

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
| `business-page-relay once` | poll once, send, then exit (not implemented yet) |
| `business-page-relay run` | poll forever (not implemented yet) |
| `business-page-relay --version` | print the version |

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip
.venv/bin/pytest                       # Windows: .venv\Scripts\pytest
```

Tests make no network calls and use `tmp_path` for files.

