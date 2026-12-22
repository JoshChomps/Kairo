"""Draw curves as an SVG picture, with no plotting library.

One chart: curves against a shared x axis, each on the same y axis, with
a grid, tick labels in engineering units and a legend. Enough to see a
start-up, an overshoot or a filter's roll-off; not a plotting package.
"""

from __future__ import annotations

import math
from xml.sax.saxutils import escape

Curve = tuple[tuple[float, ...], tuple[float, ...]]

#: The picture's size and margins, in SVG units.
WIDTH, HEIGHT = 900, 420
LEFT, RIGHT, TOP, BOTTOM = 80, 30, 40, 50
#: The height of one row of the legend. Each row past the first makes the
#: picture taller, so the legend never covers the axis or the curves.
LEGEND_ROW = 16
#: The most points drawn per curve; longer curves are thinned.
MAX_POINTS = 1200
#: Line colours, chosen to stay apart for the common kinds of colour
#: blindness (Okabe and Ito's palette).
COLOURS = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#000000")
#: Dashes for the curves after the colours run out, so no two look alike.
DASHES = ("", "7 4", "2 3")
#: A curve that moves by less than this share of its size is drawn flat:
#: it is under the simulators' own tolerance, and an axis scaled to it
#: would show rounding as if it were a signal.
FLAT = 1e-6
_PREFIXES = {
    -15: "f",
    -12: "p",
    -9: "n",
    -6: "u",
    -3: "m",
    0: "",
    3: "k",
    6: "M",
    9: "G",
}


def engineering(value: float, unit: str) -> str:
    """A number with an SI prefix, for example ``220 us`` or ``1.59 kHz``.

    Args:
        value: The number.
        unit: Its unit; may be empty.

    Returns:
        The text, to four significant figures.
    """
    if value == 0 or not math.isfinite(value):
        return f"{value:g} {unit}".strip()
    # Rounded first, so 999.99 Hz reads as 1 kHz and not as 1000 Hz.
    exponent = _exponent(float(f"{value:.4g}"), unit)
    return f"{value / 10**exponent:.4g} {_PREFIXES[exponent]}{unit}".strip()


def _exponent(value: float, unit: str) -> int:
    """The power of a thousand a number is written in; decibels take no prefix."""
    if value == 0 or unit == "dB":
        return 0
    return max(-15, min(9, math.floor(math.log10(abs(value)) / 3 + 1e-12) * 3))


def _tick_labels(ticks: list[float], unit: str) -> list[str]:
    """Label an axis's ticks in one prefix, with the digits that tell them apart.

    Four significant figures are not enough on an axis that starts far from
    zero: every tick of a 3.3 V rail's ripple read ``3.3 V``.
    """
    if len(ticks) < 2:
        return [engineering(tick, unit) for tick in ticks]
    exponent = _exponent(max(ticks, key=abs), unit)
    step = (ticks[1] - ticks[0]) / 10**exponent
    decimals = max(0, -math.floor(math.log10(step) + 1e-9))
    return [
        f"{tick / 10**exponent:.{decimals}f} {_PREFIXES[exponent]}{unit}".strip()
        for tick in ticks
    ]


def thin(curve: Curve, limit: int = MAX_POINTS) -> Curve:
    """Reduce a curve's points without losing its peaks.

    The curve is cut into equal runs of samples and the lowest and
    highest of each run are kept, in order, so a narrow spike survives.

    Args:
        curve: The x and y values.
        limit: The most points to keep.

    Returns:
        The thinned curve; the curve itself if it is already short.
    """
    x, y = curve
    if len(x) <= limit:
        return curve
    size = math.ceil(len(x) / (limit // 2))
    keep: list[int] = []
    for start in range(0, len(x), size):
        run = range(start, min(start + size, len(x)))
        low = min(run, key=lambda i: y[i])
        high = max(run, key=lambda i: y[i])
        keep.extend(sorted({low, high}))
    if keep[-1] != len(x) - 1:
        keep.append(len(x) - 1)
    return tuple(x[i] for i in keep), tuple(y[i] for i in keep)


def _ticks(low: float, high: float, count: int = 6) -> list[float]:
    """Round tick values covering a range: steps of 1, 2 or 5 times a power of ten."""
    if high <= low:
        return [low]
    raw = (high - low) / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 5, 10) if m * power >= raw)
    # Counted, not summed: a step smaller than the rounding of the values it
    # is added to would never reach the end.
    first, last = math.ceil(low / step - 1e-9), math.floor(high / step + 1e-9)
    return [n * step for n in range(first, last + 1)]


def _log_ticks(low: float, high: float) -> list[float]:
    """Ticks for a logarithmic axis: decades, or finer where few decades fit.

    Args:
        low: The axis's low end, as a power of ten.
        high: Its high end, the same way.
    """
    decades = range(math.floor(low), math.floor(high + 1e-9) + 1)
    for steps in ((1,), (1, 2, 5), (1, 2, 3, 4, 5, 6, 7, 8, 9)):
        ticks = [
            m * 10.0**e
            for e in decades
            for m in steps
            if low - 1e-9 <= math.log10(m * 10.0**e) <= high + 1e-9
        ]
        if len(ticks) >= 3:
            return ticks
    return _ticks(10**low, 10**high)


def _finite(curve: Curve) -> Curve:
    """A curve without the points that are not numbers, such as the gain of nothing."""
    kept = [
        (x, y)
        for x, y in zip(*curve, strict=True)
        if math.isfinite(x) and math.isfinite(y)
    ]
    return tuple(x for x, _ in kept), tuple(y for _, y in kept)


def line_chart(
    curves: dict[str, Curve],
    *,
    title: str,
    x_unit: str,
    y_unit: str,
    log_x: bool = False,
) -> str:
    """Draw curves on one pair of axes.

    Args:
        curves: Each curve's x and y values, by its legend label.
        title: The chart's title.
        x_unit: The unit of x, for the tick labels.
        y_unit: The unit of y.
        log_x: Whether x is drawn on a logarithmic scale, as for
            frequency.

    Returns:
        The SVG document as text.

    Raises:
        ValueError: If there is nothing to draw, or a log axis is asked
            for values that are not all above zero.
    """
    finite = {label: _finite(curve) for label, curve in curves.items()}
    drawn = {label: thin(curve) for label, curve in finite.items() if len(curve[0]) > 1}
    if not drawn:
        raise ValueError("a chart needs at least one curve of two points")
    xs = [v for x, _ in drawn.values() for v in x]
    ys = [v for _, y in drawn.values() for v in y]
    if log_x and min(xs) <= 0:
        raise ValueError("a logarithmic axis needs every x above zero")

    def scale_x(value: float) -> float:
        return math.log10(value) if log_x else value

    x_low, x_high = scale_x(min(xs)), scale_x(max(xs))
    y_low, y_high = min(ys), max(ys)
    size = max(abs(y_low), abs(y_high))
    if y_high - y_low <= FLAT * size:
        middle, half = (y_low + y_high) / 2, 0.1 * size or 1.0
        y_low, y_high = middle - half, middle + half
    margin = 0.05 * (y_high - y_low)
    y_low, y_high = y_low - margin, y_high + margin
    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM
    # About 7 units a character at this size, and room for the line sample.
    column = max(150, 7 * max(len(label) for label in drawn) + 44)
    columns = max(1, plot_w // column)
    height = HEIGHT + LEGEND_ROW * ((len(drawn) - 1) // columns)

    def px(value: float) -> float:
        return LEFT + (scale_x(value) - x_low) / ((x_high - x_low) or 1.0) * plot_w

    def py(value: float) -> float:
        return TOP + (y_high - value) / (y_high - y_low) * plot_h

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" '
        f'font-family="sans-serif" font-size="12">',
        f'<rect width="{WIDTH}" height="{height}" fill="white"/>',
        f'<text x="{LEFT}" y="22" font-size="15" font-weight="bold">'
        f"{escape(title)}</text>",
    ]
    y_ticks = _ticks(y_low, y_high)
    for tick, words in zip(y_ticks, _tick_labels(y_ticks, y_unit), strict=True):
        y = py(tick)
        out.append(
            f'<line x1="{LEFT}" y1="{y:.1f}" x2="{WIDTH - RIGHT}" y2="{y:.1f}" '
            'stroke="#dddddd"/>'
        )
        out.append(
            f'<text x="{LEFT - 6}" y="{y + 4:.1f}" text-anchor="end">'
            f"{escape(words)}</text>"
        )
    if log_x:
        x_ticks = _log_ticks(x_low, x_high)
        x_words = [engineering(tick, x_unit) for tick in x_ticks]
    else:
        x_ticks = _ticks(x_low, x_high, 8)
        x_words = _tick_labels(x_ticks, x_unit)
    for tick, words in zip(x_ticks, x_words, strict=True):
        x = px(tick)
        out.append(
            f'<line x1="{x:.1f}" y1="{TOP}" x2="{x:.1f}" y2="{HEIGHT - BOTTOM}" '
            'stroke="#dddddd"/>'
        )
        out.append(
            f'<text x="{x:.1f}" y="{HEIGHT - BOTTOM + 16}" text-anchor="middle">'
            f"{escape(words)}</text>"
        )
    out.append(
        f'<rect x="{LEFT}" y="{TOP}" width="{plot_w}" height="{plot_h}" '
        'fill="none" stroke="#333333"/>'
    )
    for index, (label, (x, y)) in enumerate(drawn.items()):
        colour = COLOURS[index % len(COLOURS)]
        dash = DASHES[index // len(COLOURS) % len(DASHES)]
        stroke = f'stroke="{colour}"' + (f' stroke-dasharray="{dash}"' if dash else "")
        points = " ".join(f"{px(a):.1f},{py(b):.1f}" for a, b in zip(x, y, strict=True))
        out.append(
            f'<polyline points="{points}" fill="none" {stroke} stroke-width="1.6"/>'
        )
        legend_x = LEFT + 10 + (index % columns) * column
        legend_y = HEIGHT - 12 + (index // columns) * LEGEND_ROW
        out.append(
            f'<line x1="{legend_x}" y1="{legend_y - 4}" x2="{legend_x + 18}" '
            f'y2="{legend_y - 4}" {stroke} stroke-width="3"/>'
        )
        out.append(f'<text x="{legend_x + 24}" y="{legend_y}">{escape(label)}</text>')
    out.append("</svg>")
    return "\n".join(out) + "\n"
