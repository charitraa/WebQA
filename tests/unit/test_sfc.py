"""Single-file components: ``.vue`` and ``.svelte``.

The load-bearing property of the SFC pipeline is that masking one region of a
file preserves the positions of the others, so a source reference produced from
a masked parse points at the right line of the real file. Most of these tests
exist to hold that property down.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.markup import inner_text, iter_tags
from webqa.analyzer.sfc import markup_source, split_sfc
from webqa.analyzer.templates import SFCAnalyzer, component_name

LOGIN_VUE = """<template>
  <main>
    <h1>Sign in</h1>
    <form @submit.prevent="onSubmit" data-testid="login-form">
      <label for="email">Email address</label>
      <input id="email" v-model="email" name="email" type="email" required />
      <label for="password">Password</label>
      <input id="password" v-model.trim="password" name="password" type="password" minlength="8" />
      <button type="submit" :disabled="busy">Sign in</button>
    </form>
    <router-link to="/register">Create an account</router-link>
    <button @click="reset" type="button">Clear</button>
  </main>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { login } from '../api/client'

const email = ref('')
const password = ref('')
const busy = ref(false)

async function onSubmit() {
  await login(email.value, password.value)
}
function reset() { email.value = '' }
</script>

<style scoped>
main { display: grid }
</style>
"""

LOGIN_SVELTE = """<script lang="ts">
  import { login } from '$lib/api'
  let email = ''
  let password = ''
  let busy = false

  async function submit() {
    await login(email, password)
  }
</script>

<form on:submit|preventDefault={submit} data-testid="login-form">
  <label for="email">Email address</label>
  <input id="email" bind:value={email} name="email" type="email" required />
  <label for="password">Password</label>
  <input id="password" bind:value={password} name="password" type="password" minlength="8" />
  {#if busy}
    <p>Signing in...</p>
  {:else}
    <button type="submit" disabled={busy}>Sign in</button>
  {/if}
</form>
<a href="/register">Create an account</a>

<style>form { display: grid }</style>
"""


# -- masking preserves positions ------------------------------------------


@pytest.mark.parametrize(
    ("source", "suffix"), [(LOGIN_VUE, ".vue"), (LOGIN_SVELTE, ".svelte")]
)
def test_masking_preserves_the_length_of_the_file(source, suffix) -> None:
    raw = source.encode("utf-8")
    document = split_sfc(raw, suffix)
    assert len(document.script_source()) == len(raw)
    assert len(markup_source(raw, suffix)) == len(raw)


@pytest.mark.parametrize(
    ("source", "suffix"), [(LOGIN_VUE, ".vue"), (LOGIN_SVELTE, ".svelte")]
)
def test_masking_preserves_line_numbers(source, suffix) -> None:
    """Every line keeps its index, which is what source references depend on."""
    raw = source.encode("utf-8")
    original = source.splitlines()
    for masked in (split_sfc(raw, suffix).script_source(), markup_source(raw, suffix)):
        lines = masked.decode("utf-8").splitlines()
        assert len(lines) == len(original)
        for index, line in enumerate(lines):
            # A line is either kept verbatim or blanked -- never shifted.
            assert line == original[index] or not line.strip()


def test_masking_survives_multibyte_characters() -> None:
    """Masking byte-wise, not character-wise, is what keeps offsets aligned."""
    source = '<template><button>Se connecter — Über</button></template>\n<script>const a = 1</script>\n'
    raw = source.encode("utf-8")
    assert len(raw) > len(source)  # there really are multi-byte characters

    document = split_sfc(raw, ".vue")
    assert len(document.script_source()) == len(raw)
    assert b"const a = 1" in document.script_source()
    tags = list(iter_tags(markup_source(raw, ".vue")))
    button = next(t for t in tags if t.name == "button")
    assert inner_text(markup_source(raw, ".vue"), button) == "Se connecter — Über"


def test_script_and_markup_never_leak_into_each_other() -> None:
    raw = LOGIN_VUE.encode("utf-8")
    script = split_sfc(raw, ".vue").script_source()
    markup = markup_source(raw, ".vue")

    assert b"async function onSubmit" in script
    assert b"<button" not in script
    assert b"<button" in markup
    assert b"async function onSubmit" not in markup
    # A style block is neither, and must not reach either parser.
    assert b"display: grid" not in script
    assert b"display: grid" not in markup


def test_a_nested_template_does_not_end_the_outer_one() -> None:
    source = b"""<template>
  <div>
    <template v-if="ready"><span>inner</span></template>
    <button>after</button>
  </div>
</template>
<script>const x = 1</script>
"""
    markup = markup_source(source, ".vue")
    names = [t.name for t in iter_tags(markup)]
    assert "button" in names, "content after a nested </template> was lost"


def test_a_component_with_no_script_is_not_a_parse_error(write_project, project_context) -> None:
    root = write_project({"src/Banner.vue": "<template><p>Hello</p></template>\n"})
    context = project_context(root)
    assert sum(1 for _ in context.index.parsed_js()) == 0
    assert context.index.stats.parse_errors == 0


# -- markup scanning ------------------------------------------------------


def test_vue_directives_are_normalised() -> None:
    markup = markup_source(LOGIN_VUE.encode("utf-8"), ".vue")
    tags = {t.name: t for t in iter_tags(markup)}

    form = tags["form"]
    assert form.event("submit") == "onSubmit"
    assert form.attr("submit").modifiers == ["prevent"]
    assert form.static("data-testid") == "login-form"

    email = next(t for t in iter_tags(markup) if t.static("name") == "email")
    assert email.model().value == "email"
    assert email.static("type") == "email"
    assert email.attr("required") is not None


def test_svelte_directives_are_normalised() -> None:
    markup = markup_source(LOGIN_SVELTE.encode("utf-8"), ".svelte")
    tags = {t.name: t for t in iter_tags(markup)}

    form = tags["form"]
    assert form.event("submit") == "submit"
    assert form.attr("submit").modifiers == ["preventDefault"]

    email = next(t for t in iter_tags(markup) if t.static("name") == "email")
    assert email.model().value == "email"
    # `disabled={busy}` is a bound expression, not the literal string "busy".
    button = tags["button"]
    assert button.bound("disabled") == "busy"
    assert button.static("disabled") is None


def test_an_interpolated_label_is_not_reported_as_text() -> None:
    """A label WebQA cannot resolve is no label, not a made-up one."""
    source = b"<template><button>{{ t('signIn') }}</button></template>"
    markup = markup_source(source, ".vue")
    button = next(iter_tags(markup))
    assert inner_text(markup, button) is None


def test_svelte_control_blocks_are_not_mistaken_for_content() -> None:
    markup = markup_source(LOGIN_SVELTE.encode("utf-8"), ".svelte")
    button = next(t for t in iter_tags(markup) if t.name == "button")
    assert inner_text(markup, button) == "Sign in"


# -- the analyzer ---------------------------------------------------------


def analyze(write_project, project_context, files):
    root = write_project(files)
    return SFCAnalyzer(project_context(root)).analyze()


def test_vue_component_form_and_elements(write_project, project_context) -> None:
    result = analyze(write_project, project_context, {"src/views/Login.vue": LOGIN_VUE})

    component = result.components[0]
    assert component.name == "Login"
    assert component.kind == "page"
    assert component.renders_form
    assert set(component.event_handlers) == {"onSubmit", "reset"}

    form = result.forms[0]
    assert form.component == "Login"
    assert form.submit_handler == "onSubmit"
    assert form.submit_label == "Sign in"
    assert [f.name for f in form.fields] == ["email", "password"]

    email, password = form.fields
    assert email.label == "Email address"
    assert email.input_type == "email"
    assert email.validation.required
    assert password.validation.min_length == 8
    assert not password.validation.required

    kinds = {(e.kind, e.label) for e in result.elements}
    assert ("submit", "Sign in") in kinds
    assert ("link", "Create an account") in kinds
    assert ("button", "Clear") in kinds


def test_svelte_component_form_and_elements(write_project, project_context) -> None:
    result = analyze(
        write_project, project_context, {"src/routes/login/+page.svelte": LOGIN_SVELTE}
    )

    component = result.components[0]
    assert component.name == "LoginPage"
    assert component.renders_form

    form = result.forms[0]
    assert form.submit_handler == "submit"
    assert [f.name for f in form.fields] == ["email", "password"]

    element = next(e for e in result.elements if e.kind == "submit")
    assert element.label == "Sign in"
    assert element.disabled_expression == "busy"


def test_source_references_point_at_the_real_line(write_project, project_context) -> None:
    result = analyze(write_project, project_context, {"src/views/Login.vue": LOGIN_VUE})
    lines = LOGIN_VUE.splitlines()

    for element in result.elements:
        assert element.source.file == "src/views/Login.vue"
        text = lines[element.source.line - 1]
        assert "<" in text, f"line {element.source.line} is not markup: {text!r}"

    form = result.forms[0]
    assert "<form" in lines[form.source.line - 1]


def test_a_bound_field_name_falls_back_to_the_bound_variable(
    write_project, project_context
) -> None:
    """A control with no `name` is still fillable; the template names it."""
    result = analyze(
        write_project,
        project_context,
        {"src/Search.vue": '<template><form><input v-model="query" /></form></template>'},
    )
    assert [f.name for f in result.forms[0].fields] == ["query"]


def test_select_options_are_read_when_literal(write_project, project_context) -> None:
    result = analyze(
        write_project,
        project_context,
        {
            "src/Plan.vue": """<template>
  <form>
    <select v-model="plan" name="plan">
      <option value="free">Free</option>
      <option value="pro">Pro</option>
    </select>
  </form>
</template>"""
        },
    )
    field = result.forms[0].fields[0]
    assert field.input_type == "select"
    assert field.options == ["Free", "Pro"]


def test_a_v_for_option_list_yields_no_invented_options(
    write_project, project_context
) -> None:
    result = analyze(
        write_project,
        project_context,
        {
            "src/Plan.vue": """<template>
  <form>
    <select v-model="plan" name="plan">
      <option v-for="p in plans" :key="p.id" :value="p.id">{{ p.label }}</option>
    </select>
  </form>
</template>"""
        },
    )
    assert result.forms[0].fields[0].options == []


def test_hidden_and_submit_inputs_are_not_fields(write_project, project_context) -> None:
    result = analyze(
        write_project,
        project_context,
        {
            "src/F.vue": """<template>
  <form>
    <input type="hidden" name="csrf" />
    <input type="text" name="q" />
    <input type="submit" value="Go" />
  </form>
</template>"""
        },
    )
    assert [f.name for f in result.forms[0].fields] == ["q"]


# -- naming ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/views/Login.vue", "Login"),
        ("src/lib/Card.svelte", "Card"),
        ("src/routes/+page.svelte", "RootPage"),
        ("src/routes/login/+page.svelte", "LoginPage"),
        ("src/routes/posts/[id]/+page.svelte", "PostsIdPage"),
        ("src/routes/(app)/profile/+layout.svelte", "ProfileLayout"),
        ("src/routes/blog/[...rest]/+page.svelte", "BlogRestPage"),
    ],
)
def test_component_names(path, expected) -> None:
    assert component_name(path) == expected


def test_sfc_scripts_reach_the_javascript_analyzers(write_project, project_context) -> None:
    """An API call inside a .vue script is found, at its real line."""
    root = write_project({"src/views/Login.vue": LOGIN_VUE})
    context = project_context(root)
    parsed = list(context.index.parsed_js())
    assert len(parsed) == 1
    assert parsed[0].rel_path == "src/views/Login.vue"

    source = parsed[0].source.decode("utf-8")
    line = source.splitlines().index("  await login(email.value, password.value)")
    assert LOGIN_VUE.splitlines()[line] == "  await login(email.value, password.value)"


def test_a_broken_component_warns_rather_than_aborting(
    write_project, project_context
) -> None:
    root = write_project(
        {
            "src/Good.vue": "<template><button>OK</button></template>",
            "src/Broken.vue": "<template><form><input name='a'",
        }
    )
    result = SFCAnalyzer(project_context(root)).analyze()
    assert any(c.name == "Good" for c in result.components)


def test_path_helpers_handle_a_file_outside_any_routes_dir() -> None:
    assert component_name(str(Path("components") / "Nav.svelte")) == "Nav"
