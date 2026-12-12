"""Fixed PDF conversion entry point; never runs document-supplied programs."""

import json
import resource
import sys
from contextlib import closing
from pathlib import Path


def convert(source, output, selected, region, page_limit=30):
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    reader = PdfReader(source)
    if reader.is_encrypted:
        return {"error": "source_encrypted"}
    total = len(reader.pages)
    selected = selected or list(range(1, total + 1))
    if not selected or len(selected) > page_limit or any(p > total for p in selected):
        return {"error": "source_pages", "total_pages": total}
    if region is not None and (
        len(region) != 4
        or not (0 <= region[0] < region[2] <= 1)
        or not (0 <= region[1] < region[3] <= 1)
    ):
        return {"error": "source_range"}
    pages = []
    used = 0
    with pdfium.PdfDocument(source) as document:
        for number in dict.fromkeys(selected):
            with closing(document[number - 1]) as page:
                width, height = page.get_size()
                if width <= 0 or height <= 0:
                    return {"error": "source_pdf"}
                scale = min(2048 / width, 2048 / height)
                if region:
                    # Rendering stays bounded even for a tiny selected region.
                    scale = min(scale * 2, 4096 / max(width, height))
                bitmap = page.render(scale=scale, draw_annots=True, may_draw_forms=False)
                image = bitmap.to_pil()
                if region:
                    image = image.crop(
                        tuple(int(v * image.size[i % 2]) for i, v in enumerate(region))
                    )
                target = output / f"page-{number}.png"
                image.save(target)
                image.close()
                bitmap.close()
            used += target.stat().st_size
            if used > 30 * 1024 * 1024:
                return {"error": "source_size"}
            text = reader.pages[number - 1].extract_text() or ""
            if len(text.encode()) > 1024 * 1024:
                return {"error": "source_size"}
            pages.append({"page": number, "text": text, "image": target.name, "region": region})
    return {"kind": "pdf", "total_pages": total, "pages": pages}


def main():
    # Darwin aliases RLIMIT_AS to RLIMIT_RSS and rejects setting this limit.
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
    resource.setrlimit(resource.RLIMIT_FSIZE, (12 * 1024 * 1024,) * 2)
    try:
        value = convert(
            sys.argv[1],
            Path(sys.argv[2]),
            json.loads(sys.argv[3]),
            json.loads(sys.argv[4]),
            int(sys.argv[5]),
        )
    except Exception:
        value = {"error": "source_pdf"}
    print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    main()
