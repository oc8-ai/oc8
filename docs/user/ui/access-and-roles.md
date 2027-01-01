# Access & roles

**Route:** `/governance` · **Settings** section

## What it is

The place that explains **who may do what** in the tenant — and why an action
was refused. Covers your own access, tenant roles, built-in roles, and agent
roles.

## What it is for

- Understand permission errors (“why can’t I install a capa?”)
- Design roles before inviting many users
- Separate operator power from agent power

## Where you are in the flow

```text
★ Access & roles (design) → Users (assign people) → people use Office / My work
```

This is **governance setup**, not the live approval inbox ([My work](my-work.md)).

Flows are not governed by a role grant you can hand out: `flow:view` is no
longer offered to custom roles. Who sees and manages a flow follows the
department seat and its **Manage flows** switch (see [Users](users.md) and
[Flows](flows.md#who-sees-and-manages-flows)).

A role you built yourself opens the company overview only with the right
`world:view`. No role shows records there: see
[Company overview, Rights](../company-overview.md#rights).

## On a messenger

Whoever may use Oscar can [link a messenger](profile.md#link-a-messenger). Linking gives no
rights: oc8 asks at every message and every button what the person may do at that moment.

| Their role | Talk to Oscar | Decide cards of a department |
|------------|---------------|------------------------------|
| Given in oc8, with the right to use Oscar | yes | if the role lets them decide there |
| Only from the sign-in | for 30 days after they last opened oc8 | no, not as an administrator either |
| A seat that may approve, or **All departments** | only with the right to use Oscar | yes, there |
| Sees everything, decides nothing (an auditor) | with the right to use Oscar | no; they are told of them |

Whoever may talk to Oscar there also decides the cards that are theirs alone.

What lifts a stop or brings in a new agent is decided in oc8 only, whoever asks.

When you remove a member, their links, their open codes and their main conversation are deleted.
A browser in which they are still signed in is refused from then on. If you invite them again,
they have to sign in anew. If people sign in to oc8 through your company's own directory,
remove them there too: whoever can still get a new sign-in from it is a member again, with the
role the directory gives them.

## What you do here

1. Decide on the agents under **Agents that need a decision**, if the list is
   there (see [Data rights](../data-rights.md#the-14-days-after-the-upgrade)).
2. Check **Your access** if something is blocked.
3. Review tenant / built-in roles.
4. Adjust carefully; then assign people under [Users](users.md).

## Where work goes next

| Goal | Next |
|------|------|
| Assign a person | [Users](users.md) |
| Agent tool rights | Department connections + the agent's **Tools & Access** tab ("Was darf er?") |
| Live approvals | [My work](my-work.md) |

## Related

- [Data rights](../data-rights.md)
- [Governance and approvals](../governance-and-approvals.md)
- [Users](users.md)
