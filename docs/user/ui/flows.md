# Flows

**Route:** `/flows`

## What it is

A **flow** is a multi-stage process across departments — a recipe: stage 1 in
Support, stage 2 in Finance, stage 3 back to Support, and so on. A stage can
hand work to another department, run an agent, or ask a person a yes/no
question, and what each stage produced is passed on to the stages after it.

Handoff stages are linked by [Handoffs](handoffs.md). Live validation shows
whether the next stage can start.

## What it is for

- Encode end-to-end business processes (not just one agent task)
- Let an agent's answer decide what happens next
- See which stage a pipeline run is in, and what each stage returned
- Reuse the same process for many cases

## Where you are in the flow

```text
Design Flow (once) → Start run → stages execute / pause
  → Handoffs + My work for gates → run completes, fails or is rejected
```

You are here when designing or monitoring a **pipeline**, not when answering a
single approval (that is [My work](my-work.md)).

## Stage kinds

| Kind | What it does | Outcomes |
|------|--------------|----------|
| **Handoff** | Creates a handoff for another department. A person accepts it and marks it complete; no result comes back. This is what flows did before and still does. | `completed`, `rejected` |
| **Agent** | Runs one agent with your instruction and waits for a structured result: the result fields you define (up to 10, such as `category` and `amount`). | `completed`, `failed` |
| **For each** | Runs one agent once per item of a list (for example every line item of an enquiry) and collects one table of results. | `completed`, `failed` |
| **Approval** | Asks the approvers of a department a yes/no question. It shows up in [My work](my-work.md) as a card titled `Flow '<name>': ...`. If nobody decides within the expiry (72 hours unless you set 1 to 720), it counts as rejected. | `approved`, `rejected` |

Any stage can also end `skipped`, when its condition is not true.

Agent and for-each stages only offer published agents that run on a built-in
runtime. The instruction is a template of at most 2,000 characters once filled
in; the instruction of an agent stage that comes after a for-each stage may be
up to 12,000 characters, so it can hold the table. A for-each stage's own
instruction stays at 2,000 characters per item.

### List results

A result field of an agent stage can have the type **list**. You then define
its **item fields** (1 to 10 fields of the types text, number, yes/no, date or
choice), and the agent returns a list of objects with exactly those fields: up
to 200 items. Lists cannot be nested, and a for-each stage's own result fields
cannot be lists. You can also start a run with a list: type a value that starts
with `[` in the start dialog (JSON, a list of texts or of flat objects).

### For each

A for-each stage takes an **items** path: a list result of an earlier agent
stage (`stages.assess.result.positions`) or a list in the start data. It runs
the agent once per item (1 to 1,000 items). The instruction can use
`{{item.<field>}}` (or `{{item}}` when the items are plain texts) as well as
the usual start data and stage placeholders; filled in for one item it may be
up to 2,000 characters, otherwise the stage fails with the reason. You define
the result fields the agent returns for each item, like for an agent stage.

The items run as a batch that belongs to the flow: they are worked off like any
other batch, and each item runs with the same rights as an agent stage (the
person who started the run). The stage is `completed` when every item is done,
`failed` when the batch is cancelled or any item failed after its retries; the
table is kept in either case, so a stage listening to `<stage>.failed` can still
read it. The stage's result is `rows` (one entry per item with the `item` as
its source typed it -- a number stays a number --, its `result`, `status` and
`error`), `done`, `failed` and `total`. In a later
instruction `{{stages.check_each.result.rows}}` renders one line per item; a
condition can use for example `$.stages.check_each.result.failed > 0`. The
run keeps the first 50 rows with texts cut at 500 characters (`truncated` is
set when it cut); the full table is in the export.

### Retries and timeouts

Agent and for-each stages have two optional settings:

- **Retries** (0 to 3, default 0): if an agent stage's run fails, ends without
  a result or times out, it starts again, up to that many times, before the
  stage ends `failed`. In a for-each stage, each failed item is tried again up
  to that many times.
- **Timeout** (1 to 1,440 minutes): for an agent stage the limit of one
  attempt, for a for-each stage the limit of one item. Only the time the run is
  actually *running* counts. Waiting in the queue, for an approval or an answer,
  and being parked for budget do not. A run past its limit is cancelled and
  counts as a failed attempt ("Timed out after N minutes"), and a retry follows
  if one is left. The stage's `failed` outcome can therefore fire while the old
  run is still winding down.

## When a stage starts

Every stage says what it waits for:

- **No `after`:** it starts as soon as the run starts.
- **`after`:** it starts when *any one* of the listed outcomes has happened.
- **`after_all`:** it starts when *all* of the listed outcomes have happened (a
  join).

You can use only one of the two. Each entry has the form `<stage>.<outcome>`,
for example `assess.completed` or `finance.approved`. A stage whose condition is
false is skipped, and a skip counts as an outcome, so a stage waiting on
`finance.skipped` still moves on.

## Results, placeholders and conditions

Everything the run was started with sits at the top level; each stage's state
sits under `stages.<stage>` with its status, its `result` fields and, if it
failed, a readable error.

- **Placeholders** in instructions, approval titles and details use double
  braces: `{{budget_eur}}` for start data, `{{stages.assess.result.amount}}` for
  an earlier result. A missing value renders as empty.
- **Conditions** use `$.`: `$.budget_eur > 0`, or
  `$.stages.assess.result.amount > 5000` to look at a result. A condition is
  always `<path> <operator> <value>`: the operator is one of `>`, `<`, `>=`,
  `<=`, `==`, `!=`, and the value is a number, a quoted text (`'won'`) or a
  single word, never another path. Publishing refuses a condition that does
  not fit, that reads a stage or result field that does not exist, or that
  reads a list result field or a for-each stage's `rows` (a list is no
  single value to compare). If a
  condition cannot be checked when the run gets there (for example it
  compares a number with a text), its stage fails with the reason.

## Repeat

A stage can send the flow back when its outcome means the work did not fit yet.
Add `repeat` to that stage with `back_to` (the stage to return to), `when` (the
stage's own outcome that sends it back, written bare, such as `rejected`) and
`max` (how many times, 1 to 5, default 3).

Example: draft, then finance approval. When finance rejects, go back to the
draft, at most 2 times. If finance still rejects after that, `finance.rejected`
settles as usual and hands the matter over to a person.

1. `draft`: an agent stage that writes the proposal.
2. `finance`: an approval stage after `draft.completed`, with `repeat`
   `back_to: draft`, `when: rejected`, `max: 2`.
3. `escalate`: a handoff stage after `finance.rejected`.

**What runs again.** The round set: `back_to` plus every stage downstream of
it. All of them start over, not only `back_to`. Round sets of different repeats
must not overlap; publishing refuses a flow where they do.

**What carries over.** In instructions, titles and details of stages inside the
round set you can use:

- `{{repeat.reason}}`: why the last round was sent back. An approval note is the
  reason; an agent or for-each error is the reason. A handoff has no reason.
- `{{repeat.round}}`: the current round, starting at 1.
- `{{repeat.previous}}`: what the same stage produced in the round before.

They resolve inside a round set only. There a start data key named `repeat`
is shadowed: the paths `repeat.round`, `repeat.reason` and `repeat.previous`
read the repeat, not the start data. Outside a round set they stay start data.

**When it repeats.** Only on a matching outcome and only while repeats remain.
Only a decided rejection repeats: an approval that expired does not. After the
last allowed repeat the outcome settles normally. If every stage of the new
round is skipped, the original outcome settles instead and its listeners (such
as `escalate` above) still run. The round number still advances in that case.
A stage whose own condition cannot be evaluated fails without repeating.
Results that arrive late from an earlier round are ignored.

**Seeing it.** The run shows a round badge, each stage's history of earlier
rounds, and any repeats still active. An approval note appears in the history
only for people who may see that approval card.

## Example: enquiry to offer

```text
assess   agent     returns category and amount
finance  approval  only if $.stages.assess.result.amount > 5000
draft    agent     after: [finance.approved, finance.skipped]
```

`draft` goes ahead in either case, so it uses `after` (any of), not
`after_all`.

1. **assess** has no `after`, so it starts with the run. The sales agent reads
   the enquiry and returns `category` and `amount`.
2. **finance** starts after `assess.completed`. If `amount` is 5000 or less its
   condition is false, so it is skipped. Otherwise finance's approvers get a
   card in My work.
3. **draft** starts after `finance.approved` or `finance.skipped`. Its
   instruction can say `Draft an offer for a {{stages.assess.result.category}}
   enquiry worth {{stages.assess.result.amount}} EUR.`
4. If finance rejects, nothing listens to `finance.rejected`, so the run ends
   **rejected** and `draft` never starts.

## Example: check every position

```text
assess       agent     returns positions (list: article, quantity)
check_each   for each  position in stages.assess.result.positions
                       returns price and weeks; retries 1, timeout 30 min
summary      agent     reads {{stages.check_each.result.rows}}
handover     handoff   after: [check_each.failed]
```

1. **assess** reads the enquiry and returns `positions`, a list whose items
   have the fields `article` and `quantity`.
2. **check_each** starts after `assess.completed` and runs the agent once per
   position. Its instruction can say `Find the price and delivery time of
   {{item.quantity}} x {{item.article}}.` It returns `price` and `weeks` per
   item. A failed or stuck item is tried once more, and an attempt that runs
   for more than 30 minutes is cancelled.
3. **summary** starts after `check_each.completed` and sees the table with
   `{{stages.check_each.result.rows}}`.
4. **handover** is the failure path. If any position still fails after its
   retry, `check_each` ends `failed`. Because `handover` listens to
   `check_each.failed` the run does not fail: a person gets a handoff and
   can read the partial table in the run view.

## The canvas editor

Flows are built on a canvas: each stage is a box, each connection an arrow
from a stage's outcome to the stage it starts. Open **Flows** and choose
**New flow**, or open a flow and choose **Edit** (routes `/flows/new` and
`/flows/<id>/edit`). Both need permission to manage flows; everyone else sees
the graph read-only. On a phone (below 768 px) the editor is view-only too:
you see the flow and a hint to edit on a larger screen.

The canvas fills the height of the window below the toolbar, so the whole
flow stays in view while you work. A new stage and a flow you open are shown
at a readable zoom whenever the flow fits.

**Build.**

- **Add a stage** with **+ Add stage** on the canvas (every width) and pick its
  kind. On a wide screen (1280 px and more) a **rail** of the kinds also sits
  left of the canvas: click a kind to add it, or drag it onto the canvas.
- **Connect** stages by dragging from an outcome handle of one stage (for
  example `completed` or `approved`) to another stage. That sets the other
  stage's `after`. A stage that waits for several outcomes has an **any / all**
  toggle: any one of them starts it (`after`), or all of them (`after_all`).
- **Repeat:** drag an outcome handle to an *earlier* stage. Instead of a
  normal connection this creates a repeat back to that stage (see
  [Repeat](#repeat)); set how many times in the inspector.
- **Auto-arrange** tidies the boxes. Moving boxes only changes the layout.
- **Undo and redo** with Cmd/Ctrl+Z and Cmd/Ctrl+Shift+Z.
- Keyboard: Enter opens the selected stage in the inspector, Delete removes
  the selected stage or connection, Escape clears the selection. Keys pressed
  in the inspector stay there: Delete in a field never removes the stage.

**Inspector.** Select a stage to edit it. Where the inspector appears depends
on the width of the window:

| Width | Inspector |
|-------|-----------|
| 1280 px and more | A **panel** right of the canvas. Drag its edge to make it wider or narrower (22 to 40 rem); your browser remembers the width. |
| 1024 to 1279 px | A **drawer** over the canvas from the right. |
| 768 to 1023 px | A **sheet** from the bottom. |

Drawer and sheet close with ✕ or Escape; the stage stays selected, and a
second Escape clears the selection. Clicking another stage beside them opens
that stage; clicking the empty canvas closes them.

The inspector shows the stage's **title** at the top, then four sections:

- **Who:** who does the work: the agent, the department a handoff goes to and
  its handoff type and gate, or the department that decides an approval.
- **Task:** what to do: the instruction (agent and for-each), the items to run
  over (for-each), the question and detail (approval), or the **payload map**
  that fills a handoff's data from the run. **Starts after** sits here too.
- **Result:** what comes back: the result fields of an agent or for-each
  stage, or how long an approval waits for a decision.
- **Advanced** (closed at first): retries, timeout, max tokens per item, the
  condition, the repeat and the stage id. Its heading counts the problems
  inside it.

The **Flow** settings (toolbar) hold the flow's id (read-only when editing),
its name, description and the department it starts from (a flow starts by
hand or through the API), and **Publish as new flow**, which copies the graph
to a new flow with an id you choose.

**Titles and ids.** A stage has a readable **title** (up to 80 characters),
shown on its box, in the inspector, in the run view and in problems. A stage
without a title shows its id, so older flows look as before. The **id** is
what placeholders, conditions and `after` refer to. While a stage has never
been published, its id follows its title (`Anfrage prüfen` gives
`anfrage-pruefen`, numbered `-2`, `-3` if taken), and references to it follow
along. Clearing the title gives it a plain `stage-<n>` id again. Once you type
an id under **Advanced** yourself, the title leaves it alone. A **published**
stage keeps its id when you rename its title, so nothing that refers to it
breaks.

**Available data.** Next to an instruction, an approval's title and detail,
and the payload map, **Available data** lists what the stage may read: the
start data, the current item (for-each), the repeat (inside a round set) and
the result fields of each earlier stage, by its title. Click an entry to
insert its placeholder at the cursor (`{{stages.assess.result.amount}}`, or
`$.stages.assess.result.amount` in a payload source). A start data field not
listed yet can be typed in by name.

**Condition.** The condition is built from a **field**, a **comparison** and a
**value**: for example *assess → amount*, `>`, `5000` becomes
`$.stages.assess.result.amount > 5000`. The field list offers only what a
condition can compare (no lists, no for-each `rows`). **Edit as text** lets you
write the condition by hand; a condition the builder cannot show exactly as
written stays as text, unchanged, and **Use builder** takes it back once it
fits.

**Problems.** The toolbar shows how many things stop publishing (for example
**3 to fix before publishing**, or **Nothing to fix**). Click the count to
list them; click a problem to select its stage, open the inspector and move
the cursor to the field to fix. Stages with problems are marked on the canvas
with their count. Publishing is available once the list is empty.

## Publishing and versions

**Publish** saves the graph as the next version. The patch number goes up
(1.0.0 becomes 1.0.1); a version that is not of the form x.y.z becomes
`1.0.<n>`. Runs already going keep the version they started with, and an old
run is drawn from its own version.

If someone else published first, the editor says so and asks you to reload;
nothing is overwritten. Moving boxes never creates a version: the layout is
saved on its own.

The editor does not publish while it lists something to fix. That includes a
placeholder or condition that reads a stage or result field that is not there
(for example after you deleted or renamed it), and a payload field without a
source. An older flow may have such a field, and you need to fix it before you
can publish the flow again.

**Drafts.** Unpublished changes are kept in your browser, per user. When you
come back the editor offers to restore them; leaving with unpublished changes
asks first. Drafts are cleared when you sign out. They are not shared and not
visible to other people or devices.

**Oscar drafts.** Oscar can plan a whole solution, flow included (see
[Let Oscar build a solution](oscar.md#let-oscar-build-a-solution)).
After you apply it, **Open flow in editor** opens the flow here as a
**Oscar draft**: review it and publish it yourself. Oscar never
publishes, starts or archives a flow. If the flow was published again since
the draft was made, the editor says which version the draft was based on.

## What you do here

1. Open **Flows**; choose **New flow** or open an existing one and choose
   **Edit**.
2. Build the stages on the canvas: add them with **+ Add stage** (or the
   rail), give each a title and fill it in in the inspector. The agent list only shows agents you may start yourself:
   the first 50 by name. Type in the search box above it to find others by
   name; the agent you picked stays selected while you search. For a for-each
   stage the editor offers the list results of earlier stages and the start
   keys as the items path, and chips for the `{{item.<field>}}` placeholders.
   Retries and timeout are fields of the agent and for-each stages.
3. Connect the stages and say when each starts (any or all), and add a
   condition if needed. Fix what the problem count in the toolbar lists, then
   **Publish**.
4. **Start run.** Fill in the start data. If you may not start one of the
   agents, nothing starts and the message names it.
5. Open the run to follow it live. The **run view** draws the flow as a
   graph with every stage coloured by its status (click a stage to open its
   detail), and lists every stage with its
   kind, status and result, and links to its agent run or, while it waits,
   its approval card in My work. Once an approval stage is decided, the run
   view shows who approved or rejected it, when, and their note; an expired
   card says nobody decided in time. A decided card is no longer in My work,
   so the run view is where you read the decision. You see these details only
   if you may see the card itself (a seat in its department, or the right to
   view all approvals); otherwise only the stage's status shows.
   A for-each stage shows its progress (done, failed and total items), the
   first 50 rows of its table and **Export** as CSV or XLSX of the full table
   (anyone who may view flows can read and export it). A link opens the batch in
   the agent's **Batch** tab, if you may see that agent's runs. There the batch
   is labelled `Flow '<name>', stage <id>` and can only be cancelled: pausing,
   resuming, retrying and changing the token cap are refused, and no
   `batch.finished` notification is sent (the flow's own notification is).
6. **Cancel run** on a run that should stop: its open handoffs are rejected,
   open approval cards are closed, and agent runs are asked to stop (a run
   waiting for an answer or approval stops too). Completed stages stay. Needs
   permission to manage flows. A cancelled run sends no notification.
7. **Archive** a flow you no longer use: it leaves the list, cannot be started
   again, and its runs still going are cancelled as above. Publishing the flow
   again brings it back.

## Limits and pauses of for-each

- 1 to 1,000 items per stage. The batch's token cap is **Max tokens per item**
  (10,000 to 2,000,000, default 400,000; a tool-using agent often needs
  150,000 to 200,000 per item) times the items, at most 100,000,000. It is
  checked between items, as for every batch, so the item running when the cap
  is reached may go over it. If it is reached the stage ends `failed` ("token
  cap reached") and keeps the partial table.
- If the agent is paused, the organisation is inactive or a budget is used up,
  the batch waits ("paused: <reason>" in the run view) and resumes by itself
  once the cause is gone.
- If the agent is archived, the batch ends and the stage ends `failed` ("The
  agent was archived"); add an `after: <stage>.failed` path if the run must go
  on.
- Reach is checked again before every item: if the person who started the run
  has lost the right to start the agent, the stage ends `failed` with the reason
  and the remaining items are skipped.
- Items: at most 50 fields per item, field names up to 100 characters, values up
  to 2,000 characters. The names `task`, `status`, `error` and `run` are taken,
  and an item field may not share its name with a result field.
- Cancelling the run cancels the batch; the stage ends `skipped` and keeps the
  table so far (its counts and the rows done before the cancel).

## Start flows automatically

A published flow can start on its own. In the flow editor, open the start
of the flow; under **Starts** (*Startet durch*) choose **Add trigger**
(*Auslöser hinzufügen*). A flow may have several triggers. Each one shows
whether it is **On**, **Paused** (with the reason) or **Off**, and the last
time it was skipped and why.

You need permission to manage triggers and to manage flows, both for the
whole organisation, to add, change or remove a trigger. Anyone who may view
flows sees them. A trigger can only be switched on while the flow has a
published version; archiving the flow switches its triggers off.

### The kinds of trigger

**Schedule** (*Zeitplan*). A cron expression and a time zone (your
organisation's unless you pick one). Example: `0 7 * * 1-5` starts the flow
at 07:00 every weekday. Each due time starts one run, even if two schedulers
see it at once.

**Webhook.** The flow gets a secret URL, shown once when you add the trigger
and once each time you choose **New URL** (the old URL stops working at
once). Anyone who has the URL can start the flow, so treat it like a
password. The JSON body becomes the event:

```bash
curl -X POST "https://oc8.example.com/api/v1/webhooks/<token>" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-4711" \
  -d '{"order": "4711", "customer": "ACME"}'
```

- `Idempotency-Key` makes a retry safe: the same key starts at most one run
  of this trigger. It must be 1 to 200 characters (otherwise `400`).
- **Without the header, nothing is deduplicated**: every call starts a run.
  Send a key if the sender may retry.
- The body may be at most **256 KiB** (otherwise `413`). A body that is not
  JSON is passed on as text under `_raw`.
- The answer is `202` with `{"status": "accepted"}` when a run started (or
  the key was already used), and `{"status": "skipped"}` when it did not. The
  caller is not told why; the reason is shown on the trigger in the editor.
  An unknown or switched-off URL answers `404`.

**Capa event** (*Ereignis*). An event a capa offers, for example a new
e-mail in a mailbox. Pick the event and the **listening agent**
(*Zuhörender Agent*): one of the agents the flow's published version runs
that has a login for that capa. The event is heard through that agent's
login, and its settings (for example the folder) are the capa's. If the
listening agent is no longer part of the published flow, the trigger pauses.

**Agent run finished** (*Agent-Run beendet*). The flow starts when a run of
an agent ends. Pick the agent (only agents whose runs you may read are
offered) and whether a **completed** run, a **failed** run or either counts.
The event is the run's structured result if it has one, otherwise
`{run_id, agent_id, state, text}` with the answer (or the error) cut to
4,000 characters. Example: when the "Anfrage-Prüfer" agent completes, start
the offer process with `$.event.category` as the start field `kategorie`.

**Flow finished** (*Flow beendet*). The flow starts when another flow's run
ends: **completed**, **failed**, **rejected** or any of them (a cancelled run
never counts). An optional condition (*Nur wenn*) is checked against the
ended run's final context, in the same form as a stage condition. Example:
start customer onboarding when the offer process completes and
`$.offer.accepted == true`. The event is
`{flow_run_id, flow_id, flow_name, status, context, stages}`: the run's
context (left out above 32 KiB), and the status of each stage.

A flow never listens to itself.

### Start data

The event is in the run's context as `event`. Stages read it like any other
value: `{{event.customer}}` in an instruction, `$.event.customer` in a
condition. Under **Start data** (*Startdaten*) you can also fill start fields:

- **From the event:** a start field gets the value at a path in the event,
  for example `kunde` ← `$.event.customer`. A path that is missing leaves the
  field out.
- **Fixed values:** a start field gets a value you type, for example
  `quelle` = `webhook` (up to 20).

The start data may be at most 64 KiB; a larger event skips the start.

### Who the flow runs as

The flow runs as the **member who set up the trigger**, with that member's
assigned role. This is checked again at every start: if they can no longer
start the flow (they left, lost the right to start one of its agents, or may
no longer read the runs a finished-trigger listens to), the trigger is
**paused** and they and everyone who may manage flows get a notification
(`trigger.paused`). Someone else who changes what the trigger starts,
switches it on or makes a new webhook URL takes the trigger over: from then
on it runs as them, and only if they may start the flow.

If a webhook carries messages from people, such as a contact form, switch on
**Messages from people arrive through this webhook**. Otherwise the call counts
as automatic work, and the flow's agents can use everything they reach (see
[Data rights](../data-rights.md#who-counts-as-asking)).

The flow's agents act through their own logins. They act through the
trigger creator's **personal account** (for example their own mailbox) only
if the creator explicitly agreed to it for that trigger and the agent's
access has not changed since. The editor does not set this; without it, a
step that would need the personal account fails instead.

### Safety rules

- **One run per event.** The same schedule slot, webhook key, capa event or
  finished run starts the flow once, even after a crash or a retry.
- **At most 5 open runs per trigger.** Further events are skipped until one
  ends.
- **Chains stop at depth 5.** A flow started by a finished run that was
  itself started this way counts one deeper; the sixth link is skipped.
- **A flow does not trigger itself.** The flow's own stage runs (and
  anything they delegate or wake), rehearsals, batch rows and chat
  conversations never count as a finished agent run.
- **Restricted runs pass on no content.** A run that read restricted material
  only passes `{run_id, agent_id, state, restricted: true}`, so the flow can
  branch on it without seeing what the run read.
- **A paused agent means skip.** While an agent of the flow is paused, events
  are skipped (not queued) and the trigger stays on.
- **Lost reach means pause.** See *Who the flow runs as* above.
- **Handoffs cannot loop.** A handoff stage waits for a person to accept it,
  so a chain through handoffs never runs on its own.

### Triggers from Oscar

When [Oscar builds a solution](oscar.md#let-oscar-build-a-solution)
with a flow, it can propose triggers for it. They are created **switched
off**. For a new flow they are created when you first publish it; for an
edit of a published flow, when the solution is applied. Review them in the
editor and switch them on yourself.

A webhook Oscar creates has no URL until someone chooses **New URL**
on its card (the card says "Get a URL with New URL").

## Who sees and manages flows

Every flow belongs to one department: its **From department**, the setting
in the flow panel of the editor (in the spec, `trigger.from_department_id`).

- **Seeing:** every member with a seat in that department sees the flow, its
  runs and their results. Organisation admins and other tenant-wide roles see
  all flows. A member without a seat there does not see the flow at all; its
  runs answer "not found".
- **Managing:** publishing, changing, archiving, cancelling runs and managing
  triggers need the **Manage flows** switch on a seat in that department (set
  under [Users](users.md)), or the tenant-wide right to manage flows. Without
  it you get a refusal, or "not found" if you cannot see the flow. Moving a
  flow to another department needs the right in both.
- **Hidden stages:** a run shows each agent stage's result only to people who
  may see that agent's work. Everyone else sees the stage itself, but its
  result reads **This content isn't shared with you.** The same holds for the failure detail in
  the "flow finished" notice, which is also left out for a starter who may not
  see the data any stage of the run read.
- **Integration tokens:** a plugin or other non-member token gets 403 on the
  flow routes.
- **Triggers:** only someone who manages the flow's department may create,
  change, enable or take over a trigger. A trigger runs as its creator. When
  the creator loses the right (the switch is turned off, the seat is removed,
  the role is lowered, the member leaves, or the flow moves to a department
  they do not manage), the trigger is **paused** with the reason
  `creator_flow_rights_lost`, and the creator and the flow managers are
  notified. Another manager can enable it again, which takes it over.

## Rights

- **Publishing** needs permission to manage flows (see above), plus your own
  right to start every agent used in an agent stage.
- **Starting** needs permission to start runs, plus your right to start every
  agent in the flow. This is checked before anything starts.
- **Agent stages act as the person who started the run**, not as whoever
  published the flow. If that person has since lost the right, the stage
  fails with a readable reason instead of running. The same holds for a right
  that came from their sign-in, once they have signed in without it.
- **Anyone who can see the flow sees the results** of the stages whose agent
  they may see, including those stages' result fields. Do not put in a result field what that audience should not
  read.

## How a run ends

A run ends in one of three ways:

- **completed:** no stage is running or waiting any more.
- **failed:** a stage failed and no stage listens to `<stage>.failed`: an
  agent stage failed or could not start (for example because its agent was
  archived), a condition could not be checked, or a handoff could not be
  created (for example its data does not fit the handoff type).
- **rejected:** a handoff or approval was rejected and no stage listens to
  `<stage>.rejected`.

A run fails or is rejected as soon as that happens: it does not wait for
other branches. Stages still open then are stopped (their agent runs are
cancelled, approval cards closed and handoffs rejected), and stages not yet
reached never start. The person who started the run gets one notification
(`flow.finished`) with the outcome, naming the stage that failed or was
rejected.
Agent stages never send the usual run-failed notification on top of it.

## Where work goes next

| Situation | Next |
|-----------|------|
| Stage waiting on transfer | [Handoffs](handoffs.md) |
| Stage waiting on person | [My work](my-work.md) |
| Stage is agent work | [Agents](agents.md) / department board |
| Need tools for a stage | [Capas](capas.md) + department permissions |

## Related

- [How work moves](how-work-moves.md) — Flows vs Handoffs in plain language
- [Data rights](../data-rights.md)
- [Handoffs](handoffs.md)
- [Departments](departments.md)
- [Let Oscar build a solution](oscar.md#let-oscar-build-a-solution)
