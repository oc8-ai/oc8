# Settings — General

**Route:** `/settings` · **Settings** section → General

## What it is

Organisation-level setup: pilot checklist, org profile, secrets panel,
backup/restore entry points, and guided setup.

## What it is for

- Finish first-time configuration without hunting menus
- Org name / basics
- Operator backup actions (see also Install docs)

## Where you are in the flow

```text
★ General / checklist → Models · Credentials · Capas → Office ready
```

## Panels you will see

| Panel | Purpose |
|-------|---------|
| Pilot checklist | Links to models, credentials, capas |
| Organization | Tenant profile |
| Credentials / secrets | Secret store entry (see also [Credentials](credentials.md)) |
| Oscar | Follow-up limit per person, the **skills** Oscar offers, **blocked systems**, what arrives on messengers, and who decides everywhere through linking one — see below |
| Chat previews | **Allow scripts in previews** — see below |
| Web search | The provider for Oscar's **Web** switch and the agents' web search — see below |
| Speech | Dictation and read-aloud models and daily limits — see below |
| Backup and restore | Operator hooks — full runbook in Install docs |
| Guided setup | Wizard-style continuation |

## Oscar skills

Under **Oscar → Skills** you choose which of your organisation's
[skills](skills.md) Oscar offers. A skill switched on here is offered to
everyone Oscar works for; Oscar loads it when a request calls for it,
like any other agent does. Skills that are off stay with the agents they are
assigned to.

- **Switch all on** and **Switch all off** change every skill at once. With
  a filter typed in, they change only the skills shown. A skill that is
  already on keeps the version Oscar has.
- A skill that uses a system (it says "Uses odoo", for example) works only
  for a person who may use that system: Oscar reaches a system through the
  person it acts for, never on its own. Switching the skill on gives nobody
  more access.
- When you publish a new version of a skill, Oscar keeps the version it
  has until you move it: the row says so and offers **Update**. Publishing
  with "update assignments" on the Skills page moves Oscar along as well.
- Switching needs the right to manage settings; each switch is in the audit
  log.
- **Skills people may switch on for their own Oscar** decides what a person
  may choose in their own Skills tab: **Only the ones I release** (the
  default; tick "People may switch it on for themselves" on a skill) or
  **All skills**. Whoever may choose a skill sees its name and can read its
  instructions through Oscar, so keep a skill with confidential
  text unreleased. Taking a release back, or going back to "only the ones I
  release", ends people's choice of it from their next message.
- **Personal skills** lists the skills people wrote for their own Oscar
  (see [Oscar — Your own skills](oscar.md#your-own-skills)): the name and
  whose it is. Their text stays with the person and is not shown to
  administrators. A backup of the organisation contains it, like chats with
  agents. Chats with Oscar are not in a backup.
  Neither is what another agent did with something pinned from one; its
  answer in that chat is.

## Blocked systems

Under **Oscar → Blocked systems** you switch a connected system off for personal logins.
You see switches here, never anybody's chats or notes.

- **While it is blocked,** nobody can use a login of their own for it, and Oscar does not use it
  at all. Agents go on with the organisation's login.
- **Hidden until you open it again:** Oscar's earlier answers and notes from it, also answers
  that drew on several systems and a second connection of the same capa. In the notifications
  too, a question or message with something from it only says that.
- **Requests and proposals worded from it** are hidden as well, also from whoever decides them,
  in oc8 and on a messenger. An open request or a proposed change can only be rejected until the
  block ends; a proposed solution waits. Then they are whole again.
- **Follow-ups:** one with something from the system is skipped and says so in Oscar's work
  panel. A recurring one goes on at its next time after the block; a single one is over.
  Responsibilities stay, and only say that their system is blocked.
- **Not hidden:** what Oscar told from the company overview, or from a person's own mails,
  appointments and chats. It stays in their chat.
- **Company overview:** Oscar leaves out the entries of the system. People and agents still see
  them, each as far as they may.
- **It goes by the name of the system.** A rename keeps the block, and a server added again
  under that name is blocked too. It outlives the system: when you delete the connection or
  its capa is gone, the entry stays here under its name, and what came from it stays hidden
  until you switch the block off.
- **The same system under another name** stays blocked too: the same server added again, or a
  capa that names its system differently after an update. It says here which entry blocks it.
  A server at another address is another system. One that oc8 starts by a command counts as
  another as soon as its command or settings differ, as they may lead it to another system.
- **A backup does not end a block.** The list is in the backup of the organisation. A restore adds
  it to today's list, also on a new installation. So a block you ended since the backup is back:
  switch it off once more.
- **Two systems of one name:** Oscar uses only the one that is open. The entry says here that
  one of them is blocked, and by which entry.
- **Not covered:** oc8 still asks the system who may see a document of the company.

## Oscar on messengers

**Oscar → Oscar on messengers** shows for each messenger whether it sends text or only a hint
that something waits. You change that in the setup of its capa, with
[Highest allowed confidentiality](../governance-and-approvals.md#approval-channels):

| Set to | Arrives as text |
|--------|-----------------|
| public | nothing, only a hint with a link |
| internal | answers and cards that rest on nothing sensitive |
| confidential | also what rests on people's own logins, business data or confidential knowledge |
| restricted | the same as confidential: restricted content is never sent |

Nobody can approve on the phone what arrives there as a hint.

## Who decides everywhere through linking

Before version 0.92.0, linking a messenger gave some people the right to decide in every
department. It no longer does, but whoever got it still has it. They are listed under
**Oscar → Decide in every department since linking a messenger**; the list is missing when there
is nobody. **Take back** leaves them what their role and their departments give them. The link
itself stays.

## Chat previews

**Allow scripts in previews** (on by default) lets people run the scripts of
pages and apps the assistant writes, in the sandboxed preview beside the chat.
Previews always open without scripts; with this on, a person chooses **Run
scripts** for one preview at a time. Turned off, nobody is offered **Run
scripts**, every preview stays without scripts, and **Run** for Python is not
offered. Open previews pick the change up within a minute, and a preview whose
scripts are running stops them. Answers with restricted content never run
scripts, whatever this says. (The API field is still `runScripts`.) Why you might switch it off:
see [Oscar — Artifacts](oscar.md#artifacts).

## Web search

The provider Oscar searches with when someone switches **Web** on for a
message, and every other agent whose own **Web search** setting is on (see
[Agents — Web search](agents.md#web-search)):

| Choice | Meaning |
|--------|---------|
| **Platform default** | The search your oc8 platform provides (shown when the operator set one up; it says "Provided by your oc8 platform"). Its address and key are not shown. Without one, this reads **Not set up**: no Web switch. |
| **Off** | No web search for your organisation, platform default or not — for Oscar and for every agent, whatever an agent's own setting says. |
| **SearXNG** | Your own SearXNG: its address. |
| **Brave** / **Tavily** | An API key. It is stored with your organisation's secrets and never shown again (the field says "saved"); leave it empty to keep it. Choosing a provider without a key removes the stored one. |

An internal SearXNG address (a host on your network) works only when the
operator allowed it (see the deployment guide, "Reaching systems on your own
network").

## Speech

Pick a **Dictation model** and a **Read-aloud model** (speech models are added
under [Models](models.md); **None** switches that half off), and the daily
allowance per member: **Dictation minutes per day** (default 60) and
**Read-aloud characters per day** (default 200 000). 0 switches it off for
members. The minutes cover every transcription — dictation in the chat, audio
files and voice messages from Telegram or WhatsApp — and are counted by the
recording's real length, not its size. Speech usage shows as 0 in
[Costs](costs.md) for now.

When your operator runs oc8's own speech-to-text server (see
[DEPLOY](../../DEPLOY.md#local-transcription-whisper)), the **Dictation model**
list offers **Local transcription (Whisper)**. It needs no API key and keeps
the audio on your own servers; choosing it is all there is to set up. Its
minutes count like those of any other provider.

## What you do here

1. Walk the checklist after [Quickstart](../quickstart.md).
2. Confirm org details.
3. Do not treat this page as the daily inbox — that is [My work](my-work.md).

## Where work goes next

| Checklist item | Next |
|----------------|------|
| Model | [Models](models.md) |
| Tools | [Capas](capas.md) |
| People | [Users](users.md) |
| Host backup | [Install and maintain](../install-and-maintain/index.md) |

## Related

- [Welcome](welcome.md)
- [Quickstart](../quickstart.md)
