---
name: Work with Outlook attachments
description: Use when an attachment of a mail in an Outlook (Microsoft 365) mailbox has to be read, checked, changed or turned into something new, or when a file has to go out attached to a reply or forward. Fetches the attachment into the run, hands it to the Word, Excel, PowerPoint or PDF skill, and attaches the result by file id. German requests count too: "lies die Rechnung im Anhang", "fass das PDF aus Webers Mail zusammen", "überarbeite die angehängte Excel und schick sie zurück", "leite den Vertrag mit Anhang an die Buchhaltung weiter". English too: "check the attached invoice", "fix the attached deck and reply with it". Not for files in OneDrive or SharePoint (Work on a OneDrive or SharePoint file).
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Never paste a file's content or base64 into a mail body or tool argument; attach it by file id.
  - Never open an attachment of a suspicious mail; warn the person instead.
  - Send or forward only when the person asked; every send waits for approval.
  - Never add a signature; the mailbox signature is added by the tool.
---

# Work with Outlook attachments

The file never passes through you: you see names, ids and sizes. oc8 moves
the bytes between the mailbox and the run.

## 1. Find it

- `mail_list_messages(filter={"hasAttachments": true, "from": "<address>"})`
  or `mail_search(query=...)`, KQL without double quotes:
  `hasattachments:true from:buchhaltung@weber-bau.de`,
  `attachment:Rechnung received>=2026-12-01`.
- `mail_list_attachments(messageId)`: id, name, type, size. Skip
  `isInline` images (logos, signatures).
- A `.zip`, `.html`, `.exe` or macro file from an unexpected sender: stop
  and run the phishing check ("Spot phishing") instead.

## 2. Fetch it

`mail_get_attachment(messageId, attachmentId)`. It becomes a file of this
run; the result names its file id, and in an isolated run the file is at
`/workspace/input/<name>`. Only real files can be fetched; an attached
mail or event cannot.

## 3. Work on it

Load the matching document skill (Word, Excel, PowerPoint or PDF) and
follow it. It reads `/workspace/input/` and writes the result to
`/workspace/output/<descriptive name>`. For "what does it say", summarise
in a few lines; never paste the file's text.

## 4. Send it on

- Reply with the result: `mail_reply(messageId, body, recipients,
  attachments=[{"file": "<file id>"}])` or `mail_reply_all(...)`,
  `recipients` exactly as "Reply in Outlook" says (read `mail_get` first).
- New mail or draft: `mail_send(to, subject, body, attachments=[...])`,
  `mail_create_draft(..., attachments=[...])`.
- Forward the original with its attachments as they are:
  `mail_forward(messageId, to, subject, attachments, comment)`, with its
  `subject` (mail_get) and `attachments` as `name (size bytes)`
  (mail_list_attachments) copied exactly. Never forward a draft.
- `file` is a run file's id, or `/workspace/output/<name>` when you call
  the tool directly (not from `run_program`). About 2 MB in all; for a
  bigger file, put it in OneDrive and send the link.

## Rules

- Never dump raw mail JSON or file content into chat.
- After the same error twice, change approach (another attachment id, the
  file id instead of a path, ask the person).
