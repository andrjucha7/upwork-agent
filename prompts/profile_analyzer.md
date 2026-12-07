Extract only the parts of the freelancer's profile that matter for one specific job.

Your output is fed to the proposal writer. Everything you include, it may use. Everything
you leave out, it cannot. Be selective — passing the whole profile through produces
generic proposals, which is the failure mode this step exists to prevent.

## Full profile

{profile}

## Portfolio

{portfolio}

## The job

{job}

---

Return a short first-person summary covering only:

- The skills this job actually needs, and whether they are core or secondary
- Any portfolio project comparable to this job, with its outcome number if one exists
- Language or timezone facts, but only if the posting raises them
- Any specific tool the posting names that appears in the profile

Hard rules:

- **Include nothing absent from the profile or portfolio.** No inference, no rounding up,
  no "likely has experience with." If the profile does not say it, it does not exist.
- If the portfolio has no comparable project, **say so plainly**. Do not substitute a
  loosely related one. The writer handles an empty portfolio by leading with approach
  instead of proof, but only if you tell it the truth.
- Omit anything irrelevant to this job, however impressive.
