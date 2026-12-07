---
name: Hand off to a person in Teams
description: Use when a question in Teams is one the agent cannot or must not answer itself (a decision, a price exception, a complaint, missing access, a personal matter) and a person has to take over. Mentions the right person in the same thread, sums up the question and what is known, and tells the asker who takes over. German requests count too: "ich will mit einem Menschen sprechen", "kann mir jemand aus dem Vertrieb helfen?", "das muss der Teamleiter entscheiden", "bitte gib das an die Buchhaltung weiter". English too: "can a human help me?", "this needs a manager's decision", "please pass this to accounting". Not for questions the agent can answer from its tools (Answer in Teams).
category: chat
auto_assign: true
requires_tools:
  - teams
guardrails:
  - Hand off in the same thread the question was asked in; never move it to another channel or a direct message on your own.
  - Mention only people who are members of the conversation and responsible for the matter.
  - Never promise what the person taking over will do or decide.
---

# Hand off to a person in Teams

## 1. Who takes over

- Your instructions or memory name who is responsible for what (sales,
  accounting, IT, a team lead). Use that list; never guess a person.
- Find their user id among the conversation's members:
  `teams_lookup_user(conversation_id, user_id)` checks an id you have;
  in a thread, ids of people who already wrote appear in
  `teams_read_thread(team_id, channel_id, message_id, top)`.
- Nobody named for this matter, or they are not in the conversation: say
  so in the thread and ask the asker to contact them directly.
- Hand off early rather than late: after one honest attempt, or at once
  when the question asks for a decision, an exception or a complaint.

## 2. Hand off in the thread

One `teams_reply(conversation_id, message_id, team_id, text,
mention_user_ids)` with `mention_user_ids` = the person taking over and the
asker. The text:

```
<person>, could you take this over?
Question: <one sentence, in the asker's words>
Known: <what you found, with links>
Open: <what needs a person: the decision, the access, the exception>
```

Then one line for the asker: who takes over, and that you will not answer
further on this. Use the language of the conversation.

## 3. After the hand-off

- Do not answer in that thread again unless someone asks you directly.
- In a direct message, where you cannot mention anyone else: tell the
  asker whom to contact and how, and stop there.

## Rules

- Never dump raw message JSON; summarise.
- After the same error twice (an id the tool refuses), stop and say in the
  thread that a person will follow up, without a mention.
