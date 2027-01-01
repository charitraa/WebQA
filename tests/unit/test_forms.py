"""Form analyzer."""

from __future__ import annotations

from webqa.analyzer.forms import FormAnalyzer
from webqa.analyzer.models import Confidence

REGISTER = """
import { z } from "zod";
export default function Register() {
  const handleSubmit = (e) => {};
  return (
    <form onSubmit={handleSubmit}>
      <label htmlFor="email">Email address</label>
      <input id="email" name="email" type="email" required placeholder="you@example.com" />
      <label>Password <input name="password" type="password" minLength={8} required /></label>
      <textarea name="bio" placeholder="About you" />
      <select name="role"><option value="user">User</option><option value="admin">Admin</option></select>
      <input name="avatar" type="file" />
      <input name="csrf" type="hidden" value="x" />
      <button type="submit">Create account</button>
    </form>
  );
}
"""


def analyze(context, parse, source: str, filename: str = "src/pages/Register.tsx"):
    return FormAnalyzer(context)._analyze_file(parse(source, filename))


def test_form_element_is_extracted(empty_context, parse) -> None:
    form = analyze(empty_context, parse, REGISTER)[0]
    assert form.component == "Register"
    assert form.submit_handler == "handleSubmit"
    assert form.submit_label == "Create account"
    assert form.declaration == "form-element"
    assert form.confidence is Confidence.CONFIRMED
    assert form.has_file_upload
    assert form.validation_libraries == ["zod"]


def test_fields_resolve_accessible_names(empty_context, parse) -> None:
    fields = {f.name: f for f in analyze(empty_context, parse, REGISTER)[0].fields}
    assert fields["email"].label == "Email address"
    assert fields["email"].placeholder == "you@example.com"
    assert fields["email"].validation.required
    assert fields["password"].label == "Password"  # label wraps the input
    assert fields["password"].validation.min_length == 8
    assert fields["bio"].input_type == "textarea"
    assert fields["role"].options == ["User", "Admin"]
    assert fields["avatar"].input_type == "file"


def test_hidden_and_submit_inputs_are_not_fields(empty_context, parse) -> None:
    names = {f.name for f in analyze(empty_context, parse, REGISTER)[0].fields}
    assert "csrf" not in names


def test_input_cluster_without_form_tag(empty_context, parse) -> None:
    forms = analyze(
        empty_context,
        parse,
        """
        export function QuickSearch() {
          const onSearch = () => {};
          return <div><input name="q" placeholder="Search" /><button onClick={onSearch}>Search</button></div>;
        }
        """,
        "src/components/QuickSearch.tsx",
    )
    assert len(forms) == 1
    assert forms[0].declaration == "input-cluster"
    assert forms[0].confidence is Confidence.LIKELY
    assert forms[0].submit_handler == "onSearch"


def test_component_inputs_from_a_ui_kit(empty_context, parse) -> None:
    forms = analyze(
        empty_context,
        parse,
        """
        export function Settings() {
          const save = () => {};
          return (
            <form onSubmit={save}>
              <TextField name="displayName" label="Display name" required />
              <Checkbox name="notify" label="Email me" />
              <button type="submit">Save</button>
            </form>
          );
        }
        """,
        "src/pages/Settings.tsx",
    )
    fields = {f.name: f for f in forms[0].fields}
    assert fields["displayName"].label == "Display name"
    assert fields["displayName"].element == "custom"
    assert fields["notify"].input_type == "checkbox"


def test_field_without_inputs_produces_no_form(empty_context, parse) -> None:
    assert analyze(empty_context, parse, "export const Empty = () => <form><p>hi</p></form>;") == []


def test_test_id_is_captured(empty_context, parse) -> None:
    forms = analyze(
        empty_context,
        parse,
        """
        export const Login = () => (
          <form onSubmit={go}>
            <input name="email" data-testid="email-input" />
            <button type="submit">Go</button>
          </form>
        );
        """,
    )
    assert forms[0].fields[0].test_id == "email-input"


def test_login_form_with_busy_label_and_password_reveal() -> None:
    """Only one branch of a conditional is ever on screen."""
    from webqa.analyzer.forms import _build_field, _submit_label
    from webqa.analyzer.tsparse import JSX_ELEMENT_TYPES, iter_nodes, parse_text, read_jsx_tag

    def label_of(body: str) -> str | None:
        parsed = parse_text(f'const A = () => <button type="submit">{body}</button>;')
        return _submit_label(parsed.root, parsed)

    assert label_of("{busy ? <><Spin/> Signing in...</> : <>Sign In <Arrow/></>}") == "Sign In"
    assert label_of("{!busy ? <>Sign In</> : <>Signing in...</>}") == "Sign In"
    assert label_of("Save {busy ? <b>now</b> : null}") == "Save now"

    parsed = parse_text('const A = () => <input type={show ? "text" : "password"} placeholder="x" />;')
    node = next(iter_nodes(parsed.root, JSX_ELEMENT_TYPES))
    field = _build_field(read_jsx_tag(node, parsed), parsed, {}, [])
    assert field is not None and field.input_type == "password"
