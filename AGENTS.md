# AGENTS.md

Conventions for any coding agent working in this repo.

## What this is

A daily agent that pulls Upwork jobs through Upwork's official MCP server, scores them
against the operator's profile, drafts proposals for good matches, stores everything in a
self-hosted Supabase, and sends a Telegram digest. A proposal reaches Upwork only after the
operator approves it in Telegram, and only while `submission.enabled` is on (rule 1).

## Hard rules

1. **Exactly one Upwork write is permitted: submitting a proposal the operator approved
   in Telegram.** Everything else — messaging clients, responding to offers, editing the
   profile, milestones, boosting, withdrawing — must raise, not execute.

   Two independent gates in `src/agent/upwork/tools.py`, and they do not share a list:

   - `assert_read_only` guards every ordinary call against the `READ_ONLY_TOOLS`
     frozenset. It is unchanged and total. `manage_proposals` and `confirm_preview`
     are *not* on it and never should be.
   - `assert_submission` guards the write, and pins the exact `(tool, action, type)`
     triple — never just a tool name. `confirm_preview` is a universal executor whose
     `type` accepts 44 values including `profile_update_overview`, `contract_end` and
     `milestone_submit`; allowing it by name would authorise all of them.

   `UpworkClient.submit_proposal` is the only caller of `assert_submission` and the only
   place a write may originate. It is gated on `settings.submission.enabled` (default
   **false**), and the `preview_id` it confirms always comes from the `create` in the
   same call — never from a parameter, a database row, or a Telegram payload. Do not add a
   second write path; extend this one or leave it alone.

   Submitting spends the operator's Connects (real money) and sends a letter in their
   name, so it happens only on a per-proposal tap in Telegram. The agent never decides
   to submit on its own, and there is no "approve all".
2. **Never invent facts about the operator.** Proposals may only use content present in
   `context/profile.md` and `context/portfolio.md`. No fabricated projects, clients,
   metrics, or years of experience. This is the single most damaging failure mode here.

   Screening answers are the sharper edge of this: the client is asking directly for
   facts about the operator ("send examples of anything you've made like this"), and
   the answer is submitted in their name. `answer_screening_questions` drafts them, but
   every answer carries its own `grounded` verdict, and the bot stages answers for a
   one-tap Accept **only when every one is grounded**. Anything ungrounded is shown to
   be edited and nothing is staged, so a mis-tap cannot submit an invented claim. Drop
   that gate and rule 2 is enforced by a prompt alone.
3. **Prompts live in `prompts/*.md`, not in Python string literals.** They are the most
   frequently tuned artifact; keep them diffable and editable without a redeploy.
4. **Secrets never enter the repo.** `.env` is gitignored. OAuth tokens live in the
   `mcp_tokens` table under a restricted role with RLS on and no policies.

## Stack

- Python 3.12, `uv` for dependency management
- `mcp` SDK — streamable HTTP client against `https://mcp.upwork.com/mcp` (OAuth 2.1 + DCR)
- `anthropic` — `claude-haiku-4-5` for scoring, `claude-opus-5` for proposal writing
- `psycopg` direct to Postgres (self-hosted Supabase). Not PostgREST — this is a batch job.
- `httpx` for the Telegram Bot API. No Telegram library needed.

## Model usage

- Scoring uses `client.messages.parse()` with a Pydantic model. Never string-parse LLM output.
- Haiku 4.5 is a pre-4.6 model: `output_config.effort` errors on it, and thinking requires
  explicit `budget_tokens`. Scoring needs neither — omit both.
- Haiku 4.5's minimum cacheable prefix is **4096 tokens**. Measure with `count_tokens`
  before adding `cache_control`; below the threshold it silently does nothing.
- Opus 5 rejects `temperature` and `top_p`. Leave thinking at its default.
- Consult the `claude-api` skill before editing any file that calls the Anthropic API.

## Upwork MCP quirks

Learned the hard way against the live server; don't re-derive them.

- **Tools are namespaced `upwork__<name>` on the wire.** The allowlist is written in
  bare names for readability; `wire_name()` adds the prefix at the call site and the
  guard runs on the bare name. Calling a bare name fails server-side.
- **Every tool takes `action` and `org_uid`**, with the real arguments nested under
  `params`. Omitting `action` fails with "action is required".
- **`cacheScope` arrives as `""`**, which the spec forbids and the SDK rejects, taking
  down every `tools/list`. `upwork/compat.py` coerces that one value to `"private"`.
  Upgrading `mcp-types` does not fix it. Delete the shim once Upwork is correct.
- **`job_reference` is the numeric `jobs[].id`**, not the `~02…` ciphertext.
  `jobs.upwork_job_id` already stores the numeric one.
- **Before `create`, check for an existing invitation or proposal.** Upwork rejects a
  duplicate as `VJ-JA-10` and the attempt is wasted.
- **Submission is create-preview then `confirm_preview`.** Upwork renamed the
  executor: `confirm_draft`/`get_draft` are gone, `manage_proposals` `create` returns
  a `preview_id` (not `draft_id`), and it is executed by `confirm_preview` with
  `type: proposal`. `confirm_preview` takes only the id — Upwork replays the params
  it stored at create time, so what is confirmed is what was previewed. Only one
  pending preview is held per action type, so a second `create` silently replaces the
  first. `tests/test_tools.py` pins the live `tools/list` surface so the next rename
  is a red test, not a failed submission.
- Cover letters are capped at **5000 characters**, rejected rather than truncated.
- **The SDK's `token_expiry_time` does not survive a restart.**
  `OAuthClientProvider._initialize()` reloads the tokens from storage but not the
  expiry, and `is_token_valid()` treats an unset expiry as valid — so a fresh process
  (every cron container) sends a dead access token, takes a 401, and goes straight to
  the full browser flow instead of using the refresh token sitting in `mcp_tokens`.
  On cron that surfaces as "authorization has expired", roughly one access-token
  lifetime after each `agent auth`. `connect_upwork` primes the provider's
  `context.token_expiry_time` from `PostgresTokenStorage.access_token_expiry()`,
  which is why the table records `tokens_obtained_at` (migration 003) — `expires_in`
  alone is a duration with no anchor. Delete this once the SDK restores expiry on
  load.
- **A 401 sends the SDK to the browser flow, not to the refresh token.** The
  second half of the same problem: `async_auth_flow` refreshes only when
  `is_token_valid()` is already false *before* the request. If it presents an
  access token and Upwork refuses it, it goes straight to full re-authorization
  with an unused refresh token in hand. Any expiry we compute is a guess — Upwork
  can revoke early, `expires_in` can be absent, clocks drift — so `connect_upwork`
  retries once with `token_expiry_time = 0`, which is the only lever that makes
  the SDK refresh. That retry is why `redirect_handler` raises the named
  `AuthorizationRequired` rather than a bare `RuntimeError`: the retry has to
  recognise the condition, and `errors.find` is how, since the transport wraps it
  in a group. The message the operator finally sees distinguishes an expired grant
  from one Upwork rejected outright — the two need different responses, and
  reading "expired" an hour after `agent auth` is how a real cause gets dismissed.
- **The SDK guesses the token endpoint, and against Upwork the guess 404s.** The
  third gap, and the one that actually broke every refresh. `_refresh_token` uses
  `oauth_metadata.token_endpoint` when it has one and otherwise falls back to
  `<server_url>/token` — but `oauth_metadata` is only ever set by the discovery
  step of a full browser flow, and `_initialize` does not restore it, so a fresh
  process always takes the fallback. `https://mcp.upwork.com/token` does not
  exist; the real endpoint is on a different host entirely. So the refresh POST
  404s, the SDK clears its tokens and re-authorizes, and a valid refresh token in
  `mcp_tokens` is never spent. `connect_upwork` runs RFC 9728 + RFC 8414 discovery
  itself before the first request and primes `context.oauth_metadata`, using the
  SDK's own url-builders and response handlers so it tracks Upwork moving its
  endpoints. Two GETs per session. Delete once the SDK persists what it discovers.

  The three gaps compound, which is why this took three passes to find: the
  unrestored expiry meant the refresh was never *attempted*, so the 404 it would
  have hit stayed invisible until the expiry fix exposed it.
- **Nothing user-facing may format an exception with `{exc}`.** Everything Upwork
  runs inside the transport's anyio task group, so every failure arrives as an
  `ExceptionGroup` whose `str()` is "unhandled errors in a TaskGroup (1
  sub-exception)" — identical for an expired token and a `TypeError`. Use
  `errors.unwrap` for one line, `errors.detail` where a traceback is wanted.

## Database

- Migrations are numbered SQL files in `migrations/`, applied by a runner against a
  `schema_migrations` table. Never edit an applied migration; add a new one.
- `upwork_job_id` is the dedupe key and is UNIQUE. Ingestion upserts on it.

## Conventions

- Config is typed and loaded once at startup via `config.py`. No scattered `os.getenv`.
- Every run writes a row to `runs`, including on failure. Silent failures are bugs.
- New tool wrappers return Pydantic models from `upwork/models.py`, never raw dicts.
