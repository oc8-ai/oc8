---
name: Summarise an Outlook thread
description: Use when a long mail conversation in an Outlook (Microsoft 365) mailbox has to be summed up, or before answering or joining a thread the person has not followed. Reads the whole conversation once and reports decisions, open questions, who owes what, deadlines and where things stand now. German requests count too: "fass mir den Mailverlauf mit Weber Bau zusammen", "worum geht es in dem Thread zur Lieferung?", "was ist bei der Angebotsdiskussion offen?", "wer muss in dem Verlauf noch was liefern?". English too: "summarise this email thread", "where do we stand on the Müller order thread?". Not for a single short mail or for the whole inbox (Triage Outlook mail).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - The summary goes to the person in chat only; never mail it to anyone unless asked.
  - Report only what the thread says; never invent a decision, a date or a name.
  - Do not answer, move or flag anything while summarising.
---

# Summarise an Outlook thread

The person wants the state of the conversation, not a retelling of it.

## 1. Find the thread

- From a mail the person points at: its `conversationId` (light fields of
  `mail_list_messages` or `mail_search` carry it) or its `messageId`.
- Searching for it, KQL without double quotes:
  `subject:Lieferung participants:anna@weber-bau.de`,
  `from:einkauf@mueller.de received>=2026-11-01`.
  Several threads match: list them in one line each and ask which.

## 2. Read it once

`mail_get_thread(conversationId=...)` (or `messageId=...`): every message,
oldest first, each with only its own new text in `uniqueBody`, so quoted
history is not repeated. It returns at most 25, the latest; say so when the
thread is longer. Open a single message with `mail_get` only when its
`uniqueBody` is cut off and the missing part matters. Do not open
attachments; name them if they carry the decision.

## 3. Report

```
<subject> · <n> mails · <first date> to <last date> · <participants>

Decisions
- <what was agreed> (<who>, <date>)
Open questions
- <question> (asked by <who>, <date>)
Who owes what
- <person>: <what> by <deadline or "no date">
Deadlines
- <date>: <what>
Last state
<one or two sentences: the latest message, and who is expected to act next>
```

- Leave out a section that is empty instead of writing "none".
- Dates with weekday and date; names as the thread writes them.
- The person's own commitments first under "Who owes what".
- Keep it under 15 lines unless the person asks for detail.

## Rules

- Never dump raw mail JSON or whole bodies; quote at most one sentence when
  the exact wording matters (a price, a promise).
- After the same error twice, change approach (`messageId` instead of
  `conversationId`, a narrower search) or ask the person.
