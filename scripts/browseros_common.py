"""Generic BrowserOS helpers shared by the bank bridges.

Nothing here knows a bank. Each bridge imports these names into its own
namespace, so a bank file holds only that bank's UI flow.
"""

import asyncio
import json
import logging
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import time
import urllib.request
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from fastmcp import Client

from secrets_bao import load_bao_secrets

# send_alert's log lines keep the logger name they printed before the move (V4).
logger = logging.getLogger("td_browseros_bridge")

ACTION_TIMEOUT_SECONDS = 30
DEFAULT_BROWSEROS_MCP_URL = "http://127.0.0.1:9010/mcp"
DEFAULT_BROWSEROS_DOWNLOAD_DIR = Path.home() / ".browseros" / "tool-output"
BROWSEROS_START_TIMEOUT_SECONDS = 30
NO_ACTIVE_PAGE_ERROR = "BrowserOS did not return the active page URL"
CONTROL_PATTERN = re.compile(r'^\s*- ([A-Za-z]+) "([^"]*)"[^\n]*\[ref=(e\d+)\]')
OPTION_PATTERN = re.compile(r'^\s*- option "([^"]*)"')
INTERACTIVE_PATTERN = re.compile(
    r'^\s*- (combobox|textbox|radio|button|checkbox|link|menuitem) "'
)
ALERT_TIMEOUT_SECONDS = 10
SIGN_OUT_SETTLE_SECONDS = 2


class BrowserOSSession(Protocol):
    async def call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any: ...


class BrowserOSSessionFactory(Protocol):
    def __call__(
        self, endpoint: str
    ) -> AbstractAsyncContextManager[BrowserOSSession]: ...


class FastMCPBrowserOSSession:
    """Small adapter that keeps BrowserOS MCP responses out of bridge callers."""

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.client = Client(
            endpoint,
            timeout=ACTION_TIMEOUT_SECONDS,
            init_timeout=ACTION_TIMEOUT_SECONDS,
        )

    async def __aenter__(self) -> "FastMCPBrowserOSSession":
        await asyncio.to_thread(ensure_browseros_mcp, self.endpoint)
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.client.__aexit__(*args)

    async def call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        try:
            if timeout is None:
                result = await self.client.call_tool(tool_name, arguments)
            else:
                result = await self.client.call_tool(
                    tool_name, arguments, timeout=timeout
                )
        except Exception as exc:
            raise RuntimeError(f"BrowserOS MCP {tool_name} failed: {exc}") from exc
        return _normalize_mcp_result(tool_name, result)


def _first_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if not content:
            raise RuntimeError("BrowserOS returned empty content")
        return response_text(content[0])
    return response_text(content)


def _read_confined_tool_output(raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise RuntimeError("BrowserOS returned an invalid tool output path")
    root = DEFAULT_BROWSEROS_DOWNLOAD_DIR.expanduser().resolve()
    try:
        resolved = Path(raw_path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(
            f"BrowserOS saved output file is missing or unreadable: {exc}"
        ) from exc
    if not resolved.is_relative_to(root):
        raise RuntimeError("BrowserOS saved output path escapes tool-output directory")
    if not resolved.is_file():
        raise RuntimeError("BrowserOS saved output path is not a regular file")
    try:
        return resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"BrowserOS saved output file could not be read: {exc}"
        ) from exc


def _normalize_mcp_result(tool_name: str, result: Any) -> Any:
    data = getattr(result, "data", None)
    content = getattr(result, "content", None)
    if tool_name == "snapshot":
        if isinstance(data, dict) and data.get("writtenToFile") is True:
            return _read_confined_tool_output(data.get("path"))
        if content is not None:
            return _first_content_text(content)
        return data
    if tool_name == "evaluate_in_page":
        if isinstance(data, dict):
            if data.get("writtenToFile") is True:
                raw = _read_confined_tool_output(data.get("path"))
                try:
                    envelope = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        "BrowserOS saved evaluate output is invalid JSON"
                    ) from exc
                if (
                    not isinstance(envelope, dict)
                    or envelope.get("isError") is not False
                ):
                    raise RuntimeError(
                        "BrowserOS saved evaluate output reported an error"
                    )
                structured = envelope.get("structuredContent")
                if not isinstance(structured, dict) or "value" not in structured:
                    raise RuntimeError(
                        "BrowserOS saved evaluate output is missing structuredContent.value"
                    )
                return structured["value"]
            return data.get("value")
        if content is not None:
            return _first_content_text(content)
        return data
    return data if data is not None else content


def browseros_mcp_url() -> str:
    endpoint = os.environ.get("BROWSEROS_MCP_URL", DEFAULT_BROWSEROS_MCP_URL)
    parsed = urlparse(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("BROWSEROS_MCP_URL must be a loopback HTTP(S) URL")
    return endpoint


def endpoint_listening(endpoint: str) -> bool:
    parsed = urlparse(endpoint)
    host = parsed.hostname
    if host is None:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def ensure_browseros_mcp(endpoint: str) -> None:
    if endpoint_listening(endpoint):
        return
    try:
        subprocess.run(
            ["open", "-a", "BrowserOS neo"],
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not start BrowserOS neo") from exc
    deadline = time.monotonic() + BROWSEROS_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if endpoint_listening(endpoint):
            return
        time.sleep(0.5)
    raise RuntimeError(
        f"BrowserOS MCP is not listening at {endpoint} after starting BrowserOS neo"
    )


def response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    if isinstance(response, dict):
        text = response.get("text")
        if isinstance(text, str):
            return text
        return "\n".join(response_text(value) for value in response.values())
    if isinstance(response, list):
        return "\n".join(response_text(value) for value in response)
    return str(response)


def page_from_response(response: Any) -> int:
    if isinstance(response, dict):
        page = response.get("page")
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            raise RuntimeError("BrowserOS did not return a valid task-owned page id")
        return page
    if isinstance(response, list):
        if not response:
            raise RuntimeError("BrowserOS did not return a task-owned page")
        first_text = response_text(response[0])
    else:
        first_text = response_text(response)
    match = re.search(
        r"\b(?:opened|created)\s+page\s+(\d+)\b", first_text, re.IGNORECASE
    )
    if match is None:
        raise RuntimeError("BrowserOS did not return a task-owned page")
    try:
        return int(match.group(1))
    except ValueError as exc:
        # Python caps int() at 4300 digits, and this text is untrusted page content.
        raise RuntimeError("BrowserOS returned an implausible page id") from exc


def browseros_download_dir() -> Path:
    load_bao_secrets(("BROWSEROS_DOWNLOAD_DIR",))
    return (
        Path(os.environ.get("BROWSEROS_DOWNLOAD_DIR", DEFAULT_BROWSEROS_DOWNLOAD_DIR))
        .expanduser()
        .resolve()
    )


def download_path(response: Any) -> Path:
    path: Path | None = None
    if isinstance(response, dict):
        for key in ("path", "download_path"):
            value = response.get(key)
            if isinstance(value, str):
                path = Path(value)
                break
    if path is None:
        # BrowserOS reports the save location in prose and appends " (n)" when
        # the browser's own download directory already holds that name.
        match = re.search(r"(/[\w./ ()-]+\.(?:csv|CSV))\b", response_text(response))
        if match is None:
            raise RuntimeError("BrowserOS did not return a downloaded CSV path")
        path = Path(match.group(1))
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(browseros_download_dir())
    except ValueError as exc:
        raise RuntimeError(
            "BrowserOS returned a path outside its download directory"
        ) from exc
    return resolved


async def snapshot(session: BrowserOSSession, page: int) -> str:
    return response_text(await session.call("snapshot", {"page": page}))


async def click(session: BrowserOSSession, page: int, ref: str) -> None:
    await session.call("act", {"page": page, "kind": "click", "ref": ref})


class InteractiveChallengeError(RuntimeError):
    """A bank asked for something only a human can complete."""


def require_no_interactive_challenge(
    current: str,
    *,
    bank: str,
    markers: tuple[str, ...],
    error: type[RuntimeError] = InteractiveChallengeError,
    allow: tuple[str, ...] = (),
) -> None:
    """Raise when a marker shows, unless an `allow` text marks the page as safe."""
    normalized = current.lower()
    if any(text in normalized for text in allow):
        return
    if any(marker in normalized for marker in markers):
        raise error(f"{bank} requires an interactive security challenge")


def page_url(current: str) -> str:
    match = re.match(
        r"^\[UNTRUSTED_PAGE_CONTENT\b[^\]]*\borigin=(https://[^\s\]]+)", current
    )
    if match is None:
        raise RuntimeError(NO_ACTIVE_PAGE_ERROR)
    return match.group(1)


def controls(
    current: str, roles: tuple[str, ...] | None = None
) -> list[tuple[str, str, str]]:
    """Every named, referenced control in a snapshot as (role, name, ref)."""
    found = []
    for line in current.splitlines():
        match = CONTROL_PATTERN.match(line)
        if match and (roles is None or match.group(1) in roles):
            found.append((match.group(1), match.group(2), match.group(3)))
    return found


def has_heading(current: str, name: str) -> bool:
    """Whether a snapshot carries this heading (headings need not be refs)."""
    return re.search(rf'^\s*- heading "{re.escape(name)}"', current, re.M) is not None


def find_control(
    current: str, names: tuple[str, ...], roles: tuple[str, ...]
) -> tuple[str, str] | None:
    for _, name, ref in controls(current, roles):
        if any(candidate.lower() in name.lower() for candidate in names):
            return name, ref
    return None


def displayed_value(current: str, ref: str) -> str | None:
    match = re.search(rf'\[ref={re.escape(ref)}\]:\s*"([^"]*)"', current)
    return match.group(1) if match else None


def state_of(
    current: str, names: tuple[str, ...], roles: tuple[str, ...]
) -> str | None:
    """The value a control reports now, looked up afresh so refs may shift."""
    found = find_control(current, names, roles)
    return None if found is None else displayed_value(current, found[1])


def options_of(current: str, combobox_ref: str) -> list[str]:
    """Option labels belonging to one combobox, read from its own block."""
    lines = current.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().startswith("- combobox") and f"[ref={combobox_ref}]" in line:
            start = index + 1
            break
    if start is None:
        return []
    labels = []
    for line in lines[start:]:
        if match := OPTION_PATTERN.match(line):
            labels.append(match.group(1))
            continue
        if INTERACTIVE_PATTERN.match(line):
            break
    return labels


async def act(
    session: BrowserOSSession, page: int, kind: str, **arguments: object
) -> str:
    return response_text(
        await session.call(
            "act", {"page": page, "kind": kind, "diff": "none", **arguments}
        )
    )


async def wait_for(
    session: BrowserOSSession,
    page: int,
    predicate: Callable[[str], bool],
    description: str,
    *,
    bank: str,
    error: type[RuntimeError] = RuntimeError,
    check: Callable[[str], object] | None = None,
    timeout: float = ACTION_TIMEOUT_SECONDS,
    poll_seconds: float = 0.5,
) -> str:
    """Poll snapshots until `predicate` holds; `check` may raise on each one."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        if check is not None:
            check(current)
        if predicate(current):
            return current
        await asyncio.sleep(poll_seconds)
    raise error(f"Timed out waiting for {bank} {description}")


def control_named(current: str, name: str, roles: tuple[str, ...]) -> str | None:
    """Ref of the control whose whole name is `name`, ignoring case and padding."""
    for _, found, ref in controls(current, roles):
        if found.strip().lower() == name.lower():
            return ref
    return None


def require_named(
    current: str,
    name: str,
    roles: tuple[str, ...],
    error: str,
    *,
    error_type: type[RuntimeError] = RuntimeError,
) -> str:
    ref = control_named(current, name, roles)
    if ref is None:
        raise error_type(error)
    return ref


def required(
    current: str,
    name: str,
    roles: tuple[str, ...] = ("button",),
    *,
    bank: str,
    error: type[RuntimeError],
) -> str:
    ref = control_named(current, name, roles)
    if ref is None:
        raise error(f"{bank} page changed: {name} unavailable")
    return ref


def refs_for_role(current: str, role: str) -> list[str]:
    return re.findall(rf"- {re.escape(role)}\b[^\n]*\[ref=(e\d+)\]", current)


def button_ref(current: str, name: str) -> str | None:
    match = re.search(
        rf'- button "{re.escape(name)}"(?![^\n]*\[disabled\])[^\n]*\[ref=(e\d+)\]',
        current,
    )
    return match.group(1) if match else None


@asynccontextmanager
async def task_tab(
    session_factory: BrowserOSSessionFactory,
    url: str,
    *,
    bank: str,
    log: logging.Logger,
    workdir_prefix: str,
    origin_check: Callable[[str], object],
    sign_out_names: tuple[str, ...],
    sign_out_roles: tuple[str, ...],
) -> AsyncIterator[tuple[BrowserOSSession, int, Path]]:
    """Yield (session, page, workdir) for one task-owned tab.

    On exit it signs out, but only on the bank's verified origin, and closes
    only the page it opened. The work folder is the caller's on success and
    removed here on any failure.
    """
    workdir = Path(tempfile.mkdtemp(prefix=workdir_prefix))
    try:
        async with session_factory(browseros_mcp_url()) as session:
            page = page_from_response(
                await session.call("tabs", {"action": "new", "url": url})
            )
            try:
                yield session, page, workdir
            finally:
                try:
                    current = await snapshot(session, page)
                    origin_check(current)
                    button = find_control(current, sign_out_names, sign_out_roles)
                    if button:
                        await click(session, page, button[1])
                        # Let the sign-out request leave before the tab closes.
                        await asyncio.sleep(SIGN_OUT_SETTLE_SECONDS)
                except Exception:
                    log.warning("%s sign-out could not be confirmed", bank)
                finally:
                    try:
                        await session.call("tabs", {"action": "close", "page": page})
                    except Exception:
                        log.warning("%s task tab could not be closed", bank)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def send_alert(message: str) -> None:
    """Log the notice, and post it to the Discord alert bot when one is configured.

    A failed post is logged by exception type only, never raised: a missing
    notification must not abort a sign-in the person can still approve.
    """
    logger.warning(message)
    load_bao_secrets(("DISCORD_ALERT_URL",))
    url = os.environ.get("DISCORD_ALERT_URL", "")
    if not url:
        return
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        logger.warning("DISCORD_ALERT_URL is not an http(s) URL; notice not posted")
        return
    request = urllib.request.Request(
        url,
        data=json.dumps({"message": message}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=ALERT_TIMEOUT_SECONDS):
            pass
    except Exception as exc:
        logger.warning("Discord alert not delivered (%s)", type(exc).__name__)


def read_verification_code(
    deadline: float,
    *,
    fd: int | None = None,
    bank: str = "CIBC",
    pattern: str = "[0-9]{6}",
    hint: str = "exactly six ASCII digits",
    error: type[RuntimeError],
) -> str:
    """Read hidden SSH terminal input; select bounds even blocked input."""
    try:
        fd = sys.stdin.fileno() if fd is None else fd
    except (OSError, ValueError):
        raise error(
            f"{bank} MFA requires an interactive SSH terminal; no echo fallback"
        ) from None
    if not os.isatty(fd):
        raise error(
            f"{bank} MFA requires an interactive SSH terminal; no echo fallback"
        )
    previous = termios.tcgetattr(fd)
    hidden = termios.tcgetattr(fd)
    hidden[3] &= ~(termios.ECHO | termios.ECHONL)
    pending = b""
    try:
        termios.tcsetattr(fd, termios.TCSANOW, hidden)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise error(f"Timed out waiting for {bank} verification code; rerun")
            print(f"{bank} verification code: ", end="", file=sys.stderr, flush=True)
            while b"\n" not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                    raise error(
                        f"Timed out waiting for {bank} verification code; rerun"
                    )
                chunk = os.read(fd, 1024)
                if not chunk:
                    raise error(f"{bank} verification input ended; rerun")
                pending += chunk
            line, pending = pending.split(b"\n", 1)
            print(file=sys.stderr)
            code = line.decode("ascii", errors="replace").strip()
            if re.fullmatch(pattern, code):
                if time.monotonic() >= deadline:
                    raise error(
                        f"Timed out waiting for {bank} verification code; rerun"
                    )
                return code
            print(f"Enter {hint}.", file=sys.stderr)
    except BaseException:
        termios.tcflush(fd, termios.TCIFLUSH)
        raise
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, previous)
