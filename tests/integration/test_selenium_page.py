"""Behaviour specific to driving a page with native WebDriver input."""

from __future__ import annotations

import pytest

from webqa.browser.manager import create_manager
from webqa.browser.selenium_page import SeleniumActionError

pytestmark = pytest.mark.integration

FORM = """
  <label>City <input id="city" value="Old town"></label>
  <label>Born <input id="born" type="date"></label>
  <label>Locked <input id="locked" readonly value="fixed"></label>
  <label>Terms <input id="terms" type="checkbox"></label>
  <label>Size <select id="size"><option value="s">Small</option><option value="l">Large</option></select></label>
  <button id="covered">Covered</button>
  <div style="position:fixed;inset:0 0 auto 0;height:400px;background:#fff8" id="overlay"></div>
"""


@pytest.fixture(params=["chromium", "firefox"])
def page(request, browser_config, fixture_app, launchable):
    browser_config.browser.engine = "selenium"
    browser_config.browser.browser = request.param
    browser_config.testing.timeout = 1_000
    problem = launchable(browser_config)
    if problem:
        pytest.skip(problem)
    with create_manager(browser_config) as manager:
        manager.page.goto(f"{fixture_app}/other")
        manager.page.evaluate("(html) => { document.body.innerHTML = html }", FORM)
        yield manager.page


def value_of(page, element_id: str):
    return page.evaluate("(id) => document.getElementById(id).value", element_id)


def test_form_controls(page) -> None:
    page.evaluate("() => { document.getElementById('overlay').remove() }")
    page.get_by_role("textbox", name="City").fill("Kathmandu")
    assert value_of(page, "city") == "Kathmandu"

    page.get_by_label("Born").fill("2001-02-03")
    assert value_of(page, "born") == "2001-02-03"

    page.get_by_role("combobox", name="Size").select_option(label="Large")
    assert value_of(page, "size") == "l"

    with pytest.raises(SeleniumActionError, match="read-only"):
        page.get_by_label("Locked").fill("changed")


def test_a_covered_element_cannot_be_clicked(page) -> None:
    """A user could not press it, so the test must not pretend to."""
    with pytest.raises(SeleniumActionError):
        page.get_by_role("button", name="Covered").click()

    page.evaluate("() => { document.getElementById('overlay').remove() }")
    page.get_by_role("button", name="Covered").click()
    page.get_by_role("checkbox", name="Terms").check()
    assert page.evaluate("() => document.getElementById('terms').checked") is True


def test_text_finds_the_innermost_element(page) -> None:
    assert page.get_by_text("covered").count() == 1
