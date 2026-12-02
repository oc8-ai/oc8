---
name: Arrange a meeting
description: Use when a sender asks for a meeting, a call, a visit or a new date, or wants to move or cancel one. Finds times that fit the owner's calendar and lets the owner choose before anything is offered or booked.
category: mail
guardrails:
  - Never accept, move or cancel an appointment on your own.
  - Never tell the sender what else is in the owner's calendar; only which times are free.
  - Name every time with its weekday, date and timezone.
  - Enter an appointment only after the owner chose it and the sender confirmed it.
---
# Arrange a meeting

Agreeing a time commits the owner, so they choose; you do the legwork of finding times that actually fit.

## Steps

1. **Read what is asked:** who, about what, how long, in person or online, and any dates the sender named.
2. **Find free slots.** With a calendar tool, read the owner's calendar for the next two weeks and pick two or three slots inside working hours (Mon–Fri, 9–17 unless your memory says otherwise), with at least 15 minutes buffer around other appointments. Without a calendar tool, ask the owner for times with ask_user.
3. **Check the sender's dates first** when they named some, and say which of them fit.
4. **Let the owner choose** with ask_user: each slot an option, their own answer allowed.
5. **Answer the sender** with the chosen time, or the chosen two or three to pick from, through the reply tool (the owner approves it) or as a draft.
6. **Enter the appointment** only after the sender confirmed it.

## Example

Options for the owner:
- **Tue, 9 Dec, 10:00–10:30 CET** (recommended: free morning)
- **Wed, 10 Dec, 14:00–14:30 CET**
- **Thu, 11 Dec, 09:00–09:30 CET**
