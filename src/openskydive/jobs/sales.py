"""Job: "take last month's sales from the CSV in Downloads and make a chart in PowerPoint".

The CSV is read as a file, not through Excel's window: Excel changes dates and long numbers while it opens a CSV. The
chart is a real PowerPoint chart that can be edited, in a new presentation, and it is read back from the saved file.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates, choose_file
from openskydive.state import clean, words

log = logging.getLogger(__name__)

DATE_NAMES = ("date", "day", "sold on", "order date", "jour")
AMOUNT_NAMES = ("amount", "total", "revenue", "sales", "value", "price", "net", "montant", "prix", "ventes", "chiffre")
GROUP_NAMES = ("category", "product", "type", "group", "department", "region", "item", "catégorie", "produit", "rayon")
# More bars than this cannot be read on a slide; the smallest become "Other".
MAX_BARS = 12


def run(job: Job) -> Result:
    """Chart one month of a sales CSV by category on a new slide."""
    folder = job.world.downloads() if re.search(r"\bdownloads?\b|téléchargements", job.goal, re.IGNORECASE) else None
    path = _find(job, folder)
    job.tell(f"Reading {path.name}")
    try:
        table = tabular.read_csv(path)
        top = tabular.header_row(table.rows)
    except (OSError, ValueError) as exc:
        raise JobError(f"I could not read {path.name}: {exc}") from exc
    names = [str(cell).strip() for cell in table.rows[top]]
    rows = [row + [""] * (len(names) - len(row)) for row in table.rows[top + 1 :] if any(c.strip() for c in row)]
    date_at, amount_at = _date_column(job, names, rows), _amount_column(job, names, rows)
    order, point = _formats(job, names, rows, date_at, amount_at)
    group_at = _group_column(job, names, rows, {date_at, amount_at})

    first, last = _month(job)
    title = f"Sales {first:%B %Y}"
    totals: Counter[str] = Counter()
    sums: dict[str, Decimal] = {}
    codes: set[str] = set()
    used: list[int] = []
    unread: list[int] = []
    for number, row in enumerate(rows):
        day, amount = tabular.read_date(row[date_at], order), tabular.read_amount(row[amount_at], point)
        if day is None or (amount is None and first <= day <= last):
            if not _is_total(row):
                unread.append(number)
            continue
        if not first <= day <= last or amount is None:
            continue
        group = " ".join(row[group_at].split()) if group_at is not None else f"{day:%d %b}"
        group = group or "(no category)"
        totals[group] += 1
        sums[group] = sums.get(group, Decimal()) + amount
        codes.add(tabular.currency(row[amount_at]) or tabular.currency(names[amount_at]))
        used.append(number)
    if not used:
        raise JobError(f"{path.name} has no rows dated {first:%B %Y}, so I made no chart")
    if len(codes - {""}) > 1:
        raise JobError(f"the amounts are in different currencies ({', '.join(sorted(codes))}), which I cannot add up")
    code = next(iter(codes - {""}), "")

    # The second way to the total starts from the file again and knows nothing of the groups.
    again = sum((_again(path, n, amount_at, point) for n in used), Decimal())
    total = sum(sums.values(), Decimal())
    job.check(
        f"the total {tabular.money(total, code)} equals the sum of the {len(used)} rows of the file", again == total
    )
    if again != total:
        raise JobError("the totals by category do not add up to the rows of the file, so I made no chart")

    bars = sorted(sums.items(), key=lambda pair: pair[1], reverse=True) if group_at is not None else list(sums.items())
    if len(bars) > MAX_BARS and group_at is not None:
        rest = bars[MAX_BARS - 1 :]
        bars = [*bars[: MAX_BARS - 1], (f"Other ({len(rest)})", sum((v for _, v in rest), Decimal()))]
    by = names[group_at] if group_at is not None else "day"
    target = job.output(title, "pptx")
    job.changing()
    job.tell("Making the slide")
    make_slide(target, title, f"{names[amount_at]}{f' ({code})' if code else ''} by {by}", bars)
    ok = read_chart(target) == (title, [(name, float(value)) for name, value in bars])
    job.check("the slide holds the title and the chart with these numbers", ok)
    if unread:
        shown = ", ".join(str(top + 2 + n) for n in unread[:8])
        job.note(f"Left out {len(unread)} rows whose date or amount I could not read (about line {shown}).")
    if ok:
        job.world.open_file(target)
    lines = [f"{name}: {tabular.money(value, code)}" for name, value in bars]
    return job.done(
        f"The chart of {first:%B %Y} is in {target.name}: {tabular.money(total, code)} from {len(used)} rows.", lines
    )


def _find(job: Job, folder: Path | None) -> Path:
    found = candidates(job, ("sales", "sale", "ventes", "orders", "revenue"), ("csv",), folder)
    where = "in Downloads" if folder else "among your files"
    if not found:
        found = candidates(job, (), ("csv",), folder)
        if not found:
            raise JobError(f"there is no CSV file {where}")
        names = [f"{f.path.name}" for f in found]
        if len(found) == 1:
            if not job.go_ahead(f"No CSV {where} has sales in its name. Use {names[0]}?", ""):
                raise JobError("I made no chart")
            return found[0].path
        return found[job.choose(f"No CSV {where} has sales in its name. Which one do you mean?", names)].path
    newest = bool(words(job.goal) & {"newest", "latest", "dernier"})
    return choose_file(job, found, "Several CSV files fit. Which one has the sales?", newest=newest)


def _share(rows: list[list[str]], at: int, fits: object) -> float:
    cells = [row[at] for row in rows[:500] if row[at].strip()]
    return sum(1 for c in cells if fits(c)) / len(cells) if cells and callable(fits) else 0.0


def _date_column(job: Job, names: list[str], rows: list[list[str]]) -> int:
    fitting = [i for i in range(len(names)) if _share(rows, i, tabular.readings) >= 0.8]
    if not fitting:
        raise JobError("no column of the CSV holds dates")
    named = [i for i in tabular.column(names, DATE_NAMES) if i in fitting]
    if len(fitting) > 1 and len(named) != 1:
        options = named or fitting
        return options[job.choose("Which column has the date of the sale?", [names[i] for i in options])]
    return (named or fitting)[0]


def _amount_column(job: Job, names: list[str], rows: list[list[str]]) -> int:
    def is_number(cell: str) -> bool:
        return tabular._digits(cell) is not None and not tabular.readings(cell)

    fitting = [i for i in range(len(names)) if _share(rows, i, is_number) >= 0.8]
    named = [i for i in tabular.column(names, AMOUNT_NAMES) if i in fitting]
    options = named or fitting
    if not options:
        raise JobError("no column of the CSV holds amounts")
    return options[job.choose("Which column has the amount to add up?", [names[i] for i in options])]


def _group_column(job: Job, names: list[str], rows: list[list[str]], taken: set[int]) -> int | None:
    named = [i for i in tabular.column(names, GROUP_NAMES) if i not in taken]
    if len(named) > 1:
        # "Category" next to "Product": the first name in GROUP_NAMES is the usual one to group by.
        exact = [i for name in GROUP_NAMES for i in named if words(names[i]) == words(name)]
        return (
            exact[0] if exact else named[job.choose("Which column should the chart show?", [names[i] for i in named])]
        )
    if named:
        return named[0]
    # A column of words that repeat is a grouping; one where every row differs is a name or a number.
    counts = {i: len({row[i] for row in rows}) for i in range(len(names)) if i not in taken}
    repeating = [i for i, n in counts.items() if 1 < n <= max(2, len(rows) // 3) and not _share(rows, i, str.isdigit)]
    return min(repeating, key=lambda i: counts[i]) if repeating else None


def _formats(
    job: Job, names: list[str], rows: list[list[str]], date_at: int, amount_at: int
) -> tuple[tabular.Order | None, tabular.Point]:
    dates, amounts = [r[date_at] for r in rows], [r[amount_at] for r in rows]
    order = tabular.date_order(dates)
    example = next((d for d in dates if tabular.is_ambiguous(d)), None)
    if order is None and example is not None:
        both = tabular.readings(example)
        options: list[tabular.Order] = ["dmy", "mdy"]
        shown = [f"{both[o]:%d %B %Y}" for o in options]
        order = options[job.choose(f"The dates can be read two ways. Which day is {clean(example, 20)}?", shown)]
    point = tabular.decimal_point(amounts)
    if point is None:
        example = next(a for a in amounts if re.search(r"\d[.,]\d{3}$", a.strip()) or "," in a or "." in a)
        points: list[tabular.Point] = [".", ","]
        shown = [tabular.money(tabular.read_amount(example, p) or Decimal()) for p in points]
        point = points[job.choose(f"How much is {clean(example, 20)} in the column {names[amount_at]}?", shown)]
    return order, point


def _month(job: Job) -> tuple[dt.date, dt.date]:
    """Return the month that the request names, "last month" if it names none."""
    today = job.world.now().date()
    said = re.findall(r"[^\W\d_]+", job.goal)
    # "may" and "mar" are also ordinary words; only a capital makes them months.
    named = next((tabular.MONTHS[w.casefold()] for w in said if len(w) > 2 and w[0].isupper() and w.casefold() in
                  tabular.MONTHS), None)  # fmt: skip
    if named is None or re.search(r"last month|mois dernier", job.goal, re.IGNORECASE):
        return tabular.month_before(today)
    year = re.search(r"\b(20\d\d)\b", job.goal)
    chosen = int(year[1]) if year else today.year - (named > today.month)
    first = dt.date(chosen, named, 1)
    return first, (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)


def _is_total(row: list[str]) -> bool:
    """Return whether a row is a total at the end of the list, which must not be counted as a sale."""
    return any(words(cell) & {"total", "totals", "sum", "somme"} for cell in row)


def _again(path: Path, number: int, amount_at: int, point: tabular.Point) -> Decimal:
    table = _cached(path, path.stat().st_mtime_ns)
    return tabular.read_amount(table[number][amount_at], point) or Decimal()


_last: tuple[tuple[Path, int], list[list[str]]] | None = None


def _cached(path: Path, stamp: int) -> list[list[str]]:
    """Read the data rows of the file once more, one time for all rows."""
    global _last  # noqa: PLW0603 - one entry, so that 10,000 rows do not read the file 10,000 times
    if _last is None or _last[0] != (path, stamp):
        rows = tabular.read_csv(path).rows
        _last = (path, stamp), [r for r in rows[tabular.header_row(rows) + 1 :] if any(c.strip() for c in r)]
    return _last[1]


def make_slide(path: Path, title: str, label: str, bars: list[tuple[str, Decimal]]) -> None:
    """Save a presentation with one slide: a title and a bar chart that can be edited in PowerPoint."""
    from pptx import Presentation  # noqa: PLC0415 - only this job needs it
    from pptx.chart.data import CategoryChartData  # noqa: PLC0415
    from pptx.enum.chart import XL_CHART_TYPE  # noqa: PLC0415
    from pptx.util import Inches, Pt  # noqa: PLC0415

    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    heading = slide.shapes.title
    heading.left, heading.top, heading.width, heading.height = Inches(0.6), Inches(0.35), Inches(12.1), Inches(1)
    heading.text = title
    data = CategoryChartData(number_format="#,##0.00")
    data.categories = [name for name, _ in bars]
    data.add_series(label, [float(value) for _, value in bars])
    frame = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(0.6), Inches(1.5), Inches(12.1), Inches(5.6), data
    )
    chart = frame.chart
    chart.has_legend = False
    chart.has_title = True
    chart.chart_title.text_frame.text = label
    chart.chart_title.text_frame.paragraphs[0].runs[0].font.size = Pt(14)
    plot = chart.plots[0]
    plot.has_data_labels, plot.gap_width = True, 60
    plot.data_labels.number_format, plot.data_labels.number_format_is_linked = "#,##0", False
    plot.data_labels.font.size = Pt(12)
    chart.value_axis.has_major_gridlines = False
    chart.category_axis.tick_labels.font.size = Pt(12)
    deck.save(str(path))


def read_chart(path: Path) -> tuple[str, list[tuple[str, float]]]:
    """Return the title and the numbers of the chart on the last slide of a saved presentation."""
    from pptx import Presentation  # noqa: PLC0415

    slide = list(Presentation(str(path)).slides)[-1]
    for shape in slide.shapes:
        if shape.has_chart:
            plot = shape.chart.plots[0]
            title = slide.shapes.title.text_frame.text if slide.shapes.title is not None else ""
            return title, list(zip(map(str, plot.categories), plot.series[0].values, strict=True))
    return "", []
