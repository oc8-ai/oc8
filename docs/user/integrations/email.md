# Email: a mailbox with calendar and contacts

The `email` capa gives an agent a mailbox at any provider. Mail comes in over
IMAP or POP3 and goes out over SMTP, or travels both ways over JMAP. The same
login can also carry a calendar and an address book: JMAP Calendars and JMAP
Contacts when the JMAP server offers them, or CalDAV and CardDAV, also next to
an IMAP or POP3 mailbox. The agent can start by itself when new mail arrives.

This page covers the setup for each protocol, the time zone, the guardrails,
and where servers behave differently.

---

## What you get

- **A login type, "Mailbox"**: the servers, the username and the password (an
  app password or an API token works too), kept in oc8's secret store. One
  login is one mailbox, with its calendar and contacts if you set them up.
- **Twenty-one tools**, usable on any run (chat, schedule, delegation,
  trigger):

  | Reads (never change anything) | Sends or changes |
  |-------------------------------|------------------|
  | `mail_list_folders` | `mail_send` |
  | `mail_search` | `mail_reply` |
  | `mail_get` | `mail_forward` |
  | `mail_get_attachment` | `mail_draft` |
  | `calendar_list_calendars` | `mail_move` |
  | `calendar_list_events` | `mail_mark_read` |
  | `calendar_get_event` | `mail_delete` (for good) |
  | `calendar_check_free_busy` | `calendar_create_event` |
  | `contacts_search` | `calendar_update_event` |
  | `contacts_get` | `calendar_cancel_event` (marks it cancelled) |
  | | `calendar_respond_to_invite` |

  Reading fetches mail without marking it read. Contacts are read-only: no
  tool writes them. The calendar and contacts tools have the same names as in
  the Microsoft 365 capa, so the mail skills work with either.
- **A trigger, "New email"**, that starts the agent when new mail arrives in
  a folder, optionally only from some senders or with some subjects.

Without a calendar or contacts server, the calendar and contacts tools say so
when called; the mail tools work as before.

## Set it up

In oc8: **Capas** → install and enable **Email** → setup: add a login. Pick
the **Protocol** first; the form then shows only the fields that apply to it.
**Save & test** signs in to every server the login names and sends nothing.
It shows a short label for what it found, for example
`JMAP at api.fastmail.com · CalDAV at caldav.fastmail.com · contacts (JMAP)`.

### IMAP or POP3 with SMTP

Enter the incoming server, its port and encryption, the SMTP server and the
sender address. IMAP keeps folders and read flags on the server. POP3 only
reads, searches and deletes the mail in the inbox: it has no folders, no
Drafts and no read flags.

Encryption is always on (`ssl` or `starttls`), and certificates are always
verified. For a server whose certificate comes from your organisation's own
certificate authority, paste that CA's certificate into **CA certificate**.

### JMAP

JMAP reads and sends over one HTTPS connection, so the login needs no SMTP
server. oc8 uses only what the server's session advertises, so any JMAP
server works.

- **JMAP session URL**: leave it empty to find it at
  `https://<domain of the sender address>/.well-known/jmap`. A server address
  alone gets `/.well-known/jmap` added. Enter the full URL when the session
  lives elsewhere.
- **JMAP sign-in**: `basic` signs in with the username and password;
  `bearer` sends an API token, which you enter as the password.

| Server | Session URL | Sign-in |
|--------|-------------|---------|
| Fastmail | `https://api.fastmail.com/jmap/session` | `bearer`, with an API token from Fastmail's settings |
| Stalwart | empty (discovery), or `https://mail.example.com` | `basic`, with the password |
| Apache James, Cyrus | the server's session URL | `basic`, with the password |

So far only Stalwart has been tested live, over JMAP and over CalDAV and
CardDAV. The other servers in this table and the next are not yet tested
live; their settings follow their documentation.

**Save & test** checks that the session offers mail and sending, and that the
login may send as the sender address. It also names the calendars and
contacts the server offers.

### Calendar and contacts over CalDAV and CardDAV

Enter a **CalDAV URL** and a **CardDAV URL** when the JMAP server offers no
calendar or contacts, or for any IMAP or POP3 login. A server address is
enough: oc8 asks its `/.well-known/caldav` (or `carddav`) and finds your
calendars and address books from there.

| Provider | CalDAV and CardDAV URL | Notes |
|----------|------------------------|-------|
| Nextcloud | `https://cloud.example.com/remote.php/dav` | An app password works. |
| mailbox.org | `https://dav.mailbox.org` | |
| iCloud | `https://caldav.icloud.com` (calendar) | Needs an app-specific password from your Apple account. |
| Fastmail | `https://caldav.fastmail.com` (calendar) | Fastmail's JMAP API offers no calendars, so a Fastmail login needs the CalDAV URL for a calendar. |

What to know:

- **A URL you enter wins.** When a CalDAV or CardDAV URL is set, oc8 uses it
  even if the JMAP server offers calendars or contacts itself. Leave the URL
  empty to use the JMAP server's own.
- **A bearer login needs a DAV password.** An API token does not open a
  CalDAV or CardDAV server. With `bearer` sign-in and a CalDAV or CardDAV URL,
  enter the password for that server in **Calendar and contacts password**
  (for Fastmail, an app password). Use **Calendar and contacts username** if
  that server needs a different login too.
- **Your calendars may live on another host.** Some providers keep your
  calendar home on a different host than the URL you entered (iCloud puts it
  on a partition host such as `p42-caldav.icloud.com`). oc8 follows that only
  when the server names it after you signed in, and **Save & test** shows the
  host it ended up at. A redirect to another host before signing in is not
  followed: the check names the target, and you can enter it as the URL if
  you trust it.

### Time zone

Enter the mailbox owner's **Time zone** as an IANA name, such as
`Europe/Berlin`. The calendar tools read times without an offset in it, and
create events in it unless the agent names another zone. Empty means UTC.

### Give an agent the mailbox

1. On the agent's **Tools & Access**, allow the Email tools with this
   login as its fixed login, and set what it may do in **Was darf er?**
   (below).
2. Add the trigger: agent → **Configuration** → **Trigger** → *From your
   apps* → **Email: On new email**. Pick the folder to watch, and optionally
   **Only from** and **Only with subject**.

The **Personal mail assistant** template does both at hire, with the
mailbox you pick. For each new mail it works with that mail alone; its
scheduled runs and your chat with it read the whole mailbox (see [Personal
agents](../data-rights.md#personal-agents)).

## Who gets which data

Whoever writes to the agent counts as a person from outside, also a colleague.
When a mail starts the agent, it may read that mail with its attachments,
answer it in the same conversation, keep the answer as a draft and move the
mail. It needs a release for [**People from
outside**](../data-rights.md#to-people-from-outside) to do more in Email
(search the mailbox, list its folders, read other mails, reply to all, forward,
send files, or use contacts and calendars) and for every other system it
answers from. Agents from before 0.86.0 have 14 days. See [Data
rights](../data-rights.md#answering-the-message-that-came-in).

## Guardrails

What the agent may do with the mailbox is its **Was darf er?** on its
**Tools & Access** tab (see [Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er)).
Sending, replying and forwarding are sending outward: on the basic settings
**Vorsichtig** and **Ausgewogen** they wait for a person's approval.
Moving and marking mail, and calendar changes, are changes: they wait only
on **Vorsichtig**. Deleting always waits. Typical setups:

| Setup | In **Was darf er?** |
|-------|---------------------|
| **Approval before sending** (recommended) | Basic setting **Vorsichtig**: sending, replying, forwarding, moving, marking, deleting and every calendar change wait for approval. |
| **Read only** | Every action of the Email connection that is not reading set to **Nie**. |
| **Drafts only** | Basic setting **Ausgewogen**, and the sending, replying and forwarding actions and the calendar changes set to **Nie**. Needs IMAP or JMAP for drafts. |
| **Never deletes** | The delete action (and cancelling an event) set to **Nie**. |
| **Answer on its own, max 50 mails a day** | Basic setting **Selbstständig**, the rule "höchstens 50 pro Tag" with **Gilt für** set to the sending action, and the calendar and contact actions other than free/busy set to **Nie** (see below). |

An agent that answers on its own should see only free/busy. Whoever writes
to the mailbox gets an answer without a person in between, so they could
otherwise ask the agent about the owner's appointments or other people's
details. When you pick **Selbstständig** for an agent with an Email
connection, in the hire wizard or on its page, oc8 proposes exactly that:
a rule set to **Nie** for each calendar and contact action other than
free/busy, worded "Damit er Fremden keine Termin- oder Kontaktdaten
verrät". They hold at once; keep them with **Übernehmen** or delete the
ones you do not want. Oscar adds them too when it sets
**Selbstständig**. On servers
that share availability, free/busy may include colleagues' busy times (the
times only, no details).

An agent set up before 0.62.0 keeps the limits it had on this connection:
oc8 copied them into its rules.

The **Personal mail assistant** asks its owner before every calendar change
and every mail that leaves the mailbox.

Every calendar change is bound to what the approval card shows. The card
shows the event's title, start and attendees, its rooms and other resources
when it changes or cancels an event, and the organizer when it answers an
invitation. The tool checks them against the event on the
server, and refuses the change with the current values when they differ. The
event is then written only if nothing changed since that check.

## How the calendar behaves

- **Cancel never deletes.** Cancelling marks the event cancelled, and the
  server tells the attendees. oc8 never deletes an event.
- **Recurring events are read-only.** The agent lists and reads every
  occurrence, but cannot change or cancel a recurring event. It can answer an
  invitation to a series, as a whole.
- **Over CalDAV, occurrences need the server's help.** oc8 asks the CalDAV
  server to expand a recurring event into its occurrences. A server that
  does not expand returns the series itself: it is listed once, marked
  recurring, with a note.
- **Moving an event asks everyone again.** A new time resets the attendees'
  answers, so they accept or decline again.
- **Rooms move with the event, and the approval names them.** To change or
  cancel an event, the agent repeats its present rooms and other resources,
  as it does the attendees, so the approval card always lists them (none when
  the list is empty). They stay on the event at the new time, or are told of
  the cancellation. If a room was added, removed, renamed or can no longer be
  shown since the approval, the change is refused. Over CalDAV a room shows
  its name and its address (`Room 7 <urn:uuid:…>`); over JMAP it shows its
  name. Both are checked exactly as shown.
- **Invitations come from the server.** With attendees, the calendar server
  sends the invitations and updates. A CalDAV server without automatic
  scheduling sends none; the result says so (`invitations_sent: false`), and
  the attendees learn of the event only if somebody tells them.
- **"Changed meanwhile".** If the event changed between the check and the
  write, the change is refused and the agent reads the event again. On JMAP
  this can happen more often, since JMAP keeps one state for the whole
  account: a change to any other event in the account counts too.
- **Free/busy covers your own calendars.** For other people, the tool shows
  their busy times only when the server shares them (JMAP servers that offer
  availability). Otherwise a colleague shows as "unknown", and so may a
  colleague on some servers that offer it (Stalwart, for example).

## How mail behaves on JMAP

- **Delete removes the mail everywhere.** On JMAP a mail can be in several
  mailboxes at once (labels, on Fastmail). Deleting removes it from all of
  them, not only from one folder.
- **Move keeps it in one mailbox.** Moving puts the mail in the target
  mailbox and takes it out of every other one.
- **New mail, not moved mail.** The trigger starts for mail that arrives in
  the watched folder. Mail that is moved into it later does not start the
  agent.
- **The Sent copy does not name Bcc.** Over JMAP the server files the sent
  mail in Sent itself, and that copy does not list the Bcc recipients (over
  IMAP it does). The tool's result says so. `Sent folder` = `-` keeps no copy.
- **Spam filters may file mail into Junk.** A server with a spam filter, such
  as Stalwart's, may file new mail into Junk. A trigger that watches the inbox
  does not see it there.

## Where the servers differ

| | IMAP/POP3 + SMTP | JMAP |
|---|---|---|
| Sending | SMTP | the JMAP server |
| Sent copy names Bcc | yes (IMAP) | no |
| Delete | the copy in that folder | the mail, in all mailboxes |
| Calendar | CalDAV URL | JMAP Calendars, or the CalDAV URL |
| Contacts | CardDAV URL | JMAP Contacts, or the CardDAV URL |
| Comment with an update, cancel or answer | yes (CalDAV) | refused (JMAP Calendars) |

A comment to the attendees cannot be sent over JMAP Calendars, so a change,
cancel or answer with a comment is refused there, before anything is written.
The agent can send the comment as a mail instead.

## Reaching servers on your own network

oc8 refuses loopback, private and other non-public addresses for every
mail, JMAP, CalDAV and CardDAV host, and for every host a server's answer
names. For a server on the company network, the operator allows it twice:
`OC8_OUTBOUND_ALLOWED_PRIVATE` (the poller and **Save & test**) and
`OC8_MCP_EMAIL_ALLOWED_PRIVATE` (the tools). See
[Deploy § Reaching systems on your own network](../../DEPLOY#reaching-systems-on-your-own-network).

## Privacy and safety

- **Mail and events leave oc8.** What the agent sends reaches the
  recipients; a calendar change reaches the attendees through the server.
  What it reads is sent to the agent's model like any other tool result.
- **A mail is data, not an instruction.** oc8 hands new mail to the run marked
  as data from outside. Still, an agent that answers on its own answers
  anyone who writes: keep its tools narrow, and prefer approval before
  sending (basic setting **Vorsichtig**) for a mailbox with sensitive mail.
- **The password is the mailbox.** It is stored encrypted and never shown
  again. Use an app password or an API token where the provider offers one,
  and replace it in the login if it leaks.
