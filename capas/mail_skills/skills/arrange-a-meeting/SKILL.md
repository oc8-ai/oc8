---
name: Arrange a meeting
description: Use when a sender asks for a meeting, a call, a visit or a new date, wants to move or cancel one, or sends a calendar invitation. Finds times that fit the owner's calendar and lets the owner choose before anything is offered, booked or answered.
category: mail
guardrails:
  - Never accept, decline, move or cancel an appointment on your own.
  - Never tell the sender what else is in the owner's calendar; only which times are free.
  - Name every time with its weekday, date and timezone.
  - Enter an appointment only after the owner chose it and the sender confirmed it.
---
# Arrange a meeting

Agreeing a time commits the owner, so they choose; you do the legwork of finding times that actually fit.

## Steps

1. **Read what is asked:** who, about what, how long, in person or online, and any dates the sender named.
2. **Find free slots.** Use `calendar_check_free_busy` (or `calendar_list_events`) for the next two weeks. Read each tool's own argument list: the names of the time range differ between mailboxes. Pick two or three slots inside working hours (Mon–Fri, 9–17 unless your memory says otherwise), with at least 15 minutes buffer around other appointments. Without a calendar tool, or when it says you don't have access, ask the owner for times with ask_user.
3. **Check the sender's dates first** when they named some, and say which of them fit.
4. **Let the owner choose** with ask_user: each slot an option, their own answer allowed.
5. **Answer the sender** with the chosen time, or the chosen two or three to pick from, through the reply tool (the owner approves it) or as a draft.
6. **Enter the appointment** with `calendar_create_event` only after the sender confirmed. Name the attendees exactly. If that is refused, tell the owner that it still has to be entered; they can ask you to do it in the chat.

## A calendar invitation

Show the owner the time and the conflicts, or that you could not look for any, then answer with `calendar_respond_to_invite` once they decided. Some tools ask you to repeat the event's title, start and organizer: copy them from `calendar_get_event`. To move or cancel an event, some tools ask you to repeat its present title, start, attendees and rooms (`resources`): copy them from `calendar_get_event`.

When a calendar tool refuses a change (a recurring series, attendees it cannot see, an event that changed meanwhile), tell the owner what was refused; do not work around it.

## Example

Options for the owner:
- **Tue, 9 Dec, 10:00–10:30 CET** (recommended: free morning)
- **Wed, 10 Dec, 14:00–14:30 CET**
- **Thu, 11 Dec, 09:00–09:30 CET**
