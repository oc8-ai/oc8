# Governance and approvals

oc8 is built so **consequential actions can pause for a human** before they
execute. This page explains how an agent's rules ("Was darf er?"),
approvals and audit fit together.

## Layers of control

```text
Connections the agent has (department + agent, on/off and login)
        ↓
The agent's rules: "Was darf er?" (basic setting, rows, rules)
        ↓
Outer floor: admin limits on personal agents, skill value thresholds
        ↓
Fixed safety mechanisms (no controls)
        ↓
Approval inbox / messenger (human decision when required)
```

Every external tool call goes through the **MCP gateway**. The agent never
calls Odoo, email, or Slack directly. oc8 checks each call against these
layers **before** it runs, deterministically: no model decides at run time
whether a call passes.

In the UI, the inbox is **[My work](ui/my-work.md)** — there is no separate
Approvals menu.

## What may this agent do? ("Was darf er?")

Each agent has one place that decides what it may do: the section **Was darf
er?** ("What may it do?"). You find it in the hire wizard (its own step
after the tools), on the agent page under **Tools & Zugriff** ("Tools &
Access"), and on Oscar's proposal card. It is the same section in all
three places. Whoever may edit the agent may edit its rules, and like other
agent changes they take effect when you publish the agent's version.

### Three states

Every action the agent can take has one of three states:

| State | Meaning |
|-------|---------|
| **Selbstständig** (on its own) | The call runs without asking. |
| **Mit Freigabe** (with approval) | The run pauses and an approval card appears. |
| **Nie** (never) | The call is refused. |

**Reading is always allowed** and has no control in the basic setting. A
single read action can still be set to **Nie**: reading rows offer only that
state ("Lesen ist immer erlaubt").

### The basic setting

At the top are three tiles (**Ausgangspunkt**, the starting point). The tile
decides every action you have not set yourself:

| Basic setting | Read | Change (write) | Send outward | Delete / irreversible |
|---------------|------|----------------|--------------|-----------------------|
| **Vorsichtig** | on its own | approval | approval | approval |
| **Ausgewogen** | on its own | on its own | approval | approval |
| **Selbstständig** | on its own | on its own | on its own | approval |

- New agents start on **Ausgewogen**.
- The tile is live. Changing it later changes every action that follows
  it, including tools and actions the agent gets later.
- Picking **Selbstständig** can bring rules a connection proposes for it,
  shown as rules not yet accepted: on Email, every calendar and contact
  action but free/busy set to **Nie**, so the agent never tells strangers
  about appointments or contacts. Until you keep them (**Übernehmen**) or
  delete them they count strictly.
- No tile makes deleting or irreversible actions run on their own. You can
  do that only on a single action row, after a warning ("Ohne Freigabe?").

### The action list

Below the rules, the agent's actions are listed by connection. Each row
has a state pill (✓ Selbstständig / ✋ Mit Freigabe / ✕ Nie) and a rule
counter. A row that follows the basic setting shows its state muted, with
"aus Grundeinstellung". Click the pill to set the row yourself; "wie
Grundeinstellung" puts it back. Only the rows you set are stored as your
own, and they stay when you change the tile. "Lesende Aktionen ausblenden"
hides the reading rows.

### Rules in your own words

Write what the agent may do, or may not, as you would tell a colleague, in
the field "Was soll er dürfen – oder nicht? In eigenen Worten …". The chips
("bis … €", "nur interne Empfänger", "höchstens … pro Tag") give you a
start. Examples: "Rechnungen bis 5.000 € selbstständig, darüber fragen",
"Mails nur an interne Empfänger", "höchstens 50 pro Tag".

- **Instant recognition.** Common shapes are read at once, in the browser,
  while you type: amounts and ranges, recipient domains, "per day / per
  hour" counts and the plain state words. You see the result as
  **Verstanden als …** ("Understood as …") and add it with **Übernehmen**
  ("Accept").
- **The background interpreter.** Everything else is translated in the
  background by a small model. The card shows "wird übersetzt …" and you
  can keep working or move on. When the proposal arrives, it appears as
  "Verstanden als …" for you to accept.
- **Edit mode.** **Bearbeiten** opens the structured form of a rule: its
  base state, conditions "wenn [Feld] [Vergleich] [Wert] dann [Zustand]",
  "+ weitere Bedingung", and "So prüft oc8 das" (how oc8 checks it). The
  comparisons depend on the field: amounts "über, unter, zwischen"; text and
  addresses "ist, endet auf, enthält"; choices "ist einer von"; dates "vor,
  nach, innerhalb von … Tagen".
- **"Gilt für"** ("Applies to") sets a rule's scope: one action
  ("Diese Aktion"), every action of a connection ("Alle Aktionen von …"), a
  kind of action ("Alles, was nach außen geht", "Alles, was etwas ändert",
  "Alles, was löscht", …) or every action ("Alle Aktionen"). The parser or
  interpreter proposes a scope; you can change it.

**Empfänger (alle)** ("Recipients (all)") is a field of mail actions whose
capa says whom each tool reaches. "Wenn jeder Empfänger bei @a.de oder @b.de
ist: selbstständig" lets the agent send on its own only when every address
(to, cc, bcc), each on its own, is at exactly one of the domains; subdomains do
not count. If oc8 cannot read an address, or finds another address in the
call outside the message text, the call keeps asking. As a restriction ("ein
Empfänger bei …: Freigabe") it also covers subdomains. The field is not
offered on actions oc8 cannot read recipients for.

oc8 only offers fields it can really check: fields the capa declares (such
as the amount of an invoice) and the arguments the action takes. The model
never reports a value; oc8 reads it from the call itself.

### Statuses

Each rule shows a small status:

| Status | Meaning |
|--------|---------|
| ⏳ **wird geprüft …** | The check is still running. |
| ✅ **prüfbar** | oc8 can check this rule on every call. |
| ⚠️ **nicht prüfbar** | oc8 cannot check it here, for example because the field it needs is not available for that action. **The action then always needs approval** ("dort immer mit Freigabe"). |

A rule takes effect only once you have accepted it **and** its check has
passed. Until then it counts in its strict form: approval (or **Nie**, if it
says never). Saving never waits for a check. When an accepted rule's check
passes after you published, it takes effect without another publish, and
oc8 records that in the audit trail.

### Fields from the record and your own actions

- **Feld aus dem Datensatz** ("field from the record"). A condition can
  judge the record the call is about, for example the total of the invoice
  being sent. oc8 finds the record and the field once, while you set the
  rule up, and shows a real example. You pick the field from a list of names
  and types, and see only the value of the one you chose. The rule is
  ⏳ until that test with a real record has passed, and counts strictly
  until then. At run time oc8 reads the record just before the call; if it
  cannot, the rule counts strictly. When a record condition holds a call
  for approval, the approval card shows the approvers the value oc8 looked
  up.
- **Eigene Aktion** ("own action"). You define a specific action, such as
  "Angebote bestätigen", by the call it makes. oc8 checks it once against
  the action's fields (not on a real call) and matches only that exact call. It is more specific than the whole tool, so
  it wins over a rule on the tool. "So prüft oc8 das" explains how each is
  checked.

### Which rule wins

1. **"Nie" always wins.** No other rule, condition or row can lift a never
   that applies.
2. **The more specific rule wins.** A rule on one action beats one on a
   connection, which beats one on a kind of action or on every action; a
   row you set beats the basic setting; and a condition that matches beats
   the base state of its row. When a broader rule's condition meets a
   narrower row you set, the stricter of the two wins.
3. **Between rules that are equally specific, the stricter one wins.**
4. **Any doubt means approval:** a value oc8 cannot read, a field of the
   wrong type, a rule not yet accepted or checked.

### Admin limits ("Vom Admin festgelegt")

On a member's personal agent, the limits the tenant admin set for that
member's personal department still apply. They appear in **Was darf er?** as
locked rows marked **Vom Admin festgelegt** ("Set by the admin"), under
"Vorgaben des Admins". You cannot change them there, and no rule of the
agent loosens them. The department approver step after the person approves
also stays.

A **shared department** no longer sets a ceiling for its agents' tools: its
connections tab only switches connections on or off and names their default
login ("Was ein Agent darf, legst du beim Agenten fest."). When oc8 0.62.0
was installed, each shared department's old limits were copied into the
rules of every agent in it. New agents hired into such a department,
including from a template, start from those old limits until an admin
removes them with **Alte Grenzen entfernen** on the department's tools tab.

### "Immer erlauben" on an approval card

- If you may edit the agent, **Immer erlauben** ("Always allow") adds an
  ordinary rule to the agent, visible in its list: this action runs on its
  own from now on, for everyone. It is offered only for a change (never for
  sending outward or deleting), and only on a card the basic setting or a
  plain row raised. Conditions and **Nie** still hold. If you may publish
  the agent and nothing else is waiting, the rule is published at once;
  otherwise it waits in the working copy, and you are not asked again in
  the meantime.
- Otherwise it stays a personal standing approval for you only,
  **Immer erlauben (für mich)**, as before. Review and revoke these under
  **Profile → Always-allowed tools**. Standing approvals created before
  0.62.0 are kept.

Neither ever skips an approval a condition, a **Nie** or an admin limit
requires.

### Suggestions from your approvals ("Vorschläge aus Freigaben")

When people keep approving the same action of an agent, oc8 suggests a rule
for it, so the agent no longer has to ask. **A suggestion is never applied
by itself**: it changes nothing until someone who may edit the agent clicks
**Übernehmen**.

- **When one appears:** after at least 5 approvals of the same action in 30
  days with no rejection, oc8 suggests letting it run on its own. When the
  calls carry an amount, at least 3 approvals are enough to suggest "on its
  own up to X, above that with approval". X is the highest amount approved,
  rounded down (1.940 € becomes 1.900 €), and always below any amount
  someone rejected. If a rule of yours already holds these calls at a
  limit, the suggestion raises that limit instead, shown as old → new.
- **What counts:** every approval and rejection of a held call, whoever
  made it, except decisions made through Oscar. Sending outward and
  changing are counted apart, so a suggestion
  for changes never lets the agent send on its own. Deleting, irreversible
  actions, a **Nie**, admin limits and doubts are never suggested away.
  After you publish a change to the rules for that action, counting starts
  again.
- **Domains ("Empfänger"):** for a mail action, after at least 5 approvals in
  30 days that went to the same domain, oc8 suggests "Künftig an @a.de und
  @b.de selbstständig, an alle anderen mit Freigabe". It appears only when
  nobody rejected a call to that domain, and only for tools that say whom
  they reach. The agent then sends on its own when **every** recipient is at
  one of those domains; calls to any other recipient are decided as before.
  Subdomains (`mail.a.de`) and `+`-addresses (`name+x@a.de`) still need
  approval. Free-mail domains and your own internal domains are never
  suggested. **Domains ändern** ("Change domains") can only remove domains;
  a removed or declined domain does not come back.
- **Mail that cannot be undone:** on a mail tool that cannot be undone
  (irreversible send) domain suggestions are still offered, but you confirm a
  stronger tick, **Der Agent schickt E-Mails an diese Domains dann ohne
  Rückfrage — das kann nicht zurückgeholt werden.**, and the rule then
  carries the risk acknowledgement. The suggestions "selbstständig" and
  "bis X" are never offered on such tools, and nothing is ever suggested for
  a tool that deletes.
- **Where it appears:** as a banner **💡 Vorschlag aus deinen Freigaben** in
  **Was darf er?** on the agent's page, and on the approval card (in the
  chat and in the approvals inbox) right after a decision, in place of
  **Immer erlauben**. It says what was approved and by whom
  (**Freigegeben von:** "Anna (3×), du (1×)"; people you can't see are
  summed up as "weitere"). Oscar can mention and explain open
  suggestions, but cannot apply them.
- **Who sees it:** only people who may edit the agent. People who may only
  approve never loosen an agent.
- **Your choices:**
  - **Übernehmen** ("Accept") adds the rule. If you may publish the agent
    and nothing else is waiting in its working copy, it takes effect at
    once; otherwise it waits there and shows **noch nicht veröffentlicht**
    until the version is published.
  - **Grenze ändern** ("Change limit") lets you pick your own limit for an
    "up to" suggestion before accepting, higher than the suggested one too.
  - **Nein, nicht vorschlagen** ("No, don't suggest") is remembered: the
    same suggestion does not come back. An "up to" suggestion only returns
    if the new limit is clearly different (at least twice or half the one
    you declined).
- **Sending outward needs a tick:** for an action that sends something
  outward, you confirm **Der Agent schickt das dann ohne Rückfrage nach
  außen.** ("The agent then sends this outward without asking.") before
  **Übernehmen** works.
- **Telegram** shows only a short hint and a link to the agent below the
  approval message. You accept or decline on the agent's page.
- **Switching it off:** the agent's **Aus Ergebnissen lernen** ("Learn from
  outcomes") switch on its **Memory** tab, or the tenant's learning setting,
  also stops rule suggestions. While it is off, no approvals are counted and
  open suggestions are hidden; switching it back on shows them again.

### Oscar

Oscar proposes the basic setting and rules from the conversation ("ab
jetzt bis 3.000 €"), through the same parser, interpreter and checks. Its
card shows them with their statuses, and lists any rule it would remove or
replace in readable words. Nothing changes until you confirm the card.
Oscar only removes or replaces rules it created itself, or ones you
accepted in the same conversation; rules you wrote yourself stay yours. It
refuses a rule it could not understand that has no clear scope.

### Skills

A skill's **value threshold** stays in force as an outer floor, outside the
agent's rules: a call above it still waits for approval, whatever the rules
say, and **Was darf er?** does not show it. A skill's written guardrails
(prose in its instructions) are guidance for the model, not enforced. A
limit on what the agent may do belongs in its rules.

### Fixed safety mechanisms

These run for every agent and have no controls: the records-per-run cap,
read before write, one outward message per recipient, per-host web consent
(see [Agents — Web search](ui/agents.md#web-search)), idempotency, and token
budgets.

### Known limits

- **A never on one exact address** catches that address and its `+tag`
  subaddresses (`bob+news@firma.de`), not other aliases, `-tag` forms or
  mailbox aliases. The robust form is to block the whole domain, or to
  allow only certain recipients. oc8 shows this hint when you write such a
  rule.
- **Rules migrated from older settings** compare text, choices and
  addresses without regard to letter case, surrounding spaces or address
  form (display name, trailing dot). An old condition such as "not
  `acme.com`" therefore also holds for `ACME.com`.
- **Instant recognition is deliberately conservative.** A word it does not
  know might restrict or narrow the rule, so many sentences go to the
  interpreter rather than being read at once.
- **Rules on a record can be changed in between.** For a condition such as
  "Rechnung bis 5.000 €" judged by the record itself, oc8 reads the record
  once, right before the call, and checks that the answer is the record it
  asked for. It does not read it again right before sending the call, so the
  other system can still change the field in the seconds in between (the
  time oc8 needs to decide, plus at most 8 seconds). If a rule must hold even
  against changes made at the same moment, also set the permissions in the
  other system itself.
- **Record conditions** work only on Odoo (capa 1.12.0) and on connections
  whose schema lists record fields. Other capas refuse them until they
  support it. Connections without a listed schema show "nicht verfügbar".
- **Which record is meant** is, on generic connections, matched by the
  argument's name only. oc8 asks you to confirm it.
- **"Entität aus dem Aufruf"** (the record type comes from each call) is
  tested on the kind of record you name with "Erneut testen"
  ("Datensatz-Art", for example `account.move`). The rule then applies only
  to the kinds of record you tested ("So prüft oc8 das" lists them); each
  further test on another kind adds it. A call on any other kind of record
  counts strictly: a condition that would loosen the rule does not, and a
  condition that makes it stricter holds. oc8 reads nothing for such a
  call. Until one test has passed, the rule stays out of effect.
- **A field can mean something else on another kind of record.** A field of
  the same name on two record types need not mean the same. If that matters,
  set the rule up for one fixed record type instead (pick the record type
  when you choose the field), so it never reads another.
- **A record condition can miss a differently spelled record type.** A
  condition that makes a rule stricter does not apply when the call names
  the record type differently from the rule, for example on a generic
  connection whose other system accepts two spellings of the same type.
  Odoo model names are exact, so Odoo is not affected.
- **A "Nie" on an own action is not a robust ban.** A slightly different
  call is not that own action. For a real ban, use "Nie" on the tool or the
  connection.
- **What you see when picking a field:** field names and types, and only
  the value of the field you chose. Examples show by id only, never by name.
  The compared value of a test is shown only to people who may edit the
  agent. Odoo amounts show as plain numbers, not as currency.
- **Every look at a record while setting up is audited** (who, connection,
  action, record type and field; never the values) and limited to 20
  per minute per agent.
- **Rule suggestions** are never made for actions that delete or can't be
  undone, or where a rule of yours covers a tool that both changes and
  sends. While oc8 does not know a tool's kind of action yet (its
  connection has not listed its tools since the last restart), it raises
  none of your limits and suggests nothing for sending outward; suggestions
  for changes still appear as a new rule for changes only.
- **Decisions made through Oscar** don't count towards a suggestion.
- **An "up to" rule from a suggestion** lets a call run without the limit
  when that call has no such amount at all, the same as a limit you write
  yourself.
- **An older approval card** (beyond the newest 100 of its kind) can't show
  its suggestion; the banner on the agent's page still does.
- **Names on suggestions** stay after a person is removed from the tenant,
  as in the audit trail.
- **A person whose role was lowered** in the sign-in provider may still get
  the Telegram hint for up to 30 days after they last opened oc8, and lesson
  notices until they next sign in. Accepting always checks their current rights.

## Roles and permissions

Users authenticate via the setup wizard and local accounts (or dev-login on
localhost during evaluation). Roles (e.g. org admin, operator) control who can:

- Install and enable capas
- Approve high-risk actions
- View audit and secrets configuration
- Manage departments and agents

Configure roles in **[Access & roles](ui/access-and-roles.md)** and assign people
under **[Users](ui/users.md)**.

## Approval channels

Default: **[My work](ui/my-work.md)** in the app (also header badge).

Optional capas deliver approvals to **Telegram** or **WhatsApp** so on-call
staff can approve without logging into the UI. The same approval record is used;
only the notification channel differs.
For WhatsApp, enter the Meta app secret and a verify token in the capa's setup
and set the Meta callback to
`https://<oc8 host>/api/v1/channels/whatsapp/webhook/<organisation id>`; see
[WhatsApp](integrations/whatsapp.md#existing-whatsapp_approvals-installs). To
let an agent answer your *customers* on WhatsApp, use the separate `whatsapp`
capa.

Linking, deciding and talking to Oscar work only in a **direct chat with the
bot**, on Telegram, WhatsApp and Teams alike: everybody in a group would read
the answers. A link code sent in a group links nothing and stays valid. If you
linked a group earlier, nothing is sent there any more. Your profile then says
that you have to link again: request a new code under **Approval channels** and
send it to the bot in a direct chat.

**Everybody links their own account.** Whoever may talk to Oscar requests a code in their
profile. Only the newest code counts, and only as long as they may still talk to Oscar.
Everybody sees in their profile what they have linked and can end it, also when they may no
longer talk to Oscar. Only administrators see the links of the whole organisation.

**Notices and approvals arrive on one messenger**, also if you have linked several: the one
you choose in your profile, otherwise the one you last wrote from. If it cannot be reached,
no other is tried; everything is in oc8 as well. Oscar answers where you wrote to him. An
approval that was already sent is closed where it was sent, even if you choose another
messenger in between.

**Who gets what is sent there:**

- Oscar's answers, questions and notices go to the account you have linked **at that
  moment**. If you unlink it while Oscar works, nothing is sent and the answer waits in
  your chat in oc8. If you link another account, it goes there.
- **An account belongs to whoever linked it last.** If a colleague links the account you
  had linked, for example on a phone that was passed on, your link ends and oc8 tells
  you, without saying who it was. If you still use that account, tell your
  administrator.
- When a member is removed, their links and unused codes end.
- **Linking gives no rights.** Cards of departments reach, and are decided by, whoever
  has the right in oc8 at that moment: a role an administrator has given them, a seat in
  the department, or **All departments** on their page. A role that comes only from the
  sign-in decides no department card on a messenger, and what you write there does not go
  into an answer you asked for in oc8 with such a role: you are told that it is running, or
  a new answer starts.
- **In oc8, too, a role from the sign-in does not last.** An answer that waits goes on with
  it for a day, or as long as you open oc8 every day, and not once you have signed in with
  another role. Oscar then does what you may do without it. Approve in oc8 and it goes on as
  before.
- Linking, ending and taking over a link are in the [audit log](ui/audit.md#messenger-links).

**What may be shown there** is set by *Highest allowed confidentiality* in the capa's
setup, on Telegram, WhatsApp and Teams alike. Whoever sets up a channel has to answer it.
A channel set up before keeps its answer, and its setup asks for it again only when you
save it anew. Oscar's own words count as sensitive as what he read for them:

| What Oscar read | Shown on a channel set to |
|-----------------|---------------------------|
| Nothing of the kinds below | internal or higher |
| Data that needs a release, or that was read with your own login; confidential knowledge | confidential or higher |
| Restricted or local-only content | never |

Approval cards count the same way, by what the agent had read when it asked. **Your own**
cards, for something Oscar wants to do with your login or on the web, need "confidential" at
least and go to your own phone alone. If a department has to agree afterwards, its approvers
get a card of their own, at the same level or higher, that says whose login it is. If it
cannot be told what an agent had read, its card counts as restricted. Above the channel's
setting you get a hint with a link, without buttons.

**You approve on the phone exactly what the message shows.** It names the system, the tool,
the files and every value in full, a web address and search words too. If something of it
cannot be shown there, because it is too long, may contain a password or an access code, or
because oc8 cannot tell which system or file is meant, you can only reject there and approve
in oc8. The same goes for a call with a name in it that is not what it looks like, for
example with a letter of another script. Two names that look alike are shown in quotes and
with a number. Some calls with unusual names in them, for example with an emoji, a line break
or letters of two scripts, can therefore only be approved in oc8.

A secret in a field with a harmless name is shown, so what really protects is how sensitive
the things are that a channel may show. If the request has changed since the message, or the
message is from before 0.92.0, an old button approves nothing: you get the request again as
it is now, the same one at most once a minute.

A request whose time is over can only be rejected, on the phone and in oc8. Writing "yes,
approve it" to Oscar decides nothing there either; use the button. A request to use a login
of the organisation in a chat is only sent to you in oc8.

**Some requests are decided in oc8 only:** to let a run go on that was stopped because it
changed too many records, to lift a budget stop, to take on an agent, and a new agent or
dashboard somebody planned with Oscar. For these you get the title and a link, without buttons.

On a messenger that lets a bot only answer, such as WhatsApp, a request reaches you within 24
hours after you last wrote there. Later you are told only that something waits in oc8, if your
administrator has set up a message template for it; other notices wait in oc8.

What the request would do stands first, then the possible answers, and what
somebody wrote about it last, under **Text of the request:**. Where a request offers several
answers, the message lists them with a number and in full. The buttons begin with ✅ and the
same number, for example **✅ 2 · Refund half**: each of them approves the request. Only
**✖️ Reject** rejects it. If a request is too long for the messenger, or an answer does not fit on
a button or reads like **Reject** or like another answer, the message says so, and you find
it in oc8. A character that is invisible or turns the reading direction is shown as a code
like `[U+202E]`, a long gap as `[300 line breaks]`. Rejecting is always possible there,
except on a hint and for what is decided in oc8 only.

Messages from your agents and the reason why a flow failed count the same way. That a
dashboard is new or was shared with you is told without its title.

Otherwise you get a hint with a link to the chat. With "internal", many answers about
your mails or business data therefore arrive as a hint only.

What an agent read for him counts too, and so do the earlier answers in the chat. A
responsibility or a follow-up counts like the turn in which he wrote it down; for one from
before 0.91.1, all that he had read for you until its last change counts, and an older
one may count as confidential whatever it says. If that is in your way, close it on
Oscar's page first (**Activity**, **Done** or **Cancel**), then ask him in a new chat to open it again. If
something in a chat is too sensitive for the channel, the answers after it arrive as a hint as
well. What you write on a messenger always goes to your [main
conversation](ui/oscar.md#your-main-conversation), and a new chat in oc8 does not change that.
So ask what is sensitive in a chat of its own in oc8, if you want to go on reading Oscar's
answers on a channel set to "internal".

A linked member can also write to Oscar there, and send voice messages on Telegram and
WhatsApp; see [Oscar on a messenger](ui/oscar.md#oscar-on-a-messenger).

## Audit trail

Every governed action creates an **audit event**: who (agent / user), what
tool, arguments summary, approval id if any, timestamp. For deployments that
enable it, events may be **HMAC-chained** for tamper evidence.

Export audit data from **[Audit](ui/audit.md)** in Settings, or include Postgres
backups for full tenant records — see [Backup and restore](../BACKUP_RESTORE.md).

## Budgets

Model usage can be capped per tenant, department, or agent. When budget is
exceeded, new runs may be blocked or require admin override — configure in
settings according to your deployment.

## Security reminders

- **Secrets** live in an encrypted store; agents and Oscar do not read raw
  credentials.
- **Capas are executable code** — install only from sources you trust.
- **Dev-login** must never be exposed on a public host; set `OC8_ENV=prod` and
  configure real login before sharing a network URL — see [DEPLOY](../DEPLOY.md).

## Related

- [My work](ui/my-work.md)
- [How work moves](ui/how-work-moves.md)
- [Access & roles](ui/access-and-roles.md)
- [Developer: guardrails](../developer/guardrails-and-permissions.md)
- [Scope and limitations](../SCOPE_AND_LIMITATIONS.md)
