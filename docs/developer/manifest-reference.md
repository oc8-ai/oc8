# Manifest Reference

## `plugin.toml`

The `[plugin]` table maps 1:1 onto oc8's manifest schema:

```toml
[plugin]
name = "vertrieb_bundle"      # must equal the folder name
version = "1.0.0"             # semver; installing the same version twice is rejected
type = "department_template"  # see Capa Types
trust = "first_party"         # first_party | verified | community
summary = "One line, shown in the Capas UI"
core_compat = ">=0.1"         # optional PEP 440 specifier against the core version
permissions = []               # a LIST of permission strings
depends = []                   # capabilities that must already be present, or install fails
plugin_depends = []            # OTHER CAPAS this one needs installed first
requirements = []              # PEP 508 strings this capa's IN-PROCESS code needs
```

Two things to know before you write your first one:

- **Unknown keys are a hard error.** The schema is strict — a typo fails
  loudly instead of being silently ignored. If a field isn't listed here
  or in `backend/src/oc8/capas/manifest.py`, it doesn't exist.
- **`permissions` is a list**, not a table.

`plugin.toml` itself carries only the core identity fields plus whichever
of `entry_points`, `handles`, `sandbox`, `department_template`,
`skill_template`, `skill_pack`, `flow_template`, `config`, `tools`, `mcp`,
`skills`, `triggers`, `policy`, `io`, `phases`, `hooks` your capa's
`type` actually uses. Everything else — the MCP connection, the
guardrails, the setup form — lives in its own file or folder, described
below.

## The manifest split

Discovery assembles one pydantic `Manifest` object from whichever of these
files/folders are present — nothing downstream of discovery cares that the
manifest used to be one file. You only ship the pieces your capa
actually needs.

```
capas/<name>/
    plugin.toml              # required — the slim core manifest
    tool_pack.toml            # optional — MCP connection wiring
    guardrails/                 # optional — one file per preset/library entry
    setup/                        # optional — present only if the capa has a setup form
    i18n/                           # optional — translation catalogs
    connector/ | runtime/ | provider/ | channel/    # optional — see Capa Types
    mcp_bridge/                                       # optional — MCP tool bridge
    tests/                                              # the capa's own pure-unit tests
```

### `tool_pack.toml`

If a capa exposes MCP tools, its connection wiring lives in a sibling
`tool_pack.toml`. **This file's own top level *is* the `tool_pack` table**
— there's no `[plugin.tool_pack]` wrapper to nest under. `microsoft365`'s
real file:

```toml
[[connections]]
key = "primary"
name = "microsoft365"
transport = "stdio"
server_url = ""

[connections.scopes]
read = ["mail_search", "mail_get", "..."]
send = ["mail_send", "mail_reply", "..."]

[connections.config]
command = "python"
args = ["-m", "mcp_bridge"]
outward_tools = ["mail_send", "mail_reply"]

[connections.config.env]
PYTHONPATH = "/app/capas/microsoft365"

[connections.config.secret_env]
GRAPH_ACCESS_TOKEN = "oauth:graph_access_token"
```

`outward_tools` and `scopes` are how a connection tells core which tools
reach outside the tenant and which ones are read vs. write vs. send — see
[Architecture Overview](architecture-overview.md#how-a-capas-tools-get-called-during-a-real-run)
for how core reads these at call time.

### `recipient_fields`: which arguments carry an address

A connection that can reach people (mail, calendar invitations) declares, per
tool, every argument that can carry an address, so that core can govern by
recipient domain (see "The recipients field" in
[Guardrails and Permissions](guardrails-and-permissions.md)):

```toml
[connections.config.recipient_fields]
mail_search = []                      # reaches nobody
mail_send = ["to", "cc", "bcc"]
calendar_create_event = ["attendees.email"]   # dotted, maps over lists
```

- A path is dotted and maps over lists. Name **every** argument that can
  carry an address; any other address-like string outside free text (`body`,
  `content`, `text`, `html`, `message`, `subject`, `note`) leaves a call in
  doubt, so it is held rather than run on its own.
- `[]` says the tool reaches nobody. A tool left out is **undeclared**: no
  domain rule or suggestion is offered on it, a rule that would let it run on
  its own for given domains never does, and a rule that tightens by recipient
  holds it (unless it is a read).
- A malformed table is ignored as a whole (logged), which leaves every tool
  undeclared. Changing the table is a capa version bump.

### Files in and out of a tool

A tool never pushes file bytes through the model. Core moves them as files
of the current run (`FileAttachment`, `owner_type="agent_run"` — the same
files `write_output_file` produces and the agent's workspace lists), in both
directions, for any MCP tool (`oc8/agent/run_files.py`):

**Returning a file.** Return it as MCP binary content: an `EmbeddedResource`
whose `resource` is a `BlobResourceContents` (the URI's last path segment is
the file name, e.g. `attachment:///invoice.pdf`), or `ImageContent`. Core
stores each one as a file of the run, under the same 25 MB cap and content
type allowlist as every other run file, and the model reads a line such as

```text
[File kept for this run: "invoice.pdf" (application/pdf, 120.4 KB), file id 0190…. Pass this id where a tool takes a file.]
```

in its place. A type the allowlist refuses, or a call made outside an agent
run (the connection test, say), is named in a `not kept` line instead; the
bytes are never handed to the model. One tool result keeps at most 20 files
and 50 MB of them together; the rest are named `not kept: limit`. Put
whatever else the model should read (ids, sizes) in a `TextContent` next to
it.

**Taking a file.** Mark the parameter in the tool's input schema with
`"x-oc8-file": true`, on a property, an array's `items` or `prefixItems`, an
object's `additionalProperties`, at any depth, also
behind `anyOf`/`oneOf`/`allOf`, `if`/`then`/`else` and local `$ref`s
(`#/$defs/...`, `#/definitions/...`). A recursive schema is followed 12
levels deep, a `$ref` is never re-entered on its own path, and one schema's
walk stops after 10,000 nodes; a file parameter past those limits is not
resolved (the tool receives the bare id and should refuse it). So is a
marker under `patternProperties`: core never runs a tool server's regex.
In every case the marker is still removed from the model's copy:

```python
"attachments": {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"file": {"type": "string", "x-oc8-file": True}},
    },
},
```

The model passes a file id there (`file:<id>` works too). An exact file name
works only for the run's own files and the agent's instruction files, and is
refused when several of those carry it; every other file goes by its id. Before the call reaches the bridge, core replaces the value with

```json
{"file_id": "…", "name": "report.pdf", "mime_type": "application/pdf",
 "size": 12345, "content_base64": "…"}
```

so the bridge receives the file and needs no access to oc8's storage. The
marker is removed from the schema the model sees, and the description says
a file id goes there. A run may hand over its own files; those of the same
agent's other runs that belong to the same person (a member's run sees her own
other runs' files, never a colleague's), or, for an autonomous run (a trigger
or a schedule), those of the agent's other autonomous runs and never a
member's; the agent's instruction files; and the files attached in the run's
own chat — always within its tenant. Anything else, and any file
reference outside an agent run, fails the call before it leaves, with the
same answer whether the file exists or not. One call may name at most 20 files
(a repeat counts again) and at most 50 MB of distinct files; each distinct
file is loaded once however often it is named, and both limits are checked
before any content is loaded.

## Triggers: `[[plugin.triggers]]`

A capa declares the events an agent's trigger may listen on. The short form
is a plain string list (`triggers = ["item.created"]`); the table form adds
how the trigger editor shows the event and, for an event core polls, the
settings a trigger on it takes. `microsoft365`'s real declaration:

```toml
[[plugin.triggers]]
type = "mail.received"          # the event type; its source is the capa's name
label = "New email"
description = "Starts the agent when a new mail arrives ..."
polled = true                   # core polls for it through this capa's poller
                                # or `webhook = true`: pushed to POST /api/v1/events/{capa}/webhook/{tenant_id},
                                # verified and parsed by `contrib.add_webhook_source`
person_message = true           # a person wrote what it delivers
editor_label = "On new email"   # the trigger editor's tab; `label` when empty

[[plugin.triggers.config]]      # at most 16 settings
key = "mailbox"
label = "Mailbox"
default_from = "default_user"   # the value the login's setup gave this field

[[plugin.triggers.config]]
key = "folder"
label = "Folder"
default = "inbox"
```

| Key | Meaning |
|-----|---------|
| `type` | The event type. Required. |
| `label`, `description` | Shown in the editor; translated through the capa's `i18n/` catalogs. |
| `polled` | `true`: core polls for the event with a poller this capa registers (below). A pushed event (`false`) arrives through `/events` as before. |
| `person_message` | `true`: the event delivers a message a person wrote (a mail, a chat message). Its runs answer to somebody outside the organisation, so they get no unrestricted data rights. Leave it out (`false`) for a record change or a technical event. |
| `conversation` | With `person_message` only: the calls that answer or read that message. See [Answering the message](#answering-the-message). |
| `editor_label` | The trigger editor's tab name (e.g. "On new email"). |
| `task_default` | The task text a new trigger starts with. |
| `config` | The settings a trigger takes; nothing else is accepted in its `event_config`. |

Each `[[plugin.triggers.config]]` setting:

| Key | Meaning |
|-----|---------|
| `key`, `label` | The setting's key in `event_config`, and its translated label. |
| `kind` | `"text"` (the default), `"boolean"`, `"select"` or `"list"`. |
| `help`, `required` | A sentence under the field; whether saving without a value is refused. |
| `options`, `options_from`, `max_items` | The choices of a select or a list, static or read from the connection, and a list's size. |
| `default` | Used when the trigger names no value. |
| `default_from` | A plain (non-secret) setup field the connection keeps in its env (`env_fields`, or the OAuth setup's delegated identities); its value for the trigger's login is the default. |
| `allowed_from` | A plain setup field holding a list (commas, semicolons, spaces or newlines). When the login's own setup lists anything there, the setting only takes one of those values (ASCII case ignored) — checked on save and again before every poll. |
| `acts_as` | The login acts as this setting's value: a delegating login (a Google service account) gets a token for it. Needs `allowed_from`; for a delegating login an empty list allows nobody. At most one per trigger. |

The full reference -- every kind, choices from the connection, several
triggers on one agent, a worked example -- is
[Triggers a capa brings](capa-triggers.md).

A polled trigger listens on the organisation login the agent is fixed to for
the capa's tools — a credential, or an OAuth connection of the capa's
provider — and is switched off when that login goes or changes.

### Answering the message

Whoever wrote the message that started a run is a person from outside, and
nothing is released to those by default. `[plugin.triggers.conversation]` says
which calls stay within that message, so that the agent can answer it anyway:

```toml
[plugin.triggers.conversation]  # belongs to the [[plugin.triggers]] above it
fields = ["id", "from_address"] # the payload fields calls are compared with

[[plugin.triggers.conversation.calls]]
tool = "mail_reply"
does = "reply"                  # or "read"
match = { messageId = "id", recipients = "from_address" }
lists = ["recipients"]          # which of these the tool takes as a list
free = ["body"]
absent = ["cc", "bcc", "attachments"]
```

| Key | Meaning |
|-----|---------|
| `fields` | Fields of the event's payload, or `list.field` for the objects of a list (`attachments.id`). Exactly the ones `match` uses. oc8 keeps their values on the run when the event comes in; only text counts. |
| `calls[].tool` | A tool a connection of this capa serves. List it twice for messages of different shapes; one fitting entry is enough. |
| `calls[].does` | `reply`: answers or marks the message and returns nothing of it. `read`: returns the message or an attachment, and is noted on the run like any other read. |
| `calls[].match` | Argument to field. Each must be there and equal the field letter for letter, all of the same message. |
| `calls[].lists` | Those of `match` and `free` the tool takes as a list. In `match`, a list that holds the field's value alone counts; in `free`, one of texts, numbers and yes/no does. For any other argument a list never counts. |
| `calls[].free` | Arguments that may hold any text, number or yes/no. |
| `calls[].absent` | Arguments that must be missing, empty or false. |

**An argument in none of the three lists makes the call an ordinary one**, which
needs a release. The same goes for a call in any run but the one the message
started (a delegated run, a flow stage, the work after a decision), and on any
other connection or login. The declaration is read from the capa on disk. It
lifts the data check only: rules, approvals and limits hold as always.

Declare a tool only when you know what it returns and whom it reaches:

- Look at what it adds by itself. One that quotes the thread, or falls back to
  a default mailbox, needs the argument that prevents it in `match` or `absent`.
- An id the tool looks up inside the matched message may be `free`. One it
  fetches by itself must be in `match`.
- Put files to send in `absent`: they are not something the agent wrote.

`tests/capas/test_shipped_conversations.py` holds the shipped declarations
against the tools the bridges serve; a new argument of a declared tool fails it
until it is in one of the lists.

### The `event_sources` entry point

A capa with a polled event registers its poller in process:

```toml
[plugin.entry_points]
event_sources = "events.source:register"
```

```python
def register(contrib):
    # credential_type only when the capa's tools sign in with a credential;
    # left out, the trigger listens on an OAuth connection of the provider.
    contrib.add_poller("mail.received", poll, credential_type="mail_account")

async def poll(login_fields, event_config, cursor) -> PollResult: ...
```

The poller contract (`oc8.events.sources`):

- **`cursor=None` means "take a baseline"**: return the current position as
  `next_cursor` and no events — what is there already is not news.
- **At most `MAX_EVENTS_PER_TICK` (20) events** per poll; the cursor stops
  at the last one handed over and the next poll goes on from there.
- **`delivery_id` is the server's own id** for the item (a mail's id in the
  mailbox, never its `Message-ID`, which the sender chooses): core fires each
  `(source, delivery_id, trigger)` once, so polling the same item twice is
  harmless.
- `login_fields` holds the credential's values, or for an OAuth login a fresh
  `access_token` plus `account_label`, `grant_type`, `provider` and
  `allowed_<key>` lists; never write any of it into an error.
- The poll must not block the event loop and must finish within 60 seconds;
  a raised exception is recorded on the trigger and retried with back-off.

## Why the bridge folder is `mcp_bridge/`, never `mcp/`

The obvious first instinct is to name an MCP tool bridge's folder `mcp/` —
but `mcp` is also the name of the installed MCP SDK (`mcp>=1.2,<3`, a hard
backend dependency), and every bridge does `import mcp.types` /
`from mcp.server import Server`. A bridge is launched as a subprocess with
its own capa root on `PYTHONPATH`
(`microsoft365/tool_pack.toml`'s `connections.config.env.PYTHONPATH =
"/app/capas/microsoft365"` is the real, shipped value), and once that
root is on the path, a local package literally named `mcp/` **shadows the
SDK** — the bridge's own `import mcp.types` resolves to itself instead of
the installed package. The failure surfaces as the subprocess dying at
startup with `ModuleNotFoundError: No module named 'mcp.types'`, well
after anyone is looking at folder names. `mcp_bridge/` reads just as
clearly and can never collide with an installed dependency.

## The old flat layout is rejected, not ignored

This was a hard cutover. An inline `[plugin.tool_pack]` table, an inline
`[plugin.setup]` table, or a flat `guardrails.toml` file at a capa's
root is a **hard discovery error** naming exactly where that content
moved to — never a silent skip. A silently-ignored leftover would quietly
strip a capa of its guardrails or its whole setup form; that's worse
than refusing to install it. If you see an error like `"[plugin.tool_pack]
has moved out of plugin.toml into a sibling tool_pack.toml"`, that's the
mechanism working as designed — split the file rather than working around
the error.

## Credentials

Never put a credential in the source config — it's stored as plain JSON on
the `data_source` row. Take one of two routes instead:

- **OAuth** — set `requires_oauth = "google"` (or another registered
  provider) on your `Connector`, and call `await auth.token()`. You get a
  fresh access token; refresh, expiry, and storage are none of your
  business. `gdrive_source` does this.
- **Anything else** — put the *name* of a stored secret in your config
  (e.g. `accessKeyRef`) and call `await auth.secret(name)`. The value
  lives in the tenant's encrypted secret store. `s3_source` does this.

Either way, a leaked `data_source` row leaks a reference, not a key.

### Showing a field only when a choice is made: `shown_when`

A login field (in `credential_types/<name>.toml`) or a setup field (in
`setup/fields.toml`) can depend on a `select` field of the same form:

```toml
[[fields]]
key = "mode"
label = "Mode"
kind = "select"
options = ["basic", "token"]
default = "basic"

[[fields]]
key = "token"
label = "Token"
kind = "password"
shown_when = { field = "mode", any_of = ["token"] }
```

- `field` names a `select` field **declared earlier** in the same list. A
  missing, later or non-select field makes the manifest invalid.
- The controlling value is the one entered, else that field's `default`.
- A hidden field counts as not required, is left out of the values handed to
  a validator, and (for a `url` field) is not checked against internal
  addresses, since it is not used.
- A value stored for a hidden field is kept, so switching back restores it.
- The forms render only the shown fields; hidden ones are not sent as empty.

### A list of entries with a level each: `access_list`

A credential type (not a setup form) can let a person choose what a login may
use, and how far:

```toml
[[fields]]
key = "access"
label = "Access"
kind = "select"
options = ["direct", "gateway"]
option_labels = { direct = "Directly", gateway = "Through the gateway" }
default = "gateway"
preselect = "direct"
names_account = false

[[fields]]
key = "areas"
label = "Allowed areas"
kind = "access_list"
required = false
names_account = false
shown_when = { field = "access", any_of = ["direct"] }
levels = [{ key = "read", label = "Read" }, { key = "write", label = "Read and change" }]
entries = [{ key = "contacts", label = "Contacts", help = "People and companies" }]
preselect = '{"contacts":"read"}'
```

- The value is a JSON object as text, `{"<entry>":"<level>"}`, stored with its
  keys sorted; empty means no entry. Besides the declared entries a person may
  add others by technical name (`a.b_c`), 200 in all, each name at most 128
  characters. Anything else is refused
  with 422 `credential_access_list`.
- An `access_list` is never required and takes no `default`: an empty list
  allows nothing.
- `preselect` is what a form for a **new** login starts with. `default` stays
  the meaning of a missing value: a select with both is complete without a
  stored value, so a login saved before the field existed keeps working.
- `names_account = false` says the field does not decide which account the
  login reaches. Changing it neither asks for the stored password again nor
  restarts the triggers that listen on the login. Refused for a `password` or
  `url` field and for a field whose key is `host` or ends in `_host`. Nothing
  else is recognised as an address: never set it on any other field that
  decides where the login goes.
- A select with `names_account = false` may only control (`shown_when`) fields
  that set it too. Otherwise the choice alone could bring up another stored
  address and send the stored password there.
- A select's value must be one of its `options`; a new or changed value that is
  not is refused with 422 `credential_select_option`.
- `label` and `help` of levels and entries, and every `option_labels` text, are
  looked up in the capa's `i18n/<locale>.po`.

### A login only the capa's newest server understands: `credential_launch_values`

`credential_env_fields` of a `tool_pack.toml` connection is read from the capa
on disk, so a new login field reaches every connection at once. The server a
connection starts changes only when the capa is updated, and never where the
launch was set by hand. If an older server would ignore the new value, say so:

```toml
[connections.credential_env_fields]
EXAMPLE_ACCESS = "access"

[connections.credential_launch_values]
access = ["direct"]
```

- A connection whose `command` or `args` differ from the declared `config` is
  refused with a login that has one of these values: in runs, tool listings,
  lookups and the connection test. The message asks for the update of the capa.
  Logins with other values keep working there.
- The comparison is exact. The same command by its full path counts as another
  launch.
- Each field must be mapped in `credential_env_fields`, and the connection must
  be `stdio` with `command` and `args` in `config`.

### Data areas: `data_areas`

[Data rights](../user/data-rights.md) decide per area who may get a system's
records through an agent. Without `data_areas` a system is one single area, all
or nothing. A connection that names areas maps its entities to `contacts`,
`sales`, `accounting`, `support` or `projects` and says which fields and
arguments are safe to judge. **What is not listed cannot be placed**, and is
refused for anyone without an own login or a release of the agent for the whole
system. `capas/odoo_mcp/tool_pack.toml` is the full example.

| Key | Meaning |
|-----|---------|
| `data_areas` | Entity to area, e.g. `"crm.lead" = "sales"`. The entity is what `focus_spec` finds in the call |
| `data_fields` | Per entity, the fields the area covers. `id` always is |
| `field_areas` | Per entity, listed fields that need another area as well |
| `relation_fields` | Per entity, listed fields that point to another record. Filtered by id only, never sorted by |
| `to_many_fields` | Of those, the ones to many records. Read, never written |
| `path_arguments` | Arguments that name fields |
| `filter_arguments`, `sort_arguments` | Which of the `path_arguments` are filters, and which set the order |
| `value_arguments` | Arguments that hold written values |
| `field_list_arguments` | Per read tool, the argument that must name the fields |
| `plain_arguments` | Arguments that name no field and reach no other record |
| `refused_arguments` | Per tool, arguments that must stay empty |
| `metadata_tools` | Tools that return no records; always allowed |
| `unplaceable_tools` | Tools that no area ever covers, such as files |

The keys are read from the capa on disk, never from a manifest posted over the
API.

## Next

- [Guardrails & Permissions](guardrails-and-permissions.md) for `guardrails/*.toml`.
- [Setup Forms & OAuth](setup-forms-and-oauth.md) for `setup/`.
- [Dependencies & Requirements](dependencies-and-requirements.md) for
  `plugin_depends` and `requirements`.
