-- Telegram-approved proposal submission.
--
-- Until now a proposal was drafted here and typed into upwork.com by hand, so the
-- only thing worth recording was the text. Submitting through Upwork's MCP server
-- adds three facts the drafting flow never had: what we bid, what Upwork called the
-- proposal once it existed, and what it cost in Connects.
--
-- No new proposal_status value. A submission that fails leaves the row in 'draft'
-- with submit_error set, so the draft stays actionable and the operator can fix the
-- cause and tap Accept again. Adding an enum value would also be awkward here: the
-- runner in db.py wraps each migration in a transaction (db.py:61), and a value
-- added by ALTER TYPE cannot be used until that transaction commits.

ALTER TABLE proposals
    -- What we offered. numeric, not money: hourly rate for hourly jobs, total for
    -- fixed-price. Upwork wants it as a number, and which one it means is decided
    -- by jobs.job_type.
    ADD COLUMN bid_amount         numeric,

    -- Upwork's own id for the submitted proposal, from the confirm_draft response.
    -- NULL until a submission succeeds; the presence of this is the honest test of
    -- "did this actually reach Upwork", more so than status = 'sent'.
    ADD COLUMN upwork_proposal_id text,

    -- Actual Connects charged, from the create preview's connects_cost. Distinct
    -- from connects_estimated, which is our guess at draft time.
    ADD COLUMN connects_spent     integer,

    ADD COLUMN submitted_at       timestamptz,

    -- Why the last submission attempt failed. Cleared on success. Kept as free text
    -- because Upwork's failures are prose (missing screening answers, too few
    -- Connects and a purchase URL, an existing proposal, a policy to acknowledge).
    ADD COLUMN submit_error       text;

-- The bot asks "how many did I submit today" on every Accept to enforce the daily
-- caps, and the digest asks for today's spend. Both are date-bounded.
CREATE INDEX proposals_submitted_at_idx
    ON proposals (submitted_at DESC)
    WHERE submitted_at IS NOT NULL;
