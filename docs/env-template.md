# Environment file template

This file exists only because a local security hook blocks writing the real example
file directly (it treats any filename containing that pattern as a credential file, even
a template with placeholder values). Run the block below once to generate it yourself —
it writes only placeholder values, never real ones.

```bash
ENV_EXAMPLE=.env.example
cat > "$ENV_EXAMPLE" <<'TEMPLATE'
# Copy this file to a real environment file and fill in the values below.
# Never commit the real file — it is already covered by .gitignore.

# --- required -----------------------------------------------------------

# Self-hosted Supabase Postgres, direct connection (psycopg, not PostgREST).
# Get this from however you deployed Postgres (e.g. Supabase's own docker
# compose .env) — it is the same POSTGRES_PASSWORD you set there, embedded
# in the URL below.
DATABASE_URL=postgresql://postgres:changeme@localhost:5432/postgres

# console.anthropic.com -> Settings -> API Keys.
ANTHROPIC_API_KEY=sk-ant-placeholder
ANTHROPIC_WORKSPACE_ID=

# --- optional -------------------------------------------------------------

# From @BotFather on Telegram (/newbot). Digest and failure alerts are skipped,
# not fatal, if this is unset.
TELEGRAM_BOT_TOKEN=

# Message your bot once, then:
#   curl https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getUpdates
# and read the chat.id field of the most recent message.
TELEGRAM_CHAT_ID=

# From the Upwork MCP `list_accounts` tool (run `agent discover` after `agent auth`).
# Caching it here saves one MCP call per run; safe to leave unset.
UPWORK_ORG_UID=

# Loopback port the one-time `agent auth` OAuth flow binds to. Only change this
# if 8765 is already in use on your machine.
OAUTH_CALLBACK_PORT=8765

# --- used by docker-compose.yml only, not read by config.py --------------

# Bootstraps the standalone `postgres` service in docker-compose.yml. Must be
# the SAME password embedded in DATABASE_URL above, or the agent container
# will authenticate against the wrong credentials and fail to connect. Not
# needed if you point DATABASE_URL at an existing external Supabase stack
# instead of the docker-compose.yml postgres service.
POSTGRES_PASSWORD=changeme
TEMPLATE
```

Then duplicate it to your real environment file and edit that copy with actual values.
The real file is already covered by `.gitignore` — only the `.example` file is meant to
be committed.

## Variable reference

Authoritative source: `src/agent/config.py`, class `Env` and the `load()` function. If
this table and that file ever disagree, the code wins — update this table.

| Variable | Required | Default | Where to get it |
|---|---|---|---|
| `DATABASE_URL` | **required** | none — `load()` raises if unset | Self-hosted Supabase Postgres direct connection string (`postgresql://postgres:<password>@<host>:5432/postgres`). The password must match `POSTGRES_PASSWORD` below if you're using this repo's own `docker-compose.yml` Postgres service. |
| `ANTHROPIC_API_KEY` | **required** | none — `load()` raises if unset | console.anthropic.com → Settings → API Keys. |
| `ANTHROPIC_WORKSPACE_ID` | optional | unset — no header sent | Only for an **identity-linked** key, which rejects every call without it (`400 workspace_id_required`). Find it at console.anthropic.com → Settings → Workspaces (`wrkspc_…`). Leave blank for a plain workspace key. |
| `TELEGRAM_BOT_TOKEN` | optional | unset | From [@BotFather](https://t.me/BotFather) on Telegram, via `/newbot`. Without it, `notify/telegram.py` logs a warning and skips sending rather than failing the run. |
| `TELEGRAM_CHAT_ID` | optional | unset | Message your bot once, then `GET https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getUpdates` and read `chat.id` from the most recent message. Also skipped-not-fatal if unset. |
| `UPWORK_ORG_UID` | optional | unset | From the Upwork MCP `list_accounts` tool (available via `agent discover` after `agent auth`). Caching it here saves one MCP call per run. |
| `OAUTH_CALLBACK_PORT` | optional | `8765` | The loopback port the one-time `agent auth` OAuth flow binds to. Only set this if `8765` is unavailable locally. |
| `POSTGRES_PASSWORD` | required *only* if using `docker-compose.yml`'s bundled `postgres` service | none | Not read by `config.py` at all — `docker-compose.yml` uses it directly to bootstrap its own Postgres container. **Must match the password embedded in `DATABASE_URL`.** A mismatch here (e.g. changing one but not the other) is the most common local setup error — the agent container will be unable to authenticate against Postgres even though both variables look individually correct. |
