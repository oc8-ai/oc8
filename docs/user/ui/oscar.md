# Oscar

**Surface:** the full **Oscar** page (`/oscar`; the old `/copilot` address redirects) and the floating **dock**
in the shell, which links to the full page

Oscar is the octopus; earlier versions called him the Copilot. His name and
avatar are fixed and cannot be changed.

## What it is

Your **AI workplace**: a general-purpose assistant you can talk to in the web
chat and from a [messenger you have linked](../governance-and-approvals.md#approval-channels).
It answers questions, writes, researches and analyses,
and hands work to the right agent when one exists. For changes to the setup
itself it drafts a **proposal** that you review and apply — it never silently
changes production config.

## What it is for

- Get everyday knowledge work done without picking a tool first
- Reach the agents you already have, by describing the work instead of
  navigating to them
- Speed up setup in plain language (new agents, departments, guardrails)
- Stay safe: Oscar gets capabilities, not raw credentials

## How it picks who does the work

1. **An existing agent first.** If an agent that fits the request exists and you
   are allowed to run it, Oscar names it and delegates the work. If the fit is
   unclear, it offers that agent instead of guessing.
2. **Otherwise it does the work itself** — questions, writing, research,
   analysis and planning are always its own.
3. **When the same kind of work keeps coming back,** it suggests building an
   agent for it. It builds one only after you agree, and the result is a
   proposal you review.

If nothing fits and it cannot do the work, it says so openly.

Oscar does not open with a status summary. Ask when you want one (“What is
waiting?”), or open the work panel (the **Show work panel** toggle on the
Oscar page) and [My work](my-work.md).

## Where you are in the flow

```text
★ Oscar (ask → delegate or do it) → agents run → My work for gates
★ Oscar proposes setup changes → you review → applied to Departments / Agents / …
```

Oscar does not replace [My work](my-work.md) approvals for tool calls.

## What you do here

1. Open Oscar page, or the dock for a quick question.
2. Ask for something concrete (“Summarise this contract”, “Support agent that
   escalates billing”).
3. For setup proposals: review carefully, apply only what you trust, then test.

A change of the setup that Oscar proposes in your chat waits for you under **Pending
proposals** (German: **Offene Vorschläge**) in the dock, with every value it sets. It may be worded
from your own mails or appointments, so **only you** see it and can apply or reject it.
Administrators do not see it. Applying needs the right **Use Oscar to configure**
(German: **Oscar zum Konfigurieren nutzen**); without it Oscar tells you that your administration makes such changes, and proposes nothing. A new
agent you can still have built in Agent mode and [send for approval](#send-a-proposal-for-approval).
Proposals hold no passwords, keys or tokens. In an older one that does, the value reads
**[hidden]**, and it can only be rejected.

## Your main conversation

You have **one lasting conversation** with Oscar. The Oscar page opens it, and it stands
above your other chats as **Main conversation**. It starts empty; your older chats stay in the
list, and you can start others beside it.

It is the same conversation on the web and on your
[messenger](#oscar-on-a-messenger): what you write on the phone stands there in oc8, and
Oscar knows on the phone what you talked about on the web.

- It cannot be deleted, renamed, pinned or moved into a project. When you leave the
  organisation it is deleted.
- What you allow for a conversation, such as using a login of your organisation, ends there
  after 24 hours. The card says until when.
- When he has read something confidential there, his later answers in it count as confidential
  too. A messenger that may not show that gets a hint with a link instead.

## Oscar's settings

Open them with the **Oscar** tile, first under **Departments** and on your
[profile](profile.md), or with **Oscar's settings** at the top of his page. What you see there
is yours alone.

- **Your systems:** where you are connected with your own login, and which of them your
  administrators have [blocked](settings-general.md#blocked-systems).
- **Report by:** the messenger your notices and approvals go to, and whether text or only a
  hint arrives there.
- **What Oscar may do:** what he does alone and what needs your yes.
- **What Oscar remembers:** the way to your [notes](#what-oscar-remembers-about-you).
- **Time zone:** the one of the browser you opened oc8 in last. Oscar goes by it for times and
  days. The last day of a note is meant in your organisation's time zone.

**Pause**, at the top of his page, stops what he is doing and his follow-ups. You can still
write to him.

## Oscar and your own logins

Connect a login of your own under **Connections**, and Oscar can use it for you. No department
has to lend you the system for that.

- **He reads without asking.** The connected system decides what he finds, as it does for you.
- **He changes nothing without your yes.** Every change asks you anew, and there is no
  **Always allow** for it. The card shows the system, the login and everything that would be
  sent; a long text scrolls and says how long it is. You find a waiting card in the chat, in
  the work panel under **Waiting** and under **Approvals**, also without a department. You can
  also [decide it on your phone](#approve-on-your-phone); an open page then shows how it was
  decided. If a department of yours lends the system too, its limits and approvers count as
  well.
- **He asks once.** While a card waits you can go on writing, in oc8 or on the phone, and he
  answers. The same change gets no second card until the first one is refused or carried out.
  If he words it differently, or takes another number or address, it counts as another change:
  look at what a second card says before you approve it.
  After that you can have it again: it gets a new card, and each yes is carried out once.
- **In a follow-up he only reads.** If Oscar was changed since you planned it, he may not use
  your logins there until you plan it anew.
- **A login of your organisation** needs a department that lends you the system, and your leave
  in the conversation, on the web. That goes for a server your administrators added by hand
  too: it has one login for everybody.
- **A system your administrators have blocked** he does not use at all. A card from it that
  still waits stays, says that it is blocked, and can only be rejected.

## Approve on your phone

If you have [linked a messenger](profile.md#link-a-messenger), a card for one of your own logins
or for the web comes to your phone, and only to yours.

- The message shows the request in full: the system, the login, the action and every value.
  What somebody says about the request stands last, under **Text of the request:**.
- **Your yes counts for exactly what the message showed.** If the request has changed since,
  nothing is done and you get it anew.
- Only the buttons decide. "Yes, do it" as a message approves nothing.
- You can only reject there, and approve in oc8, when the request is too long for the messenger
  or holds a password or key, which is hidden.
- If the channel may not show confidential content, you get a hint with a link and no buttons.

All rules are in [Approval channels](../governance-and-approvals.md#approval-channels).

## Send a proposal for approval

If you may not create agents in the department yourself, the card of a proposed agent or
dashboard has **Send for approval** (German: **Zur Freigabe senden**) instead of a button to
create it. Whoever decides then reads **everything on the card**, also where Oscar worded it
from your own appointments or mails. So open what is folded before you send it: the mission,
the task of every trigger, the goal of a new department and the texts of a dashboard. Each
fold says how much text is in it. If something should not go to your colleague, tell Oscar what to change.

Only what you have before you is sent. If the proposal was replaced meanwhile, or the
dashboard it changes was changed by somebody else, oc8 says so and sends nothing.

If your administrators [block](settings-general.md#blocked-systems) a system the proposal was
worded from with your own login, nobody reads it while the block lasts: neither you nor whoever
decides, also after the decision. An open request can then only be rejected. When the block ends,
everything is back.

## Let Oscar build a solution

(In the German interface: *Lösungen bauen lassen*.)

Some needs take more than one agent: several roles, an approval, a handoff to
another department. In **Agent mode** you can describe such a need in your own
words ("Enquiries should become offers, and sales approves anything above
10,000 €"), and Oscar plans the whole solution for you.

1. **Describe the need in Agent mode.** Say what should happen, who is
   involved and where a person must decide.
2. **Oscar picks the shape and says why.** It chooses the simplest
   setup that fits: an existing agent, a new skill or setting on one, one new
   agent, or several agents joined by a [flow](flows.md). It prefers agents
   and skills you already have, and proposes a flow only when several roles,
   approvals or handoffs are involved. Two or three sentences in the chat say
   why it chose this shape.
3. **Review the solution card.** The card lists every part: new departments,
   new agents, changes to existing agents, and the flow with its stages. Each
   part has a checkbox, so you can leave out what you do not want. A part you
   may not apply yourself says what it **needs** (for example "Needs agent
   management in Sales") and is skipped; a part that depends on one you left
   out says so. Warnings, such as a change that will only be saved as a draft
   because you may not publish agents, are shown on the part. A change to an
   existing agent lists every field it sets, with its new value; for a new
   department or agent the same list is folded under **Everything it gets**.
4. **Create selected** (German: **Anlegen**). The departments and agents are
   created and published as **your own** changes, exactly as if you had made
   them yourself, with your rights. If any selected part can no longer be
   applied, nothing is created and the card names the part and the reason.
5. **Check the flow in the editor.** A flow is never published from the
   card. **Open flow in editor** opens it as an **Oscar draft**, with the
   new agents already filled in. Check it, fix what the toolbar lists, and
   **Publish** it yourself. The draft stays available for seven days after
   you applied the solution.

**Changes to an existing flow** show a diff on the card: the stages added,
changed and removed. If someone publishes the flow in the meantime, the editor
tells you which version the draft was made on, so nothing is overwritten
without you seeing it.

**What Oscar never does:** publish a flow, start a flow run, or archive
a flow. It also never applies a solution on its own: nothing is created until
you choose **Create selected**. For an agent you already have, it
switches on or off only the systems it names and leaves everything else as it
is. It never picks the login of a system: you do that in the agent's settings.

## Your appointments and mails

If your own Outlook or IMAP mailbox is switched on for the company overview, ask
Oscar about your appointments and mails. If you have added your Teams chats, he
finds with whom you chatted, about which topic and when somebody last wrote. He
searches subjects, people and times, never the text, only when you ask, and only
for you. See
[Your own appointments and mails](../company-overview.md#your-own-appointments-and-mails).

## Your earlier conversations

Ask Oscar what the two of you talked about before: "What did we agree on for the
trade fair?", "What did I ask you last week?" He searches your own
conversations with him, on the web and from messengers, and names the date and a
link. "Last week" is meant in your time zone.

- Only you can have your conversations searched, and only while you are talking to
  Oscar. Nobody else can, administrators included.
- Temporary and deleted chats, versions you switched away from and chats with other
  agents are not searched.
- What you may no longer see is left out. Restricted content stays restricted when
  Oscar reads it again, and is only given to local models.

## Long chats

A long conversation does not run out of room. When a chat grows past what the
model can hold, Oscar summarises the older part into a **checkpoint** and
carries on with the summary plus the recent messages. Summaries that came from
restricted content are only replayed to local models.

## Approvals

When Oscar wants a tool that needs your approval, the card appears in the
chat. Approve it and the conversation **continues with its context**, as if
nothing had paused. If you reject, you can give a **reason**; Oscar sees it
(“rejected by <name>: <reason>”) and adapts instead of retrying blindly.

On your own approval card for a **write**-level tool you can choose **Always
allow (for me)**. It is never offered for delete, irreversible or outward-facing
tools, nor for a department stage. On a web card it reads **Always allow
example.com** or **Always allow web search** and covers only that site, or
only searches (see [Web search](#web-search)). A change through
[your own login](#oscar-and-your-own-logins) never offers it. Review and revoke your rules
under **Profile → Always-allowed tools**.

## Sending while an answer runs

While Oscar is still answering, the composer offers two choices:

- **Steer now** hands your message to the running answer before its next step.
  It is offered only when the runtime accepts inputs.
- **Send after** queues your message as the next one, sent when the answer is
  done. Until then you can edit or cancel it. If the run fails, the queued
  message still becomes the next turn after the failure answer; if you stop the
  run, it is cancelled.

A plain send while an answer runs is queued the same way. During an open
clarification question the composer answers that question instead. Only the
chat's owner can queue messages.

## Editing and branches

- **Edit a sent message** with the Edit button under your own message (shown on
  hover, always visible on touch). It opens an inline editor; resending it: the chat continues on a new branch, the
  original stays.
- A message with several versions shows **‹ n/m ›** — use the arrows to switch.
- **Regenerate** (icon button in the answer's action row) to get another variant of it; switch between variants
  the same way.

## Attaching files

Small files go straight into the conversation. Above about 20 000 characters a
file is **indexed in the background** into a hidden knowledge base that belongs
to that chat. It never shows up in [Knowledge](knowledge.md) lists. Oscar can
then search it and read it page by page, so a long document does not have to fit
into one message.

- Until indexing finishes, Oscar tells you the file is still being indexed.
- If indexing is not possible — for example no embedding model is configured,
  or the agent runs on a local model and no local embedding model exists — the
  file is added inline instead, **truncated**, with a note saying so.
- Above 2 000 000 characters a file is stored but not indexed, and is handed
  over inline, truncated, like the other fallbacks. Inline text is capped at
  200 000 characters.
- Deleting a file, or the whole chat, erases its indexed content.

### Audio files

An audio file (MP3, M4A/MP4, WAV, FLAC, Ogg/Opus, WebM, AAC, AMR; at most
25 MB) attached to a chat is **transcribed in the background**, and Oscar
reads its transcript like the text of any other file.

- Its chip says **Transcribing…** until the transcript is there. A message
  sent meanwhile waits a little for it; Oscar says when it is not ready yet.
  After ten minutes the chip stops checking and says **Still transcribing —
  reload later**; a transcription that got lost is marked failed within an
  hour.
- If it cannot be transcribed, the file stays attached and its chip says why:
  no speech recognised, no speech model set up, transcription not available
  right now, longer than your minutes left for today, another transcription
  of yours still running (upload it again), too large, or not an audio format
  that can be transcribed.
- In a chat with the **Assistant** (Oscar), a recording in which you
  **speak a password or other credential value** is treated like a typed one:
  the transcript is not stored, the chip says "This recording contains a
  secret, so its transcript was not kept", and a message sending it is
  refused. In a chat with any other agent the transcript is passed on like
  the text of a document, as an attached file's text always is.
- The transcription counts against your daily dictation minutes, by the
  recording's real length.

## Formulas and diagrams

Answers can hold math and diagrams, rendered in the chat:

- **Formulas (LaTeX):** `$…$` and `\(…\)` inline, `$$…$$` and `\[…\]` as a
  display formula. `$…$` is a formula only when no space stands just inside
  its dollar signs, so prices stay text: "costs $5 and $6". While an answer is still being
  written, a formula that is not closed yet shows as its source and turns into
  the formula once it is complete.
- **Diagrams (Mermaid):** a ` ```mermaid ` block is drawn as a diagram once
  the block is complete. **Show source** / **Show diagram** switches between
  the drawing and its text, **Copy** copies the source. If the diagram cannot
  be drawn, the source stays visible with the note "Diagram could not be
  drawn."

Both are part of oc8 itself; nothing is loaded from the internet, also on an
install without internet access.

## Artifacts

A block in an answer that stands on its own — ` ```html `, ` ```svg `,
` ```mermaid `, or any other code block of 15 lines or more — shows as a card.
**Open** on the card opens it in a panel beside the chat (a sheet on narrow
screens):

- **Preview** and **Code** tabs. HTML is shown as a page, SVG and Mermaid as an
  image; other code has the Code tab only.
- **Versions:** when a later answer on the same branch produces a block with
  the same title, the arrows (**Previous version** / **Next version**) step
  through them.
- **Copy** copies the source, **Download** saves it as a file. HTML and SVG
  are always saved as a file, never opened by the browser inside oc8.

### What a preview can and cannot do

A preview runs in a locked-down frame, separate from oc8:

- It **cannot** reach the network: no requests, no images, styles or fonts from
  the internet, no sending data anywhere. It cannot see your oc8 session, your
  other tabs, oc8's pages or the browser storage, cannot open pop-ups and
  cannot navigate oc8 or itself to another address. Forms submit nothing.
- What the browser refuses simply does not happen. A page that tries to read
  browser storage stops at that point and shows what it had drawn up to then.
- It **can** run its own scripts once you choose **Run scripts** (below),
  play sound or video that is part of the page, and use your computer's processor and
  memory: a heavy page can slow down or freeze the tab. Closing the panel
  stops it.
- A page can look like a login form. Whatever is typed into it goes nowhere,
  but do not type passwords into an artifact.

**Scripts start off.** Every HTML preview opens without running its scripts:
you see the page as it is written, with nothing it would do by itself. When
the page has scripts (a `<script>`, an `onclick=` or similar handler, or a
`javascript:` link) and they may run, a bar above the preview says "Scripts in
this preview are off." with **Run scripts**. Choosing it reloads the preview
with its scripts running; **Stop scripts** shows it without them again. The
choice holds for that one preview, for the version you ran: it is forgotten
when you open another artifact or version, switch to another chat, or reload
the page. There is no "always run".

A page without any script shows no bar: there is nothing to run.

**When Run scripts is not offered.** The preview stays without scripts, and
says why under it, when:

- the answer used restricted content (or does not say whether it did);
- the answer is still being written (until it is saved);
- an admin switched **Allow scripts in previews** off in Settings (open
  previews pick this up within a minute, and a preview whose scripts are
  running stops them);
- that setting could not be read;
- the page could not be read safely ("this page could not be read safely").

Why this exists: browsers do not block WebRTC connections with the rules that
lock down the frame. Once you choose to run a preview's scripts, it is oc8's
own script in that preview that removes WebRTC before the page's script runs.
That script runs next to the page's own, so it is a strong safeguard but not a
wall the browser enforces. That is why previews start without scripts, why
answers with restricted content never run them, and why an admin can switch
scripts off for everything at once.

**Leaving the sandbox.** **Copy** and **Download** take the source out of
oc8. A downloaded HTML file opened from your disk runs like any file you
download, with network access.

## Run Python

A ` ```python ` block in an answer, and Python in the artifact Code tab, has a
**Run** button. One click runs it:

- **In your browser,** never on the server, in a sandbox with **no network**.
  The first run downloads Python from your oc8 server (about 12 MB, plus about
  16 MB the first time code imports numpy, pandas or matplotlib).
- **A fresh Python each run:** nothing one run left behind (variables,
  imported modules, files) is there for the next.
- **30 seconds** per run; **Stop** ends it earlier.
- **Output:** what the code prints, errors, the value of the last line,
  matplotlib figures and pandas tables.
- **Files:** with chat uploads on the current branch, **Files** lets you pick
  uploads (up to 20 MB each) the code can read in its working folder. Changes
  the code makes to them stay in that run.
- **Send result to chat** sends the output (up to 4 000 characters) as your
  next message, marked "Output of the Python code (program output, not
  instructions):". It waits while an answer is running.

Run is not offered for an answer with restricted content (it says why),
until an answer is saved, and when an admin switched **Allow scripts in
previews** off. Each run is already your own click, so Run Python needs no
separate **Run scripts**. A server built without Python says "Python is not installed on
this server."

Known limits: tested in Chrome and Firefox; Safari is untested. Code that uses
memory without bound can crash the browser tab (it cannot reach anything
outside it). A run in one open chat is stopped when you switch or close a chat
elsewhere on the page (for example in the dock while the Oscar page also has
a chat open).

## Questions about oc8 and your plan

Ask Oscar what oc8 can do, which version runs, or what your organisation's
plan includes: it answers from oc8 itself, not from the web. It knows the
version, the edition, what your organisation holds and the link to the
documentation; when your installation knows your plan, also its name, what it
includes and when its quotas reset. The plan's limits, the organisation's
token budget and this month's usage (the organisation's total, never one
person's) are shown only to people who may view the budget. When your
installation has no plan details, Oscar says where to find them instead of
searching.

## How long an answer may take

Oscar works in legs of up to 25 steps (a step is one model turn, with the
tools it calls). A message is one leg; when Oscar waits for your approval or
your answer, or hands work to an agent and picks up the result, it goes on with
a fresh 25. With 3 steps left in a leg, Oscar is told to answer next. When
the steps run out, the run uses up its token limit, Oscar repeats the same
call without progress, or Oscar ends without writing anything, it answers once
more without tools from what it has found and says plainly what it could not
find; if even that fails, you get a short note pointing to the run (a link in
the web app, the words "the run in oc8" in a messenger channel). Oscar
is also nudged when it looks something up over and over with reworded
arguments. Work Oscar hands to an agent runs on that agent's own budget, and
so does a follow-up Oscar runs on its own for something it keeps track of.

## Your own skills

The **Skills** tab in Oscar's side panel is your own skill set. Oscar
loads a skill when your request calls for it; what you set here counts in
your chats only.

- **Your own:** write down how you want a recurring task done (a name, when
  to use it, the steps). Only you and Oscar read it; an administrator
  sees its name and that it is yours, never the text. You can keep up to 30,
  switch each off without deleting it, and they go when your account does.
- **From your organisation:** switch on your organisation's
  [skills](skills.md) for yourself: the ones your administrator released, or
  all of them if your organisation allows that. One marked "On for everyone" was switched
  on by an administrator and stays on. A skill that uses a system works where
  you may use that system; it gives you no access you do not have. A skill you
  chose follows its latest published version.

## What Oscar remembers about you

The **Notes** tab in Oscar's side panel holds what he keeps about you: what you
told him to remember, what he noted, and what he learned from your feedback. Only
you see it, no administrator does. You can write, change and delete notes there.

- **Always present:** Oscar has the note in full in every conversation. That is for
  your role, preferences and standing rules. At most 20 notes and 2,000 characters
  together; one more is refused, and none is dropped for it.
- **All others:** Oscar sees their titles (the 50 last used) and looks up the rest
  when he needs it. Without a title of its own, a note goes by its first line.
- **From protected knowledge:** what he noted after reading confidential or restricted
  knowledge, or data of a connected system that not everybody may see, is in no
  conversation by itself, not even its title or when it is set to always present. Oscar
  only knows how many such notes there are, and reads one when a question fits it. The
  page says so at the note. The same goes for an old note where nobody can tell any more
  what it came from. When Oscar misses one, ask him to look in his notes.
- **From a blocked system:** while your administrators block a system for personal
  logins, a note Oscar made from your own login there is hidden. Neither you nor Oscar
  sees its title or text, and it takes no room among the notes that are always present.
  You can delete it. It is back when the block ends. Until then you cannot restore an
  older version of it.
- **Valid until:** after that day, in your organisation's timezone, Oscar is no longer
  given the note. You still see it, marked as expired, and can set a new day.
- **Similar notes** are shown before anything is saved, to you and to Oscar. A note
  that is replaced goes to **Archived**, where you can restore it. When you press
  **Replace**, the new note has the title, the last day and the setting the form shows,
  not those of the old one.
- **What you wrote or changed yourself** Oscar replaces only with wording he showed
  you before, after you answered. He quotes the old note and the new one whole; if he
  did not, he has to show them once more.
- **While Oscar is changing a note** you cannot change it. The page says so; try again
  when he has answered.
- **Passwords and keys** are refused in every note.
- Health, religion, politics and private finances he is told to note only when you ask
  him to. That is an instruction to him, not a filter.

He writes none in a [temporary chat](#temporary-chat) or when he follows something up
on his own. An answer for which he read a note from protected knowledge counts as
protected too: a messenger that is not cleared for it gets a hint instead of the
answer. The same goes for an answer for which he read a department's goal, a dashboard's
title or an agent's rule that he once proposed in a chat with protected knowledge. If you
edit such a goal, that stays so until nothing of his wording is left. For
those from before version 0.92.0 nobody can tell, so they count as protected if your
organisation has knowledge that is marked confidential or restricted.

## Your customers, orders and tickets

If your organisation uses the [company overview](../company-overview.md), Oscar
finds customers, orders, invoices and tickets there, as far as you may see them.
Ask by name, or choose **Ask Oscar about it** on the page of an entry. Under
[The source behind a sentence](../company-overview.md#the-source-behind-a-sentence)
you read what the numbers in his answers mean.

Oscar writes no notes there, because others would read them.

## Your colleagues

If your organisation has switched on [Who's who](../company-overview.md#whos-who),
ask Oscar who works in a department or what somebody's job is. He knows name,
department and job title, nothing else.

## Web search

When your organisation has a search provider, the composer of Oscar's chat
shows a **Web** switch. Switched on, Oscar may search the web for that message, read the
best hits and answer with numbered sources; each page the answer cites is
listed under it as a source. The browser remembers your last choice. Off, no
search happens.

Reaching the web asks you first. **Web** on is your approval for the
searches on that message, and a link you wrote in your message is your
approval for that site. Any other site Oscar wants to read (a search hit,
a link on a page) shows a card in the chat — "Oscar wants to open
example.com" — that only you decide; until you approve it, Oscar waits.
Once approved, further pages from that site pass for the rest of that
answer. On the card, **Always allow example.com** lets Oscar read that
site for you from then on without asking; review and revoke these rules
under **Profile → Always-allowed tools**. If you have connected a messenger,
the card also reaches your phone, and only yours, with the whole address or the
search words if the channel may show confidential content. There you can approve
or reject it once. A page that redirects between
`example.com` and `www.example.com` counts as the same site; one that
redirects anywhere else is not read until Oscar asks for it.

- On a messenger there is no **Web** switch, so Oscar cannot search there, and a follow-up
  never searches. He tells you so. For a search, write to him in oc8 in the browser with **Web**
  on.
- A message you queue while an answer runs keeps its choice.
- In a chat that holds restricted content, Oscar cannot search — a search
  query leaves your organisation — and says so.
- Oscar is told to search with public terms only, never with names,
  numbers or text from your records. At most six searches per message, eight
  results each.
- Oscar reads a web page (`fetch_url`) only when **Web** is on or when
  your message names a link (`https://…`, or a bare address such as
  `oc8.ai/pricing`) or an active skill does; at most five pages per message,
  also counting the pages read after it handed work to an agent. When Oscar
  picks up an agent's result, Web stays as you set it for that message. It
  never opens a search engine's result page, nor a link that redirects to
  one: that is what the Web switch is for.
- The switch is Oscar's alone. Another agent searches by its own **Web
  search** setting (see [Agents — Web search](agents.md#web-search)): its chat
  has no Web switch, and a task Oscar hands to it follows that agent's
  setting, whether or not Web was on for your message. That agent asks
  before its first search and before each new site, like Oscar; on a task
  handed to it, its department's approvers decide.

Admins set the provider under Settings → **Web search** (see
[Settings](settings-general.md)).

## Voice

Shown only when your admin set up speech models (Settings → **Speech**).

- **Dictation:** the microphone button (**Dictate a message**) opens the
  **recording bar** in place of the message box and its row:
  - **✕** discards the recording (Esc does the same);
  - in the middle, a **live waveform** of your voice and the clock (with
    reduced motion, a quiet level meter instead);
  - **■** stops and puts the words **into the message box**, after what is
    already there, for you to read over;
  - **↑** stops and **sends** them straight away (Enter does the same), with
    what the box already held and any attached files — the same send as the
    Send button. If that send is not possible (a file is still uploading,
    or the chat cannot take a message now) **↑** is not offered; if it is
    refused, the words stay in the box.

  While the words are being turned into text the bar says **Transcribing …**.
  A recording stops after 10 minutes, with a countdown in the last 30 seconds;
  recordings over 25 MB are refused. Dictation is your own words, so it also
  works in a chat with restricted content.
- **Read aloud:** the speaker button under an answer reads it; press again to
  stop. An answer with restricted content can only be read aloud when the
  read-aloud model is a local one; otherwise the button is disabled and says
  why. Very long answers (over 20 000 characters of text) cannot be read aloud.
- **Daily limits:** each person has a daily allowance of dictation minutes
  and read-aloud characters, set by the admin. The minutes count everything
  you have transcribed — dictation, audio files, voice messages from Telegram
  or WhatsApp — by the recording's **real length**. When they are used up, oc8
  says so; they renew at midnight. You have one transcription running at a
  time: a second one started meanwhile is refused.
- Recorded dictation and voice messages are not stored; an audio file you
  attach is stored like any other file.

### Oscar on a messenger

When your organisation runs an approval channel for Telegram, WhatsApp or Microsoft Teams and
you have [linked your account](profile.md#link-a-messenger) there, you can also **write to
Oscar** in that chat, and on Telegram and WhatsApp speak to him:

- What you write or say there goes to your **main conversation** with Oscar,
  not to the chat you used last on the web. If an answer is running there, your
  message goes into it, and you are told when that answer appears in oc8 only.
  An answer you asked for from the messenger in an older chat still takes your
  words while it runs.
- He may do **no more there than for you on the web**. Agent mode, his
  questions with buttons and the set-up of guardrails exist on the web only, and
  `/agent` on a messenger is plain text.
- A **voice message** is turned into text, and the words come back to you as
  **🎤 your words**, so you can see what was understood. The Assistant then
  answers them like a typed message.
- Only **linked members** are heard: oc8 does not even download a voice
  message from someone who has not linked their account. A total stranger
  gets no reply at all; only a sender whose account was linked before (and
  has since been unlinked) gets the usual refusal.
- A linked member also needs the right to **use Oscar**, from a role given in
  oc8 or from their sign-in. A role that comes only from the sign-in counts
  for 30 days after they last opened oc8. Everybody else is refused on the
  channel, for typed and spoken messages alike.
- A **one-word** message ("Thanks", "Hallo") from a linked member reaches the
  Assistant too; it is no longer taken for a link code.
- A voice message that cannot be turned into text gets a short reply instead
  of an answer: no speech model is set up, your minutes for today are used
  up, another voice message of yours is still being transcribed ("send this
  one again when it is done"), no speech was heard, transcription is not
  available right now, or it is too long ("send a shorter one"; Telegram
  hands over at most 20 MB).
- A voice message that contains a password or other credential **value** is
  refused like a typed one (see [Credentials are refused](#credentials-are-refused)),
  and the words are not echoed. This applies because the channel talks to
  the Assistant, the same rule as for its typed messages.

## Temporary chat

**Temporary chat** (in the Oscar chat list, and the dashed bubble in the dock
header) starts a chat that is not kept. Its header shows **Temporary — not
saved**.

- **Not kept:** its messages, files and their indexed content. It gets no
  title, writes no notes to Oscar's memory, is not summarised into
  checkpoints, is not listed among your chats, and cannot be pinned, added to
  a project, exported or rated.
- **Kept**, as for any chat, because they are your organisation's record:
  agent runs, approvals, audit events and usage.
- **Deleted** when you leave it (another chat, a new chat, closing the dock,
  another page), at the latest 24 hours after its last message. A temporary
  chat still open in another browser tab then says "This temporary chat was
  deleted." and starts a new chat.

## Rating answers

**Good answer** / **Bad answer** under an answer rates it; rating it again
replaces your rating. Ratings are not offered in a temporary chat. The Statistics page
shows **Answer feedback**: helpful and not-helpful counts and the share
positive per agent and per model (only each person's latest rating of an
answer counts). Ratings of personal agents are not counted there.

## Install as an app, and on your phone

oc8 can be installed as an app from the browser (the install button in the
address bar, or **Add to Home Screen** on a phone). It then opens in its own
window. Only oc8's program files are kept on the device for faster start; no
chat, file or answer is stored there, and signing out clears them.

The chat works at phone width: the artifacts panel opens as a sheet, and
buttons are large enough to tap.

## Credentials are refused

Oscar never accepts a password, API key or other credential **value** in a
message: such a message is stored with the value replaced by `[redacted]`, and
Oscar answers "I cannot accept, request, or use credential values. Use the
normal secret setup flow." Set credentials up under
[Credentials](credentials.md) instead.

Talking **about** credentials is fine:

| Refused (a value) | Fine (a mention) |
|-------------------|------------------|
| `api_key=sk-…`, `password: Sommer2024!` | "How many tokens did I use this month?" |
| "my password is hunter2" | "Reset my password, please" |
| `passphrase: correct horse battery staple` | `api_key=${OPENAI_API_KEY}` (where it lives) |
| a private key block, a URL with `user:password@` | "Where do I change the API key?" |

## Exporting a chat

Open the chat menu:

| Item | Contains |
|------|----------|
| **Export as Markdown** | The current branch only; no tool steps, no file contents (attached files appear by name only) |
| **Export as JSON** | All branches |

A temporary chat cannot be exported.

## Where work goes next

| After apply | Next |
|-------------|------|
| New agent / dept | [Office](office.md) / [Agents](agents.md) |
| Needs tools | [Capas](capas.md) |
| First run | Watch [My work](my-work.md) |

## Using oc8 from outside the app

Everything above also works from an external AI client — Claude Desktop,
claude.ai, ChatGPT, or your own tool — over oc8's external MCP
gateway, authenticated with your own API key (Settings → API keys). See
`skills-library/oc8-copilot/` in the repository for the skill that teaches
a client how to use it well.

## Related

- [Key concepts — Oscar](../key-concepts.mdx#oscar-ai-workplace)
- [Company overview](../company-overview.md)
- [Data rights](../data-rights.md)
- [Governance](../governance-and-approvals.md)
