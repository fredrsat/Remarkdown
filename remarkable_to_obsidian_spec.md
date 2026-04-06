# Spec: reMarkable → Norwegian Markdown → Obsidian

## Goal

A single Python script (`remarkable_to_obsidian.py`) that fetches handwritten notes
from reMarkable cloud, transcribes them to Norwegian markdown via Claude Vision API,
and saves finished `.md` files in the Obsidian vault's `00 Inbox/` folder.

---

## Pipeline

```
reMarkable cloud
    ↓ rmapy (Python library)
PDF bytes (in-memory)
    ↓ pymupdf / fitz
PNG images per page (in-memory)
    ↓ Claude Vision API (claude-sonnet-4-*)
Norwegian markdown text
    ↓
.md file with YAML frontmatter → Obsidian 00 Inbox/
```

---

## Dependencies

- `anthropic` — Claude API
- `rmapy` — reMarkable cloud client (unofficial API)
- `pymupdf` (`fitz`) — PDF to PNG conversion

No binary dependencies. Everything in Python.

---

## Authentication

### reMarkable
- Use `rmapy`'s `Client.register_device(one_time_code)` for first-time auth
- Store token status in `~/.remarkable_token` (a simple sentinel file is enough —
  rmapy handles the actual token internally)
- On subsequent runs: `Client.renew_token()`
- If token is missing or invalid: exit with a clear error message and instructions
  to run `--auth`

### Claude
- Read `ANTHROPIC_API_KEY` from environment variables
- Exit with an error message if it is missing

---

## CLI interface

```
python remarkable_to_obsidian.py --auth              # one-time registration
python remarkable_to_obsidian.py                     # list all documents
python remarkable_to_obsidian.py --list              # same
python remarkable_to_obsidian.py --id "NoteName"     # convert one document
python remarkable_to_obsidian.py --all               # convert all
python remarkable_to_obsidian.py --all --out <path>  # custom output directory
```

Default output directory: `~/vault/00 Inbox/`

---

## Listing (`--list`)

Display in table format:

```
Name                                          Modified
────────────────────────────────────────────────────
Meeting Friday                                2026-04-04
Ideas longevity                               2026-04-01

3 document(s)
```

Filter out directories — only show `Type == "DocumentType"`.

---

## Conversion (single document)

1. **Download** via `client.download(doc)` → `ZipDocument`
2. **Convert to PDF** via `zip_doc.convert()` → bytes in-memory
3. **PDF to PNG** via pymupdf, 150 DPI, one PNG per page
4. **Send to Claude** — all page images in one API call (not one per page)
5. **Save** as `.md` file in the output directory

---

## Claude Vision prompt

System/user prompt that instructs Claude to:

- Transcribe the handwriting
- Correct obvious spelling errors in Norwegian Bokmål
- Format output as Markdown:
  - `##` for headings/sections
  - `-` for bullet lists
  - `1.` for numbered lists
  - `**bold**` for underlined/highlighted text
  - `>` for quotes or boxed content
- Not add content that does not exist in the note
- Write `[illegible]` where the handwriting cannot be read
- Return **only markdown** — no explanation or introduction

Use `claude-sonnet-4-*` (latest available Sonnet 4 model).
`max_tokens: 4096`.

---

## Output format

Filename: `YYYY-MM-DD <document name>.md`

Example: `2026-04-05 Meeting Friday.md`

Characters that are not alphanumeric, spaces, hyphens, or underscores
are replaced with `_` in the filename.

### YAML frontmatter

```yaml
---
tittel: <document name from reMarkable>
kilde: reMarkable
dato: <YYYY-MM-DD>
type: notat
status: ulest
tags:
  - remarkable
  - håndskrift
---
```

Then a blank line, followed by the markdown content from Claude.

---

## Error handling

- If `zip_doc.convert()` returns empty/None: raise `RuntimeError` with
  the document name and a hint that the document may be empty
- With `--all`: log errors per document and continue with the next one (don't crash
  the entire run)
- Count successes/failures and print a summary at the end

---

## Known risk

`rmapy` is not actively maintained (last commit ~2021) and uses reMarkable's
unofficial API. `zip_doc.convert()` may fail depending on version or
API changes. If this happens: consider replacing the rmapy download step with
the `rmapi` binary (`rmapi geta <name> <destdir>`) and reading the PDF file from there.
