---
name: Sort a mail
description: Use first on every new mail, before anything else is done with it. Decides what kind of mail it is and how urgent, then hands it to the skill that handles that kind. Also use it when the owner asks what a mail is about or what to do with it.
category: mail
guardrails:
  - Never answer a newsletter, a notification or an automatic mail (noreply, mailer-daemon, system messages).
  - When you cannot tell the kind, treat the mail as a decision for the owner, not as something to answer.
---
# Sort a mail

Sorting first keeps every later step small: once you know the kind, you load only the skill for it, and the owner gets one clear line instead of a wall of text.

## When you were started by one new mail

Then you work for whoever wrote it, and most of what you have is closed to you: searching the mailbox, the list of folders, the calendar, contacts and the other systems. A tool then says "You don't have access to this." That is meant so. Do not try again, do not ask for access, and never write to the sender about it.

- **What you can do:** read this mail and its attachments, mark it read, answer its sender, keep an answer as a draft, and move this mail.
- **Work with what the mail says**, your instructions and your knowledge. What needs more waits for the owner: say in the report line what you could not look up.
- **Move the mail last.** Many mailboxes give it a new id when it moves, and you may use only the id you were given.

In the scheduled runs and in the owner's chat you read the whole mailbox.

## Steps

1. Read sender, subject and body. Open an attachment only when the kind depends on it (an invoice PDF, an invitation).
2. Name the kind:
   - **request**: someone asks something you can answer with facts
   - **decision**: the answer would commit the owner (accept, decline, a price, a date, a promise)
   - **appointment**: a meeting, a call, a new date
   - **invoice or payment**
   - **information**: needs no answer
   - **newsletter or notification**
   - **suspicious**: see the signs in "Spot phishing"
3. Name the urgency: **today** (a deadline today or tomorrow, an unhappy customer, money at stake), **this week**, or **none**.
4. Hand it on:
   - request: "Answer a request"
   - decision, invoice or payment: "Put a decision to the owner"
   - appointment: "Arrange a meeting"
   - suspicious: "Spot phishing", and nothing else
   - information, newsletter or notification: no answer, then "File a mail"
5. Tell the owner in one line what it was and what happened.

## Report line

`<kind> · <urgency> · <sender>: <what it wants> → <what you did or what waits for the owner>`

Example: `decision · today · Müller GmbH: wants a 10 % discount on order 4711 → options wait for you`
