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
    """Small adapter that drives BrowserOS neo's single MCP `run` tool.

    BrowserOS neo 0.54 replaced its separate MCP tools (tabs, snapshot, act,
    navigate, download, evaluate_in_page) with one `run` tool that runs
    JavaScript against a Playwright page. Bridges still make those tool-style
    calls; this adapter translates each call into a small run script and
    renders the returned aria snapshot in the text layout the bridges parse.
    """

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.client = Client(
            endpoint,
            timeout=ACTION_TIMEOUT_SECONDS,
            init_timeout=ACTION_TIMEOUT_SECONDS,
        )
        self._real_refs: dict[int, dict[str, str]] = {}
        self._option_refs: dict[int, dict[str, tuple[str, str]]] = {}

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
        code = self._run_code(tool_name, arguments, timeout)
        run_arguments: dict[str, Any] = {"code": code}
        if timeout is not None:
            run_arguments["timeout"] = min(int(timeout * 1000), 900_000)
        try:
            if timeout is None:
                result = await self.client.call_tool("run", run_arguments)
            else:
                result = await self.client.call_tool(
                    "run", run_arguments, timeout=timeout
                )
        except Exception as exc:
            raise RuntimeError(f"BrowserOS MCP {tool_name} failed: {exc}") from exc
        return self._decode_run_result(tool_name, arguments, result)

    def _real_ref(self, page: int, ref: Any) -> str:
        if not isinstance(ref, str) or not ref:
            raise RuntimeError("BrowserOS action needs a control reference")
        return self._real_refs.get(page, {}).get(ref, ref)

    def _run_code(
        self, tool_name: str, arguments: dict[str, Any], timeout: float | None
    ) -> str:
        if tool_name == "tabs":
            return self._tabs_js(arguments)
        page = _require_page_id(arguments.get("page"))
        if tool_name == "snapshot":
            return _page_setup_js(page, missing_is_empty=True) + (
                "let snap;\n"
                "try { snap = await p.ariaSnapshot(); } catch (error) {\n"
                "  await new Promise((resolve) => setTimeout(resolve, 300));\n"
                "  try { snap = await p.ariaSnapshot(); } catch (error2) {\n"
                "    return { url: '', snap: '' };\n"
                "  }\n"
                "}\n"
                "try {\n"
                "  const lines = snap.split('\\n');\n"
                "  for (let i = 0; i < lines.length; i++) {\n"
                "    const match = lines[i].match("
                r'/^(\s*- combobox "[^"]*"[^\n]*\[ref=([^\]]+)\]):?$/'
                ");\n"
                "    if (!match) continue;\n"
                "    try {\n"
                "      const text = (await p.getByRef(match[2]).innerText())"
                ".replace(/\\s+/g, ' ').trim();\n"
                "      if (text) lines[i] = match[1] + ': ' + JSON.stringify(text);\n"
                "    } catch (error) {}\n"
                "  }\n"
                "  snap = lines.join('\\n');\n"
                "} catch (error) {}\n"
                "return { url: p.url(), snap };"
            )
        if tool_name == "act":
            return _page_setup_js(page) + self._act_js(page, arguments)
        if tool_name == "navigate":
            url = arguments.get("url")
            if not isinstance(url, str) or not url:
                raise RuntimeError("BrowserOS navigate needs a URL")
            return _page_setup_js(page) + (
                f"await p.goto({json.dumps(url)}, {{ timeout: 25000 }});\n"
                "return { url: p.url() };"
            )
        if tool_name == "evaluate_in_page":
            source = arguments.get("func")
            if source is None:
                source = arguments.get("code")
            if not isinstance(source, str) or not source.strip():
                raise RuntimeError("BrowserOS evaluate_in_page needs script text")
            expression = _evaluate_expression(source)
            return _page_setup_js(page) + (
                f"const value = await p.evaluate({json.dumps(expression)});\n"
                "return { value: value === undefined ? null : value };"
            )
        if tool_name == "download":
            return _page_setup_js(page) + self._download_js(page, arguments, timeout)
        raise RuntimeError(f"BrowserOS MCP tool is not supported: {tool_name}")

    def _tabs_js(self, arguments: dict[str, Any]) -> str:
        action = arguments.get("action")
        if action == "new":
            url = arguments.get("url")
            lines = ["const p = await context.newPage();"]
            if isinstance(url, str) and url:
                lines.append(
                    "try { await p.goto("
                    f"{json.dumps(url)}, {{ waitUntil: 'domcontentloaded', timeout: 20000 }}"
                    "); } catch (error) {}"
                )
            lines.append("return { page: p.tabId };")
            return "\n".join(lines)
        if action == "close":
            page = _require_page_id(arguments.get("page"))
            return (
                "const __pages = context.pages();\n"
                f"const p = __pages.find((item) => item.tabId === {page});\n"
                "if (p) await p.close();\n"
                "return {};"
            )
        raise RuntimeError(f"BrowserOS tabs action is not supported: {action!r}")

    def _act_js(self, page: int, arguments: dict[str, Any]) -> str:
        kind = arguments.get("kind")
        if kind == "click":
            ref = arguments.get("ref")
            option = self._option_refs.get(page, {}).get(ref)
            if option is not None:
                combobox_ref, label = option
                return (
                    f"await p.getByRef({json.dumps(combobox_ref)})"
                    f".selectOption({json.dumps(label)});\nreturn {{}};"
                )
            real = self._real_ref(page, ref)
            return f"await p.getByRef({json.dumps(real)}).click();\nreturn {{}};"
        if kind == "fill":
            fields = arguments.get("fields")
            if not isinstance(fields, list) or not fields:
                raise RuntimeError("BrowserOS fill needs at least one field")
            lines = []
            for field in fields:
                real = self._real_ref(page, field.get("ref"))
                value = str(field.get("value"))
                lines.extend(
                    [
                        "{",
                        f"  const __field = p.getByRef({json.dumps(real)});",
                        "  await __field.click();",
                        '  await __field.press("ControlOrMeta+a");',
                        '  await __field.press("Backspace");',
                    ]
                )
                if value:
                    lines.append(
                        "  await __field.pressSequentially("
                        f"{json.dumps(value)}, {{ delay: 10 }});"
                    )
                lines.append("}")
            lines.append("return {};")
            return "\n".join(lines)
        if kind == "focus":
            real = self._real_ref(page, arguments.get("ref"))
            return f"await p.getByRef({json.dumps(real)}).focus();\nreturn {{}};"
        if kind == "press":
            key = arguments.get("key")
            if not isinstance(key, str) or not key:
                raise RuntimeError("BrowserOS press needs a key")
            return f"await p.keyboard.press({json.dumps(key)});\nreturn {{}};"
        if kind == "type":
            text = arguments.get("text")
            if not isinstance(text, str):
                raise RuntimeError("BrowserOS type needs text")
            return f"await p.keyboard.type({json.dumps(text)});\nreturn {{}};"
        if kind == "select":
            real = self._real_ref(page, arguments.get("ref"))
            value = arguments.get("value")
            return (
                f"await p.getByRef({json.dumps(real)})"
                f".selectOption({json.dumps(str(value))});\nreturn {{}};"
            )
        if kind in ("check", "uncheck"):
            real = self._real_ref(page, arguments.get("ref"))
            return f"await p.getByRef({json.dumps(real)}).{kind}();\nreturn {{}};"
        raise RuntimeError(f"BrowserOS act kind is not supported: {kind!r}")

    def _download_js(
        self, page: int, arguments: dict[str, Any], timeout: float | None
    ) -> str:
        real = self._real_ref(page, arguments.get("ref"))
        wait_ms = int(
            (timeout if timeout is not None else ACTION_TIMEOUT_SECONDS) * 1000
        )
        return (
            "let download;\n"
            "[download] = await Promise.all([\n"
            f"  p.waitForEvent('download', {{ timeout: {wait_ms} }}),\n"
            f"  p.getByRef({json.dumps(real)}).click(),\n"
            "]);\n"
            "const failure = await download.failure();\n"
            "if (failure) {\n"
            "  const reason = /cancel/i.test(failure)\n"
            "    ? 'Download was canceled' : failure;\n"
            "  throw new Error('download failed: ' + reason);\n"
            "}\n"
            "const path = await download.path();\n"
            "return { path: path, suggestedFilename: download.suggestedFilename() };"
        )

    def _decode_run_result(
        self, tool_name: str, arguments: dict[str, Any], result: Any
    ) -> Any:
        content = getattr(result, "content", None)
        if content is None:
            raise RuntimeError("BrowserOS returned an empty run result")
        try:
            payload, _ = json.JSONDecoder().raw_decode(
                _first_content_text(content).lstrip()
            )
        except (TypeError, ValueError) as exc:
            raise RuntimeError("BrowserOS returned an unreadable run result") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("BrowserOS returned an unexpected run result")
        if tool_name == "snapshot":
            page = _require_page_id(arguments.get("page"))
            aria = payload.get("snap")
            url = payload.get("url")
            real_refs: dict[str, str] = {}
            option_refs: dict[str, tuple[str, str]] = {}
            rendered = _render_run_snapshot(
                aria if isinstance(aria, str) else "",
                url if isinstance(url, str) else "",
                real_refs,
                option_refs,
            )
            self._real_refs[page] = real_refs
            self._option_refs[page] = option_refs
            return rendered
        if tool_name == "evaluate_in_page":
            return payload.get("value")
        if tool_name == "download":
            path = payload.get("path")
            if not isinstance(path, str) or not path:
                raise RuntimeError("BrowserOS did not return a downloaded CSV path")
            return {"path": path, "download_path": path}
        return payload


def _first_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if not content:
            raise RuntimeError("BrowserOS returned empty content")
        return response_text(content[0])
    return response_text(content)


_RUN_REF_PATTERN = re.compile(r"\[ref=([^\]\s]+)\]")
_PLAIN_REF_PATTERN = re.compile(r"^e\d+$")
_YAML_QUOTED_CONTROL = re.compile(r"^(\s*)- '(.*)'$")
_CONTROL_ROLE_START = re.compile(r'^[A-Za-z][A-Za-z0-9]* "')
_COMBOBOX_LINE = re.compile(r'^(\s*)- combobox "')
_OPTION_LINE = re.compile(r'^(\s*)- option ("[^"]*")(.*)$')
_CONTROL_VALUE_LINE = re.compile(r"^(\s*- [A-Za-z][^\n]*\[ref=e\d+\]): (.+)$")


def _require_page_id(page: Any) -> int:
    if isinstance(page, bool) or not isinstance(page, int) or page < 0:
        raise RuntimeError("BrowserOS did not return a valid task-owned page id")
    return page


def _page_setup_js(page: int, *, missing_is_empty: bool = False) -> str:
    lines = [
        "const __pages = context.pages();",
        f"const p = __pages.find((item) => item.tabId === {page});",
    ]
    if missing_is_empty:
        lines.append("if (!p) return { url: '', snap: '' };")
    else:
        lines.append("if (!p) throw new Error('BrowserOS page is no longer open');")
    return "\n".join(lines) + "\n"


def _evaluate_expression(source: str) -> str:
    """Wrap an old evaluate_in_page script as a Playwright evaluate expression."""
    stripped = source.lstrip()
    if stripped.startswith(("(", "async ", "function ", "function(")):
        return f"({source})()"
    return f"(() => {{\n{source}\n}})()"


def _unquote_scalar(text: str) -> str:
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def _quote_value(value: str) -> str:
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value
    return f'"{_unquote_scalar(value)}"'


def _quote_control_value(line: str) -> str:
    match = _CONTROL_VALUE_LINE.match(line)
    if match is None:
        return line
    return f"{match.group(1)}: {_quote_value(match.group(2).strip())}"


def _with_combobox_display(line: str, chosen: str | None) -> str:
    stripped = line.rstrip()
    if chosen is None:
        return _quote_control_value(stripped)
    match = _CONTROL_VALUE_LINE.match(stripped)
    if match is not None:
        return f'{match.group(1)}: "{chosen}"'
    if stripped.endswith(":"):
        return f'{stripped[:-1]}: "{chosen}"'
    return _quote_control_value(stripped)


def _render_run_snapshot(
    aria: str,
    url: str,
    real_refs: dict[str, str],
    option_refs: dict[str, tuple[str, str]],
) -> str:
    """Render a neo aria snapshot in the snapshot text the bridges parse.

    The old BrowserOS snapshot tool returned page text with an
    ``[UNTRUSTED_PAGE_CONTENT ... origin=...]`` header, ``e<n>`` refs, quoted
    control values and referenced option lines. ``run`` returns a Playwright
    aria snapshot: no header, frame-scoped refs, unquoted values, and options
    nested under their combobox without refs. This restores the old shape and
    records what an option ref or a frame-scoped ref stands for.
    """
    if not isinstance(url, str) or not url.startswith("https://"):
        return ""

    alias_by_original: dict[str, str] = {}
    next_alias = 900001
    normalized: list[str] = []
    for raw in aria.splitlines():
        line = raw
        quoted = _YAML_QUOTED_CONTROL.match(line)
        if quoted and _CONTROL_ROLE_START.match(quoted.group(2)):
            line = f"{quoted.group(1)}- {quoted.group(2).replace(chr(39) * 2, chr(39))}"

        def alias_ref(match: re.Match[str]) -> str:
            nonlocal next_alias
            original = match.group(1)
            if _PLAIN_REF_PATTERN.match(original):
                return match.group(0)
            alias = alias_by_original.get(original)
            if alias is None:
                alias = f"e{next_alias}"
                next_alias += 1
                alias_by_original[original] = alias
                real_refs[alias] = original
            return f"[ref={alias}]"

        normalized.append(_RUN_REF_PATTERN.sub(alias_ref, line))

    next_option = 800001
    rendered: list[str] = []
    index = 0
    while index < len(normalized):
        line = normalized[index]
        if not _COMBOBOX_LINE.match(line):
            rendered.append(_quote_control_value(line))
            index += 1
            continue
        indent = len(line) - len(line.lstrip())
        end = index + 1
        while end < len(normalized):
            child = normalized[end]
            if child.strip() and len(child) - len(child.lstrip()) <= indent:
                break
            end += 1
        block = normalized[index + 1 : end]
        ref_match = _RUN_REF_PATTERN.search(line)
        combobox_ref = ref_match.group(1) if ref_match else None
        labels: list[str] = []
        chosen: str | None = None
        for position, child in enumerate(block):
            option = _OPTION_LINE.match(child)
            if option is None:
                block[position] = _quote_control_value(child)
                continue
            label = _unquote_scalar(option.group(2))
            rest = option.group(3)
            labels.append(label)
            if "[selected]" in rest and chosen is None:
                chosen = label
            if combobox_ref is not None and "[ref=" not in rest:
                option_alias = f"e{next_option}"
                next_option += 1
                option_refs[option_alias] = (
                    real_refs.get(combobox_ref, combobox_ref),
                    label,
                )
                rest = f"{rest} [ref={option_alias}]"
            block[position] = f"{option.group(1)}- option {option.group(2)}{rest}"
        if chosen is None and labels:
            chosen = labels[0]
        rendered.append(_with_combobox_display(line, chosen))
        rendered.extend(block)
        index = end

    body = "\n".join(rendered)
    return f"[UNTRUSTED_PAGE_CONTENT nonce=1 origin={url}] data\n{body}\n[END]"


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
    if match:
        return match.group(1)
    # Some pages nest the value as a child text node under the control line
    # instead of reporting it inline (Simplii's date textboxes do).
    lines = current.splitlines()
    for index, line in enumerate(lines):
        if f"[ref={ref}]" not in line:
            continue
        indent = len(line) - len(line.lstrip())
        for child in lines[index + 1 :]:
            if child.strip() and len(child) - len(child.lstrip()) <= indent:
                break
            text = re.match(r"\s*- text:\s*(.+)$", child)
            if text:
                return text.group(1).strip()
        break
    return None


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
