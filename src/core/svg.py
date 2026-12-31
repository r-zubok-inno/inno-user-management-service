"""Allowlist SVG sanitiser (SEC-03). Anything not listed here is removed."""

from collections.abc import Callable
from re import IGNORECASE
from re import compile as compile_pattern
from xml.etree.ElementTree import (
    Element,
    ParseError,
    TreeBuilder,
    register_namespace,
    tostring,
)

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_USE_TAG = f"{{{_SVG_NS}}}use"
_MAX_DEPTH = 64
# The parser copies the URI into every name of that namespace; drawing tools use under 100.
_MAX_NAMESPACE_URI_LENGTH = 256
# Elements a viewer draws once every `use`, mask, clip path and gradient reference is expanded.
_MAX_DRAWN_ELEMENTS = 10_000
# Attribute and text characters after the same expansion: one long path costs one element only.
_MAX_DRAWN_CHARACTERS = 1_000_000
# `d` or `points` of one element: a wide stroke on one long path stalls a browser by itself.
_MAX_GEOMETRY_LENGTH = 25_000
# A shape applies every stop of an inherited gradient, so this multiplies the element limit.
_MAX_GRADIENT_STOPS = 100
_GRADIENT_TAGS = frozenset((f"{{{_SVG_NS}}}linearGradient", f"{{{_SVG_NS}}}radialGradient"))
_ELEMENTS = frozenset(
    (
        "svg", "g", "defs", "title", "desc", "symbol", "use", "path", "rect", "circle",
        "ellipse", "line", "polyline", "polygon", "text", "tspan", "linearGradient",
        "radialGradient", "stop", "clipPath", "mask",
    )
)  # fmt: skip
# No `stroke-dasharray`: the number of dashes depends on geometry, which is not computed here.
_ATTRIBUTES = frozenset(
    (
        "id", "d", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy",
        "dx", "dy", "width", "height", "viewBox", "preserveAspectRatio", "points", "transform",
        "fill", "fill-rule", "fill-opacity", "stroke", "stroke-width", "stroke-linecap",
        "stroke-linejoin", "stroke-miterlimit", "stroke-opacity", "opacity", "offset", "stop-color",
        "stop-opacity",
        "gradientUnits", "gradientTransform", "spreadMethod", "clip-path", "clip-rule",
        "clipPathUnits", "mask", "maskUnits", "font-family", "font-size", "font-weight",
        "text-anchor", "version",
    )
)  # fmt: skip
_LOCAL_REFERENCE = compile_pattern(r"#[A-Za-z_][\w.-]*")
_LOCAL_URL = compile_pattern(r"url\(#[A-Za-z_][\w.-]*\)", IGNORECASE)
# No quotes or nested parentheses inside, so a colour function cannot carry an address.
_COLOUR_FUNCTION = compile_pattern(r"(rgb|rgba|hsl|hsla)\([\w\s.,%+/-]*\)", IGNORECASE)
# `inherit`, in any spelling, would apply the parent's reference again without being counted.
_EXPANDING_ATTRIBUTES = frozenset(("mask", "clip-path"))
# Their functions (translate, rotate, ...) cannot load anything.
_TRANSFORM_ATTRIBUTES = frozenset(("transform", "gradientTransform"))

register_namespace("", _SVG_NS)  # serialise without an `ns0:` prefix


class UnsafeSvgError(Exception):
    """The document cannot be made safe: not SVG, has a DTD, too deep or long, expands too far."""


def sanitise_svg(data: bytes) -> bytes:
    parser = DefusedXMLParser(target=_BoundedTreeBuilder(), forbid_dtd=True)
    try:
        parser.feed(data)
        root = parser.close()
    except (ParseError, DefusedXmlException, ValueError, LookupError) as exc:
        raise UnsafeSvgError("unparseable") from exc
    if root.tag != f"{{{_SVG_NS}}}svg":
        raise UnsafeSvgError("not an svg document")
    _clean(root, depth=0)
    targets_with_use: set[str] = set()
    _collect_targets_with_use(root, targets_with_use)
    _drop_nested_uses(root, targets_with_use)
    _bound_expansion(root)
    serialised: bytes = tostring(root, encoding="utf-8")
    return serialised


class _BoundedTreeBuilder(TreeBuilder):
    def start_ns(self, prefix: str, uri: str) -> None:
        """Called at the declaration, so raising stops the parse before the URI is copied."""
        if len(uri) > _MAX_NAMESPACE_URI_LENGTH:
            raise UnsafeSvgError("namespace uri too long")


def _clean(element: Element, *, depth: int) -> None:
    if depth > _MAX_DEPTH:
        raise UnsafeSvgError("nesting too deep")
    for name, raw in list(element.attrib.items()):
        if not _is_safe_attribute(name, raw):
            del element.attrib[name]
        elif name in ("d", "points") and len(raw) > _MAX_GEOMETRY_LENGTH:
            raise UnsafeSvgError("path or points too long")
    _keep_children(element, _is_allowed_element)
    if element.tag in _GRADIENT_TAGS and len(element) > _MAX_GRADIENT_STOPS:
        raise UnsafeSvgError("too many gradient stops")
    for child in element:
        _clean(child, depth=depth + 1)


def _collect_targets_with_use(element: Element, found: set[str]) -> bool:
    """Adds `#id` of every element that is a `use` or contains one; True if this one does."""
    has_use = element.tag == _USE_TAG
    for child in element:
        has_use = _collect_targets_with_use(child, found) or has_use
    if has_use and "id" in element.attrib:
        found.add(f"#{element.attrib['id']}")
    return has_use


def _drop_nested_uses(element: Element, targets_with_use: set[str]) -> None:
    """One level of `use` only: nested references expand exponentially in the viewer."""
    _keep_children(
        element,
        lambda child: (
            child.tag != _USE_TAG
            or not any(child.get(name) in targets_with_use for name in ("href", _XLINK_HREF))
        ),
    )
    for child in element:
        _drop_nested_uses(child, targets_with_use)


def _keep_children(element: Element, is_kept: Callable[[Element], bool]) -> None:
    """Removes the other children, but not the text that follows them: it is the parent's."""
    kept: list[Element] = []
    # The text before the first kept child, then the text after each kept child.
    runs: list[list[str]] = [[element.text or ""]]
    for child in element:
        if is_kept(child):
            kept.append(child)
            runs.append([child.tail or ""])
        else:
            runs[-1].append(child.tail or "")
    # Joined and assigned once: appending or removing one by one is quadratic in the siblings.
    element.text = "".join(runs[0]) or None
    for child, run in zip(kept, runs[1:], strict=True):
        child.tail = "".join(run) or None
    element[:] = kept


def _bound_expansion(root: Element) -> None:
    """Rejects reference cycles and documents that draw too much once references are expanded.

    Cost is counted twice, in elements and in characters. The graph has two kinds of node: an
    element, which costs itself plus its children and its references, and a `#id`, which costs
    as much as the largest element of that id (taken separately for each count). The `#id`
    node keeps the walk linear when many elements share an id and many refer to it.
    A reference to a gradient costs 1 in each count; it is still walked, to find cycles.
    """
    targets: dict[str, list[Element]] = {}
    for element in root.iter():
        if "id" in element.attrib:
            targets.setdefault(f"#{element.attrib['id']}", []).append(element)
    # Only ids carried by gradients alone: a viewer may resolve a shared id to the other element.
    gradient_ids = frozenset(
        reference
        for reference, elements in targets.items()
        if all(element.tag in _GRADIENT_TAGS for element in elements)
    )
    costs: dict[Element | str, tuple[int, int]] = {}
    entered: set[Element | str] = set()
    # An explicit stack: a chain of references can be far longer than the recursion limit.
    stack: list[Element | str] = [root]
    while stack:
        node = stack[-1]
        if node in costs:
            stack.pop()
            continue
        successors: list[Element | str] = (
            [*targets.get(node, ())] if isinstance(node, str) else [*node, *_references(node)]
        )
        if node not in entered:
            entered.add(node)
            for successor in successors:
                if successor in costs:
                    continue
                if successor in entered:  # entered but not costed: it is one of our ancestors
                    raise UnsafeSvgError("reference cycle")
                stack.append(successor)
            continue
        stack.pop()
        successor_costs = [
            (1, 1) if successor in gradient_ids else costs[successor] for successor in successors
        ]
        element_costs = [element_cost for element_cost, _ in successor_costs]
        character_costs = [character_cost for _, character_cost in successor_costs]
        if isinstance(node, str):
            elements = max(element_costs, default=0)
            characters = max(character_costs, default=0)
        else:
            elements = 1 + sum(element_costs)
            characters = _own_characters(node) + sum(character_costs)
        if elements > _MAX_DRAWN_ELEMENTS or characters > _MAX_DRAWN_CHARACTERS:
            raise UnsafeSvgError("expands too far")
        costs[node] = (elements, characters)


def _own_characters(element: Element) -> int:
    """Length of the element's attribute values and of the text directly inside it."""
    attributes = sum(len(raw) for raw in element.attrib.values())
    text = len(element.text or "") + sum(len(child.tail or "") for child in element)
    return attributes + text


def _references(element: Element) -> list[str]:
    """`#id` of everything this element's attributes make the viewer draw or apply."""
    found: list[str] = []
    for name, raw in element.attrib.items():
        if name in ("href", _XLINK_HREF):
            found.append(raw)
        elif _LOCAL_URL.fullmatch(raw):
            found.append(raw[4:-1])  # the part between `url(` and `)`
    return found


def _is_allowed_element(element: Element) -> bool:
    namespace, _, local = element.tag.rpartition("}")
    return namespace == f"{{{_SVG_NS}" and local in _ELEMENTS


def _is_safe_attribute(name: str, raw: str) -> bool:
    if name in ("href", _XLINK_HREF):
        return _LOCAL_REFERENCE.fullmatch(raw) is not None
    if name not in _ATTRIBUTES or "\\" in raw:  # CSS escapes can spell url() without the letters
        return False
    if name in _EXPANDING_ATTRIBUTES:
        return raw == "none" or _LOCAL_URL.fullmatch(raw) is not None
    if "(" not in raw:
        return True
    if name in _TRANSFORM_ATTRIBUTES:
        return "url" not in raw.lower()
    # Allowlisted: `url()` is not the only CSS function that fetches (image-set, src, ...).
    return any(pattern.fullmatch(raw) for pattern in (_LOCAL_URL, _COLOUR_FUNCTION))
