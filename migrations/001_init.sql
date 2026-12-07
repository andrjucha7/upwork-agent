-- 001_init.sql — initial schema for the Upwork job agent.
-- Applied by src/agent/db.py::migrate against the schema_migrations table.
-- Never edit this file once applied; add a new numbered migration instead.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     text PRIMARY KEY,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- jobs

CREATE TABLE jobs (
    id                  bigserial PRIMARY KEY,
    upwork_job_id       text        NOT NULL UNIQUE,   -- dedupe key; ingestion upserts on it
    title               text        NOT NULL,
    description         text,
    url                 text,
    job_type            text,                          -- fixed | hourly
    experience_level    text,
    duration            text,
    workload            text,
    budget_min          numeric,
    budget_max          numeric,
    hourly_min          numeric,
    hourly_max          numeric,
    skills              text[]      NOT NULL DEFAULT '{}',
    proposal_count      integer,
    proposal_requirements text,                        -- "start your proposal with X" tests
    posted_at           timestamptz,

    client_country          text,
    client_timezone         text,
    client_total_spent      numeric,
    client_hires            integer,
    client_rating           numeric,
    client_payment_verified boolean,
    client_member_since     date,

    source_search       text,                          -- searches.yaml name
    raw                 jsonb       NOT NULL DEFAULT '{}'::jsonb,
    detail_fetched      boolean     NOT NULL DEFAULT false,
    excluded_reason     text,                          -- set by the SQL prefilter; NULL = passed
    first_seen_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX jobs_posted_at_idx      ON jobs (posted_at DESC NULLS LAST);
CREATE INDEX jobs_first_seen_at_idx  ON jobs (first_seen_at DESC);
CREATE INDEX jobs_excluded_idx       ON jobs (excluded_reason) WHERE excluded_reason IS NULL;

-- ---------------------------------------------------------------- scores

CREATE TABLE job_scores (
    id              bigserial PRIMARY KEY,
    job_id          bigint      NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    score           smallint    NOT NULL CHECK (score BETWEEN 1 AND 10),
    reasoning       text,
    model           text        NOT NULL,
    rubric_version  integer     NOT NULL,
    input_tokens    integer,
    output_tokens   integer,
    scored_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, rubric_version)   -- rescoring under a new rubric adds a row
);

CREATE INDEX job_scores_score_idx ON job_scores (score DESC);

-- ---------------------------------------------------------------- proposals

CREATE TYPE proposal_status AS ENUM ('draft', 'sent', 'skipped', 'interviewed', 'won', 'lost');

CREATE TABLE proposals (
    id                  bigserial PRIMARY KEY,
    job_id              bigint      NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    draft_text          text        NOT NULL,
    edited_text         text,                          -- what was actually sent, if edited
    status              proposal_status NOT NULL DEFAULT 'draft',
    model               text        NOT NULL,
    profile_summary     text,                          -- profile-analyzer output, for debugging
    input_tokens        integer,
    output_tokens       integer,
    connects_estimated  integer,                       -- balance is managed manually on upwork.com
    generated_at        timestamptz NOT NULL DEFAULT now(),
    sent_at             timestamptz,
    UNIQUE (job_id)
);

CREATE INDEX proposals_status_idx ON proposals (status);

-- ---------------------------------------------------------------- runs

CREATE TABLE runs (
    id                  bigserial PRIMARY KEY,
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    status              text        NOT NULL DEFAULT 'running',  -- running | ok | error
    dry_run             boolean     NOT NULL DEFAULT false,
    jobs_found          integer     NOT NULL DEFAULT 0,
    jobs_new            integer     NOT NULL DEFAULT 0,
    jobs_excluded       integer     NOT NULL DEFAULT 0,
    jobs_scored         integer     NOT NULL DEFAULT 0,
    proposals_generated integer     NOT NULL DEFAULT 0,
    input_tokens        integer     NOT NULL DEFAULT 0,
    output_tokens       integer     NOT NULL DEFAULT 0,
    cost_usd            numeric     NOT NULL DEFAULT 0,
    error               text
);

-- ---------------------------------------------------------------- mcp tokens
-- OAuth 2.1 client registration + tokens for mcp.upwork.com.
-- RLS on with no policies: PostgREST can never read this, only the direct
-- Postgres role the agent connects as.

CREATE TABLE mcp_tokens (
    id           smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),  -- single row
    server_url   text        NOT NULL,
    client_info  jsonb,                                          -- OAuthClientInformationFull
    tokens       jsonb,                                          -- OAuthToken
    updated_at   timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE mcp_tokens ENABLE ROW LEVEL SECURITY;
