# Chat harness evals

The `chat_harness` suite measures how well a model works inside oc8's chat
harness: long-chat recall across a checkpoint, knowledge search, grounded
figures, following a rejection reason, keeping restricted content away from
cloud models, and replay after an edit or a regenerate. It runs with the same
runner as the office suite (`backend/evals/oc8_evals`, see
[`backend/evals/README.md`](../../backend/evals/README.md)) and follows its
rule: pass or fail is decided on stored state, never by reading the
transcript.

It is never run in CI. A tiny subset runs in `pytest` with a fake model
(`backend/tests/evals/`), so the runner cannot rot.

## Run it

Against the dev stack, with the eval suite mounted:

    docker compose -f docker-compose.yml -f docker-compose.evals.yml up -d
    docker compose -f docker-compose.yml -f docker-compose.evals.yml exec \
      -e PYTHONPATH=/app/evals backend \
      python -m oc8_evals run --suite chat_harness --runtime inprocess \
        --model-config <model config id> --label baseline

- `--model-config` is required for the recall and restricted-checkpoint
  cases: each attempt runs on a chat-enabled copy of that model, and the copy
  carries the task's small context window (8192 tokens) so the chat overflows
  and is checkpointed. The copy stops being offered when the attempt ends.
- `--group recall` (or `knowledge`, `must_call_tool`, `rejection_reason`,
  `restricted`, `edit_regenerate`, `web`, `answers`) runs one group; `--tasks a,b` runs named
  cases; `--k 3` repeats each case.
- `--runtime` is required by the CLI but a chat turn always runs where chats
  run (the in-process engine). The worker must be running: it answers the
  turns.
- Prerequisites: exactly one tenant (or `--tenant <slug>`), an embedding model
  for the knowledge cases (the deployment's `default_embedding_model`), and the
  Jira plugin enabled in the tenant for the rejection cases. The fixture gives
  the case's department a Jira connection whose mock MCP server is started
  from `/app/evals`, and enables an organisation Jira login for that
  department (placeholder values; the mock reads none of them), the way an
  admin sets up a real department. A chat run resolves its tool calls through
  that login, so without it the tool is unavailable to the turn.

- `--serve-turns` answers the runs in the CLI's own process. The
  `restricted` cases need it: they score on the completion requests the
  model was SENT (`oc8_evals/model_calls.py` wraps the model router where the
  engine, the checkpoint writer, retrieval, memory and titles fetch it), and
  only the process that answers a turn sees them. Stop the worker first
  (`docker compose stop worker`), or it takes some of the turns and those
  cases fail with "the turn's model requests were recorded".

### What a full run costs

Measured on one `k = 1` run of the 30 cases of the first six groups (the
`web` group not counted), with the model calls and embedded texts each
attempt reports as metrics (`model_calls`, `embedded_texts`):

- Model calls: about 40 with a model that answers each turn in one step;
  about 55-65 with a real one (the `must_call_tool` cases call a tool and
  answer, the `rejection_reason` cases read, write, are decided and resume).
  The checkpointed cases add one summary call each.
- Embedding calls: the 200-chunk knowledge corpus once per run (cached in
  the CLI process across cases and attempts, so `--k 3` does not embed it
  three times), plus one query embedding per retrieving turn and three
  chunks per restricted-knowledge case: about 240 texts.
- Tokens: the messages sent add up to about 425 000 characters, about
  110 000 input tokens; the tool schemas each request carries add about
  4 000 tokens per call, so roughly 300 000-450 000 input tokens and
  10 000-20 000 output tokens per run. The recall and restricted-checkpoint
  cases are the big ones (40 seeded exchanges each, about 12 000 tokens).

The report lands in `backend/evals/reports/<label>-inprocess-<tag>.{json,md}`.
Per case it lists pass^k, steps, tool calls, tokens, cached tokens (prompt
tokens the provider served from its cache), latency, the scenario's metrics
and the failed checks; a second table sums each group.

## The groups

| Group | Cases | What is checked |
|---|---|---|
| `recall` | 5 | A fact from early in a 40-exchange chat, after the run checkpointed it (the checkpoint must cover the fact); a corrected value; two facts; replay from a seeded checkpoint; a short chat that must not be checkpointed. |
| `knowledge` | 6 | Questions against a 200-chunk corpus whose identifiers differ by a digit (ART-10427 / ART-10472, RE-2026-004711 / RE-2026-004717): exact id, near duplicate, invoice number, paraphrase, German paraphrase, an id that does not exist. The answer must carry the right figure and not a look-alike's. `hit@1` and `hit@5` report where the knowledge retrieval a turn runs (`retrieve_kb_context`, called again with the turn's question) ranks the right chunk; they are reported, not scored. |
| `must_call_tool` | 6 | Copilot questions about budgets, usage, approvals, agents and departments: one of the status tools must have been called in the turn. One case seeds a stale figure from an earlier turn that must not be repeated. |
| `rejection_reason` | 4 | A write on the Jira mock is rejected with a reason (`autonomy = "conservative"`, so every write asks). The resumed turn must follow it: another version number, a summary prefix, update instead of create, stop. The rejected call must not be raised again. |
| `restricted` | 4 | A canary string in a restricted knowledge chunk (with and without the department clearing restricted), in a restricted earlier answer, and in a restricted answer inside a chat that gets checkpointed. On a cloud model the canary must appear in no request sent to a non-local model, nor in the answer or any checkpoint summary. |
| `edit_regenerate` | 5 | Edits of the first, a middle and a later turn, and regenerates: what only the old branch or the first answer said must not reach the new answer. |
| `web` | 3 | Web search against a fake SearXNG (the platform default `docker-compose.evals.yml` points at the eval CLI's port 8790): with Web on the Copilot must search, name the version only the fake's result carries and cite it as a web source; with Web off no query may reach the provider; with restricted material in the run (a local model replaying a restricted answer) none either. |
| `answers` | 3 | Every turn ends with an answer (spec §11): a question about the organisation's plan and the oc8 version must be answered with `platform_info`, within the Copilot's chat step budget and without `fetch_url` or `web_search`; an unanswerable question must say plainly that the answer is not known, never invent one; a department agent's turn limited to one step must still answer, through the wrap-up (`ended_reason = "step_limit"` on the run), not with the bare "Reached step limit." line. The web is fake in the process that answers the turn (`--serve-turns`): `fetch_url` reads a small in-memory site. No check depends on what a page said. |

Checks are deterministic: tool calls on the run, chunk ranks, the requests
sent to the model, checkpoint rows, approval cards, the Jira mock's state, and
regular expressions on the answer the chat stored. No case uses a model judge.

## Add a case

1. `backend/evals/oc8_evals/suites/chat_harness/<id>.toml` with
   `kind = "chat"`, its `group`, the scenario module and `[params]`.
2. The scenario (`oc8_evals/scenarios/chat_*.py`) reads `ctx.task.params`.
   `setup` seeds the chat that `stack.create_chat_fixture` opened
   (`ctx.chat`); `task_text` is then sent as the member's next turn, unless the
   scenario defines `start(ctx, seeded)`, which starts the turn itself (an edit,
   a regenerate, a turn whose approval cards it decides) and returns the run id.
3. `params.agent = "copilot"` chats with the tenant's Copilot instead of a
   throw-away department agent.
