"""Docker HEALTHCHECK probe for the daemon health endpoint."""

from __future__ import annotations

import os
import urllib.request


def main() -> int:
    port = os.environ.get("METRICS_PORT", "9090")
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return 0 if response.status == 200 else 1
    except Exception:  # noqa: BLE001 - any failure means unhealthy
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
