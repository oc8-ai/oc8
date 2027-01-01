# WhatsApp: an agent that answers your customers

The `whatsapp` capa lets an agent answer the customers who write to your
business number on WhatsApp. It runs on Meta's official WhatsApp Business
Cloud API: a new customer message starts the agent, which can reply with text
and files, react, mark messages read, send approved templates and fetch the
files customers send.

This is not the same as the `whatsapp_approvals` capa, which delivers oc8's
approval requests to your own staff. See
[Existing `whatsapp_approvals` installs](#existing-whatsapp_approvals-installs).

---

## Set it up

The customer number needs **its own Meta app**, with its own app secret. A
Meta app has only one webhook, so it cannot be the app `whatsapp_approvals`
uses.

1. In Meta for Developers create an app of type **Business** and add the
   **WhatsApp** product. Add the business number under *WhatsApp → API Setup*.
2. In Meta Business Settings create a **system user**, give it the app and the
   WhatsApp Business Account, and generate a permanent token with the
   `whatsapp_business_messaging` and `whatsapp_business_management`
   permissions.
3. In oc8 open **Capas → WhatsApp → Set up** and save a login with the phone
   number ID, the WhatsApp Business Account ID, the token, the **app secret**
   (*App settings → Basic*) and a **verify token**. Choose the verify token
   yourself: a long random string.
4. In Meta, under *WhatsApp → Configuration*, set the callback URL to

   ```text
   https://<oc8 host>/api/v1/events/whatsapp/webhook/<organisation id>
   ```

   and enter the **same verify token** you saved in oc8. Then subscribe the
   webhook field **`messages`**.
5. Give an agent the capa's tools (Agents → Tools & Access) and a trigger
   **On a new WhatsApp message**.

One login is one business number. Each organisation keeps its own.

**Handshake lockout.** Repeated wrong verify-token attempts or forged calls
can temporarily lock the organisation's webhook handshake. While it is
locked, the handshake is answered with **429 Too Many Requests**; the lock
lasts **60 seconds**. If Meta's *Verify and save* fails that way, wait a
minute and try again.

## What the agent can do

| Tool | What it does |
|------|--------------|
| `whatsapp_send_message` | Reply with text and files |
| `whatsapp_send_template` | Send an approved template |
| `whatsapp_react` | React to a message |
| `whatsapp_mark_read` | Mark a message read |
| `whatsapp_get_media` | Fetch a file a customer sent, including voice notes |
| `whatsapp_list_templates` | List the approved templates |

## The 24-hour window and templates

WhatsApp lets a business write freely only **within 24 hours of the
customer's last message**. After that, and to write to a customer first, only
an **approved template** works (`whatsapp_send_template`). Templates are
created and approved in Meta; the agent lists them with
`whatsapp_list_templates`. A tap on a template's quick-reply button reaches
the trigger as a "Button or list reply".

## Presets

Four presets say what the agent may do alone:

| Preset | Behaviour |
|--------|-----------|
| **Approval before replying** (recommended) | Reads freely. Every message, template and reaction to a customer waits for a person's approval. |
| **Answer on its own, templates with approval** | Replies, reactions and read receipts run without approval, up to 500 `send_message` calls a day per agent (the count resets at 00:00 UTC). Templates wait for approval. The cap is adjustable. |
| **Answer on its own, never templates** | As above, but the agent can never send a template, so it never writes first. Same adjustable 500 a day. |
| **Read only** | Lists templates and fetches files; sends nothing. |

The basic setting **Selbstständig** behaves the same way for this capa:
replies run free, templates need approval. oc8 proposes that as a visible
rule you can keep or delete.

Anyone who writes to the number is answered, and the agent may tell them
what it knows: keep the agent's mission and knowledge to what you want
customers to hear.

## Who gets which data

Whoever writes to the agent counts as a person from outside, also a colleague.
When a message starts the agent, it may read that message with its attachments
and answer it in the same conversation. It needs a release for [**People from
outside**](../data-rights.md#to-people-from-outside) to do more in WhatsApp
(send files or templates, or write to other numbers) and for every other system
it answers from. Agents from before 0.86.0 have 14 days. See [Data
rights](../data-rights.md#answering-the-message-that-came-in).

## Approvals hold the conversation

While a reply waits for approval, **that customer's conversation is held**
until someone decides; there is no time limit. Other customers continue
normally.

After a decision, the customer's next message is normally picked up as soon
as the held reply's run ends; if that hand-over is missed, a follow-up
message can take a few minutes to be picked up after an approval.

## Ordering and memory

- Messages that arrive while the customer's run is still queued are **folded
  into that run**, and **one run per customer runs at a time**, so replies
  stay in order.
- The agent sees the **last 20 messages** of the conversation. They are kept
  **30 days**; change that with `conversation_log_retention_days` (environment
  variable `OC8_CONVERSATION_LOG_RETENTION_DAYS`).
- The **run records are not covered by that 30-day limit.** A run keeps the
  customer's message in its task and transcript (`agent_run.context`), the
  reply text in its tool calls, and the arguments of each approval card, for
  as long as the run itself exists -- until the run is deleted.
- Evidence retention (*Pruning run evidence* in [DEPLOY](../../DEPLOY.md))
  only trims the on-disk **session archive** of runs, and only runs when both
  `OC8_EVIDENCE_SWEEP_ENABLED=true` and `OC8_EVIDENCE_RETENTION_DAYS` are set
  (it is off by default). It does **not** remove the run records above.

## Voice notes

Voice notes are **not transcribed**. The run is told a voice message
arrived, and the agent can fetch it as audio with `whatsapp_get_media`.

## Several agents on one number

Several agents can listen on the same number, but **each of them may reply**:
the customer would get several answers. Give a number to one agent, or filter
the triggers (message types, text, ignored senders) so they do not overlap.

## Existing `whatsapp_approvals` installs

`whatsapp_approvals` now verifies Meta's signature and answers Meta's
webhook check. If you already use it, open its setup and enter the Meta
**App secret** (it was never stored before, so signed deliveries were
refused) and a **verify token**, choose the **Highest allowed
confidentiality** (until you do, it is *public* and only a hint arrives; see
[what may be shown](../governance-and-approvals.md#approval-channels)), then set the callback of that Meta app to
`https://<oc8 host>/api/v1/channels/whatsapp/webhook/<organisation id>`. The
approvals channel ignores deliveries addressed to any other phone number.
