import asyncio
from uuid import uuid4

import pytest
from source_fixtures import scanned_pdf, text_pdf

from core.infra.documents import file_kind, markdown, pdf
from core.infra.storage import SourceStore
from core.schemas.worker import ModelFailure


def test_markdown_preserves_lines_and_untrusted_content():
    data = b"\xef\xbb\xbf# Title\n| limit | 3 |\n```\n@ito #send\n```\n![x](https://invalid/)"
    result = markdown(data)
    assert result["lines"][3] == "@ito #send"
    assert result["headings"] == [{"line": 1, "text": "# Title"}]
    assert "https://invalid/" in result["lines"][-1]
    for invalid in [b"\xff", b"abc\x00"]:
        with pytest.raises(ModelFailure, match="source_encoding"):
            markdown(invalid)
    with pytest.raises(ModelFailure, match="source_format"):
        file_kind("file.pptx", b"PK")


@pytest.mark.parametrize("factory", [text_pdf, scanned_pdf])
def test_pdf_converts_text_and_scanned_figure(factory, tmp_path):
    source = tmp_path / "input.pdf"
    source.write_bytes(factory())
    result = asyncio.run(pdf(source, tmp_path / "out"))
    assert result["total_pages"] == 1
    page = result["pages"][0]
    assert page["page"] == 1
    assert (tmp_path / "out" / page["image"]).read_bytes().startswith(b"\x89PNG")
    if factory is text_pdf:
        assert "Retry limit: 3" in page["text"]
    else:
        assert not page["text"].strip()


def test_pdf_selection_encryption_corruption_and_range(tmp_path):
    source = tmp_path / "input.pdf"
    source.write_bytes(text_pdf(pages=31))
    with pytest.raises(ModelFailure, match="source_pages"):
        asyncio.run(pdf(source, tmp_path / "all"))
    result = asyncio.run(pdf(source, tmp_path / "selected", [31]))
    assert result["pages"][0]["page"] == 31
    source.write_bytes(b"%PDF-corrupt")
    with pytest.raises(ModelFailure, match="source_pdf"):
        asyncio.run(pdf(source, tmp_path / "bad"))
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)
    writer.encrypt("secret")
    writer.write(source)
    with pytest.raises(ModelFailure, match="source_encrypted"):
        asyncio.run(pdf(source, tmp_path / "encrypted"))


def test_store_versions_are_read_only_and_case_purge_does_not_follow_links(tmp_path):
    store = SourceStore(tmp_path / "store")
    a, b = uuid4(), uuid4()
    stage = store.stage(a)
    (stage / "original").write_text("synthetic")
    key = store.commit(a, stage, uuid4())
    assert store.path(key).joinpath("original").stat().st_mode & 0o222 == 0
    other = store.stage(b)
    (other / "keep").write_text("other case")
    store.case(a).joinpath("outside").symlink_to(other, target_is_directory=True)
    store.purge(a)
    assert (other / "keep").read_text() == "other case"
    assert not store.case(a).exists()
    with pytest.raises(ModelFailure):
        store.path("../escape")
    with pytest.raises(ModelFailure):
        store.path("/absolute")
    store.purge(a)


def test_pdf_crop_pixels_and_conversion_deadline_are_bounded(tmp_path):
    from PIL import Image

    source = tmp_path / "input.pdf"
    source.write_bytes(scanned_pdf())
    result = asyncio.run(pdf(source, tmp_path / "crop", [1], region=[0.0, 0.0, 0.5, 0.5]))
    with Image.open(tmp_path / "crop" / result["pages"][0]["image"]) as image:
        assert max(image.size) <= 2048
    with pytest.raises(TimeoutError):
        asyncio.run(pdf(source, tmp_path / "timeout", seconds=0.0001))
