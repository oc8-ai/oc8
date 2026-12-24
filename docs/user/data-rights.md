# Data rights

An agent often reaches more than the person who asks it: it may be set up with
the company's login to Odoo, while a new colleague has no Odoo access at all.
Data rights make sure that the agent does not become a way around that.

## The rule

**Nobody learns through an agent what they may not see in the connected
system.** This holds for Oscar and for every other agent, and for reading as
well as for changing something.

When somebody asks an agent and the agent wants to use a connected system, oc8
checks who asked. The agent goes on if one of these is true:

- The person has **their own login** to that system.
- Somebody has **released** the data to the person's department, or has
  released this agent to that department.

Otherwise the agent gets nothing from the system and says so.

The rule covers **every connected system**, also mail accounts, messengers and
servers you added yourself. How finely you can release depends on the system:

| System | What can be released |
|--------|----------------------|
| **Odoo** | Five areas, one by one: **Contacts**, **Sales**, **Accounting**, **Support**, **Projects** |
| **Every other system** | Only all of it or nothing: **Everything** |

The only exception is a tool that comes with oc8's capas and needs no login at
all. There is nothing behind it that would need protecting.

## With and without your own login

**With your own login** you see through an agent what that login may see. The
connected system decides, as if you were working in it yourself. No release is
needed. What the agent itself is allowed to do still applies.

**Without your own login** you get only what was released to one of your
departments. If nothing was, you get nothing from that system.

To connect your login, open **Connections** in the settings and choose **New
connection**. Your own logins are listed there under **Mine**.

If you have your own login, agents use it for your questions rather than the
company's. You may therefore see less than a colleague who has no login but
works with a release. There is one exception: if the agent was released to
your department for **everything** in that system, it uses the login it was set
up with.

## Release data

You need the right **Configure departments** for the whole organisation.
Administrators have it, and so do people who hold the department manager role
for the whole organisation. A seat in a single department is not enough.

There are two ways to release:

| | Release to a department | Release an agent |
|--|--|--|
| **Who gets the data** | Everyone in the department | The departments you choose, and people from outside if you want |
| **Through what** | Oscar and every agent they may ask | Only this one agent |
| **Good for** | A team that works with this data anyway | One agent with a clear job, such as answering order questions |

Every release, and every one you take back, is written to the
[Audit log](ui/audit.md). That includes releases you give yourself.

### To a department

1. Open the department and its tab **Connections**.
2. Find **What the department may see without its own login**. Everything is
   off at first.
3. Switch on an area and confirm with **Release**.

From then on everyone in the department sees **all** records of that area in
that system. You cannot limit a release to "their own customers"; for that,
people need their own login.

**To withdraw**, switch the area off again. It takes effect at once.

Personal departments cannot get releases.

### An agent

1. Open the agent and its tab **Tools & Access**.
2. Under **Releases of this agent**, choose **Change releases**.
3. For each system, choose **What** and **For whom**, then **Save**.

**What** also offers **Everything, also what belongs to no area**. It covers
the whole system, files included. Choose it with care.

**For whom** also offers **People from outside**. Anybody who writes to the
agent then gets these data.

**To withdraw**, open the same window, choose **Withdraw** for the system and
then **Save**.

### After you withdraw

The next question gets nothing more. Work that people did with the data is
hidden from them where a release was what let them see it (see
[What is hidden](#what-is-hidden-afterwards)). Answers an agent already gave
somebody in their own chat stay there.

### When releases end by themselves

A release belongs to one system. It ends when you delete or rename the last
connection of that name, or when a server you added yourself gets another
address or other settings. Before you delete a connection, oc8 lists the
releases that would be lost. If several systems share one name, nothing can be
released for them until each has its own name. An existing connection cannot be
renamed in the app: remove it and set it up again under another name.

### Check what somebody can reach

Open **Users**, choose the person and open **What … can reach**. It shows for
each system whether they have their own login, which areas are released to them
and what more they get through agents. It shows no contents. In a large
organisation it takes a few seconds.

## The 14 days after the upgrade

Agents that existed before the upgrade keep working as before for 14 days, so
that you have time to decide. **During these days everyone who may ask such an
agent still gets everything the agent reaches.**

**Oscar and every new agent follow the rule from the first day.**

Open **Access & roles**. The list **Agents that need a decision** shows each
agent that reaches a connected system, who can ask it and the date on which it
is blocked. For each one, choose:

- **Release on purpose**: decide who gets what. This ends the 14 days for the
  agent.
- **Block**: whoever asks the agent then gets only what their own login or a
  release allows. This applies at once.

If you do nothing, the agent is blocked on the date shown. The people who can
decide are told after the upgrade, which can take up to a day, and again in the
last three days. The list disappears once every agent is decided.

"Blocked" does not switch the agent off. Its schedules and other automatic
work go on, and people with their own login or a release can still use it.

**Look first at agents that answer customers**, by mail, WhatsApp or chat.
Without a release for **People from outside** they get nothing from any
connected system after the 14 days. The same holds from the first day for
every such agent you set up new. What they may always do is
[answer the message](#answering-the-message-that-came-in). Release the systems
the answers come from.

### Answering the message that came in

An agent that a mail or a message starts may, **without any release**:

- answer that message, in the same conversation and to the person who wrote it
- read that message and the files attached to it
- react to it or mark it as read, where the system offers that

This holds for Discord, Slack, Microsoft Teams, WhatsApp, Email, Microsoft 365
and Google Workspace. **Everything else needs a release for People from
outside**, for the mailbox or messenger too:

- searching the mailbox, or reading earlier messages, threads or channels
- writing to anybody else: another address or channel, a copy (Cc or Bcc),
  reply to all, forwarding, mentioning others in Teams
- sending files, cards or WhatsApp templates
- opening a file attached in a Teams channel (one attached in a Teams group
  chat needs none)
- contacts and calendars
- answering from another agent it hands the work to, from a flow, from a
  schedule, or in the work that follows a decision it asked for (an answer
  held for approval does go out once approved)
- answering a mail that does not name one plain sender, or in Email and
  Microsoft 365 one that asks for answers at another address (Reply-To)

So an agent that must look up earlier mails before it answers still needs the
mailbox released. Its rules and approvals hold for every answer as before.

## Personal agents

A personal agent works for its owner. After the 14 days it gives **other
people** nothing from connected systems, not even when it uses the owner's
login. For the owner it works in their own chats, with the owner's own login or
with what is released to one of the owner's departments.

Nobody can release a personal agent, neither its owner nor an administrator.
If others need it, set up an agent in a department for them. Owners get a
notice about what changes for their agent.

## Who counts as asking

| What starts the agent | Who counts as asking |
|-----------------------|----------------------|
| A chat, a task or a flow you start | You |
| A schedule | Nobody: automatic work, the agent may use everything it reaches |
| A change in a system, such as a new file, or new code in a repository | Nobody: automatic work |
| A mail or a message in WhatsApp, Slack, Teams or Discord | A person from outside, **also when a colleague wrote it** |
| An issue, a comment or a review on GitHub | A person from outside |
| A webhook | Nobody, unless you switch on **Messages from people arrive through this webhook** |

Three things follow from this:

- **Automatic work may read a lot, but its results are protected.** What a
  schedule read is hidden from colleagues who may not see that data.
- **Set the switch on webhooks that carry messages**, such as a contact form
  or forwarded mail. While it is off, anybody who writes there is treated like
  automatic work, and the agent can answer with everything it reaches. You
  find the switch at the webhook of an agent or a flow.
- **Words count.** If somebody else types something into your running task, an
  answer or a comment on an approval, the task goes on without your login and
  without your data rights, because it now follows their words. The approved
  step itself still runs as you asked. oc8 warns before such a comment is
  sent. Choosing one of the offered answers, or approving without a comment,
  changes nothing.

If somebody writes into automatic work, it continues with that person's rights.

## What is hidden afterwards

What an agent read stays protected after it has answered. If you may not see
the data behind something, you see **"This content isn't shared with you."**
instead of the text. You usually still see which agent worked, when, and
whether it succeeded.

| Where | What is hidden |
|-------|----------------|
| **Chats** | Answers in shared chats that rest on data you may not see |
| **Runs** | Steps, results and files |
| **Tasks and boards** | Titles, and figures on dashboards |
| **Approvals and questions** | The text of a card. Whoever may decide sees it **while it is open**, and no longer afterwards |
| **Handoffs** | What was handed over. Whoever may decide sees it while it is open |
| **Flows and batches** | The stages and rows that read such data, also when only one attempt did |
| **Activity** | The whole line |
| **Audit log** | What was asked for and what came back, and the reason given with a decision. Agent, person, time and result stay |
| **Notifications** | The text, in the app, on your phone and in messengers |
| **Rule suggestions** | Suggestions that would give away a value |

Something read with a person's own login is shown only to that person. Agents
in the 14 days hide only that; the rest follows when their 14 days are over.

**Your own chats** keep the answers you were given, also after a release was
withdrawn. The agent itself no longer gets such an old answer to work with if
you may not see that data any more.

**Chats with Oscar are private.** Nobody else can read them, administrators
included. Whoever may stop work can still stop Oscar in an emergency, without
seeing the content. These chats are also not in the [backup of the
organisation](ui/settings-general.md): after a restore they are gone.

**Administrators have no special right to content.** They can set up systems
and give releases, also to a department of their own, but every release is in
the audit log.

## Odoo in particular

- **An area covers the usual fields, not every field.** Purchase costs,
  margins, bank details and fields your company added are in no area. A
  question that needs such a field is refused.
- **Contact details** on leads and tickets (name, mail address, phone) need
  the area **Contacts** as well.
- **Changing many records at once is all or nothing.** If one of them belongs
  to an area you do not have, none is changed.
- **Files** belong to no area. To open or attach them you need your own login,
  or an agent released for everything in Odoo. The same holds for the question
  which login the agent is using.
- **Products, calendar, activities and most tags are in no area yet.** For
  these, too, you need your own login or an agent released for everything.
- **The areas on an Odoo login are something else.** If a login reaches Odoo
  directly, its **Areas** say what that login can do at all. Data rights say
  who may get the results. Both apply: opening one does not open the other.

## Known limits

- **Odoo's error messages can name another record.** When Odoo refuses a
  change, the agent gets Odoo's own explanation, and that can contain a name
  from an area you do not have.
- **Selection lists can contain names.** If an extension in your Odoo fills a
  selection list with names, an agent can see them when it looks up which
  fields exist.
- **Two halves do not make a whole.** If one area is released to your
  department and another only through an agent, a question that needs both at
  once can still be refused.
- **Old entries stay as they were.** Notifications, activity lines and audit
  entries that held a value before the upgrade are not rewritten.
- **What Oscar hands to another agent is visible** to the people who may see
  that agent's work, also if the task repeats something you told Oscar.
- **An accepted dashboard keeps its title** for the team, also if Oscar took a
  word for it from data.
- **After a connection test**, whoever set the system up may see whether a
  record exists, but not what is in it.

## When an agent says it has no access

The agent says **"You don't have access to this."** Do this, in this order:

1. **Do you have a login to that system?** Follow **Connect now** in the
   message, or add it under **Connections**, and ask again.
2. **No login?** Ask an administrator to release the area to your department,
   or the agent to your department. Tell them the system and what you need.
3. **Something is released and it still fails?** The question may need a
   second area, or something that is in no area, such as a file. Ask for less,
   or use your own login.
4. **Did a colleague write into your task?** Then it goes on without your
   login. Start it again yourself.

Sometimes **Connect now** appears although the answer is complete. Then the
agent tried one extra step, such as asking which login it uses. You can ignore
it.

**You are the administrator?** Open **What … can reach** on the person's page
under **Users**. It shows what is missing. For an agent that answers customers,
check the release for **People from outside**. It needs one for the messenger
or mailbox as well if it does more there than
[answer the message](#answering-the-message-that-came-in).

## Related

- [Access & roles](ui/access-and-roles.md)
- [Departments](ui/departments.md)
- [Agents](ui/agents.md)
- [Governance and approvals](governance-and-approvals.md)
- [Audit log](ui/audit.md)
