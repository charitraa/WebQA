"""Component analyzer."""

from __future__ import annotations

from webqa.analyzer.components import ComponentAnalyzer


def analyze(context, parse, source: str, filename: str = "src/Comp.tsx"):
    return {c.name: c for c in ComponentAnalyzer(context)._analyze_file(parse(source, filename))}


def test_function_component_details(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        import { useState, useEffect } from "react";
        export default function LoginPage({ redirectTo, onSuccess }) {
          const [email, setEmail] = useState("");
          useEffect(() => {}, []);
          const handleSubmit = async (e) => {};
          return <form onSubmit={handleSubmit}><Banner /></form>;
        }
        """,
        "src/pages/LoginPage.tsx",
    )
    component = components["LoginPage"]
    assert component.kind == "page"
    assert component.is_default_export and component.is_exported
    assert [h.name for h in component.hooks] == ["useState", "useEffect"]
    assert {p.name for p in component.props} == {"redirectTo", "onSuccess"}
    assert component.event_handlers == ["handleSubmit"]
    assert component.renders == ["Banner"]
    assert component.renders_form


def test_arrow_component_is_found(empty_context, parse) -> None:
    components = analyze(empty_context, parse, "export const Spinner = () => <div />;")
    assert components["Spinner"].is_exported
    assert components["Spinner"].kind == "component"


def test_non_jsx_function_is_not_a_component(empty_context, parse) -> None:
    components = analyze(empty_context, parse, "export const Total = () => 42;")
    assert components == {}


def test_lowercase_function_is_not_a_component(empty_context, parse) -> None:
    components = analyze(empty_context, parse, "export const render = () => <div />;")
    assert components == {}


def test_memo_and_forward_ref_are_unwrapped(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        const Card = memo(({ title }) => <div>{title}</div>);
        const Input = forwardRef((props, ref) => <input ref={ref} />);
        """,
    )
    assert "Card" in components and "Input" in components


def test_class_component_is_found(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        export class Legacy extends React.Component {
          render() { return <div />; }
        }
        """,
    )
    assert "Legacy" in components


def test_default_export_of_identifier(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        function Page() { return <div />; }
        export default Page;
        """,
    )
    assert components["Page"].is_default_export


def test_helper_in_pages_dir_is_not_a_page(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        export default function Login() { return <form><input /></form>; }
        export const Hint = () => <p>hint</p>;
        """,
        "src/pages/Login.tsx",
    )
    assert components["Login"].kind == "page"
    assert components["Hint"].kind == "component"


def test_provider_layout_and_hoc_classification(empty_context, parse) -> None:
    components = analyze(
        empty_context,
        parse,
        """
        export const AuthProvider = ({ children }) => <Ctx.Provider>{children}</Ctx.Provider>;
        export const AppLayout = () => <div><Outlet /></div>;
        export const withAuth = (C) => () => <C />;
        """,
    )
    assert components["AuthProvider"].kind == "context-provider"
    assert components["AppLayout"].kind == "layout"
    assert components["withAuth"].kind == "hoc"
