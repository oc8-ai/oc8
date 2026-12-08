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
| **Approval** | Asks the approvers of a department a yes/no question. It shows up in [My work](my-work.md) as a card titled `Flow '<name>': ...`. If nobody decides within the expiry (72 hours unless you set 1 to 720), it counts as rejected. | `approved`, `rejected` |

Any stage can also end `skipped`, when its condition is not true.

Agent stages only offer published agents that run on a built-in runtime. The
instruction is a template of at most 2,000 characters once filled in.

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
  not fit, or that reads a stage or result field that does not exist. If a
  condition cannot be checked when the run gets there (for example it
  compares a number with a text), its stage fails with the reason.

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

## What you do here

1. Open **Flows**; create a flow or open an existing one.
2. Add stages: pick the kind, then fill in the handoff, or the agent,
   instruction and result fields, or the department and question. The agent
   list only shows agents you may start yourself: the first 50 by name. Type
   in the search box above it to find others by name; the agent you picked
   stays selected while you search.
3. Say when each stage starts (`after` or `after_all`) and add a condition if
   needed.
4. **Start run.** Fill in the start data. If you may not start one of the
   agents, nothing starts and the message names it.
5. Open the run to follow it live. The **run view** lists every stage with its
   kind, status and result, and links to its agent run or, while it waits,
   its approval card in My work. Once an approval stage is decided, the run
   view shows who approved or rejected it, when, and their note; an expired
   card says nobody decided in time. A decided card is no longer in My work,
   so the run view is where you read the decision. You see these details only
   if you may see the card itself (a seat in its department, or the right to
   view all approvals); otherwise only the stage's status shows.
6. **Cancel run** on a run that should stop: its open handoffs are rejected,
   open approval cards are closed, and agent runs are asked to stop (a run
   waiting for an answer or approval stops too). Completed stages stay. Needs
   permission to manage flows. A cancelled run sends no notification.
7. **Archive** a flow you no longer use: it leaves the list, cannot be started
   again, and its runs still going are cancelled as above. Publishing the flow
   again brings it back.

## Rights

- **Publishing** needs permission to manage flows, plus your own right to start
  every agent used in an agent stage.
- **Starting** needs permission to start runs, plus your right to start every
  agent in the flow. This is checked before anything starts.
- **Agent stages act as the person who started the run**, not as whoever
  published the flow. If that person has since lost the right, the stage
  fails with a readable reason instead of running.
- **Anyone who can view flows sees the results**, including every stage's
  result fields. Do not put in a result field what that audience should not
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
- [Handoffs](handoffs.md)
- [Departments](departments.md)
