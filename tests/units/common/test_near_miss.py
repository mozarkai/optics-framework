"""The closest on-screen text that a failed step's hint names for a text locator that found nothing."""
import contextvars

import pytest

from optics_framework.common.error import ElementNotFound, OpticsError, Code
from optics_framework.common.fallback import FallbackExhausted
from optics_framework.common.logging_config import use_secrets
from optics_framework.common.near_miss import suggestion


def screen(*labels):
    return [{"i": i, "label": label, "cls": "button", "act": ["tap"]} for i, label in enumerate(labels)]


def tried(*locators):
    """What the runner gets after every locator of a ``${name}`` missed."""
    failures = [((locator,), ElementNotFound(locator)) for locator in locators]
    return FallbackExhausted("Press Element", failures, tried=len(locators), total=len(locators))


@pytest.mark.parametrize(("error", "elements", "expected"), [
    (ElementNotFound("Login"), screen("Log in", "Sign up"), "The screen shows 'Log in', the text closest to 'Login'."),
    (ElementNotFound("Sing in"), screen("Email", "Sign in to continue"),
     "The screen shows 'Sign in to continue', the text closest to 'Sing in'."),
    (ElementNotFound("Don't Allow"), screen("Don’t Allow", "Allow"),
     "The screen shows 'Don’t Allow', the text closest to 'Don't Allow'."),
    (ElementNotFound("SUBMIT"), screen("Submit"), "The screen shows 'Submit', the text closest to 'SUBMIT'."),
    (ElementNotFound("text=Contnue"), screen("Continue as guest", "Continue", "Cancel"),
     "The texts on the screen closest to 'Contnue' are 'Continue' and 'Continue as guest'."),
    (ElementNotFound("Pay  now"), [{"text": "Pay\nnow!"}], "The screen shows 'Pay now!', the text closest to 'Pay  now'."),
    (tried("Checkout", "Chekout now"), screen("Check out now", "Home"),
     "The screen shows 'Check out now', the text closest to 'Checkout'. "
     "The screen shows 'Check out now', the text closest to 'Chekout now'."),
    (OpticsError(Code.E0401, message="wrapped", cause=ElementNotFound("Setings")), screen("Settings"),
     "The screen shows 'Settings', the text closest to 'Setings'."),
    (ElementNotFound("Sing In"), screen(r"Sign\nin"), "The screen shows 'Sign in', the text closest to 'Sing In'."),
    (ElementNotFound("Setings"), [{"label": "Settings", "offscreen": True}, {"label": "Setting up"}],
     "The screen shows 'Setting up', the text closest to 'Setings'."),
])
def test_a_missed_text_locator_names_the_closest_text(error, elements, expected):
    assert suggestion(error, elements) == expected


@pytest.mark.parametrize(("error", "elements"), [
    (ElementNotFound("Checkout"), screen("Sign in", "Email")),
    (ElementNotFound("//button[@id='login']"), screen("Login")),
    (ElementNotFound("css=#login"), screen("#login")),
    (ElementNotFound("login.png"), screen("login")),
    (ElementNotFound("Login"), screen("Login")),
    (ElementNotFound("Login"), []),
    (ElementNotFound("Login"), None),
    (ElementNotFound("Setings"), [{"label": "Settings", "offscreen": True}]),
    (OpticsError(Code.E0401, message="Login could not be pressed"), screen("Log in")),
])
def test_nothing_is_named_without_a_close_text_or_a_missed_text_locator(error, elements):
    assert suggestion(error, elements) is None


def test_a_secret_on_the_screen_is_masked_before_its_spaces_are_evened_out():
    def hint():
        use_secrets({"Hunter  22\nzeta"})
        return suggestion(ElementNotFound("Hunter 22 zet"), screen(r"Hunter  22\nzeta", "Hunter 23 zetas"))

    assert contextvars.copy_context().run(hint) == "The screen shows 'Hunter 23 zetas', the text closest to 'Hunter 22 zet'."
