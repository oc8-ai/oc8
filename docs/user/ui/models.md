# Models

**Route:** `/models` · **Settings** section

## What it is

Where you register **LLM providers** and model configs agents can use
(Anthropic, OpenAI, Ollama, …), including pricing metadata for [Costs](costs.md).

## What it is for

- Register LLM providers and model configs agents can use
- Usually done **once** — often already handled in the [Welcome wizard](welcome.md)
- Adjust later for cost ([Costs](costs.md)) or different agents

You only need this screen before an agent **runs** — not to install oc8 itself.

## Where you are in the flow

```text
★ Models configured → assign on Agents → runs consume tokens → Costs
```

Without a model, agents cannot usefully run. This is early setup (also linked
from the welcome / pilot checklist).

## What you do here

1. Add a provider (API key via env or UI, depending on deployment).
2. Declare / select models.
3. On each [Agent](agents.md), pick the model config.
4. Prefer cheaper models for pilots; tighten later.

## Speech models

A model of an OpenAI or OpenAI-compatible provider can have the **Capability**
**Speech to text** (dictation) or **Text to speech** (reading answers aloud)
instead of **Chat**. A speech model is never offered for chats, agents, the
Copilot or the auto tiers; the list shows its capability where a chat model
has its chat switch. Pick it under Settings → **Speech** (see
[Settings](settings-general.md#speech)). Reading an answer with restricted
content aloud needs a read-aloud model whose locality is local.

## Decision models

A decision model answers short yes/no, choice and score questions instead
of writing text — for example whether an incoming mail meets a trigger's
condition. Add one with **Add provider**: **TypeSafe Jev (decision model)**
with your TypeSafe key, or **Self-hosted decision model (Laya)** with the
address of a server your organisation runs. The list shows its capability
**Decision**; it is never offered for chats, agents, the Copilot or the
auto tiers. **Use this model for decisions** picks the one oc8 uses: **Add
provider** ticks it when no decision model is in use yet; **New model**
never ticks it by itself. Only org admins can mark one *local*, and
*local* only counts on a server your platform operator has approved. See
[Decision models](../decision-models.md).

**Decision thresholds**, below the list, set how sure a decision must be to
count, per purpose: trigger conditions and Auto mode, each from 0.5 to 0.99
(default 0.8). An empty field is the default; **Reset** empties it. Only org
admins can change them.

## Where work goes next

| Goal | Next |
|------|------|
| Run an agent | [Agents](agents.md) |
| Local model without cloud keys | Ollama profile — [Quickstart](../quickstart.md) |
| Watch spend | [Costs](costs.md) |

## Related

- [Credentials](credentials.md) (secrets for tools — different from model keys)
- [Quickstart](../quickstart.md)
