#!/usr/bin/env python3
"""Fetches handwritten notes from reMarkable cloud, transcribes to markdown
via Claude Vision API, and saves .md files in the Obsidian vault.

Uses ddvk/rmapi (Go CLI) for reMarkable cloud access."""

import argparse
import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import anthropic
import fitz  # pymupdf
from dotenv import load_dotenv
from rmscene import SceneLineItemBlock, read_blocks

load_dotenv()

DEFAULT_OUT = Path(__file__).resolve().parent / "output"
PROCESSED_FILE = Path(__file__).resolve().parent / ".processed.json"

CLAUDE_MODEL = "claude-sonnet-4-20250514"
CLAUDE_MAX_TOKENS = 4096

SYSTEM_PROMPT = """\
You are a transcription assistant. You receive images of handwritten notes in Norwegian.

Your task:
- Transcribe the handwriting accurately
- Correct obvious spelling errors in Norwegian Bokmål
- Format output as Markdown:
  - ## for headings/sections
  - - for bullet lists
  - 1. for numbered lists
  - **bold** for underlined/highlighted text
  - > for quotes or boxed content
- Do not add content that does not exist in the note
- Write [illegible] where the handwriting cannot be read
- Return ONLY markdown — no explanation or introduction"""


@dataclass
class RmDoc:
    """Simple representation of a reMarkable document."""
    name: str
    modified: str  # YYYY-MM-DD or empty string


def _run_rmapi(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run rmapi with given arguments."""
    rmapi = shutil.which("rmapi")
    if not rmapi:
        print(
            "rmapi not found. Install with: brew install io41/tap/rmapi",
            file=sys.stderr,
        )
        sys.exit(1)
    return subprocess.run(
        [rmapi, *args],
        capture_output=True,
        text=True,
        cwd=cwd,
    )


def list_documents() -> list[RmDoc]:
    """Fetch all documents from reMarkable cloud via rmapi ls."""
    result = _run_rmapi("ls", "/")
    if result.returncode != 0:
        print(f"rmapi ls failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    docs = []
    for line in result.stdout.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        # rmapi ls output: "[d]\tname" for dirs, "[f]\tname" for files
        if line.startswith("[d]"):
            continue  # skip directories
        if line.startswith("[f]"):
            name = line[3:].strip()
            docs.append(RmDoc(name=name, modified=""))
        else:
            # Fallback: use the entire line as the name
            docs.append(RmDoc(name=line, modified=""))
    return docs


def print_document_list(docs: list[RmDoc]) -> None:
    """Print document list in table format."""
    if not docs:
        print("No documents found.")
        return

    name_header = "Name"
    name_width = max(len(name_header), max(len(d.name) for d in docs)) + 2

    print(f"{name_header:<{name_width}}")
    print("─" * name_width)
    for doc in docs:
        print(doc.name)
    print(f"\n{len(docs)} document(s)")


def _find_pdf(name: str, dest_dir: Path) -> Path | None:
    """Find PDF file in the directory."""
    pdf_path = dest_dir / f"{name}.pdf"
    if pdf_path.exists():
        return pdf_path
    pdfs = list(dest_dir.glob("*.pdf"))
    return pdfs[0] if pdfs else None


# ── .rm binary parser -> PDF via pymupdf ──────────────────────────────────

# reMarkable page dimensions (in pixels at 226 DPI)
RM_WIDTH = 1404
RM_HEIGHT = 1872

# Header length for .rm files (fixed 43 bytes, no newline)
_RM_HEADER_LEN = 43


def _detect_rm_version(data: bytes) -> int:
    """Detect version from the .rm file header."""
    header = data[:_RM_HEADER_LEN].decode("ascii", errors="replace")
    if "version=" in header:
        return int(header.split("version=")[1].strip()[:1])
    return 3


def _parse_rm_v5(data: bytes) -> list[dict]:
    """Parse a .rm file in v3/v5 format and return stroke data."""
    offset = _RM_HEADER_LEN
    strokes = []

    if offset >= len(data):
        return strokes

    (n_layers,) = struct.unpack_from("<I", data, offset)
    offset += 4

    for _ in range(n_layers):
        if offset >= len(data):
            break
        (n_strokes,) = struct.unpack_from("<I", data, offset)
        offset += 4

        for _ in range(n_strokes):
            if offset + 24 > len(data):
                break
            pen, color, _i, width_f, _i2, n_segments = struct.unpack_from(
                "<IIifiI", data, offset
            )
            offset += 24

            points = []
            for _ in range(n_segments):
                if offset + 24 > len(data):
                    break
                x, y, speed, tilt, width_p, pressure = struct.unpack_from(
                    "<ffffff", data, offset
                )
                offset += 24
                points.append({"x": x, "y": y, "width": width_p, "pressure": pressure})

            strokes.append({
                "pen": pen,
                "color": color,
                "width": width_f,
                "points": points,
            })

    return strokes


def _parse_rm_v6(data: bytes) -> list[dict]:
    """Parse a .rm file in v6 format via rmscene and return stroke data."""
    blocks = read_blocks(io.BytesIO(data))
    strokes = []

    for block in blocks:
        if not isinstance(block, SceneLineItemBlock):
            continue
        line = block.item.value
        if line is None:
            continue

        color_id = line.color.value if hasattr(line.color, "value") else 0
        points = []
        for p in line.points:
            # v6: x is centered, y is from the top
            points.append({
                "x": p.x + RM_WIDTH / 2,
                "y": p.y,
                "width": p.width * line.thickness_scale,
                "pressure": p.pressure,
            })

        strokes.append({
            "pen": line.tool.value if hasattr(line.tool, "value") else 0,
            "color": color_id,
            "width": line.thickness_scale,
            "points": points,
        })

    return strokes


def _parse_rm_file(data: bytes) -> list[dict]:
    """Parse a .rm file (v3/v5/v6) and return stroke data."""
    version = _detect_rm_version(data)
    if version >= 6:
        return _parse_rm_v6(data)
    return _parse_rm_v5(data)


def _pen_color(color_id: int) -> tuple[int, int, int]:
    """Map reMarkable color ID to RGB."""
    colors = {
        0: (0, 0, 0),        # black
        1: (128, 128, 128),   # gray
        2: (255, 255, 255),   # white
        3: (255, 255, 0),     # yellow
        4: (0, 255, 0),       # green
        5: (255, 105, 180),   # pink
        6: (0, 0, 255),       # blue
        7: (255, 0, 0),       # red
    }
    return colors.get(color_id, (0, 0, 0))


def _render_strokes_to_png(strokes: list[dict], dpi: int = 150) -> bytes:
    """Render strokes to PNG bytes."""
    scale = dpi / 226.0
    width = int(RM_WIDTH * scale)
    height = int(RM_HEIGHT * scale)

    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    shape = page.new_shape()

    # White background
    shape.draw_rect(page.rect)
    shape.finish(fill=(1, 1, 1), color=(1, 1, 1))

    for stroke in strokes:
        points = stroke["points"]
        if len(points) < 2:
            continue

        r, g, b = _pen_color(stroke["color"])
        color = (r / 255.0, g / 255.0, b / 255.0)
        line_width = max(0.5, stroke["width"] * 0.5)

        for i in range(len(points) - 1):
            p1 = fitz.Point(points[i]["x"] * scale, points[i]["y"] * scale)
            p2 = fitz.Point(points[i + 1]["x"] * scale, points[i + 1]["y"] * scale)
            shape.draw_line(p1, p2)

        shape.finish(color=color, width=line_width)

    shape.commit()
    pix = page.get_pixmap(alpha=False)
    png_bytes = pix.tobytes("png")
    doc.close()
    return png_bytes


def pdf_to_pngs(pdf_path: Path, dpi: int = 150) -> list[bytes]:
    """Convert PDF to a list of PNG bytes, one per page."""
    pdf = fitz.open(str(pdf_path))
    pngs = []
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    for page in pdf:
        pix = page.get_pixmap(matrix=mat)
        pngs.append(pix.tobytes("png"))
    pdf.close()
    return pngs


MAX_IMAGES_PER_REQUEST = 90


def _transcribe_batch(client: anthropic.Anthropic, pngs: list[bytes]) -> str:
    """Transcribe a batch of page images."""
    content = []
    for png in pngs:
        b64 = base64.standard_b64encode(png).decode("ascii")
        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": b64,
            },
        })
    if len(pngs) == 1:
        prompt = "Transcribe this handwritten note to Norwegian markdown. Start with a ## heading that summarizes the content."
    else:
        prompt = "Transcribe these handwritten notes to Norwegian markdown. Use ## heading for each page/topic."
    content.append({
        "type": "text",
        "text": prompt,
    })

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": content}],
    )

    return response.content[0].text


def transcribe(pngs: list[bytes], batch_size: int = MAX_IMAGES_PER_REQUEST) -> str:
    """Send page images to Claude Vision in batches and get back markdown."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ANTHROPIC_API_KEY is not set in environment variables.", file=sys.stderr)
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)

    parts = []
    for i in range(0, len(pngs), batch_size):
        batch = pngs[i:i + batch_size]
        batch_num = i // batch_size + 1
        total_batches = (len(pngs) + batch_size - 1) // batch_size
        if total_batches > 1:
            print(f"    Page {i + 1}-{i + len(batch)}/{len(pngs)}...")
        parts.append(_transcribe_batch(client, batch))

    return "\n\n".join(parts)


def _load_processed() -> dict:
    """Load record of processed pages per document."""
    if PROCESSED_FILE.exists():
        return json.loads(PROCESSED_FILE.read_text(encoding="utf-8"))
    return {}


def _save_processed(data: dict) -> None:
    """Save record of processed pages."""
    PROCESSED_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _get_page_ids_from_zip(zip_path: Path) -> list[str]:
    """Get sorted list of page UUIDs from a .rmdoc/.zip."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        content_files = [n for n in zf.namelist() if n.endswith(".content")]
        page_order = []
        if content_files:
            content = json.loads(zf.read(content_files[0]))
            page_order = content.get("pages", content.get("cPages", {}).get("pages", []))
            if page_order and isinstance(page_order[0], dict):
                page_order = [p["id"] for p in page_order]

        if page_order:
            return page_order

        # Fallback: use .rm filenames as IDs
        rm_files = [n for n in zf.namelist() if n.endswith(".rm")]
        return [Path(n).stem for n in sorted(rm_files)]


def _render_pages_from_zip(zip_path: Path, page_ids: list[str], dpi: int = 150) -> list[bytes]:
    """Render specific pages from a .rmdoc to PNG bytes.

    Skips pages without strokes.
    """
    pngs = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        rm_files = {Path(n).stem: n for n in zf.namelist() if n.endswith(".rm")}

        for page_id in page_ids:
            rm_name = rm_files.get(page_id)
            if not rm_name:
                for name in zf.namelist():
                    if name.endswith(f"{page_id}.rm"):
                        rm_name = name
                        break

            if not rm_name:
                continue

            rm_data = zf.read(rm_name)
            try:
                strokes = _parse_rm_file(rm_data)
            except Exception:
                continue
            if not strokes:
                continue
            pngs.append(_render_strokes_to_png(strokes, dpi))

    return pngs


def split_markdown_by_sections(markdown_text: str) -> list[tuple[str, str]]:
    """Split markdown into sections based on ## headings and --- separator lines.

    Returns a list of (title, content) tuples.
    Uses ## as the primary split point. Blocks between --- that lack ##
    get an auto-generated title from the first line of text.
    Sections without content are skipped.
    """
    # First split on --- (horizontal rule)
    raw_blocks = re.split(r"\n---+\n", markdown_text)

    sections: list[tuple[str, str]] = []
    counter = 0

    for block in raw_blocks:
        block = block.strip()
        if not block:
            continue

        # Check if the block starts with a ## heading
        lines = block.split("\n")
        if lines[0].startswith("## "):
            title = lines[0][3:].strip().strip("*")
            body = "\n".join(lines[1:]).strip()
            sections.append((title, body if body else lines[0]))
        elif any(line.startswith("## ") for line in lines):
            # The block has ## further down -- split further
            pre_lines = []
            for i, line in enumerate(lines):
                if line.startswith("## "):
                    # Save any content before ##
                    pre = "\n".join(pre_lines).strip()
                    if pre:
                        counter += 1
                        first_text = next(
                            (l.strip("- *#>").strip() for l in pre_lines if l.strip("- *#>").strip()),
                            f"Note {counter}",
                        )
                        sections.append((first_text[:60], pre))
                    title = line[3:].strip().strip("*")
                    body = "\n".join(lines[i + 1:]).strip()
                    sections.append((title, body if body else line))
                    break
                pre_lines.append(line)
        else:
            # No ## -- use first text line as title
            counter += 1
            first_text = next(
                (l.strip("- *#>").strip() for l in lines if l.strip("- *#>").strip()),
                f"Note {counter}",
            )
            sections.append((first_text[:60], block))

    return sections


def sanitize_filename(name: str) -> str:
    """Replace invalid filename characters with underscores."""
    return re.sub(r"[^\w\s\-]", "_", name, flags=re.UNICODE).strip()


def _find_existing_md(doc_name: str, out_dir: Path) -> Path | None:
    """Find existing .md file for a document (regardless of date prefix)."""
    safe_name = sanitize_filename(doc_name)
    for f in out_dir.glob(f"*{safe_name}.md"):
        return f
    return None


def save_markdown(doc: RmDoc, markdown_text: str, out_dir: Path, append: bool = False) -> Path:
    """Save markdown with YAML frontmatter, or append to existing file."""
    out_dir.mkdir(parents=True, exist_ok=True)

    existing = _find_existing_md(doc.name, out_dir)

    if append and existing:
        with open(existing, "a", encoding="utf-8") as f:
            f.write(f"\n\n{markdown_text}\n")
        return existing

    date_str = doc.modified if doc.modified else datetime.now().strftime("%Y-%m-%d")
    safe_name = sanitize_filename(doc.name)
    filename = f"{date_str} {safe_name}.md"
    filepath = out_dir / filename

    frontmatter = f"""---
tittel: {doc.name}
kilde: reMarkable
dato: {date_str}
type: notat
status: ulest
tags:
  - remarkable
  - håndskrift
---"""

    filepath.write_text(f"{frontmatter}\n\n{markdown_text}\n", encoding="utf-8")
    return filepath


def save_split_markdown(
    doc: RmDoc, markdown_text: str, out_dir: Path
) -> list[Path]:
    """Split markdown into sections and save each as a separate file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    date_str = doc.modified if doc.modified else datetime.now().strftime("%Y-%m-%d")

    sections = split_markdown_by_sections(markdown_text)

    if len(sections) <= 1:
        # Only one or no sections -- save as usual
        return [save_markdown(doc, markdown_text, out_dir)]

    saved: list[Path] = []
    for title, content in sections:
        safe_doc = sanitize_filename(doc.name)
        safe_title = sanitize_filename(title)
        filename = f"{date_str} {safe_doc} - {safe_title}.md"
        filepath = out_dir / filename

        frontmatter = f"""---
tittel: "{doc.name} - {title}"
kilde: reMarkable
dato: {date_str}
type: notat
status: ulest
tags:
  - remarkable
  - håndskrift
---"""

        filepath.write_text(f"{frontmatter}\n\n{content}\n", encoding="utf-8")
        saved.append(filepath)

    return saved


def _download_rmdoc(doc: RmDoc, dest_dir: Path) -> Path | None:
    """Download .rmdoc file. Returns the path, or None if geta worked."""
    # Try geta first
    result = _run_rmapi("geta", f"/{doc.name}", str(dest_dir))
    if result.returncode == 0:
        pdf_path = _find_pdf(doc.name, dest_dir)
        if pdf_path:
            return None  # geta gave us PDF directly

    # Fallback: download rmdoc
    print(f"  geta failed, trying get + local rendering...")
    result = _run_rmapi("get", f"/{doc.name}", cwd=str(dest_dir))
    if result.returncode != 0:
        raise RuntimeError(
            f"rmapi get failed for '{doc.name}': {result.stderr.strip()}"
        )

    rmdocs = list(dest_dir.glob("*.rmdoc"))
    if not rmdocs:
        raise RuntimeError(
            f"No .rmdoc found after downloading '{doc.name}'. "
            "The document may be empty."
        )
    return rmdocs[0]


def convert_document(
    doc: RmDoc, out_dir: Path, split: bool = False, batch_size: int = MAX_IMAGES_PER_REQUEST
) -> Path | list[Path]:
    """Full conversion pipeline for a single document, with incremental support.

    Returns Path (single file) or list[Path] (split mode).
    """
    processed = _load_processed()
    done_pages = set(processed.get(doc.name, []))

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)

        print(f"  Downloading '{doc.name}'...")
        rmdoc_path = _download_rmdoc(doc, tmp_dir)

        if rmdoc_path is None:
            # geta gave us PDF directly -- no incremental support, run everything
            pdf_path = _find_pdf(doc.name, tmp_dir)
            print(f"  Converting to PNG...")
            pngs = pdf_to_pngs(pdf_path)
            print(f"  {len(pngs)} page(s) found.")
            print(f"  Transcribing via Claude...")
            markdown_text = transcribe(pngs, batch_size=batch_size)
            if split:
                paths = save_split_markdown(doc, markdown_text, out_dir)
                for p in paths:
                    print(f"  Saved: {p}")
                return paths
            filepath = save_markdown(doc, markdown_text, out_dir)
            print(f"  Saved: {filepath}")
            return filepath

        # Incremental: find new pages
        all_pages = _get_page_ids_from_zip(rmdoc_path)
        new_pages = [p for p in all_pages if p not in done_pages]

        if not new_pages:
            print(f"  No new pages for '{doc.name}'.")
            existing = _find_existing_md(doc.name, out_dir)
            return existing or save_markdown(doc, "", out_dir)

        print(f"  {len(new_pages)} new page(s) of {len(all_pages)} total.")

        print(f"  Rendering new pages to PNG...")
        pngs = _render_pages_from_zip(rmdoc_path, new_pages)
        print(f"  {len(pngs)} PNG(s) generated.")

        print(f"  Transcribing via Claude...")
        markdown_text = transcribe(pngs, batch_size=batch_size)

    is_append = bool(done_pages)

    if split and not is_append:
        paths = save_split_markdown(doc, markdown_text, out_dir)
        processed[doc.name] = list(done_pages | set(new_pages))
        _save_processed(processed)
        for p in paths:
            print(f"  Saved: {p}")
        return paths

    filepath = save_markdown(doc, markdown_text, out_dir, append=is_append)

    # Update processed state
    processed[doc.name] = list(done_pages | set(new_pages))
    _save_processed(processed)

    action = "Appended to" if is_append else "Saved"
    print(f"  {action}: {filepath}")
    return filepath


def main():
    parser = argparse.ArgumentParser(
        description="Fetch handwritten notes from reMarkable and convert to Obsidian markdown."
    )
    parser.add_argument("--list", action="store_true", help="List all documents")
    parser.add_argument("--id", type=str, help="Convert document with this name")
    parser.add_argument("--all", action="store_true", help="Convert all documents")
    parser.add_argument("--out", type=str, default=str(DEFAULT_OUT), help="Output directory")
    parser.add_argument(
        "--split",
        action="store_true",
        help="Split output into separate markdown files per ## section",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MAX_IMAGES_PER_REQUEST,
        help="Number of pages per API call (lower = more sections when splitting, default 90)",
    )

    args = parser.parse_args()
    out_dir = Path(args.out)

    docs = list_documents()

    # Default: list documents if no action specified
    if not args.id and not args.all:
        print_document_list(docs)
        return

    if args.id:
        match = [d for d in docs if d.name == args.id]
        if not match:
            print(f"Document with name '{args.id}' not found.", file=sys.stderr)
            sys.exit(1)
        convert_document(match[0], out_dir, split=args.split, batch_size=args.batch_size)
        return

    if args.all:
        ok, fail = 0, 0
        for doc in docs:
            try:
                convert_document(doc, out_dir, split=args.split, batch_size=args.batch_size)
                ok += 1
            except Exception as e:
                print(f"  ERROR for '{doc.name}': {e}", file=sys.stderr)
                fail += 1
        print(f"\nDone: {ok} ok, {fail} failed out of {len(docs)} document(s).")


if __name__ == "__main__":
    main()
