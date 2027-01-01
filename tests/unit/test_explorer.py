"""What the explorer may send, and how it values what it sees."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from webqa.browser.controls import Control
from webqa.tests.data import TestDataProvider
from webqa.tests.explorer import ExplorerSettings, Node, PageExplorer, Target

MARKER = "qxkzpb"


def explorer(allow: bool = True) -> PageExplorer:
    settings = ExplorerSettings(
        base_url="http://localhost:3000", path="/staff", marker=MARKER,
        allow_changes=allow, local_hosts=frozenset({"localhost"}),
    )
    return PageExplorer(
        SimpleNamespace(page=None, network=SimpleNamespace(records=[])), settings, TestDataProvider(seed=1), settle=lambda: None
    )


def may_send(method: str, url: str, label: str, owned: bool = False, allow: bool = True) -> bool:
    subject = explorer(allow)
    control = Control(id=1, label=label, tag="button")
    subject._current = Node(control, Target(("", "button", label, ""), owned), (), 1)
    return subject._may_send(method, url, None)


API = "http://localhost:8000/api"


@pytest.mark.parametrize(
    ("method", "url", "label", "owned", "expected"),
    [
        ("POST", f"{API}/staff/create/", "Save", False, True),
        ("PUT", f"{API}/staff/7/update/", "Save", True, True),
        ("DELETE", f"{API}/staff/7/delete/", "Delete", True, True),
        # Somebody else's record
        ("PUT", f"{API}/staff/7/update/", "Save", False, False),
        ("DELETE", f"{API}/staff/7/delete/", "Delete", False, False),
        ("POST", f"{API}/tasks/7/complete/", "Done", False, False),
        # Many records at once, even when started from our own
        ("POST", f"{API}/staff/bulk-delete/", "Delete 2", True, False),
        ("DELETE", f"{API}/notices/delete-all/", "Delete", True, False),
        # Reaches a person
        ("POST", f"{API}/enquiry/7/reply/", "Send Reply", True, False),
        # A backend that is not on this machine
        ("POST", "https://live.example.com/api/staff/create/", "Save", False, False),
    ],
)
def test_what_may_be_sent_when_changes_are_allowed(method, url, label, owned, expected) -> None:
    assert may_send(method, url, label, owned) is expected


def test_the_id_in_the_address_decides_whose_record_it_is() -> None:
    subject = explorer()
    answer = f'{{"data": [{{"id": 7, "name": "Asha"}}, {{"id": 8, "name": "WebQA {MARKER} BA"}}]}}'
    subject.manager.network = SimpleNamespace(
        records=[SimpleNamespace(response_body=answer, path="/staff/")]
    )
    control = Control(id=1, label="Delete", tag="button")
    for owned in (True, False):
        subject._current = Node(control, Target(("", "button", "delete", ""), owned), (), 1)
        assert subject._may_send("DELETE", f"{API}/staff/8/", None)
        # Even a button that looked like ours may not touch somebody else's.
        assert not subject._may_send("DELETE", f"{API}/staff/7/", None)


def test_nothing_is_sent_unless_changes_are_allowed() -> None:
    assert not may_send("POST", f"{API}/staff/create/", "Save", allow=False)
    assert not may_send("DELETE", f"{API}/staff/7/", "Delete", owned=True, allow=False)
    # Without this the session would die halfway through a page.
    assert may_send("POST", f"{API}/token/refresh/", "Save", allow=False)


def test_an_edit_button_is_the_same_in_every_row() -> None:
    subject = explorer()
    first = Control(id=1, label="Edit", tag="button", item="Asha Rai 12", shape="button<li")
    ours = Control(id=2, label="Edit", tag="button", item=f"WebQA {MARKER} BA", shape="button<li")
    assert subject._signature(first) == subject._signature(ours)
    assert not subject._is_ours(first)
    assert subject._is_ours(ours)


def test_made_up_values_carry_the_marker() -> None:
    subject = explorer()
    for control in (
        Control(id=1, label="Full Name", tag="input", type="text"),
        Control(id=2, label="Email", tag="input", type="email"),
        Control(id=3, label="Content", tag="textarea"),
    ):
        assert MARKER in subject._value_for(control)
    number = Control(id=4, label="Order", tag="input", type="number", min="10", max="20")
    assert subject._value_for(number) == "10"
