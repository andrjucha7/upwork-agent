---
category: ai_automation
job_type: fixed
budget: "$800"
outcome: seed
---

**Job posting:** "We get leads from three web forms and they end up in a shared inbox.
Need them routed to the right salesperson in our CRM automatically."

---

Hi Sam,

I'm Alex. I build n8n workflows that connect web forms, CRMs and email.

For this I'd catch all three forms with one webhook, have an LLM step classify each lead
by product and region with a fixed list of labels, and create the contact and the deal in
your CRM with the matching owner. Anything the classifier is unsure about goes to a review
queue instead of a guess.

One question: when two salespeople cover the same region, should leads alternate between
them or go by product?

Alex
