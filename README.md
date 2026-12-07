# upwork-agent

A daily batch job that pulls Upwork job postings through Upwork's official MCP server,
scores each one against the operator's profile with Claude Haiku, drafts proposals for
the good matches with Claude Opus, stores everything in a self-hosted Supabase, and
sends a Telegram digest each morning.

**Nothing reaches Upwork without a human.** Submitting a proposal spends the operator's
Connects (real money, non-refundable), and Upwork detects and bans accounts that apply
programmatically. So the agent reads job data and writes drafts to Postgres, and the
operator decides in Telegram. A proposal is submitted only when the operator taps
**Accept** on it, only while `submission.enabled` is on (it is off by default), and only
within a daily submission cap. Every other Upwork write is blocked in code, not by
convention (see Safety below).

See `AGENTS.md` for the conventions any coding agent working in this repo must follow.

## Architecture

```
cron (daily, host crontab)
  └─ agent daily
        │
        search  ──MCP find_jobs, per config/searches.yaml──▶  new/updated jobs
          │
        prefilter ──SQL hard-excludes, config/preferences.yaml──▶ surviving jobs
          │
        score   ──Haiku 4.5, prompts/score.md + config/scoring_rubric.md──▶ 1-10 + reasoning
          │
        detail-fetch ──MCP get, only for jobs above fetch_detail_for_scores_above──▶ full description
          │
        draft   ──Opus 5, prompts/profile_analyzer.md then prompts/proposal.md──▶ proposal text
          │
        digest  ──Telegram Bot API──▶ operator's phone
          │
        HUMAN   ──Accept / Skip / Rewrite per draft in Telegram──▶
          │
        submit  ──only on Accept, only if submission.enabled, within the daily cap──▶ upwork.com
```

Every stage writes through Postgres (`jobs`, `job_scores`, `proposals`, `runs`) so a run
can be inspected or resumed without re-hitting the MCP server or the Anthropic API.

### Modules (`src/agent/`)

| Module | Role |
|---|---|
| `config.py` | Typed config: loads the environment file, `config/*.yaml`, and exposes readers for `context/` and `prompts/`. Everything else imports from here — no scattered `os.getenv`. |
| `db.py` | Direct `psycopg` access to Postgres (not PostgREST). Migration runner, upsert/query helpers for jobs, scores, proposals, and runs, plus the `TokenStorage` implementation backing `mcp_tokens`. |
| `upwork/tools.py` | The write boundary. A hard-coded allowlist of safe read tools; `assert_read_only()` raises `WriteToolBlocked` for anything else, including tools it has never seen. The one permitted write is pinned as exact (tool, action, entity type) triples; `assert_submission()` raises `SubmissionBlocked` for any other write. |
| `upwork/models.py` | Pydantic models over raw MCP responses (`Job`, money/date parsing, untrusted-content handling). Tool wrappers return these, never raw dicts. |
| `upwork/mcp_client.py` | The only code path that talks to `mcp.upwork.com`. Streamable-HTTP transport, calls `assert_read_only` before every read and `assert_submission` before every write. |
| `upwork/auth.py` | One-time interactive OAuth 2.1 + dynamic client registration flow; persists tokens to `mcp_tokens` so later runs are headless. |
| `notify/telegram.py` | Plain `httpx` POST to the Telegram Bot API for the digest and failure alerts. Degrades to a logged warning if no bot token/chat id is configured — never fails the run. |
| `notify/bot.py` | Two-way Telegram control surface, run as a long-polling daemon (`agent bot`). Buttons accept (submit), skip or request a rewrite of a draft; `/run`, `/status`, `/connects`; free-form questions are answered by Claude against a read-only SQL view of the database. |
| `llm.py` | Shared Anthropic concerns: client, token/cost accounting, and `maybe_cache`, which measures a system prefix before marking it cacheable (Haiku 4.5 silently ignores `cache_control` below 4096 tokens). |
| `filters.py` | The free deterministic tier. Hard excludes from `preferences.yaml` and `skills.yaml`, plus soft penalties handed to the scorer as context. Runs before any token is spent. |
| `scoring.py` | Batched Haiku scoring via `client.messages.parse()` against `prompts/score.md`. Structured output only — never string-parsed. |
| `proposals.py` | The two-step writer: a Haiku profile-analyzer narrows the profile to what this job needs, then Opus drafts against `prompts/proposal.md`. Also extracts the client's "start your proposal with…" screening tests deterministically. |
| `pipeline.py` | The daily run, ordered so each stage is cheaper than the one it feeds. Writes a `runs` row on every path, including failure. |
| `run.py` | CLI entrypoint: `migrate`, `auth`, `discover`, `daily [--dry-run]`, `bot`, `doctor`. |

## Quickstart

Prerequisites: Python 3.12+, [`uv`](https://docs.astral.sh/uv/), Docker + Compose, and a
Postgres instance (self-hosted Supabase recommended — see `docs/deploy-vps.md` for
the full VPS path, including standing up Supabase alongside this agent).

```bash
uv sync                          # installs from pyproject.toml / uv.lock
```

Then set up your environment file: `docs/env-template.md` explains why it exists as a
separate doc (a local security hook blocks writing the example file directly) and gives
you a one-line command to generate it yourself. Duplicate the generated example file to
your real environment file and fill in at least the database URL and the Anthropic API
key.

```bash
agent migrate                     # applies migrations/*.sql against schema_migrations
agent auth                        # one-time browser OAuth flow against mcp.upwork.com
agent daily --dry-run             # runs the full pipeline without sending the digest or
                                   # leaving state you couldn't safely discard — check the
                                   # `runs` table before trusting real output
```

Once `daily --dry-run` looks right, either drive it with host cron (see the block at the
top of `docker-compose.yml` and `docs/deploy-vps.md` §7) or run `agent daily`
manually while you're getting a feel for the output.

## Configuration

Everything the operator is expected to tune lives in `config/` and `context/`, not in
Python. Prompts live in `prompts/*.md` — editing what the model is asked never requires
touching code or redeploying.

| File | Controls | Touch frequency |
|---|---|---|
| `config/settings.yaml` | Score threshold, proposal cap, model IDs, digest timing, dry-run default. | Occasionally, as volume/quality targets shift. |
| `config/searches.yaml` | The actual `find_jobs` queries run each day, with per-search limits and priority. | Occasionally — add/retire searches as positioning changes. |
| `config/preferences.yaml` | Rate floors, bootstrap-mode floor, client quality bar, hard excludes vs. soft penalties. | Occasionally — e.g. raise `hourly_min` or flip `bootstrap.enabled` off once contracts land. |
| `config/skills.yaml` | Tiered skills (`core`/`secondary`/`learning`/`exclude`) with weights; drives both search keywords and scoring. | Occasionally, as positioning evolves. |
| `config/scoring_rubric.md` | The weighted scoring rubric prose, versioned via `rubric_version`. | Rarely — retune wording, bump `rubric_version` when the rubric's meaning changes. |
| `context/profile.md` | Canonical narrative: positioning, stack, availability. Should mirror the live Upwork profile text. | Rarely — keep it in sync when the live profile changes. |
| `context/portfolio.md` | Past projects with measurable outcomes, feeding the proposal writer via the profile analyzer. | As new projects/outcomes land. |
| `context/proposal_style.md` | Voice, length, structure, banned-phrase list. | Rarely, once dialed in. |
| `context/proposal_examples/*.md` | Real few-shot proposals with outcome front-matter (`won`/`interviewed`/`ignored`). **Highest-signal content in the repo.** | Ongoing — swap in real winners as they land; this is the file most worth maintaining. |
| `context/faq_snippets.md` | Pre-written answers to common client screening questions. | As new recurring questions show up. |
| `context/rate_card.md` | How to talk about money, fixed-price framing, under-floor handling. | Rarely. |
| `prompts/score.md`, `prompts/profile_analyzer.md`, `prompts/proposal.md` | The actual prompt templates sent to the model, loaded from disk at runtime. | Most-tuned files in the repo — expect frequent edits. |

## Safety

Condensed from `AGENTS.md`; read that file for the full rationale.

1. **Exactly one Upwork write, and only after a human approves it.** `src/agent/upwork/tools.py`
   holds a hard-coded `frozenset` allowlist of read/search/detail tool names.
   `assert_read_only()` runs before every MCP read and raises `WriteToolBlocked` for
   anything not on it, including a tool the allowlist has never heard of. Submitting an
   approved proposal is the only write. It is pinned by tool name, action *and* entity type,
   because Upwork's `confirm_preview` tool alone accepts dozens of action types (ending
   contracts, editing the profile, submitting milestones). It runs only after an Accept tap
   in Telegram, only while `submission.enabled` is on, and within a daily cap. None of this
   is config: a YAML edit is one careless line away from authorizing a write, and the blast
   radius is the operator's Upwork account.
2. **Never invent facts about the operator.** Proposals may draw only on content actually
   present in `context/profile.md` and `context/portfolio.md`. No fabricated projects,
   clients, metrics, or years of experience — the single most damaging failure mode here.
3. **Prompts live in `prompts/*.md`, not Python string literals.** Keeps the
   most-frequently-tuned artifact diffable and editable without a redeploy.
4. **No secrets in the repo.** The environment file is gitignored (see `.gitignore`).
   OAuth tokens for the Upwork MCP server live in the `mcp_tokens` table under a
   restricted role, with RLS enabled and no policies — PostgREST can never expose it even
   if it's ever wired up.

## Cost

LLM spend is small: Haiku scoring and Opus drafting together run roughly a few dollars a
month at the volumes in `config/settings.yaml`. **Connects dominate.** Connects cost
$0.15 each, and a single job application typically costs somewhere in the **4-16
Connects** range — the exact figure comes back per-job from the Upwork job-detail call
(competition and job type affect it) and is not fixed by this repo. At the default 6-15
proposals/day the operator approves, that's roughly $275-680/month in
Connects against ~$15/month of LLM cost — Connects are ~95% of running this system. The
agent never spends Connects on its own (see Safety); it records an estimated Connects cost per drafted proposal so the digest can show a
running monthly total and warn above `connects.warn_monthly_spend_above_usd` in
`config/settings.yaml`. The operator tops up the balance on upwork.com.

## Troubleshooting

- **`agent daily` fails immediately with a missing-env error** — the required database
  or Anthropic API key variable isn't set; `config.py`'s `_require()` raises rather than
  defaulting. See `docs/env-template.md` for how to generate and fill in the example
  environment file.
- **Digest never arrives but the run reports success** — Telegram is optional and fails
  soft (`notify/telegram.py` logs a warning and returns `False` rather than raising).
  Check the bot token and chat id variables are set and that you've messaged the bot at
  least once (Telegram won't let a bot message a chat it hasn't received a message from).
- **`runs.status = 'error'`** — query it directly: `select * from runs order by
  started_at desc limit 5;`. The `error` column has the failure; every run writes a row,
  including failed ones, so this is always the first place to look, before log-grepping.
- **A run looks stuck** — a `runs` row with `finished_at` still null well past when the
  cron window should have completed means the process crashed without writing a final
  status. Check `docker compose logs agent` or `/var/log/upwork-agent.log`.
- **MCP auth errors after previously working** — Upwork-side token revocation, or the
  refresh token expired. Re-run `agent auth` (over an SSH tunnel if on the VPS; see
  `docs/deploy-vps.md` §5).
- **Proposals read as generic / too similar to each other** — usually a
  `context/proposal_examples/` problem, not a prompt problem: too few examples, or one
  "gold" example being copied structurally. Add more varied real examples as they land.

## Your own profile

The files in `context/` describe a fictional operator, Alex Example. Replace them with
your own profile, portfolio, voice and sent proposals before the first real run: the writer
uses only what is in these files.
- **`docker compose run --rm agent daily` can't reach Postgres** — if you're running the
  standalone `docker-compose.yml` Postgres service, confirm `POSTGRES_PASSWORD` matches
  the password embedded in the database URL variable; if you're pointing at an external
  self-hosted Supabase stack instead, confirm the agent container is on Supabase's Docker
  network (see the comment block at the top of `docker-compose.yml`).
