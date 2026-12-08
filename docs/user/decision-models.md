# Decision models

For **org admins** who set up models, and for anyone who gives a trigger a
condition. Operators: the server side (approving local servers, limits) is in
[Deploy — Decision models](../DEPLOY.md#decision-models).

## What a decision model is

A decision model does not write text. You give it a piece of text and short
questions, and it answers each one with a fixed value and how sure it is:

- **yes/no** — for example "Is this mail an order?";
- **choice** — one of the options given;
- **score** — a level on a scale, such as 1 to 5.

It answers in well under a second and costs a fraction of an LLM call. On
its own it is less accurate than a strong LLM, so oc8 uses it in a
**cascade**: an answer it is sure of counts; when it is unsure (below a
confidence of 0.8 by default), an LLM is asked the same question and its
answer counts.

oc8 uses a decision model for:

- **Trigger conditions** — "Only start if …" on a trigger
  ([Agents — Trigger conditions](ui/agents.md#trigger-conditions));
- **Auto models** — judging how hard a chat turn is, to pick the fast,
  balanced or strong tier (below).

You do not need one. Without a decision model, a trigger condition is
answered by the agent's own model, and Auto keeps its built-in keyword
rules.

## Adding one

On **Models**, choose **Add provider**, then one of:

| Provider | What you need |
|----------|---------------|
| **TypeSafe Jev (decision model)** | A TypeSafe API key of your organisation. A cloud service at `api.typesafe.ai`. |
| **Self-hosted decision model (Laya)** | The address of a server your organisation runs that speaks Jev's API, such as Laya. An API key only if the server asks for one. |

Give the model's name (for Jev, for example `jev-latest`; for Laya, for
example `laya-auto`) and save. The model list shows its capability as
**Decision**. A decision model is never offered for chats, agents, the
Copilot or the tiers of an Auto model.

### Use this model for decisions

Only one decision model is used at a time: the one with **Use this model for
decisions** ticked. **Add provider** ticks it for you when your organisation
has no decision model in use yet; a model you create with **New model** is
never ticked by itself. Tick another to switch. Untick it and oc8 works as
if there were none.

## Cloud or local

A decision model is **cloud** unless an **org admin** marks it **local**.
That matters for restricted content: it never goes to a cloud decision
model. With restricted content a local decision model answers, otherwise a
local LLM; if there is neither, the question goes unanswered — a trigger
then simply starts its run, and Auto uses its keyword rules.

The same holds for a trigger condition of an agent that runs on a local
model: the event's description stays on your network, like the run's own
task, so a local decision model or the local LLM judges it. Without either,
the condition is not checked — it fails open, and the run starts.

*Local* only counts for a server on your own network that your platform
operator has approved for it (`OC8_DECISION_LOCAL_ENDPOINTS`). oc8 checks
that when you save and again on every call; marking a cloud address local
is refused. If saving fails with a message about the address, ask your
operator. Changing the locality is recorded in the audit log, and the model
shows its locality on **Models**.

## Your data

A decision model reads the text it is asked about:

- for a trigger condition, the condition and the event's short description
  (the same one the run gets), never attachments;
- for Auto, the message the person wrote in that turn.

**TypeSafe is a US company and Jev a cloud service.** Before you add it,
check with whoever handles data protection in your organisation, as for any
US-hosted LLM: its terms, where it processes data, and — in the EU — your
basis for transferring personal data. A self-hosted model keeps the text on
your own network.

oc8 does not store that text again: each decision writes one audit entry
(category *decision*) with what it was for, the answers and how sure they
were, which model answered and whether an LLM stepped in. Decisions are
metered on [Costs](ui/costs.md) and count against budgets like any model.

## Auto models

With a decision model, an Auto model can let it score how much reasoning a
turn needs (1–2 fast, 3 balanced, 4–5 strong) instead of looking for
keywords. Attachments and images still count as before: the tier never goes
below what they alone would choose. If the decision model is unsure, slow
(it gets 4 seconds, 1.5 while comparing, see below) or unavailable, the keyword rules decide — Auto never
asks an LLM for this.

**Compare first.** On each Auto model, **Compare decision-model routing
before using it** is on by default. While it is on, the keyword rules still
pick the tier and the decision model's choice is only recorded next to it,
in the audit log (*model_router* / *auto_route*: `decision_would_tier`
beside the tier actually used). The decision model is asked once per run,
not on every step. Compare the two over some days; when you trust the
decision model, turn the setting off and it picks the tier.

## Good to know

- A condition **fails open**: unsure, an error, no model or no time left
  means the run starts. It filters work; it never protects anything.
- The confidence threshold (0.8 by default) can be set per purpose under
  **Models → Decision thresholds**: one for trigger conditions, one for
  Auto mode, each from 0.5 to 0.99. Leave a field empty to go back to the
  default. Org admins (who may manage models) can change it, and each change
  is in the audit log (*admin* / *organization.settings.updated*).
- The Jev and Laya connections were built from the providers' published
  descriptions and have not yet been checked against the live services:
  how sure a score answer really is, whether every answer brings a
  probability per option, and how calls are billed are unconfirmed. Compare
  oc8's figures on Costs with the provider's invoice at first.
- When a decision is cut off by its time limit while the LLM is answering,
  that LLM call's tokens are not counted on Costs.
- A condition check cut off by the screening time budget leaves no
  *decision* audit entry; the run simply starts.
- When Auto cuts off a decision model that is too slow (after 4 seconds,
  1.5 while comparing), the audit log records the decision as timed out, but
  that call is not counted on Costs.

## Related

- [Models](ui/models.md)
- [Agents — Trigger conditions](ui/agents.md#trigger-conditions)
- [Governance and approvals](governance-and-approvals.md)
