# Discord: an agent as a bot

The `discord` capa lets an agent work as a Discord bot: it reads channels and
threads, answers messages, sends files and reactions — and it can start by
itself when somebody writes to it.

This page covers the setup, what the bot can and cannot see, how fast it
reacts, what to keep in mind for privacy, and an example support bot.

---

## What you get

- **A login type, "Discord bot"**: the bot's token, kept in oc8's secret
  store. One login is one bot.
- **Thirteen tools**, usable on any run (chat, schedule, delegation, trigger):

  | Reads (never change anything) | Posts or changes |
  |-------------------------------|------------------|
  | `discord_list_channels` | `discord_send_message` |
  | `discord_read_messages` | `discord_reply` |
  | `discord_read_thread` | `discord_send_direct_message` |
  | `discord_get_message` | `discord_add_reaction` |
  | `discord_lookup_user` | `discord_edit_message` (the bot's own only) |
  | `discord_get_attachment` | `discord_delete_message` (the bot's own only) |
  | | `discord_upload_file` |

- **A trigger, "New message"**, that starts the agent when a message arrives
  for the bot.

## Set it up

1. **Create the bot.** In the [Discord Developer Portal](https://discord.com/developers/applications)
   create an application, open **Bot** and copy the token (**Reset Token**).
2. **Decide about message text.** Still under **Bot**, switch on the
   **Message Content intent** if the agent should read messages that do not
   mention it. Without it Discord gives a bot the text of direct messages and
   of messages that mention it, and nothing else — enough for a bot that
   only answers when it is addressed.
3. **Invite the bot to your server.** Under **OAuth2** build an invite link
   with the scope `bot` and these permissions: View Channels, Send Messages,
   Send Messages in Threads, Read Message History, Add Reactions, Attach
   Files. Open the link and pick the server.
4. **In oc8**: Capas → install and enable **Discord** → setup: add a login
   with the token (**Save & test** asks Discord who the token belongs to and
   posts nothing).
5. **Give an agent the bot**: on the agent's **Tools & Access** allow
   the Discord tools with this login as its fixed login, and set what it may
   do in **Was darf er?** (below).
6. **Add the trigger**: agent → **Configuration** → **Trigger** → *From your
   apps* → **Discord: On a new message**.

## The trigger's settings

| Setting | What it does |
|---------|--------------|
| **Channels** | The channels to watch, with the active threads under them. Pick from the list the bot can see, or enter a channel id. |
| **Only when the bot is mentioned** (on by default) | On: only messages that mention the bot start the agent. Off: every message in the channels does — this needs the Message Content intent. |
| **Direct messages from** | User ids whose direct messages to the bot start the agent. |
| **Only messages containing** | Optional text filter. |
| **Ignore messages from** | Optional user ids that never start the agent. |

An agent can have several of these triggers, each with a name and its own
settings — for example "#support, only when mentioned" and "#alerts, every
message containing *down*". A message starts one run, of the first trigger
that wants it.

Whatever you start watching later — a channel added to a trigger, a user
newly named, a second trigger — is watched from that moment: nothing that was
written before starts the agent. The one exception is a thread opened in a
watched channel: it is read from its first message, so a question that opens a
thread is answered. A trigger that names neither a channel nor a user is
refused when you save it.

If the bot is removed from a server or loses a channel, the trigger says so
under its status ("no access to server …") and keeps working for everything
else.

The bot never starts for its own messages, for other bots or webhooks, for
system messages (joins, pins) or for an edit of an old message.

## What the bot can and cannot see

| It sees | It does not see |
|---------|-----------------|
| The channels its role may view, and their history | Channels it has no access to |
| Threads under a watched channel while they are active | Archived threads, unless you read one with a tool |
| Direct messages **from the users you named** in the trigger | Direct messages from anybody else |
| A mention **in a watched channel** | A mention in a channel that is not watched |
| Message text of mentions and direct messages; all text with the Message Content intent | The text of other messages without that intent |

The two gaps in the right column come from how oc8 asks Discord: it polls
Discord's HTTP API. Discord tells a bot about a new direct-message partner or
a mention somewhere else only over its Gateway, a connection held open, which
this capa does not use.

## How fast it answers

oc8 polls about once a minute (`OC8_EVENT_POLL_SECONDS`, 60 by default, never
below 30; it applies to every polled trigger of the installation). Expect the
bot's answer about a minute after the message plus the time the agent needs,
not instantly. A poll hands over at most 20 new messages; a busier moment is
worked off over the next polls.

## Who gets which data

Whoever writes to the agent counts as a person from outside, also a colleague.
When a message starts the agent, it may read that message with its attachments
and answer it in the same conversation. It needs a release for [**People from
outside**](../data-rights.md#to-people-from-outside) to do more in Discord
(read earlier messages, write in other channels or to other people, or send
files) and for every other system it answers from. Agents from before 0.86.0
have 14 days. See [Data
rights](../data-rights.md#answering-the-message-that-came-in).

## Guardrails

What the bot may do is the agent's **Was darf er?** on its **Tools &
Access** tab (see [Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er)).
Posting is sending outward: on the basic settings **Vorsichtig** and
**Ausgewogen** it waits for a person's approval, and deleting always does.
Typical setups:

| Setup | In **Was darf er?** |
|-------|---------------------|
| **Approval before posting** (recommended) | Basic setting **Vorsichtig**: every message, reply, reaction, file, edit and deletion waits for approval. |
| **Read only** | Every action of the Discord connection that is not reading set to **Nie**. |
| **Answer on its own, max 200 replies a day** | Basic setting **Selbstständig**; the actions that start a conversation or a new post, send a direct message or a file, edit and delete set to **Nie**; and the rule "höchstens 200 pro Tag" with **Gilt für** set to the reply action. |
| **Never deletes** | The delete action set to **Nie**. |

An agent set up before 0.62.0 keeps the limits it had on this connection:
oc8 copied them into its rules.

oc8 also refuses a second reply to the same message within one task, and a
long answer is split into several messages (Discord allows 2000 characters
each) instead of failing. The bot only ever pings users — never `@everyone`,
`@here` or a role, whatever its text says. A reply pings nobody but the author
of the message it answers, even when its text names other members.

## Privacy and safety

- **Messages leave oc8.** Whatever the agent posts is sent to Discord and
  visible to everyone in that channel. Messages the agent reads are sent to
  the agent's model like any other tool result.
- **Anyone who can write where the bot listens can start the agent** and
  will get an answer. Keep that agent narrow: give it only the tools and
  knowledge it needs for that audience, and prefer approval before posting
  or *Only when the bot is mentioned* on servers with outsiders.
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
  replace it in the login if it leaks (**Reset Token** in the portal).

## Start from the template

The **[Community bot](community-bot.md)** template sets up everything below
in one hire: a mission written for a public bot, approval before every
reply, and this trigger with the settings asked for in the hire wizard. Use
it unless you want to build the agent yourself.

## Example: a support bot

1. Create the bot and invite it to your server with the permissions above;
   leave the Message Content intent off.
2. In oc8, add the login "Support bot" and hire an agent "Support" with a
   mission such as *"Answer questions about our product from the
   knowledge base. If you do not know, say so and point to
   support@example.com."* Give it the knowledge base and the Discord tools
   fixed to the "Support bot" login, and set it up to answer on its own
   (see [Guardrails](#guardrails)).
3. Add the trigger **Discord: On a new message** with **Channels** =
   `#support` and **Only when the bot is mentioned** on.
4. In `#support`, write `@Support bot how do I reset my password?`. About a
   minute later the bot replies to that message.

To have a person look at every answer first, set its basic setting to
**Vorsichtig** instead: the reply waits in **My work** until somebody approves it.
