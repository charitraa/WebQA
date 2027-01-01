"""Finding pages without knowing the framework."""

from __future__ import annotations

import pytest

from webqa.browser.bidi import changes_data
from webqa.tests.discovery import PageBook, address_of, in_hash, is_page, pattern_of, route_of

BASE = "http://localhost:8000"


@pytest.mark.parametrize(
    ("url", "route", "address"),
    [
        (f"{BASE}", "/", "/"),
        (f"{BASE}/posts/?q=a#top", "/posts", "/posts/?q=a"),
        (f"{BASE}/#/login", "/#/login", "/#/login"),
        (f"{BASE}/index.php?page=about", "/index.php", "/index.php?page=about"),
    ],
)
def test_addresses(url: str, route: str, address: str) -> None:
    assert route_of(url) == route
    assert address_of(url) == address


@pytest.mark.parametrize(
    "url",
    ["/posts/7/delete", "/posts/delete/7", "/delete.php?id=7", "/delete_user/", "/x?action=delete&id=1",
     "/files/report.pdf", "/auth/logout", "/users/sign_out"],
)
def test_links_that_do_something_are_not_pages(url: str) -> None:
    assert not is_page(BASE + url)


@pytest.mark.parametrize(
    "url", ["/", "/recently-deleted", "/add_remove_elements/", "/about.html", "/index.php?page=x"]
)
def test_ordinary_links_are_pages(url: str) -> None:
    assert is_page(BASE + url)
    assert not changes_data("GET", BASE + url)


def test_pages_of_one_kind_are_opened_once() -> None:
    book = PageBook()
    found = ["/posts/1", "/posts/2", "/posts", "/blog/how-to-test-apps", "/blog/why-we-test-apps",
             "/?page=about", "/?page=team", "/list?page=2", "/list?page=3", "/#/a", "/#/b"]
    assert [a for a in found if book.add(a)] == [
        "/posts/1", "/posts", "/blog/how-to-test-apps", "/?page=about", "/?page=team",
        "/list?page=2", "/#/a", "/#/b",
    ]


def test_planned_pages_are_not_repeated_and_the_limit_is_reported() -> None:
    book = PageBook(limit=1)
    book.cover("/users")
    book.cover("/posts/:id")
    assert not book.add("/users/")
    assert not book.add("/posts/9")
    assert book.add("/a")
    assert not book.add("/b")
    assert book.left_out == 1


def test_hash_routed_addresses() -> None:
    assert in_hash("/login", True) == "/#/login"
    assert in_hash("/#/login", True) == "/#/login"
    assert in_hash("/login", False) == "/login"
    assert pattern_of("/#/article/a-long-title-here") == "/#/article/:id"


def test_pages_that_look_the_same_are_records_of_one_kind() -> None:
    book = PageBook()
    for name in ("asha", "bina", "chen"):
        book.add(f"/people/{name}")
    for section in ("/admin/users", "/admin/orders"):
        book.add(section)
    book.learn("/people/asha", "button..follow")
    book.learn("/people/bina", "button..follow")
    book.learn("/admin/users", "button..add user")
    assert book.waiting == ["/admin/users", "/admin/orders"]
    assert not book.add("/people/dev")


def test_routes_in_the_source_say_which_pages_are_one_kind() -> None:
    book = PageBook(kinds=["/#/people/:name", "/#/people/new"])
    found = ["/#/people/asha", "/#/people/bina", "/#/people/new"]
    assert [a for a in found if book.add(a)] == ["/#/people/asha", "/#/people/new"]


def test_a_tab_kept_in_the_address_is_the_same_page() -> None:
    book = PageBook()
    for address in ("/?tab=all", "/?tab=mine", "/?page=about"):
        book.add(address)
    book.learn("/", "button..like")
    book.learn("/?page=about", "button..call us")
    assert book.waiting == ["/?tab=all", "/?tab=mine", "/?page=about"]
    book.learn("/?tab=all", "button..like")
    assert book.waiting == []
