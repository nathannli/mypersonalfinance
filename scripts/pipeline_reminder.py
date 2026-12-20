"""Weekly Discord reminder for the finance pipeline skills.

Counts the days since the pipeline skills last ran and posts a short reminder
to the Discord finance channel through the existing `DISCORD_ALERT_URL`
webhook. The skills record each run with `--record`, which also copies the
resolved state to the cron copy on rpi5. Until a stamp exists, the newest
pipeline artifact (research packet, review record, gold set or approval) gives
an estimated last activity date.

Usage:
    uv run --frozen python -m scripts.pipeline_reminder --record
    uv run --frozen python -m scripts.pipeline_reminder
    uv run --frozen python -m scripts.pipeline_reminder --dry-run

On rpi5, cron runs `python3 -m scripts.pipeline_reminder` from
`~/.local/share/mypersonalfinance-reminder`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # The rpi5 cron copy uses the system Python.

    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False


from secrets_bao import load_bao_secrets
from utils.repo_paths import (
    PIPELINE_LAST_RUN_FILENAME,
    PRIVATE_APPROVAL_FILENAME,
    PRIVATE_GOLD_FILENAME,
    RESEARCH_ARTIFACTS,
    repo_root,
)

ALERT_TIMEOUT_SECONDS = 10
REMINDER_SYNC_HOST = "rpi5"
REMINDER_INSTALL_DIR = ".local/share/mypersonalfinance-reminder"
SYNC_TIMEOUT_SECONDS = 15


def stamp_path(root: Path | None = None) -> Path:
    """Path of the ignored file that records the latest pipeline run."""

    return (root or repo_root()) / PIPELINE_LAST_RUN_FILENAME


def _now() -> datetime:
    return datetime.now().astimezone()


def record_run(path: Path, now: datetime | None = None) -> datetime:
    """Write the run time to `path`, atomically and readable only by the owner."""

    moment = now or _now()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"last_run": moment.isoformat()}) + "\n"
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return moment


def read_stamp(path: Path) -> datetime | None:
    """Return the recorded run time, or None when it is absent or invalid."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    value = data.get("last_run") if isinstance(data, dict) else None
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def read_snapshot(path: Path) -> tuple[datetime | None, bool] | None:
    """Return `(last_run, recorded)` from a synced state snapshot, or None.

    A snapshot is a state file with an explicit boolean `recorded` field.
    `sync_state` writes one for the rpi5 cron copy, which has no local
    artifacts to compare against.
    """

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or "recorded" not in data:
        return None
    recorded = data.get("recorded")
    if not isinstance(recorded, bool):
        return None
    value = data.get("last_run")
    if value is None:
        return (None, False) if not recorded else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed, recorded


def _activity_candidates(root: Path) -> list[Path]:
    candidates = [
        root / PRIVATE_GOLD_FILENAME,
        root / PRIVATE_APPROVAL_FILENAME,
    ]
    for folder, approvals, suggestions in RESEARCH_ARTIFACTS.values():
        packet_dir = root / folder
        if packet_dir.is_dir():
            candidates.extend(packet_dir.glob("*.json"))
        candidates.extend((root / approvals, root / suggestions))
    return candidates


def latest_activity(root: Path) -> datetime | None:
    """Return the newest modification time among saved pipeline artifacts."""

    latest: datetime | None = None
    for candidate in _activity_candidates(root):
        try:
            modified = datetime.fromtimestamp(candidate.stat().st_mtime).astimezone()
        except OSError:
            continue
        if latest is None or modified > latest:
            latest = modified
    return latest


def resolve_last_run(root: Path) -> tuple[datetime | None, bool]:
    """Return `(last_run, recorded)`.

    `recorded` is True when no saved artifact is newer than the stamp's local
    calendar day. Artifacts written later on the same day belong to the run
    that wrote the stamp. A newer day means a run happened after the last
    recorded stamp, so it becomes the estimate.
    """

    state_file = root / PIPELINE_LAST_RUN_FILENAME
    snapshot = read_snapshot(state_file)
    if snapshot is not None:
        return snapshot
    stamp = read_stamp(state_file)
    activity = latest_activity(root)
    if stamp is None:
        return activity, False
    if activity is not None and _local_date(activity) > _local_date(stamp):
        return activity, False
    return stamp, True


def state_payload(root: Path) -> str:
    """Return the resolved reminder state as JSON for the rpi5 cron copy."""

    last_run, recorded = resolve_last_run(root)
    state = {
        "last_run": last_run.isoformat() if last_run is not None else None,
        "recorded": recorded,
    }
    return json.dumps(state) + "\n"


def sync_state(root: Path) -> None:
    """Copy the resolved reminder state to the rpi5 cron copy.

    The job on rpi5 reads `~/.local/share/mypersonalfinance-reminder/
    .pipeline-last-run.json`, so it can count the days even when this machine
    is asleep or its repository is not reachable.
    """

    remote_script = "\n".join(
        (
            "set -eu",
            "umask 077",
            f'dir="$HOME/{REMINDER_INSTALL_DIR}"',
            'mkdir -p "$dir"',
            'tmp="$dir/.pipeline-last-run.json.tmp"',
            'cat > "$tmp"',
            'mv "$tmp" "$dir/.pipeline-last-run.json"',
        )
    )
    command = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        REMINDER_SYNC_HOST,
        "bash",
        "-c",
        # ssh joins its arguments with spaces, so the remote shell must get the
        # script as one quoted word.
        shlex.quote(remote_script),
    ]
    try:
        result = subprocess.run(
            command,
            input=state_payload(root),
            capture_output=True,
            text=True,
            timeout=SYNC_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"state sync to {REMINDER_SYNC_HOST} timed out after "
            f"{SYNC_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"cannot run ssh to {REMINDER_SYNC_HOST}: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"state sync to {REMINDER_SYNC_HOST} failed (ssh exit {result.returncode})"
        )


def _local_date(value: datetime) -> date:
    if value.tzinfo is None:
        return value.date()
    return value.astimezone().date()


def _display_date(value: date) -> str:
    return f"{value:%b} {value.day}, {value.year}"


def format_message(now: datetime, last_run: datetime | None, *, recorded: bool) -> str:
    """Build the reminder text for the given run time and current time."""

    if last_run is None:
        return "Finance pipeline reminder: no pipeline run is recorded yet."
    today = _local_date(now)
    last_day = _local_date(last_run)
    when = _display_date(last_day)
    if last_day > today:
        if recorded:
            return (
                "Finance pipeline reminder: the last recorded pipeline run is "
                f"dated in the future ({when})."
            )
        return (
            "Finance pipeline reminder: the last pipeline activity is dated "
            f"in the future ({when})."
        )
    days = (today - last_day).days
    if days == 0:
        if recorded:
            return f"Finance pipeline reminder: you ran the pipeline skills today ({when})."
        return (
            f"Finance pipeline reminder: pipeline activity is saved for today ({when})."
        )
    unit = "day" if days == 1 else "days"
    if recorded:
        return (
            f"Finance pipeline reminder: {days} {unit} since you last ran the "
            f"pipeline skills (last run: {when})."
        )
    return (
        f"Finance pipeline reminder: {days} {unit} since the last pipeline "
        f"activity ({when})."
    )


def _curl_config(target: str, payload: str) -> str:
    """Return a curl config that sends `payload` to `target`.

    The config goes to curl over stdin so the webhook URL never appears in the
    process argument list.
    """

    def quoted(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    return (
        "\n".join(
            (
                f'url = "{quoted(target)}"',
                'request = "POST"',
                'header = "Content-Type: application/json"',
                f'data = "{quoted(payload)}"',
            )
        )
        + "\n"
    )


def post_message(message: str, *, url: str | None = None) -> None:
    """Post `message` to the Discord webhook, raising when delivery fails.

    The payload matches `scripts.browseros_common.send_alert`, so the same
    Discord alert destination accepts both. The system curl sends the request
    so the webhook URL stays out of the process list (the config arrives on
    stdin).
    """

    load_bao_secrets(("DISCORD_ALERT_URL",))
    target = url if url is not None else os.environ.get("DISCORD_ALERT_URL", "")
    parsed = urlparse(target)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("DISCORD_ALERT_URL is missing or is not an http(s) URL")
    payload = json.dumps({"message": message})
    result = subprocess.run(
        [
            "/usr/bin/curl",
            "-q",
            "--config",
            "-",
            "--silent",
            "--show-error",
            "--fail-with-body",
            "--max-time",
            str(ALERT_TIMEOUT_SECONDS),
            "--write-out",
            "%{http_code}",
        ],
        input=_curl_config(target, payload),
        capture_output=True,
        text=True,
        check=False,
    )
    code = result.stdout.strip()[-3:]
    if result.returncode != 0:
        status = f", HTTP {code}" if code.isdigit() else ""
        raise RuntimeError(
            f"Discord webhook delivery failed (curl exit {result.returncode}{status})"
        )
    if code.isdigit() and not 200 <= int(code) < 300:
        raise RuntimeError(f"Discord webhook delivery failed (HTTP {code})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--record",
        action="store_true",
        help="Record that the pipeline skills ran now, and sync the state to rpi5",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the reminder message without posting it",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = repo_root()
    load_dotenv(root / ".env")

    if args.record:
        moment = record_run(stamp_path(root))
        print(f"Recorded pipeline run at {moment.isoformat(timespec='seconds')}")
        try:
            sync_state(root)
        except Exception as exc:
            print(
                f"Warning: run recorded locally, but {REMINDER_SYNC_HOST} state "
                f"was not updated: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return 0

    now = _now()
    last_run, recorded = resolve_last_run(root)
    message = format_message(now, last_run, recorded=recorded)
    if args.dry_run:
        print(message)
        return 0
    try:
        post_message(message)
    except Exception as exc:
        print(f"Reminder not sent: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Reminder sent: {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
