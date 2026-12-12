import asyncio
import json
import sys
from pathlib import Path

from core.schemas.worker import ModelFailure

FILE_BYTES = 10 * 1024 * 1024
PDF_PAGES = 30


def markdown(data):
    if len(data) > FILE_BYTES:
        raise ModelFailure("source_size")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ModelFailure("source_encoding") from None
    if "\x00" in text:
        raise ModelFailure("source_encoding")
    lines = text.splitlines()
    headings = [
        {"line": i, "text": line}
        for i, line in enumerate(lines, 1)
        if line.lstrip().startswith("#")
    ]
    return {"kind": "markdown", "lines": lines, "headings": headings}


async def pdf(path, output, pages=None, *, region=None, seconds=60, page_limit=PDF_PAGES):
    if path.stat().st_size > FILE_BYTES:
        raise ModelFailure("source_size")
    if pages is not None and (
        not pages or len(pages) > PDF_PAGES or any(type(p) is not int or p < 1 for p in pages)
    ):
        raise ModelFailure("source_range")
    if not 1 <= page_limit <= PDF_PAGES:
        raise ModelFailure("source_pages")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    command = [
        sys.executable,
        "-m",
        "core.infra.pdf_worker",
        str(path),
        str(output),
        json.dumps(pages),
        json.dumps(region),
        str(page_limit),
    ]
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        async with asyncio.timeout(seconds):
            raw, _ = await process.communicate()
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ModelFailure("source_pdf") from None
    if process.returncode or "error" in result:
        raise ModelFailure(result.get("error", "source_pdf"))
    return result


def file_kind(name, data):
    suffix = Path(name).suffix.lower()
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix == ".pdf" and data.startswith(b"%PDF-"):
        return "pdf"
    raise ModelFailure("source_format")
