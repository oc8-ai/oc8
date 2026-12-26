# Company overview

The company overview is a map of the records in your connected systems: which
customers, orders, invoices or tickets there are, how they belong together, what
happened to them, and what your agents did with them.

It is a map, not a copy. The systems stay the place where your data is, and oc8
never writes to a system for the overview.

In this version you **switch systems on and look after them in the app**. There
is no page yet that shows the map itself, and agents do not read it yet. Its
content is available through the [API](#api).

**Odoo** is the only system that can be taken in. Capas you build yourself
cannot.

## What is in it

| From Odoo | What oc8 keeps |
|-----------|----------------|
| **Companies and people** | Name, job position, city, country, VAT number, email address, website, which company they belong to |
| **Addresses** of a company or person (invoice, delivery, other) | Name and whose address it is |
| **Leads and opportunities** | Name, stage, expected closing date, customer |
| **Quotations and orders** | Number, status, dates, **total and untaxed amount**, currency, the customer's reference, customer |
| **Invoices, bills and credit notes** | Number, status, payment status, dates, **total, untaxed and open amount**, currency, reference, customer or supplier |
| **Helpdesk tickets** | Subject, number, stage, priority, closing date, customer |
| **Projects** | Name, start and end date, customer |
| **Tasks** | Name, stage, status, due date, priority, project, parent task, customer |

For each record oc8 also keeps its Odoo id, when it was created and changed, and
whether it is archived.

**The totals of orders and invoices are kept.** You see them only if the area of
the record (Sales or Accounting) is released to your department, or your own
Odoo login shows you these fields.

**Left out:** employees and the contacts of your own users, tasks without a
project, and every other kind of accounting entry, such as salaries and bank
statements. A person who belongs to no company is taken in only when another
record names them.

**Never read for the overview:** notes, descriptions, messages, attachments,
the lines of orders and invoices (and so the price of a single item), phone
numbers, street addresses and bank details.

It also keeps **what happened**: a record was created, moved to another status,
confirmed, paid or cancelled. From work in oc8 it keeps that an agent created
or changed a record, that somebody approved or rejected such a step (with the
reason they typed), that work was handed on, and that a task was finished or
failed. Nothing is kept from private chats with Oscar, temporary chats, personal
agents or test runs.

With the update to 0.87.0, the changes agents made in the **90 days before** are
added once. Changes for which oc8 had not stored which connection they went
through are left out: nobody can tell which system they were made in.

What happened is kept for **24 months**. A record stays as long as it is in Odoo
and Odoo stays switched on.

## Switch a system on

Only **administrators** can do this.

1. Connect Odoo for the organisation. oc8 then offers **Add to the company
   overview**. For a system connected earlier, open **Connections**, tab
   **Organisation**, find **Company overview** and choose **Add**.
2. Check the preview. It shows about how many records of each kind would be
   read and which departments would see them now. No record is shown, and
   nothing is stored yet. It can take a minute.
3. Choose **Add to the company overview**. Best use a login that can only read.

oc8 reads the open records and those changed in the last 90 days first, then
the older ones. After that it looks for changes about every five minutes.
Records deleted in Odoo disappear after the next night, with their history.

If many records of one kind are suddenly missing (more than five, and more than
a fifth of that kind), oc8 removes nothing and asks an administrator. Choose
**Yes, remove them here too** if they were deleted on purpose, or
**Read again, remove nothing** if not.

**Pause** stops reading and keeps what is there. **Switch off** takes the
records and their history out of the overview. What people corrected is kept.
The records are also removed and read anew when the connection is renamed or its
login leads to another address or database. They are removed when the login is
deleted.

A backup does not contain the map, only what people corrected (record ids and
who decided, no names or content). **After a restore, switch your systems on
again.**

### Invoices in Odoo

It depends on the login:

- **Directly:** invoices are in none of the ready-made areas. In the login,
  under **Areas**, **Other**, add `account.move` with **Read**.
- **Through the add-on "MCP Server":** the add-on's settings in Odoo must allow
  invoices.

The same applies to every other kind: what the login cannot read is not in the
overview. The preview names it.

Odoo 16 and later are meant to work. In Odoo 16 a task shows as neither open nor
done, and employees' expenses appear as supplier invoices.

## Who sees what

You see a record only if you may see it under [data rights](data-rights.md):

- **Your department has a release** for its area (Contacts, Sales, Accounting,
  Support, Projects). You then see all records of that area. The release counts
  only if the department's login leads to the same Odoo address and database as
  the overview.
- **You have your own login** to that Odoo and database. Odoo then decides what
  you additionally see.

**Administrators see nothing extra.** For something you may not see, oc8 answers
as if it did not exist.

- A person without a company shows only if you also see a record that names
  them.
- Two people can see the same records grouped differently, because grouping uses
  only the records the viewer may see.
- From work in oc8 you see an entry only if you may see everything that run had
  read by then. Colleagues are named.

The same rules are ready for agents, for when they read the overview: an agent
is limited by releases and by its own rules. If a rule says that a person must
approve a read first, that kind is closed to the agent here. Your personal agent
sees what you see. Other people's personal agents give you nothing.

### What your own login may miss

Records that only your own login opens are looked up in Odoo while you ask. So
some may be missing:

- Every word must be in the name as Odoo stores it. Accents count, unless your
  Odoo ignores them.
- A VAT number typed with blanks in Odoo may not be matched.
- A search takes only the 100 most recently changed matches of each kind. Lists
  of changes and suggestions have similar limits.
- Something that happened only in oc8, such as a rejected approval, can be
  missing from the list of changes.
- If your login may not read some fields of a record, it shows with its name
  only.

Every answer to you carries the same mark that your own login decided, whether
or not anything is missing. The first question after a while takes some seconds
longer, as oc8 signs in to Odoo with your login. If Odoo does not answer within
about ten seconds, or twenty for how two things are connected, the answer says
so. This holds for "nothing found" too: there may be something that Odoo did not
show in time. What Odoo said about your rights is remembered for up to five
minutes.

## The same thing, or not

With more than one Odoo system, oc8 recognises the same company or person. It
joins them by itself only when this is safe, for example the same VAT number on
exactly one company in each. When in doubt, such as the same website domain, it
only suggests.

**Administrators, department managers and heads of departments** can answer
"same" or "different", and take an answer back. You must see both records. The
answer then holds for everyone. A role you built yourself needs both rights,
`world:view` and `world:correct`.

## Look things up live

For a company or person, three questions can be asked directly to Odoo: **open
invoices**, **open tickets**, and **quotations and orders**.

- A question is offered only if you could make that call right now without
  anybody approving it. For a person, one of their departments must have Odoo
  switched on. A department that limits the number of calls gets none.
- It uses your own login if you have one, otherwise the one a normal call would
  use.
- The answer is not stored. The [audit log](ui/audit.md) notes who asked which
  question and with whose login, not about whom and not the result.
- Each person can ask 20 questions a minute.

With your own login, at most **three** questions to the overview can be open at
the same time, live or not. One more is refused with "too many" (429); ask again
in a moment.

## API

All paths are under `/api/v1/world`.

| Path | For |
|------|-----|
| `GET /systems` | Which systems you can reach |
| `GET /search`, `GET /things/{id}` | Find a record and see what belongs to it |
| `GET /path`, `GET /changes` | How two records are connected; what changed |
| `GET /things/{id}/queries`, `POST /things/{id}/queries/{key}` | The live questions |
| `GET /suggestions`, `POST` and `DELETE /corrections` | Same or not |

## Related

- [Data rights](data-rights.md)
- [Departments](ui/departments.md)
- [Audit log](ui/audit.md)
