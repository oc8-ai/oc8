# Agent batches

A **batch** runs one agent over the rows of a spreadsheet: one run per row,
one result per row, and a file you download at the end. Use it for work that
repeats with different data, such as classifying 400 support requests or
checking a list of invoices.

You find batches on the **Batch** tab of an agent.

## How a batch works

1. **Upload** a CSV or XLSX file. The first row holds the column names.
2. **Write the instruction** for one row. Put `{{ Column name }}` wherever a
   value from the row belongs ("Classify this request: {{ Subject }}").
3. **Define the result columns** the agent has to fill in for each row.
4. **Try on 3 rows**, check the answers, then **Start**.
5. Watch the progress. When the batch ends, **download** the file: your
   original columns, the result columns, a status, an error text and a link to
   each run, in the original row order.

### What the file may contain

| Limit | Value |
|-------|-------|
| File size | 5 MB |
| Data rows | 1,000 |
| Columns | 50 |
| Characters per cell | 2,000 |
| Result columns | 10 |

Only the first worksheet of an XLSX file is read. Empty rows are dropped, and
data that follows 100 or more consecutive empty rows is ignored. A file that
breaks a limit is refused with a message that names the row or column.

### Result columns

Each result column has a name, a short description for the agent and a type:
text, number, yes/no, date or choice (one of up to 20 options you list). The
agent must answer every column, and an answer of the wrong type counts as a
failed attempt. Names must be unique and cannot repeat one of your file's
columns or the fixed columns `Status`, `Error` and `Run`.

## Trying on 3 rows

**Try on 3 rows** rehearses the first three rows (a trial). It uses the real
prompt, skills, knowledge and model, but works like an [agent test](../agent-tests.md):

- Tools that only read really run.
- Anything that would change something is **not executed**; it is recorded as
  simulated and the agent assumes it worked.
- Nobody is asked: where a real run would wait for an approval or a question,
  the trial records what would have been asked.

If you publish a new version of the agent after the trial, you choose whether
to start with the version you tried or with the new one.

## Rows that need a person

During a real batch, a row can need a person: an approval, a question to the
person who started the batch, or a request to connect an account. That row is
**set aside** (shown as *waiting*) and the batch moves on with the next row.
The approval or question is titled "Batch '...', row N" so you can tell the
rows apart; a waiting row's **Answer** opens that approval or question in My
work. When it is answered, the row continues and completes. A running batch
whose remaining rows all wait for a person says so in the batch list.

Rows run one at a time, taking their turn in the agent's queue next to its
other work.

A row is the agent's own work: a team lead cannot hand a row to a team member
(delegating is not offered inside a batch row), because the row's result must
come from its own run.

## Pausing, the token cap and cancelling

- **Pause** stops starting new rows; **Resume** continues.
- The **token cap** limits what the batch may spend. The default is 50,000
  tokens times the number of rows, at least 1,000 and at most 100,000,000. When
  the batch has used the cap, it **pauses** and says so. Raise the cap to
  resume. The tokens of a row that waits for a person count once that row
  ends, so a batch with waiting rows can end slightly above its cap.
- A batch also pauses when its **agent's budget is used up**. The row that hit
  the budget goes back to the queue and runs again later, without using one
  of its attempts; the tokens it used still count. During a trial, the trial
  rows not yet started fail instead. Raise the budget, then resume the batch;
  resuming while the budget is still used up pauses it again. A row waiting
  for a person keeps waiting meanwhile.
- A batch also pauses when the **organisation can't run agents** right now (for
  example because it is suspended or over its limits). It continues on its own
  once the organisation can run agents again.
- **Cancel** ends the batch; rows not yet started stay unstarted.
- A batch ends as **failed** when its agent is archived (rows still open,
  waiting ones too, are skipped), and is **cancelled** when the person who
  created it leaves the organisation.

## Failed rows and retry

A row fails when its run fails, is stopped from outside, or does not give a
valid answer. The other rows are not affected. **Retry failed rows** queues
them again; a row gets **up to 3 attempts** in total. Retrying a batch that has
already finished starts it again and notifies you again when it ends.

## Notification

You get **one notification per batch**, when it ends. Individual rows send no
notification of their own, and batch runs stay off the activity feed. They do
count in costs, budgets and statistics.

## Downloads

Download the results as **XLSX** or **CSV**; the *Run* column links to each
row's run. The agent's **History** tab can show only its batch runs (filter
**Batch**). Cells that start with `=`, `+`,
`-` or `@` are written as text, never as a formula. You can also download the
original file. Every download is written to the audit log.

## Who may do what

A batch runs as the person who started it: their accounts and their reach.
Creating, changing, trying, starting, resuming and retrying a batch are for
the person who created it, and need the right to start the agent's runs.
**Pause** and **Cancel** are also open to anyone who may stop the agent's
runs. People who may see the agent's runs can see and download its batches;
the original file is held in the object store, not in backups (the rows are).
Every change to a batch and every download is written to the audit log.

## What a batch needs

- A **published** agent. A draft cannot run a batch.
- A **built-in runtime**. Claude Code, Codex and plugin runtimes do not support
  batches, because they cannot rehearse safely.

## Cost

Every row is a real agent run, metered to the agent like any other. Use the
trial and the token cap before a large file.

## See also

- [Agents](agents.md)
- [Agent tests](../agent-tests.md)
