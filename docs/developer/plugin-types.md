# Capa Types

Every capa declares exactly one `type` in `plugin.toml`. This page lists
what each one does, whether it works today, and whether it needs Python
code.

| `type` | What it contributes | Needs code? |
|---|---|---|
| `department_template` | A department + its team of agents, instantiated on demand | no |
| `agent_template` | A single agent, instantiated on demand | no |
| `skill` | A reusable Skill, added to the library on enable | no |
| `flow_template` | A Flow + version, added on enable | no |
| `tool_pack` | MCP connections, created *disconnected* on enable | no |
| `connector` | A knowledge-source connector | **yes** |
| `vector_index` | A query-only retrieval backend for an existing remote collection | **yes** |
| `runtime_adapter` | An agent runtime implementation | **yes** |
| `model_adapter` | An LLM provider | **yes** |
| `approval_channel` | An approval-delivery channel (Telegram, WhatsApp, …) | **yes** |
| `core_extension` | In-process hook handlers | **yes**, and `trust` must be `first_party`/`verified` — a `community` capa's hooks register but the sandboxed execution path for them isn't built yet |

Every one of these works in the current codebase. The data-only types
(`skill`, `flow_template`, `tool_pack`, and the two templates) **materialise
on enable** — that's where consent happens, and disabling a capa later
never deletes what it already created.

`type` does not gate what a capa's `entry_points` may contribute: a
`tool_pack` capa can also declare a `connectors` entry point and ship a
knowledge connector in the same folder, at the same time — `microsoft365`
and `google_workspace` both do exactly this. Neither the connector
registry nor tool-pack materialisation reads `type` to decide whether to
accept a contribution; `type` only picks which manifest sections get
validated.

## Capas that ship code

The five types marked "yes" above add a Python package alongside their
manifest, in a folder named for the capa's **responsibility**, never for
the capa itself:

| `type` | Code folder |
|---|---|
| `connector` | `connector/` |
| `vector_index` | `vector_index/` |
| `runtime_adapter` | `runtime/` |
| `model_adapter` | `provider/` |
| `approval_channel` | `channel/` |
| MCP tool bridge (any `type`) | `mcp_bridge/` |

This is the direct analogue of a conventional `models/` / `controllers/` layout:
it makes a capa's layout legible without reading its manifest first, and it's why
`gdrive_source/connector/connector.py` and `s3_source/connector/connector.py`
are two entirely different files that happen to live at the same relative
path. The entry point follows the folder:

```toml
[plugin.entry_points]
connectors = "connector.connector:register"
```

```toml
[plugin.entry_points]
vector_indexes = "vector_index.index:register"
```

```toml
[plugin.entry_points]
runtime = "runtime.runtime:register"
```

The entry-point *key* (`connectors`, `vector_indexes`, `runtime`, `model_providers`,
`channels`, …) is documentation for humans reading the manifest — what you
may actually add is whatever `PluginContributions` exposes:
`add_connector`, `add_vector_index`, `add_runtime`, `add_model_provider`, `add_hook`.
`register(contrib)` is called once per process and can call more than one
`add_*` if a single capa contributes more than one thing.

A `core_extension` hook additionally has to be **declared**, not just
implemented:

```toml
[[plugin.handles]]
point = "task.before_create"
priority = 10
```

Declared *and* offered, or it never runs — otherwise a capa could hook a
point that never showed up on its own consent screen.

### An approval channel says which messages are direct

`parse_inbound` returns a `ChannelLink`, `ChannelDecision` or
`ChannelFreeText`. Set its `direct=True` only when the platform says that the
message was sent in a chat between that person and the bot alone, and
`direct=False` otherwise. oc8 refuses every message without `direct=True`: no
account is linked, nothing is decided, and Oscar does not read it. A capa that
never sets `direct` can therefore not be used with Oscar, and a warning in the
log names it.

**`is_direct(external_id)` is needed to send anything.** It says whether a linked account
is a chat with one person alone. oc8 sends nothing to an account for which it is not
`True`, and nothing at all on a channel whose capa does not have the method: no approval,
no answer, no notice. A warning in the log then names the channel, once per process. For a
messenger without groups, `return True` is enough. This is new in 0.91.1; a capa from
before that has to add it.

**Give the capa a `label`** in `plugin.toml` (`label = "My messenger"`): the profile page and
the notification settings name the channel by it. Without one they show its id.

Two optional methods go with it (`backend/src/oc8/channels/base.py`):
`point_to_direct_chat(update)` tells a group, in one fixed sentence, to write
to the bot directly, and `asked_in(update)` names that group if somebody there
turned to the bot itself (oc8 has each answered at most once an hour, and
none without this method). An account that was linked earlier and is a group is
shown on the profile page as one that has to be linked again.

### An approval channel shows what is approved

Somebody approves on a messenger exactly what the message shows. Since 0.92.0 a channel
offers the approve button only when its capa does all of this
(`backend/src/oc8/channels/notice.py` and `base.py`):

- **Return the mark.** Put `notice.mark` into every button, hand it back in
  `ChannelDecision(mark=...)`, and set `returns_mark=True` in `capabilities()`. The mark stands
  for the content shown; oc8 compares it before it carries anything out. What comes back is data
  from outside: a button that makes no sense is `None`, never an error.
- **State the limit.** `max_text` is the longest message the platform takes, and
  `text_size(notice)` says how long the message for a notice is as you send it, in the same unit
  (characters, UTF-16 units, bytes). Never shorten a message yourself: oc8 does, and then sends
  `may_approve=False`.
- **Show all of it.** `notice.fields` are label and value of everything the call would do. Escape
  both: a text from a record must not become markup, a link or a mention. Mark every line of a
  value and of an option's `detail`, so that none looks like another field or option. Put
  `notice.detail`, which is what somebody says about the request, at the very end, below the
  line `TEXT_OF_REQUEST` from `oc8.channels.shown`: nothing in it can then pass for a line of
  yours. oc8 has already made invisible characters visible and labels one line long.
- **Name every option in the text**, in full and with its `detail`. Only those that
  `button_options(notice.options)` from `oc8.channels.shown` returns may be a button: it leaves
  out an answer that reads like your button to reject, or like another answer. Put
  `button_title(number, option)` on it, whole or not at all, with the number the option has in
  your text, and the line `EACH_APPROVES` above the options there if `may_approve`: a label is text from outside
  and must not be what tells approving from rejecting. Where a key is
  too long for a button, hand back `option_index` instead of `option_key`, never without the mark.
- **Say if you may only answer.** With `unsolicited=False`, oc8 sends no request or notice to
  somebody who is known not to have written for 24 hours. If you have
  `notify_outside_window(external_id=...)`, oc8 calls it then, once per request: it may say
  that something waits, never what.
- **Obey `may_approve`.** When it is `False`, show the button to reject and `notice.open_url`,
  and nothing that approves, options included.
- **Obey `content_withheld`.** When it is `True`, show the title and `notice.open_url` and no
  button at all, not even the one to reject. oc8 also sends what can only be decided in oc8
  this way, for example taking on an agent.

A capa without these keeps working: its messages arrive, people can reject there and approve in
oc8.

### A runtime mounts only the folder of its run

A runtime whose sandbox mounts a folder below the session root (`OC8_RUNTIME_SESSION_ROOT`)
may mount only what belongs to its own run. Since 0.92.0 the runtime provisioner refuses
everything else:

- **Label the sandbox** with `oc8.run` and the run's id (`RUN_LABEL` in
  `backend/src/oc8/sandbox/reaper.py`).
- **Use one of two places:** `<session root>/<run id>` or
  `<session root>/sessions/<agent id>/<run id>`, or a path below one of them.
- **Mount what is there, and no link.** A folder or file that does not exist yet, or is reached
  through a link, is refused.
- **Clean up before you write.** If your runtime writes to a run's folder itself when the run
  goes on, call `remove_leftovers(run_id, folder)` of the sandbox driver first. A container of
  an earlier leg may still be alive there. A driver of your own has to offer this method.

oc8 collects the files in `<session root>/<run id>/output` when a leg of the run ends: regular
files only, at most 1,000 of them, 25 MB each and 64 MB in all, from at most 7 folders below
`output`. What is beyond that is left out, and the log says so. A sandbox without mounts is read
another way and has no need of all this.

### A feed of a member's own appointments, mails or chats

`contrib.add_own_feed(key, feed, provider=... or credential_type=...)` lets oc8
read the appointments (key `calendar`), mails (key `mail`) or chats (key `teams`)
of a member's **own** login. Name the one kind of login your tools sign in with.
oc8 stores what the feed says, decides when to ask, and shows it to that member and
their Oscar alone. With `needs_scopes`, any one of the scopes opens the feed;
`reads(values)` says whether a login of that type has such a feed at all. The
contract is `backend/src/oc8/world/own/contract.py`; `capas/email/own` and
`capas/microsoft365/own` are examples.

`feed.changes(login, token, window)` is an async iterator. It yields:

| | |
|--|--|
| `OwnChange` | An entry as it is now: its id there, kind, title, times, and if known place, people and link |
| `OwnGone` | The id of one that is no longer there |
| `OwnToken` | Where to go on from. Stored together with everything before it |

**A chat** has the kind `chat`. `starts_at` is the time of the last message, the
title is the topic or empty, and the people have the role `with`, without the
member.

**Never hand over** the text of a mail, an appointment or a chat, a preview or an
attachment. Drop them while you read the answer. Put none of them, no subject
and no address into a log line or an error.

**Times** carry their zone. An all-day appointment is days, not a moment: hand
over `days(first, after)`, and never turn its midnight into UTC.

**Tokens:**

- Yield one after each page and at the end. oc8 may stop after any of them and
  calls again with it, also in the midst of the first reading.
- Without a token, yield everything in the window. When that has ended, oc8
  removes what did not come. So raise if a page or a folder could not be read;
  leave out a single entry that cannot be read, and go on.
- After 5,000 changes without a token, or with a token longer than a million
  characters, the feed has failed.
- Set `is_progress=False` on a token that is no step further. An account that
  gets no further for 24 hours is paused. That time does not run while your
  capa is switched off.

**Two switches of `add_own_feed`,** both off by default:

- `when_looked_at=True` is for a system that may not be asked all the time. oc8 asks
  once a night and when the member looks, each time for everything: a token leads on
  within one reading and is dropped at its end. While entries are stored, a reading
  that brings none, and `ScopeMissing`, count as an error that passes.
- `optional=True` is for a feed that a login need not open. Without the scope it is
  no fault: the feed is offered to the member, and read once they sign in with the
  scope.

**Errors:** `ResyncRequired` (begin without a token), `LoginRefused`,
`ScopeMissing` and `NoMailbox` (the member has to do something), `NoSuchService`
(the account has no such service; nobody is notified), `Busy` (with the pause
asked for). Anything else is tried again later.

A call is cancelled after a minute: let `CancelledError` pass. Never block the
event loop; put slow work into a thread (`asyncio.to_thread`).

### The people of the company

`contrib.add_directory_source("microsoft", source, credential_type=...)` lets
oc8 read who works at the company, for "Who's who". `source.people(login)` is
an async iterator of `Person` (`backend/src/oc8/directory/contract.py`);
`capas/microsoft365/directory.py` is the example. oc8 hands over a token of the
app login your setup makes (`[plugin.setup.oauth_provision]`), never one of a
member. `credential_type` is the one your setup form asks for.

- Say everybody, then end: oc8 takes that for the whole, and whoever is missing
  goes. So raise if a page could not be read: `ScopeMissing`, `LoginRefused`,
  `Busy`, or anything else, which is tried again.
- Leave out guests and accounts that are switched off.
- `subject` is what the login of that person says of them. Only by it a person is
  linked to a member of oc8, never by an address.
- Hand over no e-mail address, and put no name into a log line or an error.
- If the capa is disabled, what it said stays as it is, and a reading under way is
  not stored.

## Rules that apply to every code-carrying capa

- **Only trusted capas are imported.** `trust` must be `first_party` or
  `verified`. A `community` capa is never imported at all — running
  untrusted code needs sandbox isolation that doesn't exist yet. Placing a
  folder on the capas path **is** the trust decision.
- **Installing is not enough.** A code-carrying capa's `permissions` are
  only granted when it's **enabled** — an installed-but-not-enabled capa
  contributes nothing.
- **Contributions are per tenant.** The Python import is process-wide, but
  only tenants that enabled the capa can resolve its connector/runtime/
  provider/channel. Another tenant on the same installation can't use it
  or see that it's there.
- **A capa that fails to import is quarantined,** logged, and not
  retried — it doesn't take the process down, but it also doesn't silently
  half-work.
- **No hot reload.** A dropped-in folder is discovered immediately (every
  request re-scans the capas path), but its code is imported once per
  process. Changing Python code needs a process restart.

See [Manifest Reference](manifest-reference.md) for the full `plugin.toml`
schema, and [Testing Capas](testing-plugins.md) for why the shared
folder names above (`connector/`, `runtime/`, …) need a specific import
convention in tests.
