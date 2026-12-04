---
name: Work on a OneDrive or SharePoint file
description: Use whenever a Word, Excel, PowerPoint or PDF file that lives in OneDrive or a SharePoint library has to be changed, converted or turned into something new, and the result belongs back in the drive. Covers finding the file, fetching it into the run, handing it to the matching document skill, and putting the result back as a new version or a new file. German requests count too: "überarbeite die Präsentation im SharePoint und leg sie wieder ab", "aktualisiere die Preisliste in OneDrive", "mach aus dem Angebot im Teams-Ordner ein PDF und speicher es daneben", "ergänze die Excel-Liste auf SharePoint um die neuen Zahlen". English too: "update the deck in SharePoint", "fix the contract in my OneDrive and save it back". Not for reading a document's text only (word_get_text, excel_read_range, powerpoint_get_text do that) or for files a person attached in chat.
category: documents
auto_assign: true
requires_tools:
  - microsoft365
requires_runtime:
  - office
guardrails:
  - Never paste a file's content into a tool argument; pass the file with file="/workspace/output/<name>".
  - Put a file back only where the person asked for it; when the target is unclear, ask before uploading.
  - Prefer a new version of the file you fetched over a second file with a similar name, unless the person asked for a new file.
  - Pass ids, not names, whenever a name could match more than one file.
---

# Work on a OneDrive or SharePoint file

The file never passes through you: you see paths, ids, names and sizes, never
its bytes. oc8 moves the bytes between the drive and the run's workspace.

## 1. Find the file

- `sites_list` finds a SharePoint site; `files_search(driveId, query)` and
  `files_list(driveId, path)` find the file in a drive.
- Note the `driveId` and the item `id` of the file. Several hits with the same
  name: ask which one, or pick by folder and date and say which you took.
  From here on use the ids, not the name.

## 2. Fetch it

- `files_download(driveId, itemId)`. The result says where the file is:
  `[File placed at /workspace/input/<name> ..., file id <id>.]`.
- If the result says the file was **kept as run file `<id>`** and names no
  path (the response was too large, or the run has no workspace), call
  `files_download` again on its own for that file. Where there is still no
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

- **A new version of the same file** (the usual case: "update", "fix",
  "überarbeite"): `files_update_content(driveId, itemId,
  file="/workspace/output/<name>")` with the ids from step 1. Version history
  keeps the old one. For a deck, `powerpoint_replace_file` does the same.
- **A new file** ("save a copy", "als PDF daneben", a different format):
  `files_upload(driveId, path="<folder>/<new name>",
  file="/workspace/output/<name>")`. Careful: a file already at that path is
  **replaced**; choose a name that is free unless replacing it is the point.

The call waits for approval when the agent's rights say so. The approver sees
the file name, size and target, and a preview oc8 renders from the exact
bytes that will be uploaded. Tell the person what you put where.

## Rules

- `file` takes a path under `/workspace/output/` (or a run file id). Never
  put a document's text or base64 into `content`; `content` is for plain text
  files only.
- Call the upload tools directly, not from `run_program`: only a direct
  call hands a workspace path over. From a program, pass the file id instead.
- Pass `driveId` and `itemId`, not a name, when a name is ambiguous.
- A file over 25 MB cannot be fetched or put back; say so.
