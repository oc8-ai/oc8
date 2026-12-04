---
name: PowerPoint decks (Google Workspace)
description: Use any time a .pptx or .potx file is involved in any way - as input, output, or both. Covers creating slide decks, pitch decks and presentations; reading or extracting text from a deck (even if the text is used elsewhere, like in a mail or summary); editing or updating existing presentations; combining or splitting slide files; templates, layouts, speaker notes and comments. Trigger whenever the person mentions a deck, slides, a presentation or a .pptx file. German requests count too: "mach mir eine Präsentation aus dem Bericht", "erstell Folien zum Quartalsergebnis", "überarbeite die PowerPoint", "fass die Präsentation zusammen", "füg eine Folie mit den Zahlen hinzu", "bau das in unsere Vorlage ein".
category: documents
auto_assign: true
source_id: office-skills/pptx
requires_tools:
  - google_workspace
requires_runtime:
  - office
guardrails:
  - Never overwrite a file the person attached in place; work on a copy and deliver the result as a new file.
  - Write deliverables only under /workspace/output/; scratch work goes to /workspace/tmp/.
  - When a check fails and you cannot fix it, say so plainly instead of delivering a broken deck.
license: Complete terms in LICENSE.txt
---

# PPTX creation, editing, and analysis

## In this runtime

- **Before you start:** `command -v soffice`. If it prints nothing and the request only asks you to read, check or summarise a deck, answer from the text oc8 already extracted from the attachment (in the conversation, or through `read_chat_file`) and say that the file itself could not be opened here. If the task needs a file created or changed, tell the person that deck work needs the office runtime image (`OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office`) and stop; do not hand over an unchecked deck.
- **Files:** what the person attached, and a file you fetched with the connected system's download tool, is under `/workspace/input/`. Write the deliverable to `/workspace/output/<descriptive name>.pptx` (that is how the person receives it); generator scripts, unpacked folders and renders go to `/workspace/tmp/`.
- **Putting it back:** when the person asked for the result in their drive, write it to `/workspace/output/<name>.pptx` first, check it, then pass `file="/workspace/output/<name>.pptx"` to the connected upload tool (a new file) or update tool (a new version of the file you fetched; when the download said the file was exported from a native file, also `convert_to_native=true`). oc8 hands the tool the file itself: never paste a file's content into `content`.
- **Tools:** run commands and your own scripts with `run_shell` (cwd `/workspace`). Use `run_program` only when the program also has to call the connected tools.
- **Scripts** are read-only under `/skills/pptx/scripts/`; run them by absolute path and write their output elsewhere.
- **Nothing to install, no internet.** `pptxgenjs` (npm), `python-pptx`, `Pillow`, `lxml`, `defusedxml`, LibreOffice and Poppler are preinstalled; no icon libraries, no `zip` command.
- **Seeing the deck:** `render_check.py` does the visual QA as text: it renders the deck and reports overflow, cut-off text and shapes past the edge. Only when `view_images` is in your tools can you also look at it (see the check below).


## Keep it lean

Every command's output stays in your context for the rest of the task, so read only what you need:

- **Never `cat` slide XML, rels, `[Content_Types].xml` or a script's source.** Read a deck with `slide_text.py`, list its layouts with `append_slide.py deck.pptx --list-layouts`, and run any script with `--help`. When you must look into XML, `grep -o` the one element you need.
- **Write generator code to a file** (`/workspace/tmp/make.js`) and run it; on an error, fix the line it names — do not paste the whole script again.
- **If the same error comes back twice, stop and change the approach** (another slide type, another script, shorter content).
- Read `reference/custom-slides.md` only when the kit has no slide type for what you need.

## Pick the path

| Task | Do this |
|---|---|
| **Create** a deck (any length, from scratch or from notes, a report, a mail) | `deck_kit.js` — below. Do not hand-place shapes with pptxgenjs. |
| **Create** a deck on a company template (.potx/.pptx the person gives) | see "Company template" below |
| **Add** a slide to a deck you were given | `python /skills/pptx/scripts/append_slide.py in.pptx -o out.pptx --title "…" --bullet "…" [--after N]` — uses the deck's own layout, so it matches |
| **Change text** on existing slides, reorder, delete, or fill a template | the unpack → edit → pack flow below |
| **Read** a deck | `python /skills/pptx/scripts/slide_text.py deck.pptx` |

### Company template

Two ways; pick one:

- **Their exact master** (the company wants its own layouts, logo placement, footer): `python /skills/pptx/scripts/template_deck.py tpl.potx --list-layouts`, write `/workspace/tmp/spec.json` (`{"slides": [{"layout": "<name>", "title": "…", "subtitle"/"bullets"/"table": {header, rows}/"image"/"notes": …}]}`; `--help` shows it), then `template_deck.py tpl.potx /workspace/tmp/spec.json -o /workspace/output/deck.pptx`. It fills the layouts' placeholders, removes unused ones and the template's sample slides.
- **Otherwise** the kit in their brand: `python /skills/pptx/scripts/brand_from_template.py tpl.potx > /workspace/tmp/brand.json` gives `{theme, logo}` for `createDeck({ theme: brand.theme, logo: brand.logo || undefined })`. A `fontNote` there means the check renders that font with a substitute: keep text well inside the limits.

## Creating a deck with the design kit

`/skills/pptx/scripts/deck_kit.js` is a finished slide design: you supply content, it does layout, typography, color and spacing on one grid (16:9 wide), dark title/section/closing slides and light content slides. Run `node /skills/pptx/scripts/deck_kit.js` once to print every slide type with its limits.

```js
// /workspace/tmp/make.js — run with: node /workspace/tmp/make.js
const { createDeck } = require("/skills/pptx/scripts/deck_kit.js");
(async () => {
  const deck = createDeck({
    title: "Q1 review", footer: "Northwind · Q1 review",
    theme: { primary: "286BFF", secondary: "20D4BF", dark: "0B1020" },  // brand colors, hex without #
    logo: "/workspace/input/logo.png",                                     // optional
  });
  deck.title({ title: "Q1 review", subtitle: "Results and what we do next", meta: "April 2027" });
  deck.agenda({ items: ["Results", "Customers", "Plan for Q2"] });
  deck.stats({ title: "Q1 in numbers", stats: [{ value: "€2.4M", label: "Revenue", detail: "+18% vs. Q4" }, { value: "312", label: "New customers" }] });
  deck.chart({ title: "Revenue by month", type: "column", labels: ["Jan", "Feb", "Mar"], series: [{ name: "Revenue", values: [710, 790, 900] }], unit: "k€", takeaway: "March was the strongest month since launch." });
  deck.cards({ title: "Plan for Q2", cards: [{ title: "Expand", text: "Two new regions" }, { title: "Retain", text: "Onboarding program" }, { title: "Hire", text: "Five engineers" }] });
  deck.closing({ title: "Next steps", steps: ["Approve the Q2 budget", "Start the hiring round"] });
  await deck.save("/workspace/output/q1-review.pptx");
})().catch((e) => { console.error(e.message); process.exit(1); });
```

Slide types: `title`, `agenda`, `section`, `points` (numbered points + optional big takeaway), `stats` (2–4 big numbers), `cards` (3–4, or a 2×2/2×3 grid), `compare` (two columns, one highlighted), `process` (3–6 steps / timeline), `chart` (native column/bar/line/pie/doughnut + takeaway), `table`, `quote`, `closing`. Each takes `notes` for speaker notes.

- **Content is the job.** One message per slide, a title that says the point ("Revenue grew 18%", not "Revenue"), short phrases instead of sentences. When the kit throws "has N characters; at most M fit", shorten or split — never work around the limit.
- **Vary the slide types** — no two `points` slides in a row; turn numbers into `stats` or `chart`, steps into `process`, options into `compare`.
- **Brand:** use the colors, fonts and logo the person, their attachments or the agent's instructions give. Without any, keep the kit's defaults. Fonts stay Arial or Calibri unless a brand font is named (others render inexactly in the check).
- **A custom slide** the kit has no type for: build it on `deck.pres` with `deck.theme` colors on the same grid — see `reference/custom-slides.md`.

## Changing a template's slides (unpack → edit XML → pack)

Pick layouts first: `python /skills/pptx/scripts/thumbnail.py template.pptx template-thumbs` writes a labeled grid of every slide and prints the file(s) it created — `template-thumbs.jpg`, split into `template-thumbs-N.jpg` past 12 slides. **Always pass that second argument, named after the deck.** It defaults to `thumbnails`, so two decks thumbnailed in one directory silently overwrite each other's grids — the first deck's are simply gone (when `view_images` is in your tools, view the grid; otherwise you cannot see it, so map layouts from `slide_text.py` and `template_deck.py template.potx --list-layouts`, which names the slides using each layout). Use them to map each content section onto a template slide, and vary the layouts — don't put every section on the same title-and-bullets slide.

```bash
cd /workspace/tmp
python3 -c "import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall('unpacked')" /workspace/input/deck.pptx
python /skills/pptx/scripts/add_slide.py unpacked/ slide2.xml --after slide2.xml   # duplicate a slide (or slideLayoutN.xml); prints the new slide's path
# reorder / delete slides = edit <p:sldIdLst> in ppt/presentation.xml
python /skills/pptx/scripts/clean.py unpacked/                       # after deletions: removes orphaned slides, media, rels
# edit slide content in ppt/slides/slideN.xml
python /skills/pptx/scripts/office/pack.py unpacked/ /workspace/output/deck-edited.pptx
python /skills/pptx/scripts/office/validate.py /workspace/output/deck-edited.pptx --original /workspace/input/deck.pptx
```

- **Do all structural work — add, delete, reorder — before editing any slide's content.** `add_slide.py` copies a slide file verbatim, so duplicating after you edit clones the edited content; and `clean.py` deletes any slide missing from `<p:sldIdLst>`, including one you just wrote.
- **Never copy a slide file by hand** — `add_slide.py` does every registration a new slide needs and reports what it made (`Created ppt/slides/slide17.xml from slide2.xml`). It also works directly on a file: `add_slide.py deck.pptx slide2.xml -o out.pptx` — **pass `-o`, or it rewrites the input deck in place.** A duplicated slide still *references* its source's chart/SmartArt/embedded-object parts rather than cloning them, so editing one slide's chart changes the other's.
- **If you use `python-pptx`**, three things it won't do: duplicate a slide (its only entry point is `add_slide(layout)`), preserve formatting through `text_frame.text = "..."` (that collapses the paragraph to a single unstyled run — assign `run.text` instead), or read the SVG/EMF most template art uses (`add_picture` raises `UnidentifiedImageError`).
- Legacy `.ppt` must be converted first: `python /skills/pptx/scripts/office/soffice.py --headless --convert-to pptx --outdir /workspace/tmp file.ppt`. `.potx` templates unpack and pack identically — keep the `.potx` extension on the output.
- To reuse a template icon or image, duplicate a slide or layout that already contains it.

When filling in a template:

- If you script an XML transform, parse with `defusedxml.minidom` — round-tripping OOXML through `xml.etree.ElementTree` rewrites namespace prefixes and corrupts the deck.
- **Template slots ≠ source items.** If the template shows 4 team members and you have 3, delete the 4th member's entire group (image + text boxes), not just its text — then check for orphaned visuals in QA.
- One `<a:p>` per list item — never concatenate items into a single paragraph. Copy the sibling `<a:pPr>` to preserve spacing, and put `b="1"` on the `<a:rPr>` of titles, section headers, and inline labels (`Status:`, `Owner:`).
- Let bullets inherit from the layout; only add `<a:buChar>`, `<a:buAutoNum>` (numbered), or `<a:buNone>` to override — never a literal `•` in the text.
- Text with leading or trailing spaces needs `xml:space="preserve"` on its `<a:t>`.

## Deck content and flow

- **One message per slide.** A deck goes theme by theme, message by message.
- **A common structure is the pyramid:** the main message up front, an executive summary that previews the sections, the sections themselves, then a conclusion, usually with next steps that act on the findings.
- **Match the structure to the size of the deck.** A short deck might not need an introduction and a conclusion; a long deck might need dividers between topics.
- **Build toward what the deck is for:** a decision, consensus, a celebration, resolving a disagreement, or opening a discussion.
- **Build for how it will be used.** A live deck gets narration and possibly discussion; a pre-read has to carry the whole narrative itself. An executive audience in a live meeting needs few words and highly visual slides. Detailed, word-heavy slides are sometimes right for subject-matter experts or for a deck read offline. Analytical reports lean on charts and tables.
- **Size a live deck to the talk:** about 1.5 to 2 minutes per slide, with time left for questions if there will be any.

## Check before you deliver (required)

```bash
python /skills/pptx/scripts/office/validate.py /workspace/output/deck.pptx            # add --original in.pptx for a template-based deck
python /skills/pptx/scripts/render_check.py /workspace/output/deck.pptx               # overflow, cut-off text, shapes past the edge
python /skills/pptx/scripts/slide_text.py /workspace/output/deck.pptx | grep -iE "lorem|ipsum|\bTODO|\[insert|x{3,}"   # leftover placeholder text
```

Fix what they report in the generator (or with `append_slide.py` / the XML flow) and run them again; then say in two or three lines what the deck contains. `render_check.py` cannot see charts here (the hardened renderer leaves them blank) — the kit builds them natively, so trust the data you passed. Shapes named `decor-bleed-*` run off the slide on purpose.

**Look at it** (only when `view_images` is in your tools): `python /skills/pptx/scripts/thumbnail.py /workspace/output/deck.pptx /workspace/tmp/thumbs` writes a slide grid `thumbs.jpg` (`thumbs-1.jpg`, `thumbs-2.jpg`, … for a long deck); for single slides, `python /skills/pptx/scripts/office/soffice.py --headless --convert-to pdf --outdir /workspace/tmp /workspace/output/deck.pptx && pdftoppm -r 60 -png /workspace/tmp/deck.pdf /workspace/tmp/slide` (`ls /workspace/tmp` for the names). View 1–4 images, fix what looks wrong (overlapping or cut-off text, empty areas, weak contrast), render and view again — at most 2 rounds. Charts render blank here: do not judge them.

## Converting to PDF

When the person wants a PDF of the deck:

```bash
python /skills/pptx/scripts/office/soffice.py --headless --convert-to pdf --outdir /workspace/output /workspace/output/output.pptx
```

**After fixes, convert again** — the PDF must be regenerated from the edited `.pptx`.

## Dependencies

All preinstalled: `pptxgenjs` (npm) · `python-pptx`, `Pillow`, `defusedxml`, `lxml` (slide_text, thumbnail, clean, validate, render_check) · LibreOffice (`soffice`, through `/skills/pptx/scripts/office/soffice.py`) · Poppler (`pdftotext`, `pdftoppm`)
