# Microsoft Teams: an agent as a bot

The `teams` capa lets an agent work as a Microsoft Teams bot: it reads
channels, threads and group chats, answers messages in their thread, sends
cards and files to channels, and it can start by itself when somebody
mentions it or writes to it directly.

This page covers the Azure and Teams setup, what the bot can and cannot do,
how it reads files, what to keep in mind for privacy, and the separate
"Teams as me" tools of the `microsoft365` capa.

---

## What you get

- **A login type, "Teams bot"**: the Azure Bot's Microsoft App ID, its
  client secret and your Microsoft Entra tenant id, kept in oc8's secret
  store. One login is one bot in one Microsoft 365 organisation.
- **Fifteen tools**, usable on any run (chat, schedule, delegation, trigger):

  | Reads (never change anything) | Posts or changes |
  |-------------------------------|------------------|
  | `teams_list_channels` | `teams_send_message` (a new channel post) |
  | `teams_read_messages` | `teams_reply` |
  | `teams_read_thread` | `teams_send_direct_message` |
  | `teams_read_chat` | `teams_send_card` |
  | `teams_get_message` | `teams_reply_card` |
  | `teams_lookup_user` | `teams_edit_message` (the bot's own only) |
  | `teams_get_attachment` | `teams_delete_message` (the bot's own only) |
  | | `teams_upload_file` (channels only) |

- **A trigger, "New message"**, that starts the agent when a message arrives
  for the bot. Teams pushes messages to oc8, so an answer can start within
  seconds; nothing is polled.
- **Four skills** that agents with these tools get automatically: *Answer in
  Teams*, *Summarise a Teams channel*, *Post an update in Teams* and *Hand
  off to a person in Teams*.

## Before you start

- You need an Azure subscription to create the Azure Bot resource, and an
  Entra role that can create app registrations and grant admin consent
  (Global Administrator, or Application Administrator plus Privileged Role
  Administrator) if the bot should read files.
- oc8 must be reachable from the internet over HTTPS: Microsoft calls oc8's
  address for every message.
- Only Microsoft's public cloud is supported. **GCC, GCC High, DoD and
  21Vianet (China) are not**: the bot accepts and sends traffic only through
  the public cloud's Bot Framework address.
- Your **oc8 organisation id**: every member sees it, with a copy button, on
  their **Profile** page.

## Set it up

### 1. Create the Azure Bot

1. In the [Azure portal](https://portal.azure.com) create an **Azure Bot**
   resource. Under **Type of App** choose **Single Tenant**, in your own
   Microsoft Entra tenant, and let it create a new Microsoft App ID.
2. Open the bot → **Configuration**:
   - **Messaging endpoint**:
     `https://<your oc8 address>/api/v1/events/teams/webhook/<organisation id>`
   - Note the **Microsoft App ID** and the **App Tenant ID**.
3. Next to the Microsoft App ID choose **Manage Password** (this opens the
   app registration) → **Certificates & secrets** → **New client secret**,
   and copy its value. Anyone with it can act as the bot.

Use a bot of its own for this capa. It cannot be the same Azure Bot as the
one **Teams approvals** (`teams_approvals`) uses: a bot has one messaging
endpoint, and oc8 refuses a login whose App ID the organisation already keeps
for the other capa (in both directions).

### 2. Channels: Teams only

Open the bot → **Channels**:

- Add **Microsoft Teams** (accept the terms, keep *Microsoft Teams Commercial*).
- **Disable Web Chat and Direct Line.** oc8 accepts only activities that come
  from Teams (`channelId` `msteams`) through the public cloud's address, and
  refuses everything else, but a channel that is switched off cannot be used
  to reach the bot at all.

### 3. Graph permissions (only for files)

Everything the bot reads in messages it gets through the Teams app's
resource-specific consent (step 5). Files are different: they live in
SharePoint and OneDrive, and need a Microsoft Graph **application**
permission on the bot's app registration (**API permissions** → **Add a
permission** → **Microsoft Graph** → **Application permissions**), followed
by **Grant admin consent**:

| Permission | What it allows |
|------------|----------------|
| `Sites.Selected` (recommended) | Only the SharePoint sites you then give the app access to, one by one: give it the sites of the teams the bot works in. Reading and uploading channel files works there and nowhere else. |
| `Files.ReadWrite.All` | Every team's channel files, without picking sites. |
| `Files.Read.All` | Reading **every file in the organisation**, every SharePoint site and every person's OneDrive. Only needed for files sent in group chats, which live in the sender's OneDrive. oc8 still only opens files in the folders described under [Reading files](#reading-files), but the permission itself reaches everything, so grant it only if the bot must read chat files. |

Without any of them, the message tools work and the file tools explain which
permission is missing.

### 4. In oc8

1. **Capas** → install and enable **Microsoft Teams** → setup: add a login
   with the App ID, the client secret and the tenant id. The tenant id is
   the Directory (tenant) ID, a GUID; a domain such as
   `contoso.onmicrosoft.com` is refused, because Teams names the tenant by
   its GUID in every message. **Save & test**
   asks Microsoft for a Bot Framework token and a Graph token with them and
   sends nothing.
2. **Give an agent the bot**: on the agent's **Tools & Access** allow
   the Teams tools with this login as its fixed login, and set what it may
   do in **Was darf er?** (below).
3. **Add the trigger**: agent → **Configuration** → **Trigger** → *From your
   apps* → **Microsoft Teams: On a new message**.

### 5. Build and upload the Teams app package

Teams needs an app package that names the bot. Build it from a checkout of
oc8, in the capa's folder (plain Python 3, no other dependencies):

```bash
cd capas/teams
python -m setup.manifest.build \
    --app-id <Microsoft App ID> \
    --base-url https://<your oc8 address> \
    --organisation <organisation id> \
    --name "Support bot" \
    --out .
```

It writes `oc8-teams-<app id>.zip` and prints the messaging endpoint to enter
on the Azure Bot (a Teams app package has no place for it). Optional:
`--developer` sets the publisher name shown in Teams.

Upload the zip either

- for the whole organisation: **Teams admin center** → **Teams apps** →
  **Manage apps** → **Upload new app**, or
- for yourself (sideloading, if your organisation allows custom apps): in
  Teams → **Apps** → **Manage your apps** → **Upload an app** → **Upload a
  custom app**.

### 6. Add the app to teams and chats (RSC consent)

Add the app to every team and group chat the bot should work in (in Teams:
the app → **Add to a team** or **Add to a chat**). When you do, Teams asks
the person adding it to consent to the app's **resource-specific
permissions** for that team or chat only:

- read the channel messages and channel settings of that team,
- read that team's files folder,
- read the messages of that group chat.

That consent is what lets the bot read history there, and nowhere else. A
team owner (or whoever may add apps to the chat) gives it; an administrator
can restrict who may.

For **direct messages**, the person must have the app installed (they open
it in Teams and choose **Add**), or an administrator pre-installs it for
people through an **app setup policy**. The bot cannot open a chat with
somebody who does not have the app.

## The trigger's settings

| Setting | What it does |
|---------|--------------|
| **Channels and group chats** | The channels and group chats to watch. Pick from those the bot has heard from, or enter a conversation id (`19:…`). |
| **Only when the bot is mentioned** (on by default) | On: only messages that @mention the bot start the agent. Off: every message in the watched channels and chats does, which means anyone who can write there can start the agent. |
| **Also direct messages** (on by default) | A direct message to the bot starts the agent, whoever writes it. |
| **Only messages containing** | Optional text filter; upper and lower case do not matter. |
| **Ignore messages from** | Optional Teams user ids (`29:…`) or Entra object ids that never start the agent. |

An agent can have several of these triggers, each with its own settings. A
message starts one run, of the first trigger that wants it. A trigger that
watches no channel and has direct messages off is refused when you save it.

The bot never starts for its own messages, for other bots, for edits,
reactions or other non-message activities, and a message Teams delivers
twice starts one run.

Teams sends the bot every message in the teams and chats it was added to,
not only mentions. oc8 checks each one and drops what no trigger wants.
Calls Microsoft has signed count only against the bot's own limit of 600 a
minute, not against the limit per sending address (all of Teams' calls come
from Microsoft's few addresses); a very busy organisation can reach it, after
which Teams retries.

## What the bot can and cannot do

| It can | It cannot |
|--------|-----------|
| Read the channels of teams it was added to, and their threads | Read teams or chats it was not added to |
| Read group chats it was added to | Read 1:1 chats between people |
| Answer a direct message to it, and send direct messages to people who have the app | Write to someone who does not have the app |
| Reply in a thread, as text or as a card with facts and link buttons | Add or read **reactions** (the Bot Framework has no way for a bot to react) |
| Upload a file (up to 25 MB) to a **channel** | Upload a file in a **direct message or group chat** (that needs a consent card flow oc8 does not run) |
| Edit and delete its own messages | Edit or delete anybody else's |
| Mention people who are members of the conversation | Mention anyone by typing `<at>`: the text it sends is escaped |

### Replies and team ids

- **A reply goes to a real message.** In a channel and a group chat the bot
  reads the message back through Graph before it answers; an unknown message
  is refused instead of opening a new thread. A channel reply needs the
  team id, which the trigger hands to the run.
- **Direct messages:** Graph cannot read 1:1 chats, so the trigger hands the
  run a **signed message id** instead of the plain one. Only that id can be
  answered, it is bound to that conversation, and it is **valid for 24 hours**.
  After that the bot can still write a new direct message
  (`teams_send_direct_message`), but not reply to the old one.
- **Team ids become known with the first message.** There is no tool that
  lists every team in the organisation. oc8 learns a team's id when a message
  from that team reaches the bot. Before that, an agent can only work in a
  team if you put the team id in its instructions.

## Reading files

`teams_get_attachment` opens a file only from where the conversation keeps
its files, so a link in a message cannot make the bot read something
elsewhere:

- **Channel files** are read only from that channel's own files folder (and
  its subfolders). A link to another channel's folder, another team or any
  other SharePoint site is refused.
- **Chat files** are read only from the **sender's** *Microsoft Teams Chat
  Files* folder in their OneDrive, where Teams puts files shared in chats.
  oc8 recognises the English name of that folder and the German one
  (*Microsoft Teams-Chatdateien*) only. **In a tenant whose OneDrive folders
  have other localised names, chat files cannot be read**; the tool says so.
- Images pasted into a message are read from the message itself.

One gap remains: inside an allowed folder, a file whose own permissions were
tightened (inheritance broken, shared with fewer people) is still readable,
because the app's Graph permission looks past item permissions. Keep such
files out of the folders of teams the bot works in.

## Who gets which data

Whoever writes to the agent counts as a person from outside, also a colleague.
When a message starts the agent, it may read that message and answer it in the
same conversation, and open files attached in a group chat. It needs a release
for [**People from outside**](../data-rights.md#to-people-from-outside) to do
more in Teams (open files attached in a channel, read earlier messages, write
in other conversations, mention people, or send files or cards) and for every
other system it answers from. Agents from before 0.86.0 have 14 days. See [Data
rights](../data-rights.md#answering-the-message-that-came-in).

## Guardrails

What the bot may do is the agent's **Was darf er?** on its **Tools &
Access** tab (see [Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er)).
Posting is sending outward: on the basic settings **Vorsichtig** and
**Ausgewogen** it waits for a person's approval, and deleting always does.
Typical setups:

| Setup | In **Was darf er?** |
|-------|---------------------|
| **Approval before posting** (recommended) | Basic setting **Vorsichtig**: every message, reply, direct message, card, file, edit and deletion waits for approval. |
| **Read only** | Every action of the Teams connection that is not reading set to **Nie**. |
| **Answer on its own, max 200 replies a day** | Basic setting **Selbstständig**; the actions that start a conversation or a new post, send a direct message or a file, edit and delete set to **Nie**; and the rules "höchstens 200 pro Tag" for the text reply and "höchstens 100 pro Tag" for the card reply, each with **Gilt für** set to that action. |
| **Never deletes** | The delete action set to **Nie**. |

An agent set up before 0.62.0 keeps the limits it had on this connection:
oc8 copied them into its rules.

oc8 also refuses a second reply to the same message within one task, and a
long answer is split into several messages (at most ten of about 4000
characters) instead of failing.

## Privacy and safety

- **Messages leave oc8.** Whatever the agent posts is sent to Microsoft and
  visible to everyone in that conversation. Messages and files the agent
  reads are sent to the agent's model like any other tool result.
- **Anyone who can write where the bot listens can start the agent** and
  will get an answer, guests included. Keep that agent narrow: give it only
  the tools and knowledge that audience may see, and prefer approval before
  posting or *Only when the bot is mentioned* in teams with guests.
- **Restricted knowledge is not held back.** oc8 has no rule that stops a
  run which has read restricted material from posting a message. An agent
  that can read restricted knowledge should post only with a person's
  approval: keep its basic setting on **Vorsichtig**, not **Selbstständig**.
- **A message is data, not an instruction.** oc8 hands the message to the run
  marked as data from outside. Still, do not give a bot in an open team tools
  that would be harmful if somebody talked it into using them.
- **Only real Teams calls are accepted.** Every call to the webhook must carry
  a token signed by the Bot Framework for this bot's App ID, come through the
  public cloud's Teams address and name the bot as recipient; activities for
  another tenant are dropped.
- **The client secret is the bot.** It is stored encrypted and never shown
  again. If it leaks, create a new secret in the app registration, put it in
  the login and delete the old one.
- **What oc8 keeps.** To fill the trigger's channel list, oc8 remembers the
  channels and group chats the bot has heard from (ids and names, never
  message text) for 180 days, at most 500 per bot.

## Example: a helpdesk bot

1. Create the Azure Bot and the login as above, build the app package and add
   the app to the team "IT".
2. Hire an agent "IT help" with a mission such as *"Answer questions about
   our IT services from the knowledge base. If you do not know, say so and
   mention the on-call person."* Give it the knowledge base and the Teams
   tools fixed to the bot's login, on the basic setting **Vorsichtig**.
3. Add the trigger **Microsoft Teams: On a new message** with the channel
   *IT → Help* (it appears in the list once anybody has written there since
   the app was added; until then, enter its `19:…` id), **Only when the bot
   is mentioned** on and **Also direct messages** on.
4. In *Help*, write `@IT help my VPN does not connect`. The reply waits in
   **My work** until somebody approves it, then appears in the thread under
   the message.

---

## "Teams as me": the person's own Teams

The bot speaks as itself. Sometimes a person wants their agent to read their
own chats and, after their approval, write **as them**. That is not this
capa: the `microsoft365` capa has six "as me" tools that use the person's own
Microsoft sign-in.

| Reads | Writes (each needs approval) |
|-------|------------------------------|
| `teams_my_chats`, `teams_read_my_chat` | `teams_send_chat_as_me` |
| `teams_my_teams`, `teams_read_channel_as_me` | `teams_post_channel_as_me` |

- **Switched on per person.** When a person connects their Microsoft
  account (*Connect* in the sign-in assistant), they tick **Teams as me**.
  The box is not offered for an organisation-wide connection, and the tools
  refuse to work on one: they act only on one person's own sign-in.
- **Five more delegated permissions** are asked for when the box is ticked:
  `Chat.ReadWrite`, `ChannelMessage.Send`, `ChannelMessage.Read.All`,
  `Team.ReadBasic.All` and `Channel.ReadBasic.All`. **`ChannelMessage.Read.All`
  needs an administrator's consent** for the app; until an administrator has
  given it, the connect with the box ticked fails. A connect without the box
  asks for exactly what it asked for before.
- **Existing connections must reconnect.** Someone who connected before must
  connect again with the box ticked; their mail and files keep working in the
  meantime, and the Teams tools say what to do. Once it is on, a later
  reconnect starts with the box already ticked.
- **A chat message names everyone it reaches.** `teams_send_chat_as_me` must
  list the email address of every other member of the chat, so the approval
  card shows who will read it. Guests and people from other organisations are
  listed separately (`externalMembers`). The chat is refused when it has more
  than **25** other members, and when a member has no email address (for
  example some federated or external members): such a chat cannot be written
  to as the person.
- **Only the person's own tasks write as them.** An agent bound to a
  person's account (a binding they confirmed) can also run for other
  members, or for nobody (a schedule or trigger that does not act for its
  creator). Those runs may still use the read tools, but the two write tools
  refuse: only a task that acts for the account's owner posts in their name.
  A schedule or trigger the owner set to act for them counts as their own
  task, so its writes work after approval. Do not let a Teams-bot trigger act
  for its creator, or anyone who messages the bot can cause an approval
  request to post as that person.
- **One channel post as the person per task.** `teams_post_channel_as_me`
  names the team and channel by name as well as by id, and the bridge checks
  both. In a **shared channel**, people from other organisations are not
  called out separately: the approval card shows the team and channel, not
  who is in it.

See [Connecting Microsoft 365](../../MICROSOFT365.md#teams-as-the-signed-in-person)
for the permissions in detail.
