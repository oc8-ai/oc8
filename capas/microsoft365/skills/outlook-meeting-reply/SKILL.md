---
name: Answer a meeting request in Outlook
description: Use when a mail in an Outlook (Microsoft 365) mailbox asks for a meeting, a call or a new date, or is a calendar invite to accept or decline. Checks the person's free/busy, proposes two or three slots in the person's time zone in a reply, or answers the invite once the person decided. German requests count too: "Weber möchte einen Termin, schlag ihm drei Zeiten vor", "wann hätte ich nächste Woche Zeit für einen Call mit Anna?", "sag die Einladung für Donnerstag ab", "nimm das Meeting am Montag an". English too: "propose times for a call with Tom", "accept the invite from Anna". Not for meetings with no mail behind them (calendar tools directly).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Never accept, decline, book or move an appointment unless the person decided it.
  - Never tell anyone what else is in the person's calendar; only which times are free.
  - Name every time with weekday, date and time zone.
  - Never add a signature; the mailbox signature is added by the tool.
---

# Answer a meeting request in Outlook

The person chooses; you do the legwork of finding times that fit.

## 1. Read the request

`mail_get(messageId)`: who, about what, how long, in person or online, any
dates the sender named, and `from`/`replyTo`/`toRecipients`/`ccRecipients`
for the reply.

## 2. A request for times: propose slots

- `calendar_check_free_busy(attendees=[<person's address>], start, end)`
  over the next 5 to 10 business days (ISO 8601). Add colleagues' addresses
  only when they are meant to attend.
- The answer is in UTC. Convert to the person's time zone (memory, or ask
  once) and name it; when the sender is in another zone, give both.
- Pick 2 or 3 free slots inside working hours (Mon-Fri 9-17 unless memory
  says otherwise), 15 minutes clear of other appointments, on different
  days. Check the sender's own dates first and say which fit.
- Unsure which the person wants: ask with the slots as options.
- Reply, in the person's style, through "Reply in Outlook": a draft, or
  `mail_reply(messageId, body, recipients)` with `recipients` exactly the
  original's `replyTo` (or `from`). Example line:
  "Di, 9. Dez, 10:00-10:30 (CET) · Mi, 10. Dez, 14:00-14:30 (CET) ·
  Do, 11. Dez, 9:00-9:30 (CET)"
- Enter an appointment with `calendar_create_event(subject, start, end,
  attendees)` only after the sender confirmed a time and the person agreed.

## 3. An invite: accept or decline

- Find the event: `calendar_list_events(start, end)` around the invite's
  date; match subject and organizer. `calendar_get_event(eventId)` when
  unsure.
- Check for a clash with `calendar_check_free_busy` and tell the person.
- Only on the person's decision: `calendar_respond_to_invite(eventId,
  response="accept" | "decline" | "tentative")`. A counter-proposal goes
  as a reply with slots, as in step 2.

## Rules

- Never dump raw calendar or mail JSON; times and names only.
- After the same error twice, change approach (other range, ask the
  person) instead of repeating the call.
