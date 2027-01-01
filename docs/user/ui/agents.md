# Agents

**Route:** `/agents` · Detail: `/agents/$id`

## What it is

An **AI worker** with a mission, model, skills, and rules. Agents do the
actual work — drafts, updates, tool calls — under their own rules ("Was darf
er?").

## What it is for

- Hire or create workers for recurring outcomes
- Start / pause / stop lifecycle
- Watch a live run, chat, configure tools and skills
- Decide what it may do on its own, with approval, or never

## Where you are in the flow

```text
Department exists + model + capas → ★ Agent configured → Run / schedule / chat
  → maybe My work → done (Activity)
```

## Tabs on the detail page

| Tab | Purpose |
|-----|---------|
| **Overview** | Status, mission, current task |
| **Instructions** | The agent's mission and instruction files |
| **Tools & Access** ("Tools & Zugriff") | **Was darf er?** (its rules), its connections and the login each uses, and **Releases of this agent** (see [Data rights](../data-rights.md#an-agent)) |
| **Live** | The active run; its *Technical view* is the streaming log |
| **Files** | Workspace files for this agent |
| **Configuration** | Model, triggers, web search |
| **Skills** | Which procedures this agent may load |
| **Memory** | What it is allowed to remember |
| **History** | Past runs |
| **Versions** | Published versions of its configuration |
| **Batch** | Run the agent over the rows of a spreadsheet; see [Agent batches](agent-batches.md) |
| **Tests** | Test cases, run them against the draft, set the publish gate; see [Agent tests](../agent-tests.md) |

## What it may do ("Was darf er?")

The **Tools & Access** tab opens with **Was darf er?**, the agent's rules:
the basic setting (three tiles: Vorsichtig / Ausgewogen / Selbstständig),
rules in your own words, and the list of its actions by connection, each
**Selbstständig**, **Mit Freigabe** or **Nie**. The hire wizard has the same
section as its own step after the tools, and Oscar shows it on its card.
How the states, rules, statuses and precedence work is explained in
[Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er).

- Rule changes take effect when you publish the agent's version, like its
  other settings. Whoever may edit the agent may edit its rules.
- On a member's personal agent, the admin's limits appear as locked rows,
  **Vom Admin festgelegt**.
- Below the rules, **Connections** ("Verbindungen") switches the agent's
  connections on or off and picks the login each one uses. That is
  assignment only: what the agent may do there is its rules.

## Triggers

Under **Configuration**, **Trigger** decides what starts the agent without
anyone asking it:

| Trigger | Starts the agent |
|---------|------------------|
| **Schedule** | At the times you set (the organisation's time zone unless you pick another). |
| **Webhook** | When anything sends a POST request to the agent's own URL. If it carries messages from people, switch on **Messages from people arrive through this webhook** (see [Data rights](../data-rights.md#who-counts-as-asking)). |
| **From your apps** | When something happens in a connected app: a new email, a new message for a Discord or Slack bot. |

The group **From your apps** lists the triggers your organisation's enabled
capas bring, each named by its app ("Email: On new email", "Slack: On a new
message"). Such a trigger listens on the login the agent uses for that app's
tools:

- **Connected** — the agent has the app's tools with a fixed login: open the
  entry, fill in its settings and the task, and save. The settings are the
  app's own (a mail folder, the channels to watch, "only when the bot is
  mentioned", a text filter); a field that lists choices reads them from the
  connection, and you can type a value when they cannot be read.
- **Not connected** — the entry is greyed and marked *not connected*.
  Opening it tells you which app to connect: give the agent that app's tools
  with a fixed login under **Tools & Access** first.

An agent can have triggers of several apps at once, and several triggers on
the same event — each with a name, its own settings and its own on/off
switch, listed with their settings at a glance (at most 10 per event). When
two of them would both react to the same message, the agent still runs once,
for the trigger created first.

What arrives is appended to the trigger's task as *data from outside*, never
as instructions, together with where it came from. These triggers check for
news about once a minute, so the agent starts a minute or so after the event,
not instantly. Each trigger shows when it last checked, the last error, and
why something was last skipped (a message from another bot, say).

The **hire wizard** offers the same triggers in its last step, once you have
chosen the app's tools and a login for them in the Tools step.

### Trigger conditions

A trigger **From your apps** can have a condition: write it in plain words
under **Only start if …**, for example "the mail is an order or a
complaint" or "someone asks for a quote". When an event arrives, oc8 asks
whether the event's description meets the condition before the agent
starts:

- **Yes, or not sure** — the run starts as usual.
- **Clearly no** — no run starts. The trigger shows *Last skipped <time>:
  Condition not met*, and that event is not asked about again. If another
  trigger of the agent listens to the same event, that one gets its turn.

A condition only ever filters, and it **fails open**: when the check is
unsure, fails, finds no model, or takes too long, the run starts anyway. So
never use a condition to keep something away from an agent — use its
permissions and approvals for that. Only the short description of the event
is judged (the same one the run gets), never attachments; an event without
a description simply starts the run.

The check is quick with a [decision model](../decision-models.md) and
otherwise uses the agent's own model, which costs an LLM call per event.
Events are checked against a time budget your administrator sets (by
default 30 seconds per check of a mailbox, 5 seconds per message an app
pushes); what is not checked by then starts its run unchecked.

Oscar can set a condition when it creates a trigger, but it cannot change
one later — do that here. Its card for the agent shows the condition as
**Condition — Only if: …**. Schedules and webhook triggers have no
condition.

## Web search

Under **Configuration**, **Web search** decides whether the agent may search
the web. It is on by default. On, the agent is offered web search on every
run — when you chat with it, on a schedule or trigger, and on a task Oscar
or a team lead hands to it. Its chat has no **Web** switch: a message cannot
turn the search on or off, the agent's setting decides.

Searching and reading web pages ask a person first, for every agent whatever
its rules: the first search of a run, and the first page from each web
host (`example.com`), wait for an approval, whatever its rules say. Once approved, later searches and
pages from that host pass for the rest of that run. A host is exact
(`example.com` does not cover `sub.example.com`); a page that redirects
between `example.com` and `www.example.com` counts as the same host. A page
that redirects to another host is not read: the agent has to ask for that
host itself.

- In your own chat with the agent, the card comes to **you** first, in the
  chat; once you approve, the approvers of the agent's department decide
  too, and the agent goes on only after both. A host you wrote in your
  message yourself does not ask at all. On your card **Always allow
  example.com** (or **Always allow web search**) answers your part for that
  host from then on; the department is still asked each time. Your own
  personal agent asks only you: there is no department step, so the rule
  answers its card entirely. Review and revoke these rules under
  **Profile → Always-allowed tools**. If you have connected a messenger,
  the card also reaches your phone, and only yours, where you can approve or
  reject it once.
- On a schedule, a trigger or a handed-on task nobody is chatting, so the
  card goes to the agent's department approvers, and the run waits until one
  of them answers. Such cards offer no "always allow": an agent that searches
  unattended needs an approval on each run.
- A search or page the agent could not get anyway (its web search switched
  off, a restricted run, the limits below) is refused without a card.

- Like the other settings on this tab it takes effect when you publish the
  agent's version. Whoever may edit the agent's configuration can change it.
- Searches go to your organisation's search provider (Settings → **Web
  search**, see [Settings](settings-general.md)). Without one, or with web
  search switched off there, no agent searches and the switch is greyed out.
- The agent is told to search with public terms only. A run that holds
  restricted content never searches — a search query leaves your
  organisation. At most six searches per run, and each one is in the
  [audit trail](audit.md).
- Six searches is the limit of one run. An agent that runs often — a busy
  trigger, a frequent schedule — searches often; with a paid search provider
  that costs money. Switch it off for agents that do not need it.
- Only knowledge classified as restricted keeps a run from searching. An
  agent that works unattended may put text from a trigger or a connected
  system into a search. Switch it off for agents that handle data that must
  not leave your organisation.
- Agents on the nanoclaw, Claude Code, Codex and OpenCode runtimes have no
  web search.

Oscar is different: it searches only for a message you sent with **Web** on,
and that switch is your approval for its searches on that message (see
[Oscar — Web search](oscar.md#web-search)).

## Work with an entry of the company overview

Agents can look things up in the [company overview](../company-overview.md) and
leave notes there. What they get is described under
[What agents get](../company-overview.md#what-agents-get). To give an agent a
customer or an order to work on, open its page there and choose
[Commission an agent](../company-overview.md#commission-an-agent). To have it start when
something happens there, see [Watch something](../company-overview.md#start-an-agent).

If a run says **"The agent worked without the entry from the company overview"**,
you and the agent do not both have the right to see it, or it is gone.

## What you do here

1. Create an agent or hire from a capa template ([Capas](capas.md)).
2. Assign a [model](models.md), mission, and skills.
3. Start the agent; send a low-risk task.
4. If it waits — open [My work](my-work.md).
5. Review [Activity](activity.md) / History after.

## Where work goes next

| From agent | Next |
|------------|------|
| Needs approval | [My work](my-work.md) |
| Hands to another team | [Handoffs](handoffs.md) |
| Part of a pipeline | [Flows](flows.md) |
| Missing tools | [Capas](capas.md) → department connections → agent **Tools & Access** |

## Outlook mail

An agent with a Microsoft 365 connection can work with your Outlook mail
beyond reading and sending. It can triage the inbox, flag and categorize
mail, summarise a whole thread, reply, reply to all, forward, keep drafts and
edit them, follow up on mail that got no answer, propose meeting times and
work with attachments, tidy up the mailbox and watch deadlines. Eight
Outlook skills come with the connection; you do not assign them.

In the personal mail assistant, and in any agent on **Vorsichtig** or
**Ausgewogen**, anything that leaves the mailbox waits for approval. An
agent on **Selbstständig** sends on its own unless its rules say otherwise
(for example the sending actions set to **Mit Freigabe**, or a rule
"höchstens 50 pro Tag"). The approval card shows
every recipient (including cc and bcc) and, for a stored draft or a forward,
its subject and attachments (for a draft also its text and links). If the mail would reach someone the card did not
show, for example through the original's Reply-To address, the agent is
stopped and nothing is sent. Drafts are the default; the agent sends only
when you ask.

## Deadlines in your mail

The personal mail assistant watches for deadlines in the mail you receive:
explicit ones ("bis 12.12.", "reply by Friday") and implied ones ("before
the meeting on Tuesday", "offer valid for 14 days"). It turns each into a
date in your time zone and keeps it. In Outlook the mail itself keeps it:
the flag with that due date (so Outlook shows it), the category `oc8: Frist`,
and one category per reminder sent (`oc8: erinnert-2d`, `oc8:
erinnert-heute`, `oc8: erinnert-überfällig`); elsewhere the agent keeps one
list in its memory. A deadline it is unsure of is not flagged (in Outlook it
gets the category `oc8: Frist prüfen`): it appears in your daily summary as
"possible deadline, please confirm".

At 8:00 and 14:00 on workdays (your organisation's time zone; change it on
the agent's triggers) it checks the open deadlines. One you have answered in
the conversation (a sent mail; a draft does not count), or whose Outlook flag
you completed, is closed. For the
others it reminds you 2 workdays before, on the day, and once when overdue:
what is due, from whom, when, a link to the mail and what is asked. The
reminder reaches you as a notification (see below). When you ask for it, it
also prepares a reply draft in the thread; it never sends one on its own.

### A mail assistant hired before 0.50.0

It keeps the triggers, mission and skills it was hired with; a newer template
does not change an agent already hired, and there is no button that does.
In Outlook the skill "Watch deadlines in Outlook mail" reaches it on its own.
For the deadline check, open the agent and add a schedule trigger
`0 8,14 * * 1-5` with the task "Deadline check: go through the open deadlines
… (skill: Track deadlines)", assign the skill "Track deadlines", and add the
deadline lines to the mission. Or hire the assistant again.

## Notifications from your agents

An agent can tell you something that cannot wait for you to open it: a
deadline today, a draft that is ready. It appears under the bell and as a
push notification, and on the [one messenger](../governance-and-approvals.md#approval-channels)
your notices go to (your profile,
"Messages from your agents" switches push and messenger off).

- **Who gets it.** oc8 decides, never the agent: the owner of a personal
  agent; otherwise the person the run works for; otherwise the department's
  agent managers, with the agent's name before the title, links into oc8
  only, and at most 5 a day for all of them together. With nobody to tell,
  the agent puts it in its answer.
- **Without access to the data.** Whoever may not see what the agent read in
  that run is told only that the agent wrote to them and that they don't have
  access to the data behind the message: no title, no text, no link of the
  agent's, under the bell, by push and on the messenger alike. Of several
  agent managers each gets what they may see. The agent is told that the
  message went out without its content, not to whom.
- **Links.** A link opens oc8, or exactly a record the agent opened in that
  run (for example the mail it read); nothing else. A title with a web
  address or any dot in it is refused; in messenger and push text every dot
  is shown as a dot leader (U+2024), so nothing becomes a link.
- **Limits.** At most 20 a day per agent and person; the same message
  twice within an hour arrives once.
- **Messengers and push.** A messenger gets the title, the link and the text
  with any web address in it removed. A messenger not cleared for the
  content (its classification setting), and every channel when the agent
  read restricted material, gets only "<agent>: Eine Nachricht wartet in
  oc8." and a link to the bell. Telegram and WhatsApp show no link preview,
  and Teams shows replies as plain text, every link with its address.
- **The record.** The audit log notes that a notification went out and its
  title, never its text; for a personal agent not even the title. Whoever may
  not see what the run read finds no title there either.

## Office documents

Agents that run isolated, in a department holding the Microsoft 365 or
Google Workspace capa, get four document skills automatically: **Word
documents**, **Excel workbooks**, **PowerPoint decks** and **PDF files**.
With them the agent creates, revises (with tracked changes), checks and
converts office files -- for example "make me a presentation from this
report" or "check the Excel for errors".

- **Attach the files in the chat.** The agent finds them in its workspace
  (`/workspace/input/`) as you sent them. Only this conversation's files are
  there, plus the agent's own Instructions files; very many or very large
  files are left out, and the agent is told which.
- **Results come back as files.** What the agent produces appears under its
  answer as a downloadable file (`.docx`, `.xlsx`, `.pptx`, `.pdf`). Your
  original is never changed in place.
- **It needs the office runtime.** The skills appear by themselves only once
  your administrator runs isolated agents on the office image and declares it
  (`OC8_AGENT_RUNTIME_FEATURES=office`, see the deployment guide); until then
  nothing changes for your agents. A document skill an admin assigns by hand
  on an image without the office tools still answers questions about an
  attached document from its text, but says so instead of handing over a
  half-finished file.
- **Company templates.** Give the agent your company's PowerPoint template
  and it builds the deck on it: the template's layouts, colors, fonts and
  logo are used instead of a generic design.
- **It looks at its own slides.** When the agent's model can see images (the
  model's `supports_vision` setting, or an Auto configuration with such a
  tier), it renders the slides, looks at them and fixes what is off --
  overflowing text, overlaps, empty areas -- before handing the file over.
  Charts may show blank in these previews.
- An admin can switch a document skill off for one agent on its **Skills**
  tab; it does not come back on its own.

### Office documents: fetch and put back

The file does not have to be attached: the agent can work on one that lives
in OneDrive, a SharePoint library or Google Drive -- "update the price list
in SharePoint", "überarbeite die Folien im Drive und leg sie wieder ab". A
fifth skill, **Work on a OneDrive or SharePoint file** or **Work on a Drive
file**, reaches the same agents automatically and walks it through the steps:

1. **Find** the file with the drive's search and list tools.
2. **Fetch** it into the workspace (`/workspace/input/`). A Google Doc, Sheet
   or Slides file arrives as `.docx`, `.xlsx` or `.pptx`. Fetching is a
   read, which the rules always allow unless that action is set to **Nie**.
3. **Work** on it with the matching document skill; the result goes to
   `/workspace/output/`.
4. **Put it back**, usually as a new version of the same file (the drive's
   version history keeps the old one), or as a new file when you ask for a
   copy or another format. A Google file stays a Google file.
   Putting back changes the drive, so whether it asks first is the agent's
   rules (on **Vorsichtig** it always asks).

The file itself never passes through the model: it sees only names, ids,
paths and sizes. Files are limited to 25 MB each.

**What the approver sees.** When the agent's rules say an upload needs
approval, the card shows the file's name and size and where it goes (the
drive, folder or file it replaces), and -- once rendered -- a preview of its
first pages, drawn by oc8 from the exact bytes that will be uploaded, not from
anything the agent made. Approving uploads exactly those bytes: if the agent
changes the file afterwards, the approved call still uploads the version you
saw, or fails. The preview may be missing (no office runtime, an unusual file,
or the render took too long); the card can still be decided without it.

## Isolation note

When isolation is on, each run can execute in a **sandbox container**. Details:
[Key concepts — Agent architecture](../key-concepts.mdx#agent-architecture).

## Related

- [Data rights](../data-rights.md)
- [Skills](skills.md)
- [Departments](departments.md)
- [How work moves](how-work-moves.md)
