"""Amazon sign-in as a small state machine: look at the page, take the one step it asks for,
look again.

Nothing here bypasses a security step. An OTP is typed by a person at the terminal (and is never
stored or logged), a push approval is given by a person, and a CAPTCHA stops the run. A rejected
email or password is never retried - repeating it locks the account.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from .browser import screenshot, settle
from .config import ADS_HOST, Settings
from .errors import AuthRequired

MAX_STEPS = 12
MAX_OTP_ATTEMPTS = 3
APPROVAL_WAIT_SECONDS = 180
SIGNIN_PATHS = ("/ap/", "/ax/claim", "/signin", "/sign-in", "/register")

# Ordered candidates: when Amazon changes its form, add one here.
SELECTORS: dict[str, tuple[str, ...]] = {
    "captcha": ("form[action*='validateCaptcha']", "#auth-captcha-image", "img[alt*='captcha' i]",
                "#captchacharacters", "#aacb-captcha-header"),
    "otp": ("#auth-mfa-otpcode", "input[name='otpCode']", "#input-box-otp", "input[name='code']"),
    "otp_remember": ("#auth-mfa-remember-device", "input[name='rememberDevice']"),
    "otp_submit": ("#auth-signin-button", "input[name='mfaSubmit']", "#cvf-submit-otp-button input",
                   "input[type='submit']", "button[type='submit']"),
    "password": ("#ap_password", "input[type='password'][name='password']"),
    "email": ("#ap_email_login", "#ap_email", "input[type='email'][name='email']"),
    "continue": ("#continue", "input#continue", "#continue input", "input[type='submit']"),
    "submit": ("#signInSubmit", "input#signInSubmit", "input[type='submit']", "button[type='submit']"),
    "remember": ("input[name='rememberMe']",),
    "error": ("#auth-error-message-box", "div.a-alert-error .a-alert-content", "#invalid-email-alert",
              "#auth-password-missing-alert"),
    "skip": ("#ap-account-fixup-phone-skip-link", "a#auth-account-fixup-phone-form-skip-link",
             "#passkey-nudge-skip-button", "a:text-matches('^\\s*not now\\s*$', 'i')",
             "button:text-matches('^\\s*(not now|skip)\\s*$', 'i')"),
}
SWITCHER_TEXT = re.compile(r"switch accounts?|choose an account|select an account", re.IGNORECASE)
ADD_ACCOUNT = re.compile(r"^\s*add (another )?account\s*$", re.IGNORECASE)
APPROVAL_TEXT = re.compile(r"approve the (notification|sign.?in)|check your (phone|device) to approve|"
                           r"we.ve sent a notification", re.IGNORECASE)
REMEMBER_DEVICE = re.compile(r"don.t require (a )?(code|otp)", re.IGNORECASE)
OTP_SENT_TO = re.compile(r"sent to [^.]{0,60}?ending (in|with) \w+|authenticator app", re.IGNORECASE)
SIGN_IN = re.compile(r"^\s*sign in\s*$", re.IGNORECASE)


def find(page: Page, name: str) -> Locator | None:
    """The first visible candidate for ``name`` right now, else None."""
    for selector in SELECTORS[name]:
        locator = page.locator(selector).first
        try:
            if locator.is_visible():
                return locator
        except PlaywrightError:
            continue
    return None


def is_signin_url(url: str) -> bool:
    return any(marker in urlsplit(url).path.lower() for marker in SIGNIN_PATHS)


def _body(page: Page) -> str:
    try:
        return page.inner_text("body", timeout=5_000)[:20_000]
    except PlaywrightError:
        return ""


def _first_visible(*locators: Locator) -> Locator | None:
    for locator in locators:
        try:
            if locator.first.is_visible():
                return locator.first
        except PlaywrightError:
            continue
    return None


def _sign_in_link(page: Page) -> Locator | None:
    return _first_visible(page.get_by_role("link", name=SIGN_IN), page.get_by_role("button", name=SIGN_IN))


def detect(page: Page) -> str:
    """captcha | otp | approval | switcher | password | email | skip | landing | signed_in | unknown"""
    if find(page, "captcha") is not None:
        return "captcha"
    on_signin = is_signin_url(page.url)
    if on_signin:
        if find(page, "otp") is not None:
            return "otp"
        if "/approval" in page.url or APPROVAL_TEXT.search(_body(page)):
            return "approval"
    if find(page, "password") is not None:
        return "password"
    if find(page, "email") is not None:
        return "email"
    if on_signin:
        add = _first_visible(page.get_by_role("link", name=ADD_ACCOUNT), page.get_by_role("button", name=ADD_ACCOUNT),
                             page.get_by_text(ADD_ACCOUNT))
        if add is not None or SWITCHER_TEXT.search(_body(page)):
            return "switcher"
        return "skip" if find(page, "skip") is not None else "unknown"
    if ADS_HOST.match(urlsplit(page.url).hostname or ""):
        return "landing" if _sign_in_link(page) is not None else "signed_in"
    return "skip" if find(page, "skip") is not None else "unknown"


def otp_destination(page: Page) -> str:
    """Where Amazon says the code went, e.g. "sent to a phone number ending in 123"."""
    match = OTP_SENT_TO.search(" ".join(_body(page).split()))
    return match.group(0) if match else ""


def _remember_browser(page: Page) -> None:
    """Tick "Don't require code on this browser" - this is what lets cron runs skip the OTP."""
    _tick(page, "otp_remember")
    try:
        box = page.get_by_label(REMEMBER_DEVICE).first
        if box.count() and not box.is_checked():
            box.check(timeout=2_000)
    except PlaywrightError:
        pass


def _ask_code(prompt: Callable[[str], str], announce: Callable[[str], None]) -> str:
    while True:
        try:
            typed = prompt("  OTP code (typing is hidden, press Enter): ")
        except EOFError:
            raise AuthRequired("No terminal input is available for the OTP code.") from None
        code = "".join(ch for ch in typed if ch.isdigit())
        if code:
            return code
        announce("Nothing was entered. Type the digits Amazon sent.")


def entity_id(url: str) -> str:
    query = parse_qs(urlsplit(url).query)
    return (query.get("entityId") or query.get("entityid") or [""])[0]


def _fail(page: Page, settings: Settings, label: str, message: str) -> AuthRequired:
    shot = screenshot(page, settings.screenshot_dir, label)
    return AuthRequired(message + (f" Screenshot: {shot}" if shot else ""))


def _check_rejected(page: Page, settings: Settings) -> None:
    banner = find(page, "error")
    if banner is not None:
        text = " ".join(banner.inner_text().split())[:200]
        raise _fail(page, settings, "signin-rejected", f"Amazon rejected the sign-in: {text}.")


def _click(page: Page, locator: Locator) -> None:
    locator.click()
    page.wait_for_timeout(500)
    settle(page)


def _tick(page: Page, name: str) -> None:
    """Amazon hides the real checkbox behind its own drawing: it only has to be attached."""
    box = page.locator(", ".join(SELECTORS[name])).first
    try:
        if box.count() and not box.is_checked():
            box.evaluate("el => { el.checked = true; el.dispatchEvent(new Event('change', {bubbles: true})); }")
    except PlaywrightError:
        pass


def ensure_signed_in(page: Page, settings: Settings, *, interactive: bool, allow_credentials: bool = True,
                     prompt: Callable[[str], str] | None = None,
                     announce: Callable[[str], None] = lambda _: None) -> str:
    """Leave the browser on the report page of the expected account. Returns "reused" when the
    saved session was enough, else "signed in"."""
    page.goto(settings.report_url, wait_until="domcontentloaded")
    settle(page)
    used_credentials = False
    picked_account = False
    otp_attempts = 0
    seen: list[str] = []

    for _ in range(MAX_STEPS):
        state = detect(page)
        seen.append(state)
        if state == "signed_in":
            break
        if state == "captcha":
            raise _fail(page, settings, "captcha", "Amazon is showing a CAPTCHA, which is never automated. "
                        "Run --login --headed on a machine with a display.")
        if state in ("landing", "skip"):
            link = _sign_in_link(page) if state == "landing" else find(page, "skip")
            if link is not None:
                _click(page, link)
            continue
        if not allow_credentials and not interactive:
            raise AuthRequired("The saved session has expired and an earlier sign-in needs a person.")
        if state == "otp":
            if not interactive or prompt is None:
                raise _fail(page, settings, "otp-required", "Amazon asks for a verification code (OTP/MFA). "
                            "Run --login in a terminal and type it there.")
            otp_attempts += 1
            if otp_attempts > MAX_OTP_ATTEMPTS:
                raise _fail(page, settings, "otp-rejected", "The code was rejected 3 times; stopping.")
            field = find(page, "otp")
            assert field is not None
            where = otp_destination(page)
            announce(f"Amazon asks for a verification code{f' ({where})' if where else ''}, attempt "
                     f"{otp_attempts}/{MAX_OTP_ATTEMPTS}. It is not stored or logged.")
            field.fill(_ask_code(prompt, announce))
            _remember_browser(page)
            submit = find(page, "otp_submit")
            if submit is not None:
                _click(page, submit)
            else:
                field.press("Enter")
                settle(page)
        elif state == "approval":
            if not interactive:
                raise _fail(page, settings, "approval-required", "Amazon asks for a sign-in approval.")
            announce("Approve the sign-in on the registered phone or e-mail; waiting up to 3 minutes.")
            deadline = time.monotonic() + APPROVAL_WAIT_SECONDS
            while detect(page) == "approval" and time.monotonic() < deadline:
                page.wait_for_timeout(3_000)
            if detect(page) == "approval":
                raise _fail(page, settings, "approval-timeout", "The sign-in was not approved in time.")
        elif state == "switcher":
            listed = _first_visible(page.get_by_text(settings.email, exact=False))
            if listed is not None and not picked_account:
                announce("The account is listed; selecting it.")
                picked_account = True
                _click(page, listed)
                continue
            add = _first_visible(page.get_by_role("link", name=ADD_ACCOUNT),
                                 page.get_by_role("button", name=ADD_ACCOUNT), page.get_by_text(ADD_ACCOUNT))
            if add is None:
                raise _fail(page, settings, "account-switcher",
                            "The account chooser offers neither the account nor 'Add account'.")
            announce("The account is not listed (or did not open); choosing Add account.")
            _click(page, add)
        elif state in ("email", "password"):
            if not settings.password or not settings.email:
                raise AuthRequired("Amazon needs a sign-in but AMAZON_ADS_EMAIL / AMAZON_ADS_PASSWORD are not set.")
            used_credentials = True
            email = find(page, "email")
            if email is not None:
                email.fill(settings.email)
            if state == "email":
                button = find(page, "continue")
                if button is None:
                    raise _fail(page, settings, "no-continue", "The sign-in form has no Continue button.")
                _click(page, button)
            else:
                if seen.count("password") > 1:
                    raise _fail(page, settings, "password-again", "Amazon asked for the password twice; stopping.")
                field = find(page, "password")
                assert field is not None
                field.fill(settings.password)
                _tick(page, "remember")
                button = find(page, "submit")
                if button is None:
                    raise _fail(page, settings, "no-submit", "The sign-in form has no Sign in button.")
                _click(page, button)
            _check_rejected(page, settings)
        else:
            raise _fail(page, settings, "unexpected-page",
                        f"Unexpected page during sign-in: {page.url.split('?')[0]}.")
    else:
        raise _fail(page, settings, "signin-loop", f"Sign-in did not finish ({' > '.join(seen)}).")

    wanted = entity_id(settings.report_url)
    if len(seen) > 1 or (wanted and entity_id(page.url) != wanted):
        page.goto(settings.report_url, wait_until="domcontentloaded")
        settle(page)
        if detect(page) != "signed_in":
            raise _fail(page, settings, "still-signed-out", "Amazon still asks to sign in on the report page.")
    expected = settings.account_id or wanted
    actual = entity_id(page.url)
    if expected and actual and actual != expected:
        raise _fail(page, settings, "wrong-account", "Amazon opened a different advertising account.")
    if settings.account_id and not actual and settings.account_id not in page.content():
        raise _fail(page, settings, "account-unverified", "The configured AMAZON_ADS_ACCOUNT_ID is not on the page.")
    return "signed in" if used_credentials or picked_account else "reused"
