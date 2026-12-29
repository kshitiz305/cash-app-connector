# Remittance evidence

`cash_adapter.remittance.extract_document(filename: str, data: bytes) -> dict` works locally. It never reads a filename from disk, creates a payment, modifies an invoice or posts to an ERP. Pass bytes already bounded at upload time. Example from a checkout with `PYTHONPATH=src`:

```python
from cash_adapter.remittance import extract_document

result = extract_document('advice.txt', 'inv 1234–8; deduction $5.00'.encode())
assert result['references'] == [f'INV-{n}' for n in range(1234, 1239)]
```

The JSON-safe result contains the input `sha256`, extracted `text`, ordered distinct candidate `references` and `credit_notes`, `amounts` (decimal strings without grouping or currency), `deductions` (matching lines) and `sources`. Each source records its `kind`, text and the same four hint lists, plus a one-based PDF `page` and/or zero-based MIME walk `part` where applicable. Read the original source for sign, currency and context. Repeated figures are not summed or assigned to invoices. English labels and prefix-number tokens such as BL-1002 are heuristics, not proof of identity. Verify ranges (maximum 100 candidates each), OCR and all deductions against originals. A hash identifies bytes, not a sender.

## Formats and boundaries

- UTF-8 `.txt`; `.eml` subject, plain MIME text and PDF attachments. HTML and unsupported attachments are ignored; no links fetched or attachment paths used. Nested messages rejected. Do not assume complete coverage.
- `.pdf` uses pypdfium2 for text, rendering pages without text at 3× for OCR. Mixed pages with a text layer are not OCRed. `.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff` accept one image. OCR needs Pillow and system `tesseract` with English data on the system path. Tests also use pypdf to generate a text PDF.
- Maximum 8 MiB input, 200,000 extracted source characters, 32 MIME parts, 12 PDF pages combined, 12 megapixels and 12,000 pixels per side for OCR input, 12 seconds per Tesseract call. Invalid, excessive or unreadable documents can raise `ValueError`; quarantine failures for review. Limits are not a sandbox. Run untrusted parsing in a low-privilege offline worker with memory, CPU and wall-time limits. Escape output as text, never instructions, HTML or spreadsheet formulas. Protect originals and extracted data as sensitive.

## Optional read-only inbox copy

Use a dedicated account and a private destination outside the repository. Supply `REMITTANCE_IMAP_PASSWORD` via a secret manager to this command only. No network fetch happens on import or during extraction.

```sh
PYTHONPATH=src .venv/bin/python -m cash_adapter.remittance --enable-imap \
  --host mail.example.org --user remittance@example.org --out /private/inbox --limit 10
```

Requires explicit opt-in, verified TLS (993), `INBOX` read-only selection and `BODY.PEEK` without setting Seen. Copies the latest 1–50 messages (default 10), not an incremental sync. Files are named `<sha256>.eml`, created mode 0600 without overwriting. On failure, earlier copies may remain; check hashes before ingesting, particularly after interruption. Fetching does not parse or post. Test offline with `.venv/bin/python -m pytest evals/test_remittance.py -q` (IMAP mocked).
