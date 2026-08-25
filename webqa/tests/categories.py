"""The test categories WebQA generates, and what each one needs to exist.

This is the catalogue from the specification. Each scenario records the
analysis facts that must be present before it can be generated -- a test is
never produced for a capability the application does not have.
"""

from __future__ import annotations

from dataclasses import dataclass

from webqa.tests.models import Priority, TestCategory


@dataclass(frozen=True)
class Scenario:
    """One kind of test WebQA knows how to build."""

    key: str
    name: str
    category: TestCategory
    priority: Priority
    #: What must be discovered in the analysis for this to be generated.
    requires: str
    description: str


SCENARIOS: tuple[Scenario, ...] = (
    # -- authentication ---------------------------------------------------
    Scenario("register", "Create account", TestCategory.AUTHENTICATION, Priority.HIGH,
             "a register route with a form", "Register a new account and reach a signed-in page"),
    Scenario("login", "Login", TestCategory.AUTHENTICATION, Priority.CRITICAL,
             "a login route with a form", "Sign in with valid credentials"),
    Scenario("invalid_credentials", "Invalid credentials", TestCategory.AUTHENTICATION,
             Priority.HIGH, "a login route with a form",
             "Rejected sign-in shows an error and does not create a session"),
    Scenario("logout", "Logout", TestCategory.AUTHENTICATION, Priority.HIGH,
             "a logout control or endpoint", "Sign out and confirm the session ends"),
    Scenario("forgot_password", "Forgot password", TestCategory.AUTHENTICATION, Priority.HIGH,
             "a forgot-password route with a form", "Request a password reset link"),
    Scenario("reset_password", "Reset password", TestCategory.AUTHENTICATION, Priority.MEDIUM,
             "a reset-password route with a form", "Complete a password reset"),
    Scenario("change_password", "Change password", TestCategory.AUTHENTICATION, Priority.MEDIUM,
             "a change-password route with a form", "Change the password of a signed-in user"),
    Scenario("protected_route", "Protected route requires a session", TestCategory.AUTHENTICATION,
             Priority.HIGH, "at least one guarded route",
             "A guarded route redirects when signed out"),

    # -- functional -------------------------------------------------------
    Scenario("create_resource", "Create resource", TestCategory.FUNCTIONAL, Priority.HIGH,
             "a POST call and a form on a route", "Create a record through the UI"),
    Scenario("read_resource", "Read resource", TestCategory.FUNCTIONAL, Priority.HIGH,
             "a GET call on a route", "Load a list or record and confirm it renders"),
    Scenario("update_resource", "Update resource", TestCategory.FUNCTIONAL, Priority.HIGH,
             "a PUT/PATCH call and a form", "Update a record through the UI"),
    Scenario("delete_resource", "Delete resource", TestCategory.FUNCTIONAL, Priority.MEDIUM,
             "a DELETE call and a control that triggers it", "Delete a record through the UI"),
    Scenario("file_upload", "File upload", TestCategory.FUNCTIONAL, Priority.MEDIUM,
             "a form with a file input", "Upload a file and confirm it is accepted"),
    Scenario("navigation", "Navigation", TestCategory.UI, Priority.MEDIUM,
             "two or more public routes", "Every public route renders cleanly"),

    # -- validation -------------------------------------------------------
    Scenario("empty_fields", "Empty required fields", TestCategory.VALIDATION, Priority.HIGH,
             "a form with required fields", "Submitting empty required fields is refused"),
    Scenario("invalid_email", "Invalid email", TestCategory.VALIDATION, Priority.MEDIUM,
             "a form with an email field", "A malformed email is refused"),
    Scenario("weak_password", "Weak password", TestCategory.VALIDATION, Priority.MEDIUM,
             "a password field with a minimum length", "A password below the minimum is refused"),
    Scenario("password_mismatch", "Password mismatch", TestCategory.VALIDATION, Priority.HIGH,
             "a form with password and confirmation fields",
             "Mismatched passwords are refused with a message"),
    Scenario("max_length", "Maximum length", TestCategory.VALIDATION, Priority.LOW,
             "a field with a maximum length", "Over-long input is refused or truncated"),

    # -- authorization ----------------------------------------------------
    Scenario("unauthenticated_access", "Unauthenticated access", TestCategory.AUTHORIZATION,
             Priority.CRITICAL, "at least one guarded route",
             "Guarded routes are not reachable while signed out"),
    Scenario("admin_route_access", "Non-admin access to an admin route",
             TestCategory.AUTHORIZATION, Priority.CRITICAL, "an admin route",
             "An admin route refuses a normal or anonymous visitor"),
    Scenario("admin_api_access", "Unauthenticated access to an admin API",
             TestCategory.AUTHORIZATION, Priority.CRITICAL, "an admin API endpoint",
             "An admin endpoint refuses an unauthenticated caller"),

    # -- error handling ---------------------------------------------------
    Scenario("not_found", "Unknown route", TestCategory.ERROR_HANDLING, Priority.MEDIUM,
             "a catch-all route or any routing", "An unknown URL shows a not-found page"),
    Scenario("api_error_surfaced", "API failure is surfaced", TestCategory.ERROR_HANDLING,
             Priority.HIGH, "a form whose submit call has no error handling",
             "A failing request produces a visible error, not a silent failure"),

    # -- UI ---------------------------------------------------------------
    Scenario("console_clean", "Route is free of console errors", TestCategory.UI, Priority.HIGH,
             "any route", "Loading a route logs no console errors"),
    Scenario("loading_state", "Loading state resolves", TestCategory.UI, Priority.MEDIUM,
             "a route whose component fetches on mount",
             "A loading indicator is replaced by content within the timeout"),
    Scenario("button_works", "Control responds", TestCategory.UI, Priority.MEDIUM,
             "a button bound to a handler", "Clicking a control does something observable"),
    Scenario("broken_links", "Links resolve", TestCategory.UI, Priority.LOW,
             "internal links", "Internal links lead to a route that renders"),
)

SCENARIOS_BY_KEY: dict[str, Scenario] = {s.key: s for s in SCENARIOS}


def scenarios_for(category: TestCategory) -> list[Scenario]:
    return [s for s in SCENARIOS if s.category is category]


#: Display order for categories in output.
CATEGORY_ORDER: tuple[TestCategory, ...] = (
    TestCategory.AUTHENTICATION,
    TestCategory.AUTHORIZATION,
    TestCategory.FUNCTIONAL,
    TestCategory.VALIDATION,
    TestCategory.ERROR_HANDLING,
    TestCategory.UI,
)
