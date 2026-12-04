---
name: Work on a Drive file
description: Use whenever a file in Google Drive (a Google Doc, Sheet or Slides file, or a Word, Excel, PowerPoint or PDF file) has to be changed, converted or turned into something new, and the result belongs back in Drive. Covers finding the file, fetching it into the run (native Google files arrive as .docx, .xlsx or .pptx), handing it to the matching document skill, and putting the result back as a new revision or a new file. German requests count too: "überarbeite die Folien im Drive und leg sie wieder ab", "aktualisiere die Tabelle im geteilten Ordner", "mach aus dem Google Doc ein PDF und speicher es als neue Datei", "ergänze die Präsentation in Google Drive um eine Folie". English too: "update the slides in Drive", "fix the contract doc and save it back". Not for reading a document's text only (docs_get_text, sheets_read_range, slides_get_text do that), for small text edits those tools can make in place, or for files a person attached in chat.
category: documents
auto_assign: true
requires_tools:
  - google_workspace
requires_runtime:
  - office
guardrails:
  - Never paste a file's content into a tool argument; pass the file with file="/workspace/output/<name>".
  - Put a file back only where the person asked for it; when the target is unclear, ask before uploading.
  - Prefer a new revision of the file you fetched over a second file with a similar name, unless the person asked for a new file.
  - When the fetched file was a native Google file, keep it native on put-back with convert_to_native=true.
---

# Work on a Drive file

The file never passes through you: you see paths, ids, names and sizes, never
its bytes. oc8 moves the bytes between Drive and the run's workspace.

## 1. Find the file

- `drive_search(driveId, query)` and `drive_list(driveId)` find the file.
- They need the Shared Drive's `driveId`: take it from an earlier result,
  or ask the person which Shared Drive the file is in.
- Note its `fileId`. Several hits with the same name: ask which one, or pick
  by folder and date and say which you took. From here on use the id, not
  the name.

## 2. Fetch it

- `drive_download(fileId)`. The result says where the file is:
  `[File placed at /workspace/input/<name> ..., file id <id>.]`.
- A Google Doc, Sheet or Slides file arrives as `.docx`, `.xlsx` or `.pptx`
  (a Drawing as `.pdf`), and the result says it was exported from a native
  file. Remember that for step 4.
- If the result says the file was **kept as run file `<id>`** and names no
  path (the response was too large, or the run has no workspace), call
  `drive_download` again on its own for that file. Where there is still no
  path, work with the file id: the upload tools take it in `file` as well.
- Up to 25 MB per file.

## 3. Work on it

- Load the matching document skill (Word, Excel, PowerPoint or PDF) and
  follow it. It reads from `/workspace/input/` and writes the deliverable to
  `/workspace/output/<descriptive name>`.
- Never change the file in `/workspace/input/` in place; write the result to
  `/workspace/output/` and check it as the document skill says.

## 4. Put it back

Pick one, by what the person asked for:

- **A new revision of the same file** (the usual case: "update", "fix",
  "überarbeite"): `drive_update_content(fileId,
  file="/workspace/output/<name>")`. Drive keeps the old revision. When step 2
  said the file was exported from a native Google file, add
  `convert_to_native=true`; without it a Google Doc becomes a .docx.
- **A new file** ("save a copy", "als neue PDF-Datei", a different format):
  `drive_upload(driveId, name="<new name>", file="/workspace/output/<name>")`.

`convert_to_native`:

- The original was a Google Doc, Sheet or Slides file (step 2 said "Exported
  from native"): pass `convert_to_native=true`, so it stays a Google file and
  does not turn into a Word, Excel or PowerPoint file in Drive.
- The original was a real `.docx`, `.xlsx` or `.pptx`, or you deliver a PDF:
  leave it out.

The call waits for approval when the agent's rights say so. The approver sees
the file name, size and target, and a preview oc8 renders from the exact
bytes that will be uploaded. Tell the person what you put where.

## Rules

- `file` takes a path under `/workspace/output/` (or a run file id). Never
  put a document's text or base64 into `content`; `content` is for plain text
  files only.
- Call the upload tools directly, not from `run_program`: only a direct
  call hands a workspace path over. From a program, pass the file id instead.
- Pass `fileId`, not a name, when a name is ambiguous.
- A file over 25 MB cannot be fetched or put back; say so.
