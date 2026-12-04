---
name: PDF files (Google Workspace)
description: Use whenever the person wants anything done with PDF files - reading or extracting text and tables, merging several PDFs into one, splitting one apart, rotating or cropping pages, adding a watermark, creating a new PDF, filling in a PDF form, encrypting or decrypting, extracting images. If a .pdf is attached or a PDF is asked for, use this skill. German requests count too: "füll das PDF-Formular aus", "führ die PDFs zusammen", "teil das PDF in einzelne Seiten", "zieh die Tabelle aus dem PDF in eine Excel", "was steht in dem angehängten PDF", "mach daraus ein PDF", "dreh die Seiten im PDF". For a Word, Excel or PowerPoint deliverable use that skill; it can also export a PDF.
category: documents
auto_assign: true
source_id: office-skills/pdf
requires_tools:
  - google_workspace
requires_runtime:
  - office
guardrails:
  - Never overwrite a file the person attached in place; work on a copy and deliver the result as a new file.
  - Write deliverables only under /workspace/output/; scratch work goes to /workspace/tmp/.
  - When a check fails and you cannot fix it, say so plainly instead of delivering a broken PDF.
  - Never remove a password or protection from a PDF unless the person gave you the password for that purpose.
license: Complete terms in LICENSE.txt
---

# PDF Processing Guide

## In this runtime

- **Before you start:** `command -v pdftotext`. If it prints nothing and the request only asks you to read, check or summarise a PDF, answer from the text oc8 already extracted from the attachment (in the conversation, or through `read_chat_file`) and say that the file itself could not be opened here. If the task needs a file created or changed, tell the person that PDF work needs the office runtime image (`OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office`) and stop.
- **Files:** what the person attached, and a file you fetched with the connected system's download tool, is under `/workspace/input/`. Write the deliverable to `/workspace/output/<descriptive name>.pdf` (that is how the person receives it); scripts, page images and intermediate files go to `/workspace/tmp/`.
- **Putting it back:** when the person asked for the result in their drive, write it to `/workspace/output/<name>.pdf` first, check it, then pass `file="/workspace/output/<name>.pdf"` to the connected upload tool (a new file) or update tool (a new version of the file you fetched; when the download said the file was exported from a native file, also `convert_to_native=true`). oc8 hands the tool the file itself: never paste a file's content into `content`.
- **Tools:** write Python to `/workspace/tmp/*.py` and run it with `run_shell` (cwd `/workspace`). Use `run_program` only when the program also has to call the connected tools.
- **Scripts** are read-only under `/skills/pdf/scripts/`; run them by absolute path. Read the guides with `cat /skills/pdf/references/FORMS.md` (form filling) and `/skills/pdf/references/REFERENCE.md` (advanced use).
- **Nothing to install, no internet.** Preinstalled: `pypdf`, `pdfplumber`, `pypdfium2`, `Pillow`, `openpyxl`, Poppler (`pdftotext`, `pdfinfo`, `pdfimages`, `pdftoppm`, `pdfunite`, `pdfseparate`) and LibreOffice (through `/skills/pdf/scripts/office/soffice.py`). **Not** available: `reportlab`, `qpdf`, `pdftk`, `pandas`, OCR (`tesseract`), JavaScript PDF libraries. A scanned PDF without a text layer cannot be read here: say so.
- **You cannot see images here.** Work from extracted text, coordinates and form-field data.

## Working loop

1. **Open:** copy the input to `/workspace/tmp/`; `pdfinfo` it and extract its text.
2. **Change** it with `pypdf` or the scripts below (forms: follow FORMS.md step by step).
3. **Check:** re-open the result with `pypdf`, compare the page count, extract the text (`pdftotext -layout out.pdf - | head`), and for forms read back every field value (`PdfReader(out).get_fields()`).
4. **Deliver** to `/workspace/output/` and say what you did.

## Quick Start

```python
from pypdf import PdfReader, PdfWriter

# Read a PDF
reader = PdfReader("/workspace/input/document.pdf")
print(f"Pages: {len(reader.pages)}")

# Extract text
text = ""
for page in reader.pages:
    text += page.extract_text()
```

## Python Libraries

### pypdf - Basic Operations

#### Merge PDFs
```python
from pypdf import PdfWriter, PdfReader

writer = PdfWriter()
for pdf_file in ["doc1.pdf", "doc2.pdf", "doc3.pdf"]:
    reader = PdfReader(pdf_file)
    for page in reader.pages:
        writer.add_page(page)

with open("/workspace/output/merged.pdf", "wb") as output:
    writer.write(output)
```

#### Split PDF
```python
reader = PdfReader("input.pdf")
for i, page in enumerate(reader.pages):
    writer = PdfWriter()
    writer.add_page(page)
    with open(f"/workspace/output/page_{i+1}.pdf", "wb") as output:
        writer.write(output)
```

#### Extract Metadata
```python
reader = PdfReader("document.pdf")
meta = reader.metadata
print(f"Title: {meta.title}")
print(f"Author: {meta.author}")
print(f"Subject: {meta.subject}")
print(f"Creator: {meta.creator}")
```

#### Rotate Pages
```python
reader = PdfReader("input.pdf")
writer = PdfWriter()

page = reader.pages[0]
page.rotate(90)  # Rotate 90 degrees clockwise
writer.add_page(page)

with open("/workspace/output/rotated.pdf", "wb") as output:
    writer.write(output)
```

### pdfplumber - Text and Table Extraction

#### Extract Text with Layout
```python
import pdfplumber

with pdfplumber.open("document.pdf") as pdf:
    for page in pdf.pages:
        text = page.extract_text()
        print(text)
```

#### Extract Tables
```python
with pdfplumber.open("document.pdf") as pdf:
    for i, page in enumerate(pdf.pages):
        tables = page.extract_tables()
        for j, table in enumerate(tables):
            print(f"Table {j+1} on page {i+1}:")
            for row in table:
                print(row)
```

#### Tables into an Excel workbook
```python
import pdfplumber
from openpyxl import Workbook

wb = Workbook()
ws = wb.active
with pdfplumber.open("document.pdf") as pdf:
    for page in pdf.pages:
        for table in page.extract_tables():
            for row in table:
                if row:  # skip empty rows
                    ws.append(row)
            ws.append([])  # a blank row between tables
wb.save("/workspace/output/extracted_tables.xlsx")
```

Header rows repeat on every page of a long table: drop the repeats, and turn number strings (`"1.234,50"`) into numbers before you write them. For formulas and formatting, follow the Excel workbooks skill.

## Creating PDFs

There is no PDF-drawing library here. Write the content as a Word document (the Word documents skill: docx-js or `python-docx`), or as simple HTML, and convert it with LibreOffice:

```bash
cd /workspace/tmp
python /skills/pdf/scripts/office/soffice.py --headless --convert-to pdf --outdir /workspace/output report.docx
python /skills/pdf/scripts/office/soffice.py --headless --convert-to pdf:writer_web_pdf_Export --outdir /workspace/output report.html
```

Always go through `soffice.py`, never a bare `soffice`: the wrapper runs LibreOffice with a profile that cannot reach the network.

HTML for conversion must reference only local files (images under `/workspace/`); never point it at a URL. Check the result: `pdfinfo` for the page count and `pdftotext -layout` for the text.

## Command-Line Tools

### pdftotext (poppler-utils)
```bash
# Extract text
pdftotext input.pdf output.txt

# Extract text preserving layout
pdftotext -layout input.pdf output.txt

# Extract specific pages
pdftotext -f 1 -l 5 input.pdf output.txt  # Pages 1-5
```

### pdfunite / pdfseparate (poppler-utils)
```bash
# Merge PDFs
pdfunite file1.pdf file2.pdf /workspace/output/merged.pdf

# Split into single pages
pdfseparate input.pdf /workspace/tmp/page-%d.pdf

# Extract pages 1-5 as single files
pdfseparate -f 1 -l 5 input.pdf /workspace/tmp/page-%d.pdf
```

Page ranges into one file, page rotation and passwords: use `pypdf` (above and below).

## Common Tasks

### Scanned PDFs
OCR is not available here. If `pdftotext` returns no text, the PDF is a scan: tell the person, and do not guess its content.

### Add Watermark
```python
from pypdf import PdfReader, PdfWriter

# Create watermark (or load existing)
watermark = PdfReader("watermark.pdf").pages[0]

# Apply to all pages
reader = PdfReader("document.pdf")
writer = PdfWriter()

for page in reader.pages:
    page.merge_page(watermark)
    writer.add_page(page)

with open("/workspace/output/watermarked.pdf", "wb") as output:
    writer.write(output)
```

A watermark PDF can be made like any other PDF (see Creating PDFs), for example a one-page document with a large light-gray word.

### Extract Images
```bash
# Using pdfimages (poppler-utils)
pdfimages -j input.pdf /workspace/tmp/img

# This extracts all images as img-000.jpg, img-001.jpg, etc.
```

### Password Protection
```python
from pypdf import PdfReader, PdfWriter

reader = PdfReader("input.pdf")
writer = PdfWriter()

for page in reader.pages:
    writer.add_page(page)

# Add password
writer.encrypt("userpassword", "ownerpassword")

with open("/workspace/output/encrypted.pdf", "wb") as output:
    writer.write(output)
```

## Quick Reference

| Task | Best Tool | Command/Code |
|------|-----------|--------------|
| Merge PDFs | pypdf or pdfunite | `writer.add_page(page)` |
| Split PDFs | pypdf or pdfseparate | One page per file |
| Extract text | pdfplumber / pdftotext | `page.extract_text()` |
| Extract tables | pdfplumber | `page.extract_tables()` |
| Create PDFs | LibreOffice | `.docx` or `.html` → `--convert-to pdf` |
| Fill PDF forms | pypdf (see FORMS.md) | `/skills/pdf/scripts/fill_fillable_fields.py` |
| Render pages to PNG | pypdfium2 / pdftoppm | `/skills/pdf/scripts/convert_pdf_to_images.py` |

## Next Steps

- If you need to fill out a PDF form, read `/skills/pdf/references/FORMS.md` and follow its instructions in order
- For advanced pypdfium2 and pdfplumber usage and troubleshooting, see `/skills/pdf/references/REFERENCE.md` (its JavaScript, `qpdf` and `reportlab` sections do not apply here)
