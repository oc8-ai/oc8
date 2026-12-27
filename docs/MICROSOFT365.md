# Connecting Microsoft 365

This is the setup guide the capa's own form points at. It walks through the
Microsoft side once — creating an app registration, granting it permissions,
and consenting to them — and then through the four things oc8's form asks for.

You need to be a **Global Administrator** (or an Application Administrator plus
a Privileged Role Administrator) in your Microsoft 365 tenant. If you are not,
the "Grant admin consent" button in step 4 will be greyed out and nothing else
in this guide will help — get whoever holds that role to do steps 1–4 with you.

Budget about 15 minutes.

---

## What kind of connection this is

oc8 connects to Microsoft 365 as an **application**, not as a person. There is
no "sign in with Microsoft" window, nobody's password is involved, and the
connection does not stop working when an employee leaves.

Two consequences worth knowing up front, because they explain several of the
choices below:

- **The app has no inbox of its own.** Because no person is signed in, every
  mail, calendar or contacts action has to say *which mailbox* it means. That is
  what the "Default mailbox" field and the `userId` tool argument are for — see
  [Which mailbox does it act on?](#which-mailbox-does-it-act-on) below.
- **Permissions are granted once, centrally, by you.** The app can reach exactly
  what you consent to in step 4 and nothing else. There is no per-user prompt
  and no way for an agent to widen its own reach later.

---

## 1. Create the app registration

1. Go to [portal.azure.com](https://portal.azure.com) and open **Microsoft Entra ID** (this is the
   service that used to be called Azure Active Directory — both names still
   appear in the portal).
2. In the left menu choose **App registrations**, then **New registration**.
3. Give it a name you will recognise later — `oc8` is fine.
4. Under **Supported account types** choose
   **Accounts in this organizational directory only (single tenant)**.
5. Leave **Redirect URI** empty. oc8 does not use one for this kind of
   connection.
6. Click **Register**.

You now land on the app's **Overview** page. Two of the four values the oc8 form
wants are on it:

| oc8 form field | Where to find it |
|---|---|
| **Azure AD tenant ID** | Overview → *Directory (tenant) ID* |
| **Application (client) ID** | Overview → *Application (client) ID* |

Both are GUIDs (`8f3c…-…-…-…-…`). Copy them somewhere for a moment.

---

## 2. Create a client secret

> **Using the knowledge base with SharePoint permissions?** Then the app signs
> in with a **certificate** instead, and you can skip this step: oc8 creates
> the certificate for you in step 6. See
> [Knowledge that follows SharePoint permissions](#knowledge-that-follows-sharepoint-permissions).
> A certificate works for every tool too, and is the form's default.

1. Still inside the app registration, choose **Certificates & secrets** in the
   left menu.
2. **Client secrets** tab → **New client secret**.
3. Description: anything. Expiry: pick a period you are willing to diarise —
   24 months is the usual maximum. **Write the expiry date in your calendar
   now.** When the secret expires the connection stops working, and the only
   symptom is that agents suddenly have no Microsoft 365 tools.
4. Click **Add**.

The **Value** column now shows the secret **once**. Copy it immediately — the
portal will never show it again, and it is not recoverable. (The *Secret ID* is
not the secret; you want the *Value*.)

> Rotating an expired or leaked secret later is safe: create a new one, paste it
> into the same oc8 setup form, submit. oc8 updates the existing connection in
> place rather than creating a second one.

---

## 3. Add the Graph permissions

1. Left menu → **API permissions** → **Add a permission**.
2. Choose **Microsoft Graph**.
3. Choose **Application permissions** — *not* Delegated permissions. This is the
   single most common mistake in this whole guide. Delegated permissions
   describe what an app may do *on behalf of a signed-in person*, and no person
   is signed in here, so an app registration with only delegated permissions
   mints a perfectly valid token that is then refused on every single call.
4. Tick the permissions you want from the table below and click **Add
   permissions**.

| What you want the agent to do | Permission to grant |
|---|---|
| *(always required — see the note below)* | `Organization.Read.All` |
| Read, search, send, reply, reply-all, forward, draft, flag, categorize, move, delete mail; create mail folders; move and categorize many mails at once | `Mail.ReadWrite`, `Mail.Send` |
| List the mailbox's Outlook categories and inbox rules | `MailboxSettings.Read` |
| Also create categories, and create or delete inbox rules (the `outlook-clean-up` skill) | `MailboxSettings.ReadWrite` (instead of `MailboxSettings.Read`) |
| Read, create, update, cancel calendar events; respond to invites; free/busy (the `outlook-meeting-reply` skill needs at least calendar read) | `Calendars.ReadWrite` |
| Read SharePoint / OneDrive files (also used by the knowledge base) | `Sites.Read.All`, `Files.Read.All` |
| Also write, upload or replace those files | `Sites.ReadWrite.All`, `Files.ReadWrite.All` |
| Let the knowledge base follow SharePoint permissions | `GroupMember.Read.All`, `User.Read.All`, plus **SharePoint** `Sites.Read.All` — see [below](#knowledge-that-follows-sharepoint-permissions) |
| Show who works at your company under **Who's who** (name, department, job title) | `User.Read.All` — see [below](#whos-who-the-people-of-your-company) |
| List a team's channels | `Team.ReadBasic.All` |
| List a user's Teams chats | `Chat.Read.All` |
| Search and read contacts | `Contacts.Read` |

**Grant only the rows you actually need.** A permission you never granted is a
whole category of mistake an agent cannot make. If you skip a row, the matching
tools fail with a clear "Microsoft Graph rejected the credentials (HTTP 403) —
check the app registration's Graph permissions and admin consent" message rather
than doing something surprising.

**Teams through this connection is read-only, and that is Microsoft's limit,
not ours.** An agent can list a team's channels and list a person's chats, but
it cannot post a Teams message with the app's permissions. Microsoft Graph only
allows sending a Teams channel or chat message on behalf of a *signed-in
person*, and — as step 3 above explains — no person is signed in for this kind
of connection. There is no Application permission you can tick to enable it.
Two other ways reach Teams: the `teams` capa runs an agent as a **Teams bot**
([Microsoft Teams](user/integrations/teams.md)), and a person who connects
their own Microsoft account can let their agent write **as them** (see
[Teams as the signed-in person](#teams-as-the-signed-in-person)).

**Why `Organization.Read.All` is not optional.** When you submit the oc8 form it
immediately asks Microsoft one harmless read-only question — "which organisation
is this?" — to check that your permissions were really consented and not just
listed. That question is `GET /organization`, and under application permissions
it needs `Organization.Read.All`. Without it, setup fails at the last step with
a 403 even though everything else is correct. It reads your tenant's display
name and verified domains; it grants no access to mail, files or people.

---

## 4. Grant admin consent — this is a separate click

Adding a permission in step 3 does **not** activate it. The API permissions list
now shows your permissions with a status of *"Not granted for &lt;your org&gt;"*, and
in that state Microsoft will still happily issue oc8 a token — a token that is
refused on every actual call.

On the **API permissions** page, click **Grant admin consent for &lt;your
organisation&gt;** and confirm.

Every row in the list must then read **"Granted for &lt;your organisation&gt;"** with
a green check. If any row still says *Not granted*, consent did not complete —
usually because your account lacks the role at the top of this page.

This is the single most common reason a Microsoft 365 connection appears
correct and does not work.

---

## 5. Find your SharePoint site IDs (only if you want the knowledge base)

Skip this section entirely if you only want the Mail / Calendar / Teams / Office
tools. The **SharePoint site IDs** field may be left empty, and you can fill it
in later without redoing anything above.

A SharePoint site ID is not the site's URL. It is a composite of three parts
separated by commas:

```
contoso.sharepoint.com,7d1b9e5a-…-…-…-…,4f2c8a13-…-…-…-…
```

To get it for a site whose URL you know:

1. Sign in to [Microsoft Graph Explorer](https://developer.microsoft.com/graph/graph-explorer) with an
   account that can see the site.
2. Run this query, substituting your own tenant and site name:

   ```
   GET https://graph.microsoft.com/v1.0/sites/contoso.sharepoint.com:/sites/Marketing
   ```

3. Copy the `"id"` value from the response. That whole comma-separated string is
   what goes in the form.

Several sites go in the same field separated by commas. Because each id already
contains commas, paste them one after another exactly as returned — oc8 splits
on commas and reassembles them.

Emptying this field later and submitting again **stops** the knowledge sync
without deleting anything already indexed.

---

## 6. Fill in the oc8 form

Capas → **Microsoft 365** → *Connect Microsoft 365*.

| Field | What to paste |
|---|---|
| **Azure AD tenant ID** | *Directory (tenant) ID* from step 1 |
| **Application (client) ID** | *Application (client) ID* from step 1 |
| **Client secret** | the **Value** from step 2 (client-secret sign-in only) |
| **Sign-in method** | `certificate` (default, needed for SharePoint permissions) or `client_secret` |
| **Department** | which department's agents get these tools |
| **Default mailbox** | see below — optional, but usually wanted |
| **Mail signature** | optional — see [The mail signature](#the-mail-signature) |
| **SharePoint site IDs** | from step 5, or leave empty |

**Department is not decoration.** Agents are given tools by department. A
connection with no department set is reachable by nobody — setup succeeds, the
credentials test green, and every agent run has zero Microsoft 365 tools with no
error anywhere. Setting up the same capa for a second department creates a
second connection; it does not move the first one.

Submitting the form checks the credentials against Microsoft before saving
anything. If it comes back with an error, nothing was stored — fix the cause and
submit again.

With **Sign-in method** `certificate`, the first submit does not finish the
setup: it shows a certificate to upload first. See the next section.

---

## Knowledge that follows SharePoint permissions

A SharePoint or OneDrive data source can follow SharePoint's own permissions:
each document then reaches only the people SharePoint lets read it. What people
see is explained in [Source permissions](user/ui/knowledge-source-access.md).
New Microsoft 365 sources have **Follow source permissions** on; sources
created before oc8 0.46.0 keep it off until you turn it on in the source's
edit drawer.

It needs three things on the Microsoft side.

**1. A certificate, not a client secret.** oc8 reads classic SharePoint site
groups (Owners, Members, Visitors) through SharePoint's own REST API, and that
API accepts only app tokens issued for a certificate. With a client secret,
every document shared only through a site group stays hidden.

1. In the oc8 form, leave **Sign-in method** at `certificate` and submit.
2. oc8 creates a key pair and shows the public certificate: copy it or click
   **Download .cer**. The private key stays in oc8's secret store and is never
   shown or exported.
3. In the app registration, **Certificates & secrets** → **Certificates** →
   **Upload certificate**, and pick the `.cer` file. The thumbprint the portal
   shows matches the SHA-1 thumbprint oc8 shows.
4. Back in oc8, click **Verify**. oc8 signs in once with the certificate and
   saves the connection.

The panel shows the certificate's expiry: diarise it as you would a secret's.
Switching a working client-secret connection to a certificate stops it until
the certificate is verified.

**2. Read-only permissions, consented again.** On top of `Sites.Read.All` and
`Files.Read.All` from step 3, add these **Application** permissions:

| API | Permission | What oc8 reads with it |
|---|---|---|
| Microsoft Graph | `GroupMember.Read.All` | the groups a person belongs to (`transitiveMemberOf`, nested groups included), and the owners of a Microsoft 365 group |
| Microsoft Graph | `User.Read.All` | whether a person is a member or a guest (`userType`), and the object id of a SharePoint site user |
| SharePoint (*Office 365 SharePoint Online*, under **APIs my organization uses** or **Microsoft APIs**) | `Sites.Read.All` | the members of classic site groups |

Then **Grant admin consent** again (step 4): a permission added later is not
granted until you click it. oc8 needs **no** `Sites.FullControl.All` and no
write permission for this.

**3. Each person connects their own Microsoft account** on the Connections
page (see *Letting people connect their Microsoft or Google account* in
[DEPLOY.md](DEPLOY.md)). oc8 knows who a person is in Microsoft 365 only from
their own sign-in in the same tenant — never from their e-mail address. Without
it, oc8 cannot tell a member from a B2B guest, so by default the person — and
every run without a person, such as a scheduled agent — sees nothing of the
source. Turn on **Show organisation-wide documents to everyone** on the data
source to let them see the documents the whole organisation may read (guests
in oc8 without their own login then see them too); see
[Source permissions](user/ui/knowledge-source-access.md#organisation-wide-documents-without-a-sign-in).

**How fast changes reach oc8.**

- **Content** — new, changed, moved or deleted files — arrives with the source's
  sync schedule. Set one on the data source; every 15 minutes is a good choice.
- **Permissions** — a share added or removed, a change to a site group — are
  read again by a permission check every night at 03:00 (organisation time), or
  on the source's own access schedule. Without `Sites.FullControl.All`,
  Microsoft's change feed does not report sharing changes, so this check is
  what picks them up.
- **A person with their own Microsoft login** also gets a live check: right
  before an answer, oc8 asks Microsoft, with that person's own login, whether
  they can still open each of the top 10 documents. A revoke takes effect at
  once.

**Tools are not filtered.** This applies to the knowledge base only. An
agent's Microsoft 365 tools on this connection read what the app can read. Use
per-person logins where tools must respect each person's access.

---

## Who's who: the people of your company

Under **Who's who** everybody who may see the company overview sees the name,
department and job title of their colleagues, and nothing else. An
administrator switches it on. oc8 then reads the people from Microsoft, with this
app registration, once a day.

It needs one **Application** permission: `User.Read.All` (Microsoft Graph).

1. In the app registration: **API permissions** → **Add a permission** →
   **Microsoft Graph** → **Application permissions** → `User.Read.All` →
   **Add permissions**.
2. **Grant admin consent for &lt;your organisation&gt;** (step 4). Until you do, oc8
   says that a permission is missing.
3. Back in oc8, choose **Read now**.

- **Who is read:** accounts that are switched on and are members of your
  organisation. No guests and no disabled accounts. A shared mailbox or a room
  with an account that is switched on appears too: hide it in oc8.
- **What is kept:** name, department, job title and Microsoft's own id of the
  person. oc8 does not ask for an e-mail address. By that id oc8 knows a member
  again who has connected their own Microsoft account.
- **Shared accounts**, such as a reception's: if several members have connected
  the same account, or one member has connected several accounts of your
  organisation, oc8 joins none of these with a member. Each account is then
  listed by itself, and so is what you typed for that member. If one of these
  members is hidden, an account that is new in the list is hidden too. You see it
  among the hidden and can show it. An account everybody sees already stays
  visible.
- **Only an administrator hides or shows somebody.** Nobody is hidden or shown
  again because somebody connects or disconnects an account. So oc8 joins an
  account with a member only while both are hidden or both are visible. Two
  visible entries that are joined become one, under the name from Microsoft: if
  Max connects only the reception's account, the list shows "Reception" and no
  longer "Max". If you hide an entry from Microsoft that is not joined with a
  member, hide what you typed for that person too, or
  [add an entry for them](user/company-overview.md#for-administrators) and hide
  that.
- **Who is hidden** may have to be hidden again: after the first reading, after
  switching off, after restoring a backup, and when somebody new appears in
  Microsoft or gets a new account there. oc8 matches nobody by name, so have a
  look at the list then
  ([what helps](user/company-overview.md#for-administrators)).
- **If a reading breaks off**, everything stays as it was, and oc8 tries again.
- **If fewer than half of the people are left**, oc8 does not take that over and
  asks an administrator first. If nobody is left, it cannot be taken over: switch
  Who's who off if that is right.
- **Who's who switched off, or the connection removed:** oc8 deletes what it has
  read.
- **The Microsoft 365 capa switched off:** the list stays as it was read last,
  also with people who have left your company since. Nothing is read until the
  capa is on again.

---

## Which mailbox does it act on?

Because the app has no inbox of its own, every Mail, Calendar and Contacts tool
needs to know which mailbox it is working in. There are two ways it can find
out, and they work together:

- **Default mailbox** (this form, optional). A user principal name such as
  `info@contoso.com`, or that user's object ID. Every mail, calendar and
  contacts action uses this mailbox unless the agent explicitly names another.
  This is what most tenants want: set it once, never think about it again.
- **`userId`** (per tool call, optional). Any tool call may name a different
  mailbox, which is what lets one agent work across several mailboxes the app
  registration is permitted to reach.

If you set no default mailbox **and** an agent makes a call without naming one,
that call fails with *"no userId given and no default_user configured for this
connection"* rather than doing something to an unexpected mailbox. Leaving the
default empty is therefore a legitimate, deliberately strict choice — not an
oversight — for a setup where every call should name its target.

The Teams channel listing tool is unaffected: a channel is addressed by team and
channel ID and has no mailbox.

---

## Outlook mail tools and skills

Besides search, read, send, reply, move and delete, the mail agent can:

- **Send with more control.** `mail_send`, `mail_reply` and
  `mail_create_draft` take `cc`, `bcc`, `importance` (`low`, `normal`,
  `high`) and `html` (a simple HTML body).
- **Reply to everyone and forward.** `mail_reply_all` and `mail_forward`
  (forward takes `to`, `cc`, an optional plain-text comment, and the
  original's `subject` and `attachments`, see below).
- **Read lists and threads.** `mail_list_messages` lists a folder (for
  example `inbox` or `sentitems`) with filters for sender, unread, since,
  attachments and flagged, at most 200 per call. `mail_get_thread` returns
  up to 25 messages of a conversation, oldest first.
- **Work with drafts.** `mail_create_reply_draft` starts a threaded reply
  draft; `mail_update_draft` changes subject, body, recipients or importance
  (only on drafts, never on sent mail); `mail_send_draft` sends it.
- **Mark mail.** `mail_flag` (flagged, complete, not flagged, with an
  optional due date) and `mail_categorize`.
- **Clean up a mailbox.** `mail_list_messages` takes `top` up to 200, a
  `skip` for the next page and `compact` (no preview) to survey a large
  inbox. `mail_create_folder` creates a folder, or returns the one of that
  name that is already there. `mail_move_many` and `mail_categorize_many`
  work on up to 50 messages per call (through Graph's `$batch`, 4 requests
  at a time, since Exchange runs at most 4 per mailbox at once) and report
  a result per message; more than 50 are refused. A batch Graph does not
  answer marks only its own messages as failed ("busy, try again").
  `mail_categorize_many` with `mode: "add"` reads each message's categories
  first and keeps them; `"set"` replaces them. A moved message gets a new
  id, which the result names (`newId`). `mail_move`, `mail_move_many` and a
  rule's `moveToFolder` refuse Deleted Items, Junk Email and any folder
  inside them, by name or by id: moving mail there deletes it, and these
  tools never delete mail. A destination is accepted only when its parent
  folders lead up to the top of the visible folders (`msgfolderroot`); the
  mailbox root and Recoverable Items, or a folder whose place cannot be
  checked, are refused. `mail_list_folders` refuses a parent outside the
  visible folders too.
- **Categories.** `mail_list_categories` lists the mailbox's categories;
  `mail_create_category` adds one (or returns the existing one of that
  name). `color` is one of Graph's presets `preset0` to `preset24`, or its
  name: red, orange, brown, yellow, green, teal, olive, blue, purple,
  cranberry, steel, darkSteel, gray, darkGray, black, darkRed, darkOrange,
  darkBrown, darkYellow, darkGreen, darkTeal, darkOlive, darkBlue,
  darkPurple, darkCranberry (in this order).
- **Inbox rules.** `mail_list_rules`, `mail_create_rule` and
  `mail_delete_rule` (`/mailFolders/inbox/messageRules`). A rule acts on all
  mail still to come, so the personal mail assistant asks before creating or
  deleting one. In another agent, deleting one waits for approval on every
  basic setting, and creating one on *Vorsichtig*; set `mail_create_rule` to
  **Mit Freigabe** in **Was darf er?** to have it ask on the others too.
  Agents set up before 0.62.0 keep the limits they had: oc8 copied them
  into their rules. Only a safe subset is accepted:
  - conditions `senderContains`, `fromAddresses`, `subjectContains`,
    `bodyContains`, `headerContains`, `sentToMe`, `hasAttachments`, at least
    one of them;
  - actions `moveToFolder`, `assignCategories`, `markAsRead`,
    `markImportance`, `stopProcessingRules`.

  A rule's `moveToFolder` is checked once, when the rule is created. A
  folder moved into Deleted Items later takes the rule's mail with it;
  review rules with `mail_list_rules` when you reorganise folders.

  A rule that forwards (`forwardTo`, `forwardAsAttachmentTo`), redirects
  (`redirectTo`) or deletes (`delete`, `permanentDelete`) is refused: it
  would send mail out of the mailbox, or destroy it, for every future
  message. A person sets such a rule up in Outlook itself. A rule with the
  name of an existing one is refused too; existing rules are never changed.
  Categories and rules need the `MailboxSettings` permission (see step 3). A
  personal Microsoft connection asks for delegated `MailboxSettings.ReadWrite`;
  a person who connected before this release connects again once to grant it.
  In a tenant that restricts user consent, that new delegated scope may need
  an administrator to consent again (Entra admin center → Enterprise
  applications → the app → Permissions → Grant admin consent) before the
  reconnect succeeds.

Reading tools need no approval. Marking tools (`mail_mark_read`,
`mail_flag`, `mail_categorize` and the bulk clean-up tools) need none in the
personal mail assistant, which approves single tools. An agent on the basic
setting *Vorsichtig* asks before them as well. Sending tools (`mail_send`,
`mail_reply`, `mail_reply_all`, `mail_forward`, `mail_send_draft`) are
outward and cannot be undone, so the personal mail assistant and every agent
on *Vorsichtig* or *Ausgewogen* send them through the approval card; on
*Selbstständig* they run on their own unless the agent's rules say
otherwise.

### Eight Outlook skills

Agents with a Microsoft 365 connection get eight skills automatically:
**Triage Outlook mail**, **Reply in Outlook**, **Summarise an Outlook
thread**, **Follow up on sent Outlook mail**, **Answer a meeting request in
Outlook**, **Work with Outlook attachments**, **Tidy up an Outlook
mailbox** and **Watch deadlines in Outlook mail**. No assignment step is needed.
The deadline skill flags a received mail with its deadline (`mail_flag` with
`dueDateTime`) and checks the thread for the person's reply before reminding. The meeting skill reads free/busy
and invites, so the app needs calendar read access (`Calendars.ReadWrite`
covers it). The clean-up skill surveys the inbox, proposes folders,
categories and rules, then files mail in batches and never deletes any; it
needs `MailboxSettings.ReadWrite` for categories and rules. Everything else
needs `Mail.ReadWrite` and `Mail.Send`.

### What the approver sees

Reply-To is never sent anywhere the approval card did not show. Every reply
(`mail_reply`), reply-all, reply draft and `mail_send_draft` therefore takes
`recipients`: all addresses the mail goes to. The tool compares them with
what Graph really puts on the mail (including the original's Reply-To). On
a difference it deletes the draft it created, sends nothing and names the
real addresses.

`mail_send_draft` binds the whole stored draft to the approval:
`recipients`, `subject`, the canonical `body` (links as `[link: …]`, loaded
resources as `[resource: …]`), `attachments` as `name (size bytes)`, and
`replyTo` and `importance` when set. Anything that differs is refused. Graph
has no `If-Match` on `/send`, so the window between this check and the send
is one call wide.

`mail_forward` binds the original the same way: `subject` and
`attachments` (`name (size bytes)`, every page of them) must be the
original's. A reply or forward of a draft is refused; a draft is sent with
`mail_send_draft`.

Plain text in a reply or forward is escaped and written into the body above
the quote (never as Graph's `comment`, which Graph renders as HTML). HTML
bodies are sanitised before sending. Images are kept only if they come
from the newest received or sent mail in the conversation, or are inline
attachments (`cid:`). Remote images (tracking pixels) are removed. The
signature setting is described next.

---

## Teams as the signed-in person

A person who connects their own Microsoft account (the sign-in assistant's
**Connect**, not this organisation form) can let their agent read their Teams
chats and channels and, after their approval, write there **as them**. Six
tools of this capa do that:

| Tool | What it does |
|------|--------------|
| `teams_my_chats` | Lists the person's chats with their members (name, address, whether external). |
| `teams_read_my_chat` | Reads one of those chats. |
| `teams_my_teams` | Lists the teams the person is a member of. |
| `teams_read_channel_as_me` | Reads a channel of one of those teams. |
| `teams_send_chat_as_me` | Sends a chat message as the person (outward, needs approval). |
| `teams_post_channel_as_me` | Posts or replies in a channel as the person (outward, needs approval). |

**Switched on per person, at connect.** The connect dialog has a **Teams as
me** checkbox, off by default. Ticked, the connect asks for five delegated
permissions on top of the usual ones:

| Delegated permission | Needed for | Admin consent |
|---|---|---|
| `Chat.ReadWrite` | reading the person's chats and sending to them | no |
| `ChannelMessage.Send` | posting in channels | no |
| `ChannelMessage.Read.All` | reading channel messages | **yes** |
| `Team.ReadBasic.All` | listing the person's teams | no |
| `Channel.ReadBasic.All` | reading a channel's name, to check the target | no |

`ChannelMessage.Read.All` always needs an administrator's consent: before the
first person ticks the box, an administrator grants it (Entra admin center →
Enterprise applications → the app → **Permissions** → **Grant admin
consent**), or adds it to the app registration's delegated permissions and
consents there. Until then, a connect with the box ticked fails at Microsoft;
a connect without it is unaffected and asks for exactly the permissions it
asked for before.

- **Only a person's own sign-in.** The box is not offered for an organisation
  connection (an administrator signing in for everybody), oc8 refuses the
  option there, and the tools refuse to act on anything but one person's own
  sign-in. They also refuse, before calling Graph, when any of the five
  permissions is missing, and say how to fix it.
- **Only the person's own tasks write as them.** Core tells the bridge
  whether the run acts for the member who owns the sign-in. A binding its
  owner confirmed may serve other members' runs, or runs that act for
  nobody; there the read tools still work, but `teams_send_chat_as_me` and
  `teams_post_channel_as_me` refuse before calling Graph. A schedule or
  trigger the owner set to act for them counts as the owner's own task, so
  its writes work after approval; keep a Teams-bot trigger from acting for
  its creator.
- **Existing connections reconnect.** Someone who connected before this
  release keeps their mail, calendar and files as they are; for the Teams
  tools they connect again with the box ticked. Once a sign-in holds the
  option, the dialog starts with the box ticked on every later reconnect.
- **Who a chat message reaches is on the approval card.**
  `teams_send_chat_as_me` takes `chatMembers`: the email address of every
  other member of the chat, which the bridge compares with the chat's real
  members before sending (a topic or a display name never counts). Guests and
  people from other organisations must also be listed in `externalMembers`.
  A chat with more than 25 other members, or with a member who has no email
  address (for example a federated user from another organisation), is
  refused: post in the channel instead, or pick a smaller chat. Core keeps it
  to one message per set of people in each task.
- **One channel post per task.** `teams_post_channel_as_me` takes the team
  and channel by name as well as by id, and the bridge checks both against
  Graph; a reply is checked against the post it answers. In a **shared
  channel**, members from other organisations are not called out: the card
  shows the team and the channel, not who reads it.
- Text is sent escaped, so markup and `<at>` mentions arrive as plain text.

The **Write in Teams as the person** skill tells the agent when to write as the
person and when to leave it to a Teams bot. For a bot that answers in teams
on its own, see [Microsoft Teams](user/integrations/teams.md).

---

## Teams chats in the company overview

A person can have
[their own Teams chats](user/company-overview.md#teams-chats) listed in oc8, to
themselves and Oscar alone. The connect dialog has a **Teams chats** checkbox for
it, off by default. Ticked, the connect asks for one **delegated** permission on top
of the usual ones:

| Delegated permission | Needed for | Admin consent |
|---|---|---|
| `Chat.ReadBasic` | listing the person's chats, with members, topic and the time of the last message | no |

- **It cannot open a conversation.** Microsoft sends the last message along with the
  list. oc8 drops its text while reading the answer and never stores it.
- **Add it to the app registration** people sign in with: **API permissions** →
  **Add a permission** → **Microsoft Graph** → **Delegated permissions** →
  `Chat.ReadBasic`.
- **Your organisation may ask for an administrator all the same.** Microsoft does
  not require one for this permission, but many organisations do not let people
  consent by themselves. A connect with the box ticked then fails until an
  administrator consents (Entra admin center → Enterprise applications → the app →
  **Permissions** → **Grant admin consent**).
- **Without the box nothing changes.** A plain connect asks for exactly what it
  asked for before, and a failed one leaves the present sign-in as it is.
- **Existing connections reconnect** with the box ticked. A sign-in that holds
  `Chat.Read` or `Chat.ReadWrite`, such as one with **Teams as me**, opens the list
  too.
- Consent by an administrator reads nobody's chats. Each person still signs in and
  decides for themselves.

---

## The mail signature

**Mail signature** on the form is added once at the end of every new mail,
reply, reply-all and forward the agent writes (`mail_send`, `mail_reply`,
`mail_reply_all`, `mail_forward`, `mail_create_draft`, `mail_update_draft`).
It is never added twice: a body that already ends with it is left alone (a
signature with no text, an image only, is always added).

- Plain text or simple HTML. HTML is cut down to the same allow-list as an HTML
  mail body (no scripts, styles or event handlers); its own images may stay,
  so a logo can be linked. On a plain-text mail an HTML signature is added as
  its text.
- The field is one line: in plain text write `\n` for a line break, e.g.
  `Best regards\nAnna Example\nContoso GmbH`. In an HTML signature write
  `<br>` (HTML ignores line breaks): `<p>Best regards<br><b>Anna Example</b></p>`.
  A signature counts as HTML only when it uses one of the allowed tags.
- It is one signature per connection, kept as the bridge's `MAIL_SIGNATURE`
  environment variable. Leave the field empty for none.

HTML mail bodies (`html: true`) keep only simple formatting: paragraphs, line
breaks, bold/italic/underline, lists, tables, headings, quotes, links to
`http`, `https` and `mailto`, and images from an inline attachment (`cid:`)
or already shown by the quoted original. Anything else, remote images (a
tracking pixel) included, is removed before the mail is sent.

A reply (`mail_reply`, which goes to a mail's Reply-To when it has one),
a reply-all (`mail_reply_all`) and sending a stored draft (`mail_send_draft`)
take `recipients`, every address the mail goes to. The call is refused, and
nothing sent, unless it matches whom the mail would really reach, so an
approval card always shows everyone a mail goes to. `mail_send_draft` also
takes the draft's `subject`, `body` (its text as `mail_get` shows a draft:
every address it links to as `[link: url]` — href, action, formaction, cite,
longdesc — and every one it loads as `[resource: url]` — src, each srcset
entry, background, poster, data, a `<link>`, CSS `url(...)` and `@import` —
written where the element starts; text in `<head>` and inside Outlook's
conditional comments shows too, a `<meta http-equiv="refresh">` target shows as
`[link: …]`, an iframe's `srcdoc` as `[resource: …]`, and CSS with escapes,
`image()` or `image-set()` whole as `[style: …]`), its `attachments` as
`name (size bytes)`
(also listed by `mail_get` for a draft), and its `replyTo` and `importance`
when set; it is refused when the stored draft says anything else. An HTML draft keeps only the
images of the mail it quotes: the newest sent or received mail of its
conversation (Graph names no replied-to message on a draft).

---

## The "On new email" trigger

An agent fixed to this connection for its tools can be started by new mail:
in the agent's trigger editor, the **On new email** tab watches one mailbox
folder and starts a run for each new mail, with the mail handed over as data.
oc8 checks every minute (`OC8_EVENT_POLL_SECONDS`) with the same app
registration as the tools, so no extra setup is needed beyond the
`Mail.Read` (or `Mail.ReadWrite`) application permission.

- **Mailbox** defaults to the default mailbox above; **Folder** to `inbox`
  (a well-known name or a folder ID).
- **Reach.** An app-only `Mail.Read` permission covers every mailbox in the
  tenant, so a trigger can watch any of them, just as the tools can name any
  `userId`. To narrow that, an Exchange admin can scope the app registration
  to a mail-enabled group with an **Application Access Policy**
  (`New-ApplicationAccessPolicy`) or **RBAC for Applications**; Graph then
  refuses every mailbox outside the group, for the tools and the trigger
  alike.
- **A signed-in account** (instead of an app registration) always watches
  its own mailbox; the Mailbox setting is ignored for it.
- If the connection is removed or replaced, the trigger switches itself off;
  switch it on again once the agent has its new connection.

---

## Checking it really works

The form's own submission proves the credential and the consent. To satisfy
yourself the rest works, the four calls below cover every shape this capa
uses. Run them in Graph Explorer, or against a token minted from your app
registration:

| Check | Call | Proves |
|---|---|---|
| Consent | `GET /v1.0/organization` | `Organization.Read.All` is consented — the same call oc8's setup makes |
| Mail | `GET /v1.0/users/{your-default-mailbox}/messages?$top=1` | mail permissions, and that the mailbox address is right |
| Files | `GET /v1.0/sites/{site-id}/drive/root/children` | the site ID is real and readable |
| Download | `GET /v1.0/drives/{drive-id}/items/{item-id}/content` | file downloads work — note this answers `302` and redirects, which is normal |

---

## When something is wrong

| Symptom | Almost always |
|---|---|
| *"Microsoft Graph rejected the credentials (HTTP 403) — check the app registration's Graph permissions and admin consent"* | Step 4 was not done, or was done before a permission was added in step 3. Re-open API permissions and confirm every row reads *Granted*. |
| Setup fails with a 403 although every listed permission says *Granted* | `Organization.Read.All` is missing. See step 3. |
| Every call is refused although consent looks complete | Step 3 used **Delegated** permissions instead of **Application** permissions. Delete them, add the Application ones, consent again. |
| It worked for a year and then stopped | The client secret expired. Step 2, then paste the new value into the same form. |
| Setup succeeds but agents have no Microsoft 365 tools at all | No **Department** was chosen, or the agent is in a different one. |
| *"no userId given and no default_user configured for this connection"* | Set a **Default mailbox**, or have the agent name one per call. |
| A document is in the knowledge base but nobody finds it | The source follows SharePoint permissions and the document is shared with no one oc8 can name. The data source card lists why (classic site group, site user without a directory id, permissions unreadable, no permissions delivered). See [Source permissions](user/ui/knowledge-source-access.md#documents-nobody-can-see). |
| Every document shared through a site group is hidden | The app signs in with a client secret, or the **SharePoint** `Sites.Read.All` permission is missing or not consented. See [Knowledge that follows SharePoint permissions](#knowledge-that-follows-sharepoint-permissions). |
| A `.docx` or `.xlsx` in SharePoint never appears in the knowledge base | It is corrupt, password-protected, or over 5 MB. Such files are skipped and logged; the rest of the sync continues. |
| The agent cannot send a Teams message and no permission seems to help | It never can. Microsoft Graph has no Application permission for posting a Teams channel or chat message, so oc8 ships no such tool. See step 3. |
| *"Microsoft Graph item not found (HTTP 404)"* on the knowledge base | A SharePoint site ID is mistyped. Site IDs are only checked for reachability at setup, not one by one. |
