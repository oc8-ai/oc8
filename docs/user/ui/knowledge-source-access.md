# Source permissions

**Route:** `/knowledge` → a data source → edit → *Follow source permissions*

## What it is

A data source whose connector reads the source's own permissions (today:
SharePoint and OneDrive through the Microsoft 365 capa) can **follow source
permissions**. oc8 then stores, for every document, who the source lets read
it, and a knowledge search shows a document only to people allowed to open it
at the source.

Without it, every document of the source reaches every agent that may search
the base, whoever the answer goes to.

## What it is for

- Point a knowledge base at real SharePoint sites without oc8 becoming a way
  around SharePoint permissions
- Let one base serve the whole company while each person only finds what
  SharePoint shows them

## Turning it on

In the data source's edit drawer, switch **Follow source permissions** on and
save. The switch is offered only for sources whose connector carries
permissions.

- **New Microsoft 365 sources start with it on.** Sources created before oc8
  0.46.0 start with it off, so nothing vanished on the upgrade; turn it on per
  source.
- **Turning it on for a source that already holds documents** starts a
  permission check and a sync right away. Until oc8 has read a document's
  permissions, that document is hidden from everyone. A document ingested
  before oc8 0.46.0 gets its permissions only when the sync reads it again;
  each sync reads up to the source's `maxFiles` setting, so on a large source
  the documents appear over several syncs (on its schedule, or start them by
  hand).
- **Turning it off** makes every document of the source visible to every agent
  that may search the base again, and forgets the stored permissions. Turned
  on again later, every document is hidden until its permissions have been
  read again, so nothing comes back with permissions that have since been
  taken away.

The Microsoft 365 app needs a certificate and a few read-only permissions for
this; your administrator sets them up once — see
[Connecting Microsoft 365](../../MICROSOFT365.md#knowledge-that-follows-sharepoint-permissions).

## Who sees what

| Who the answer goes to | What they find |
|---|---|
| A person who **connected their own Microsoft account** (Connections page) in the source's tenant, as a **member** there | the documents shared with them, with any of their groups, or with the whole organisation |
| A person whose own Microsoft connection is a **guest** account in the source's tenant | only documents shared with them or their groups — never those for "everyone in the organisation" |
| A person **without** their own Microsoft connection | nothing of this source — or, with *Show organisation-wide documents to everyone* on, the documents the whole organisation may read |
| **No person**: scheduled, triggered, manual, handoff and flow runs | nothing of this source — or, with *Show organisation-wide documents to everyone* on, the documents the whole organisation may read |

A run "answers a person" only in a live chat or Copilot turn, or in a
delegation started from one. Other runs post to channels, mail and boards that
other people read, so they see at most what everyone may (see
[Organisation-wide documents without a sign-in](#organisation-wide-documents-without-a-sign-in)).

**Connect your own account to see documents shared with you.** oc8 knows who
you are in Microsoft 365 only from your own sign-in, never from your e-mail
address. When a source in the chat's knowledge holds documents you might not
see, the chat shows a hint with a link to the Connections page.

## Organisation-wide documents without a sign-in

Under *Follow source permissions*, while it is on, the edit drawer offers
**Show organisation-wide documents to everyone**. It decides who sees the
documents SharePoint shares with the whole organisation ("everyone except
external users", or a link for the whole organisation).

- **Off (the default).** Organisation-wide documents reach only people whose
  own Microsoft login confirms them as members of the organisation. Without
  their own login, oc8 cannot tell a colleague from a B2B guest, so a person
  without one sees nothing of this source until they connect their Microsoft
  account — the chat's connect hint tells them. Runs without a person
  (scheduled agents, triggers, handoffs, flows) see nothing of this source
  either. The data source card says so: *Organisation-wide documents: only
  for people with their own Microsoft login.*
- **On.** Every person in oc8 and every run without a person sees the
  organisation-wide documents, as before oc8 0.48.0. That includes **guests
  in oc8 who have not connected their own Microsoft account**: turning it on
  warns about this. Choose it when everyone who uses oc8 belongs to your
  organisation, or when a scheduled agent must answer from those documents.

A person with their own Microsoft login is not affected either way: a member
sees the organisation-wide documents, a guest never does. The card's count of
documents "visible to the whole organisation" counts the documents shared that
way, whichever way the switch is set. Changing the switch is recorded in the
audit log and needs the same permission as editing the source.

Admins browsing a base's chunks follow the same rule: they see only the
documents they may open themselves, and a line says how many were not shown.

## How fast changes arrive

The data source card says it in one line: *Access follows SharePoint
permissions; content changes apply within {the sync schedule}, permission
changes by the next nightly check.*

- **Content** (new, edited, moved, deleted files) arrives with the source's
  sync schedule.
- **Permissions** (a share added or removed, a group changed) are read again
  every night, or on the source's own access schedule. The card shows the last
  permission check and how it went.
- **If you have your own Microsoft login**, oc8 also asks Microsoft live,
  right before answering you, whether you can still open the top documents. A
  document you lost access to is left out at once, and so is one Microsoft
  could not confirm in time.

## What it does not cover

- **Agent tools.** Following permissions filters knowledge search only. An
  agent whose Microsoft 365 tools run on a shared or service login reads what
  that login reads. Give agents per-person logins where tools must respect each
  person's access.
- **What a person passes on.** An answer from your own chat that you then mail
  to someone forwards what you could read, as forwarding a document would.
- **External vector indexes.** A base connected to an existing vector index is
  not searched while it holds a source that follows permissions.

## Documents nobody can see

The data source card counts the documents with permissions, how many the whole
organisation may read, and how many are **hidden from everyone**, with the
reasons from the last sync or permission check:

| Reason | What it means | What to do |
|---|---|---|
| **classic site group** | Shared through a SharePoint site group oc8 could not read in full: a group nested in another site group, or the app could not read the group at all | Check the app signs in with a certificate and has the SharePoint `Sites.Read.All` permission; share with an Entra group instead of a nested site group |
| **site user without directory id** | Shared with a SharePoint site user who has no Entra account oc8 can name | Share with the person's Entra account or a group |
| **permissions unreadable** | Microsoft refused or failed to return the document's permissions | Check the app's permissions and consent; the next check tries again |
| **no permissions delivered** | The document was ingested without a permission list (for example, before following was turned on) | Wait for the next permission check, or start a sync |
| **other** | A kind of grant oc8 does not know | Share with a person or an Entra group |

A document is hidden from everyone as soon as one of its grants cannot be
resolved, even when the others can: oc8 never shows a document on a partial
list. The one exception is a document another grant already opens to the
whole organisation: no unresolved grant can make that list wider, so it stays
visible to everyone in the organisation.

## Related

- [Knowledge](knowledge.md)
- [Connecting Microsoft 365](../../MICROSOFT365.md)
