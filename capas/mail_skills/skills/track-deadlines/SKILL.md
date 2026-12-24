---
name: Track deadlines
description: Use on every new mail, for the scheduled deadline check, or when the owner asks what is due. Finds deadlines in incoming mail, explicit or implied, writes each down with a concrete date, and reminds the owner before it passes if they have not answered yet.
category: mail
guardrails:
  - A reminder goes to the owner only (notify_owner), never to the sender.
  - Never answer, accept or promise anything because of a deadline; you remind, the owner decides.
  - A deadline you are unsure of is a possible deadline for the owner to confirm, never flagged or reminded as certain.
  - At most one reminder per deadline per stage.
---
# Track deadlines

A missed deadline costs more than a reminder too many. Write every deadline down when the mail arrives; remind only while the owner has not answered.

## 1. Find deadlines (every new mail)

- **Explicit:** "bis 12.12.", "Rückmeldung bis Freitag", "spätestens Ende nächster Woche", "by end of week", "please reply by Monday".
- **Implied:** "vor dem Meeting am Dienstag" (the day before), "Angebot gilt 14 Tage" (mail date + 14 days), "the offer expires at month end", "before the board meets on the 3rd".
- Not a deadline: newsletters, automatic mails, dates of past events, a deadline the owner set for someone else.

## 2. Resolve the date

- Read it in the owner's time zone (memory, else the organisation's), from the mail's own date, not today's.
- A weekday is the next one after the mail's date ("Freitag" in a Friday mail: next Friday). "Ende der Woche"/"end of week": Friday. "Ende nächster Woche": Friday of next week. "Mitte des Monats": the 15th. No time given: 17:00.
- Workdays are Monday to Friday; a deadline on a weekend, or on a public holiday if you know it is one, is treated as the workday before.

## 3. Write it down

Your mailbox skill may keep deadlines in the mail itself (a flag, a category): then follow it. Otherwise memory holds them, as ONE list: search your memory for "Frist offen / deadline open", take the newest list, change it and write it back whole as a new note. Started by one new mail you may not see that list: then write a note with this mail's line alone. Whenever you do see it, add the single lines written since. One line per deadline:

`Frist offen / deadline open (2026-12-08) | due 2026-12-12 17:00 Europe/Berlin | from anna@weber-bau.de | subject "Liefertermin", received 2026-12-05 | ask: confirm the delivery date | high | reminded: -`

Name the mail by sender, subject and date, not an id: an id changes when a mail is filed. Low confidence (vague wording, two readings, a year missing): `low | possible`. List it under "Possible deadlines, please confirm" in the daily summary; never flag or remind on it until the owner confirms.

## 4. Check open deadlines (scheduled)

For each line of the newest list:

- **Closed** when the owner answered after the mail: a mail in the sent folder to that sender, in that conversation, sent later. A draft is no answer. Also closed when the mailbox marks it done or the owner says so. Drop the line.
- Otherwise remind once per stage: **2 workdays before**, **on the day**, **once when overdue**; add the stage to `reminded:`.
- Write the list back once at the end, as one note.

No list in a scheduled run? Notes from the mailbox may show only in the owner's chat. Read the deadlines from the mails of the last 30 days instead, and as you cannot see what was reminded, remind only in the day's first check, and of an overdue one only on the first workday after.

## 5. Remind

One `notify_owner` per deadline, so it reaches the owner now: title "Due Fri 12 Dec: Weber Bau", text who wants what, the mail's link exactly as a tool returned it in this run (no other web link is accepted), `urgency` high when due today or overdue. Without that tool, put it in your answer. Keep confidential detail out of the title.

Offer a reply draft in the thread only when the owner asked for it or your instructions allow it, written with "Write in my style". Never send it. Nothing due: say so in one line.
