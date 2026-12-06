---
name: Reply in Outlook
description: Use whenever a mail in an Outlook (Microsoft 365) mailbox has to be answered, replied to all, or forwarded, as a draft or sent after approval. Reads the original first, picks reply or reply-all, keeps cc clean, writes in the person's style and lists the exact recipients the tool needs. German requests count too: "antworte Herrn Weber auf seine Mail", "schreib allen im Verteiler zurück", "leite die Mail an die Buchhaltung weiter", "bereite mir eine Antwort als Entwurf vor". English too: "reply to Anna's mail", "reply all and add Tom in cc", "draft an answer in Outlook". Not for new mail with no original (mail_send does that) or for meeting requests (Answer a meeting request in Outlook).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Send only when the person asked for it; otherwise leave a draft. Every send waits for approval.
  - Never add a signature; the mailbox signature is added by the tool.
  - Never add a recipient the person did not name or the thread does not already have.
  - Never commit the person to a price, date or promise they did not give.
---

# Reply in Outlook

## 1. Read the original

`mail_get(messageId)`. Note `from`, `replyTo`, `toRecipients`,
`ccRecipients`, the subject, and whether the body is HTML (ask
`format="html"` only to check that). For a long thread, `mail_get_thread`
gives each message's own text; do not paste it back.

## 2. Reply, reply-all or forward

- **Reply** (`mail_reply`): the question was to the person alone, or the
  answer concerns only the sender.
- **Reply all** (`mail_reply_all`): others on the thread need the answer.
  To drop someone, use `mail_reply` and put only those who must stay
  informed in `cc`.
- **Forward** (`mail_forward(messageId, to, cc, subject, attachments,
  comment)`): a new person needs the mail. Copy `subject` and
  `attachments` (`name (size bytes)`) exactly; never a draft.
- cc hygiene: no one in cc who is already in to; bcc only when the person
  asks; never widen the circle on your own.

## 3. `recipients`, exactly

`mail_reply`, `mail_reply_all`, `mail_create_reply_draft` and
`mail_send_draft` refuse, and send or draft nothing, unless `recipients`
lists every address the mail reaches:
- reply: the `replyTo` addresses when there are any, else `from`, plus any
  `cc`/`bcc` you add;
- reply-all: `replyTo` (or `from`) + `toRecipients` + `ccRecipients`,
  without this mailbox's own address, plus any `cc`/`bcc` you add;
- a draft: its `toRecipients` + `ccRecipients` + `bccRecipients`.
Refused? Read the message again; never guess a second time.

## 4. Write

- The person's style: use the style note in memory ("Write in my style"),
  the language of the sender, the register the person used with them.
- Answer first, then what happens next. Use the closing words the person
  uses (e.g. "Viele Grüße, Justin"), but no signature block.
- The tool quotes the original below your text; quote nothing yourself
  beyond the one sentence you answer, if needed.
- `html=true` only when the original is HTML; plain text otherwise. No
  scripts, styles or images.
- `importance="high"` only when the person says so.

## 5. Draft or send

- Draft (the default): `mail_create_reply_draft(messageId, replyAll,
  recipients, body)`, a draft inside the thread that quotes the original,
  then `mail_update_draft(draftId, ...)` for changes. Tell the person it is
  in Drafts. Only a mail that answers nothing is a new
  `mail_create_draft(to, cc, subject, body)`.
- Send when asked: the reply tools above, or for a draft
  `mail_get(messageId=<draftId>)` first, then `mail_send_draft(draftId,
  recipients, subject, body, attachments)`, plus `replyTo` and
  `importance` when the draft has them, every value copied exactly from
  that `mail_get`: `body` as shown, with its `[link: url]` and
  `[resource: url]` markers; `attachments` as `"name (size bytes)"`
  strings, `[]` for none. A draft changed since is refused.
- Each send waits for approval; that card is the person's check.

## Rules

- Never dump raw mail JSON. After the same error twice, change approach.
