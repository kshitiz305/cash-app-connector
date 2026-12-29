import json
import shutil
from email.message import EmailMessage
from io import BytesIO
from unittest.mock import patch

import pytest

from cash_adapter import remittance as rem


def test_review_evidence():
    text = "inv 1234–8, INV-1234 USD 1,234.56\nDeduction $5.00 credit note CN-007"
    result = rem.extract_document("advice.txt", text.encode())
    assert json.loads(json.dumps(result)) == result
    assert result["text"] == text
    assert result["references"] == [f"INV-{n}" for n in range(1234, 1239)]
    assert result["credit_notes"] == ["CN-007"]
    assert result["deductions"] == [text.splitlines()[1]]
    assert result["amounts"] == ["1234.56", "5.00"]
    assert result["sources"][0]["references"] == result["references"]

def _text_pdf():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=200)
    font = DictionaryObject({NameObject(k): NameObject(v) for k, v in [
        ("/Type", "/Font"), ("/Subtype", "/Type1"), ("/BaseFont", "/Helvetica")]})
    page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F"): font})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F 18 Tf 30 90 Td (Invoice #0090) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_mail_and_embedded_pdf():
    msg = EmailMessage()
    msg["Subject"] = "INV-111"
    msg.set_content("Invoice 222")
    msg.add_alternative("<script>INV-999</script>", subtype="html")
    msg.add_attachment(_text_pdf(), maintype="application", subtype="pdf", filename="../../evil.pdf")
    result = rem.extract_document("a.eml", msg.as_bytes())
    assert result["references"] == ["INV-111", "INV-222", "INV-0090"]
    assert result["sources"][-1]["page"] == 1
    assert "evil" not in json.dumps(result)
    assert rem.extract_document("x.PDF", _text_pdf())["references"] == ["INV-0090"]


@pytest.mark.skipif(not shutil.which("tesseract"), reason="needs tesseract")
@pytest.mark.parametrize("fmt", ["PNG", "PDF"])
def test_real_ocr(fmt):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (800, 150), "white")
    ImageDraw.Draw(image).text((40, 35), "Invoice 4567", font=ImageFont.load_default(size=64), fill="black")
    buf = BytesIO()
    image.save(buf, format=fmt)
    result = rem.extract_document("scan." + fmt, buf.getvalue())
    assert result["sources"][0]["kind"] == "ocr"
    assert result["references"] == ["INV-4567"]

@pytest.mark.parametrize("filename,data", [
    ("a.txt", b"x" * (rem.MAX_BYTES + 1)), ("a.txt", b"INV 0001-9999"),
    ("a.txt", b"\x00"), ("a.exe", b"INV 1"), ("a.pdf", b"broken"), ("a.png", b"broken"),
    ("a.eml", b"Content-Type: text/html\r\n\r\n<script>INV-123</script>"),
])
def test_rejects_unsafe_inputs(filename, data):
    with pytest.raises(ValueError):
        rem.extract_document(filename, data)


def test_imap_opt_in_read_only_and_duplicate_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("REMITTANCE_IMAP_PASSWORD", "test-only")
    args = ["--host", "mail.invalid", "--user", "demo", "--out", str(tmp_path), "--limit", "1"]
    with patch.object(rem.imaplib, "IMAP4_SSL") as connect:
        with pytest.raises(SystemExit):
            rem.main(args)
        connect.assert_not_called()
        client = connect.return_value.__enter__.return_value
        client.select.return_value = ("OK", [b"22"])
        raw = b"Subject: test\r\n\r\nINV-123"
        client.fetch.return_value = ("OK", [(b"22 BODY[]", raw), b")"])
        rem.main(args + ["--enable-imap"])
        client.select.assert_called_once_with("INBOX", readonly=True)
        client.fetch.assert_called_once_with("22", f"(BODY.PEEK[]<0.{rem.MAX_BYTES + 1}>)")
        assert connect.call_args.kwargs["ssl_context"].check_hostname
        rem.main(args + ["--enable-imap"])
        path, = tmp_path.glob("*.eml")
        assert path.read_bytes() == raw
        assert path.stat().st_mode & 0o077 == 0

def test_customer_prefixes_and_money_punctuation():
    result = rem.extract_document("advice.txt", b"Invoice BL-1002, BL-1003. USD 45, $60.00. CM-123")
    assert result["references"] == ["BL-1002", "BL-1003"]
    assert result["amounts"] == ["45", "60.00"]
    assert result["credit_notes"] == ["CM-123"]
