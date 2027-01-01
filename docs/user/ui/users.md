# Users

**Route:** `/members` · Detail: `/members/$id` · **Settings** section

## What it is

People in your organisation: invite / manage members, roles, and seats.

## What it is for

- Add colleagues so they can open Office and My work
- Attach roles defined under [Access & roles](access-and-roles.md)
- Manage seat-based access to agents / departments

## Where you are in the flow

```text
Access & roles defined → ★ Users (assign) → members log in → My work / Office
```

## What you do here

1. Open **Users**.
2. Add or open a member.
3. Set role / seat as needed.
4. Ask them to log in and confirm they see the right sidebar items.

## Seat switches

Each department seat can carry extra switches, set on the member's page
(**Users** > the member > the seat row). They apply only inside that
department:

- **Manages agents**: may create and change agents of the department.
- **Manage flows**: may publish, change, archive and cancel runs of the flows
  that belong to the department, and manage their triggers. Off by default.
  A flow belongs to its **From department** (set in the editor's flow
  panel). Without the switch a seat can still *see* the department's flows and their runs.

The custom-role editor does not offer `flow:view`: seeing flows follows the
department seat (or a tenant-wide role such as org admin), not a role grant.
See [Flows](flows.md#who-sees-and-manages-flows).

## All departments

**All departments** on the member's page lets somebody see and decide in every department,
also in later ones. Some people have it only because they linked a messenger before version
0.92.0: see [who decides everywhere through
linking](settings-general.md#who-decides-everywhere-through-linking).

## Where work goes next

| Goal | Next |
|------|------|
| Fix “access denied” | [Access & roles](access-and-roles.md) |
| Member should approve | Ensure they get My work items (role + being the right approver) |
| First-time org setup | [Settings → General](settings-general.md) |

## Related

- [Data rights](../data-rights.md)
- [Access & roles](access-and-roles.md)
- [Profile](profile.md) (notification prefs for each person)
