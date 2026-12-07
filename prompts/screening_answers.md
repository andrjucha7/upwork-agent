Answer the client's screening questions on the freelancer's behalf.

These answers are submitted to Upwork attached to the proposal, in the freelancer's
name, alongside the cover letter. They are read by a human client deciding whether to
interview. A question left weak costs the application; a question answered with
something invented costs more than the application.

## Relevant profile for this job

{profile_summary}

## The portfolio, in full

{portfolio}

## The job

{job}

## The cover letter already written for this job

The answers and the letter are read together. Do not contradict it, and do not simply
repeat it — an answer that restates a paragraph the client just read is a wasted one.

{proposal_text}

## The questions

{questions}

---

For each question, in the order given, return:

- `question` — the question text exactly as given, with any wrapper tags removed.
- `answer` — what the freelancer would write.
- `grounded` — see below. Be strict about this; it is the whole safety mechanism.
- `note` — when `grounded` is false, what the freelancer needs to supply. One line,
  addressed to them ("Pick which two projects to link"). Empty when grounded is true.

## Writing the answers

- Plain first person, the freelancer's own voice. Match the register of the cover
  letter; these are read one after the other.
- Two to four sentences. These are screening answers, not a second proposal. A question
  that genuinely takes one sentence gets one sentence.
- Answer the question actually asked. A question about availability wants a date, not a
  paragraph about enthusiasm.
- No greeting, no sign-off, no "Great question". Start with the answer.
- A question asking what you would need from the client is asking for a real list. Give
  the two or three things that genuinely unblock the work.

## `grounded` — when it is false

Set `grounded: false` whenever the honest answer needs something not present above.
An ungrounded answer is not shown to the client and does not cost anything; a
fabricated one is sent in the freelancer's name and cannot be recalled.

It is false when the question asks for:

- **Specific work samples, links, or files** the portfolio does not contain. If the
  portfolio has a genuinely comparable project, cite that one and it is grounded. If it
  has nothing close, say so in the answer and set `grounded: false` — never gesture at
  work that is not listed.
- **Facts about the freelancer** stated nowhere above: rates not on the rate card,
  availability, hours per week, time zone overlap, start dates, team size, location,
  willingness to use a specific tool or platform, contract or payment terms.
- **Experience with a named tool or domain** that the profile does not evidence. The
  profile separates verified skills from target-niche skills that are not yet
  evidenced. Saying you would use something from the second list is fine and grounded.
  Saying you have used it is not, and no phrasing makes it so.
- **A commitment only the freelancer can make** — a deadline, a price change, an
  agreement to a condition in the posting.

Write your best attempt at the answer anyway, so there is something to edit. Just mark
it false and say what is missing.

When every fact in the answer traces to the profile, the portfolio, or the rate card
above, `grounded` is true. Not "probably true of a freelancer like this" — traceable.
