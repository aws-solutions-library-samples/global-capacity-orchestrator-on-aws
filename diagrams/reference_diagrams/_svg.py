"""SVG drawing primitives for the reference figures: a canvas of rectangles,
paths and text, and the text-width estimate that keeps labels inside their boxes.

Everything a figure draws goes through :class:`Canvas`, which emits only what
``.github/scripts/validate_svg_assets.py`` allows in a tracked SVG: ``rect``,
``path`` and ``text`` with absolute coordinates (the policy has no ``<g>`` and
no ``transform``), plus one arrowhead ``marker``. A circle is a ``rect`` whose
corner radius is half its side.

Text is real text in the reader's own fonts, so its width is not known here.
:func:`text_width` estimates it from Helvetica's advance widths, and
:meth:`Canvas.fit` refuses a label whose estimate does not fit its box with
:data:`FIT_MARGIN` to spare. An edited label that would overflow on a platform
with a wider font therefore fails generation instead of shipping.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

SANS = "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"

INK = "#0f172a"
MUTED = "#475569"
FAINT = "#64748b"
LINE = "#334155"
PAPER = "#ffffff"

#: How much wider than its estimate a label may render and still fit its box.
FIT_MARGIN = 1.12

#: Padding between a box's border and its text.
PAD = 14

TITLE_SIZE = 13.0
DETAIL_SIZE = 11.5
ROW_NAME_SIZE = 12.0
ROW_DETAIL_SIZE = 11.0
LINE_HEIGHT = 15
BADGE_RADIUS = 11


class LayoutError(ValueError):
    """A label does not fit the box a figure gives it."""


@dataclass(frozen=True)
class Style:
    """The border and fill colours of one family of boxes."""

    stroke: str
    fill: str


#: The category colours of the AWS architecture icons, so a box reads as its service family.
COMPUTE = Style("#ed7100", "#fff5eb")
NETWORK = Style("#8c4fff", "#f5f0ff")
SECURITY = Style("#dd344c", "#fdf0f2")
STORAGE = Style("#7aa116", "#f4f9e9")
DATABASE = Style("#c925d1", "#fceefd")
INTEGRATION = Style("#e7157b", "#feedf5")
KUBERNETES = Style("#326ce5", "#edf3fe")
NEUTRAL = Style("#64748b", "#f8fafc")

#: Border colours of the containers: the AWS Cloud, a Region and a plain section.
AWS_CLOUD = "#232f3e"
REGION = "#00a4a6"
SECTION = "#94a3b8"

#: Helvetica's advance widths in ems, by class; anything unlisted counts as a full em.
_ADVANCE: dict[str, float] = {
    **dict.fromkeys("ijlI.,:;'|!", 0.28),
    **dict.fromkeys("ftr()[]/-·` ", 0.34),
    **dict.fromkeys('abcdeghknopqsuvxyz_$#?+=<>~*"', 0.57),
    **dict.fromkeys("0123456789", 0.62),
    "w": 0.74,
    **dict.fromkeys("ABCDEFGHJKLNOPQRSTUVXYZ&", 0.72),
    **dict.fromkeys("mMW%", 0.92),
}


def text_width(text: str, size: float, *, bold: bool = False, mono: bool = False) -> float:
    """The estimated rendered width of ``text`` in pixels at font size ``size``."""
    if mono:
        return len(text) * size * 0.61
    ems = sum(_ADVANCE.get(character, 1.0) for character in text)
    return ems * size * (1.07 if bold else 1.0)


def _fill(text: str, width: float, size: float, mono: bool) -> list[str]:
    """Break ``text`` at spaces, filling each line up to ``width`` pixels."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if line and text_width(candidate, size, mono=mono) * FIT_MARGIN > width:
            lines.append(line)
            line = word
        else:
            line = candidate
    return [*lines, line]


def wrap(text: str, width: float, size: float, *, mono: bool = False) -> list[str]:
    """Break ``text`` at spaces into the fewest lines that fit ``width`` pixels, evened out.

    Filling each line leaves a last line of one word as often as not, so the
    lines are then narrowed for as long as that takes no more of them.
    """
    lines = _fill(text, width, size, mono)
    for narrower in range(int(width) - 10, 0, -10):
        candidate = _fill(text, narrower, size, mono)
        if len(candidate) > len(lines):
            break
        lines = candidate
    return lines


def escape(text: str) -> str:
    """Escape what would end or alter an SVG text node or attribute value."""
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _number(value: float) -> str:
    """A coordinate with at most two decimals and no trailing zeros."""
    return f"{value:.2f}".rstrip("0").rstrip(".")


class Canvas:
    """One figure: its elements in paint order, rendered as a standalone SVG document."""

    def __init__(self, width: int, *, title: str, description: str) -> None:
        self.width = width
        self.title = title
        self.description = description
        #: Every numbered badge drawn, in paint order. The README walks through a
        #: figure by these numbers, so :meth:`render` requires 1 to N with no gap.
        self.badges: list[int] = []
        self._elements: list[str] = []

    def mark(self) -> int:
        """The current paint position, for a container drawn later with ``behind``."""
        return len(self._elements)

    def rect(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        *,
        fill: str,
        stroke: str = "none",
        stroke_width: float = 1.2,
        radius: float = 0,
        dash: str = "",
    ) -> None:
        """A rectangle; ``radius`` rounds its corners and ``dash`` breaks its border."""
        attributes = [
            f'x="{_number(x)}" y="{_number(y)}" width="{_number(width)}" height="{_number(height)}"'
        ]
        if radius:
            attributes.append(f'rx="{_number(radius)}"')
        attributes.append(f'fill="{fill}"')
        if stroke != "none":
            attributes.append(f'stroke="{stroke}" stroke-width="{_number(stroke_width)}"')
        if dash:
            attributes.append(f'stroke-dasharray="{dash}"')
        self._elements.append(f"<rect {' '.join(attributes)}/>")

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        size: float = TITLE_SIZE,
        bold: bool = False,
        mono: bool = False,
        anchor: str = "start",
        fill: str = INK,
    ) -> None:
        """One line of text whose baseline starts, ends or centres (``anchor``) at ``x, y``."""
        attributes = [
            f'x="{_number(x)}" y="{_number(y)}"',
            f'font-family="{MONO if mono else SANS}" font-size="{_number(size)}"',
        ]
        if bold:
            attributes.append('font-weight="bold"')
        if anchor != "start":
            attributes.append(f'text-anchor="{anchor}"')
        attributes.append(f'fill="{fill}"')
        self._elements.append(f"<text {' '.join(attributes)}>{escape(text)}</text>")

    def line(self, *points: tuple[float, float], arrow: bool = True, dashed: bool = False) -> None:
        """A line through ``points``, ending in an arrowhead unless ``arrow`` is false."""
        start, *rest = points
        d = f"M {_number(start[0])} {_number(start[1])}" + "".join(
            f" L {_number(x)} {_number(y)}" for x, y in rest
        )
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        marker = ' marker-end="url(#arrow)"' if arrow else ""
        self._elements.append(
            f'<path d="{d}" fill="none" stroke="{LINE}" stroke-width="1.5"{dash}{marker}/>'
        )

    @staticmethod
    def fit(text: str, width: float, size: float, *, bold: bool = False, mono: bool = False) -> str:
        """``text``, or a :class:`LayoutError` when it cannot fit ``width`` pixels."""
        needed = text_width(text, size, bold=bold, mono=mono) * FIT_MARGIN
        if needed > width:
            raise LayoutError(
                f"{text!r} needs {needed:.0f} px at {_number(size)} px but its box has "
                f"{width:.0f} px; shorten the label or widen the box"
            )
        return text

    def badge(self, x: float, y: float, number: int) -> None:
        """A numbered black disc centred on ``x, y``: a step of the figure's walk-through."""
        self.badges.append(number)
        side = 2 * BADGE_RADIUS
        self.rect(x - BADGE_RADIUS, y - BADGE_RADIUS, side, side, fill=INK, radius=BADGE_RADIUS)
        self.text(x, y + 4.5, str(number), size=12.5, bold=True, anchor="middle", fill=PAPER)

    def group(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        label: str,
        *,
        colour: str,
        dashed: bool = False,
        badge: int | None = None,
        behind: int | None = None,
    ) -> None:
        """A container: a border, a corner tab in its colour, a label and an optional badge.

        A container's height is usually known only once its contents are
        drawn. ``behind`` takes the :meth:`mark` made before drawing them and
        paints the container underneath everything drawn since.
        """
        first = len(self._elements)
        self.rect(
            x,
            y,
            width,
            height,
            fill=PAPER,
            stroke=colour,
            stroke_width=1.5,
            radius=4,
            dash="6 4" if dashed else "",
        )
        self.rect(x, y, 22, 22, fill=colour, radius=4)
        label_x = x + 30
        if badge is not None:
            self.badge(label_x + BADGE_RADIUS, y + 11, badge)
            label_x += 2 * BADGE_RADIUS + 8
        label_width = x + width - PAD - label_x
        self.text(label_x, y + 16, self.fit(label, label_width, TITLE_SIZE, bold=True), bold=True)
        if behind is not None:
            drawn = self._elements[first:]
            del self._elements[first:]
            self._elements[behind:behind] = drawn

    def tile(
        self,
        x: float,
        y: float,
        width: float,
        title: str,
        lines: Sequence[str] = (),
        *,
        style: Style,
        height: float | None = None,
        badge: int | None = None,
        refs: Sequence[int] = (),
    ) -> float:
        """A box with a bold title and muted detail lines; returns its height.

        ``badge`` numbers the box on its top-left corner. ``refs`` are the
        badges of steps drawn elsewhere that this box takes part in, pinned
        along its top edge from the right.
        """
        natural = 31 + LINE_HEIGHT * len(lines)
        box_height = natural if height is None else height
        self.rect(x, y, width, box_height, fill=style.fill, stroke=style.stroke, radius=6)
        inner = width - 2 * PAD
        top = y + (box_height - natural) / 2
        title_width = inner - 26 * len(refs)
        self.text(x + PAD, top + 20, self.fit(title, title_width, TITLE_SIZE, bold=True), bold=True)
        for index, line in enumerate(lines):
            self.text(
                x + PAD,
                top + 37 + LINE_HEIGHT * index,
                self.fit(line, inner, DETAIL_SIZE),
                size=DETAIL_SIZE,
                fill=MUTED,
            )
        if badge is not None:
            self.badge(x, y, badge)
        for index, ref in enumerate(reversed(refs)):
            self.badge(x + width - PAD - 4 - 26 * index, y, ref)
        return box_height

    def row(
        self,
        x: float,
        y: float,
        width: float,
        name: str,
        details: Sequence[str],
        *,
        style: Style,
        name_width: float,
        mono: bool = False,
    ) -> float:
        """An inventory row: an identifier in monospace, then what it is; returns its height."""
        height = 12 + LINE_HEIGHT * len(details)
        self.rect(
            x, y, width, height, fill=style.fill, stroke=style.stroke, stroke_width=1, radius=5
        )
        name_text = self.fit(name, name_width - 10, ROW_NAME_SIZE, mono=True)
        self.text(x + 10, y + 17.5, name_text, size=ROW_NAME_SIZE, bold=True, mono=True)
        for index, detail in enumerate(details):
            self.text(
                x + 10 + name_width,
                y + 17.5 + LINE_HEIGHT * index,
                self.fit(detail, width - name_width - 20, ROW_DETAIL_SIZE, mono=mono),
                size=ROW_DETAIL_SIZE,
                mono=mono,
                fill=MUTED,
            )
        return height

    def footer(self, height: float, text: str) -> None:
        """A line of small print along the bottom of a figure ``height`` pixels tall."""
        self.text(16, height - 12, self.fit(text, self.width - 32, 10), size=10, fill=FAINT)

    def render(self, height: float) -> str:
        """The figure, ``height`` pixels tall, as a standalone SVG document."""
        steps = sorted(set(self.badges))
        if steps != list(range(1, len(steps) + 1)):
            raise LayoutError(f"a figure's steps are numbered from 1 without a gap, not {steps}")
        size = f'width="{self.width}" height="{_number(height)}"'
        head = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            # The default SVG namespace only: validate_svg_assets.py refuses any other.
            f'<svg xmlns="http://www.w3.org/2000/svg" {size} '
            f'viewBox="0 0 {self.width} {_number(height)}" role="img" aria-labelledby="title desc">',
            f'  <title id="title">{escape(self.title)}</title>',
            f'  <desc id="desc">{escape(self.description)}</desc>',
            "  <defs>",
            '    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
            f'markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{LINE}"/></marker>',
            "  </defs>",
            f'  <rect {size} fill="{PAPER}"/>',
        ]
        return "\n".join([*head, *(f"  {element}" for element in self._elements), "</svg>"]) + "\n"
