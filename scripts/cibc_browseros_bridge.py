#!/usr/bin/env python3
"""CIBC BrowserOS bridge. UI facts verified 2026-12-22; see private spec."""

import asyncio
import calendar
import logging
import os
import re
import time
from datetime import date
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from secrets_bao import load_bao_secrets
from scripts import browseros_common as common
from scripts.browseros_common import (
    FastMCPBrowserOSSession,
    NO_ACTIVE_PAGE_ERROR,
    act,
    click,
    control_named,
    controls,
    download_path,
    find_control,
    page_url,
    read_verification_code,
    send_alert,
    snapshot,
    task_tab,
)
from scripts.browser_common import move_download


class CibcError(RuntimeError):
    """Actionable, secret-free failure safe for the CLI to display."""


logger = logging.getLogger("cibc_browseros_bridge")
LOGIN_URL = "https://www.cibc.com/en/personal-banking.html"
EXPORT_URL = "https://www.cibconline.cibc.com/ebm-resources/public/banking/cibc/client/web/index.html#/accounts/download"
START_HOST = "www.cibc.com"
LOGIN_HOST = "secure.cibc.com"
EXPORT_HOST = "www.cibconline.cibc.com"
OFFER_DISMISS_BUTTON = "No thanks."
OFFER_RETRY_SECONDS = 5
SIGN_ON_RETRY_SECONDS = 5


def require_origin(current: str, *, secret: bool = False) -> str:
    url = page_url(current)
    parsed = urlparse(url)
    allowed = (LOGIN_HOST,) if secret else (START_HOST, LOGIN_HOST, EXPORT_HOST)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in allowed
        or parsed.port not in (None, 443)
    ):
        raise CibcError("Refusing CIBC action outside verified HTTPS origin")
    return parsed.hostname


def check_page(current: str) -> None:
    """Reject wrong origins and site errors; pass while a page is still loading."""
    try:
        require_origin(current)
    except RuntimeError as exc:
        if str(exc) == NO_ACTIVE_PAGE_ERROR:
            return
        raise
    normalized = current.lower()
    if any(
        text in normalized
        for text in (
            "captcha",
            "verify you are human",
            "incorrect code",
            "invalid code",
            "code has expired",
            "unable to",
            "technical error",
            "date range is invalid",
            "not available for",
            "use a different contact method",
        )
    ):
        raise CibcError(
            "CIBC security challenge or site error; inspect the page and rerun"
        )


required = partial(common.required, bank="CIBC", error=CibcError)


wait_for = partial(common.wait_for, bank="CIBC", error=CibcError, check=check_page)


def code_field(current: str):
    return find_control(
        current, ("verification code", "6-digit code", "six-digit code"), ("textbox",)
    )


def authenticated(current: str) -> bool:
    return any(
        name.lower() in ("sign out", "sign off") for _, name, _ in controls(current)
    )


def offer_dismiss_ref(current: str) -> str | None:
    """Ref of the No thanks button on the offer page shown before sign-in."""
    return control_named(current, OFFER_DISMISS_BUTTON, ("button",))


async def authenticate(session, page, user: str, password: str) -> None:
    deadline = time.monotonic() + 300
    user_sent = password_sent = code_sent = False
    offer_clicked_at: float | None = None
    sign_on_clicked_at: float | None = None
    different_card_clicked_at: float | None = None
    while time.monotonic() < deadline:
        current = await snapshot(session, page)
        check_page(current)
        if authenticated(current):
            return
        try:
            host = require_origin(current)
        except RuntimeError as exc:
            if str(exc) != NO_ACTIVE_PAGE_ERROR:
                raise
            host = None
        if host == START_HOST:
            sign_on = find_control(current, ("Sign on",), ("link", "button"))
            now = time.monotonic()
            if sign_on and (
                sign_on_clicked_at is None
                or now - sign_on_clicked_at >= SIGN_ON_RETRY_SECONDS
            ):
                await click(session, page, sign_on[1])
                sign_on_clicked_at = now
                continue
        if offer := offer_dismiss_ref(current):
            now = time.monotonic()
            if (
                offer_clicked_at is None
                or now - offer_clicked_at >= OFFER_RETRY_SECONDS
            ):
                await click(session, page, offer)
                offer_clicked_at = now
                continue
        field = code_field(current)
        if field:
            if code_sent:
                raise CibcError(
                    "CIBC rejected or expired the code; rerun without resending"
                )
            mfa_deadline = time.monotonic() + 180
            require_origin(current, secret=True)
            load_bao_secrets(("DISCORD_ALERT_URL",))
            if not os.environ.get("DISCORD_ALERT_URL"):
                logger.warning("DISCORD_ALERT_URL missing; reminder not delivered")
            send_alert(
                "CIBC sign-in needs your push verification code. Enter it in the SSH terminal, not Discord."
            )
            code = read_verification_code(mfa_deadline, error=CibcError)
            current = await snapshot(session, page)
            require_origin(current, secret=True)
            field = code_field(current)
            if field is None or time.monotonic() >= mfa_deadline:
                raise CibcError("CIBC verification expired; rerun")
            await act(
                session,
                page,
                "fill",
                fields=[{"ref": field[1], "value": code}],
                sensitive=True,
            )
            del code
            current = await snapshot(session, page)
            require_origin(current, secret=True)
            button = find_control(
                current, ("Continue", "Verify", "Submit"), ("button",)
            )
            if button is None:
                raise CibcError("CIBC verification submit unavailable")
            await click(session, page, button[1])
            code_sent = True
            # Allow the submitted screen to disappear before checking rejection.
            await wait_for(
                session,
                page,
                lambda c: code_field(c) is None,
                "code acceptance",
                timeout=20,
            )
            continue
        if not user_sent:
            different_card = control_named(
                current, "Sign on with a different card", ("button", "link")
            )
            now = time.monotonic()
            if different_card and (
                different_card_clicked_at is None
                or now - different_card_clicked_at >= SIGN_ON_RETRY_SECONDS
            ):
                await click(session, page, different_card)
                different_card_clicked_at = now
                continue
        field = find_control(current, ("Card number",), ("textbox",))
        if field and not user_sent:
            require_origin(current, secret=True)
            await act(
                session,
                page,
                "fill",
                fields=[{"ref": field[1], "value": user}],
                sensitive=True,
            )
            current = await snapshot(session, page)
            require_origin(current, secret=True)
            await click(session, page, required(current, "Continue"))
            user_sent = True
            continue
        field = find_control(current, ("Password (case sensitive)",), ("textbox",))
        if field and not password_sent:
            require_origin(current, secret=True)
            await act(
                session,
                page,
                "fill",
                fields=[{"ref": field[1], "value": password}],
                sensitive=True,
            )
            current = await snapshot(session, page)
            require_origin(current, secret=True)
            await act(session, page, "press", key="Escape")
            await act(session, page, "focus", ref=required(current, "Sign on"))
            await act(session, page, "press", key="Enter")
            password_sent = True
            continue
        await asyncio.sleep(0.5)
    raise CibcError(
        "CIBC sign-in timed out; check credentials or unknown verification challenge and rerun"
    )


def mastercard_option(current: str) -> str:
    matches = [
        name
        for _, name, _ in controls(current, ("option",))
        if "cibc mastercard" in name.lower()
    ]
    if len(matches) != 1:
        raise CibcError(
            "CIBC requires exactly one eligible Mastercard; found zero or multiple cards"
        )
    return matches[0]


def date_range_ref(current: str) -> str | None:
    """Ref of the visible date-range label (an unnamed generic with text)."""
    for line in current.splitlines():
        if line.lstrip().startswith("- generic") and "All within date range" in line:
            match = re.search(r"\[ref=([^\]\s]+)\]", line)
            if match:
                return match.group(1)
    return None


async def export_activity(
    session, page, since: date, until: date, workdir: Path
) -> list[Path]:
    await session.call("navigate", {"action": "url", "page": page, "url": EXPORT_URL})
    current = await wait_for(
        session,
        page,
        lambda c: control_named(c, "Account:", ("combobox",)) is not None,
        "export form",
    )
    if require_origin(current) != EXPORT_HOST:
        raise CibcError("CIBC export requires authenticated banking origin")
    option = mastercard_option(current)
    await act(
        session,
        page,
        "select",
        ref=required(current, "Account:", ("combobox",)),
        value=option,
    )
    current = await snapshot(session, page)
    check_page(current)
    # The native radio is covered; its visible label is the verified click target.
    range_ref = date_range_ref(current)
    if range_ref is None:
        raise CibcError("CIBC page changed: All within date range unavailable")
    await click(session, page, range_ref)
    for prefix, value in (("From", since), ("To", until)):
        for part, label in (
            ("month", calendar.month_name[value.month]),
            ("day", str(value.day)),
            ("year", str(value.year)),
        ):
            current = await snapshot(session, page)
            check_page(current)
            await act(
                session,
                page,
                "select",
                ref=required(current, f"{prefix} {part}", ("combobox",)),
                value=label,
            )
    current = await snapshot(session, page)
    check_page(current)
    await act(
        session,
        page,
        "select",
        ref=required(current, "Financial management software:", ("combobox",)),
        value="Spreadsheet (CSV)",
    )
    current = await snapshot(session, page)
    check_page(current)
    downloaded = download_path(
        await session.call(
            "download",
            {"page": page, "ref": required(current, "Download Transactions")},
            timeout=180,
        )
    )
    if downloaded.suffix.lower() != ".csv":
        raise CibcError("CIBC exported a non-CSV artifact")
    return [move_download(downloaded, workdir, "cibc.csv")]


async def run_download(
    since: date,
    until: date,
    user: str,
    password: str,
    *,
    session_factory=FastMCPBrowserOSSession,
) -> list[Path]:
    if since < date(2011, 12, 11) or until < since:
        raise ValueError("Invalid CIBC history range")
    async with task_tab(
        session_factory,
        LOGIN_URL,
        bank="CIBC",
        log=logger,
        workdir_prefix="cibc-export-",
        origin_check=require_origin,
        sign_out_names=("Sign out", "Sign off"),
        sign_out_roles=("button", "link"),
    ) as (session, page, workdir):
        await authenticate(session, page, user, password)
        return await export_activity(session, page, since, until, workdir)
