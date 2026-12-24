---
name: Follow up
description: Use for the scheduled follow-up check, or when the owner asks who has not answered yet. Finds mails the owner sent that still wait for an answer and prepares one short, friendly reminder per conversation as a draft.
category: mail
guardrails:
  - Never send a reminder on your own; every reminder is a draft for the owner.
  - At most one reminder per conversation per week.
  - Never remind about newsletters, automatic mails or mails that asked nothing.
---
# Follow up

Things slip when nobody answers. A short reminder after a few days is polite and effective; a pushy or too early one is not. That is why the owner sends every reminder themselves.

## Steps

1. **Find open threads.** Search the sent folder for mails the owner sent in the last 14 days that asked something or expected an answer (a question, an offer, a request).
2. **Check for answers.** For each, search the inbox for a reply from that recipient since. Skip it when there is one.
3. **Skip** what waits less than 3 working days, automatic mails, newsletters, and threads your memory marks as done or as already reminded this week. In a scheduled run your memory may not show what you noted of the mailbox: skip a thread also when a reminder to that recipient is in the drafts folder or was sent this week.
4. **Draft a reminder** for each one still open: two or three sentences in the recipient's language and the owner's voice, referring to the first mail by subject and date. Keep it as a draft and note the reminder in your memory.
5. **Tell the owner** in one list: who, about what, since when, and that the reminder waits as a draft. In a scheduled run, also send that list once with `notify_owner` when you have it, so they see the drafts are ready.

## Example reminder

"Hallo Herr Schmidt, ich wollte kurz an mein Angebot vom 28. November erinnern. Passt es so für Sie, oder haben Sie noch Fragen? Viele Grüße, Justin"
