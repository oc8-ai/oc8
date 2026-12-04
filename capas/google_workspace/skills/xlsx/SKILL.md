---
name: Excel workbooks (Google Workspace)
description: Use any time a spreadsheet file is the primary input or output - open, read, check, edit or fix an existing .xlsx, .xlsm, .xltx, .csv or .tsv (adding columns, formulas, formatting, charts, cleaning messy data), create a new workbook from scratch or from other data, or convert between tabular formats. Trigger when the person names or attaches a spreadsheet, even casually, and wants something done to it or produced from it; also for financial models, budgets, price lists and forms to fill in. German requests count too: "prüf die Excel", "mach mir eine Tabelle mit Formeln", "erstell eine Kalkulation als Excel", "bereinige die CSV und mach eine Excel-Datei daraus", "rechne die Mappe nach und finde die Fehler", "füg eine Spalte mit der Summe hinzu". The deliverable must be a spreadsheet file. Not when the deliverable is a Word document, a slide deck, a script or an online Google Sheets edit, even if tabular data is involved.
category: documents
auto_assign: true
source_id: office-skills/xlsx
requires_tools:
  - google_workspace
requires_runtime:
  - office
guardrails:
  - Never overwrite a file the person attached in place; work on a copy and deliver the result as a new file.
  - Write deliverables only under /workspace/output/; scratch work goes to /workspace/tmp/.
  - When a check fails and you cannot fix it, say so plainly instead of delivering a broken workbook.
  - Never deliver a workbook while recalc.py reports errors you introduced.
license: Complete terms in LICENSE.txt
---

# XLSX creation, editing, and analysis

## In this runtime

- **Before you start:** `command -v soffice`. If it prints nothing and the request only asks you to read, check or summarise a workbook, answer from the text oc8 already extracted from the attachment (in the conversation, or through `read_chat_file`) and say that the file itself could not be opened here. If the task needs a file created or changed, tell the person that spreadsheet work needs the office runtime image (`OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office`) and stop: without it formulas cannot be checked.
- **Files:** what the person attached, and a file you fetched with the connected system's download tool, is under `/workspace/input/`. Write the deliverable to `/workspace/output/<descriptive name>.xlsx` (that is how the person receives it); scripts and intermediate files go to `/workspace/tmp/`.
- **Putting it back:** when the person asked for the result in their drive, write it to `/workspace/output/<name>.xlsx` first, check it, then pass `file="/workspace/output/<name>.xlsx"` to the connected upload tool (a new file) or update tool (a new version of the file you fetched; when the download said the file was exported from a native file, also `convert_to_native=true`). oc8 hands the tool the file itself: never paste a file's content into `content`.
- **Tools:** write Python to `/workspace/tmp/*.py` and run it with `run_shell` (cwd `/workspace`). Use `run_program` only when the program also has to call the connected tools.
- **Scripts** are read-only under `/skills/xlsx/scripts/`; run them by absolute path.
- **Nothing to install, no internet.** `openpyxl`, `lxml`, `defusedxml` and LibreOffice are preinstalled. There is no `pandas`, and `markitdown` cannot read `.xlsx` here: use `openpyxl` and Python's `csv` module.

## Working loop

1. **Open:** read the input with two `load_workbook` passes (formulas, then cached values) — see gotchas.
2. **Change** it with `openpyxl`, saving to `/workspace/output/<name>.xlsx` (never back onto the input).
3. **Check:** `python /skills/xlsx/scripts/recalc.py /workspace/output/<name>.xlsx` and fix every error it reports; run it again until `status` is `success` (or only inherited, explained errors remain).
4. **Check the numbers** — mandatory, never skip it: `recalc.py` finds formula *errors*, not formulas that point at the wrong cells. Print every formula next to its computed value and compare with what the person asked for:

   ```bash
   python - <<'PY'
   from openpyxl import load_workbook
   f = load_workbook("/workspace/output/<name>.xlsx")
   v = load_workbook("/workspace/output/<name>.xlsx", data_only=True)
   for ws in f:
       for row in ws.iter_rows():
           for c in row:
               if isinstance(c.value, str) and c.value.startswith("="):
                   print(ws.title, c.coordinate, c.value, "=>", v[ws.title][c.coordinate].value)
   PY
   ```

   Every total must reference its own row or column (a column total in C sums C, not B), every cell the person asked for must hold a value (no empty total column), and one total worked out by hand must match. Fix, recalculate, look again.
   When `view_images` is in your tools, also look: `python /skills/xlsx/scripts/office/soffice.py --headless --convert-to pdf --outdir /workspace/tmp /workspace/output/<name>.xlsx`, then `pdftoppm -r 60 -png -l 2 /workspace/tmp/<name>.pdf /workspace/tmp/page` and view the first pages (cut-off columns, `####`, unreadable formatting).
5. **Deliver:** tell the person what changed, and name anything under `not_computed` or any error you could not fix.

| Task | Approach |
|---|---|
| **Create** or **edit** with formulas/formatting | `openpyxl` — see gotchas below |
| **Bulk data** in or out | `openpyxl` (`read_only=True` / `write_only=True` for big files) and `csv` |
| **Quick look** at a sheet | a short `openpyxl` script printing `ws.dimensions` and the first rows with coordinates |
| **Read** a model (formulas *and* values) | two `load_workbook` passes — see gotchas |

## Requirements for every output

- **Professional font** (Arial, Times New Roman) throughout, unless the user says otherwise.
- **Zero formula errors.** Never ship while `recalc.py` reports `errors_found`; the one exception is under `not_computed` below. If you think an error predates you, prove it: load the *original* with `data_only=True` and look at that cell. An error you introduced looks exactly like one you inherited.
- **Use formulas, never hardcoded results.** Write `sheet['B10'] = '=SUM(B2:B9)'`, not the Python-computed total. The sheet must recalculate when its inputs change.
- **Follow the user's spec literally.** Exact tab names, exact column headers, and the formula they spelled out. A redesign that computes something else fails, however elegant.
- **Document every assumption and hardcoded number** where the reader will see it — a cell comment, or an adjacent cell at a table's end. Cite a real source when one exists (`Source: Company 10-K, FY2024, Page 45, Revenue Note, [SEC EDGAR URL]`); when the number came from the user, say so plainly.
- **A workbook *you create* for someone to fill in** needs a short legend naming which cells to edit, and one example row of realistic values showing the expected format. Never add such a row to a file you were asked to edit.
- **Editing an existing file: match its conventions exactly.** They override every guideline here. Find its designated input cells first — a distinct font color, fill, or shading marks them — write only there, and leave every existing formula untouched.

## Recalculate (mandatory whenever the file contains formulas)

openpyxl writes formulas as strings with **no cached values**. Until you recalculate, every
formula cell reads back as `None` to anything reading cached values — `load_workbook(data_only=True)`
and most previewers.

```bash
python /skills/xlsx/scripts/recalc.py /workspace/output/model.xlsx [timeout_seconds]   # default 30
```

`recalc.py` **writes the computed values into the file you pass**, so pass your copy in `/workspace/output/`, never the attached original.
LibreOffice computes the formulas **on a copy**, only their values go into your file, and you get JSON:
`status` (`success` | `errors_found`), `total_formulas`, `total_errors`, and an
`error_summary` naming up to 100 cells per error type (`locations_truncated` says how many it
withheld — trust `total_errors`, not the length of the list). Fix what it names and run it
again. **JSON with an `error` key instead of a `status` means nothing was recalculated**, and
only that case exits non-zero — `errors_found` exits 0, so never treat a clean exit as a clean
workbook.

**Nothing outside the workbook is reached.** A workbook whose formulas call `WEBSERVICE`, `FILTERXML` or `DDE` is refused (an `error`, with the cells under `network_formulas`): tell the person, and to check the rest, replace those formulas with their values in a copy. Links to other workbooks are never updated; their formulas are listed under `not_computed`.

**A green recalc proves your formulas *evaluate*, not that they are *right*.** An off-by-one
range or a reference to the wrong row yields a clean, error-free file with wrong numbers.
Write 2–3 formulas first and check they pull the values you expect, before building out a grid.

**`not_computed` lists formulas LibreOffice cannot evaluate, even on `success`**: a function it lacks
(`_xlfn.XLOOKUP`, `_xlfn.LET`…) or a link to another workbook (`='[1]Returns Analysis'!$B$2`). They
keep what they held: after an openpyxl save, nothing until Excel opens it. For their numbers sooner,
read the original with `data_only=True`; keep the formulas. A sound formula depending on a listed one,
directly or not, reports `#NAME?` too: leave it and tell the user. A cell that tests one
(`IFERROR(B1,0)`) gets LibreOffice's fallback, and a kept value may be stale: say so. After editing
sheet XML, delete each changed formula's `<v>`: a mistake that keeps its value is listed, not reported.

## Choosing formulas that survive verification

LibreOffice implements fewer functions than Excel, and a formula it cannot evaluate has no value
until Excel opens the file.

- **Prefer Excel-2007-era functions** — `SUMIFS`, `INDEX`, `MATCH`, `IFERROR`, `SUMPRODUCT` — which need no prefix.
- **Six post-2007 functions work, but only with an `_xlfn.` prefix**, because openpyxl writes your formula into the XML verbatim and Excel stores post-2007 names prefixed (its UI hides the prefix): `_xlfn.TEXTJOIN`, `_xlfn.CONCAT`, `_xlfn.IFS`, `_xlfn.SWITCH`, `_xlfn.MAXIFS`, `_xlfn.MINIFS`. Written bare, each yields `#NAME?`.
- **Never use `XLOOKUP`, `XMATCH`, `SORT`, `FILTER`, `UNIQUE`, or `SEQUENCE`.** The runtime's LibreOffice cannot evaluate them, and one that can fills only the top-left cell of their result, since an openpyxl-written file has no spill metadata. Use `INDEX`/`MATCH` for lookups, and sort, filter, and de-duplicate in Python before writing the cells.
- **Formulas are written in English with commas** (`=SUMIFS(C:C,A:A,"x")`), whatever language the person's Excel shows (`SUMMEWENN`, `;`).
- A missing `)` is reported as `unbalanced brackets`. Too few arguments (`=ROUND(A1)`) is not: LibreOffice returns a value, and Excel may offer to repair the file.

## openpyxl gotchas

- **Reading a model takes two loads.** `data_only=True` yields cached values with the formulas gone; the default yields formula strings with no values. One pass cannot give you both.
- **`data_only=True` is destructive if you save.** That workbook has no formulas left, so saving replaces every one with a literal — permanently.
- **`data_only=True` on a file openpyxl just wrote returns `None` everywhere** — run `recalc.py` first. (A formula whose result is `""` also reads back as `None`.)
- **Merged cells: write the top-left anchor only.** Every other cell in the range is a `MergedCell` whose `.value` is read-only.
- **`.xlsm` loses its macros unless you pass `keep_vba=True`** to `load_workbook`.
- **A sheet name containing a space must be quoted** in a cross-sheet reference: `='Assumptions Inputs'!$B$5`. Unquoted, it evaluates to `#VALUE!`.
- **Saving an upload drops its text boxes, shapes and slicers.** First search `xl/drawings/` for `<xdr:sp ` (with the space) and look for an `xl/slicers/` part; if found, tell the user or edit the sheet XML directly.
- **Nothing mends a malformed workbook**: an unclosed quote in a number format (`'0.00 "USD'`), a defined name starting with `=`, or duplicate or empty table headers are saved as written, and Excel may offer to repair the file.
- **Partly bold or italic cell text is flattened** unless `load_workbook(rich_text=True)`; such a `.value` is then a `CellRichText`, not a `str`.
- **Every new formula needs its own `number_format`** (date, %, currency): nothing infers it, so a date shows as `45337` and 30% as `0.3`.
- **On every new chart set `chart.roundedCorners = False`, `.overlay = False` on its legend and on each title you gave it (`chart.legend`, `chart.title`, `chart.x_axis.title`…), and, if it has axes (not pie or doughnut), `chart.x_axis.delete = False` and `chart.y_axis.delete = False`**, or Excel may draw the title or legend over the plot, round the frame, or draw no axes.
- **With a `DateAxis`, set `chart.y_axis.crossAx = 500`**, or Excel may offer to repair the file.

## Financial models

Unless the user says otherwise, or the existing file already does something else.

**Color:** blue text (`0,0,255`) for hardcoded inputs and scenario levers · black for formulas ·
green (`0,128,0`) for links to another sheet · red (`255,0,0`) for links to another file ·
yellow fill (`255,255,0`) for key assumptions and cells the user should fill in.

**Numbers:** currency in the person's currency (`#,##0 €` or `$#,##0`), with the unit named in the header (`Umsatz (T€)`, `Revenue ($mm)`) · zeros
render as `-`, including in percentages (`#,##0;(#,##0);-`) · negatives in parentheses ·
percentages `0.0%`, **stored as fractions** (`0.15` renders `15.0%`; storing `15` renders
`1500.0%`) · valuation multiples `0.0x` · years as text (`"2024"`, never `2,024`).

**Structure:** every assumption in its own labeled cell, referenced by the formulas that use it
(`=B5*(1+$B$6)`, never `=B5*1.05`) · formulas consistent across every projection period, since a
lone edited cell mid-row is the commonest silent error · guard denominators that can be zero.

## Dependencies

All preinstalled: `openpyxl`, `lxml`, `defusedxml` · LibreOffice (`soffice`, through `/skills/xlsx/scripts/office/soffice.py`) · Poppler (`pdftoppm`)
