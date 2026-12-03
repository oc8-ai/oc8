# Office document skills (shared source)

The Word, Excel, PowerPoint and PDF skills that the `microsoft365` and
`google_workspace` capas ship. Edit them **here**, never in a capa:

```bash
python scripts/sync_office_skills.py           # copy into capas/<capa>/skills/<slug>/
python scripts/sync_office_skills.py --check   # what differs; exit 1 if anything does
```

The sync replaces `{{REQUIRES_TOOL}}` in each `SKILL.md` with the capa's
connection name (`microsoft365`, `google_workspace`) and removes files the
source no longer has. Each capa's `tests/test_office_skills.py` runs `--check`,
so a copy that drifted fails the test suite.

This folder sits at the repository root on purpose: capa discovery treats a
folder with a root `SKILL.md` as a capa, so the source must stay outside
`capas/`.

| Folder | Skill name | What the agent gets at run time |
|---|---|---|
| `docx/` | Word documents | `/skills/docx/scripts/` |
| `xlsx/` | Excel workbooks | `/skills/xlsx/scripts/` |
| `pptx/` | PowerPoint decks | `/skills/pptx/scripts/` |
| `pdf/` | PDF files | `/skills/pdf/scripts/`, `/skills/pdf/references/` |

Only `scripts/`, `references/` and `assets/` reach the run container; the
`SKILL.md` body is the instruction. The scripts need the office runtime image
(`ghcr.io/oc8-ai/agent-isolated-office`, `backend/Dockerfile.isolated-office`).

## Upstream

Adapted from [anthropics/skills](https://github.com/anthropics/skills) at commit
`6e83444ffacecd38b93d1be8381967de84a427f6` (Apache-2.0). The unmodified import
is its own commit (`chore(capas): import the upstream document skills at
6e83444`), so `git diff` against it shows every oc8 change; each skill's
`NOTICE` lists them. `scripts/office/schemas/` (XSD files) is not shipped.

To take a newer upstream: import it the same way (unmodified, schemas
removed, `pdf/FORMS.md` and `pdf/REFERENCE.md` moved to `pdf/references/`) in
one commit, re-apply the oc8 changes in the next, update the commit in this
file, the `NOTICE` files and `THIRD_PARTY_LICENSES.md`, run the sync, and bump
both capas' versions.
