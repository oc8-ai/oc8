# Data rights

An agent often reaches more than the person who asks it: it may work with the
company's login to Odoo, while a new colleague has no Odoo access at all. Data
rights make sure that the agent does not become a way around that.

## The rule

**Nobody learns through an agent what they may not see in the connected
system.** This holds for Oscar and for every other agent, for reading and for
changing.

When you ask an agent and it needs a connected system, it gets the data if

- you have **your own login** to that system, or
- somebody **released** the data to your department, or released this agent to
  your department.

Otherwise it gets nothing from the system and says so.

The rule covers **every connected system**, also mail accounts, messengers and
servers you added yourself. Only tools of oc8 that need no login are free. How
finely you can release depends on the system. **Every system except Odoo** can
only be released as a whole (**Everything**). **Odoo** has five areas:

| Area | What is in it |
|------|---------------|
| **Contacts** | People and companies with their addresses |
| **Sales** | Leads and opportunities, quotations and orders |
| **Accounting** | Invoices, bills, their entries, and payments |
| **Support** | Helpdesk tickets |
| **Projects** | Projects and tasks |

## With and without your own login

**With your own login** the connected system decides what you see, as if you
were working in it yourself. Agents use your login for your questions, not the
company's. You may therefore see less than a colleague who has no login but
works with a release. One exception: an agent released to your department for
**everything** in a system uses the login it was set up with.

**Without your own login** you get only what was released to your departments.

To connect a login, open **Connections** in the settings and choose **New
connection**. Your own logins are listed under **Mine**.

**Oscar** uses your own login without a department lending you the system: he reads through it,
and every change needs your yes. See [Oscar and your own
logins](ui/oscar.md#oscar-and-your-own-logins). An administrator can
[block a system](ui/settings-general.md#blocked-systems). Then nobody's own login is used for it,
neither by Oscar nor by an agent.

**If your organisation removes its own login of a system**, nobody can tell any more who may see
the messages that came in on it. They can look empty from then on, and so can what Oscar or an
agent wrote from them.

Your login is not lent without end. Work an agent hands on to another agent
uses it for 24 hours, longer only where the agent is set to use each person's
own login, and a handoff to another department never does.

## Release data

You need the right **Configure departments** for the whole organisation.
Administrators have it, and so do people who hold the department manager role
for the whole organisation. A seat in a single department is not enough.

| | Release to a department | Release an agent |
|--|--|--|
| **Who gets the data** | Everyone in the department | The departments you choose, and people from outside if you want |
| **Through what** | Oscar and every agent they may ask | Only this one agent |
| **Good for** | A team that works with this data anyway | One agent with a clear job for certain teams |

A release always opens **all** records of an area. It cannot be limited to
"their own customers"; for that, people need their own login. Every release,
and every one you take back, is written to the [Audit log](ui/audit.md).

### To a department

1. Open the department and its tab **Connections**.
2. Find **What the department may see without its own login**. Everything is
   off at first.
3. Switch on an area and confirm with **Release**. To withdraw, switch it off.

Only people with a seat in the department get the data. The switch **All
departments** on a person's page lets them see and decide everywhere, but gives
no released data: add them to the department for that. Personal departments
cannot get releases.

### An agent

1. Open the agent and its tab **Tools & Access**.
2. Under **Releases of this agent**, choose **Change releases**.
3. For each system, choose **What** and **For whom**, then **Save**. To
   withdraw, choose **Withdraw** for the system and then **Save**.

**Everything, also what belongs to no area** covers the whole system, files
included. Only with it do the chosen departments also see what this agent read
there by itself, for example on a schedule. What another agent read for it, or
what was read with somebody's own login, stays hidden.

### To people from outside

**For whom** also offers **People from outside**. **Anybody who writes to the
agent can then get all records of the released areas, other customers' too.**
oc8 cannot limit this to the writer's own records. Release only what you would
show any stranger.

### After you withdraw

- The next question gets nothing more. **An agent still in its
  [14 days](#the-14-days-after-the-upgrade) is the exception:** there,
  withdrawing changes nothing until you choose **Block**.
- What people asked for themselves stays visible to them. Colleagues who could
  see it only because of the release no longer can.

### When releases end by themselves

A release belongs to one system. It ends when you delete or rename the last
connection of that name, or when a server you added yourself gets another
address or other settings. Before you delete a connection, oc8 lists the
releases that would be lost. If several systems share one name, nothing can be
released for them: remove one and set it up again under another name.

### Check what somebody can reach

Open **Users**, choose the person and open **What … can reach**. It shows, for
each system, their own login, what is released to them and what they get
through agents, but no contents. Only people who may both manage users and
configure departments can open it, as administrators can. A department manager
has to ask one.

## The 14 days after the upgrade

Agents that existed before the upgrade keep working as before for 14 days, so
that you have time to decide. **During these days everyone who may ask such an
agent still gets everything the agent reaches**, except that people with their
own login get their own view from the first day.

**Oscar and every new agent follow the rule from the first day.** What Oscar
hands to an agent that is still in its 14 days is answered as before.

Open **Access & roles**. The list **Agents that need a decision** shows each
agent that reaches a connected system, who can ask it and when it is blocked:

- **Release on purpose**: decide who gets what. This ends the 14 days for the
  agent. Saving releases on the agent's own page does not.
- **Block**: from now on only people's own logins and releases count.

If you do nothing, the agent is blocked on the date shown. The people who can
decide are told after the upgrade, which can take up to a day, and again in the
last three days. "Blocked" does not switch the agent off: its schedules go on,
and people with their own login or a release can still use it.

**Decide first on agents that answer customers.** Without a release for
**People from outside** they can afterwards only
[answer from what they know](#agents-that-answer-people-from-outside). Until
you decide, what one customer told such an agent can also still reach another.

**What colleagues wrote stays in the house, also during these days.** An agent does not
use for people from outside what it remembers, learned or filed in work that was told of
notes in the [company overview](company-overview.md#notes), of
[Who's who](company-overview.md#whos-who) or of the reason a colleague gave for a decision.
The same holds for what it learned from a colleague's words about its answers. So an agent
may recall less for customers than for you.

The update to 0.91.0 marks older work of this kind, and in doubt more than needed. **It
cannot find everything.** Look through the memory of an agent that answers customers if a
colleague's words must not get out. Not found is:

- what an agent made of something it only remembered, or of a file it found by its name
- what followed from chats, runs or messenger messages that were deleted since
- work whose entries in the audit log are gone

## Agents that answer people from outside

When a mail, or a message in Discord, Slack, Teams or WhatsApp, starts an
agent, its writer counts as a person from outside, **also if it is a
colleague**.

### Answering the message that came in

**Without any release**, the agent may read that message and the files attached
to it, answer it in the same conversation, and react to it or mark it as read.
A mail it may also move, but not to the trash, and it may keep its answer to
the sender as a draft. **The sender can therefore have their own mail filed** into
any folder that exists, except the trash, and learn in this way whether a folder
of that name exists.
**Everything else needs a release for People from outside**, for the mailbox or
messenger too:

- searching, listing the folders of a mailbox, or reading earlier messages,
  threads or channels
- writing to anybody else, copies, reply to all, forwarding, or mentioning
  others in Teams
- sending files, cards or WhatsApp templates
- opening a file attached in a Teams channel (in a Teams group chat it needs
  none)
- contacts and calendars
- answering from a flow or through another agent, or after the agent asked a
  colleague for a decision (an answer that only waits for approval does go out)
- answering a mail that does not name one plain sender, or in Email and
  Microsoft 365 one that wants the answer at another address

Its rules and approvals hold for every answer.

### What people from outside can be told

**An agent can pass on everything it knows by itself:** its instructions, its
knowledge bases and what colleagues taught it. No release is needed for that.
Keep internal prices, personal data and passwords out of all three.

What **one** person from outside wrote is not passed on to another. For agents
from before the upgrade this starts when their 14 days end or you decide;
files are kept apart at once. Older notes whose origin is unclear are then no
longer used for people from outside.

Two things oc8 cannot check:

- **The sender of a mail can be forged.** The answer goes to the address the
  mail names.
- **In a channel everybody there reads the answer.** In Discord a reply pings
  only the person it answers.

**The team that looks after such an agent** needs the mailbox or messenger
released to its department, or the agent released to it for **everything**
there. Without that it does not see the conversations. If the agent watches
**one person's own mailbox**, a release to the department does not show them to
the team: only that person sees them.

## Personal agents

A personal agent works for its owner, with the owner's own login or with what
is released to the owner's departments. After the 14 days it gives **other
people** nothing from connected systems. It may only answer the message that
came in.

**A new mail counts as its sender asking**, also in your own mailbox. While your
mail assistant works on one, it cannot search the mailbox, list the folders or
look into your calendar: what is in them could reach the sender. It goes on
without them and leaves the rest for you. In its scheduled runs and in your chat
it reads everything as before. Tell it in its **instructions** which folder a
kind of mail belongs in, by the exact name; otherwise the mail stays where it
is.

Nobody can release a personal agent, neither its owner nor an administrator.
If others need it, set up an agent in a department for them. Owners get a
notice about what changes for their agent.

## Who counts as asking

**Automatic work** is work that nobody asked for at that moment. The agent may
then use everything it reaches. A **webhook** is a web address through which
another program starts an agent or a flow.

**Nothing limits automatic work yet.** Whoever may set schedules, webhooks or an
agent's instructions can therefore aim it at anything the agent reaches, also at
data they may not see themselves, and have it written somewhere else. Give these
rights only to people you trust with that. A later version will limit automatic
work to what the agent's department may see.

| What starts the agent | Who counts as asking |
|-----------------------|----------------------|
| A chat, a task or a flow you start | You |
| Your message to Oscar in a messenger that is linked to your account | You |
| A schedule | Nobody: automatic work |
| A change in a system, such as a new file, or new code in a repository | Nobody: automatic work |
| A mail or a message that starts an agent | A person from outside |
| An issue, a comment or a review on GitHub | A person from outside |
| A webhook | Nobody, unless you switch on **Messages from people arrive through this webhook** |
| Something another agent's work caused | Whoever that work counts for |

- **The results of automatic work are protected.** After the 14 days you see
  what a schedule read only if that data, or the agent for **everything** in
  that system, is released to your department, or if it was read with your own
  login. Releasing the agent for some areas is not enough. That holds for your
  own schedules too.
- **Set the switch on webhooks that carry messages**, such as a contact form or
  forwarded mail. While it is off, anybody who writes there can get everything
  the agent reaches. You find it at the webhook of an agent or a flow.
- **Words count.** If somebody else types an answer or a comment on an approval
  into your running task, the task goes on without your login and your data
  rights. The approved step itself still runs as you asked, and oc8 warns
  before the comment is sent. Choosing an offered answer, or approving without
  a comment, changes nothing. If somebody writes into automatic work, it
  continues with that person's rights.

## What is hidden afterwards

What an agent read stays protected after it has answered. If you may not see
the data behind something, you see **"This content isn't shared with you."**
You usually still see which agent worked, when, and whether it succeeded.

| Where | What is hidden |
|-------|----------------|
| **Chats** | Answers in shared chats that rest on data you may not see |
| **Runs** | Steps, results and files |
| **Tasks and boards** | Titles, and figures on dashboards |
| **Approvals and questions** | The text of a card. Whoever may decide sees it **while it is open** |
| **Handoffs** | What was handed over. Whoever may decide sees it while it is open, unless it holds somebody's personal data |
| **Flows and batches** | The stages and rows that read such data, also when only one attempt did |
| **Activity** | The whole line |
| **Audit log** | What was asked for, what came back, and the reason given with a decision |
| **Notifications** | The text, in the app, on your phone and in messengers |
| **Rule suggestions** | Suggestions that would give away a value |

Something read with a person's own login is shown only to that person. While an
agent is in its 14 days, only that is hidden.

**Your own chats** keep the answers you were given. The agent no longer gets
such an old answer to work with if you may not see that data any more.

**Chats with Oscar are private**, from administrators too. Whoever may stop
work can still stop Oscar, without seeing the content. These chats are not in
the [backup of the organisation](ui/settings-general.md): after a restore they
are gone.

**Administrators have no special right to content.** They can give releases,
also to a department of their own, but every release is in the audit log.

## Odoo in particular

- **An area covers the usual fields.** Purchase costs, margins, bank details
  and fields your company added are in no area.
- **Contact details** on leads and tickets need the area **Contacts** as well.
- **Changing many records at once is all or nothing.** If one of them belongs
  to an area you do not have, none is changed.
- **In no area at all:** files, products, calendar, activities, most tags, and
  the question which login the agent uses. For these you need your own login or
  an agent released for everything.
- **The Areas on an Odoo login are something else.** They say what that login
  can do at all; data rights say who may get the results. Both apply.

## Known limits

- **Two databases connected through the same capa are not kept apart** in what
  agents have read: see [Company overview, Rights](company-overview.md#rights).
- **Odoo's error messages can name another record**, also from an area you do
  not have.
- **Selection lists can contain names**, if an extension in your Odoo puts them
  there.
- **Two halves do not make a whole.** If one area is released to your
  department and another only through an agent, a question that needs both can
  be refused.
- **Old entries stay as they were.** Notifications, activity lines and audit
  entries from before the upgrade are not rewritten.
- **What Oscar hands to another agent is visible** to the people who may see
  that agent's work, also if it repeats something you told Oscar.
- **An accepted dashboard keeps its title** for the team, also if Oscar took a
  word for it from data.
- **After a connection test**, whoever set the system up may see whether a
  record exists, but not what is in it.

## When an agent says it has no access

The notice reads **"You don't have access to this."** The agent may put it in
its own words. Do this, in this order:

1. **Do you have a login to that system?** Follow **Connect now** in the
   notice, or add it under **Connections**, and ask again.
2. **No login?** Ask an administrator for a release. Name the system and what
   you need.
3. **Something is released and it still fails?** The question may need a second
   area, or something that is in no area. Ask for less, or use your own login.
4. **Did a colleague write into your task?** Start it again yourself.

If **Connect now** appears although the answer is complete, the agent only
tried an extra step. You can ignore it.

## Related

- [Company overview](company-overview.md)
- [Access & roles](ui/access-and-roles.md)
- [Departments](ui/departments.md)
- [Agents](ui/agents.md)
- [Governance and approvals](governance-and-approvals.md)
- [Audit log](ui/audit.md)
