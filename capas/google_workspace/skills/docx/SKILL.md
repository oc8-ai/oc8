---
name: Word documents (Google Workspace)
description: Use whenever a Word document (.docx, .dotx, legacy .doc) is the input or the deliverable - create, read, edit or review one. Covers letters, offers, contracts, reports, memos and templates with headings, tables of contents, page numbers or letterheads; find-and-replace; images; tracked changes (redlining) and comments; turning content into a polished Word file. German requests count too: "schreib mir einen Brief als Word-Datei", "erstell ein Angebot als Word-Dokument", "überarbeite den Vertrag mit Änderungsverfolgung", "füg Kommentare in das Dokument ein", "lies das angehängte Word-Dokument", "mach aus den Notizen ein Protokoll (docx)". Not for PDFs, spreadsheets, slide decks or Google Docs edited online.
category: documents
auto_assign: true
source_id: office-skills/docx
requires_tools:
  - google_workspace
requires_runtime:
  - office
guardrails:
  - Never overwrite a file the person attached in place; work on a copy and deliver the result as a new file.
  - Write deliverables only under /workspace/output/; scratch work goes to /workspace/tmp/.
  - When a check fails and you cannot fix it, say so plainly instead of delivering a broken document.
  - When redlining, every change you make must be a tracked change; never edit text silently.
license: Complete terms in LICENSE.txt
---

# DOCX creation, editing, and analysis

## In this runtime

- **Before you start:** `command -v soffice`. If it prints nothing and the request only asks you to read, check or summarise a document, answer from the text oc8 already extracted from the attachment (in the conversation, or through `read_chat_file`) and say that the file itself could not be opened here. If the task needs a file created or changed, tell the person that document work needs the office runtime image (`OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office`) and stop; do not hand over an unchecked file.
- **Files:** what the person attached, and a file you fetched with the connected system's download tool, is under `/workspace/input/`. Write the deliverable to `/workspace/output/<descriptive name>.docx` (that is how the person receives it); everything else (scripts, unpacked folders, renders) goes to `/workspace/tmp/`.
- **Putting it back:** when the person asked for the result in their drive, write it to `/workspace/output/<name>.docx` first, check it, then pass `file="/workspace/output/<name>.docx"` to the connected upload tool (a new file) or update tool (a new version of the file you fetched; when the download said the file was exported from a native file, also `convert_to_native=true`). oc8 hands the tool the file itself: never paste a file's content into `content`.
- **Tools:** run commands and your own scripts with `run_shell` (cwd `/workspace`). Use `run_program` only when the program also has to call the connected tools.
- **Scripts** are read-only under `/skills/docx/scripts/`; run them by absolute path and write their output elsewhere.
- **Nothing to install, no internet.** `docx` (npm), `python-docx`, `lxml`, `defusedxml`, LibreOffice and Poppler are preinstalled. There is no `pandoc` and no `zip` command; use the commands below.
- **Seeing the document:** check renders by their text (`pdftotext`) and page count (`pdfinfo`); only when `view_images` is in your tools can you also look at them (see Verify).

## Working loop

1. **Open:** copy the input to `/workspace/tmp/` and read it.
2. **Change** it with the scripts below (or create a new document with docx-js).
3. **Check:** `python /skills/docx/scripts/office/validate.py <file>` passes, and the PDF render has the text and page count you expect. Fix and re-check until it does.
4. **Deliver** to `/workspace/output/` and tell the person what changed.

A `.docx` is a ZIP archive of XML files. Choose your approach by task:

| Task | Approach |
|---|---|
| **Create** a new document | Write a `docx` (npm) script — see gotchas below |
| **Edit** an existing document | unpack → edit `word/document.xml` → pack (docx-js cannot open existing files) |
| **Read** content | `python /skills/docx/scripts/office/soffice.py --headless --convert-to txt:Text --outdir /workspace/tmp file.docx`, or `python-docx` for paragraphs, styles and tables |

## Creating with docx-js — gotchas

`docx` is preinstalled: write the script to `/workspace/tmp/make.js` (a file, not `node -e`), `require('docx')` directly and run it with `node /workspace/tmp/make.js`. Start from this skeleton, which runs as is; content always goes into `sections: [{ children: [...] }]`:

```js
const fs = require("fs");
const { Document, Packer, Paragraph, TextRun, HeadingLevel, AlignmentType,
        Table, TableRow, TableCell, WidthType } = require("docx");

const cell = (text, width) => new TableCell({
  width: { size: width, type: WidthType.DXA },
  children: [new Paragraph({ children: [new TextRun(text)] })],
});

const doc = new Document({
  styles: { default: { document: { run: { font: "Arial", size: 22 } } } },
  sections: [{
    properties: {},
    children: [
      new Paragraph({ heading: HeadingLevel.HEADING_1, children: [new TextRun("Title")] }),
      new Paragraph({ alignment: AlignmentType.RIGHT, children: [new TextRun("Date")] }),
      new Paragraph({ children: [new TextRun({ text: "Bold", bold: true }), new TextRun(" and plain.")] }),
      new Table({
        width: { size: 9000, type: WidthType.DXA },
        columnWidths: [6000, 3000],
        rows: [new TableRow({ children: [cell("Item", 6000), cell("Amount", 3000)] })],
      }),
    ],
  }],
});

Packer.toBuffer(doc).then((buf) => fs.writeFileSync("/workspace/tmp/out.docx", buf));
```

If the same error comes back twice, stop retrying that call: read the message, change the approach. The footguns:

- **Page size defaults to A4.** For US Letter set `page: { size: { width: 12240, height: 15840 } }` (DXA; 1440 = 1″).
- **Landscape:** pass portrait dimensions and `orientation: PageOrientation.LANDSCAPE` — docx-js swaps width/height internally.
- **Tables need dual widths:** set `columnWidths` on the table AND `width` on every cell, both in `WidthType.DXA` (PERCENTAGE breaks in Google Docs). Column widths must sum to the table width.
- **Table shading:** use `ShadingType.CLEAR`, never `SOLID` (renders black).
- **Lists:** never insert `•` literally; use a `numbering` config with `LevelFormat.BULLET`.
- **`ImageRun` requires `type:`** (`"png"`, `"jpg"`, …).
- **`PageBreak` must be inside a `Paragraph`.**
- **Never use `\n`** — use separate `Paragraph` elements.
- **Headings:** style every level you use (`title`, `heading1`, `heading2`…) in `styles.default`: `heading1: { run: { font: "Arial", size: 32, bold: true }, paragraph: { spacing: { before: 240, after: 120 }, keepNext: true } }`. Every level needs its own font (even with a document default), `before` and `after` (even if 0) and `keepNext`: the built-in styles set none of them.
- **TOC:** headings must use built-in `HeadingLevel.*`; custom heading styles need `outlineLevel` set or they won't appear.
- **Don't use a table as a horizontal rule** — use a paragraph bottom border instead.
- **Dot-leader / right-aligned-on-same-line:** use `PositionalTab` (`alignment: PositionalTabAlignment.RIGHT`, `leader: PositionalTabLeader.DOT`) inside a `TextRun`, not literal `.` or space padding.

## Verify the output

After writing a `.docx`, pack it without folder entries (Word has refused a file that has them when opened through a cloud co-editing service), validate it, and render it:

```bash
python /skills/docx/scripts/office/pack.py /workspace/tmp/out.docx /workspace/output/out.docx
python /skills/docx/scripts/office/validate.py /workspace/output/out.docx
cd /workspace/tmp && python /skills/docx/scripts/office/soffice.py --headless --convert-to pdf /workspace/output/out.docx
pdfinfo out.pdf | grep Pages; pdftotext -layout out.pdf - | head -80
```

When `view_images` is in your tools, also `pdftoppm -r 60 -png -l 2 /workspace/tmp/out.pdf /workspace/tmp/page` and view the first pages; fix what looks wrong.

`validate.py` prints `XSD schemas not available; ran structural checks only` here: the schema files are not shipped; every other check runs.

## Editing existing documents

Legacy `.doc` files must be converted first: `python /skills/docx/scripts/office/soffice.py --headless --convert-to docx --outdir /workspace/tmp file.doc`.

```bash
cd /workspace/tmp
python3 -c "import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall('unpacked')" /workspace/input/doc.docx   # not unzip, which restores symlinks — docx from external parties is untrusted
python /skills/docx/scripts/merge_runs.py unpacked/   # coalesce fragmented runs so text is findable
# edit unpacked/word/document.xml in place — do NOT reformat or pretty-print
python /skills/docx/scripts/office/pack.py unpacked/ /workspace/output/doc-edited.docx
python /skills/docx/scripts/office/validate.py /workspace/output/doc-edited.docx --original /workspace/input/doc.docx   # --auto-repair fixes common issues
# redlining? add --author "<the name you redlined under>" to check every edit is tracked
```

Word splits text across many `<w:r>` runs (revision ids, spell-check markers), so a phrase you can see in the document often doesn't exist as a contiguous string in the XML. `merge_runs.py` merges adjacent identically-formatted runs in `word/document.xml` without changing content or rendering; it also accepts a `.docx` directly (`python /skills/docx/scripts/merge_runs.py doc.docx -o merged.docx`).

**Tracked changes:** when redlining, validate with `--author "<the name you redlined under>"` (needs `--original`) — it reports any text you changed without a `<w:ins>`/`<w:del>` around it, which is easy to do by accident and invisible in the accepted view. Wrap runs in `<w:ins>`/`<w:del>` with `w:id`, `w:author`, `w:date` attributes. Inside `<w:del>`, the text element is `<w:delText>`, not `<w:t>`. A deleted paragraph mark (`<w:pPr><w:rPr><w:del w:id=".." w:author=".." w:date=".."/></w:rPr></w:pPr>`) means "merge this paragraph into the next" — so deleting a paragraph outright is that plus a `<w:del>` around every run. The `<w:del/>` must come before the rPr's other children; their order is schema-enforced. Redline under your own agent name unless the person names someone.

To produce a clean copy with all tracked changes accepted: `python /skills/docx/scripts/accept_changes.py in.docx out.docx`.

Accepting a deleted paragraph mark should join that paragraph to the one below it, so a paragraph whose runs are *all* deleted vanishes. Word does this; `accept_changes.py` (LibreOffice) joins them correctly, except when the deleted paragraph is followed by an empty spacer paragraph — it then strips the deleted text but leaves the emptied paragraph behind, which reads as a stray empty bullet when it was auto-numbered. An empty bullet there is an artifact of that view, not a defect in the document. Check paragraph deletions in the XML.

## Comments

Comments require six cross-linked files. Use the helper — directory mode when you'll also be editing `document.xml` (saves an unpack/pack cycle), `.docx`-direct mode otherwise. Pass `--author` (your agent name) and `--initials`:

```bash
# Against an already-unpacked directory (preferred when also placing markers)
python /skills/docx/scripts/comment.py unpacked/ "Fees & expenses cap is too low" --author "<your name>"
python /skills/docx/scripts/comment.py unpacked/ "Agreed" --parent 0 --author "<your name>"

# Against a .docx directly
python /skills/docx/scripts/comment.py contract.docx "This cap is too low" -o /workspace/output/contract-annotated.docx --author "<your name>"
```

The script writes `comments.xml`, `commentsExtended.xml`, `commentsIds.xml`, `commentsExtensible.xml`, the relationships, and the content-type overrides. Comment IDs are auto-assigned. It then prints the `<w:commentRangeStart>`/`<w:commentRangeEnd>`/`<w:commentReference>` snippet to add to `word/document.xml` so the comment anchors to specific text — until you place those markers, the comment exists but is not visible.

## Dependencies

All preinstalled: `docx` (npm) · `python-docx`, `lxml`, `defusedxml` · LibreOffice (`soffice`, through `/skills/docx/scripts/office/soffice.py`) · Poppler (`pdftotext`, `pdfinfo`, `pdftoppm`)
