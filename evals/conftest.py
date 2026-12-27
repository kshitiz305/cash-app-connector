import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "src")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

# Test-time values for placeholders. No real secrets are used in tests.
os.environ.setdefault("NETSUITE_REALM_ID", "1234567_TEST")
os.environ.setdefault("SFTP_HOST", "local")
os.environ.setdefault("SAP_ACCOUNT_ID", "ACME-TEST")
os.environ.setdefault("SLACK_WEBHOOK_URL", "")
os.environ.setdefault("EXCEPTION_EMAIL", "")
