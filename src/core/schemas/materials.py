import re

from core.schemas.posts import control_text
from core.schemas.worker import ModelFailure


def material_request(message, file_ids):
    text = control_text(message)
    changes = [word for word in ("差し替", "差替", "除外", "更新") if word in text]
    if len(changes) > 1:
        raise ModelFailure("source_instruction")
    request = {"operation": "inspect", "files": file_ids, "number": None, "pages": None}
    review_text = re.sub(
        r"(?:レビュー|採用(?:の)?判断|承認(?:の)?判断|品質判断|設計判断)"
        r"(?:は|が|も)?(?:不要|いりません|必要ありません)",
        "",
        text,
    )
    review_text = re.sub(r"(?:自動|事前)承認", "", review_text)
    request["review_required"] = bool(
        re.search(r"レビュー|採用|承認|品質判断|設計判断", review_text)
    )
    request["mixed_explanation"] = request["review_required"] and bool(
        re.search(r"説明|教えて", text)
    )
    if changes:
        target_text = re.sub(r"https?://[A-Za-z0-9:/._~%+-]+", lambda m: " " * len(m[0]), text)
        target_text = re.sub(
            r"(?:ref|base|path|ブランチ|タグ|commit|比較元|パス)\s*[:=：]?\s*[^\s、。]+",
            lambda m: " " * len(m[0]),
            target_text,
        )
        update = re.search(r"S[1-9][0-9]*を\s*([A-Za-z0-9][A-Za-z0-9._/@+-]*)\s*に更新", text)
        if update:
            start, end = update.span(1)
            target_text = target_text[:start] + " " * (end - start) + target_text[end:]
        identifiers = re.findall(r"(?<![A-Za-z0-9])S([1-9][0-9]*)(?![0-9])", target_text)
        if len(identifiers) != 1:
            raise ModelFailure("source_instruction")
        request["number"] = int(identifiers[0])
        word = changes[0]
        request["operation"] = (
            "replace" if word in {"差し替", "差替"} else "exclude" if word == "除外" else "refresh"
        )
        if request["operation"] == "replace" and len(file_ids) != 1:
            raise ModelFailure("source_instruction")
    urls = re.findall(r"https?://[A-Za-z0-9:/._~%+-]+", text)
    if len(urls) > 1:
        raise ModelFailure("source_instruction")
    if urls:
        request["url"] = urls[0].rstrip(")")
        short = re.search(
            re.escape(urls[0])
            + r"\s*の\s*([A-Za-z0-9][A-Za-z0-9._/@+-]*)(?:\s*[、,]\s*([^\s、。]+))?",
            text,
        )
        if short:
            request["ref"] = short[1]
            if short[2]:
                request["path"] = short[2]
    for key, pattern in {
        "ref": r"(?:ref|ブランチ|タグ|commit)\s*[:=：]?\s*([A-Za-z0-9][A-Za-z0-9._/@+-]*)",
        "base": r"(?:base|比較元)\s*[:=：]?\s*([A-Za-z0-9][A-Za-z0-9._/@+-]*)",
        "path": r"(?:path|パス)\s*[:=：]?\s*([^\s、。]+)",
    }.items():
        match = re.search(pattern, text)
        if match:
            request[key] = match[1]
    # Also accept the short natural-language update shown in the guide.
    if request["operation"] == "refresh" and "ref" not in request:
        match = re.search(r"S[1-9][0-9]*を\s*([A-Za-z0-9][A-Za-z0-9._/@+-]*)\s*に更新", text)
        if not match:
            raise ModelFailure("source_instruction")
        request["ref"] = match[1]
    pages = re.search(r"(?:pages?|ページ)\s*[:=：]?\s*([0-9]+)(?:[-–〜]([0-9]+))?", text)
    if pages:
        start, end = int(pages[1]), int(pages[2] or pages[1])
        if start < 1 or end < start or end - start >= 30:
            raise ModelFailure("source_pages")
        request["pages"] = list(range(start, end + 1))
    if request["operation"] == "exclude" and (file_ids or urls):
        raise ModelFailure("source_instruction")
    return request
