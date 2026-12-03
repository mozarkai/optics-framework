"""A Playwright session on a remote browser that another server instance carries on with (#351)."""
import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright, PlaywrightError  # noqa: E402

REMOTE = {"url": "http://127.0.0.1:9222", "capabilities": {"context": "existing"}}


class Tab:
    """A tab of the remote browser, known by the id the browser gives it."""

    def __init__(self, target_id, closes_when_asked=False):
        self.target_id, self.closed, self.closes_when_asked, self.front = target_id, False, closes_when_asked, False

    def is_closed(self):
        return self.closed

    async def bring_to_front(self):
        self.front = True


class Browser:
    def __init__(self, *tabs):
        self.pages = list(tabs)


class Dialog:
    type, message = "confirm", "Delete the order?"

    def __init__(self):
        self.answer = None

    async def accept(self, text=None):
        self.answer = "accepted"

    async def dismiss(self):
        self.answer = "dismissed"


def connected(*tabs, front=None):
    """A driver connected to a remote browser with these tabs."""
    driver = Playwright(dict(REMOTE))
    driver._context = Browser(*tabs)
    driver.page = front

    async def target_id(page):
        if page.closes_when_asked:
            page.closed = True
            raise PlaywrightError("Target page, context or browser has been closed")
        if page.target_id is None:
            raise PlaywrightError("Connection closed while reading from the driver")
        return page.target_id

    driver._target_id = target_id
    return driver


def test_another_instance_goes_on_in_the_tab_the_session_was_on():
    cart, checkout = Tab("cart"), Tab("checkout")
    driver = connected(cart, checkout, front=cart)

    driver.reattach({"target_id": "checkout"})

    assert driver.page is checkout
    assert checkout.front


def test_the_tab_already_in_front_is_the_sessions_tab_when_its_id_matches():
    cart, checkout = Tab("cart"), Tab("checkout")
    driver = connected(cart, checkout, front=checkout)

    driver.reattach({"target_id": "checkout"})

    assert driver.page is checkout
    assert not checkout.front


def test_a_session_whose_tab_is_gone_does_not_go_on_in_another_tab():
    cart = Tab("cart")
    driver = connected(cart, front=cart)

    with pytest.raises(OpticsError, match="no longer open") as gone:
        driver.reattach({"target_id": "checkout"})

    assert gone.value.code == Code.E0106
    assert driver.page is cart


def test_a_tab_that_closes_while_the_tabs_are_looked_through_is_passed_over():
    cart, popup, checkout = Tab("cart"), Tab("popup", closes_when_asked=True), Tab("checkout")
    driver = connected(cart, popup, checkout, front=cart)

    driver.reattach({"target_id": "checkout"})

    assert driver.page is checkout


def test_a_lost_connection_is_not_taken_for_a_closed_tab():
    cart = Tab("cart")
    driver = connected(cart, Tab(None), front=cart)

    with pytest.raises(PlaywrightError, match="Connection closed"):
        driver.reattach({"target_id": "checkout"})


def test_the_way_a_session_answers_dialogs_moves_with_it():
    cart = Tab("cart")
    first, second = connected(cart, front=cart), connected(cart, front=cart)
    first.handle_dialogs(True, "yes")
    first._dialog_message = "Delete the order?"

    second.reattach(first.get_reattach_params())
    second.reattach({})

    assert second._dialog_answer == (True, "yes")
    assert second.dialog_message() == "Delete the order?"


def test_a_session_with_no_tab_open_can_still_be_found_and_an_unstarted_one_cannot():
    assert connected()._context.pages == []
    assert connected().get_reattach_params()["target_id"] is None
    assert Playwright(dict(REMOTE)).get_reattach_params() == {}


def test_a_tab_id_that_cannot_be_read_says_nothing_rather_than_half():
    lost = Tab(None)

    assert connected(lost, front=lost).get_reattach_params() == {}


def test_only_the_instance_running_the_step_answers_a_dialog_and_it_answers_one_that_waited():
    cart = Tab("cart")
    driver = connected(cart, front=cart)
    driver.handle_dialogs(True)
    between_steps, during_step = Dialog(), Dialog()

    driver.hold_turn(False)
    driver.run(driver._on_dialog(between_steps))
    assert between_steps.answer is None
    driver.hold_turn(True)
    driver.run(driver._on_dialog(during_step))

    assert (between_steps.answer, during_step.answer) == ("accepted", "accepted")


def test_a_browser_only_this_instance_reaches_answers_its_dialogs_between_steps_too():
    driver = Playwright({"capabilities": {"browser": "chromium"}})
    dialog = Dialog()

    driver.hold_turn(False)
    driver.run(driver._on_dialog(dialog))

    assert dialog.answer == "dismissed"


def test_a_download_not_collected_yet_is_something_only_this_instance_has():
    driver = connected()

    assert not driver.holds_local_state()
    driver._on_download(object())
    assert driver.holds_local_state()
