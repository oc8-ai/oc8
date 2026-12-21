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

## What you do here

1. Check **Your access** if something is blocked.
2. Review tenant / built-in roles.
3. Adjust carefully; then assign people under [Users](users.md).

## Where work goes next

| Goal | Next |
|------|------|
| Assign a person | [Users](users.md) |
| Agent tool rights | Department connections + the agent's **Tools & Access** tab ("Was darf er?") |
| Live approvals | [My work](my-work.md) |

## Related

- [Governance and approvals](../governance-and-approvals.md)
- [Users](users.md)
