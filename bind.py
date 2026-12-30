"""One-time account binding script for predicted-forex-week-01.

Computes the deterministic make.fun bind nonce, posts a resting BTC-USD limit
buy order on predicted.gg, and writes PREDICTED.json at the repository root.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_SLUG = "predicted-forex-week-01"
DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_RETRY_AFTER_SEC = 30.0
MAX_RETRY_AFTER_SEC = 120.0
HTTP_TIMEOUT_SEC = 30.0


def require_env(name: str) -> str:
    """Return a stripped required environment variable or raise ValueError."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def compute_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the deterministic mf1 bind nonce for predicted.gg."""
    payload = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return f"mf1:{encoded[:40]}"


def build_bind_order(nonce: str) -> dict[str, str]:
    """Build the resting BTC-USD limit buy payload using only allowed fields."""
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }


def _parse_retry_after(header_value: str | None) -> float:
    """Parse a Retry-After header value into seconds with safe bounds."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    if seconds <= 0:
        return DEFAULT_RETRY_AFTER_SEC
    return min(seconds, MAX_RETRY_AFTER_SEC)


def post_order(api_url: str, api_key: str, body: dict[str, str]) -> dict[str, Any]:
    """POST an order to predicted.gg with one retry on HTTP 429."""
    url = f"{api_url.rstrip('/')}/v1/orders"
    raw_body = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    for attempt in range(2):
        req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                text = resp.read().decode("utf-8")
                return json.loads(text)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                delay = _parse_retry_after(exc.headers.get("Retry-After"))
                print(f"HTTP 429 rate limited; sleeping {delay:.1f}s before retrying once", file=sys.stderr)
                time.sleep(delay)
                continue
            raise RuntimeError(f"POST /v1/orders failed with HTTP {exc.code}: {err_body}") from exc

    raise RuntimeError("POST /v1/orders failed after retry")


def write_predicted_json(path: Path, handle: str, response: dict[str, Any]) -> None:
    """Write PREDICTED.json with handle, order, and receipt fields."""
    if "order" not in response or "receipt" not in response:
        raise RuntimeError(f"Unexpected response shape; expected 'order' and 'receipt' keys, got {sorted(response.keys())}")
    payload = {
        "handle": handle,
        "order": response["order"],
        "receipt": response["receipt"],
    }
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, path)


def main() -> int:
    """Execute the one-time binding flow and persist PREDICTED.json."""
    try:
        api_key = require_env("CT_API_KEY")
        makefun_account_id = require_env("MAKEFUN_ACCOUNT_ID")
        agent_id = require_env("PREDICTED_AGENT_ID")
        handle = require_env("PREDICTED_AGENT_HANDLE")
        slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
        api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL

        nonce = compute_nonce(slug, makefun_account_id, agent_id)
        order_body = build_bind_order(nonce)
        print(f"Submitting bind order for slug={slug} handle={handle} client_order_id={nonce}")
        response = post_order(api_url, api_key, order_body)

        out_path = Path(__file__).resolve().parent / "PREDICTED.json"
        write_predicted_json(out_path, handle, response)
        print(f"Wrote {out_path}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
