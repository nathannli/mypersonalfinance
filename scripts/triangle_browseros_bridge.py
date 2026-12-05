#!/usr/bin/env python3
"""Triangle (Canadian Tire Bank) BrowserOS bridge. UI facts verified 2026-12-04; see private spec."""

import asyncio
import logging
import re
import shutil
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from scripts.amex_browseros_bridge import (
    FastMCPBrowserOSSession,
    browseros_mcp_url,
    click,
    download_path,
    page_from_response,
    snapshot,
)
from scripts.browser_common import move_download
from scripts.cibc_browseros_bridge import read_verification_code
from scripts.rogers_browseros_bridge import control_named
from scripts.simplii_browseros_bridge import act, find_control, page_url
from scripts.td_browseros_bridge import send_alert


class TriangleError(RuntimeError):
    """Actionable, secret-free failure safe for the CLI to display."""


logger = logging.getLogger("triangle_browseros_bridge")
HOST = "www.ctfs.com"
LOGIN_URL = f"https://{HOST}/content/dashpublic/en/login.html"
DETAILS_URL = f"https://{HOST}/content/dash/en/private/Details.html"
PRIVATE_PATH = "/content/dash/en/private/"
VERIFICATION_PATH = "/content/dash/en/public/login_personal_verification.html"
PERIOD_BOX = "STATEMENT PERIOD"
CURRENT = "Current"
# A purchase posts a few days after it happens, so it can land one cycle later.
POSTING_SLACK = timedelta(days=7)
STOP_WORDS = (
    "captcha",
    "verify you are human",
    "incorrect",
    "invalid code",
    "code has expired",
    "session has expired",
    "account is locked",
    "temporarily unavailable",
)


def require_origin(current: str) -> str:
    url = page_url(current)
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != HOST
        or parsed.port not in (None, 443)
    ):
        raise TriangleError("Refusing Triangle action outside verified HTTPS origin")
    return parsed.path


def check_page(current: str) -> str:
    path = require_origin(current)
    normalized = current.lower()
    if any(text in normalized for text in STOP_WORDS):
        raise TriangleError(
            "Triangle security challenge or site error; inspect the page and rerun"
        )
    return path


def required(current: str, name: str, roles=("button",)) -> str:
    ref = control_named(current, name, roles)
    if ref is None:
        raise TriangleError(f"Triangle page changed: {name} unavailable")
    return ref


def code_box(current: str) -> str | None:
    """The verification page's only textbox, which carries no accessible name."""
    boxes = re.findall(r"^\s*- textbox\b[^\n]*\[ref=(e\d+)\]", current, re.M)
    if len(boxes) > 1:
        raise TriangleError("Triangle verification page changed: several inputs")
    return boxes[0] if boxes else None


async def wait_for(session, page, predicate, description, *, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        check_page(current)
        if predicate(current):
            return current
        await asyncio.sleep(0.5)
    raise TriangleError(f"Timed out waiting for Triangle {description}")


async def authenticate(session, page, user: str, password: str) -> None:
    deadline = time.monotonic() + 300
    signed_in = code_sent = False
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        path = check_page(current)
        if path.startswith(PRIVATE_PATH):
            return
        if path == VERIFICATION_PATH and (box := code_box(current)):
            if code_sent:
                raise TriangleError(
                    "Triangle rejected or expired the code; rerun without resending"
                )
            mfa_deadline = time.monotonic() + 180
            send_alert(
                "Triangle sign-in emailed a verification code. Enter it in the terminal, not Discord."
            )
            code = read_verification_code(
                mfa_deadline,
                bank="Triangle",
                pattern="[0-9]{6,8}",
                hint="the 6 to 8 digit code",
                error=TriangleError,
            )
            current = await snapshot(session, page)
            if check_page(current) != VERIFICATION_PATH or time.monotonic() >= (
                mfa_deadline
            ):
                raise TriangleError("Triangle verification expired; rerun")
            await act(
                session,
                page,
                "fill",
                fields=[{"ref": code_box(current) or box, "value": code}],
                sensitive=True,
            )
            del code
            current = await snapshot(session, page)
            check_page(current)
            await click(session, page, required(current, "SUBMIT"))
            code_sent = True
            await wait_for(
                session,
                page,
                lambda c: urlparse(page_url(c)).path != VERIFICATION_PATH,
                "code acceptance",
                timeout=30,
            )
            continue
        user_box = find_control(current, ("Username",), ("textbox",))
        password_box = find_control(current, ("Password",), ("textbox",))
        if user_box and password_box and not signed_in:
            await act(
                session,
                page,
                "fill",
                fields=[
                    {"ref": user_box[1], "value": user},
                    {"ref": password_box[1], "value": password},
                ],
                sensitive=True,
            )
            current = await snapshot(session, page)
            check_page(current)
            await click(session, page, required(current, "Sign In"))
            signed_in = True
            continue
        await asyncio.sleep(0.5)
    raise TriangleError(
        "Triangle sign-in timed out; check credentials or unknown verification challenge and rerun"
    )


def periods_to_fetch(options: list[str], since: date, until: date) -> list[str]:
    """Statement periods whose posting window can hold a transaction in range.

    Each statement dated D covers posts after the previous statement through D;
    "Current" covers posts after the newest statement.
    """
    dated = sorted(
        (datetime.strptime(name.strip(), "%B %d, %Y").date(), name.strip())
        for name in options
        if name.strip() != CURRENT
    )
    if CURRENT not in (name.strip() for name in options) or not dated:
        raise TriangleError("Triangle statement periods changed; inspect the page")
    chosen = []
    previous = None
    for end, name in [*dated, (None, CURRENT)]:
        if (end is None or end >= since) and (
            previous is None or previous <= until + POSTING_SLACK
        ):
            chosen.append(name)
        previous = end
    if since < dated[0][0] - timedelta(days=31):
        logger.warning(
            "Triangle lists statements back to %s only; earlier rows may be missing",
            dated[0][0].isoformat(),
        )
    return chosen


def period_options(current: str) -> list[str]:
    lines = current.splitlines()
    for index, line in enumerate(lines):
        if f'combobox "{PERIOD_BOX}"' in line:
            indent = len(line) - len(line.lstrip())
            names = []
            for child in lines[index + 1 :]:
                if len(child) - len(child.lstrip()) <= indent:
                    break
                match = re.match(r'^\s*- option "([^"]*)"', child)
                if match:
                    names.append(match.group(1))
            return names
    raise TriangleError("Triangle page changed: statement periods unavailable")


def selected_period(current: str) -> str | None:
    match = re.search(rf'combobox "{PERIOD_BOX}"[^\n]*: "([^"]*)"', current)
    return match.group(1).strip() if match else None


async def export_activity(
    session, page, since: date, until: date, workdir: Path
) -> list[Path]:
    await session.call("navigate", {"action": "url", "page": page, "url": DETAILS_URL})
    current = await wait_for(
        session,
        page,
        lambda c: control_named(c, "Transactions", ("tab",)) is not None,
        "details page",
    )
    later = control_named(current, "Not Now", ("button",))
    if later:
        await click(session, page, later)
        current = await snapshot(session, page)
        check_page(current)
    await click(session, page, required(current, "Transactions", ("tab",)))
    current = await wait_for(
        session,
        page,
        lambda c: PERIOD_BOX in c and len(period_options(c)) > 1,
        "statement periods",
    )
    exports = []
    for index, period in enumerate(
        periods_to_fetch(period_options(current), since, until)
    ):
        if selected_period(current) != period:
            await act(
                session,
                page,
                "select",
                ref=required(current, PERIOD_BOX, ("combobox",)),
                value=period,
            )
            current = await wait_for(
                session,
                page,
                lambda c, period=period: selected_period(c) == period,
                f"statement period {period}",
            )
        await act(
            session,
            page,
            "select",
            ref=required(current, "DOWNLOAD TYPE:", ("combobox",)),
            value="CSV",
        )
        current = await wait_for(
            session,
            page,
            lambda c: find_enabled_download(c) is not None,
            "download button",
        )
        downloaded = download_path(
            await session.call(
                "download",
                {"page": page, "ref": find_enabled_download(current)},
                timeout=180,
            )
        )
        if downloaded.suffix.lower() != ".csv":
            raise TriangleError("Triangle exported a non-CSV artifact")
        exports.append(move_download(downloaded, workdir, f"triangle-{index}.csv"))
    return exports


def find_enabled_download(current: str) -> str | None:
    for line in current.splitlines():
        if re.match(r'^\s*- button "DOWNLOAD *"', line) and "[disabled]" not in line:
            return re.search(r"\[ref=(e\d+)\]", line).group(1)
    return None


async def run_download(
    since: date,
    until: date,
    user: str,
    password: str,
    *,
    session_factory=FastMCPBrowserOSSession,
) -> list[Path]:
    if until < since:
        raise ValueError("Invalid Triangle range")
    workdir = Path(tempfile.mkdtemp(prefix="triangle-export-"))
    try:
        async with session_factory(browseros_mcp_url()) as session:
            page = page_from_response(
                await session.call("tabs", {"action": "new", "url": LOGIN_URL})
            )
            try:
                await authenticate(session, page, user, password)
                return await export_activity(session, page, since, until, workdir)
            finally:
                try:
                    current = await snapshot(session, page)
                    require_origin(current)
                    button = find_control(current, ("LOGOUT",), ("button",))
                    if button:
                        await click(session, page, button[1])
                except Exception:
                    logger.warning("Triangle sign-out could not be confirmed")
                finally:
                    try:
                        await session.call("tabs", {"action": "close", "page": page})
                    except Exception:
                        logger.warning("Triangle task tab could not be closed")
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
