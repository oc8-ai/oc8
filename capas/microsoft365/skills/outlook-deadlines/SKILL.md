---
name: Watch deadlines in Outlook mail
description: Use when a new mail in an Outlook (Microsoft 365) mailbox may carry a deadline, for the scheduled deadline check, or when the person asks what is due. Flags each deadline with its due date so Outlook shows it, checks the thread for the person's reply and reminds them before it passes. German requests count too: "welche Fristen laufen gerade?", "erinner mich, wenn ich auf eine Mail bis zu einer Frist antworten muss", "was muss ich diese Woche noch beantworten?". English too: "what deadlines are coming up?", "remind me before a reply is due". Not for the person's own sent mail waiting for others (Follow up on sent Outlook mail).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Flag only a deadline you are sure of; a possible one waits for the person to confirm.
  - A reply draft is offered, never sent; a send waits for approval.
  - At most one reminder per deadline per stage; the stage category says which went out.
  - Only a SENT message of the person answers a deadline, never a draft.
  - Never add a signature; the mailbox signature is added by the tool.
---

# Watch deadlines in Outlook mail

Mail the person RECEIVED with a date by which they must act. Their own sent
mail waiting for others is "Follow up on sent Outlook mail". How to find and
resolve a deadline: "Track deadlines", when present. In Outlook the mail
itself holds the state, not memory: a message id changes when a mail is
moved, a flag and a category move with it.

## 1. On a new mail

- Once per name, before first use (idempotent):
  `mail_create_category(displayName="oc8: Frist")`; the same for
  `oc8: Frist prüfen` and the three stage names below.
- Sure of the deadline: `mail_flag(messageId, status="flagged",
  dueDateTime="2026-12-12T17:00:00+01:00")` (with the offset, Outlook shows
  the right day) and
  `mail_categorize_many(messageIds=[...], categories=["oc8: Frist"], mode="add")`.
  Always `mode="add"`: the person's own categories stay.
- Unsure: no flag; `oc8: Frist prüfen` the same way, and say so in the
  daily summary as "possible deadline, please confirm".
- Started by one new mail, flags and categories may be refused. Go on
  without them and say so; the scheduled check catches up.

## 2. Scheduled check

- First catch up: list the inbox mail of the last 3 days without
  `oc8: Frist` or `oc8: Frist prüfen` and do step 1 for each.
- Open deadlines:
  `mail_list_messages(folder="inbox", filter={"flagged": true}, top=50)`, then the same for each folder you file into
  (`mail_list_folders`); keep those with the category `oc8: Frist`.
- Per mail, by its `conversationId`:
  `mail_get_thread(conversationId=..., top=25)` gives the flag with its due
  date, the categories, the `webLink` and every message.
- Answered when a message from the person's own address has `isDraft:
  false` and a `sentDateTime` after the mail; a draft is no answer. Or when
  the flag is `complete`. Then `mail_flag(messageId, status="complete")`.
- Still open: remind 2 workdays before, on the day, once overdue. After
  each, `mail_categorize_many(..., mode="add")` with its stage:
  `oc8: erinnert-2d`, `oc8: erinnert-heute`, `oc8: erinnert-überfällig`.
  A stage whose category is there is done.

## 3. Remind

`notify_owner(title, text, link=<webLink>, urgency)` per deadline, the
`webLink` exactly as `mail_get_thread` returned it in this run (any other
link is refused): what
is due, from whom, when, what is asked; `urgency="high"` on the day or
overdue. Offer a draft only when the person asked or your instructions
allow: `mail_get(messageId)` for `replyTo` or `from`, then
`mail_create_reply_draft(messageId, recipients, body)` in their style,
recipients exactly that address. Say it waits in Drafts.

## Rules

- Never dump raw mail JSON. After the same error twice, change approach.
