"""Untrusted remittance evidence only. No connection to payments or posting."""

import argparse
import hashlib
import imaplib
import os
import re
import ssl
import subprocess
from contextlib import closing
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from threading import Lock

MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 200_000
MAX_PAGES = 12
MAX_PIXELS = 12_000_000

_INVOICE = re.compile(
    r"\b(?:inv(?:oices?|s)?[ .:#-]*(?:no[ .:#-]*)?|([a-z]{2,8})-)([0-9]{1,16})"
    r"(?:[ ]*[-–—][ ]*([0-9]{1,16}))?(?![\w–—-])", re.I)
_CREDIT = re.compile(r"\b(credit[ -]?(?:note|memo)|cn|cm)[ .:#-]*([0-9]{1,16})\b", re.I)
_DEDUCTION = re.compile(r"\b(?:deduct(?:ion[s]?|ed)?|discount|short[ -]?pay(?:ment)?|withholding|chargeback|tds)\b", re.I)
_AMOUNT = re.compile(
    r"(?<![\w.,])(?:(?:USD|EUR|GBP|INR|CAD|AUD|[$€£₹])[ ]*([+-]?[0-9]+(?:,[0-9]{3})*(?:\.\d{2})?)"
    r"|([+-]?[0-9]+(?:,[0-9]{3})*\.\d{2}))(?!\w|[.,]\d)", re.I)


def _evidence(text):
    refs = []
    for match in _INVOICE.finditer(text):
        prefix, first, suffix = match.groups()
        prefix = (prefix or "INV").upper()
        if prefix in {"CN", "CM", "PO", "REF", "CHECK", "ACH", "WIRE", "USD", "EUR", "GBP"}:
            continue
        last = first if not suffix else first[:-len(suffix)] + suffix
        if not 0 <= int(last) - int(first) < 100 or len(refs) >= 1000:
            raise ValueError("Ambiguous or excessive invoice range")
        refs.extend(f"{prefix}-{n:0{len(first)}d}" for n in range(int(first), int(last) + 1))
    return {
        "references": list(dict.fromkeys(refs)),
        "credit_notes": [("CM-" if label.lower() == "cm" or label.lower().endswith("memo") else "CN-") + n
                         for label, n in _CREDIT.findall(text)],
        "deductions": [line for line in text.splitlines() if _DEDUCTION.search(line)],
        "amounts": [(a or b).replace(",", "") for a, b in _AMOUNT.findall(text)],
    }


def extract_document(filename: str, data: bytes) -> dict:
    """Return review hints and their original sources, never a payment instruction."""
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("Invalid document size")
    sources = []
    remaining = MAX_TEXT

    def add(kind, raw, **metadata):
        nonlocal remaining
        text = raw.strip()
        remaining -= len(text)
        if remaining < 0 or "\x00" in text:
            raise ValueError("Invalid or excessive document text")
        if text:
            sources.append(dict(kind=kind, text=text, **metadata, **_evidence(text)))

    ext = Path(filename).suffix.lower()
    if ext == ".txt":
        add("text", data.decode("utf-8-sig"))
    elif ext == ".eml":
        _mail(data, add)
    elif ext == ".pdf":
        _pdf(data, add, MAX_PAGES)
    elif ext in {".png", ".jpeg", ".jpg", ".tif", ".tiff"}:
        _image(data, add)
    else:
        raise ValueError("Unsupported document type")
    if not sources:
        raise ValueError("No readable evidence")
    result = {"sha256": hashlib.sha256(data).hexdigest(), "sources": sources,
              "text": "\n".join(s["text"] for s in sources)}
    for key in ("references", "credit_notes", "amounts", "deductions"):
        values = [v for source in sources for v in source[key]]
        result[key] = list(dict.fromkeys(values)) if key in ("references", "credit_notes") else values
    return result

def _mail(data, add):
    try:
        message = BytesParser(policy=policy.default).parsebytes(data)
        add("subject", str(message.get("subject", "")))
        pages = MAX_PAGES
        for i, part in enumerate(message.walk()):
            if i >= 32 or part.get_content_maintype() == "message":
                raise ValueError("Too many MIME parts or nested message")
            mime = part.get_content_type()
            if mime == "text/plain":
                add("plain", part.get_content(), part=i)
            elif mime == "application/pdf" or (
                mime == "application/octet-stream" and (part.get_filename() or "").lower().endswith(".pdf")
            ):
                pages -= _pdf(part.get_payload(decode=True), add, pages, part=i)
    except (LookupError, RecursionError, TypeError) as exc:
        raise ValueError("Invalid email") from exc


def _check_pixels(width, height):
    if not (0 < width <= 12000 and 0 < height <= 12000 and width * height <= MAX_PIXELS):
        raise ValueError("Image dimensions exceed limits")


def _ocr(image):
    buf = BytesIO()
    image.convert("RGB").save(buf, format="PNG")
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "6"], input=buf.getvalue(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=True,
            env={"PATH": os.defpath, "OMP_THREAD_LIMIT": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("OCR unavailable or failed") from exc
    return result.stdout.decode("utf-8")


def _image(data, add):
    from PIL import Image

    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "TIFF"]) as image:
            _check_pixels(*image.size)
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Expected a single image")
            add("ocr", _ocr(image))
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid image") from exc


# PDFium is not safe for concurrent calls, even with distinct documents.
_PDF_LOCK = Lock()


def _pdf(data, add, budget, **metadata):
    import pypdfium2 as pdf

    try:
        with _PDF_LOCK, closing(pdf.PdfDocument(data)) as doc:
            if not 0 < len(doc) <= budget:
                raise ValueError("PDF page limit exceeded")
            for i in range(len(doc)):
                with closing(doc[i]) as page, closing(page.get_textpage()) as layer:
                    if layer.count_chars() > MAX_TEXT:
                        raise ValueError("Excessive PDF text")
                    text = layer.get_text_bounded()
                    if text.strip():
                        add("pdf", text, page=i + 1, **metadata)
                    else:
                        _check_pixels(page.get_width() * 3, page.get_height() * 3)
                        with closing(page.render(scale=3)) as bitmap:
                            add("ocr", _ocr(bitmap.to_pil()), page=i + 1, **metadata)
            return len(doc)
    except pdf.PdfiumError as exc:
        raise ValueError("Invalid or inaccessible PDF") from exc

def _fetch(args, password):
    count = 0
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    with imaplib.IMAP4_SSL(args.host, ssl_context=ssl.create_default_context(), timeout=20) as inbox:
        inbox.login(args.user, password)
        status, sizes = inbox.select("INBOX", readonly=True)
        if status != "OK":
            raise ValueError("Cannot examine INBOX")
        total = int(sizes[0])
        for seq in range(total, max(0, total - args.limit), -1):
            status, parts = inbox.fetch(str(seq), f"(BODY.PEEK[]<0.{MAX_BYTES + 1}>)")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                raise ValueError("Cannot fetch message")
            raw = parts[0][1]
            if not 0 < len(raw) <= MAX_BYTES:
                raise ValueError("Invalid message size")
            path = args.out / (hashlib.sha256(raw).hexdigest() + ".eml")
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as output:
                output.write(raw)
            count += 1
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description="Copy recent INBOX messages locally, read-only")
    parser.add_argument("--enable-imap", action="store_true", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    password = os.getenv("REMITTANCE_IMAP_PASSWORD")
    if not password or not 1 <= args.limit <= 50:
        parser.error("Set REMITTANCE_IMAP_PASSWORD and use a limit of 1–50")
    try:
        saved = _fetch(args, password)
    except (imaplib.IMAP4.error, OSError, ValueError):
        parser.exit(1, "Inbox copy failed; inspect connection, message size and output directory.\n")
    print(f"Saved {saved} new messages")


if __name__ == "__main__":
    main()