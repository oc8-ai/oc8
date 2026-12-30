# Departments

**Route:** `/departments` · Detail: `/departments/$id`

## What it is

A **team boundary** inside your organisation: who works together, which
connections its agents may use (the *frame*), and the **task board** for that
team.

## What it is for

- Organise agents by real teams (Sales, Support, Finance, …)
- Choose the connections the team's agents can use, and their default login
- See work as columns: Backlog → In Progress → Awaiting Approval → Done

## Where you are in the flow

```text
Capas connected → ★ Department (frame + board) → Agents hire into it → runs & handoffs
```

Departments sit between **platform setup** and **day-to-day agent work**.

The list begins with the **Oscar** tile for everybody who may use him. It leads to
[his settings](oscar.md#oscars-settings), which are your own, not a department's.

## Tabs on the detail page

| Tab | Purpose |
|-----|---------|
| **Overview** | Task board, agents in this team, recent activity |
| **Connections** | Which connections this department's agents may use, their default login, and what the department may see without its own login (see [Data rights](../data-rights.md#to-a-department)) |
| **Collaboration** | How this team participates in handoffs: emitted events, intakes, and the contract bindings that turn an event into a handoff (remove one there to stop it) |
| **Settings** | Department-level options (e.g. prompt caching) |

## What you do here

1. Create or open a department.
2. On **Connections**, switch on only the connections this
   team needs. What each agent may do on them is set on the agent, in **Was
   darf er?** ([Governance and approvals](../governance-and-approvals.md#what-may-this-agent-do-was-darf-er)).
3. Hire or assign [Agents](agents.md) into the department.
4. Watch the board: items in **Awaiting Approval** usually need someone in
   [My work](my-work.md).
   A card whose work read data not released to you shows who works on it and
   how far they got, not its title.

## Old limits and personal departments

- A shared department is not a ceiling for its agents' rules. Limits it
  carried from before 0.62.0 (thresholds, `only` lists, usage limits) were
  copied into each of its agents' rules. The tab still lists them as "old
  limits": new agents hired here, including from a template, start from
  them. **Alte Grenzen entfernen** ("Remove old limits") drops them for good;
  agents with rules of their own keep theirs.
- A member's **personal department** keeps the admin's editor: what the
  admin sets there is an outer limit for that member's personal agents,
  shown on the agent as locked rows, **Vom Admin festgelegt**.

## Where work goes next

| Situation | Next screen |
|-----------|-------------|
| Need a worker | [Agents](agents.md) |
| Need a tool | [Capas](capas.md) then back to Connections |
| Pass work to another team | [Handoffs](handoffs.md) / [Flows](flows.md) |
| Human gate | [My work](my-work.md) |

## Related

- [Key concepts — Department](../key-concepts.mdx#department)
- [Data rights](../data-rights.md)
- [How work moves](how-work-moves.md)
