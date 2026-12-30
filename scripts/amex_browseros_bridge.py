"""Local MCP bridge for unattended Amex activity downloads through BrowserOS neo."""

import asyncio
import os
import re
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastmcp import FastMCP

from secrets_bao import load_bao_secrets
from scripts.browser_common import move_download, validate_download
from scripts import browseros_common as common
from scripts.browseros_common import (
    BrowserOSSession,
    BrowserOSSessionFactory,
    FastMCPBrowserOSSession,
    browseros_mcp_url,
    click,
    download_path,
    page_from_response,
    snapshot,
)
from scripts.download_amex_transactions import (
    ACTION_TIMEOUT_SECONDS,
    wait_for_amex_sms_code,
)

load_dotenv()

LOGIN_URL = "https://www.americanexpress.com/en-ca/account/login/"
AUTHENTICATED_URL = "https://global.americanexpress.com/dashboard"
AMEX_HOST_SUFFIX = "americanexpress.com"
MFA_TIMEOUT_SECONDS = 2 * 60

mcp = FastMCP("Amex BrowserOS Bridge")


def credentials() -> tuple[str, str]:
    load_bao_secrets(("AMEX_USER", "AMEX_PASSWORD"))
    user = os.environ.get("AMEX_USER")
    password = os.environ.get("AMEX_PASSWORD")
    if not user or not password:
        raise RuntimeError("AMEX_USER and AMEX_PASSWORD are missing from OpenBao")
    return user, password


def ref_for(snapshot: str, role: str, name: str) -> str:
    pattern = rf'- {re.escape(role)} "{re.escape(name)}"[^\n]*\[ref=(e\d+)\]'
    match = re.search(pattern, snapshot)
    if match is None:
        raise RuntimeError(f"Amex page changed: {role} {name!r} is unavailable")
    return match.group(1)


def ref_for_roles(snapshot: str, name: str, roles: tuple[str, ...]) -> str:
    for role in roles:
        try:
            return ref_for(snapshot, role, name)
        except RuntimeError:
            continue
    raise RuntimeError(f"Amex page changed: {name!r} is unavailable")


def ref_for_names(snapshot: str, role: str, names: tuple[str, ...]) -> str:
    for name in names:
        try:
            return ref_for(snapshot, role, name)
        except RuntimeError:
            continue
    raise RuntimeError("Amex page changed: statement activity link is unavailable")


def first_ref_for_role(snapshot: str, role: str) -> str:
    match = re.search(rf"- {re.escape(role)} [^\n]*\[ref=(e\d+)\]", snapshot)
    if match is None:
        raise RuntimeError(f"Amex page changed: no {role} is available")
    return match.group(1)


def amex_url(snapshot: str) -> str:
    match = re.match(
        r"^\[UNTRUSTED_PAGE_CONTENT\b[^\]]*\borigin=(https://[^\s\]]+)",
        snapshot,
    )
    if match is None:
        raise RuntimeError("BrowserOS did not return the active page URL")
    return match.group(1)


def require_amex_url(snapshot: str) -> str:
    url = amex_url(snapshot)
    hostname = urlparse(url).hostname
    if hostname is None or not (
        hostname == AMEX_HOST_SUFFIX or hostname.endswith(f".{AMEX_HOST_SUFFIX}")
    ):
        raise RuntimeError("Refusing to fill credentials outside americanexpress.com")
    return url


def is_activity_page(snapshot: str) -> bool:
    return urlparse(amex_url(snapshot)).path.rstrip("/") == "/activity"


async def wait_for_snapshot(
    session: BrowserOSSession, page: int, expected_text: str, timeout: int
) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        if expected_text in current:
            return current
        await asyncio.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for Amex {expected_text!r}")


async def fill_login(
    session: BrowserOSSession, page: int, login_snapshot: str, user: str, password: str
) -> None:
    require_amex_url(login_snapshot)
    await session.call(
        "act",
        {
            "page": page,
            "kind": "fill",
            "fields": [
                {"ref": ref_for(login_snapshot, "textbox", "User ID"), "value": user},
                {
                    "ref": ref_for(login_snapshot, "textbox", "Password"),
                    "value": password,
                },
            ],
        },
    )
    await click_login(session, page, login_snapshot)


async def click_login(
    session: BrowserOSSession, page: int, login_snapshot: str
) -> None:
    """Click Log In, working around a transient overlay covering the button."""
    try:
        await click(session, page, ref_for(login_snapshot, "button", "Log In"))
        return
    except RuntimeError as exc:
        if "covered" not in str(exc):
            raise
    await dismiss_login_overlay(session, page)
    current = await snapshot(session, page)
    try:
        await click(session, page, ref_for(current, "button", "Log In"))
    except RuntimeError as exc:
        if "covered" not in str(exc):
            raise
        await click_login_in_page(session, page)


async def dismiss_login_overlay(session: BrowserOSSession, page: int) -> None:
    """Dismiss a transient overlay (banner, chat bubble) with Escape."""
    await session.call(
        "evaluate_in_page",
        {
            "page": page,
            "func": (
                "() => { document.dispatchEvent(new KeyboardEvent("
                "'keydown', {key: 'Escape', keyCode: 27, bubbles: true})); }"
            ),
        },
    )


async def click_login_in_page(session: BrowserOSSession, page: int) -> None:
    """Click the Log In button in-page when an overlay keeps covering it."""
    await session.call(
        "evaluate_in_page",
        {
            "page": page,
            "func": (
                "() => { const button = [...document.querySelectorAll("
                "'button')].find(element => "
                "element.textContent.trim() === 'Log In'); "
                "if (!button) throw new Error('Log In button missing'); "
                "button.click(); }"
            ),
        },
    )


require_no_interactive_challenge = partial(
    common.require_no_interactive_challenge,
    bank="Amex",
    markers=("captcha", "security verification", "verify your identity"),
    error=RuntimeError,
    allow=(
        "security verification: trust device",
        "security verification: one-time verification code",
        "captcha",
        "recaptcha",
    ),
)


async def complete_trust_device(
    session: BrowserOSSession, page: int, current: str
) -> bool:
    if "security verification: trust device" not in current.lower():
        return False
    await click(session, page, ref_for(current, "button", "Continue"))
    return True


async def complete_sms_mfa(session: BrowserOSSession, page: int, delivery: str) -> None:
    delivery_lower = delivery.lower()
    has_textbox = "textbox" in delivery_lower
    looks_like_code_entry = has_textbox and "radio" not in delivery_lower
    if looks_like_code_entry:
        requested_at = datetime.now(timezone.utc).replace(tzinfo=None)
        code = await asyncio.to_thread(wait_for_amex_sms_code, requested_at)
        await submit_sms_code(session, page, code)
        return
    await click(session, page, first_ref_for_role(delivery, "radio"))
    requested_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await click(session, page, ref_for(delivery, "button", "Continue"))
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    code_page = None
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        if "textbox" in current.lower():
            code_page = current
            break
        await asyncio.sleep(0.5)
    if code_page is None:
        raise RuntimeError("Timed out waiting for Amex verification code entry")
    code = await asyncio.to_thread(wait_for_amex_sms_code, requested_at)
    await submit_sms_code(session, page, code)


async def submit_sms_code(session: BrowserOSSession, page: int, code: str) -> None:
    """Fill and submit the code from a fresh snapshot.

    The verification page can re-render while we wait for the SMS, so refs
    captured before the wait go stale. Refresh the snapshot each attempt.
    """
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    last_error: RuntimeError | None = None
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        try:
            textbox = first_ref_for_role(current, "textbox")
            button = ref_for(current, "button", "Continue")
        except RuntimeError as exc:
            last_error = exc
            await asyncio.sleep(0.5)
            continue
        try:
            await session.call(
                "act",
                {
                    "page": page,
                    "kind": "fill",
                    "fields": [{"ref": textbox, "value": code}],
                },
            )
            await click(session, page, button)
            return
        except RuntimeError as exc:
            if "Unknown ref" not in str(exc):
                raise
            last_error = exc
            await asyncio.sleep(0.5)
    raise RuntimeError("Timed out submitting Amex verification code") from last_error


async def _snapshot_with_takeover_retry(session, page):
    """Snapshot, waiting while the user is interacting with the page."""
    while True:
        try:
            return await snapshot(session, page)
        except RuntimeError as exc:
            if "took over" in str(exc).lower():
                print(
                    "AMEX_USER_TAKEOVER: finish solving CAPTCHA and click Log In; waiting...",
                    flush=True,
                )
                await asyncio.sleep(2)
                continue
            raise


async def authenticate(
    session: BrowserOSSession,
    page: int,
    user: str,
    password: str,
    login_snapshot: str | None = None,
) -> None:
    if login_snapshot is None:
        login_snapshot = await wait_for_snapshot(
            session, page, 'textbox "User ID"', ACTION_TIMEOUT_SECONDS
        )
    await fill_login(session, page, login_snapshot, user, password)
    captcha_announced = False
    deadline = time.monotonic() + MFA_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        current = await _snapshot_with_takeover_retry(session, page)
        if await complete_trust_device(session, page, current):
            continue
        if "captcha" in current.lower() or "recaptcha" in current.lower():
            if not captcha_announced:
                print(
                    "AMEX_CAPTCHA_REQUIRED: solve the reCAPTCHA in BrowserOS and click Log In",
                    flush=True,
                )
                captcha_announced = True
        require_no_interactive_challenge(current)
        require_amex_url(current)
        if is_authenticated_page(current):
            return
        if (
            "Select how you'd like to receive your code" in current
            or "security verification: one-time verification code" in current.lower()
            or "one-time verification code" in current.lower()
        ):
            await complete_sms_mfa(session, page, current)
            break
        await asyncio.sleep(0.5)
    else:
        raise RuntimeError("Timed out waiting for Amex authentication")

    deadline = time.monotonic() + MFA_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        authenticated = await _snapshot_with_takeover_retry(session, page)
        if await complete_trust_device(session, page, authenticated):
            continue
        require_no_interactive_challenge(authenticated)
        require_amex_url(authenticated)
        if is_authenticated_page(authenticated):
            return
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex authentication after SMS MFA")


def is_authenticated_page(current: str) -> bool:
    return urlparse(amex_url(current)).hostname == "global.americanexpress.com"


def is_dashboard_ready(current: str) -> bool:
    if not is_authenticated_page(current):
        return False
    try:
        ref_for_roles(current, "Statement", ("link", "button"))
    except RuntimeError:
        return False
    return True


async def authenticate_if_needed(
    session: BrowserOSSession, page: int, user: str, password: str
) -> None:
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        try:
            require_amex_url(current)
        except RuntimeError as exc:
            if str(exc) != "BrowserOS did not return the active page URL":
                raise
            await asyncio.sleep(0.5)
            continue
        if is_dashboard_ready(current):
            return
        if 'textbox "User ID"' in current:
            await authenticate(session, page, user, password, current)
            return
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex dashboard or login page")


ACTIVITY_WELCOME_MARKER = "welcome to the new statement activity"


async def dismiss_activity_welcome(
    session: BrowserOSSession, page: int, current: str
) -> str:
    """Dismiss the optional "Welcome to the New Statement Activity" dialog."""
    if ACTIVITY_WELCOME_MARKER not in current.lower():
        return current
    try:
        ref = ref_for_roles(current, "Explore On My Own", ("button", "link"))
    except RuntimeError:
        ref = ref_for_roles(current, "Close", ("button", "link"))
    await click(session, page, ref)
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        if ACTIVITY_WELCOME_MARKER not in current.lower():
            return current
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex activity welcome dialog to close")


async def navigate_to_activity(session: BrowserOSSession, page: int) -> str:
    statements = await navigate_to_statements(session, page)
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            activity_ref = ref_for_names(
                statements,
                "link",
                ("Go to Statement Activity", "View Statement Activity"),
            )
            break
        except RuntimeError:
            await asyncio.sleep(0.5)
            statements = await snapshot(session, page)
    else:
        raise RuntimeError("Timed out waiting for Amex statement activity link")
    await click(session, page, activity_ref)
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        activity = await snapshot(session, page)
        if is_activity_page(activity):
            return await dismiss_activity_welcome(session, page, activity)
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex statement activity page")


async def navigate_to_statements(session: BrowserOSSession, page: int) -> str:
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        require_amex_url(current)
        if urlparse(amex_url(current)).path.rstrip("/") == "/activity/statements":
            return current
        try:
            statement_ref = ref_for_roles(current, "Statement", ("link", "button"))
            break
        except RuntimeError:
            await asyncio.sleep(0.5)
    else:
        raise RuntimeError("Timed out waiting for Amex Statement control")
    await click(session, page, statement_ref)
    statements = await wait_for_snapshot(
        session, page, "Export Statement Data", ACTION_TIMEOUT_SECONDS
    )
    await click(session, page, ref_for(statements, "link", "Export Statement Data"))
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        statement_page = await snapshot(session, page)
        if (
            urlparse(amex_url(statement_page)).path.rstrip("/")
            == "/activity/statements"
        ):
            return statement_page
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex statements page")


async def export_latest_csv(
    session: BrowserOSSession, page: int, activity_snapshot: str
) -> Path:
    return await export_csv(session, page, activity_snapshot)


def statement_ref(snapshot: str, month: str) -> str:
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    match = re.search(
        rf'- button "Download \d{{1,2}} {re.escape(label)} Statement"[^\n]*\[ref=(e\d+)\]',
        snapshot,
    )
    if match is None:
        raise RuntimeError(f"Amex did not offer a statement for {label}")
    return match.group(1)


def statement_archive_ref(snapshot: str) -> str | None:
    """
    Return the ref of the collapsed statement-archive toggle, if present.

    Amex lists only the most recent statements under "Recent Statements";
    anything older sits behind a collapsed "Previous Statements" section, so a
    requested month outside that window is unreachable until it is expanded.
    """
    match = re.search(
        r'- button "Previous Statements" \[collapsed\][^\n]*\[ref=(e\d+)\]',
        snapshot,
    )
    return match.group(1) if match else None


async def statement_snapshot_for_month(
    session: BrowserOSSession, page: int, month: str
) -> tuple[str, str]:
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    archive_clicked = False
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        try:
            return current, statement_ref(current, month)
        except RuntimeError:
            pass
        # Only expand once, and only when the toggle is actually collapsed.
        if not archive_clicked:
            ref = statement_archive_ref(current)
            if ref is not None:
                await click(session, page, ref)
                archive_clicked = True
        await asyncio.sleep(0.5)
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    raise RuntimeError(f"Timed out waiting for Amex statement for {label}")


def csv_radio_ref(snapshot: str) -> str | None:
    """Return the ref of the export dialog's CSV control, if that dialog is open."""
    match = re.search(r'- radio "CSV"[^\n]*\[ref=(e\d+)\]', snapshot)
    return match.group(1) if match else None


async def wait_for_export_dialog_to_close(session: BrowserOSSession, page: int) -> None:
    """
    Wait for the export dialog to finish closing.

    BrowserOS's `download` clicks the dialog's Download link and returns as soon
    as the file is saved, but the dialog can still be on screen for a moment
    afterwards. It is a full-viewport overlay, so the next statement's download
    button is unclickable while it is up:

        act failed: Element e70 (button "Download 28 May 2026 Statement") is
        covered by <div.pad-1-tb-md-up> at its click point

    Poll fresh snapshots until the dialog's CSV control is gone.
    """
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if csv_radio_ref(await snapshot(session, page)) is None:
            return
        await asyncio.sleep(0.5)
    raise RuntimeError("Timed out waiting for Amex export dialog to close")


async def export_csv(
    session: BrowserOSSession,
    page: int,
    source_snapshot: str,
    *,
    ref: str | None = None,
) -> Path:
    if ref is None:
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                ref = ref_for_roles(source_snapshot, "Download", ("button", "link"))
                break
            except RuntimeError:
                await asyncio.sleep(0.5)
                source_snapshot = await snapshot(session, page)
                source_snapshot = await dismiss_activity_welcome(
                    session, page, source_snapshot
                )
        else:
            raise RuntimeError("Timed out waiting for Amex Download control")
    await click(
        session,
        page,
        ref,
    )
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        dialog = await snapshot(session, page)
        csv_ref = csv_radio_ref(dialog)
        if csv_ref is not None:
            break
        await asyncio.sleep(0.5)
    else:
        raise RuntimeError("Timed out waiting for Amex CSV radio control")
    await session.call("act", {"page": page, "kind": "check", "ref": csv_ref})
    dialog = await snapshot(session, page)
    downloaded = download_path(
        await session.call(
            "download", {"page": page, "ref": ref_for(dialog, "link", "Download")}
        )
    )
    await wait_for_export_dialog_to_close(session, page)
    return downloaded


async def export_statement_csv(
    session: BrowserOSSession, page: int, month: str
) -> Path:
    """
    Export one historic statement month.

    The export dialog is a full-viewport overlay and can outlive the download
    that closes it, so the click on the next month's button is occasionally
    rejected while the overlay is still fading out:

        act failed: Element e64 (button "Download 28 August 2026 Statement") is
        covered by <button.flex> at its click point

    Re-derive the button from a fresh snapshot and retry while that happens.
    """
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    while True:
        statements, download_ref = await statement_snapshot_for_month(
            session, page, month
        )
        try:
            return await export_csv(session, page, statements, ref=download_ref)
        except RuntimeError as exc:
            if time.monotonic() >= deadline:
                raise
            # Only the statement button is worth retrying. If the dialog's own
            # Download link reports `covered by`, the export already started and
            # re-clicking the button could open a second dialog.
            if f"Element {download_ref} " not in str(exc):
                raise
            await asyncio.sleep(0.5)


async def run_download(
    output_dir: str,
    statement_months: list[str] | None = None,
    *,
    session_factory: BrowserOSSessionFactory = FastMCPBrowserOSSession,
) -> dict[str, Any]:
    user, password = credentials()
    endpoint = browseros_mcp_url()
    async with session_factory(endpoint) as session:
        page = page_from_response(
            await session.call("tabs", {"action": "new", "url": AUTHENTICATED_URL})
        )
        await authenticate_if_needed(session, page, user, password)
        requested = statement_months or ["latest"]
        downloads: list[tuple[str, Path]] = []
        statements_ready = False
        activity: str | None = None
        for item in requested:
            if item == "latest":
                if activity is None:
                    activity = await navigate_to_activity(session, page)
                downloads.append(
                    (
                        "amex-latest.csv",
                        await export_latest_csv(session, page, activity),
                    )
                )
                continue
            if not statements_ready:
                await navigate_to_statements(session, page)
                statements_ready = True
            downloads.append(
                (f"amex-{item}.csv", await export_statement_csv(session, page, item))
            )
    destination_dir = Path(output_dir).expanduser().resolve()
    destinations = [destination_dir / name for name, _ in downloads]
    collisions = [str(path) for path in destinations if path.exists()]
    if collisions:
        raise FileExistsError(f"Refusing to overwrite existing file: {collisions[0]}")
    for _, downloaded in downloads:
        validate_download(downloaded)
    saved: list[Path] = []
    try:
        for name, downloaded in downloads:
            saved.append(
                move_download(downloaded, destination_dir, name, delete_source=False)
            )
    except Exception:
        for path in saved:
            path.unlink(missing_ok=True)
        raise
    for _, downloaded in downloads:
        downloaded.unlink()
    return {"status": "downloaded", "paths": [str(path) for path in saved]}


@mcp.tool
async def download_amex_activity(
    output_dir: str, statement_months: list[str] | None = None
) -> dict[str, Any]:
    """Download latest and selected Amex statement CSVs through BrowserOS neo."""
    return await run_download(output_dir, statement_months)


if __name__ == "__main__":
    mcp.run()
