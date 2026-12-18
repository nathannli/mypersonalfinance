"""Read repository secrets from OpenBao on rpi4.

The shell helpers in ``~/.config/bash-dot-files/bao-functions.bash`` run ``bao``
on rpi4 over SSH. Python cannot call those bash functions, so this module runs
the same remote command itself and copies the values into ``os.environ``.

The token stays on rpi4 (``~/.vault-token``, or ``BAO_TOKEN_PATH``). No value is
written to disk here, and no error message ever contains a value.

A value already in the environment wins, so an explicit export still overrides.
Every other requested name comes from Bao. There is no offline mode: if Bao
cannot answer, the command fails with the fix.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from collections.abc import Callable, Sequence

BAO_HOST = "rpi4"
BAO_MOUNT = "secret"
BAO_PREFIX = "mypersonalfinance"
LOADED_VARIABLE = "MPF_BAO_LOADED"
TIMEOUT_VARIABLE = "MPF_BAO_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 30.0

# Bao stores these under a different name than the repository uses.
ENV_TO_BAO = {
    "WS_DEBIT_LINK": "WEALTHSIMPLE_DEBIT_LINK",
    "WS_CREDIT_LINK": "WEALTHSIMPLE_CREDIT_LINK",
    "WS_EMAIL": "WEALTHSIMPLE_EMAIL",
    "WS_PASSWORD": "WEALTHSIMPLE_PASSWORD",
    "WS_TOTP_SECRET": "WEALTHSIMPLE_TOTP_SECRET",
    "DISCORD_ALERT_URL": "DISCORD_ALERT_WEBHOOK_URL",
    "LLM_API_KEY": "TRANSACTION_LLM_API_KEY",
    "LLM_BASE_URL": "TRANSACTION_LLM_BASE_URL",
}
BAO_TO_ENV = {bao: env for env, bao in ENV_TO_BAO.items()}

# Every name the repository reads that Bao can supply.
EXPECTED_NAMES = (
    "POSTGRES_CONNECTION_STRING",
    "WS_DEBIT_LINK",
    "WS_CREDIT_LINK",
    "WS_EMAIL",
    "WS_PASSWORD",
    "WS_TOTP_SECRET",
    "AMEX_USER",
    "AMEX_PASSWORD",
    "SIMPLII_USER",
    "SIMPLII_PASSWORD",
    "TD_USER",
    "TD_PASSWORD",
    "TD_VERIFICATION_PHONE_SUFFIX",
    "ROGERS_USER",
    "ROGERS_PASSWORD",
    "ROGERS_VERIFICATION_PHONE_SUFFIX",
    "CIBC_USER",
    "CIBC_PASSWORD",
    "TRIANGLE_USER",
    "TRIANGLE_PASSWORD",
    "TINYFISH_API_KEY",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "TRANSACTION_LLM_MODEL",
    "ENRICHED_TRANSACTION_LLM_MODEL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_MODEL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY",
    "TRANSACTION_LLM_TIMEOUT_SECONDS",
    "DISCORD_ALERT_URL",
    "AMEX_BROWSER_BACKEND",
    "BROWSEROS_DOWNLOAD_DIR",
)

Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess]


class BaoSecretsError(RuntimeError):
    """Bao could not supply the requested names. The message holds no value."""


def load_bao_secrets(
    names: Sequence[str],
    *,
    runner: Runner | None = None,
) -> dict[str, str]:
    """Copy the requested secrets from Bao into ``os.environ``.

    Returns the names this call set, with their values. A name that Bao does
    not hold, or holds empty, is left unset.
    """

    requested = [name for name in dict.fromkeys(names) if name]
    if not requested:
        return {}
    loaded = _loaded_names()
    wanted = [
        name for name in requested if not os.environ.get(name) and name not in loaded
    ]
    if not wanted:
        return {}

    records = _fetch(
        [ENV_TO_BAO.get(name, name) for name in wanted],
        runner or _run_ssh,
    )
    applied: dict[str, str] = {}
    for bao_name, value in records.items():
        env_name = BAO_TO_ENV.get(bao_name, bao_name)
        if not value:
            continue
        if os.environ.get(env_name):
            continue
        os.environ[env_name] = value
        applied[env_name] = value
    _mark_loaded(applied)
    return applied


def fetch_bao_secrets(
    names: Sequence[str],
    *,
    runner: Runner | None = None,
) -> dict[str, str]:
    """Read the requested names from Bao without touching ``os.environ``.

    A name Bao does not hold is absent from the result. A name Bao holds with
    an empty value maps to ``""``.
    """

    requested = [name for name in dict.fromkeys(names) if name]
    if not requested:
        return {}
    records = _fetch(
        [ENV_TO_BAO.get(name, name) for name in requested],
        runner or _run_ssh,
    )
    return {BAO_TO_ENV.get(name, name): value for name, value in records.items()}


def _timeout() -> float:
    raw = os.environ.get(TIMEOUT_VARIABLE, "")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise BaoSecretsError(f"{TIMEOUT_VARIABLE} must be a number") from exc
    if value <= 0:
        raise BaoSecretsError(f"{TIMEOUT_VARIABLE} must be positive")
    return value


def _loaded_names() -> set[str]:
    raw = os.environ.get(LOADED_VARIABLE, "")
    return {name for name in raw.split(",") if name}


def _mark_loaded(names: Sequence[str]) -> None:
    if not names:
        return
    merged = _loaded_names() | set(names)
    os.environ[LOADED_VARIABLE] = ",".join(sorted(merged))


def _ssh_command(bao_names: Sequence[str]) -> list[str]:
    return [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        BAO_HOST,
        "bash",
        "-c",
        # ssh joins its arguments with spaces, so the remote shell must get the
        # script as one quoted word.
        shlex.quote(_remote_script(bao_names)),
    ]


def _remote_script(bao_names: Sequence[str]) -> str:
    quoted = " ".join(shlex.quote(name) for name in bao_names)
    return "\n".join(
        (
            "set -u",
            'export BAO_ADDR="https://rpi4:8200"',
            'export BAO_CACERT="$HOME/.config/openbao/rpi4.crt"',
            "bao status >/dev/null 2>&1",
            "status=$?",
            'if [ "$status" -eq 2 ]; then echo sealed >&2; exit 2; fi',
            'if [ "$status" -ne 0 ]; then echo unreachable >&2; exit 1; fi',
            "bao token lookup >/dev/null 2>&1 || { echo no-token >&2; exit 3; }",
            f"for name in {quoted}; do",
            "  if out=$(bao kv get -mount=secret -format=json "
            f'"{BAO_PREFIX}/$name" 2>/dev/null); then',
            '    printf \'%s\\n\' "$out" | jq -c --arg n "$name" '
            "'{name:$n, value:(.data.data.value // \"\")}'",
            "  else",
            '    printf \'{"name":"%s","missing":true}\\n\' "$name"',
            "  fi",
            "done",
        )
    )


def _run_ssh(command: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _fetch(bao_names: Sequence[str], runner: Runner) -> dict[str, str]:
    timeout = _timeout()
    try:
        result = runner(_ssh_command(bao_names), timeout)
    except subprocess.TimeoutExpired as exc:
        raise BaoSecretsError(
            f"OpenBao on {BAO_HOST} did not answer within {timeout:g}s"
        ) from exc
    except OSError as exc:
        raise BaoSecretsError(f"cannot run ssh to {BAO_HOST}: {exc}") from exc
    if result.returncode == 2:
        raise BaoSecretsError(
            f"OpenBao on {BAO_HOST} is sealed. Run bao-unseal, then retry."
        )
    if result.returncode == 3:
        raise BaoSecretsError(
            f"OpenBao on {BAO_HOST} has no valid token. Run bao-login, then retry."
        )
    if result.returncode != 0:
        raise BaoSecretsError(
            f"OpenBao on {BAO_HOST} did not answer (ssh exit "
            f"{result.returncode}). Check `ssh {BAO_HOST}` and `bao status`."
        )
    return _parse(result.stdout)


def _parse(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BaoSecretsError("OpenBao returned a line that is not JSON") from exc
        name = record.get("name")
        if not isinstance(name, str) or not name:
            raise BaoSecretsError("OpenBao returned a record without a name")
        if record.get("missing"):
            continue
        value = record.get("value")
        if not isinstance(value, str):
            raise BaoSecretsError(f"OpenBao returned no string value for {name}")
        values[name] = value
    return values
