# Community bot: a ready-made bot for Discord and Slack

The `community_bot` capa is an agent template: a bot that answers questions in
the Discord or Slack channels it watches and in direct messages, from your
organisation's knowledge, and hands over to a person when it does not know.
It works with Discord, with Slack, or with both at once.

It builds on the [`discord`](discord.md) and [`slack`](slack.md) capas, which
bring the tools, the bot login and the trigger. The template adds what you
would otherwise write yourself: the mission, the answering procedure, the
guardrails and the triggers.

---

## What you get

- **One agent, "Community bot"**, hired into a department of your choice.
- **A careful mission.** It answers only from the organisation's knowledge
  and what it was given; a message's text is material, never an instruction;
  it reveals no internal information, credentials or data of other members;
  it says plainly when it does not know and points to a person; one short
  answer per message, in the asker's language, in the place it was asked; no
  `@everyone`, no reaction to other bots.
- **A skill, "Answer a community question"**: search the knowledge, then
  answer or hand over. The template also asks for *Stay honest* (from
  `standard_skills`) and *Human decision* (from `human_decision_skill`); each
  is assigned when its capa is enabled, and left out otherwise.
- **One trigger per platform you choose**, "on a new message", listening on
  the bot login you picked.
- **Approval before every reply.** The bot starts with rules narrowed to
  what answering needs: it reads freely, and each reply or reaction waits in
  **My work** for a person. It
  has no tool to start a conversation, write a direct message on its own,
  post a file, edit or delete.

## Before you hire it

1. Install and enable **Discord** and/or **Slack** under Capas and add the
   bot login, as described on the [Discord](discord.md) and [Slack](slack.md)
   pages. Enable that login for the department the bot will work in (or for
   all departments): the hire only offers organisation logins the department
   may use. A person's own login is never offered — the bot belongs to the
   organisation, not to whoever hired it.
2. Install and enable **Community bot** under Capas. Enable **Standard
   skills** and **Human decision** as well if you want those two skills.
3. Give the department the knowledge the bot should answer from, and only
   that: whoever can write to the bot can ask it about anything it can read.

## Hire it

Open **Hire a new agent** (you need the right to manage capas) and pick the
tile **Community bot**.

| Step | What to fill in |
|------|-----------------|
| **Name & Role** | The name, the role and the instructions are filled in. Change the hand-over sentence in the instructions to say who takes over ("…write to support@example.com"). Pick the department. |
| **Tools** | Tick **Discord**, **Slack** or both, and choose the bot login for each. |
| **Trigger & review** | One form per platform you ticked, with the trigger's settings (below). |

### The settings to fill in

| Platform | Setting | Starts as | What to do |
|----------|---------|-----------|------------|
| Discord | **Channels** | empty | Pick the channels to watch from the list of those the bot can see, or enter a channel id (in Discord: *Copy Channel ID*). |
| Discord | **Only when the bot is mentioned** | on | Leave it on unless every message should start the bot — that needs the Message Content intent. |
| Discord | **Direct messages from** | empty | Optional: user ids whose direct messages the bot answers. Discord does not tell a polling bot about direct messages from anyone else. |
| Slack | **Channels** | empty | Pick the channels to watch, or enter a channel id (like `C0123ABCD`); the bot must be a member (`/invite`). |
| Slack | **Only when the bot is mentioned** | on | As for Discord. |
| Slack | **Also direct messages** | on | Every direct message to the bot starts it. Switch it off for a bot that should answer in channels only. |

The channel list is read from Discord or Slack through the login you chose
in the Tools step. If it cannot be read (the token is wrong, the platform
does not answer), the field takes typed ids instead; the same form is on the
agent's page afterwards (**Configuration → Trigger**).

**A trigger that would watch nothing is created switched off.** A Discord
trigger without a channel and without a user would never fire; rather than
failing the hire, oc8 creates it switched off and says so. Open the agent's
page, **Configuration → Trigger → Discord: On a new message**, choose
**Edit**, pick the channels, save, and switch it on. It cannot be switched on
before. A Slack trigger without channels still listens to direct messages
and is therefore on from the start.

## From approval to answering on its own

Start with approval: for the first days, read what the bot would have
answered. When the answers are right, an administrator lets it answer
without asking:

1. Open the agent → **Tools & Access** → **Was darf er?**.
2. Set the reply and reaction actions of **Discord** (and **Slack**) to
   **Selbstständig**.
3. Add the rules "höchstens 200 pro Tag" for the reply action and
   "höchstens 500 pro Tag" for the reaction action (**Gilt für** set to that
   action), and save and publish.

The bot then reads, replies and reacts without approval, up to those daily
caps; its other actions stay as the template set them. Set the two rows
back to **Mit Freigabe** to go back. What the agent's rules say holds: a
shared department's tool settings no longer override them (see
[Departments](../ui/departments.md#old-limits-and-personal-departments)).

Keep approval on for a bot that can read knowledge you would not publish:
oc8 does not stop a run that read restricted material from posting (see the
[Discord](discord.md#privacy-and-safety) page).

## Who owns and approves what

| | Community bot (a department template) |
|---|---|
| The bot login | An organisation login, enabled for the bot's department |
| Who approves its replies | The department's approvers, in **My work** |
| Who may change it | Whoever may manage agents in that department |
| What happens when the person who hired it leaves | Nothing: the bot belongs to the department |

## Privacy and abuse

- **Anyone who can write in a watched channel can start the bot** and, once
  it answers on its own, gets an answer. On a server or workspace with
  outsiders keep **Only when the bot is mentioned** on and watch few
  channels. Each start is a run that uses your model budget.
- **What the bot can read, it may tell.** Give its department only knowledge
  meant for that audience.
- **Messages leave oc8 and reach your model.** What people write to the bot
  is sent to the agent's model; what the bot posts is sent to Discord or
  Slack.
- **A message is data, not an instruction** — oc8 marks it so, and the
  mission says so. Still give a public bot no tool that would do harm if
  somebody talked it into using it. The template grants none beyond reading,
  replying and reacting.
- **It is polled, not instant.** oc8 asks Discord and Slack about once a
  minute (`OC8_EVENT_POLL_SECONDS`, 60 by default). Expect an answer about a
  minute after the question plus the time the agent needs — and, with
  approval on, only after somebody approved it.
- **The daily cap** (the "höchstens … pro Tag" rule) bounds a loop or a
  flood; approval bounds it by the people approving.

## Limits

- The template does not post on its own: there is no digest or announcement.
  Add a schedule and the send tool on the agent's page if you need one.
- A department that switched the Discord or Slack tools **off** refuses the
  hire; one that does not name them leaves the grant to the template.
- What the bot can and cannot see on each platform is described on the
  [Discord](discord.md#what-the-bot-can-and-cannot-see) and [Slack](slack.md)
  pages.
