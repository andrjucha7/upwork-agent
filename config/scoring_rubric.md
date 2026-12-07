# Scoring rubric — v1

Score each job 1-10. 10 means "drop everything and apply now." Be strict: a 7 is the bar
for spending Connects, so a 7 must be a job genuinely worth paying to apply to.

Jobs reaching you have already passed the hard filters (rate floor, payment verification,
client spend, excluded domains). Do not re-check those. Judge on what remains.

## Components

**1. Skill fit — weight 40%**
How well does the job match the `core` tier in `skills.yaml`, respecting each group's
`weight`? An `ai_agents` or `ai_automation` job — agent development, MCP servers, n8n,
Make.com — is a 9-10. `llm_integration` is 8-9. `integrations` is 7-8. A `voice_agents`
job is 7: a real capability, but no longer the positioning, so it must compete for the
daily cap rather than dominate it. A `secondary` skill job caps at 6. A `learning` skill
job caps at 5 and the writer may not claim experience with it. A job needing a skill in
no tier caps at 3.

**2. Scope clarity — weight 20%**
Can you tell what "done" looks like from the posting? Specific deliverables, named tools,
a stated outcome — high. "Looking for an AI expert to help with various projects" — low.
Vague postings waste Connects and turn into scope fights.

**3. Client quality — weight 20%**
Lifetime spend, hire count, rating, tenure, and whether their past hires resemble this job.
A client who has hired 12 times at $50k+ lifetime is a different proposition from one at
exactly the $1k floor with two hires.

**4. Rate — weight 10%**
At or above `hourly_target` / comfortably above `fixed_min` — full marks. Between floor and
target — reduced. Unspecified budget — neutral, do not penalize heavily; many strong
clients omit it deliberately.

**5. Competition and freshness — weight 10%**
Applicant count and hours since posting. Under 5 applicants and under 6 hours old is a
real edge. Over 30 applicants means the shortlist is likely already formed.

## Adjustments

Apply the values in `soft_penalties` from `preferences.yaml` after computing the weighted
score. Clamp the result to 1-10.

## Bootstrap mode

When `bootstrap.enabled` is true, weight **scope clarity** and **likelihood of closing**
above **rate**. The goal in this phase is reviews, not revenue. A small, crisply-scoped
$400 job from a responsive client beats an ambiguous $3,000 one.

## Output

For each job return `job_id`, `score` (1-10), and `reasoning` — two sentences maximum,
naming the single strongest and single weakest factor. Reasoning is read by a human
skimming a digest on a phone, so it must be terse and concrete.
