# Backup and restore

oc8's **system of record is PostgreSQL**. Redis holds queues and ephemeral
state — it is not included in standard backups and can be empty after restore.

## Summary

1. **Back up** Postgres regularly (`pg_dump`, compressed).
2. **Store** dumps encrypted off-host with checksums.
3. **Rehearse restore** into a verification database before you need it.
4. **Recover live** only with explicit authorisation — destructive to current DB.

## Full runbook

Follow the step-by-step pilot procedure:

→ **[Pilot backup and restore runbook](PILOT_BACKUP_RESTORE.md)**

It includes:

- Preconditions and encryption expectations
- Backup commands with SHA-256 checksum
- Safe restore rehearsal into `oc8_restore_verify`
- Live recovery steps and what **not** to do (`docker compose down -v`)

## Organisation export and personal content

The in-app organisation export (permission `backup:export`) is a complete,
readable copy of the tenant. It deliberately includes the content of
**personal departments**: runs, files, memory, activity and approvals of
members' personal agents, which no other administrator can open in the app.
With a passphrase it also holds every stored credential.

Three things stay out, as whoever may export is not the person they belong to:

- **Conversations with Oscar**, with their runs, tasks, files and approvals.
- **Members' own appointments, mails and Teams chats, and all work that was told of
  them.** When Oscar hands such work to another agent, that agent's run stays out
  too, with its task, questions, approvals, files, activity, handoffs and the chat
  or flow it belonged to. In doubt more stays out than needs to.
- **What members [watch](user/company-overview.md#watch-something)** in the company
  overview, with what was found, also the watches that start an agent. After a restore
  everybody makes their watches again. The runs such a watch started are in the export
  like other runs, with the task in the words of whoever made the watch.

Of the **settings of the organisation** only the
[blocked systems](user/ui/settings-general.md#blocked-systems) are in the export. A restore
adds them to those blocked now: it can block a system and never opens one, so a block you
ended since the export is back. The other settings are not in it: two-factor authentication,
approval of new agents, learning, decision rules, web search, speech, previews, directory
and mail login. A restore leaves them as they are. **After a restore on a new
installation** they have their defaults: check them, two-factor authentication and approval of new
agents first.

Other work that Oscar handed on is in the export. What stays out is **gone after a
restore into an empty system**. A database backup (`pg_dump`) holds everything.

**What was under way at the backup does not go on after a restore.** Nobody can tell what
happened since, and a request approved in between would otherwise be carried out twice. So open
requests come back as expired, and runs that waited, were queued or at work as ended, with
their flows, lists and tests. Each says that it was restored and may already have been carried
out: ask for it again if you still need it. The result of the restore counts them. An agent
whose hire was not decided gets a new request. A list that a person had paused is ended as well:
it may have been finished since, and resuming it would do every row again.
Schedules and triggers go on: a schedule whose time passed since the backup runs **once** right
after the restore, not once for each missed time. A trigger on events starts from the restore
and catches nothing up.

**What a member ended since the backup stays ended**: the link to a messenger, for instance of
a lost phone, and an own login. They are left out if the member is in the organisation today
and the link or login is not. A link somebody else has today stays with them. Whoever
disconnected an account and connected it again keeps today's login. The preview and
the result say how many, not whose. On a new installation, where nobody is there yet, they come
along. After losing data inside the same organisation, members link and connect again.

**A standing permission somebody took back since the backup stays taken back**: an "always
allow" answer, direct access in a chat, an API key that was deleted, switched off or has run
out, the sharing of a board, data areas released for a department or an agent, access to
knowledge, to components and to a login of the organisation, a sentence somebody
shared, and deciding in every department. The same rule holds: whom or what it belongs to is
there today, and the permission is not. They are counted with the others. A deleted knowledge
base comes back with who could read it, and an agent or department that was deleted
for good with its logins and its knowledge. An API key that is still there keeps its end and its
origins of today, and a webhook its address of today. A trigger acts through the account of
whoever made it only if it did so in the backup and does so today, for the same member, and
a webhook counts as carrying messages from outside if it did then or does today.

**Members who are in the organisation today sign in as they do today**: with today's address,
password and second factor, recovery codes included. A session that was ended stays ended.
Members who come back sign in as at the time of the backup, and so does everybody on a new
installation. If a member uses today the address of somebody who comes back, that person has
it again, and the member their address from the backup, with today's password. Both have to
sign in again: a sign-in from before the restore is refused from then on. The same holds for
members who are not in the backup, and what they have open gets no more news. Somebody who was
removed since the backup and comes back with it is let in again also by a sign-in from before
the removal, until it runs out (at most an hour). With an identity provider of your own (OIDC) the address
alone decides: a token it issued opens the account that has the address after the restore, and
makes a new member where nobody has it.

**Members removed since the backup are in the organisation again after a restore**, with the
role and the departments they had. The result names them: remove again whoever should not be
there. Somebody who was removed and invited again since is one of them: the same address does
not prove the same person, so they come back with the password and the second factor from the
backup, and nothing of their newer membership is kept. That holds for whoever restores, too:
if you were removed and invited again since the backup, you sign in afterwards with the
password you had then. Roles, seats in departments, triggers that were switched off and the logins chosen for
an agent also come back as they were in the backup: check them after a restore.

As an export holds so much, `backup:export` belongs to the organisation administrator role
(`org_admin`) only. It cannot be added to a custom role. Treat an export
archive like the personal content and credentials it contains: encrypt it,
limit who can read it, and delete copies you no longer need.

A [sentence somebody shared](user/company-overview.md#share-a-sentence) out of their own
mail, appointment or chat is a note and **is in the export**, in full. If it was taken
back since, a restore inside the same organisation leaves it out; on a new installation it
is back.

Of [Who's who](user/company-overview.md#whos-who) the export has the entries an
administrator typed, and who is hidden, as ids without a name. A restore replaces the
typed entries and adds to those hidden now. People read from Microsoft are not in it:
they are read again. Until then, somebody hidden can show again
([when, and what helps](user/company-overview.md#for-administrators)): check the list
after a restore.

## When to run backups

- Before inviting pilot users
- After every schema migration
- At least monthly during active pilot use
- Before major upgrades (`git pull && docker compose up -d --build`)

## After restore

Verify:

- `/health` returns OK
- Login works with your configured accounts
- Expected tenants and agents appear
- On a new installation: the organisation's settings, which the in-app export leaves out
- `GET /api/v1/audit/integrity` if HMAC audit is enabled

## Related

- [Install and maintain](user/install-and-maintain/index.md)
- [Deploy](DEPLOY.md)
