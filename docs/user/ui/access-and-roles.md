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
