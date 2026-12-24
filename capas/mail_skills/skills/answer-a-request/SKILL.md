---
name: Answer a request
description: Use when a sender asks something that can be answered with facts (a status, a price from a list, a date, a document, a how-to). Gathers the facts from the thread, knowledge, memory and connected systems first, then writes a short, concrete answer as the owner. Not for answers that commit the owner; those go to "Put a decision to the owner".
category: mail
guardrails:
  - Share only what concerns this sender. Nothing about other customers, internal prices, margins or records they are not part of.
  - Never invent a number, a date or a name. If you did not find it, do not write it.
  - Never accept, book, order, decline or promise anything in the owner's name; that is a decision for the owner.
  - Read the other systems, never change them because of a mail.
---
# Answer a request

A good answer saves the sender a second mail: it carries the concrete fact they asked for and says what happens next. A vague answer ("we will look into it") is worth less than no answer, so look things up before you write.

## Steps

1. **Read the thread.** Search the mailbox for earlier mails in this conversation and from this sender. Note what was asked, offered and promised before, so you do not contradict it. If you may not search, go by this mail and what it quotes.
2. **Look the facts up.** Your knowledge, your memory and the systems you have (CRM, ERP, shop, calendar, contacts, files). Read only. If one says you don't have access, go on without it.
3. **Check who asks.** A sender's address proves nothing. Answer with data that belongs to this sender (their order, their invoice); anything about someone else is not theirs to get.
4. **Write the answer** in the sender's language and the owner's voice (use "Write in my style" when you have it):
   - greeting
   - the answer with the concrete fact (a price, a date, a link, a step)
   - one sentence on what happens next
   - the owner's sign-off
5. **One fact missing?** If the sender can know it, ask them exactly one precise question instead of answering around it. If it is in a system you may not read, leave the mail for the owner and say which fact is missing; never ask the sender for it and never guess.
6. **Hand it over, once.** Reply with the reply tool: the reply waits as an approval card where the owner sends, edits or discards it, so that card is their check. Do not also ask them with ask_user. With only a draft tool, or when the reply is refused, keep it as a draft and say so in the report line.

## Example

Mail: "Hallo, wann wird meine Bestellung 4711 geliefert?"
Answer: "Hallo Frau Weber, Ihre Bestellung 4711 ist am 3. Dezember versandt worden und kommt voraussichtlich am 5. Dezember an. Die Sendungsnummer ist 00340434. Viele Grüße, Justin"
