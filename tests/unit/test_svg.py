from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import cache
from re import DOTALL, findall, sub
from time import perf_counter
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import fromstring
from pytest import mark, param, raises

from src.core.svg import UnsafeSvgError, sanitise_svg

_NS = 'xmlns="http://www.w3.org/2000/svg" xmlns:x="http://www.w3.org/1999/xlink"'
_GROUP_TAG = "{http://www.w3.org/2000/svg}g"
_TEXT_TAG = "{http://www.w3.org/2000/svg}text"
# 320 kB: well under the upload cap, yet seconds of work if removal is quadratic.
_SIBLING_GROUPS = 5_000
_DISALLOWED_PER_GROUP = 16
_SANITISE_BUDGET_SECONDS = 2.0
# 440 kB in total. The parser copies the URI into every element name of that namespace.
_LONG_URI_LENGTH = 200_000
_NAMESPACED_ELEMENTS = 40_000
# Each level refers to the next twice, so the viewer would draw over 2**29 elements.
_REFERENCE_LEVELS = 29
# 3 000 `use` of a group of 3 000 paths is 9 million shapes from well under 200 kB.
_FAN_OUT = 3_000
# The sanitiser's limits on what is drawn once references are expanded: elements, and
# characters of path, point and text data.
_MAX_DRAWN_ELEMENTS = 10_000
_MAX_DRAWN_CHARACTERS = 1_000_000
# 500 kB drawn 800 times is 400 million characters from a file of about 520 kB.
_LARGE_DATA_LENGTH = 500_000
_LARGE_DATA_REUSES = 800
_SHAPE_TAGS = frozenset(
    f"{{http://www.w3.org/2000/svg}}{name}"
    for name in ("path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text")
)
# Ceilings for what the output may still make a viewer do, not limits the sanitiser must use.
# Chrome: 50 million dashes took 1.4 s, 25 million gradient stops took 2.0 s.
_MAX_DRAWN_DASHES = 60_000_000
_MAX_APPLIED_GRADIENT_STOPS = 25_000_000
# 1 000 lines of length 1 000 under a 0.001 dash are 500 million dashes.
_DASHED_PATHS = 1_000
_DASHED_PATH = '<path d="M0 0H1000"/>'
_TINY_DASH = 'stroke="red" stroke-dasharray=".001"'
# 5 000 stops on 10 000 shapes are 50 million; a 100 kB dash list on 2 000 is 200 million.
_STOPS = 5_000
_PAINTED_SHAPES = 10_000
_DASH_LIST_LENGTH = 100_000
_DASHED_SHAPES = 2_000
_MAX_GEOMETRY_LENGTH = 25_000


@dataclass(
    kw_only=True,
    frozen=True,
    slots=True,
)
class PaintCost:
    dash_characters: int = 0
    gradient_stops: int = 0
    dashes: float = 0


@dataclass(
    kw_only=True,
    frozen=True,
    slots=True,
)
class DashPattern:
    period: float
    dashes: int


@dataclass(
    kw_only=True,
    frozen=True,
    slots=True,
)
class Paint:
    stroke: str = "none"
    fill: str = "black"
    dashes: str = "none"


def _gradient(*, stops: int = _STOPS) -> str:
    stop = '<stop offset="0" stop-color="red"/>'
    return f'<linearGradient id="f">{stop * stops}</linearGradient>'


@mark.parametrize(
    ("body", "forbidden"),
    [
        ("<script>alert(1)</script>", b"script"),
        ('<rect onclick="a()"/>', b"onclick"),
        ("<foreignObject/>", b"foreignObject"),
        ('<use href="javascript:a()"/>', b"javascript"),
        ('<use x:href="http://evil.test/x.svg#a"/>', b"evil"),
        ('<rect fill="url(http://evil.test/x)"/>', b"evil"),
        ('<rect fill="u\\72l(http://evil.test/x)"/>', b"evil"),
        ("<style>@import 'x';</style>", b"import"),
        ('<rect style="fill:url(x)"/>', b"style"),
        ('<g><a href="#x"><script/></a></g>', b"script"),
        ("""<rect mask="image-set('https://evil.test/x.png' 1x)"/>""", b"evil"),
        ("""<rect mask="cross-fade('https://evil.test/x.png', white)"/>""", b"evil"),
        ("""<rect fill="src('https://evil.test/x.png')"/>""", b"evil"),
    ],
)
def test__sanitise_svg__strips_active_content(body: str, forbidden: bytes) -> None:
    assert forbidden not in sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())


def test__sanitise_svg__keeps_local_references() -> None:
    cleaned = sanitise_svg(f'<svg {_NS}><rect fill="url(#g)"/><use href="#g"/></svg>'.encode())

    assert b'fill="url(#g)"' in cleaned
    assert b'href="#g"' in cleaned


@mark.parametrize(
    "body",
    [
        '<g id="a"><rect/></g><g id="b"><use href="#a"/></g><use href="#b"/>',
        '<g id="a"><rect/></g><use id="b" href="#a"/><use x:href="#b"/>',
        '<g id="b"><use href="#b"/></g>',
        '<symbol id="b"><g><use href="#a"/></g></symbol><use href="#b"/>',
    ],
    ids=["group_with_use", "use_of_use", "self_reference", "deep_in_symbol"],
)
def test__sanitise_svg__drops_a_use_whose_target_contains_a_use(body: str) -> None:
    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    references = [value for node in fromstring(cleaned).iter() for value in node.attrib.values()]
    assert "#b" not in references


def _mask_chain() -> str:
    levels = "".join(
        f'<mask id="m{level}">{f'<rect mask="url(#m{level + 1})"/>' * 2}</mask>'
        for level in range(_REFERENCE_LEVELS)
    )
    return f'{levels}<mask id="m{_REFERENCE_LEVELS}"><rect/></mask><rect mask="url(#m0)"/>'


def _clip_path_chain() -> str:
    levels = "".join(
        f'<clipPath id="c{level}">{f'<rect clip-path="url(#c{level + 1})"/>' * 2}</clipPath>'
        for level in range(_REFERENCE_LEVELS)
    )
    last = f'<clipPath id="c{_REFERENCE_LEVELS}"><rect/></clipPath>'
    return f'{levels}{last}<rect clip-path="url(#c0)"/>'


def _mixed_chain() -> str:
    """mask -> use -> clip-path -> next mask: no single kind of reference nests in itself."""
    levels = "".join(
        f'<mask id="m{level}">{f'<use href="#s{level}"/>' * 2}</mask>'
        f'<rect id="s{level}" clip-path="url(#c{level})"/>'
        f'<clipPath id="c{level}"><rect mask="url(#m{level + 1})"/></clipPath>'
        for level in range(_REFERENCE_LEVELS)
    )
    return f'{levels}<mask id="m{_REFERENCE_LEVELS}"><rect/></mask><rect mask="url(#m0)"/>'


def _use_fan_out() -> str:
    group = f'<g id="g">{'<path d="M0 0"/>' * _FAN_OUT}</g>'
    return group + '<use href="#g"/>' * _FAN_OUT


def _inherit_chain(element: str, attribute: str, keyword: str) -> str:
    """Each level applies the next once on a group, then twice more through `inherit`."""
    levels = "".join(
        f'<{element} id="i{level}"><g {attribute}="url(#i{level + 1})">'
        f"{f'<rect {attribute}="{keyword}"/>' * 2}</g></{element}>"
        for level in range(_REFERENCE_LEVELS)
    )
    last = f'<{element} id="i{_REFERENCE_LEVELS}"><rect/></{element}>'
    return f'{levels}{last}<rect {attribute}="url(#i0)"/>'


@mark.parametrize(
    "body",
    [
        _mask_chain(),
        _clip_path_chain(),
        _mixed_chain(),
        _use_fan_out(),
        _inherit_chain("mask", "mask", "inherit"),
        _inherit_chain("clipPath", "clip-path", "inherit"),
        _inherit_chain("mask", "mask", "INHERIT"),
        _inherit_chain("clipPath", "clip-path", " inherit/**/"),
    ],
    ids=[
        "mask_chain",
        "clip_path_chain",
        "mixed_chain",
        "use_fan_out",
        "mask_inherit",
        "clip_path_inherit",
        "mask_inherit_upper_case",
        "clip_path_inherit_with_comment",
    ],
)
def test__sanitise_svg__bounds_reference_expansion(body: str) -> None:
    document = f"<svg {_NS}>{body}</svg>".encode()

    started = perf_counter()
    try:
        cleaned = sanitise_svg(document)
    except UnsafeSvgError:  # rejecting is as good as cleaning
        cleaned = None
    elapsed = perf_counter() - started

    assert elapsed < _SANITISE_BUDGET_SECONDS
    assert cleaned is None or _drawn_elements(fromstring(cleaned)) <= _MAX_DRAWN_ELEMENTS


@mark.parametrize(
    "body",
    [
        f'<path id="p" d="M0 0{" 1" * (_LARGE_DATA_LENGTH // 2)}"/>',
        f'<polyline id="p" points="{"1 " * (_LARGE_DATA_LENGTH // 2)}"/>',
        f'<text id="p">{"a" * _LARGE_DATA_LENGTH}</text>',
        f'<text id="p"><tspan>{"a" * _LARGE_DATA_LENGTH}</tspan></text>',
        f'<text id="p"><tspan/>{"a" * _LARGE_DATA_LENGTH}</text>',
    ],
    ids=["path_data", "points", "text", "tspan_text", "text_after_tspan"],
)
def test__sanitise_svg__bounds_large_content_reused_by_many_uses(body: str) -> None:
    document = f"<svg {_NS}>{body}{'<use href="#p"/>' * _LARGE_DATA_REUSES}</svg>".encode()

    started = perf_counter()
    try:
        cleaned = sanitise_svg(document)
    except UnsafeSvgError:  # rejecting is as good as cleaning
        cleaned = None
    elapsed = perf_counter() - started

    assert elapsed < _SANITISE_BUDGET_SECONDS
    assert cleaned is None or _drawn_characters(fromstring(cleaned)) <= _MAX_DRAWN_CHARACTERS


def test__sanitise_svg__keeps_a_detailed_path_and_text_reused_a_few_times() -> None:
    body = (
        f'<path id="p" d="M0 0{" 1" * 10_000}"/><text id="t">{"a" * 200}</text>'
        f"{'<use href="#p"/><use href="#t"/>' * 20}"
    )

    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    assert cleaned.count(b'href="#p"') == 20
    assert cleaned.count(b'href="#t"') == 20


@mark.parametrize(
    "body",
    [
        '<mask id="a"><rect mask="url(#a)"/></mask><rect mask="url(#a)"/>',
        '<clipPath id="a"><rect clip-path="url(#a)"/></clipPath><rect clip-path="url(#a)"/>',
        '<mask id="a"><rect clip-path="url(#b)"/></mask>'
        '<clipPath id="b"><rect mask="url(#a)"/></clipPath><rect mask="url(#a)"/>',
        '<mask id="a"><use href="#s"/></mask><rect id="s" mask="url(#a)"/>',
    ],
    ids=["mask_self", "clip_path_self", "mask_and_clip_path", "use_and_mask"],
)
def test__sanitise_svg__breaks_reference_cycles(body: str) -> None:
    try:
        cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())
    except UnsafeSvgError:
        return

    assert _drawn_elements(fromstring(cleaned)) <= _MAX_DRAWN_ELEMENTS


def test__sanitise_svg__keeps_shared_and_mixed_references_of_a_normal_logo() -> None:
    body = (
        '<clipPath id="c"><rect/></clipPath>'
        '<mask id="m"><rect clip-path="url(#c)"/></mask>'
        '<path id="p" d="M0 0" mask="url(#m)"/>'
        f"{'<use href="#p"/>' * 20}"
        f"{'<rect clip-path="url(#c)" mask="url(#m)"/>' * 20}"
    )

    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    assert cleaned.count(b'href="#p"') == 20
    assert cleaned.count(b'clip-path="url(#c)"') == 21
    assert cleaned.count(b'mask="url(#m)"') == 21


@mark.parametrize(
    "attribute",
    [
        'fill="rgb(1, 2, 3)"',
        'fill="rgba(1, 2, 3, 0.5)"',
        'stroke="hsl(120, 50%, 50%)"',
        'stroke="hsla(120, 50%, 50%, 0.5)"',
        'transform="translate(1 2) rotate(45)"',
        'gradientTransform="matrix(1 0 0 1 0 0)"',
    ],
    ids=["rgb", "rgba", "hsl", "hsla", "transform", "gradient_transform"],
)
def test__sanitise_svg__keeps_harmless_functions(attribute: str) -> None:
    cleaned = sanitise_svg(f"<svg {_NS}><rect {attribute}/></svg>".encode())

    assert attribute.encode() in cleaned


def test__sanitise_svg__handles_many_disallowed_siblings_in_linear_time() -> None:
    siblings = ("<g/>" + "<a/>" * _DISALLOWED_PER_GROUP) * _SIBLING_GROUPS
    document = f"<svg {_NS}>{siblings}</svg>".encode()

    started = perf_counter()
    cleaned = sanitise_svg(document)
    elapsed = perf_counter() - started

    assert [child.tag for child in fromstring(cleaned)] == [_GROUP_TAG] * _SIBLING_GROUPS
    assert elapsed < _SANITISE_BUDGET_SECONDS


def test__sanitise_svg__handles_a_long_namespace_uri_in_linear_time() -> None:
    uri = "u" * _LONG_URI_LENGTH
    document = f'<svg {_NS} xmlns:y="{uri}">{"<y:a/>" * _NAMESPACED_ELEMENTS}</svg>'.encode()

    started = perf_counter()
    with suppress(UnsafeSvgError):  # rejecting is as good as cleaning, if it is quick
        sanitise_svg(document)
    elapsed = perf_counter() - started

    assert elapsed < _SANITISE_BUDGET_SECONDS


def test__sanitise_svg__accepts_the_namespaces_of_drawing_tools() -> None:
    namespace = 'xmlns:s="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd"'
    document = f"<svg {_NS} {namespace}><s:namedview/><rect/></svg>".encode()

    cleaned = sanitise_svg(document)

    assert b"rect" in cleaned
    assert b"namedview" not in cleaned


@mark.parametrize(
    "document",
    [
        b'<!DOCTYPE svg [<!ENTITY a "b">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
        b"<html/>",
        b"\x00\x01",
        b'<?xml version="1.0" encoding="nope"?><svg/>',
        f"<svg {_NS}>{'<g>' * 200}{'</g>' * 200}</svg>".encode(),
    ],
    ids=["dtd", "not_svg", "not_xml", "unknown_encoding", "too_deep"],
)
def test__sanitise_svg__rejects_unfixable_documents(document: bytes) -> None:
    with raises(UnsafeSvgError):
        sanitise_svg(document)


@mark.parametrize(
    argnames="body",
    argvalues=(
        param(
            _DASHED_PATH.replace("/>", f" {_TINY_DASH}/>") * _DASHED_PATHS,
            id="on_each_path",
        ),
        param(
            f"<g {_TINY_DASH}>{_DASHED_PATH * _DASHED_PATHS}</g>",
            id="from_a_group",
        ),
        param(
            f'<defs><path id="p" d="M0 0H1000"/></defs><g {_TINY_DASH}>'
            f"{'<use href="#p"/>' * _DASHED_PATHS}</g>",
            id="one_path_reused",
        ),
        param(
            f'<defs><g id="g">{_DASHED_PATH * 50}</g></defs>'
            f"{f'<use href="#g" {_TINY_DASH}/>' * 20}",
            id="from_a_use",
        ),
    ),
)
def test__sanitise_svg__bounds_tiny_dashes_on_many_paths(body: str) -> None:
    cost = _sanitised_paint_cost(body=body)

    assert cost.dashes <= _MAX_DRAWN_DASHES


@mark.parametrize(
    argnames="body",
    argvalues=(
        param(
            f'{_gradient()}<g fill="url(#f)">{"<rect/>" * _PAINTED_SHAPES}</g>',
            id="fill_from_a_group",
        ),
        param(
            f'{_gradient()}<g stroke="url(#f)"><g>{"<rect/>" * _PAINTED_SHAPES}</g></g>',
            id="stroke_from_a_grandparent",
        ),
        param(
            f'{_gradient()}<defs><g id="g">{"<rect/>" * 1_000}</g></defs>'
            f"{'<use href="#g" fill="url(#f)"/>' * 10}",
            id="fill_from_a_use",
        ),
        param(
            f'{_gradient()}<defs><g id="g">{"<rect/>" * 100}</g></defs>'
            f'<g fill="url(#f)">{"<use href='#g'/>" * 100}</g>',
            id="fill_from_a_group_around_uses",
        ),
    ),
)
def test__sanitise_svg__bounds_a_large_inherited_gradient(body: str) -> None:
    cost = _sanitised_paint_cost(body=body)

    assert cost.gradient_stops <= _MAX_APPLIED_GRADIENT_STOPS


@mark.parametrize(
    argnames="body",
    argvalues=(
        param(
            f'<g stroke="red" stroke-dasharray="{"9 " * (_DASH_LIST_LENGTH // 2)}">'
            f"{'<rect/>' * _DASHED_SHAPES}</g>",
            id="from_a_group",
        ),
        param(
            f'<defs><g id="g">{"<rect/>" * 400}</g></defs>'
            + f'<use href="#g" stroke="red" stroke-dasharray="{"9 " * (_DASH_LIST_LENGTH // 2)}"/>'
            * 5,
            id="from_each_use",
        ),
        param(
            f'<defs><g id="g">{"<rect/>" * _DASHED_SHAPES}</g></defs>'
            f'<use href="#g" stroke="red" stroke-dasharray="{"9 " * (_DASH_LIST_LENGTH // 2)}"/>',
            id="from_a_use_of_a_large_group",
        ),
    ),
)
def test__sanitise_svg__bounds_a_large_inherited_dash_list(body: str) -> None:
    cost = _sanitised_paint_cost(body=body)

    assert cost.dash_characters <= _MAX_DRAWN_CHARACTERS


def test__sanitise_svg__keeps_a_small_gradient_inherited_from_a_group() -> None:
    body = f'{_gradient(stops=8)}<g fill="url(#f)">{"<rect/>" * 50}</g>'

    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    assert cleaned.count(b"<stop ") == 8
    assert b'fill="url(#f)"' in cleaned


@mark.parametrize(
    argnames="attribute",
    argvalues=(
        param('stroke-dasharray="4 2"', id="dash_array"),
        param('stroke-dashoffset="1"', id="dash_offset"),
    ),
)
def test__sanitise_svg__removes_dash_attributes(attribute: str) -> None:
    cleaned = sanitise_svg(f"<svg {_NS}><rect {attribute}/></svg>".encode())

    assert b"stroke-dash" not in cleaned


def test__sanitise_svg__keeps_a_gradient_at_the_stop_limit() -> None:
    expected_stops = 100

    cleaned = sanitise_svg(f"<svg {_NS}>{_gradient(stops=100)}</svg>".encode())

    assert cleaned.count(b"<stop ") == expected_stops


def test__sanitise_svg__rejects_a_gradient_over_the_stop_limit() -> None:
    document = f"<svg {_NS}>{_gradient(stops=101)}</svg>".encode()

    with raises(UnsafeSvgError):
        sanitise_svg(document)


@mark.parametrize(
    argnames=(
        "tag",
        "attribute",
    ),
    argvalues=(
        param(
            "path",
            "d",
            id="path_data",
        ),
        param(
            "polyline",
            "points",
            id="points",
        ),
    ),
)
def test__sanitise_svg__caps_geometry_length_per_element(tag: str, attribute: str) -> None:
    at_limit = "1" * _MAX_GEOMETRY_LENGTH
    kept_document = f'<svg {_NS}><{tag} {attribute}="{at_limit}"/></svg>'.encode()
    rejected_document = f'<svg {_NS}><{tag} {attribute}="{at_limit}1"/></svg>'.encode()

    assert at_limit.encode() in sanitise_svg(kept_document)
    with raises(UnsafeSvgError):
        sanitise_svg(rejected_document)


@mark.parametrize(
    argnames=(
        "kept_body",
        "rejected_body",
    ),
    argvalues=(
        param(
            "<rect/>" * 9_999,
            "<rect/>" * 10_000,
            id="elements",
        ),
        param(
            f'<path id="p" d="{"1" * 20_000}"/>' + '<use href="#p"/>' * 48,
            f'<path id="p" d="{"1" * 20_000}"/>' + '<use href="#p"/>' * 49,
            id="drawn_characters",
        ),
    ),
)
def test__sanitise_svg__bounds_the_drawn_total(kept_body: str, rejected_body: str) -> None:
    kept_document = f"<svg {_NS}>{kept_body}</svg>".encode()
    rejected_document = f"<svg {_NS}>{rejected_body}</svg>".encode()

    assert sanitise_svg(kept_document)
    with raises(UnsafeSvgError):
        sanitise_svg(rejected_document)


def test__sanitise_svg__counts_a_gradient_reference_as_one() -> None:
    expected_references = 4_000
    body = _gradient(stops=100) + '<rect fill="url(#f)"/>' * 4_000

    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    assert cleaned.count(b'fill="url(#f)"') == expected_references


def test__sanitise_svg__counts_in_full_an_id_shared_with_a_non_gradient() -> None:
    group = f'<g id="f">{"<rect/>" * 100}</g>'
    body = group + _gradient(stops=1) + '<use href="#f"/>' * 100
    document = f"<svg {_NS}>{body}</svg>".encode()

    with raises(UnsafeSvgError):
        sanitise_svg(document)


def test__sanitise_svg__rejects_a_gradient_reference_cycle() -> None:
    body = '<linearGradient id="a" href="#b"/><linearGradient id="b" href="#a"/>'
    document = f"<svg {_NS}>{body}</svg>".encode()

    with raises(UnsafeSvgError):
        sanitise_svg(document)


@mark.parametrize(
    argnames=(
        "body",
        "expected_text",
    ),
    argvalues=(
        param(
            "<text>Acme <a>Tennis</a> Club</text>",
            "Acme  Club",
            id="joins_the_parent_text",
        ),
        param(
            "<text><tspan>Acme</tspan> <a/>Club</text>",
            "Acme Club",
            id="joins_the_kept_sibling_tail",
        ),
        param(
            "<text>A<a/>B<a/>C<tspan>D</tspan>E<a/>F</text>",
            "ABCDEF",
            id="many_removed_siblings",
        ),
        param(
            '<defs><g id="g"><use href="#r"/></g></defs><text>Acme<use href="#g"/> Club</text>',
            "Acme Club",
            id="after_a_dropped_nested_use",
        ),
    ),
)
def test__sanitise_svg__keeps_text_after_a_removed_element(body: str, expected_text: str) -> None:
    cleaned = sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())

    text_element = fromstring(cleaned).find(_TEXT_TAG)
    assert text_element is not None
    assert "".join(text_element.itertext()) == expected_text


def _drawn_elements(root: Element) -> float:
    """Elements a viewer visits once every reference is expanded; infinite for a cycle."""
    return _expanded_total(root, lambda _: 1)


def _drawn_characters(root: Element) -> float:
    """Path, point and text characters a viewer processes once every reference is expanded."""
    return _expanded_total(
        root,
        lambda node: (
            len(node.get("d", ""))
            + len(node.get("points", ""))
            + len(node.text or "")
            + sum(len(child.tail or "") for child in node)
        ),
    )


def _expanded_total(root: Element, cost: Callable[[Element], int]) -> float:
    targets = {f"#{node.attrib['id']}": node for node in root.iter() if "id" in node.attrib}
    parents = {child: node for node in root.iter() for child in node}
    totals: dict[Element, float] = {}

    def _applied(node: Element, name: str) -> str:
        """The attribute value, taking the parent's where the viewer would inherit it."""
        raw = node.get(name, "")
        keyword = sub(r"/\*.*?\*/", "", raw, flags=DOTALL).strip().lower()
        if name in ("mask", "clip-path") and keyword == "inherit":
            return _applied(parents[node], name) if node in parents else ""
        return raw

    def _total(node: Element) -> float:
        if node not in totals:
            totals[node] = float("inf")  # still being counted, so meeting it again is a cycle
            references = [
                reference
                for name in node.attrib
                for reference in (
                    [node.attrib[name]]
                    if name.endswith("href")
                    else findall(r"url\((#[^)]+)\)", _applied(node, name))
                )
            ]
            totals[node] = (
                cost(node)
                + sum(_total(child) for child in node)
                + sum(_total(targets[ref]) for ref in references if ref in targets)
            )
        return totals[node]

    return _total(root)


def _sanitised_paint_cost(*, body: str) -> PaintCost:
    """Paint work left in the output; nothing if the document is refused."""
    document = f"<svg {_NS}>{body}</svg>".encode()

    started = perf_counter()
    try:
        cleaned = sanitise_svg(document)
    except UnsafeSvgError:  # rejecting is as good as cleaning
        cleaned = None
    elapsed = perf_counter() - started

    assert elapsed < _SANITISE_BUDGET_SECONDS
    return PaintCost() if cleaned is None else _paint_cost(root=fromstring(cleaned))


def _paint_cost(*, root: Element) -> PaintCost:
    """Follows paint inherited from parents and from `use`, which a viewer applies per shape."""
    targets = {f"#{node.attrib['id']}": node for node in root.iter() if "id" in node.attrib}
    totals: dict[tuple[Element, Paint], PaintCost] = {}

    def _total(*, node: Element, inherited: Paint) -> PaintCost:
        paint = Paint(
            dashes=_own_or_inherited(node, "stroke-dasharray", inherited.dashes),
            stroke=_own_or_inherited(node, "stroke", inherited.stroke),
            fill=_own_or_inherited(node, "fill", inherited.fill),
        )
        if (node, paint) not in totals:
            drawn = [*node, *(targets[raw] for name, raw in node.attrib.items() if "href" in name)]
            costs = [_total(node=child, inherited=paint) for child in drawn]
            if node.tag in _SHAPE_TAGS:
                costs.append(_shape_cost(node=node, paint=paint, targets=targets))
            totals[node, paint] = PaintCost(
                dash_characters=sum(cost.dash_characters for cost in costs),
                gradient_stops=sum(cost.gradient_stops for cost in costs),
                dashes=sum(cost.dashes for cost in costs),
            )
        return totals[node, paint]

    return _total(node=root, inherited=Paint())


def _own_or_inherited(node: Element, name: str, inherited: str) -> str:
    raw = node.get(name, "inherit")
    return inherited if raw.strip().lower() == "inherit" else raw


def _shape_cost(
    *,
    targets: Mapping[str, Element],
    node: Element,
    paint: Paint,
) -> PaintCost:
    gradient_stops = sum(
        len(targets[raw[4:-1]])
        for raw in (paint.fill, paint.stroke)
        if raw.startswith("url(") and raw[4:-1] in targets
    )
    if paint.stroke == "none" or paint.dashes == "none":
        return PaintCost(gradient_stops=gradient_stops)

    pattern = _dash_pattern(paint.dashes)
    path_length = sum(float(length) for length in findall(r"H(\d+)", node.get("d", "")))

    return PaintCost(
        dashes=path_length / pattern.period * pattern.dashes if pattern.period else 0,
        dash_characters=len(paint.dashes),
        gradient_stops=gradient_stops,
    )


@cache
def _dash_pattern(raw: str) -> DashPattern:
    lengths = [float(length) for length in findall(r"[\d.]+", raw)]
    # An odd list is repeated once, so that it alternates between dash and gap.
    repeated = lengths * 2 if len(lengths) % 2 else lengths
    return DashPattern(dashes=len(repeated) // 2, period=sum(repeated))
