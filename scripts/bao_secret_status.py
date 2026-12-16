"""Report which repository secrets OpenBao can supply.

Read-only. Prints one line per expected name and never prints a value. Exit
code 1 means at least one name is missing or empty in Bao.

Usage:
    uv run --frozen python -m scripts.bao_secret_status
"""

from __future__ import annotations

import os
import sys

from dotenv import load_dotenv

from secrets_bao import (
    BAO_HOST,
    BaoSecretsError,
    EXPECTED_NAMES,
    fetch_bao_secrets,
)
from utils.repo_paths import repo_root


def main() -> int:
    load_dotenv(repo_root() / ".env")
    try:
        stored = fetch_bao_secrets(EXPECTED_NAMES)
    except BaoSecretsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"host: {BAO_HOST}")
    problems = 0
    for name in EXPECTED_NAMES:
        value = stored.get(name)
        sources = []
        if os.environ.get(name):
            sources.append("env")
        if value:
            sources.append("bao")
        if sources:
            state = f"ok ({', '.join(sources)})"
        elif value == "":
            state = "empty"
            problems += 1
        else:
            state = "missing"
            problems += 1
        if value and ("\n" in value or "\t" in value):
            state += "  warning: value has a newline or tab"
        print(f"{name:<45} {state}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
