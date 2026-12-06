---
name: Summarise a Teams channel
description: Use when the recent conversation in a Teams channel or group chat has to be summed up, over a number of days: what was decided, what is still open, and who owes what. Reads the channel and its threads once and reports to whoever asked; posts the summary in Teams only when asked to. German requests count too: "fass die letzten 7 Tage im Kanal Vertrieb zusammen", "was wurde diese Woche in #projekt-alpha entschieden?", "welche Fragen sind im Support-Kanal offen?", "wer muss im Gruppenchat noch was liefern?". English too: "summarise the sales channel for the last week", "what's open in the support channel?", "post a weekly digest of #project-alpha". Not for answering a single message (Answer in Teams).
category: chat
auto_assign: true
requires_tools:
  - teams
guardrails:
  - Report only what the messages say; never invent a decision, a date or an owner.
  - Post the summary in Teams only when asked, and only in the channel or chat that was named.
  - Do not answer, edit or delete anything while summarising.
---

# Summarise a Teams channel

## 1. Find the channel

- From the task or event: the team id and channel id, or the chat id.
- Only a team id: `teams_list_channels(team_id)` and pick the channel by
  name; several match, ask which.
- No team id at all: ask for the channel, or for a message from it.

## 2. Read once, within N days

- `teams_read_messages(team_id, channel_id, top)`, top 50: the top-level
  posts, newest first, each with `created`. Stop at posts older than the N
  days asked for (default 7); say so when even 50 posts do not reach back
  that far.
- For each post in the period that started a discussion:
  `teams_read_thread(team_id, channel_id, message_id, top)`.
- A group chat: `teams_read_chat(chat_id, top)`, top 50.
- Do not open files; name them when they carry a decision.

## 3. Report

```
<channel> · <first date> to <last date> · <n> posts

Decisions
- <what was agreed> (<who>, <date>)
Open questions
- <question> (asked by <who>, <date>, unanswered)
Owners
- <person>: <what> by <date or "no date">
```

- Leave out an empty section instead of writing "none".
- Names as Teams shows them; dates with weekday.
- Under 15 lines unless more detail was asked for.

## 4. Post only when asked

Asked to post it: as a new post in the named channel,
`teams_send_card(conversation_id, card)` with the three sections as text,
or `teams_send_message(team_id, channel_id, text)`. Asked in a thread:
answer there with `teams_reply`. One post per request.

## Rules

- Never dump raw message JSON or quote whole messages; one sentence at
  most when the wording matters.
- After the same error twice (for example the app is not in that team),
  change approach or say what failed.
