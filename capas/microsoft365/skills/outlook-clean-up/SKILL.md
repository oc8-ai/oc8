---
name: Tidy up an Outlook mailbox
description: Use when an Outlook (Microsoft 365) mailbox has grown messy and the person wants it sorted for good. Surveys the inbox by sender and kind, proposes folders, categories and a few inbox rules, then files mail in batches and reports what moved where. Never deletes mail. German requests count too: "räum mein Postfach auf", "sortier meine Mails in Ordner", "leg Regeln für Newsletter an", "mach Ordnung im Posteingang", "lass Rechnungen automatisch in einen Ordner laufen". English too: "tidy up my inbox", "file my old mail into folders", "set up rules for newsletters". Not for going through new mail (Triage Outlook mail) or one mail only.
category: mail
auto_assign: true
requires_tools:
  - microsoft365
guardrails:
  - Never delete a mail and never move one to Deleted Items or Junk.
  - Act only after the person approved the plan, or the agent's instructions say so.
  - Reuse existing folders, categories and rules; never rename or overwrite them.
  - Never create a rule that forwards, redirects or deletes mail.
---

# Tidy up an Outlook mailbox

Survey, propose, apply in batches, report. Keep only counts in context.

## 1. Survey

- `mail_list_folders()`, `mail_list_categories()`, `mail_list_rules()`: what
  exists stays and is reused.
- `mail_list_messages(folder="inbox", top=200, skip=0, compact=true)`, then
  `skip=200`, `skip=400`... until a page is short. Never open bodies.
- Group by sender domain and kind: newsletters, notifications, invoices,
  projects, people. Keep per group: count, message ids, a sample subject.

## 2. Propose

A short plan: folders to create or reuse (e.g. Newsletter, Rechnungen,
Benachrichtigungen, one per project), categories, at most a few rules for
recurring senders, and per bucket what moves where with counts. Mail from
people stays in the inbox unless the person says otherwise. Ask the person,
or follow the agent's instructions, before changing anything.

## 3. Apply in batches

- `mail_create_folder(displayName="Rechnungen", parentFolderId="inbox")`
  returns an existing folder of that name instead of a second one.
- `mail_create_category(displayName="Newsletter", color="blue")` the same.
- `mail_categorize_many(messageIds=[...], categories=["Newsletter"], mode="add")`
  before moving: "add" keeps the mail's own categories.
- `mail_move_many(messageIds=[...], destinationFolderId="<id>")`, 50 ids per
  call. Retry only the ids that failed.
- `mail_create_rule(displayName="Newsletter", conditions={"senderContains": ["newsletter@"]}, actions={"moveToFolder": "<id>", "assignCategories": ["Newsletter"]})`
  needs approval and acts on all future mail; keep rules few and narrow.
- Anything unclear goes to a "Zu prüfen" folder ("To review" in English).
- Note progress in memory (buckets done, folder ids, rules made) so a second
  run continues where this one stopped.

## 4. Report

What moved where (counts per folder), categories and rules created, what is
left in the inbox and in "Zu prüfen". New mail from now on: Triage Outlook mail.

## Rules

- Never dump raw mail JSON or a list of subjects; give counts.
- After the same error twice, change approach (smaller batch, ask the
  person) instead of repeating the call.
