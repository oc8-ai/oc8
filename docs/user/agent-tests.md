# Agent tests

When you change an agent (its prompt, skills, tools, model), nothing tells you
that it got worse. **Agent tests** let you keep a set of examples for an agent,
run them before you publish, and see which ones still work.

## Test cases

A **test case** is one example:

- **Title** — a short name.
- **Input** — the task or question you would give the agent.
- **Expectation** — what a good outcome looks like, in plain language,
  including which tools it should or must not use ("looks up the invoice, does
  not send a reminder because it is only 12 days overdue").

Each agent holds at most **50** active cases. You find them on the agent's
**Tests** tab. Archiving a case removes it from the list and from future runs;
earlier results stay.

## What a test run does

**Run all** starts one **rehearsal** of the agent per case, using the agent's
real prompt, skills, knowledge and model. A judge model then reads the answer
and the tool calls and decides **passed** or **failed** against your
expectation, with a one- or two-sentence reason. A run that crashes counts as
**error**.

A rehearsal is safe by design:

- Tools that only **read** (searching, looking something up in a connected
  system, reading knowledge or files) really run.
- Anything that would **change something** — sending a message, writing in a
  connected system, saving to memory, delegating, handing off — is **not
  executed**. It is recorded, marked *simulated* in the details, and the agent
  is told to assume it worked. A tool oc8 cannot classify as read-only counts
  as a change.
- A rehearsal never waits for a person. Where a real run would ask for an
  approval, ask you a question, ask to open a website or ask you to connect an
  account, the test records what would have been asked and the agent carries on.
- Rehearsals do not appear in run history, statistics or feedback counts, and
  trigger no notifications, messages or learning.

A rehearsal runs as the person who started it. Your **personal** connections
(your own sign-in or login for a system) are used only for cases whose
**input and expectation were both last written by you**, the person who starts
the tests. If a colleague changes the input or the expectation of your case,
it no longer uses your accounts until you have rewritten that field yourself;
changing the title changes nothing. What counts is the case as it was when its
test run started: editing it while the tests run changes neither this nor what
the judge grades against. In any other case, a tool that needs your personal
account does not run: the test records that it would have needed a connected
account, and the agent carries on. This way a colleague's case cannot read
your mailbox or act through your login. Connections the agent uses through a
shared or service account work in every case, and so does an account someone
bound to the agent for everyone: that account answers any person who uses the
agent, so it answers test runs too.

Tests check **the agent's configuration**: prompt, skills assigned, tools,
model and settings. They do not cover what is inside a skill's files or in the
knowledge base. Tests run on the draft you see (a snapshot taken when the suite
starts, so editing while it runs does not change the result).

**Cost:** every case is a real agent run plus one judge call, metered to the
agent like any other run. The tab shows the tokens a suite used. Only one suite
runs per agent at a time, one case after the other, and a suite that hangs for
more than 30 minutes is marked failed.

**Test runs share the agent's queue.** An agent works on one run at a time,
and a test run takes its turn in the same queue as real work (chats, triggers,
delegations). While a suite runs, a real request to the agent may wait until
the current test case has finished. Run tests when a short delay does not
matter.

## Warn or block

Under **If tests fail when publishing**, each agent has a gate:

| Gate | Effect when publishing |
|------|------------------------|
| **Warn** (default) | Publishing is never refused. The publish bar shows the draft's result ("Tests: 8/9 passed", "Draft not tested yet", "Tests running...") with a warning when it is failing or missing. After publishing, a suite is run against the new version if the draft had not been tested. |
| **Block** | Publishing is refused unless the exact draft you publish was tested and **every case that is active right now passed**. The publish button is disabled with the reason and a **Run tests** button. If the check itself fails, publishing is refused too. |

Version history shows a small pass/fail badge per version. The gate covers
publishes a person makes, including Copilot edits you apply. Publishes oc8
makes itself (a department's tool changes, Assistant sync, installing a capa)
and **rollbacks** are never refused and show "not tested".

### Who may switch the gate

Switching the gate needs the right **Set the test gate**
(`agent_test_gate:manage`). Department managers and admins have it, and the
owner of a personal agent has it for their own agent. It cannot be delegated.

While the gate is on **Block**, editing or archiving a case needs the same
right, so the people the gate applies to cannot quietly remove the failing
case. Adding a case is open to everyone who may edit the agent. Every gate
change is written to the audit log as `agent.test_gate_changed`; cases and
suite starts are audited too.

## Who sees what

Everyone who may see the agent sees the cases, the verdicts and the counts.
The agent's **answer**, its **tool results** and the judge's **reason** are
shown only to people who may see that agent's runs; others see the verdict and
a note that details need that right.

## Use a bad answer as a test case

On your **own** thumbs-down in your own chat, people who may edit the agent
see **Use as test case**. It opens the case form with your message as the
input. The expectation starts empty: write what the agent should have done.
Nothing is saved until you confirm. There is no list of other people's feedback.

## Runtimes without tests

Tests need a runtime that can rehearse safely. The built-in in-process and
isolated runtimes can. For Claude Code, Codex and plugin runtimes the Tests tab
says **Tests are not available for this runtime**, no suite can start, and the
gate does nothing (warn and block alike). This holds even for a plugin runtime
that says it supports tests.

## See also

- [Agents](ui/agents.md)
- [Governance and approvals](governance-and-approvals.md)
