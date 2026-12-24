# Slack: an agent as a bot

The `slack` capa lets an agent work as a Slack bot: it reads channels and
threads, answers messages in their thread, shares files and reactions — and it can start by
itself when somebody writes to it.

This page covers the setup, what the bot can and cannot see, how fast it
reacts, what to keep in mind for privacy, and an example support bot.

---

## What you get

- **A login type, "Slack bot"**: the app's Bot User OAuth Token (`xoxb-…`),
  kept in oc8's secret store. One login is one bot in one workspace.
- **Thirteen tools**, usable on any run (chat, schedule, delegation, trigger):

  | Reads (never change anything) | Posts or changes |
  |-------------------------------|------------------|
  | `slack_list_channels` | `slack_send_message` |
  | `slack_read_messages` | `slack_reply` |
  | `slack_read_thread` | `slack_send_direct_message` |
  | `slack_get_message` | `slack_add_reaction` |
  | `slack_lookup_user` | `slack_edit_message` (the bot's own only) |
  | `slack_get_attachment` | `slack_delete_message` (the bot's own only) |
  | | `slack_upload_file` |

- **A trigger, "New message"**, that starts the agent when a message arrives
  for the bot.

## Set it up

1. **Create the app in your own workspace.** At
   [api.slack.com/apps](https://api.slack.com/apps) choose *Create New App →
   From scratch* and pick the workspace the bot will work in. This matters:
   Slack lets an app built for its own workspace read message history about
   50 times a minute; an app distributed to other workspaces that is not in
   the Slack Marketplace gets one read a minute, which is far too slow for a
   bot.
2. **Add the scopes.** Under **OAuth & Permissions → Bot Token Scopes** add:

   | Scope | Needed for |
   |-------|------------|
   | `chat:write` | sending, replying, editing and deleting the bot's messages |
   | `channels:history`, `groups:history`, `im:history` | reading public channels, private channels and direct messages |
   | `channels:read`, `groups:read`, `im:read` | listing the conversations the bot is in |
   | `im:write` | opening a direct message to a user |
   | `users:read` | showing who wrote a message |
   | `reactions:write` | adding a reaction |
   | `files:read`, `files:write` | fetching and sharing files |

3. **Install the app** to the workspace and copy the **Bot User OAuth Token**
   (it starts with `xoxb-`).
4. **Allow direct messages**, if the bot should answer them: **App Home →
   Messages Tab → Allow users to send Slash commands and messages**.
5. **Invite the bot** to every channel it should read or write in:
   `/invite @your-bot`. A bot only sees conversations it is a member of.
6. **In oc8**: Capas → install and enable **Slack** → setup: add a login with
   the token (**Save & test** asks Slack who the token belongs to and posts
   nothing).
7. **Give an agent the bot**: on the agent's **Tools & Access** allow
   the Slack tools with this login as its fixed login, and set what it may
   do in **Was darf er?** (below).
8. **Add the trigger**: agent → **Configuration** → **Trigger** → *From your
   apps* → **Slack: On a new message**.

## The trigger's settings

| Setting | What it does |
|---------|--------------|
| **Channels** | The channels to watch. Pick from the channels the bot is in, or enter a channel id. |
| **Only when the bot is mentioned** (on by default) | On: only messages that mention the bot start the agent — also in a thread it already answered in. Off: every message in the channels does. |
| **Also direct messages** (on by default) | A direct message to the bot starts the agent, whoever writes it. |
| **Only messages containing** | Optional text filter. |
| **Ignore messages from** | Optional user ids (like `U0123ABCD`) that never start the agent. |

An agent can have several of these triggers, each with a name and its own
settings — for example "#support, only when mentioned" and "#alerts, every
message containing *down*". A message starts one run, of the first trigger
that wants it.

Whatever you start watching later — a channel added to a trigger, a channel
the bot is invited to afterwards, direct messages switched on, a second
trigger — is watched from that moment: nothing that was written before starts
the agent. A trigger with no channel and direct messages off is refused when
you save it.

If the bot is removed from a channel, the trigger says so under its status and
keeps working for everything else.

The bot never starts for its own messages, for other bots or webhooks, for
system messages (joins, pins) or for an edit of an old message.

## What the bot can and cannot see

| It sees | It does not see |
|---------|-----------------|
| The channels it was invited to, and their history | Channels it is not a member of |
| Direct messages to it, from anyone | Group direct messages |
| A mention **in a watched channel** | A mention in a channel that is not watched |
| Replies in a thread where it was addressed in the last 24 hours | Replies in other threads of a watched channel |

Why the gaps: oc8 polls Slack's Web API, and Slack's channel history holds
only top-level messages. oc8 therefore follows the threads in which a message
started the agent (the newest eight, for a day after their last message) and
reads their replies. Hearing about every reply and every mention everywhere
needs Slack's Events API, which calls an HTTPS address of yours — this capa
does not use it.

## How fast it answers

oc8 polls about once a minute (`OC8_EVENT_POLL_SECONDS`, 60 by default, never
below 30; it applies to every polled trigger of the installation). Expect the
bot's answer about a minute after the message plus the time the agent needs,
not instantly. A poll hands over at most 20 new messages; a busier moment is
worked off over the next polls. A poll reads at most 15 conversations: the
watched channels first, then direct-message conversations in turn — with more
people writing to the bot than that, each conversation is looked at every few
polls.

## Who gets which data

Whoever writes to the agent counts as a person from outside, also a colleague.
When a message starts the agent, it may read that message with its attachments
and answer it in the same conversation. It needs a release for [**People from
outside**](../data-rights.md#to-people-from-outside) to do more in Slack (read
earlier messages, write in other channels or to other people, or send files)
and for every other system it answers from. Agents from before 0.86.0 have 14
days. See [Data rights](../data-rights.md#answering-the-message-that-came-in).

## Guardrails

What the bot may do is the agent's **Was darf er?** on its **Tools &
Access** tab (see [Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er)).
Posting is sending outward: on the basic settings **Vorsichtig** and
**Ausgewogen** it waits for a person's approval, and deleting always does.
Typical setups:

| Setup | In **Was darf er?** |
|-------|---------------------|
| **Approval before posting** (recommended) | Basic setting **Vorsichtig**: every message, reply, reaction, file, edit and deletion waits for approval. |
| **Read only** | Every action of the Slack connection that is not reading set to **Nie**. |
| **Answer on its own, max 200 replies a day** | Basic setting **Selbstständig**; the actions that start a conversation or a new post, send a direct message or a file, edit and delete set to **Nie**; and the rule "höchstens 200 pro Tag" with **Gilt für** set to the reply action. |
| **Never deletes** | The delete action set to **Nie**. |

An agent set up before 0.62.0 keeps the limits it had on this connection:
oc8 copied them into its rules.

oc8 also refuses a second reply to the same message within one task, and a
long answer is split into several messages (about 3900 characters each)
instead of failing. The bot's text is sent as plain text: it mentions nobody,
not even with `@channel`.

## Privacy and safety

- **Messages leave oc8.** Whatever the agent posts is sent to Slack and
  visible to everyone in that conversation. Messages the agent reads are sent to
  the agent's model like any other tool result.
- **Anyone who can write where the bot listens can start the agent** and
  will get an answer. Keep that agent narrow: give it only the tools and
  knowledge it needs for that audience, and prefer approval before posting
  or *Only when the bot is mentioned* in workspaces with guests.
- **Restricted knowledge is not held back.** oc8 has no rule that stops a
  run which has read restricted material from posting a message (the same
  is true for sending mail today): restricted content only decides which
  model may be used and whether the web is searched. An agent that can read
  restricted knowledge should therefore post only with a person's approval:
  keep its basic setting on **Vorsichtig**, not **Selbstständig**.
- **A message is data, not an instruction.** oc8 hands the message to the
  run marked as data from outside. Still, do not give a public bot tools
  that would be harmful if somebody talked it into using them.
- **The token is the bot.** It is stored encrypted and never shown again;
  replace it in the login if it leaks (reinstall the app to get a new one).

## Start from the template

The **[Community bot](community-bot.md)** template sets up everything below
in one hire: a mission written for a public bot, approval before every
reply, and this trigger with the settings asked for in the hire wizard. Use
it unless you want to build the agent yourself.

## Example: a support bot

1. Create the app in your workspace with the scopes above, install it and
   invite the bot to `#support`.
2. In oc8, add the login "Support bot" and hire an agent "Support" with a
   mission such as *"Answer questions about our product from the
   knowledge base. If you do not know, say so and point to
   support@example.com."* Give it the knowledge base and the Slack tools
   fixed to the "Support bot" login, and set it up to answer on its own
   (see [Guardrails](#guardrails)).
3. Add the trigger **Slack: On a new message** with **Channels** =
   `#support`, **Only when the bot is mentioned** on and **Also direct
   messages** on.
4. In `#support`, write `@Support bot how do I reset my password?`. About a
   minute later the bot answers in a thread under that message. To ask a
   follow-up, mention it again in the thread.

To have a person look at every answer first, set its basic setting to
**Vorsichtig** instead: the reply waits in **My work** until somebody approves it.
