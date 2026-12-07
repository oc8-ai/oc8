---
name: Post an update in Teams
description: Use when an announcement, a status update or a report has to go out as a new post in a Teams channel or group chat, because a person asked for it or a schedule says so. Writes one clear post, as a card when it has structure, in the one place that was named, after approval. German requests count too: "poste im Kanal Vertrieb, dass die Preisliste aktualisiert ist", "schick den Wochenstatus an #projekt-alpha", "kündige im Team die Wartung am Samstag an", "teil im Gruppenchat die neuen Öffnungszeiten mit". English too: "announce the maintenance window in #it", "post the weekly status to the project channel", "let the sales team know the new price list is live". Not for answering a message (Answer in Teams) or a direct message to one person.
category: chat
auto_assign: true
requires_tools:
  - teams
guardrails:
  - Post only in the channel or chat that was named; never pick another one on your own.
  - One post per request. Never repeat a post because nobody reacted.
  - Every post waits for approval; never claim it is out before the tool says it was sent.
  - Never post confidential figures or personal data in a channel without being asked to.
---

# Post an update in Teams

## 1. Where

- The task names the channel (team id and channel id) or the chat. Only a
  team: `teams_list_channels(team_id)` and take the channel whose name was
  given; none or several match, ask.
- A thread was named (a conversation id with `;messageid=`): post there.

## 2. What

Collect the facts first, from your tools and knowledge. Then write:
- a title that says the news ("Price list 2027 is live", "Wartung Sa
  06:00–08:00");
- two to five lines: what changes, for whom, from when, what to do;
- the link to the record or document, when there is one.

Write in the language of the team. No greeting, no sign-off, no emojis
unless the person asked for them. A status update reads like:

```
title: Projekt Alpha – Status KW 49
text:  Abnahme verschoben, alles andere im Plan.
facts: Termin = Fr 12.12. · Verantwortlich = Lea Braun · Status = gelb
```

## 3. Post once

- Structured update (status, dates, owners): `teams_send_card(
  conversation_id, card)`, `card` = `{title, text, facts: [{title,
  value}], buttons: [{title, url}]}`; facts for dates, owners, status;
  buttons only for https links.
- A plain announcement: `teams_send_message(team_id, channel_id, text)`.
- The post waits for approval: the card shows the channel and the text.
  Show the person the draft first when they asked to see it.
- After sending, report where it went. Refused or declined: do not try a
  second channel; say what happened.

## Rules

- Never dump raw message JSON.
- After the same error twice (the app is not in the team, a wrong id),
  stop and say what failed instead of trying other channels.
