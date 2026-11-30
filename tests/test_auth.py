"""The sign-in state machine on fake Amazon pages."""

from __future__ import annotations

import pytest

from hpst import auth
from hpst.errors import AuthRequired

HOME = "<html><body><h1>Report history</h1></body></html>"
SIGNIN = "https://www.amazon.com/ap/signin"


def form(action: str, inner: str, button: str = "signInSubmit") -> str:
    return (f"<html><body><form onsubmit=\"location.href='{action}';return false\">{inner}"
            f"<input type='submit' id='{button}' value='Go'></form></body></html>")


EMAIL = "<input type='email' name='email' id='ap_email'>"
PASSWORD = "<input type='password' name='password' id='ap_password'>"
OTP = "<input name='otpCode' id='auth-mfa-otpcode'>"


class Amazon:
    """Signed out until the flow ends at /done."""

    def __init__(self, site, first: str) -> None:
        self.signed_in = False
        site.pages["/reporting/history"] = lambda: HOME if self.signed_in else f"REDIRECT {first}"
        site.pages["/done"] = self.finish

    def finish(self) -> str:
        self.signed_in = True
        return "REDIRECT https://advertising.amazon.com/reporting/history?entityId=ENTITY1"


def test_saved_session_is_reused(page, site, settings):
    site.pages["/reporting/history"] = HOME
    assert auth.ensure_signed_in(page, settings, interactive=False) == "reused"


def test_email_then_password(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://www.amazon.com/ax/claim", EMAIL, "continue")
    site.pages["/ax/claim"] = form("https://advertising.amazon.com/done", PASSWORD)
    assert auth.ensure_signed_in(page, settings, interactive=False) == "signed in"


def test_listed_account_is_selected(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = ("<html><body><h1>Switch accounts</h1><a href='/ap/password'>ads@example.com</a>"
                                "<a href='/ap/wrong'>Add account</a></body></html>")
    site.pages["/ap/password"] = form("https://advertising.amazon.com/done", PASSWORD)
    assert auth.ensure_signed_in(page, settings, interactive=False) == "signed in"


def test_missing_account_uses_add_account(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = ("<html><body><h1>Switch accounts</h1><a href='/ap/wrong'>other@example.com</a>"
                                "<a href='/ap/add'>Add account</a></body></html>")
    site.pages["/ap/add"] = form("https://advertising.amazon.com/done", EMAIL + PASSWORD)
    assert auth.ensure_signed_in(page, settings, interactive=False) == "signed in"


def test_otp_unattended_stops(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://www.amazon.com/ap/mfa", EMAIL + PASSWORD)
    site.pages["/ap/mfa"] = form("https://advertising.amazon.com/done", OTP, "auth-signin-button")
    with pytest.raises(AuthRequired, match="OTP"):
        auth.ensure_signed_in(page, settings, interactive=False)


def test_otp_typed_by_a_person(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://www.amazon.com/ap/mfa", EMAIL + PASSWORD)
    site.pages["/ap/mfa"] = form("https://advertising.amazon.com/done", OTP, "auth-signin-button")
    asked: list = []
    result = auth.ensure_signed_in(page, settings, interactive=True,
                                   prompt=lambda p: asked.append(p) or "123456")
    assert result == "signed in" and len(asked) == 1
    assert not list(settings.data_dir.rglob("*otp*"))


def test_live_two_step_page(page, site, settings):
    """The wording of the live page: destination shown, blank input re-asked, browser remembered."""
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://www.amazon.com/ap/mfa", EMAIL + PASSWORD)
    site.pages["/ap/mfa"] = (
        "<html><body><h1>Two-Step Verification</h1><p>For added security, please enter the code that<br>"
        "has been sent to a phone number ending in 123</p><form onsubmit=\"location.href="
        "'https://advertising.amazon.com/done?remember='+this.r.checked;return false\">" + OTP
        + "<label><input type='checkbox' name='r'> Don't require code on this browser</label>"
        "<input type='submit' id='auth-signin-button' value='Sign in'></form></body></html>")
    typed = iter(["", "123 456"])
    said: list = []
    visited: list = []
    page.on("request", lambda request: visited.append(request.url))
    auth.ensure_signed_in(page, settings, interactive=True, prompt=lambda _: next(typed), announce=said.append)
    assert any("ending in 123" in line for line in said)
    assert any("done?remember=true" in url for url in visited)
    assert not any("123456" in line for line in said)


def test_blocked_run_does_not_submit_credentials(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://advertising.amazon.com/done", EMAIL + PASSWORD)
    with pytest.raises(AuthRequired, match="expired"):
        auth.ensure_signed_in(page, settings, interactive=False, allow_credentials=False)


def test_rejected_password_is_not_retried(page, site, settings):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = form("https://www.amazon.com/ap/rejected", EMAIL + PASSWORD)
    site.pages["/ap/rejected"] = form("https://www.amazon.com/ap/rejected",
                                      "<div id='auth-error-message-box'>Your password is incorrect</div>" + PASSWORD)
    with pytest.raises(AuthRequired, match="rejected"):
        auth.ensure_signed_in(page, settings, interactive=False)


@pytest.mark.parametrize("html,message", [
    ("<html><body><form action='/errors/validateCaptcha'><input></form></body></html>", "CAPTCHA"),
    ("<html><body><h1>Something new</h1></body></html>", "Unexpected page"),
])
def test_captcha_and_unknown_pages_stop(page, site, settings, html, message):
    Amazon(site, SIGNIN)
    site.pages["/ap/signin"] = html
    with pytest.raises(AuthRequired, match=message) as caught:
        auth.ensure_signed_in(page, settings, interactive=False)
    assert settings.password not in str(caught.value)


def test_wrong_account_is_refused(page, site, settings):
    site.pages["/reporting/history"] = HOME + "<script>history.replaceState({}, '', '?entityId=OTHER')</script>"
    with pytest.raises(AuthRequired, match="different advertising account"):
        auth.ensure_signed_in(page, settings, interactive=False)
