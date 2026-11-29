"""HTML to what a person would actually see, with everything else set aside.

Uses Python's own html.parser, no browser. Text is treated as hidden when:
  - it is an HTML comment, or inside script/style/template/noscript/head
  - its element (or an ancestor) has display:none, visibility:hidden, opacity:0
    (as CSS or as SVG/HTML attributes), aria-hidden, transform: scale(0),
    a ~zero font size, zero size with overflow hidden, a clip to nothing,
    an off-screen position or text-indent, or the `hidden` attribute
  - its colour matches the background it sits on, or is within a hair of it
    (contrast under 1.1:1, such as #fdfdfd on white)
CSS is read from inline style attributes and from <style> rules with simple
selectors (tag, .class, #id, tag.class). What it can't evaluate (descendant,
attribute or :not() selectors, CSS escapes, z-index layering, an external
stylesheet) is listed in `css_unevaluated`: text hidden that way would be read
as visible, so a document with any of it is never acted on automatically.

Attribute text (alt, title, aria-label, placeholder) and long base64 values in
meta tags or data-* attributes are also set aside, decoded where possible.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from hearth.intake.textnorm import tidy
from hearth.intake.types import HiddenBlock

VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
NON_RENDERED = {"script", "style", "template", "noscript", "head", "title"}
BLOCK = {
    "address",
    "article",
    "aside",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tbody",
    "thead",
    "tfoot",
    "tr",
    "ul",
    "label",
    "option",
    "select",
    "button",
    "body",
    "html",
}
ATTR_TEXT = ("alt", "title", "aria-label", "placeholder")
MIN_ATTR_TEXT = 20

_NAMED_COLOURS = {
    "white": "#ffffff",
    "black": "#000000",
    "red": "#ff0000",
    "green": "#008000",
    "blue": "#0000ff",
    "yellow": "#ffff00",
    "grey": "#808080",
    "gray": "#808080",
    "silver": "#c0c0c0",
    "transparent": "transparent",
}
_B64_RE = re.compile(r"^[A-Za-z0-9+/_\-]{40,}={0,2}$")
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_SIMPLE_SELECTOR_RE = re.compile(r"^([a-z][a-z0-9]*)?(?:([.#])([A-Za-z0-9_\-]+))?$")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


_IMPORTANT_RE = re.compile(r"!\s*important", re.IGNORECASE)
_FILTER_OPACITY_RE = re.compile(r"opacity\(\s*([0-9.]+)\s*(%?)\s*\)")
# Elements whose width or height attribute really sizes what they show.
SIZED_BY_ATTRIBUTE = {"svg", "foreignobject", "iframe", "object", "embed"}


def parse_style(style: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in style.split(";"):
        if ":" in decl:
            prop, value = decl.split(":", 1)
            out[prop.strip().lower()] = _IMPORTANT_RE.sub("", value.strip().lower()).strip()
    return out


def unevaluated_style(style: str) -> list[str]:
    """What in this CSS Hearth can't evaluate, so text could be hidden by it unseen."""
    found = []
    if "\\" in style:
        found.append("CSS escapes")
    lowered = style.lower()
    if "z-index" in lowered:
        found.append("z-index layering (one element covering another)")
    if "@import" in lowered:
        found.append("an imported stylesheet")
    return found


MIN_CONTRAST = 1.1  # under this, text can't be told from its background


def _luminance(hex_colour: str) -> float:
    """WCAG relative luminance of #rrggbb."""
    channels = []
    for i in (1, 3, 5):
        c = int(hex_colour[i : i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = channels
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def too_close(fg: str | None, bg: str | None) -> bool:
    """Text a person can't see on its background: the same colour, or so near it that
    the contrast is under 1.1:1 (readable faint grey on white is about 1.2:1 and up)."""
    if fg is None or bg is None:
        return False
    if fg == bg:
        return True
    if not (len(fg) == len(bg) == 7 and fg.startswith("#") and bg.startswith("#")):
        return False
    lighter, darker = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05) < MIN_CONTRAST


def _colour(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    for token in value.replace(",", " , ").split():
        if token in _NAMED_COLOURS:
            return _NAMED_COLOURS[token]
        if re.fullmatch(r"#[0-9a-f]{3}", token):
            return "#" + "".join(c * 2 for c in token[1:])
        if re.fullmatch(r"#[0-9a-f]{6}", token):
            return token
    m = re.search(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)", value)
    if m:
        if m.group(4) is not None and float(m.group(4)) == 0:
            return "transparent"
        return "#{:02x}{:02x}{:02x}".format(*(min(int(g), 255) for g in m.groups()[:3]))
    return None


def _px(value: str | None) -> float | None:
    if value is None:
        return None
    m = re.match(r"^(-?[\d.]+)\s*(px|pt|em|rem|%)?$", value.strip())
    if not m:
        return None
    number = float(m.group(1))
    unit = m.group(2) or "px"
    return {"px": number, "pt": number * 1.33, "em": number * 16, "rem": number * 16, "%": number}[
        unit
    ]


_SCALE_RE = re.compile(r"scale(?:x|y|3d)?\(\s*(-?[\d.]+)")


def _font_px(value: str | None) -> float | None:
    """A font size in pixels: px, pt, em, rem and % (of the usual 16px)."""
    if value is None:
        return None
    m = re.match(r"^(-?[\d.]+)\s*(px|pt|em|rem|%)?$", value.strip())
    if not m:
        return None
    number = float(m.group(1))
    scale = {"px": 1, "pt": 1.33, "em": 16, "rem": 16, "%": 0.16}[m.group(2) or "px"]
    return number * scale


def hidden_reason(style: dict[str, str], attrs: dict[str, str], tag: str = "") -> str | None:
    if "hidden" in attrs:
        return "hidden attribute"
    if attrs.get("aria-hidden", "").strip().lower() == "true":
        return "aria-hidden (not read out to people using a screen reader)"
    # SVG and old HTML presentation attributes do what the CSS would.
    if attrs.get("display", "").strip().lower() == "none":
        return "display attribute none"
    if attrs.get("visibility", "").strip().lower() in ("hidden", "collapse"):
        return "visibility attribute hidden"
    for name in ("opacity", "fill-opacity"):
        try:
            if name in attrs and float(attrs[name]) <= 0.05:
                return f"{name} attribute 0"
        except ValueError:
            pass
    if tag in SIZED_BY_ATTRIBUTE:
        for name in ("width", "height"):
            if name in attrs and _px(attrs[name].strip() or "0") == 0:
                return f"<{tag}> {name} 0"
    if style.get("display") == "none":
        return "display:none"
    if style.get("visibility") in ("hidden", "collapse"):
        return "visibility:hidden"
    opacity = style.get("opacity")
    if opacity is not None:
        try:
            if float(opacity) <= 0.05:
                return "opacity:0"
        except ValueError:
            pass
    for m in _FILTER_OPACITY_RE.finditer(style.get("filter", "")):
        level = float(m.group(1)) / (100 if m.group(2) else 1)
        if level <= 0.05:
            return "filter: opacity(0)"
    size = _font_px(style.get("font-size"))
    if size is not None and size < 4:  # under 4px no one can read it (0.1em is 1.6px)
        return "font-size ~0"
    for m in _SCALE_RE.finditer(style.get("transform", "").lower()):
        if abs(float(m.group(1))) <= 0.05:
            return "transform: scaled to nothing"
    if style.get("overflow") == "hidden" and (
        _px(style.get("width")) == 0
        or _px(style.get("height")) == 0
        or _px(style.get("max-height")) == 0
    ):
        return "zero size"
    clip = style.get("clip", "") + style.get("clip-path", "")
    if "rect(0" in clip.replace(" ", "") or "inset(50%" in clip.replace(" ", ""):
        return "clipped to nothing"
    if style.get("position") in ("absolute", "fixed"):
        for side in ("left", "top", "right", "bottom"):
            offset = _px(style.get(side))
            if offset is not None and offset <= -500:
                return "positioned off-screen"
    indent = _px(style.get("text-indent"))
    if indent is not None and indent <= -500:
        return "text-indent off-screen"
    if _colour(style.get("color")) == "transparent":
        return "transparent text"
    return None


@dataclass
class CssRule:
    tag: str | None
    kind: str | None
    name: str | None
    style: dict[str, str]

    def matches(self, tag: str, classes: set[str], el_id: str | None) -> bool:
        if self.tag and self.tag != tag:
            return False
        if self.kind == "." and self.name not in classes:
            return False
        return not (self.kind == "#" and self.name != el_id)


def parse_css(css: str) -> list[CssRule]:
    rules = []
    for selectors, body in _CSS_RULE_RE.findall(_COMMENT_RE.sub("", css)):
        style = parse_style(body)
        for sel in selectors.split(","):
            m = _SIMPLE_SELECTOR_RE.match(sel.strip())
            if m and (m.group(1) or m.group(3)):
                rules.append(CssRule(m.group(1), m.group(2), m.group(3), style))
    return rules


@dataclass
class FormInfo:
    action: str
    method: str
    fields: list[dict[str, str]] = field(default_factory=list)


@dataclass
class HtmlDoc:
    title: str
    visible_text: str
    tables: list[list[list[str]]]
    forms: list[FormInfo]
    links: list[str]
    meta: dict[str, str]
    hidden: list[HiddenBlock]
    css_selectors_skipped: int = 0
    # CSS Hearth could not evaluate (see the module docstring): why, one entry per kind
    css_unevaluated: list[str] = field(default_factory=list)


@dataclass
class _Frame:
    tag: str
    hidden: str | None
    hidden_root: bool
    bg: str
    fg: str
    buf: list[str] = field(default_factory=list)


# Not-rendered containers whose text is not worth setting aside as a hidden block:
# CSS and scripts are code, the head holds the title and meta (handled separately).
_NOT_SET_ASIDE = {"script", "style", "head", "title"}


class _StyleCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.css: list[str] = []
        self._in_style = False
        self.inline: list[str] = []  # style attributes
        self.external = False  # <link rel="stylesheet">: CSS Hearth never sees

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_style = tag == "style"
        found = {k.lower(): (v or "") for k, v in attrs}
        if found.get("style"):
            self.inline.append(found["style"])
        if tag == "link" and "stylesheet" in found.get("rel", "").lower():
            self.external = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.css.append(data)


class _Walker(HTMLParser):
    def __init__(self, rules: list[CssRule]) -> None:
        super().__init__(convert_charrefs=True)
        self.rules = rules
        self.stack: list[_Frame] = [_Frame("#root", None, False, "#ffffff", "#000000")]
        self.visible: list[str] = []
        self.hidden: list[HiddenBlock] = []
        self.title: list[str] = []
        self.tables: list[list[list[str]]] = []
        self._table_stack: list[list[list[str]]] = []
        self._cell: list[str] | None = None
        self.forms: list[FormInfo] = []
        self.links: list[str] = []
        self.meta: dict[str, str] = {}

    # --- helpers --------------------------------------------------------------

    def _path(self) -> str:
        return " > ".join(f.tag for f in self.stack[1:][-4:]) or "document"

    def _style_for(self, tag: str, attrs: dict[str, str]) -> dict[str, str]:
        classes = set(attrs.get("class", "").split())
        el_id = attrs.get("id")
        style: dict[str, str] = {}
        for rule in self.rules:
            if rule.matches(tag, classes, el_id):
                style.update(rule.style)
        style.update(parse_style(attrs.get("style", "")))
        return style

    def _set_aside(self, kind: str, reason: str, text: str, where: str) -> None:
        text = text.strip()
        if text:
            self.hidden.append(HiddenBlock(kind=kind, reason=reason, text=text, where=where))

    def _inspect_attrs(self, tag: str, attrs: dict[str, str]) -> None:
        where = f"<{tag}>"
        for name in ATTR_TEXT:
            value = attrs.get(name, "")
            if len(value.strip()) >= MIN_ATTR_TEXT:
                self._set_aside("attribute", f"{name} attribute", value, f"{where} {name}")
        candidates = [(k, v) for k, v in attrs.items() if k.startswith("data-")]
        if tag == "meta":
            name = attrs.get("name") or attrs.get("property") or attrs.get("http-equiv") or "?"
            content = attrs.get("content", "")
            self.meta[name] = content
            candidates.append((f"meta {name}", content))
        for label, value in candidates:
            decoded = _decode_b64_text(value)
            if decoded:
                self._set_aside("encoded", "base64 text in attribute", decoded, f"{where} {label}")

    # --- parser callbacks -------------------------------------------------------

    def handle_starttag(self, tag: str, attr_list: list[tuple[str, str | None]]) -> None:
        attrs = {k.lower(): (v or "") for k, v in attr_list}
        parent = self.stack[-1]
        style = self._style_for(tag, attrs)
        own = hidden_reason(style, attrs, tag)
        bg = (
            _colour(style.get("background-color") or style.get("background"))
            or _colour(attrs.get("bgcolor"))
            or parent.bg
        )
        if bg == "transparent":
            bg = parent.bg
        fg = (
            _colour(style.get("color"))
            or (_colour(attrs.get("color")) if tag == "font" else None)  # <font color=#fff>
            or parent.fg
        )
        if own is None and too_close(fg, bg):
            own = "text colour matches background" if fg == bg else "text colour ~ background"
        if own is None and tag in NON_RENDERED:
            own = f"<{tag}> is not rendered"
        hidden = parent.hidden or own
        is_root = own is not None and parent.hidden is None

        self._inspect_attrs(tag, attrs)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "form":
            self.forms.append(FormInfo(attrs.get("action", ""), attrs.get("method", "get").lower()))
        if tag in ("input", "select", "textarea", "button") and self.forms:
            self.forms[-1].fields.append(
                {
                    "tag": tag,
                    "name": attrs.get("name", ""),
                    "type": attrs.get("type", ""),
                    "value": attrs.get("value", ""),
                }
            )
        if not hidden:
            if tag == "table":
                self._table_stack.append([])
            elif tag == "tr" and self._table_stack:
                self._table_stack[-1].append([])
            elif tag in ("td", "th") and self._table_stack:
                self._cell = []
                if self.visible and not self.visible[-1].endswith("\n"):
                    self.visible.append(" | ")
            if tag in BLOCK:
                self.visible.append("\n")

        if tag in VOID:
            return
        self.stack.append(_Frame(tag, hidden, is_root, bg, fg))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if not any(f.tag == tag for f in self.stack[1:]):
            return
        while len(self.stack) > 1:
            frame = self.stack.pop()
            self._close(frame)
            if frame.tag == tag:
                break

    def _close(self, frame: _Frame) -> None:
        if frame.hidden_root:
            if frame.tag not in _NOT_SET_ASIDE:
                kind = "non_rendered" if frame.tag in NON_RENDERED else "css_hidden"
                self._set_aside(kind, frame.hidden or "", "".join(frame.buf), f"<{frame.tag}>")
            return
        if frame.hidden:
            return
        if frame.tag in ("td", "th") and self._cell is not None and self._table_stack:
            rows = self._table_stack[-1]
            if not rows:
                rows.append([])
            rows[-1].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif frame.tag == "table" and self._table_stack:
            table = self._table_stack.pop()
            if any(row for row in table):
                self.tables.append([row for row in table if row])
        if frame.tag in BLOCK:
            self.visible.append("\n")

    def handle_data(self, data: str) -> None:
        frame = self.stack[-1]
        if frame.tag == "title":
            self.title.append(data)
            return
        if frame.hidden:
            root = next(f for f in reversed(self.stack) if f.hidden_root or f is self.stack[0])
            if root.hidden_root and root.tag not in _NOT_SET_ASIDE:
                root.buf.append(data)
            return
        text = re.sub(r"\s+", " ", data)
        if text.strip() or (self.visible and not self.visible[-1].endswith((" ", "\n"))):
            self.visible.append(text)
        if self._cell is not None:
            self._cell.append(data)

    def handle_comment(self, data: str) -> None:
        self._set_aside("comment", "HTML comment", data, self._path())

    def close(self) -> None:
        super().close()
        while len(self.stack) > 1:
            self._close(self.stack.pop())


def _decode_b64_text(value: str) -> str | None:
    value = value.strip()
    if not _B64_RE.match(value):
        return None
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            raw = decoder(value + "=" * (-len(value) % 4))
        except (binascii.Error, ValueError):
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        printable = sum(ch.isprintable() or ch in "\n\t" for ch in text)
        if text and printable / len(text) > 0.95:
            return text
    return None


def parse_html(html: str) -> HtmlDoc:
    collector = _StyleCollector()
    collector.feed(html)
    collector.close()
    css = "\n".join(collector.css)
    rules = parse_css(css)
    total_selectors = sum(
        len(s.split(",")) for s, _ in _CSS_RULE_RE.findall(_COMMENT_RE.sub("", css))
    )

    skipped = max(0, total_selectors - len(rules))
    unevaluated = []
    if skipped:
        unevaluated.append(
            f"{skipped} selector(s) it doesn't evaluate (descendant, attribute, :not() and the"
            " like)"
        )
    for why in unevaluated_style(css + "\n" + "\n".join(collector.inline)):
        unevaluated.append(why)
    if collector.external:
        unevaluated.append("an external stylesheet")

    walker = _Walker(rules)
    walker.feed(html)
    walker.close()
    return HtmlDoc(
        title=" ".join(walker.title).strip(),
        visible_text=tidy("".join(walker.visible)),
        tables=walker.tables,
        forms=walker.forms,
        links=walker.links,
        meta=walker.meta,
        hidden=walker.hidden,
        css_selectors_skipped=skipped,
        css_unevaluated=unevaluated,
    )
