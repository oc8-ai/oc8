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
  - At most one reminder per deadline per stage.
  - Never add a signature; the mailbox signature is added by the tool.
---

# Watch deadlines in Outlook mail

Mail the person RECEIVED with a date by which they must act. Their own sent
mail waiting for others is "Follow up on sent Outlook mail". How to find and
resolve a deadline, the memory note and the stages: "Track deadlines", when
present.

## 1. On a new mail

- Find the deadline, resolve it to a date in the person's time zone and
  write the memory note (mail id, `conversationId`, sender, ask, due,
  confidence).
- Sure of it: `mail_flag(messageId, status="flagged",
  dueDateTime="2026-12-12T17:00:00+01:00")`; with the offset, Outlook
  shows the right day. Unsure: memory only, "possible deadline, please
  confirm", no flag.

## 2. Scheduled check

- `mail_list_messages(folder="inbox", filter={"flagged": true}, top=50)`
  lists open flags; your deadline notes say which are deadlines (triage
  flags others too).
- `mail_get(messageId)` gives the flag, its due date and `webLink`.
- Closed when the flag is `complete`, or when `mail_get_thread(messageId)`
  shows a message from the person's own address after the mail. Then
  `mail_flag(messageId, status="complete")` and note it closed.
- Still open: remind 2 workdays before, on the day, once overdue; note the
  stage so none repeats.

## 3. Remind

`notify_owner(title, text, link=<webLink>, urgency)` per deadline: what
is due, from whom, when, what is asked; `urgency="high"` on the day or
overdue. Offer a draft only when the person asked or your instructions allow:
`mail_get(messageId)` for `replyTo` or `from`, then
`mail_create_reply_draft(messageId, recipients, body)` in their style,
recipients exactly that address. Say it waits in Drafts.

## Rules

- Never dump raw mail JSON. After the same error twice, change approach.
