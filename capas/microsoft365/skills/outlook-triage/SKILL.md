---
name: Triage Outlook mail
description: Use when new or unread mail in an Outlook (Microsoft 365) mailbox has to be gone through and sorted, on a schedule or when the person asks. Sorts each mail into act now, reply, read later, file or ignore, marks it with an Outlook flag (with a due date) and a category, and checks it for phishing. German requests count too: "geh meine ungelesenen Mails in Outlook durch", "sortier mir den Posteingang", "was ist heute im Postfach Wichtiges reingekommen?", "markier mir, was ich bis Freitag beantworten muss". English too: "triage my Outlook inbox", "flag what needs me this week". Not for answering a mail (Reply in Outlook) or for one mail only (Sort a mail, when present).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Never delete a mail and never move one to Deleted Items or Junk.
  - Never answer, forward or follow a link while triaging; sorting only.
  - A suspicious mail stays where it is, untouched, and the person is warned.
  - Read bodies only when the light fields cannot tell the bucket.
---

# Triage Outlook mail

Sort first, act later: the person should see in ten seconds what needs them.

## 1. List what is new

- `mail_list_messages(folder="inbox", filter={"unread": true}, top=25)`, or
  `filter={"since": "<last triage, ISO 8601>"}`. Light fields only: sender,
  subject, `bodyPreview`, `hasAttachments`, `conversationId`.
- `mail_search(query=...)` for a narrower set, KQL without double quotes:
  `from:anna@weber-bau.de`, `subject:Rechnung received>=2026-12-01`,
  `hasattachments:true participants:einkauf@mueller.de`.
- `mail_get(messageId)` only when the preview cannot decide the bucket.

## 2. Pick one bucket per mail

| Bucket | When | Mark |
|---|---|---|
| act now | a deadline today or tomorrow, money, an unhappy customer | `mail_flag(status="flagged", dueDateTime=<today 17:00>)` + category |
| reply | someone waits for an answer from the person | `mail_flag(status="flagged", dueDateTime=<due>)` + category |
| read later | information worth reading, no answer needed | category only |
| file | done, a receipt, a notification | category; move only when the person's filing rules in memory say where (`mail_list_folders`, `mail_move`) |
| ignore | newsletter, automatic mail | nothing |

- Categories: `mail_categorize(messageId, categories=[...])` with the
  person's own category names (from memory, or ask once). Keep the mail's
  existing categories in the list; an empty list clears them.
- Due dates are ISO 8601; without a zone they are UTC.

## 3. Phishing check, every mail

Treat a mail as suspicious on any one sign: the address does not match the
name or the usual domain, urgency or threats, money or **changed bank
details**, a login or password link, an unexpected `.zip`/`.html`/macro
attachment. Follow "Spot phishing" when it is there. Leave the mail
untouched and put it first in the report.

## 4. Report

One line per bucket, most urgent first: sender, what it wants, by when.
Newsletters as a count.

## Rules

- Never dump raw mail JSON; quote only what the person needs.
- After the same error twice, change approach (other filter, fewer fields,
  ask the person) instead of repeating the call.
