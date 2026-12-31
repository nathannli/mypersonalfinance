"""Local MCP bridge for unattended Wealthsimple activity scrapes through BrowserOS neo."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import struct
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from scripts import browseros_common as common
from scripts.browser_common import move_download
from scripts.browseros_common import (
    BrowserOSSession,
    BrowserOSSessionFactory,
    FastMCPBrowserOSSession,
    browseros_mcp_url,
    button_ref,
    click,
    control_named,
    controls,
    download_path,
    find_control,
    page_from_response,
    page_url,
    refs_for_role,
    response_text,
    snapshot,
    task_tab,
    wait_for,
)
from services.registered_contributions import PLANS, DisplayedTotal

BASE_URL = "https://my.wealthsimple.com"
WEALTHSIMPLE_HOST = "wealthsimple.com"
LOGIN_TIMEOUT_SECONDS = 5 * 60
ACTION_TIMEOUT_SECONDS = 30
DOWNLOAD_TIMEOUT_SECONDS = 180
TOTP_STEP_SECONDS = 30
TOTP_MIN_REMAINING_SECONDS = 3
MAX_TOTP_ATTEMPTS = 2
MAX_LOAD_MORE_CLICKS = 200
EVALUATE_MAX_CHARS = 150_000
LOGIN_REJECTED_AFTER_SECONDS = 20
MAX_ACTIVITY_NAVIGATIONS = 2
NAVIGATION_SETTLE_SECONDS = 3
CHALLENGE_MARKERS = (
    "captcha",
    "text message",
    "sms",
    "approve this login",
    "check your phone",
    "check your email",
)

# Read-only: returns the visible text of the activity list and nothing else.
# Rows are buttons whose last leaf is an amount; each row belongs to the
# nearest preceding date heading.
DISMISS_OVERLAY_SCRIPT = """
document.dispatchEvent(new KeyboardEvent(
  'keydown', {key: 'Escape', keyCode: 27, bubbles: true}));
return 'ok';
"""

CLICK_LOGIN_SCRIPT = """
const button = [...document.querySelectorAll('button')].find(
  (element) => element.textContent.trim() === 'Log in');
if (!button) throw new Error('Log in button missing');
button.click();
return 'ok';
"""

ROWS_SCRIPT = r"""
return (() => {
  const main = document.querySelector('main');
  if (!main) return JSON.stringify({rows: [], loadMore: false});
  const isDate = (s) => /^[A-Z][a-z]+ \d{1,2}, \d{4}$/.test(s) || s === 'Today' || s === 'Yesterday';
  const nodes = main.querySelectorAll('h1,h2,h3,h4,[role="heading"],button');
  const rows = [];
  let heading = null;
  let loadMore = false;
  for (const node of nodes) {
    const text = node.textContent.trim();
    if (node.tagName !== 'BUTTON') {
      heading = text;
      continue;
    }
    if (text === 'Load more') { loadMore = true; continue; }
    const leaves = [...node.querySelectorAll('*')]
      .filter((e) => e.children.length === 0 && e.textContent.trim())
      .map((e) => e.textContent.trim());
    if (!leaves.some((l) => /\$[\d,]+\.\d{2}\s+[A-Z]{3}$/.test(l))) continue;
    rows.push({heading: heading, date: isDate(heading || '') ? heading : null, spans: leaves});
  }
  return JSON.stringify({rows: rows, loadMore: loadMore});
})()
"""


logger = logging.getLogger("wealthsimple_browseros_bridge")


class InteractiveChallengeError(RuntimeError):
    pass


def totp_code(secret: str, at: float | None = None) -> str:
    key = re.sub(r"[\s-]", "", secret).upper()
    key = base64.b32decode(key + "=" * (-len(key) % 8))
    counter = int((time.time() if at is None else at) // TOTP_STEP_SECONDS)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def require_wealthsimple_url(current: str) -> str:
    url = page_url(current)
    hostname = urlparse(url).hostname
    if hostname is None or not (
        hostname == WEALTHSIMPLE_HOST or hostname.endswith(f".{WEALTHSIMPLE_HOST}")
    ):
        raise RuntimeError("Refusing to fill credentials outside wealthsimple.com")
    return url


def account_url(link: str) -> str:
    if not link:
        raise RuntimeError("Wealthsimple account link is missing from OpenBao")
    return f"{BASE_URL}/{link.lstrip('/')}"


def account_ids(url: str) -> list[str]:
    return parse_qs(urlparse(url).query).get("account_ids", [])


def is_activity_page(current: str, target: str) -> bool:
    url = page_url(current)
    return urlparse(url).path.rstrip("/") == "/app/activity" and account_ids(
        url
    ) == account_ids(target)


def is_logged_in_elsewhere(current: str) -> bool:
    path = urlparse(page_url(current)).path
    return path.startswith("/app/") and not path.startswith("/app/login")


require_no_interactive_challenge = partial(
    common.require_no_interactive_challenge,
    bank="Wealthsimple",
    markers=CHALLENGE_MARKERS,
    error=InteractiveChallengeError,
)


async def fill(session: BrowserOSSession, page: int, fields: list[tuple[str, str]]):
    await session.call(
        "act",
        {
            "page": page,
            "kind": "fill",
            "fields": [{"ref": ref, "value": value} for ref, value in fields],
        },
    )


async def submit_totp(
    session: BrowserOSSession, page: int, current: str, secret: str
) -> int:
    remaining = TOTP_STEP_SECONDS - time.time() % TOTP_STEP_SECONDS
    if remaining < TOTP_MIN_REMAINING_SECONDS:
        await asyncio.sleep(remaining + 0.5)
    step = int(time.time() // TOTP_STEP_SECONDS)
    textboxes = refs_for_role(current, "textbox")
    if len(textboxes) != 1:
        raise RuntimeError("Wealthsimple page changed: TOTP code field is unavailable")
    await fill(session, page, [(textboxes[0], totp_code(secret))])
    await asyncio.sleep(1)
    after = await snapshot(session, page)
    if (ref := button_ref(after, "Submit")) is not None:
        await click(session, page, ref)
    return step


async def authenticate(
    session: BrowserOSSession,
    page: int,
    target: str,
    email: str,
    password: str,
    totp_secret: str,
    *,
    timeout: float = LOGIN_TIMEOUT_SECONDS,
    poll_seconds: float = 1.0,
) -> None:
    deadline = time.monotonic() + timeout
    credentials_sent_at: float | None = None
    totp_steps: list[int] = []
    navigations = 0
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        try:
            require_wealthsimple_url(current)
        except RuntimeError as exc:
            if str(exc) != "BrowserOS did not return the active page URL":
                raise
            await asyncio.sleep(poll_seconds)
            continue
        if is_activity_page(current, target):
            return
        if is_logged_in_elsewhere(current):
            if navigations >= MAX_ACTIVITY_NAVIGATIONS:
                raise RuntimeError(
                    "Wealthsimple did not open the account activity page"
                )
            await session.call("navigate", {"page": page, "url": target})
            navigations += 1
            await asyncio.sleep(NAVIGATION_SETTLE_SECONDS)
            continue
        if "Check your authenticator" in current:
            step = int(time.time() // TOTP_STEP_SECONDS)
            if not totp_steps or step != totp_steps[-1]:
                if len(totp_steps) >= MAX_TOTP_ATTEMPTS:
                    raise RuntimeError("Wealthsimple rejected the TOTP code twice")
                totp_steps.append(
                    await submit_totp(session, page, current, totp_secret)
                )
                continue
        elif (ref := button_ref(current, "Try another way")) is not None:
            await click(session, page, ref)
            continue
        elif credentials_sent_at is None and (ref := button_ref(current, "Log in")):
            textboxes = refs_for_role(current, "textbox")
            if len(textboxes) < 2:
                raise RuntimeError(
                    "Wealthsimple page changed: login fields are unavailable"
                )
            require_wealthsimple_url(current)
            await fill(session, page, [(textboxes[0], email), (textboxes[1], password)])
            await click_login(session, page, ref)
            credentials_sent_at = time.monotonic()
            continue
        elif (
            credentials_sent_at is not None
            and button_ref(current, "Log in")
            and time.monotonic() - credentials_sent_at > LOGIN_REJECTED_AFTER_SECONDS
        ):
            raise RuntimeError("Wealthsimple rejected the login credentials")
        require_no_interactive_challenge(current)
        await asyncio.sleep(poll_seconds)
    raise InteractiveChallengeError(
        "Wealthsimple requires an interactive security challenge"
    )


async def click_login(session: BrowserOSSession, page: int, ref: str) -> None:
    """Click Log in, working around a transient overlay covering the button."""
    try:
        await click(session, page, ref)
        return
    except RuntimeError as exc:
        if "covered" not in str(exc):
            raise
    await session.call(
        "evaluate_in_page", {"page": page, "code": DISMISS_OVERLAY_SCRIPT}
    )
    current = await snapshot(session, page)
    new_ref = button_ref(current, "Log in")
    try:
        if new_ref is None:
            raise RuntimeError("covered: Log in button missing")
        await click(session, page, new_ref)
    except RuntimeError as exc:
        if "covered" not in str(exc):
            raise
        await session.call(
            "evaluate_in_page", {"page": page, "code": CLICK_LOGIN_SCRIPT}
        )


async def read_rows(session: BrowserOSSession, page: int) -> dict[str, Any]:
    raw = await session.call(
        "evaluate_in_page",
        {"page": page, "code": ROWS_SCRIPT, "maxChars": EVALUATE_MAX_CHARS},
    )
    if raw is None:
        raise RuntimeError("BrowserOS returned unreadable Wealthsimple activity")
    text = response_text(raw)
    lines = text.splitlines()
    if lines and lines[0].startswith("[UNTRUSTED_PAGE_CONTENT"):
        if len(lines) < 2 or not lines[-1].startswith("[END"):
            raise RuntimeError("BrowserOS returned unreadable Wealthsimple activity")
        payload_text = "\n".join(lines[1:-1])
    else:
        payload_text = text
    try:
        parsed = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "BrowserOS returned unreadable Wealthsimple activity"
        ) from exc
    if (
        not isinstance(parsed, dict)
        or not isinstance(parsed.get("rows"), list)
        or not isinstance(parsed.get("loadMore"), bool)
    ):
        raise RuntimeError("BrowserOS returned unreadable Wealthsimple activity")
    return parsed


def parse_heading_date(heading: str) -> date:
    if heading == "Today":
        return date.today()
    if heading == "Yesterday":
        return date.today() - timedelta(days=1)
    return datetime.strptime(heading, "%B %d, %Y").date()


def oldest_date(rows: list[dict[str, Any]]) -> date | None:
    dates = [parse_heading_date(row["date"]) for row in rows if row["date"]]
    return min(dates) if dates else None


async def load_until(
    session: BrowserOSSession,
    page: int,
    since: date,
    *,
    max_clicks: int = MAX_LOAD_MORE_CLICKS,
    timeout: float = ACTION_TIMEOUT_SECONDS,
    poll_seconds: float = 0.5,
) -> list[dict[str, Any]]:
    clicks = 0
    deadline = time.monotonic() + timeout
    while True:
        state = await read_rows(session, page)
        if state["rows"] or state["loadMore"]:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for Wealthsimple activity to load")
        await asyncio.sleep(poll_seconds)
    while True:
        rows = state["rows"]
        oldest = oldest_date(rows)
        if not state["loadMore"] or (oldest is not None and oldest < since):
            return rows
        if clicks >= max_clicks:
            raise RuntimeError(
                f"Reached {max_clicks} Load more clicks before {since.isoformat()}"
            )
        ref = button_ref(await snapshot(session, page), "Load more")
        if ref is None:
            raise RuntimeError("Wealthsimple page changed: Load more is unavailable")
        await click(session, page, ref)
        clicks += 1
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_seconds)
            grown = await read_rows(session, page)
            if len(grown["rows"]) > len(rows) or not grown["loadMore"]:
                break
        else:
            raise RuntimeError("Timed out waiting for more Wealthsimple activity")
        state = grown


def transactions(rows: list[dict[str, Any]], since: date) -> list[dict[str, str]]:
    result = []
    for row in rows:
        if row["date"] is None:
            continue
        row_date = parse_heading_date(row["date"])
        if row_date < since:
            continue
        spans = row["spans"]
        if len(spans) < 3 or not spans[0] or not spans[1]:
            raise RuntimeError("Wealthsimple page changed: activity row is incomplete")
        # Rows end with the running balance, so take the first currency leaf.
        amount = next(
            (
                span
                for span in spans[2:]
                if re.search(r"\$[\d,]+\.\d{2}\s+[A-Z]{3}$", span)
            ),
            spans[-1],
        )
        if not amount.endswith(" CAD"):
            raise RuntimeError("Wealthsimple activity has a non-CAD row")
        result.append(
            {
                "description": spans[0],
                "type": spans[1],
                "amount": amount,
                "date": row_date.isoformat(),
            }
        )
    return result


async def run_scrape(
    link: str,
    since: date,
    email: str,
    password: str,
    totp_secret: str,
    *,
    session_factory: BrowserOSSessionFactory = FastMCPBrowserOSSession,
) -> list[dict[str, str]]:
    target = account_url(link)
    async with session_factory(browseros_mcp_url()) as session:
        page = page_from_response(
            await session.call("tabs", {"action": "new", "url": target})
        )
        try:
            await authenticate(session, page, target, email, password, totp_secret)
            rows = await load_until(session, page, since)
        finally:
            try:
                await session.call("tabs", {"action": "close", "page": page})
            except RuntimeError:
                pass
    return transactions(rows, since)


def tile_date(text: str) -> date:
    """`Jan. 1, 2026`, `May 1, 2026` or `Sept. 1, 2026`."""
    month, rest = text.split(maxsplit=1)
    return datetime.strptime(f"{month[:3]} {rest}", "%b %d, %Y").date()


def displayed_total(current: str, plan: str) -> DisplayedTotal:
    pattern = rf"{plan} contributions \$([\d,]+\.\d\d) CAD (.+?) – (.+)"
    for _, name, _ in controls(current, ("button",)):
        if match := re.fullmatch(pattern, name.strip()):
            amount, start, end = match.groups()
            return DisplayedTotal(
                Decimal(amount.replace(",", "")), tile_date(start), tile_date(end)
            )
    raise RuntimeError(f"Wealthsimple shows no {plan} contributions total")


def plan_link_ref(current: str, plan: str) -> str | None:
    for _, name, ref in controls(current, ("link",)):
        if name == plan:
            return ref
    return None


async def wait_until(
    session: BrowserOSSession,
    page: int,
    predicate: Callable[[str], object],
    description: str,
) -> str:
    return await wait_for(
        session,
        page,
        lambda current: bool(predicate(current)),
        description,
        bank="Wealthsimple",
        timeout=ACTION_TIMEOUT_SECONDS,
    )


async def read_displayed_total(
    session: BrowserOSSession, page: int, plan: str
) -> DisplayedTotal:
    """Any one account works: the total covers every account of the plan."""
    await session.call("navigate", {"page": page, "url": account_url("app/home")})

    def collapsed(current: str) -> str | None:
        for _, name, ref in controls(current, ("button",)):
            if name.startswith(f"{plan} "):
                return ref
        return None

    current = await wait_until(
        session,
        page,
        lambda c: plan_link_ref(c, plan) or collapsed(c),
        f"{plan} account on the home page",
    )
    if plan_link_ref(current, plan) is None:
        await click(session, page, collapsed(current))
        current = await wait_until(
            session, page, lambda c: plan_link_ref(c, plan), f"{plan} account link"
        )
    await click(session, page, plan_link_ref(current, plan))

    def on_plan_page(c: str) -> bool:
        try:
            url = page_url(c)
        except RuntimeError:
            return False
        return (
            f"/app/account-details/{plan.lower()}-" in url
            and button_ref(c, "View account details") is not None
        )

    current = await wait_until(session, page, on_plan_page, f"{plan} account page")
    await click(session, page, button_ref(current, "View account details"))
    current = await wait_until(
        session,
        page,
        lambda c: find_control(c, (f"{plan} contributions $",), ("button",)),
        f"{plan} contributions total",
    )
    return displayed_total(current, plan)


def registered_boxes(current: str) -> list[str]:
    return [
        ref
        for _, name, ref in controls(current, ("checkbox",))
        if re.search(rf"\b({'|'.join(PLANS)})\b", name)
    ]


async def export_activities(
    session: BrowserOSSession,
    page: int,
    workdir: Path,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> Path:
    await session.call("navigate", {"page": page, "url": account_url("app/activity")})

    if (start_date is None) != (end_date is None):
        raise RuntimeError("A custom export period needs both a start and an end date")
    if start_date is not None and start_date > end_date:
        raise RuntimeError("The export period start date is after its end date")

    async def click_button(name: str) -> None:
        current = await wait_until(
            session, page, lambda c: button_ref(c, name), f"{name} button"
        )
        await click(session, page, button_ref(current, name))

    await click_button("Download activities")
    if start_date is None:
        for name, role in (
            ("Select period", "combobox"),
            ("Last 12 months", "option"),
        ):
            current = await wait_until(
                session, page, lambda c: control_named(c, name, (role,)), name
            )
            await click(session, page, control_named(current, name, (role,)))
    else:
        current = await wait_until(
            session,
            page,
            lambda c: control_named(c, "Select period", ("combobox",)),
            "Select period",
        )
        await click(
            session, page, control_named(current, "Select period", ("combobox",))
        )
        current = await wait_until(
            session,
            page,
            lambda c: control_named(c, "Custom period", ("option",)),
            "Custom period",
        )
        await click(session, page, control_named(current, "Custom period", ("option",)))
        current = await wait_until(
            session,
            page,
            lambda c: (
                control_named(c, "Start date", ("textbox",))
                and control_named(c, "End date", ("textbox",))
            ),
            "custom period dates",
        )
        await session.call(
            "act",
            {
                "page": page,
                "kind": "fill",
                "fields": [
                    {
                        "ref": control_named(current, "Start date", ("textbox",)),
                        "value": start_date.isoformat(),
                    },
                    {
                        "ref": control_named(current, "End date", ("textbox",)),
                        "value": end_date.isoformat(),
                    },
                ],
            },
        )
    await click_button("Next")
    current = await wait_until(
        session,
        page,
        lambda c: control_named(c, "Download CSV", ("button",)),
        "export account list",
    )
    closed = find_control(current, ("Closed / Archived",), ("button",))
    if closed:
        await click(session, page, closed[1])
        current = await wait_until(
            session,
            page,
            lambda c: find_control(c, ("Closed Archived",), ("checkbox",)),
            "closed account list",
        )
    # Names repeat across closed accounts, so take each box by position.
    for index in range(len(registered_boxes(current))):
        refs = registered_boxes(await snapshot(session, page))
        await click(session, page, refs[index])
    current = await wait_until(
        session, page, lambda c: button_ref(c, "Download CSV"), "Download CSV button"
    )
    downloaded = download_path(
        await session.call(
            "download",
            {"page": page, "ref": button_ref(current, "Download CSV")},
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
        )
    )
    return move_download(downloaded, workdir)


async def run_contributions_export(
    email: str,
    password: str,
    totp_secret: str,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    session_factory: BrowserOSSessionFactory = FastMCPBrowserOSSession,
) -> tuple[Path, dict[str, DisplayedTotal]]:
    """Export registered activity; the caller owns the file and its folder."""
    target = account_url("app/activity")
    # No sign-out names: like run_scrape, this keeps the browser logged in.
    async with task_tab(
        session_factory,
        target,
        bank="Wealthsimple",
        log=logger,
        workdir_prefix="wealthsimple-",
        origin_check=require_wealthsimple_url,
        sign_out_names=(),
        sign_out_roles=(),
    ) as (session, page, workdir):
        # An expired session shows the activity URL briefly before the login page,
        # so wait for real content before authenticate trusts the URL.
        await wait_until(
            session,
            page,
            lambda c: button_ref(c, "Download activities") or button_ref(c, "Log in"),
            "activity or login page",
        )
        await authenticate(session, page, target, email, password, totp_secret)
        totals = {
            plan: await read_displayed_total(session, page, plan) for plan in PLANS
        }
        return (
            await export_activities(
                session,
                page,
                workdir,
                start_date=start_date,
                end_date=end_date,
            ),
            totals,
        )


def write_csv(rows: list[dict[str, str]], destination: Path) -> Path:
    import csv
    import os
    import tempfile

    destination = destination.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {destination}")
    handle, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(handle, "w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(
                output, fieldnames=["description", "type", "amount", "date"]
            )
            writer.writeheader()
            writer.writerows(rows)
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise FileExistsError(
                f"Refusing to overwrite existing file: {destination}"
            ) from None
    finally:
        Path(temporary).unlink(missing_ok=True)
    return destination
