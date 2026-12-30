"""Sandbox entrypoint for predicted-forex-week-01.

Copies PREDICTED.json from alongside this file to the output directory
($MAKEFUN_OUTPUT_DIR or /output) byte-identically with mode 0644.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROOF_FILENAME = "PREDICTED.json"


def copy_predicted_proof() -> Path:
    """Copy PREDICTED.json to the configured output directory with mode 0644."""
    src = Path(__file__).resolve().parent / PROOF_FILENAME
    if not src.is_file():
        raise FileNotFoundError(
            f"Missing binding proof at {src}; run bind.py first to generate {PROOF_FILENAME}"
        )

    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / PROOF_FILENAME

    data = src.read_bytes()
    if not data:
        raise ValueError(f"Binding proof at {src} is empty")
    dst.write_bytes(data)
    os.chmod(dst, 0o644)
    return dst


def main() -> int:
    """Run the proof copy and exit non-zero on failure."""
    try:
        copy_predicted_proof()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
