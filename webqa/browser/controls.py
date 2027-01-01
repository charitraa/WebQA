"""Finding every control a person could use on the page right now.

The source says which buttons exist; only the rendered page says which of them
are on screen, what they are called, and which dialog they sit in. This module
reads that, and replaces the few browser features that would stop an automated
run dead: native prompts, file choosers, print, and new windows.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Attribute used to address a control between reading the page and using it.
MARK = "data-webqa-control"

#: Installed after each page load. Every replacement records what was asked
#: for, so "this button opens a file chooser" is still an observation.
INSTALL = r"""
() => {
    if (window.__webqa) return;
    const calls = [];
    const note = (kind, text) => calls.push({kind, text: String(text ?? '').slice(0, 200)});
    window.__webqa = {calls};
    window.confirm = (text) => { note('confirm', text); return true; };
    window.alert = (text) => { note('alert', text); };
    window.prompt = (text) => { note('prompt', text); return 'WebQA'; };
    window.print = () => note('print');
    window.open = (url) => {
        note('window', url);
        return {closed: false, focus() {}, close() {}, postMessage() {}, location: {href: ''},
                document: {write() {}, close() {}}, print() {}, addEventListener() {}};
    };
    const click = HTMLElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
        if (this.hasAttribute('download')) { note('download', this.download || this.href); return; }
        if (this.target === '_blank') { note('window', this.href); return; }
        return click.call(this);
    };
    HTMLInputElement.prototype.click = function () {
        if (this.type === 'file') { note('file chooser', this.accept); return; }
        return click.call(this);
    };
    document.addEventListener('click', (event) => {
        const path = event.composedPath();
        if (path.some((el) => el instanceof HTMLInputElement && el.type === 'file')) {
            note('file chooser');
            event.preventDefault();
            return;
        }
        const link = path.find((el) => el instanceof HTMLAnchorElement && el.href);
        if (!link) return;
        if (link.hasAttribute('download')) note('download', link.href);
        else if (link.target === '_blank') note('window', link.href);
        else if (link.origin !== location.origin) note('leaves the app', link.href);
        else return;
        event.preventDefault();
    }, true);
    if (navigator.clipboard) {
        try {
            navigator.clipboard.writeText = () => {
                note('clipboard');
                return Promise.resolve();
            };
        } catch (e) { /* read-only in this browser */ }
    }
}
"""

_SCAN = r"""
(mark) => {
    const SEMANTIC = 'button, a[href], input, select, textarea, summary, [contenteditable="true"],'
        + '[role=button], [role=link], [role=tab], [role=checkbox], [role=switch], [role=radio],'
        + '[role=combobox], [role=menuitem], [role=menuitemcheckbox], [role=menuitemradio],'
        + '[role=option], [role=slider]';
    const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
    const shown = (el) => {
        const box = el.getBoundingClientRect();
        if (box.width < 2 || box.height < 2) return false;
        const style = getComputedStyle(el);
        return style.visibility === 'visible' && style.pointerEvents !== 'none'
            && !el.closest('[aria-hidden="true"], [inert]');
    };
    const className = (el) => typeof el.className === 'string' ? el.className : '';

    // -- the topmost dialog, menu or custom overlay, if one is open --------
    const overlays = [...document.querySelectorAll(
        'dialog[open], [role=dialog], [role=alertdialog], [role=menu], [role=listbox]')]
        .filter((el) => shown(el) && !el.closest('nav, aside'));
    for (const el of document.querySelectorAll('body *')) {
        const style = getComputedStyle(el);
        if (style.position !== 'fixed' || !shown(el)) continue;
        const box = el.getBoundingClientRect();
        const covers = box.width >= innerWidth * 0.9 && box.height >= innerHeight * 0.9;
        if (covers && el.querySelector(SEMANTIC) && !el.contains(document.querySelector('main')))
            overlays.push(el);
    }
    const depth = (el) => {
        let top = 0;
        for (let n = el; n && n !== document.body; n = n.parentElement)
            top = Math.max(top, parseInt(getComputedStyle(n).zIndex) || 0);
        return top;
    };
    overlays.sort((a, b) => depth(a) - depth(b)
        || (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
    const layer = overlays[overlays.length - 1] || null;
    let layerName = '';
    if (layer) {
        const by = layer.getAttribute('aria-labelledby');
        const heading = (by && document.getElementById(by))
            || layer.querySelector('h1, h2, h3, h4, [role=heading]');
        const role = layer.getAttribute('role');
        layerName = clean(layer.getAttribute('aria-label') || heading?.textContent).slice(0, 60)
            || (role === 'menu' ? 'menu' : role === 'listbox' ? 'list' : 'dialog');
    }

    const label = (el) => {
        const by = el.getAttribute('aria-labelledby');
        const named = by && by.split(/\s+/)
            .map((id) => document.getElementById(id)?.textContent).join(' ');
        const field = /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName);
        const tied = field && el.labels && el.labels.length ? el.labels[0].innerText : '';
        // A label beside a field, not tied to it, is a common habit. It counts
        // when it comes right before the field, or the two share a wrapper.
        let near = '';
        if (field && !tied) {
            const previous = el.previousElementSibling;
            if (previous?.matches('label')) near = previous.innerText;
            for (let n = el.parentElement, i = 0; !near && n && i < 3; n = n.parentElement, i++) {
                if (n.querySelectorAll('input, select, textarea').length > 1) break;
                near = n.querySelector('label')?.innerText || '';
            }
        }
        const pressed = el.tagName === 'INPUT' && /^(submit|button|reset)$/.test(el.type);
        const value = pressed ? el.value : '';
        const text = field ? '' : el.innerText;
        const image = el.querySelector?.('img[alt]')?.alt;
        const icon = [...(el.querySelectorAll?.('svg, i') || [])]
            .flatMap((s) => (s.getAttribute('class') || '').split(/\s+/))
            .find((c) => /^(lucide|fa|bi|icon|mdi|ti)-[a-z]/.test(c));
        return clean(el.getAttribute('aria-label') || clean(named) || tied || value || text || near
            || el.getAttribute('title') || el.getAttribute('placeholder') || image
            || el.getAttribute('name') || (icon ? icon.replace(/^[a-z]+-/, '') + ' icon' : ''))
            .slice(0, 80);
    };

    // Which repeated item (table row, card) a control belongs to.
    const itemOf = (el) => {
        for (let n = el, i = 0; i < 9; n = n.parentElement, i++) {
            if (!n || n === layer || n === document.body) break;
            if (n.matches('tr, li, article, [role=row], [role=listitem]')) return n;
            const parent = n.parentElement;
            if (i && parent && className(n)) {
                const twins = [...parent.children].filter(
                    (c) => c.tagName === n.tagName && className(c) === className(n));
                if (twins.length > 1 && clean(n.innerText).length > clean(el.innerText).length)
                    return n;
            }
        }
        return null;
    };
    const shape = (el) => {
        const out = [];
        for (let n = el; n && n !== layer && n !== document.body; n = n.parentElement)
            if (out.length < 7) out.push(n.tagName.toLowerCase());
        return out.join('<');
    };

    for (const old of document.querySelectorAll(`[${mark}]`)) old.removeAttribute(mark);
    const found = new Set();
    const root = layer || document.body;
    for (const el of root.querySelectorAll('*')) {
        if (el.matches(SEMANTIC)) { found.add(el); continue; }
        // Clickable elements that are not buttons: the pointer gives them away.
        if (getComputedStyle(el).cursor !== 'pointer' || el.matches('label, option')) continue;
        if (el.closest('svg') && !el.matches('svg')) continue;
        if (getComputedStyle(el.parentElement).cursor === 'pointer') continue;
        if (el.querySelector('input, select, textarea, a[href], button')) continue;
        found.add(el);
    }

    const main = document.querySelector('main, [role=main]');
    const out = [];
    let id = 0;
    for (const el of found) {
        const type = (el.getAttribute('type') || '').toLowerCase();
        const isFile = el.tagName === 'INPUT' && type === 'file';
        if (type === 'hidden' || (!isFile && !shown(el))) continue;
        if (el.parentElement?.closest('button, a[href], [role=button], [role=option]')) continue;
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') {
            out.push({id: -1, disabled: true, label: label(el), layer: layerName});
            continue;
        }
        el.setAttribute(mark, String(++id));
        const item = itemOf(el);
        const form = el.closest('form');
        const checked = el.checked ?? (el.getAttribute('aria-checked') === 'true');
        out.push({
            id, disabled: false, tag: el.tagName.toLowerCase(), type,
            role: el.getAttribute('role') || '', label: label(el), layer: layerName,
            layer_role: layer?.getAttribute('role') || '',
            shape: shape(el),
            item: item ? clean(item.innerText).slice(0, 400) : '',
            layer_text: layer ? clean(layer.innerText).slice(0, 2000) : '',
            in_form: !!form,
            form: form ? [...document.forms].indexOf(form) : -1,
            shared: !layer && (main ? !main.contains(el) : !!el.closest('nav, aside, header')),
            href: el.tagName === 'A' ? el.href : '',
            external: el.tagName === 'A' && el.origin !== location.origin,
            value: isFile ? '' : String(el.value ?? '').slice(0, 200),
            checked: !!checked,
            required: !!el.required, readonly: !!el.readOnly,
            placeholder: el.getAttribute('placeholder') || '', name: el.getAttribute('name') || '',
            min: el.min || '', max: el.max || '', multiple: !!el.multiple,
            accept: el.getAttribute('accept') || '',
            current: el.getAttribute('aria-selected') === 'true'
                || el.getAttribute('data-state') === 'active',
            options: el.tagName === 'SELECT'
                ? [...el.options].filter((o) => !o.disabled).map((o) => o.value) : [],
        });
    }
    return {controls: out, layer: layerName,
            path: (location.pathname.replace(/\/+$/, '') || '/')
                + (/^#!?\//.test(location.hash)
                    ? location.hash.split('?')[0].replace(/([^#!])\/+$/, '$1') : ''),
            subject: [...document.querySelectorAll('h1, h2, form input, form textarea')]
                .filter((el) => el.type !== 'password' && el.type !== 'search')
                .map((el) => el.value ?? el.innerText).join('\n').slice(0, 4000),
            crashed: !!document.querySelector(
                'vite-error-overlay, nextjs-portal [data-nextjs-dialog]')
                || !clean(document.body.innerText),
            // A page may mention 404; a page that is one says so in its heading.
            missing: /\b404\b|not found/i.test([document.title,
                ...[...document.querySelectorAll('h1, h2, h3')].map((el) => el.innerText)]
                .join('\n'))
                || /page (was |could )?not (be )?found|page (does not|doesn.t) exist/i
                    .test(clean(document.body.innerText).slice(0, 3000))};
}
"""

#: A fingerprint of everything visible or stored, to tell whether a click did
#: anything at all.
_DIGEST = r"""
(mark) => {
    let text = document.documentElement.outerHTML.replace(new RegExp(` ${mark}="\\d+"`, 'g'), '');
    for (const el of document.querySelectorAll('input, select, textarea'))
        text += '|' + el.value + el.checked;
    text += location.href + Math.round(scrollY) + JSON.stringify({...localStorage});
    let hash = 0;
    for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) | 0;
    return hash;
}
"""

_TAKE_CALLS = "() => window.__webqa ? window.__webqa.calls.splice(0) : []"


@dataclass
class Control:
    """One thing on the page a person could use."""

    id: int
    label: str
    tag: str = ""
    type: str = ""
    role: str = ""
    #: The open dialog or menu it sits in; empty for the page itself.
    layer: str = ""
    layer_role: str = ""
    layer_text: str = ""
    shape: str = ""
    #: Text of the table row or card it belongs to.
    item: str = ""
    in_form: bool = False
    form: int = -1
    #: Part of the frame around every page: navigation, header, sidebar.
    shared: bool = False
    href: str = ""
    external: bool = False
    value: str = ""
    checked: bool = False
    required: bool = False
    readonly: bool = False
    placeholder: str = ""
    name: str = ""
    min: str = ""
    max: str = ""
    multiple: bool = False
    accept: str = ""
    current: bool = False
    options: list[str] = field(default_factory=list)
    disabled: bool = False

    @property
    def selector(self) -> str:
        return f'[{MARK}="{self.id}"]'

    @property
    def is_field(self) -> bool:
        """Takes a value, rather than being pressed."""
        if self.tag in {"select", "textarea"}:
            return True
        return self.tag == "input" and self.type not in {"submit", "button", "reset", "image"}

    @property
    def is_toggle(self) -> bool:
        return self.type in {"checkbox", "radio"} or self.role in {"checkbox", "switch", "radio"}

    def describe(self) -> str:
        kind = (
            "field" if self.is_field and not self.is_toggle
            else "link" if self.tag == "a"
            else self.role or ("checkbox" if self.is_toggle else "button")
        )
        name = f'"{self.label}"' if self.label else "(no name)"
        where = f' in "{self.layer}"' if self.layer else ""
        return f"{kind} {name}{where}"


@dataclass
class Screen:
    """Every control available at one moment."""

    controls: list[Control]
    disabled: list[str]
    layer: str
    path: str
    crashed: bool
    #: The app is showing its own "page not found" page.
    missing: bool = False
    #: Headings and form values, which say whose record the page shows.
    subject: str = ""


def install(page) -> None:
    page.evaluate(INSTALL)


def scan(page) -> Screen:
    raw = page.evaluate(_SCAN, MARK)
    return Screen(
        controls=[Control(**c) for c in raw["controls"] if not c["disabled"]],
        disabled=[c["label"] for c in raw["controls"] if c["disabled"]],
        layer=raw["layer"],
        path=raw["path"],
        crashed=raw["crashed"],
        missing=raw["missing"],
        subject=raw["subject"],
    )


def digest(page) -> int:
    return page.evaluate(_DIGEST, MARK)


def take_calls(page) -> list[dict]:
    """Prompts, downloads and the like asked for since the last call."""
    return page.evaluate(_TAKE_CALLS) or []
