# Company overview

The company overview is a map of the records in your connected systems: which
customers, orders, invoices or tickets there are, how they belong together, what
happened to them, and what your agents did with them. In German it is called
*Firmenübersicht*.

It is a map, not a copy. The systems stay the place where your data is, and oc8
never writes to a system for the overview.

**Odoo** is the only system that can be taken in. Capas you build yourself
cannot. Beside it, everybody can have
[their own appointments, mails and Teams chats](#your-own-appointments-and-mails)
shown, to themselves alone. And [Who's who](#whos-who) lists who works at your
company.

| You want to | Read |
|-------------|------|
| Find a customer, order or ticket | [Find something](#find-something) |
| Know why a colleague sees more | [Who sees what](#who-sees-what) |
| Leave a note for others | [Notes](#notes) |
| Have Oscar or an agent work with an entry | [Ask Oscar](#ask-oscar-about-an-entry), [Commission an agent](#commission-an-agent) |
| Be told when something happens at an entry, or have an agent start then | [Watch something](#watch-something) |
| See your own appointments, mails and Teams chats here | [Your own appointments and mails](#your-own-appointments-and-mails) |
| Tell others one sentence out of them | [Share a sentence](#share-a-sentence) |
| Know who works in which department | [Who's who](#whos-who) |
| Set it up | [Switch a system on](#switch-a-system-on), [Rights](#rights) |

## What is in it

| From Odoo | What oc8 keeps |
|-----------|----------------|
| **Companies and people** | Name, job position, city, country, VAT number, email address, website, which company they belong to |
| **Addresses** of a company or person (invoice, delivery, other) | Name and whose address it is |
| **Leads and opportunities** | Name, stage, expected closing date, customer |
| **Quotations and orders** | Number, status, dates, **total and untaxed amount**, currency, the customer's reference, customer |
| **Invoices, bills and credit notes** | Number, status, payment status, dates, **total, untaxed and open amount**, currency, reference, customer or supplier |
| **Helpdesk tickets** | Subject, number, stage, priority, closing date, customer |
| **Projects** | Name, start and end date, customer |
| **Tasks** | Name, stage, status, due date, priority, project, parent task, customer |

For each record oc8 also keeps its Odoo id, when it was created and changed, and
whether it is archived.

**The totals of orders and invoices are kept.** You see them only if the area of
the record (Sales or Accounting) is released to your department, or your own
Odoo login shows you these fields.

**Left out:** employees and the contacts of your own users, tasks without a
project, and every other kind of accounting entry, such as salaries and bank
statements. A person who belongs to no company is taken in only when another
record names them.

**Never read for the overview:** notes, descriptions, messages, attachments,
the lines of orders and invoices (and so the price of a single item), phone
numbers, street addresses and bank details.

It also keeps **what happened**: a record was created, moved to another status,
confirmed, paid or cancelled. From work in oc8 it keeps that an agent created
or changed a record, that somebody approved or rejected such a step (with the
reason they typed), that work was handed on, and that a task was finished or
failed. Nothing is kept from private chats with Oscar, temporary chats, personal
agents or test runs.

With the update to 0.87.0, the changes agents made in the **90 days before** are
added once. Changes for which oc8 had not stored which connection they went
through are left out: nobody can tell which system they were made in.

What happened is kept for **24 months**. A record stays as long as it is in Odoo
and Odoo stays switched on.

## Find something

Open **Company overview** in the sidebar. It is there as soon as there is
something you may see.

- **Without a search** you get a list of one kind, such as companies or orders,
  the last changed first. Choose the kind above the list.
- **Search** by name, email address, VAT number or web address, with at least two
  characters. Orders and invoices are found by their number.
- **Only open** leaves out what is finished. Companies, people and products are
  neither open nor closed, so the button is not there for them.
- **⌘K** or **Ctrl+K** searches from every page and shows the first five.

## The page of an entry

Click an entry to open its page. A section without content is left out.

| Section | What it shows |
|---------|---------------|
| **Top** | Name, kind, status and the link into the system |
| **What is open** | Open orders, invoices, tickets and so on, and steps of agents that wait for approval |
| **Details** | What the system says, such as the city or the amount |
| **People, Orders, Invoices, …** | What belongs to it, each with a page of its own |
| **Ask the system live** | See [Look things up live](#look-things-up-live) |
| **Notes** | See [Notes](#notes) |
| **History** | What happened, and who or which agent did it |

A waiting step names the agent, the system and whether it wants to read or
change something. What exactly it is about stands in the approval, one click
away. You see such steps only if you may see the approval itself.

**Refresh** at the top reads the page anew.

### What "there may be more" means

oc8 never claims that a list is complete when it cannot know. And it never says
that something hidden exists.

| The page says | It means |
|---------------|----------|
| **"There may be more …"** | You are looking at a part. Search for the name, or look in the system itself |
| **"No answer from … Something may be missing here."** | That system did not answer in time. Try again |
| **"This comes from your own login. There may be more than is shown."** | Your own login decided what you see. This is always said then, also if nothing is missing |
| **"I can't find anything about this that you may see."** | It does not exist, or you may not see it. oc8 does not say which |

So **"not in the list" does not mean "does not exist"**.

## Notes

On the page of an entry you can write down what others should know, for example
what was agreed on the phone.

- **Whoever may see the entry can read your note.** Colleagues, and agents that
  work for them. If the entry is joined from several records, the line under the
  field says at which record the note is kept: who may not see that record does
  not see the note.
- An agent that answers people from outside gets no notes. But an agent that works
  for a colleague may use a note in what it writes to a customer. If you do not want
  that, let a person [approve](governance-and-approvals.md) what it sends.
- A note has up to 1,000 characters. Notes that contain a password or a key are
  refused. One person can write ten a minute.
- The page shows the 20 newest.
- A text you have not saved is still there when you come back to the entry. It is
  gone when you reload the page or sign out.
- Notes stay in oc8. They are never written to the connected system.

**Agents write notes too.** Such a note has the mark **Agent**. Take it as the
agent's word, not as a fact from the system. You see it only if you may also see
everything the agent had read before it wrote. If it had read with somebody's own
login, only that person sees the note. A run can write ten notes at most.

**Nothing from a private conversation becomes a note.** Oscar, personal agents
and temporary chats write none, and neither does an agent that works on
something handed on from there. The same holds for an agent that read a reason one
of them gave for a decision, and in a chat that existed before the update to
0.88.0. Two ways remain: a schedule you set up with Oscar may lead to notes, as you
confirm its text yourself, and an agent may note what it remembered earlier.

**Deleting.** You can delete your own notes. An agent's note can be deleted by
whoever sees it and may [correct the overview](#the-same-thing-or-not), and by the
person the agent worked for. A deleted note is gone for everybody.

A note can also be [a sentence somebody shared](#share-a-sentence) out of their own
appointments, mails or chats. The line under it says so.

## Your own appointments and mails

If your own mailbox is connected, oc8 shows your appointments and mails next to
the customers they have to do with. Your Teams chats can be there too, if you
[add them](#teams-chats). **Only you see them.** Not your colleagues,
not your manager, not an administrator, and no agent except Oscar when he answers
you.

| Where | What you find |
|-------|---------------|
| **Company overview** | Today, the next 7 days, your latest mails and your latest chats |
| **The page of a company or person** | **Only you see this**: what is coming up with them, and mails, chats and past appointments |

An entry belongs to a company or person when somebody who took part has the
address, or the company's domain, that stands in the connected system, and you may
see it there. Domains of public mail providers do not count.

### What oc8 stores

| | Stored | Never stored |
|--|--------|--------------|
| **Appointments** | Title, time, place, who takes part, whether it was cancelled, the link | The description, attachments |
| **Mails** | Subject, sender, recipients, time, the link if there is one | The text, a preview, attachments |
| **Teams chats** | Topic, with whom, time of the last message, the link | What was written, not even the last message |

- Mails of the last **90 days** from the inbox and the sent folder, and
  appointments from 90 days ago to **180 days** ahead, from your main calendar.
  What is older is deleted.
- Teams chats in which somebody wrote in the last **90 days**.
- oc8 only reads. Nothing changes in your mailbox, and no mail is marked as read.
- It looks for new mails and appointments about every ten minutes. Each night
  everything is read again. Teams chats are read [less often](#teams-chats).
- Titles and subjects are in oc8's database as readable text, like other content.
  Whoever runs the server can read the database.
- They are **not in a backup**. After a restore they are read again once your
  account is connected and switched on.

### Switch it on and off

It works with **Outlook** (Microsoft 365: calendar and mails), with **Teams**
(your chats) and with mailboxes over **IMAP** (mails only). Gmail, POP3, JMAP and
CalDAV are not included yet.

- An account you connect as **your own** from now on is read by itself.
- For one you connected earlier, open **Connections** and choose **Switch on**
  under **Your calendar, mails and chats**.
- **Switch off** deletes what oc8 stored of it. The account stays connected. Off
  stays off, also when you sign in to it again.
- **Disconnecting** the account, or leaving the organisation, deletes everything
  too.
- What Oscar noted in his memory stays until you delete it: in Oscar, under
  **Notes**.

| It says | It means |
|---------|----------|
| **Being read** | The first reading is under way. More will appear |
| **There is no answer right now** | The provider does not answer. oc8 tries again by itself |
| **Paused**, with **Connect again** | The provider refuses the login. Sign in again |
| **This account has no mailbox** | Your account has no mailbox at Microsoft |
| **Sign in again to add your chats** | Your sign-in does not allow it yet. See [Teams chats](#teams-chats) |
| **This account has no Teams chats** | Your account has no Teams |

If an account gets no further for 24 hours, oc8 pauses it and tells you once.

### Teams chats

oc8 reads your chats only if you allow it when you sign in to Microsoft:

1. Under **Connections**, **Your calendar, mails and chats**, choose **Sign in
   again** at your Teams chats. The dialog opens with **Teams chats** ticked. When
   you connect an account for the first time, tick it yourself.
2. Sign in. Your chats are then read by themselves.

Signing in with **Teams as me** ticked allows it too: your chats are then read by
themselves, also without the tick at **Teams chats**. If your sign-in already allowed
it before oc8 could list chats, there is **Switch on** instead.

**If Microsoft refuses,** your company does not let people allow this by
themselves. Ask your Microsoft administrator to
[approve it](../MICROSOFT365.md#teams-chats-in-the-company-overview), or sign in
without the tick. Your mails and appointments go on as before.

- **When they are read:** once a night, when you open your chats in the company
  overview (tab **My day** if there are two tabs), and when you choose **Refresh**
  there, but not again within 15 minutes. Microsoft does not allow oc8 to ask all
  the time. **As of** says from when the list is.
- **Which ones:** chats with one person and group chats. Not the chats of meetings,
  not those you have hidden, and no channels.
- A chat without a topic shows with whom it is.
- If you sign in again without the tick, and nothing else in the sign-in allows it,
  oc8 deletes the chats it stored.

### Oscar and your appointments and mails

Ask him: "When did I last write with Solar21?" or "What is on tomorrow?" He
searches subjects, people and times, of your Teams chats too. He does not know the
text. Of chats he says from when the list is.

- He looks only **when you ask**, not in a follow-up of his own.
- "I can't find anything" does not mean there is nothing.
- If he hands work to an agent, it can contain what you told him to use. The
  agent cannot store any of it for later, and what it writes is hidden from
  colleagues.
- **Approvals:** whoever has to decide on such a step does not see your words. The
  card says that a part is meant for another person alone. A yes is then given on
  the page, after a second question.
- **Questions** of an agent that rest on it go to you alone. Until you answer, the
  work waits.
- After Oscar has noted something in such a chat, later work he hands on can be
  hidden from colleagues as a precaution, even if it is harmless.

An administrator can see in the [audit log](ui/audit.md) that Oscar searched for
you, but not for what, and not what he found.

### Share a sentence

Others may need to know what stands in your mail, but not the mail. Choose **Share**
beside an appointment, a mail or a chat, and write **one text of your own** for them,
up to 1,000 characters. It becomes a [note](#notes) at an entry of the company
overview. The one the mail belongs to is offered, and you can choose another. The
button is there only if the overview has something you may see.

- **Others see only what you write.** Beside it stand your name, the time, and "from a
  mail of their own", "from an appointment of their own" or "from a chat of their
  own". Not which one, and nothing of it. Oscar cannot share for you.
- **Whoever may see the entry can read it.** So can agents, also those on a schedule,
  and they may use it in their work, even in what they write to people outside.
- A text with a password, a key or an access code is refused.

**What you have shared**, under **My day**, lists your sentences, the newest first.
**Take back** deletes one for everybody, also when you no longer see the entry. **It
does not reach** what was read or made of it before, an agent that is working right
now, and older backups.

**It stays** when you disconnect your account. When you leave the organisation it
stays too, without your name. Then whoever sees it and may
[correct the overview](#the-same-thing-or-not) can delete it. If it should not stay,
take it back before you go.

### Limits

- A single appointment or mail that oc8 cannot read is left out.
- Of very many Teams chats, only about the 2,400 newest are read. Of a chat, 250
  people are kept at most.
- When a series of appointments is changed several times in a short while, an old
  day can stay for up to about 75 minutes.
- Of a mail folder, the newest 500,000 mails are read at most.
- If a company's domain belongs to more than 5,000 records, a match can be missing.
- Only the first eight words of a search count.

## Who's who

**Who's who** in the sidebar (German: *Wer ist wer*) lists the people of your
company with **name, department and job title**, and nothing else: no email
address and no phone number. It is there once an administrator has switched it on,
for everybody who may see the company overview.

Search by any part of these three. Oscar and the agents can look there for you too:
"Who is in purchasing?"

### Who is listed

| | Listed |
|--|--------|
| **Nobody was read from Microsoft yet** | Everybody in oc8, by name only, and whom an administrator typed |
| **People were read from Microsoft** | These people, and whom an administrator typed. Who uses oc8 but is missing at Microsoft has to be typed |

- From Microsoft come accounts that are switched on and belong to your
  organisation. No guests. They are read once a day.
- An account whose name is an email address, or has one in it, is not shown.
- If somebody was typed and also comes from Microsoft, they show once if oc8 knows
  that both are the same member of oc8. Otherwise they show twice: delete the typed
  entry. oc8 never joins people by name.
- A Microsoft account that several members have connected, such as a reception's, is
  listed by itself. So are the accounts of somebody who has connected more than one.

### For administrators

Open **Who's who**, tab **Manage**. It is off until you **switch it on**.

- **Microsoft:** the organisation's Microsoft 365 connection reads the people. It
  needs the application permission `User.Read.All`
  ([Microsoft 365](../MICROSOFT365.md#whos-who-the-people-of-your-company)).
  **Read now** does not wait for the next day. If fewer than half of the
  people are left, oc8 changes nothing and asks you first.
- **Add somebody** types an entry. **In oc8** says which member it is; others are
  not told. Email addresses are refused.
- You can change and delete typed entries. Those from Microsoft can only be hidden.
- If you delete the entry of a hidden person, their name is not kept. They stay
  hidden as far as oc8 knows them by their Microsoft ID or their oc8 account.
- **Switch off** deletes what was read from Microsoft. Typed entries, and who is
  hidden, stay.
- If the Microsoft 365 capa is switched off, the list stays as it was read last.
  Whoever leaves the company meanwhile stays in it.
- When the list changes over from the members of oc8 to the people from Microsoft, or
  back, and somebody is hidden, whoever may manage members gets a notice to check it.
  It names nobody.

**To hide somebody,** for people and agents alike:

1. Search for their name under **Entries** and choose **Hide** at each entry that is
   theirs, the one from Microsoft and the typed one. Hiding one hides the others only
   if oc8 knows that they are the same person, and it never goes by the name.
2. If they are a member of oc8, make sure that a typed entry says so: add or change
   one, choose who it is **In oc8**, and hide it.

Only an administrator hides somebody or shows them again. When a person signs in or
the list is read anew, whoever is visible stays visible. The one exception: an account
that is new in the list starts hidden if a hidden member has connected it, also a
shared one.

**Somebody hidden can still show again:**

- when they first appear in a reading from Microsoft and oc8 does not know yet that it
  is them
- when they get a new Microsoft account
- when they are removed from oc8 and come back
- if you left out step 2: as a member, once the list shows the members of oc8 again.
  That is so after Who's who was switched off, after the Microsoft connection was
  removed, and after a restored backup until the next reading. It does not help that
  they have signed in to Microsoft since.

So after the first reading from Microsoft, and after each of these, look at the list
and at who is hidden: above the entries, choose **Hidden**. **Show again** brings
somebody back.

The [audit log](ui/audit.md) notes that an entry was added, changed, hidden or
deleted, not what it says. A backup contains the typed entries and who is hidden,
not the people from Microsoft: they are read again.

### What agents get of it

- Oscar and the agents look there only in a chat with a member, and in work handed
  on from it. Not in a follow-up of their own, not on a schedule or a trigger, and
  never for people from outside.
- They get the same three things as you, of at most 20 people at a time.
- What an agent was told stays in that chat or run and in what it noted, also if
  somebody is hidden afterwards.
- Notes and files of such work, and of work handed on from it, are not used for people
  from outside, nor where oc8 cannot tell who is asking. For members, and in work on a
  schedule, agents can use them.
- An agent that may send without an approval can also name a colleague in a mail to a
  customer. If you do not want that, let a person
  [approve](governance-and-approvals.md) what it sends.

## The same thing, or not

With more than one Odoo system, oc8 recognises the same company or person. It
joins them by itself only when this is safe, for example the same VAT number on
exactly one company in each. When in doubt, such as the same website domain, it
only suggests.

**Administrators, department managers and heads of departments** can answer
"same" or "different", and take an answer back. You must see both records.

- **Is this the same?** lists what oc8 suggests. Answer **Yes, the same** or
  **No**.
- **Not the same**, next to a record under **Details**, separates two that were
  joined.
- **Belongs together with…** at the bottom joins two that oc8 did not recognise.
- **Corrected by hand** lists the answers. **Take back** lets oc8 decide by itself
  again.

**An answer holds for everybody in the organisation**, and for agents. It changes
only what oc8 shows as one. Nothing changes in the connected systems, and nobody
sees a record they could not see before.

## Look things up live

What the page shows is usually a few minutes old. For a company or person, three
questions can be asked directly to Odoo, under **Ask the system live**: **Open
invoices**, **Open tickets**, and **Quotes and orders**. They are fixed questions
that only read.

- A question is offered only if you could make that call right now without
  anybody approving it. For a person, one of their departments must have Odoo
  switched on. A department that limits the number of calls gets none.
- It uses your own login if you have one, otherwise the one a normal call would
  use.
- The answer is a table with the time it was asked, and a link into Odoo for each
  row. It is not stored. The [audit log](ui/audit.md) notes who asked which
  question and with whose login, not about whom and not the result.
- Each person can ask 20 questions a minute. What an agent asks for you counts
  too.

With your own login, at most **three** questions to the overview can be open at
the same time, live or not. One more is refused with "too many" (429); ask again
in a moment.

## Ask Oscar about an entry

**Ask Oscar about it** opens a new chat with the entry pinned to it. Nothing is
sent until you write. With each message Oscar looks the entry up again, with
**your** rights at that moment.

You can also just ask: "What is open with Solar21?" Oscar searches the overview
himself. He asks a live question only if you allowed him to use that system in
this chat.

If the pinned entry is gone or you may not see it any more, the chat says that it
is **not available to you**, and you can remove it.

## Commission an agent

**Commission an agent** on the page of an entry starts an agent with that entry.

1. Choose the agent. You see those you may start.
2. Write what is to be done, and choose **Start**.
3. **To the run** leads to its work.

The agent gets a short summary of the entry: details, the newest notes, what is
open and what happened last. It is looked up when the work begins, and contains
only what **both you and the agent** may see. If that is nothing, the agent works
without it, and the run says so. The agent's rules and approvals apply as always.

The button is there for people who may start agents.

## Watch something

oc8 can tell you when something happens, or start an agent then. Choose **Watch** on
the page of an entry, or **Watch this list** above a list of one kind.

1. **When …** offers what your connected systems report, such as "an invoice is paid"
   or "a new support ticket is added". At an entry this covers what happens to it and
   to what is linked to it directly.
2. If you like, add one condition: only while something is linked to it, such as an
   open order. A list can be limited to entries that are open. What closes one still
   counts.
3. **Then …** choose **tell me** or **start an agent**, and **Start watching**.

There are no conditions in your own words, and nothing tells you that something is
overdue or did *not* happen. Your own mails, appointments and chats cannot be watched.

**My watches** in the company overview lists them. Only you see them. You can have 50.
**End** removes a watch with all it has found. If you may no longer look at the
overview, you find them through your notification settings and can still end them.

In the web chat, Oscar can list your watches and prepare a new one or the end of one:
he shows a card, and nothing starts or ends until you press the button on it. A watch
that uses your own login or starts an agent he cannot prepare: you make it on the page.
In a messenger he only tells you what you watch and what can be watched.

### When you are told

- **The notice says only that something is new**, not what and not where. It leads to
  the watch, and **What happened** shows what you may see at that moment.
- **It can take about ten minutes.** oc8 looks for changes in a system about every five
  minutes. When much is going on, or a system does not answer, it takes longer. What
  could not be checked within a day is left out.
- While a notice of a watch is unread, there is no second one for it. You get at most 20
  a day, then one more that says there is more.
- **What happened** goes back 30 days and holds the newest 200 of a watch at most.
- If an entry is gone or you may no longer see it, the watch says the same in both cases:
  "I can't find anything about this that you may see."
- When a system is switched off, or removed and read anew, what a watch has found there
  is gone. **What happened** is then empty. The watch goes on once its entry is back.

### With your own login

Some things you may see only through your own login. You are told of them only if you
tick **Also use my own login while I am away**. oc8 then looks into that system in your
name, also at night.

- This takes longer: each person has one turn in ten minutes, and in a large company it
  can be a few hours until yours.
- **No longer allow** at the watch takes it back.
- The connected system may keep a log of what oc8 asked in your name. Whoever may read
  that log sees the questions there.
- **If the system refuses your login,** the watch says so, and there is no notice about
  it. oc8 does not try it again for your watches, so that your account is not locked,
  until you test or renew it under **Connections**.

### Start an agent

Instead of telling you, a watch can start an agent with a task you write.

- **Which agents:** those you may start and whose triggers you may manage. These are your
  own personal agents, and for administrators and department managers all agents except
  other people's personal ones. You also need the right to open the overview. Not Oscar, and no agent whose model runs on a subscription that only a person
  may start.
- **You need a role given to you in oc8 itself**, under [Users](ui/users.md). Rights that
  come only from your sign-in do not count, because nobody is signed in when the agent
  starts. If you have none, an administrator can give you one there.
- **Both you and the agent must be allowed to see what happened.** Your own login does not
  count for this, not even with a tick. Your own personal agent, started this way, sees
  what you see without your own login, as far as its own rules allow. If the agent may not
  see what happened, it does not start: you get one notice, and the watch says that the
  agent finds nothing.
- **Whoever may read the agent's runs reads your task in your own words**, and sees that
  the agent was started. The run does not say who watches. Whoever may read it and see
  the entry as well can find the entry in what the agent did.
- Several changes to one entry that wait together start it once. A watch starts it **at
  most ten times an hour**. More waits its turn, for a day at the longest.
- What the agent changes does not start it again, and neither does what another agent does
  that a watch started. While such an agent works, a start can wait for up to half an hour.
  The same goes while more than 200 runs of agents wait or work in your company.
  If a person changes the same entry within about five minutes after such an agent, oc8
  can take that for the agent's doing and start nothing. With your own personal agent
  that also goes for everything that happens at the entry while the agent works on it.
- Your rights are asked again at every start. **If the agent is paused, you may no longer
  start it, or its model now runs on a subscription that only a person may start**, only
  you are told, at the watch. What happens meanwhile is not caught up.
- **If the agent is deleted, the watch ends**, and it stays ended when the agent is
  restored. Make it anew then.

## The source behind a sentence

When Oscar or an agent answers in a chat, a number such as **[1]** can stand
behind a statement, also in a table or a list it shows. Under **Sources** at the end of the answer you find the
record: its name, the system, and the link into it. This works for records from
the overview and for records an agent read directly in a system. Web pages are in
the same list.

- A source shows **where to check** a statement. It does not prove that the
  sentence repeats it correctly.
- Not every statement has one. A long list names sources only for its first ten
  records.
- In a shared chat everybody sees only the sources they may see.
- A number in code or in a formula is no source, nor one that the answer explains
  itself in a footnote with an address.
- Outside the chat the result of a run and a direct message have the link behind the
  statement instead of the number, under the name of the system, for those who may
  see the record. Where it is not certain that a "[1]" is a source, it stays.
- What an agent asks you, and what it writes into a file or into one of your systems,
  stays as it wrote it. Agents are told not to cite there; should a stray "[3]"
  appear, it means nothing.
- **People from outside get no sources**, neither a name nor a link.

## Who sees what

You see a record only if you may see it under [data rights](data-rights.md):

- **Your department has a release** for its area (Contacts, Sales, Accounting,
  Support, Projects). You then see all records of that area. The release counts
  only if the department's login leads to the same Odoo address and database as
  the overview.
- **You have your own login** to that Odoo and database. Odoo then decides what
  you additionally see.

**That is why two people can see different things** on the same page. A colleague
may see a customer's invoices because Accounting is released to their department,
while you see only the orders. Notes, history and what is open follow the same
rule.

**Being an administrator shows nothing by itself.** Administrators see what is
released to their departments or what their own login opens, like everybody else.
For something you may not see, oc8 answers as if it did not exist.

- A person without a company shows only if you also see a record that names
  them.
- Two people can see the same records grouped differently, because grouping uses
  only the records the viewer may see.
- From work in oc8 you see an entry only if you may see everything that run had
  read by then. Colleagues are named.

### What agents get

As soon as a system is switched on, Oscar and the agents can search the overview
and open entries. Nobody has to set this up. An agent can use a live question only
if it may make that call without an approval. Oscar can use one through your own login
without asking; through a login of the organisation he needs your permission in the chat.

- **An agent that works for you** gets only what both you and the agent may see,
  or what the agent itself was released to tell you. If one of its rules says that
  a person must approve a read first, that kind is closed to the agent here.
- **Oscar** sees what you see, except entries of a system your administrators have
  [blocked](ui/settings-general.md#blocked-systems). He names times in your own time zone and says
  which one it is. Your personal agent sees what you see too, as far as its own
  rules allow. Other people's personal agents give you nothing.
- **An agent that nobody asked**, for example on a schedule, sees what is released
  to its department.
- **For people from outside**, and when it is not clear who is asking, an agent
  cannot use the overview at all, whatever is released to it for them.
- **What an agent makes of notes stays in the house.** What it remembers, learns or files
  in work that was told of notes is not used for people from outside, also not
  [in the 14 days after the upgrade](data-rights.md#the-14-days-after-the-upgrade).
- When an agent reads or changes a single record, oc8 may add a short hint from
  the overview, such as "2 open invoices". It uses only areas the agent has already
  read in that work.

### What your own login may miss

Records that only your own login opens are looked up in Odoo while you ask. So
some may be missing:

- Every word must be in the name as Odoo stores it. Accents count, unless your
  Odoo ignores them.
- A VAT number typed with blanks in Odoo may not be matched.
- A search takes only the 100 most recently changed matches of each kind. Lists
  of changes and suggestions have similar limits.
- Something that happened only in oc8, such as a rejected approval, can be
  missing from the list of changes.
- If your login may not read some fields of a record, it shows with its name
  only.

Every answer to you carries the same mark that your own login decided, whether
or not anything is missing. The first question after a while takes some seconds
longer, as oc8 signs in to Odoo with your login. If Odoo does not answer within
about ten seconds, or twenty for how two things are connected, the answer says
so. This holds for "nothing found" too: there may be something that Odoo did not
show in time. What Odoo said about your rights is remembered for up to five
minutes.

## Switch a system on

Only **administrators** can do this.

1. Connect Odoo for the organisation. oc8 then offers **Add to the company
   overview**. For a system connected earlier, open **Connections**, tab
   **Organisation**, find **Company overview** and choose **Add**.
2. Check the preview. It shows about how many records of each kind would be
   read and which departments would see them now. No record is shown, and
   nothing is stored yet. It can take a minute.
3. Choose **Add to the company overview**. Best use a login that can only read.

oc8 reads the open records and those changed in the last 90 days first, then
the older ones. After that it looks for changes about every five minutes.
Records deleted in Odoo disappear after the next night, with their history.

If many records of one kind are suddenly missing (more than five, and more than
a fifth of that kind), oc8 removes nothing and asks an administrator. Choose
**Yes, remove them here too** if they were deleted on purpose, or
**Read again, remove nothing** if not.

**Pause** stops reading and keeps what is there. **Switch off** takes the
records and their history out of the overview. What people corrected and the notes
are kept, but nobody sees them until the system is switched on again and the
record is back. Notes at a record that stays away are deleted after 24 months.
The records are also removed and read anew when the connection is renamed or its
login leads to another address or database. They are removed when the login is
deleted.

A backup does not contain the map, only what people corrected (record ids and
who decided, no names or content) and **the notes with their full text**, shared
sentences included. **After a restore, switch your systems on again.** Watches are
**not** in it: everybody makes theirs again.

### Invoices in Odoo

It depends on the login:

- **Directly:** invoices are in none of the ready-made areas. In the login,
  under **Areas**, **Other**, add `account.move` with **Read**.
- **Through the add-on "MCP Server":** the add-on's settings in Odoo must allow
  invoices.

The same applies to every other kind: what the login cannot read is not in the
overview. The preview names it.

Odoo 16 and later are meant to work. In Odoo 16 a task shows as neither open nor
done, and employees' expenses appear as supplier invoices.

## Rights

| Right | What it opens | Who has it |
|-------|---------------|------------|
| `world:view` | The overview, its notes and the live questions, and Who's who | Every built-in role for people |
| `world:correct` | Answering "same" or "different" | Administrators, department managers, heads of departments |
| `world:manage` | Switching systems on and off | Administrators |
| `member:manage` | Switching Who's who on and off, and its entries | Administrators |
| `trigger:manage` with `run:start` and `world:view` | Letting a watch start an agent | Administrators and department managers for all agents except other people's personal ones, everybody for their own personal agents |

**A role you built yourself needs `world:view`.** Without it these people do not
see the menu item, and agents cannot search the overview for them either. To
correct, it needs `world:correct` as well. `world:manage` cannot be given to such
a role.

**No right shows a record.** Who sees which records is decided only by
[releases](data-rights.md#release-data) and own logins.

**Who sees this?** at the bottom of an entry's page lists the departments and
agents it is released to. It is there for people who may switch systems on or
release data, and only at entries they see themselves.

**Two databases connected through the same capa are not kept apart.** The list of
records checks which database a department's login leads to. But what an agent has
read, and the results of that work, count for the area alone: whoever has Sales in
one of the databases may also see what an agent read from Sales in the other. If two
companies must not see each other's data, do not connect both to one oc8
organisation.

## API

All paths are under `/api/v1/world`, except where the whole path is given.

| Path | For |
|------|-----|
| `GET /systems` | Which systems you can reach |
| `GET /things` | All of one kind, page by page |
| `GET /search`, `GET /things/{id}` | Find a record and see what belongs to it |
| `GET /path`, `GET /changes` | How two records are connected; what changed |
| `GET /things/{id}/queries`, `POST /things/{id}/queries/{key}` | The live questions |
| `GET /things/{id}/links`, `GET /things/{id}/history` | More of what belongs to it; older history |
| `POST /things/{id}/notes`, `DELETE /notes/{id}` | Write and delete a note |
| `GET /notes/mine` | What you have shared |
| `GET /watches`, `POST /watches` | Your watches; make one |
| `GET /watches/choices` | What can be watched at an entry or on a list |
| `GET /watches/{id}/news` | What happened at it |
| `PATCH /watches/{id}`, `DELETE /watches/{id}` | No longer use your own login; end it |
| `GET /api/v1/agents/startable` | `byWatch` says whether a watch of yours may start the agent |
| `GET /things/{id}/readers` | To whom it is released |
| `GET /own/sources`, `POST /own/sources/{id}/on` and `/off` | Your own accounts |
| `GET /own/entries` | Your own appointments, mails and chats |
| `POST /own/look` | Have your own chats read again |
| `GET /suggestions`, `POST` and `DELETE /corrections` | Same or not |
| `GET /api/v1/directory` | Who's who |
| `/api/v1/directory/settings` and `/api/v1/directory/entries` | Switch it on and off; its entries |

## Related

- [Data rights](data-rights.md)
- [Oscar](ui/oscar.md) and [Agents](ui/agents.md)
- [Departments](ui/departments.md)
- [Audit log](ui/audit.md)
