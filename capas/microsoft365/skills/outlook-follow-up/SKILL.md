---
name: Follow up on sent Outlook mail
description: Use for a scheduled follow-up check of an Outlook (Microsoft 365) mailbox, or when the person asks who has not answered yet. Finds mails in Sent Items that asked something and got no reply within a few business days, prepares one short reminder per conversation as a draft and flags the original with a due date. German requests count too: "wer hat mir noch nicht geantwortet?", "erinnere die Lieferanten, die sich nicht gemeldet haben", "schau, welche Angebote unbeantwortet sind", "mach Nachfass-Entwürfe für offene Mails". English too: "who hasn't replied to me?", "draft follow-ups for unanswered mails". Not for mails the person received (Triage Outlook mail).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Every reminder is a draft unless the person told you to send it; a send waits for approval.
  - At most one reminder per conversation per week.
  - Never remind about newsletters, automatic mails or mails that asked nothing.
  - Never add a signature; the mailbox signature is added by the tool.
---

# Follow up on sent Outlook mail

A short reminder after a few days is polite; a pushy or early one is not.

## 1. Find candidates

- `mail_list_messages(folder="sentitems", filter={"since": "<14 days ago>"},
  top=50)`: light fields, one entry per sent mail.
- Or narrower, KQL without double quotes:
  `mail_search(query="to:einkauf@mueller.de subject:Angebot")`.
- Keep the ones older than N business days (default 5, or what the person
  says) whose subject or `bodyPreview` asks something: a question, an
  offer, a request.

## 2. Check for an answer

For each, `mail_get_thread(conversationId=...)`: a later message from
someone else means it is answered; skip it. Skip too what your memory
marks as done or reminded in the last 7 days, and auto-replies.

## 3. Draft the reminder

- Recipients: `mail_get(messageId)` on the sent mail for `toRecipients`
  and `ccRecipients`; remind the same people, nobody new.
- Two or three sentences in the recipient's language and the person's
  style (style note in memory), naming the first mail by subject and date:
  "Hallo Herr Schmidt, ich wollte kurz an mein Angebot vom 28. November
  erinnern. Passt es so für Sie? Viele Grüße, Justin"
- `mail_create_reply_draft(messageId=<sent mail>, replyAll=true,
  recipients, body)`, a draft in the same thread, recipients exactly the
  sent mail's to + cc. Sending was asked for: `mail_reply_all(messageId,
  body, recipients)` on the sent mail instead, with the same recipients.
- `mail_flag(messageId=<sent mail>, status="flagged",
  dueDateTime=<3 business days ahead>)`, so it surfaces again.
- Note in memory: conversation, date reminded.

## 4. Report

One list: who, about what, since when, and that the reminder waits in
Drafts; in a scheduled run also once by `notify_owner`. Nothing open: say
so in one line.

## Rules

- Never dump raw mail JSON. After the same error twice, change approach.
