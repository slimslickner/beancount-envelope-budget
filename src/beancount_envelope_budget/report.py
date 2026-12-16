"""A neutral, read-only view of a budget result.

Both the CLI and the Fava report render from :func:`build_view`, so the terminal
and the web page cannot disagree about the numbers. This module is pure: no I/O
and no Fava or CLI imports. The one exception is :func:`today_month`, which reads
the wall clock to pick a default month — a display concern that the CLI and the
Fava report share from here rather than each reimplement.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from beancount_envelope_budget.core import (
    POOL,
    ActivityEvent,
    AllocationEvent,
    BudgetResult,
    Diagnostic,
    Envelope,
    EnvelopeReport,
    MonthRow,
    Plan,
    entry_hash,
    month_of,
    row_for,
    row_index,
)
from beancount_envelope_budget.schema import Severity

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "BUDGET_OVER_SAVING_FACTOR",
    "BUDGET_SHORT_WINDOW",
    "BUDGET_WINDOW",
    "OVERVIEW_ROLLING",
    "OVERVIEW_SPARK",
    "SUGGESTION_HEADERS",
    "SUGGESTION_LEGEND",
    "SUGGESTION_NOTE",
    "SUGGESTION_WINDOW",
    "TOP_N",
    "AccountRow",
    "ActivityLine",
    "AllocationLine",
    "BudgetEditor",
    "BudgetEditorGroup",
    "BudgetEditorRow",
    "BudgetFooting",
    "BudgetView",
    "CashFlow",
    "CashFlowMonth",
    "Cell",
    "EnvelopeGroup",
    "EnvelopeHistory",
    "EnvelopeView",
    "FundingExplanation",
    "HistoryLine",
    "HistoryMonth",
    "MonthReport",
    "MonthStatus",
    "Overview",
    "OverviewCell",
    "OverviewRow",
    "PlanLine",
    "PoolEntry",
    "PoolLedger",
    "ReportEntry",
    "ReportRow",
    "Reports",
    "SuggestionGroup",
    "SuggestionRow",
    "SuggestionSummary",
    "Suggestions",
    "ViewIndex",
    "active_plan",
    "build_budget",
    "build_envelope_history",
    "build_overview",
    "build_reports",
    "build_suggestions",
    "build_view",
    "cleanup_amount",
    "envelope_groups",
    "envelope_history_json",
    "envelope_need",
    "funding_derivation_lines",
    "funding_explanation",
    "funding_explanation_lines",
    "funding_top_up_line",
    "funding_verdict",
    "goal_monthly_contribution",
    "month_cleanup",
    "month_funding",
    "month_statuses",
    "overspend_cover",
    "plan_line_text",
    "plan_target",
    "plan_top_up",
    "pool_entry_text",
    "pool_ledger",
    "pool_ledger_json",
    "prepare_view",
    "suggestion_cells",
    "suggestion_summary_line",
    "to_jsonable",
    "today_month",
]

#: The most activity detail lines shown for a single cell.
MAX_DETAIL = 20

#: The maximum number of months a view may span.
MAX_MONTHS = 3

#: How many envelopes a report ranking lists for each month.
TOP_N = 10

#: The quantum every funding target is rounded to, matching the whole cents the
#: ledger holds and the report displays.
_CENT = Decimal("0.01")


def _round_to_cent(value: Decimal) -> Decimal:
    """Round a funding target to the money the ledger displays.

    A goal's target is ``goal * elapsed / total``, which can carry a sub-cent
    tail (``1000 / 7 = 142.857...``). Balances are whole cents, so comparing the
    raw target with a balance reports a spurious over- or under-funding — the CLI
    can even print an excess of ``0.00``. Rounding the target to the cent keeps
    every comparison at one precision.

    Args:
        value: The resolved target.

    Returns:
        The target rounded to the cent.
    """
    return value.quantize(_CENT)


def _money(value: Decimal | None, currency: str = "") -> str:
    """Format an optional amount for a funding explanation line.

    Args:
        value: The amount, or ``None``.
        currency: The operating currency, appended to the amount when given.

    Returns:
        The amount as ``0.00`` (with the currency appended), or ``-`` when
        there is no amount.

    Examples:
        >>> _money(Decimal("12.5"))
        '12.50'
        >>> _money(Decimal("12.5"), "USD")
        '12.50 USD'
        >>> _money(None)
        '-'
    """
    suffix = f" {currency}" if currency else ""
    return "-" if value is None else f"{value:.2f}{suffix}"


def today_month() -> date:
    """Return the first day of the current month.

    The current month is a wall-clock, display concern, so it is resolved here
    rather than inside the pure :func:`build_view`. The CLI and the Fava report
    both call it to choose the month to show by default, so a future-dated
    directive cannot drag the default window into the future.

    Returns:
        The first day of the local current month.

    Examples:
        >>> today_month().day
        1
    """
    return date.today().replace(day=1)  # noqa: DTZ011 - local today is intended


#: The kind of a pool-ledger line: pool activity, or an allocation leaving it.
POOL_ACTIVITY = "activity"
POOL_ALLOCATION = "allocation"


@dataclass(frozen=True, slots=True)
class PoolEntry:
    """One line in the pool's ledger.

    The pool's balance moves for two reasons: pool activity (income, spending
    charged to the pool, a security's gain, a folded rounding residual) and
    allocations leaving it for an envelope. Both appear here in date order, with
    the balance carried after each line, so the pool's lows are visible.

    Attributes:
        date: The line's date.
        kind: :data:`POOL_ACTIVITY` or :data:`POOL_ALLOCATION`.
        amount: The signed effect on the pool.
        balance: The running pool balance after this line.
        entry_hash: The Beancount hash of the source transaction or directive,
            for linking back to it. It is the same value Beancount's
            ``compare.hash_entry`` yields.
        payee: The transaction's payee, for an activity line.
        transaction_narration: The transaction's narration, for an activity line.
        posting_narration: The posting's ``narration`` metadata, for an activity
            line.
        envelope: The destination envelope, for an allocation line.
    """

    date: date
    kind: str
    amount: Decimal
    balance: Decimal
    entry_hash: str
    payee: str | None = None
    transaction_narration: str | None = None
    posting_narration: str | None = None
    envelope: str | None = None


@dataclass(frozen=True, slots=True)
class PoolLedger:
    """The pool's per-transaction ledger over a window.

    Attributes:
        opening: The pool balance carried into the window.
        entries: The pool's lines within the window, in date order, each
            carrying the running balance from :attr:`opening`.
    """

    opening: Decimal
    entries: tuple[PoolEntry, ...]

    @property
    def low(self) -> Decimal | None:
        """The lowest running balance in the window, or ``None`` when empty.

        Examples:
            >>> from decimal import Decimal
            >>> PoolLedger(
            ...     Decimal(0),
            ...     (
            ...         PoolEntry(date(2024, 1, 2), POOL_ACTIVITY, Decimal(5), Decimal(5), ""),
            ...         PoolEntry(
            ...             date(2024, 1, 3), POOL_ALLOCATION, Decimal(-8), Decimal(-3), ""
            ...         ),
            ...     ),
            ... ).low
            Decimal('-3')
        """
        return min((entry.balance for entry in self.entries), default=None)

    @property
    def low_date(self) -> date | None:
        """The date of the lowest running balance, or ``None`` when empty."""
        if not self.entries:
            return None
        return min(self.entries, key=lambda entry: entry.balance).date


@dataclass(frozen=True, slots=True)
class ActivityLine:
    """One contributing posting behind an activity cell.

    Attributes:
        date: The transaction date.
        amount: The signed effect on the envelope.
        entry_hash: The Beancount hash of the transaction, for linking back to
            it in Fava.
        payee: The transaction's payee, if any.
        transaction_narration: The transaction's narration, if any.
        posting_narration: The posting's own ``narration`` metadata, if any —
            the ``autobean.narration`` convention for describing a line item.
    """

    date: date
    amount: Decimal
    entry_hash: str
    payee: str | None = None
    transaction_narration: str | None = None
    posting_narration: str | None = None


@dataclass(frozen=True, slots=True)
class AllocationLine:
    """One ``allocate`` directive behind a cell's allocated figure.

    Attributes:
        date: The directive's date.
        amount: The amount allocated.
        entry_hash: The Beancount hash of the directive, for linking back to it
            in Fava.
    """

    date: date
    amount: Decimal
    entry_hash: str


@dataclass(frozen=True, slots=True)
class PlanLine:
    """One plan directive for an envelope.

    An envelope's plan is a base, set on its ``open`` directive, plus dated
    overrides from ``plan`` (and clearing ``unplan``) directives. This records
    each so the Fava report can list them all and link back to their source.

    Attributes:
        date: The directive's date.
        entry_hash: The Beancount hash of the directive, for linking back to it
            in Fava.
        monthly: The planned monthly amount, a number or ``"avgN"``, or ``None``.
        priority: The funding priority, lower first, or ``None``.
        goal: The goal total, or ``None``.
        goal_currency: The currency of the goal, or ``None``.
        by: The date the goal should be reached by, or ``None``.
        up_to: A balance ceiling paired with ``monthly``, or ``None``.
        clears: Whether this is an ``unplan`` that resets the plan to defaults.
        base: Whether this is the envelope's ``open`` directive.
    """

    date: date
    entry_hash: str
    monthly: Decimal | str | None = None
    priority: Decimal | None = None
    goal: Decimal | None = None
    goal_currency: str | None = None
    by: date | None = None
    up_to: Decimal | None = None
    clears: bool = False
    base: bool = False


#: The mix of line kinds an envelope history lists, and the order same-day
#: lines sort in: an envelope's own directives frame the month, its allocations
#: and activity move the balance.
_HISTORY_RANK = {
    "open": 0,
    "plan": 1,
    "unplan": 1,
    "activity": 2,
    "allocate": 3,
    "close": 4,
}


@dataclass(frozen=True, slots=True)
class HistoryLine:
    """One action against an envelope, for the drill-down history.

    Attributes:
        date: The action's date.
        kind: ``open``, ``plan``, ``unplan``, ``activity``, ``allocate`` or
            ``close``.
        description: A short human label — the plan change, the payee and
            narration, or the verb.
        amount: The signed effect on the envelope balance; ``0`` for the
            directives that only describe the envelope (``open``, ``plan``,
            ``unplan``, ``close``).
        balance: The running balance after this line.
        entry_hash: The Beancount hash of the source directive, for linking back
            to it in Fava, or ``""`` when there is no source.
    """

    date: date
    kind: str
    description: str
    amount: Decimal
    balance: Decimal
    entry_hash: str = ""


@dataclass(frozen=True, slots=True)
class HistoryMonth:
    """One month of an envelope's history.

    Attributes:
        month: The first day of the month.
        opening: The balance carried in.
        lines: The month's actions, in date order.
        closing: The balance carried out.
        allocated: Money assigned this month.
        activity: The month's summed posting effects.
    """

    month: date
    opening: Decimal
    lines: tuple[HistoryLine, ...]
    closing: Decimal
    allocated: Decimal
    activity: Decimal


@dataclass(frozen=True, slots=True)
class EnvelopeHistory:
    """One envelope's whole history, grouped by month.

    Attributes:
        name: The envelope's name.
        currency: The operating currency.
        found: Whether the envelope exists in the ledger.
        months: The months of the envelope's life, in order.
        plans: Every plan directive for the envelope, for the plan popover.
        has_start: Whether the ledger has a start directive at all.
    """

    name: str
    currency: str
    found: bool
    months: tuple[HistoryMonth, ...] = ()
    plans: tuple[PlanLine, ...] = ()
    has_start: bool = True


#: How each funding status reads in an explanation.
_FUNDING_TEXT = {"under": "under plan", "on": "on plan", "over": "over plan"}


@dataclass(frozen=True, slots=True)
class FundingExplanation:
    """Why an envelope reads under, on or over its plan in a month.

    The report computes an envelope's funding target, the amount credited toward
    it, and the top-up still needed, and classifies it. This records the
    arithmetic behind those figures — the resolved ``monthly`` and its samples,
    the ``up-to`` ceiling, or the goal schedule — so the CLI and Fava can show
    *how* a plan was evaluated, not just the verdict.

    Attributes:
        reference: What the plan is measured against: ``"monthly"``,
            ``"up-to"`` or ``"goal"``.
        target: The figure the envelope should reach this month, or ``None``.
        funded: The amount credited toward the plan.
        top_up: The amount ``fund`` or the prefill would still allocate, never
            negative.
        funding: ``"under"``, ``"on"`` or ``"over"`` the plan, or ``None``.
        opening: The month's opening balance, or ``None``.
        allocated: The money assigned this month, or ``None``.
        closing: The month's closing balance, or ``None``.
        monthly: The resolved ``monthly`` amount — a number, or an ``avgN``
            average — or ``None``.
        up_to: The ``up-to`` balance ceiling, or ``None``.
        goal: The goal total, or ``None``.
        by: The goal deadline, or ``None``.
        months_elapsed: The goal months counted so far, or ``None``.
        months_total: The goal months in total, or ``None``.
        average_months: The ``(month, spending)`` samples an ``avgN`` monthly
            amount averaged, in date order; empty for a plain ``monthly``.
    """

    reference: str
    target: Decimal | None
    funded: Decimal
    top_up: Decimal
    funding: str | None = None
    opening: Decimal | None = None
    allocated: Decimal | None = None
    closing: Decimal | None = None
    monthly: Decimal | None = None
    up_to: Decimal | None = None
    goal: Decimal | None = None
    by: date | None = None
    months_elapsed: int | None = None
    months_total: int | None = None
    average_months: tuple[tuple[date, Decimal], ...] = ()


@dataclass(frozen=True, slots=True)
class Cell:
    """One envelope's or the pool's figures for one month.

    Attributes:
        month: The first day of the month.
        projected: Whether the month lies beyond the computed range.
        opening: The balance carried in.
        allocated: Money assigned this month.
        activity: The summed effects of postings this month.
        closing: The balance carried out.
        detail: The contributing postings, capped at :data:`MAX_DETAIL`.
        detail_total: The full number of contributing postings.
        visible: Whether the row should be shown this month. It is ``False``
            outside the envelope's life — before it opens or after it closes —
            so only the months between ``open`` and ``close`` are shown.
        target: The balance the envelope should hold this month under its plan,
            or ``None`` when it has no funding plan.
        funding: Whether the envelope is ``"under"``, ``"on"`` or ``"over"`` its
            target this month, or ``None`` when there is no target.
        goal: The envelope's goal total this month, or ``None`` when it has
            no goal.
        up_to: The envelope's balance ceiling this month, or ``None`` when it has
            no ``up-to``.
        fill: How full the envelope's ring reads, clamped to ``0`` to ``1``. A
            goal, ``up-to`` or plain ``monthly`` envelope fills in proportion —
            the amount credited toward the plan this month (see
            :meth:`~beancount_envelope_budget.core.EnvelopeReport.funded_at`)
            divided by its ``goal``, its ceiling, or its resolved ``monthly``
            target, so the arc reaches the top exactly on plan. ``None`` when
            there is no plan.
        allocations: The ``allocate`` directives dated in this month, each
            linking back to its source directive.
        pool: For the pool row, the pool's ledger lines in this month, each on
            its own date with the running balance; empty for envelopes.
        explanation: The arithmetic behind the month's plan verdict — its target,
            funded amount and top-up — or ``None`` when the envelope has no
            plan.
        accounts: For the cash row, the cash-leg accounts contributing to the
            closing balance and their balances; empty for envelopes and the
            pool.
    """

    month: date
    projected: bool
    opening: Decimal
    allocated: Decimal
    activity: Decimal
    closing: Decimal
    detail: tuple[ActivityLine, ...]
    detail_total: int
    visible: bool = True
    target: Decimal | None = None
    funding: str | None = None
    goal: Decimal | None = None
    up_to: Decimal | None = None
    fill: Decimal | None = None
    allocations: tuple[AllocationLine, ...] = ()
    pool: tuple[PoolEntry, ...] = ()
    explanation: FundingExplanation | None = None
    accounts: tuple[tuple[str, Decimal], ...] = ()


@dataclass(frozen=True, slots=True)
class EnvelopeView:
    """An envelope and its cells across the view's months.

    Attributes:
        name: The envelope's name.
        plan: The envelope's effective plan as of the view's first month.
        cells: One :class:`Cell` per month, aligned with the view's months.
        parent: The envelope's grouping label, or ``None``.
        plans: Every plan directive for the envelope — its ``open`` base first,
            then each dated ``plan``/``unplan`` change in order — for the Fava
            plan popover.
        note: Free text from the ``open`` directive, or ``None``.
    """

    name: str
    plan: Plan
    cells: tuple[Cell, ...]
    parent: str | None = None
    plans: tuple[PlanLine, ...] = ()
    note: str | None = None

    @property
    def visible(self) -> bool:
        """Whether the envelope is shown in any month of the view.

        A unified table gives each envelope one row spanning the whole window,
        so the row exists when the envelope is visible in at least one of the
        view's months — an envelope opened partway through still spans it.
        The individual :class:`Cell` flags then blank the months outside its
        life.

        Examples:
            >>> cell = Cell(
            ...     month=date(2024, 1, 1),
            ...     projected=False,
            ...     opening=Decimal(0),
            ...     allocated=Decimal(0),
            ...     activity=Decimal(0),
            ...     closing=Decimal(0),
            ...     detail=(),
            ...     detail_total=0,
            ...     visible=False,
            ... )
            >>> EnvelopeView("Groceries", Plan(), (cell,)).visible
            False
        """
        return any(cell.visible for cell in self.cells)


@dataclass(frozen=True, slots=True)
class EnvelopeGroup:
    """Envelopes sharing a parent category, with their combined subtotal.

    Attributes:
        parent: The grouping label, or ``None`` for envelopes with no parent.
        envelopes: The member envelopes, in alphabetical order.
        subtotal: One summed :class:`Cell` per month, aligned with the view's
            months. Its detail is always empty.
    """

    parent: str | None
    envelopes: tuple[EnvelopeView, ...]
    subtotal: tuple[Cell, ...]

    @property
    def visible(self) -> bool:
        """Whether the group is shown in any month of the view.

        A named group keeps its heading row while any member is visible
        somewhere in the window; its :class:`Cell` flags then blank the months
        where no member is open.

        Examples:
            >>> EnvelopeGroup(None, (), ()).visible
            False
        """
        return any(cell.visible for cell in self.subtotal)


@dataclass(frozen=True, slots=True)
class MonthStatus:
    """A month's funding health, summed over the visible envelopes.

    For each month the grid shows, every visible envelope is tallied by its
    status, so the report can summarise the month in its header. The
    ``negative`` count covers any visible envelope whose closing balance is
    negative, planned or not; the funding counts cover the visible planned
    envelopes only, since an unplanned envelope has no target to be judged
    against. A cell that is both negative and under plan is counted in both.

    Attributes:
        negative: How many visible envelopes close negative this month.
        under: How many visible planned envelopes are under plan.
        over: How many visible planned envelopes are over plan.
        on: How many visible planned envelopes are on plan.
    """

    negative: int = 0
    under: int = 0
    over: int = 0
    on: int = 0

    @property
    def worst(self) -> str | None:
        """The month's most pressing status, or ``None`` when nothing applies.

        The ladder runs negative, then under plan, then over plan, then on
        plan, so a month with any overspend reads as such, and a month with no
        planned envelopes and no negative balance has no status at all.

        Returns:
            ``"negative"``, ``"under"``, ``"over"``, ``"on"`` or ``None``.

        Examples:
            >>> MonthStatus(negative=1, under=2).worst
            'negative'
            >>> MonthStatus(on=3).worst
            'on'
            >>> MonthStatus().worst is None
            True
        """
        if self.negative:
            return "negative"
        if self.under:
            return "under"
        if self.over:
            return "over"
        if self.on:
            return "on"
        return None


@dataclass(frozen=True, slots=True)
class BudgetView:
    """The rendered-ready view of a budget over one to three months.

    Attributes:
        has_start: Whether the ledger has a start directive.
        currency: The operating currency.
        months: The months shown, ascending.
        projected: Whether each month is beyond the computed range.
        month_status: One :class:`MonthStatus` per month, aligned with
            :attr:`months`, summarising the visible envelopes.
        envelopes: The envelopes, in alphabetical order.
        groups: The envelopes grouped by parent category, with the parent
            headings in alphabetical order. Envelopes with no parent form a
            headingless group placed last.
        pool: The pool's cells.
        cash: The cash balance cells.
        warnings: The warnings from the computation.
        errors: The errors from the computation.
        nav: Query strings for navigation links, keyed by label.
    """

    has_start: bool
    currency: str
    months: tuple[date, ...]
    projected: tuple[bool, ...]
    envelopes: tuple[EnvelopeView, ...]
    groups: tuple[EnvelopeGroup, ...]
    pool: tuple[Cell, ...]
    cash: tuple[Cell, ...]
    warnings: tuple[Diagnostic, ...]
    errors: tuple[Diagnostic, ...]
    nav: Mapping[str, str]
    month_status: tuple[MonthStatus, ...] = ()


@dataclass(frozen=True, slots=True)
class ReportEntry:
    """One name and amount in a month's report column.

    Attributes:
        name: The entry's label — an envelope name, or ``Cash``/``Pool``.
        amount: The figure for the month.
    """

    name: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class MonthReport:
    """One month's column of a report row.

    Attributes:
        month: The first day of the month.
        entries: The entries shown for the month, in display order.
    """

    month: date
    entries: tuple[ReportEntry, ...]


@dataclass(frozen=True, slots=True)
class ReportRow:
    """One row of the report: a small table per month, side by side.

    Attributes:
        title: The row's label, such as ``Top spending`` or ``Cash and pool``.
        months: One :class:`MonthReport` per report month, newest first.
    """

    title: str
    months: tuple[MonthReport, ...]


@dataclass(frozen=True, slots=True)
class Reports:
    """A full-history, table-only view of a budget, for the Fava report.

    Where :class:`BudgetView` is a ledger-style grid over one to three months,
    the reports view spans every computed month as rows of month columns: the
    cash and pool balances first, then the per-month top spending, allocated and
    ending balance. It is data only; the Fava report renders it as tables.

    Attributes:
        has_start: Whether the ledger has a start directive.
        currency: The operating currency.
        rows: The report rows, in display order.
        name_chars: The length of the longest entry name across the rows, so
            every table's name column can be the same width.
        amount_chars: The length of the longest formatted amount across the
            rows, so every table's amount column can fit it.
        months: The report months, newest first, aligned with every row's
            columns.
        month_status: One :class:`MonthStatus` per month, aligned with
            :attr:`months`, for the funding-by-month overview.
    """

    has_start: bool
    currency: str
    rows: tuple[ReportRow, ...]
    name_chars: int = 0
    amount_chars: int = 0
    months: tuple[date, ...] = ()
    month_status: tuple[MonthStatus, ...] = ()


#: The titles of the report's ranking rows, in display order.
RANKING_TITLES = ("Top spending", "Top allocated", "Top ending balance")

#: The title of the cash-and-pool balance row.
BALANCE_TITLE = "Cash and pool"


def _shift(month: date, delta: int) -> date:
    """Shift a month by a signed number of months.

    Args:
        month: Any date within the month.
        delta: The number of months to shift.

    Returns:
        The first day of the shifted month.
    """
    index = month.year * 12 + (month.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


def _last_day(month: date) -> date:
    """Return the last calendar day of a month.

    Args:
        month: Any date within the month.

    Returns:
        The last day of that month.
    """
    return _shift(month, 1) - timedelta(days=1)


def _maybe_row(rows: tuple[MonthRow, ...], month: date) -> MonthRow | None:
    """Return a monthly row for a month, or ``None`` when out of range.

    Args:
        rows: The rows to search.
        month: The month to find.

    Returns:
        The matching row, or ``None``.
    """
    index = row_index(rows, month)
    return None if index is None else rows[index]


def _avg_window(monthly: str) -> int:
    """Return the window size of an ``avgN`` monthly amount.

    Args:
        monthly: An ``avgN`` string, already validated by the core.

    Returns:
        The window size, ``N``.

    Examples:
        >>> _avg_window("avg6")
        6
    """
    return int(monthly[3:])


def _average_samples(
    report: EnvelopeReport, on: date, window: int
) -> tuple[tuple[date, Decimal], ...]:
    """Collect an envelope's spending over the last ``window`` completed months.

    Each sample is a completed month and the spending charged to the envelope in
    it, oldest first, so an ``avgN`` plan's arithmetic can be shown as well as
    evaluated.

    Args:
        report: The envelope's report.
        on: The date to evaluate.
        window: How many completed months to collect.

    Returns:
        The ``(month, spending)`` samples in date order, omitting months with no
        row.
    """
    anchor = month_of(on)
    samples: list[tuple[date, Decimal]] = []
    for offset in range(1, window + 1):
        row = _maybe_row(report.rows, _shift(anchor, -offset))
        if row is None:
            continue
        samples.append((row.month, -row.activity))
    samples.reverse()
    return tuple(samples)


def _average_spend(report: EnvelopeReport, on: date, window: int) -> Decimal | None:
    """Average an envelope's spending over the last ``window`` completed months.

    Args:
        report: The envelope's report.
        on: The date to evaluate.
        window: How many completed months to average.

    Returns:
        The average spending, or ``None`` when there is no history.
    """
    samples = _average_samples(report, on, window)
    if not samples:
        return None
    return sum((spend for _month, spend in samples), Decimal(0)) / len(samples)


def _monthly_amount(report: EnvelopeReport, on: date) -> Decimal | None:
    """Resolve an envelope's planned monthly amount on a date.

    Args:
        report: The envelope's report.
        on: The date to evaluate.

    Returns:
        The monthly amount — a number, or the average of the last ``avgN``
        completed months of spending, rounded to the cent — or ``None`` when the
        envelope has no ``monthly`` plan (or an ``avgN`` with no history).
    """
    plan = report.envelope.effective(on)
    if isinstance(plan.monthly, Decimal):
        return _round_to_cent(plan.monthly)
    if isinstance(plan.monthly, str):
        average = _average_spend(report, on, _avg_window(plan.monthly))
        return None if average is None else _round_to_cent(average)
    return None


def plan_target(report: EnvelopeReport, on: date) -> Decimal | None:
    """Resolve an envelope's funding target on a date.

    An envelope with a ``monthly`` plan targets that amount (a number, or the
    average of its last ``avgN`` completed months of spending). An envelope with
    an ``up-to`` ceiling targets ``min(up_to, opening + monthly)`` — the balance
    it should reach this month, contributing the month's amount but never
    climbing past the ceiling. A goal envelope with a ``goal`` targets the
    on-track contribution from
    :meth:`~beancount_envelope_budget.core.Envelope.funding_target`, compared
    against its cumulative contributions (see
    :meth:`~beancount_envelope_budget.core.EnvelopeReport.funded_at`) rather than
    its balance. The resolved target is rounded to the cent, because a goal's
    prorated total can carry a sub-cent tail that a whole-cent figure would
    otherwise read as over- or under-funded.

    Args:
        report: The envelope's report.
        on: The date to evaluate.

    Returns:
        The figure the envelope should reach, or ``None`` when it has no plan.

    Examples:
        >>> from decimal import Decimal
        >>> from beancount_envelope_budget.core import Envelope, EnvelopeReport, Plan
        >>> goal = EnvelopeReport(
        ...     Envelope(
        ...         "Emergency",
        ...         date(2026, 1, 1),
        ...         None,
        ...         Plan(
        ...             goal=Decimal("6000"),
        ...             goal_currency="USD",
        ...             by=date(2026, 12, 31),
        ...         ),
        ...         (),
        ...     ),
        ...     (),
        ... )
        >>> plan_target(goal, date(2026, 6, 15))
        Decimal('3000.00')
    """
    plan = report.envelope.effective(on)
    if plan.up_to is not None:
        monthly = _monthly_amount(report, on)
        if monthly is None:
            return _round_to_cent(plan.up_to)
        opening = row_for(report.rows, on).opening
        return _round_to_cent(min(plan.up_to, opening + monthly))
    monthly = _monthly_amount(report, on)
    if monthly is not None:
        return monthly
    target = report.envelope.funding_target(on)
    return None if target is None else _round_to_cent(target)


def active_plan(plans: tuple[PlanLine, ...], month: date) -> PlanLine | None:
    """Return the plan directive in force in a month.

    An envelope's plan is a base, set on its ``open`` directive, plus dated
    ``plan``/``unplan`` overrides. This picks the one that governs a month — the
    latest dated on or before the month's last day — matching the date the rest
    of the view evaluates an envelope's plan at, so the directive shown agrees
    with the funding target beside it.

    Args:
        plans: The envelope's plan directives, base first.
        month: Any date within the month.

    Returns:
        The governing :class:`PlanLine`, or ``None`` when the plan has never
        been set.

    Examples:
        >>> from decimal import Decimal
        >>> plans = (
        ...     PlanLine(date(2024, 1, 1), "base", monthly=Decimal("100"), base=True),
        ...     PlanLine(date(2024, 6, 1), "change", priority=Decimal("1")),
        ... )
        >>> active_plan(plans, date(2024, 1, 1)).entry_hash
        'base'
        >>> active_plan(plans, date(2024, 6, 15)).entry_hash
        'change'
        >>> active_plan(plans, date(2023, 12, 1)) is None
        True
    """
    on = _last_day(month)
    active: PlanLine | None = None
    for line in plans:
        if line.date <= on and (active is None or line.date >= active.date):
            active = line
    return active


def plan_top_up(report: EnvelopeReport, on: date) -> Decimal:
    """Amount to allocate to fund an envelope to its plan target.

    This is the "set the month's allocation to the plan" intent. For a plain
    ``monthly`` envelope it is what is left of the month's planned amount after
    the month's own allocations — the funding is a flow, so a balance carried in
    is not counted. For a goal envelope it is the gap between the on-track target
    and the cumulative contributions already made (see
    :meth:`~beancount_envelope_budget.core.EnvelopeReport.funded_at`). For an
    envelope with an ``up-to`` ceiling, ``monthly`` is a per-month contribution
    allowance: the amount is what is left of that allowance after this month's
    allocations, capped by how far the closing balance still sits below the
    ceiling, so once the envelope is full the amount is zero and spending only
    re-opens room within the allowance. An envelope with no plan has no target,
    so it needs nothing here; use :func:`overspend_cover` for its spending.

    Args:
        report: The envelope's report.
        on: A date in the month to evaluate.

    Returns:
        The amount to allocate, never negative; zero when the plan is met.

    Examples:
        >>> row = MonthRow(date(2026, 10, 1), Decimal(0), Decimal(0), Decimal(0))
        >>> report = EnvelopeReport(
        ...     Envelope(
        ...         "Groceries",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("550")),
        ...         (),
        ...     ),
        ...     (row,),
        ... )
        >>> plan_top_up(report, date(2026, 10, 31))
        Decimal('550.00')
        >>> capped = EnvelopeReport(
        ...     Envelope(
        ...         "Car",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("250"), up_to=Decimal("600")),
        ...         (),
        ...     ),
        ...     (MonthRow(date(2026, 10, 1), Decimal("500"), Decimal(0), Decimal(0)),),
        ... )
        >>> plan_top_up(capped, date(2026, 10, 31))
        Decimal('100.00')
    """
    plan = report.envelope.effective(on)
    if plan.up_to is not None:
        monthly = _monthly_amount(report, on)
        if monthly is None:
            return Decimal(0)
        row = row_for(report.rows, on)
        allowance_left = max(Decimal(0), monthly - row.allocated)
        room = max(Decimal(0), plan.up_to - row.closing)
        return _round_to_cent(min(allowance_left, room))
    target = plan_target(report, on)
    if target is None:
        return Decimal(0)
    return max(Decimal(0), target - report.funded_at(on))


def overspend_cover(report: EnvelopeReport, on: date) -> Decimal:
    """Amount to allocate to bring a negative closing balance to zero.

    This is the "cover overspending on the balance" intent: how far the month
    closed below zero. An envelope that ends the month positive — or that has no
    spending — needs nothing.

    Args:
        report: The envelope's report.
        on: A date in the month to evaluate.

    Returns:
        The amount to allocate, never negative.

    Examples:
        >>> row = MonthRow(
        ...     date(2026, 10, 1), Decimal("0.00"), Decimal("50.00"), Decimal("-100.00")
        ... )
        >>> report = EnvelopeReport(
        ...     Envelope("Groceries", date(2026, 10, 1), None, Plan(), ()),
        ...     (row,),
        ... )
        >>> overspend_cover(report, date(2026, 10, 31))
        Decimal('50.00')
    """
    return max(Decimal(0), -row_for(report.rows, on).closing)


def envelope_need(report: EnvelopeReport, on: date) -> Decimal:
    """Amount to allocate to fully fund one envelope for a month.

    The greater of its plan top-up (:func:`plan_top_up`) and its overspend cover
    (:func:`overspend_cover`), so funding it satisfies both the plan and a
    negative balance. This backs the "fully fund" month action; the per-envelope
    "add allocation" form offers the two intents separately instead.

    Args:
        report: The envelope's report.
        on: A date in the month to evaluate.

    Returns:
        The amount to allocate, never negative.

    Examples:
        >>> row = MonthRow(date(2026, 10, 1), Decimal(0), Decimal(0), Decimal(-100))
        >>> report = EnvelopeReport(
        ...     Envelope(
        ...         "Groceries",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("550")),
        ...         (),
        ...     ),
        ...     (row,),
        ... )
        >>> envelope_need(report, date(2026, 10, 31))
        Decimal('550.00')
    """
    return max(plan_top_up(report, on), overspend_cover(report, on))


def cleanup_amount(report: EnvelopeReport, on: date) -> Decimal:
    """Amount to release back to the pool to clear an ``up-to`` overshoot.

    Only an envelope with an ``up-to`` ceiling has a stock target to overshoot:
    its funded amount is its closing balance, so a balance above the ceiling
    means it holds money the plan does not want — an over-allocation or a
    refund. The cleanup releases that excess and brings the balance back to the
    ceiling, after which the month reads on plan again. A plain ``monthly`` or
    ``avgN`` envelope is a flow and is never swept, and a ``goal`` is a
    cumulative total the plan wants to keep, so both return zero. This is the
    one deliberate exception to "balances always carry forward".

    The returned amount is positive; a caller writes it as a negative
    allocation.

    Args:
        report: The envelope's report.
        on: A date in the month to evaluate.

    Returns:
        The amount to release, never negative; zero when nothing sits above the
        ceiling (or the envelope has no ``up-to`` plan).

    Examples:
        >>> row = MonthRow(date(2026, 10, 1), Decimal(0), Decimal("750"), Decimal(0))
        >>> over = EnvelopeReport(
        ...     Envelope(
        ...         "Car",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("250"), up_to=Decimal("600")),
        ...         (),
        ...     ),
        ...     (row,),
        ... )
        >>> cleanup_amount(over, date(2026, 10, 31))
        Decimal('150.00')

        A plain ``monthly`` envelope has nothing to release:

        >>> flow = EnvelopeReport(
        ...     Envelope(
        ...         "Groceries",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("550")),
        ...         (),
        ...     ),
        ...     (row,),
        ... )
        >>> cleanup_amount(flow, date(2026, 10, 31))
        Decimal('0')
    """
    plan = report.envelope.effective(on)
    if plan.up_to is None:
        return Decimal(0)
    excess = row_for(report.rows, on).closing - plan.up_to
    return _round_to_cent(max(Decimal(0), excess))


def funding_explanation(
    report: EnvelopeReport,
    on: date,
) -> FundingExplanation | None:
    """Explain how an envelope's plan is evaluated in a month.

    Gathers the arithmetic behind the month's verdict: the resolved
    ``monthly`` amount (and the spending an ``avgN`` averaged), the ``up-to``
    ceiling or the goal schedule, the funding target, the amount credited toward
    it, and the top-up still needed. Pure, so the CLI and Fava render one
    explanation. Returns ``None`` when the envelope has no plan.

    Args:
        report: The envelope's report.
        on: A date in the month to evaluate.

    Returns:
        The :class:`FundingExplanation`, or ``None`` when the envelope has no
        ``monthly``, ``up-to`` or ``goal`` plan.

    Examples:
        >>> row = MonthRow(date(2026, 10, 1), Decimal(0), Decimal(300), Decimal("-100"))
        >>> report = EnvelopeReport(
        ...     Envelope(
        ...         "Groceries",
        ...         date(2026, 10, 1),
        ...         None,
        ...         Plan(monthly=Decimal("550")),
        ...         (),
        ...     ),
        ...     (row,),
        ... )
        >>> explanation = funding_explanation(report, date(2026, 10, 31))
        >>> explanation.reference, explanation.funded, explanation.top_up
        ('monthly', Decimal('300'), Decimal('250.00'))
    """
    plan = report.envelope.effective(on)
    if plan.up_to is not None:
        reference = "up-to"
    elif plan.monthly is not None:
        reference = "monthly"
    elif plan.goal is not None:
        reference = "goal"
    else:
        return None
    row = row_for(report.rows, on)
    target = plan_target(report, on)
    funded = report.funded_at(on)
    top_up = plan_top_up(report, on)
    if reference == "up-to":
        funding = "on" if top_up == 0 else "under"
    else:
        funding = _funding(target, funded)
    schedule = report.envelope.goal_schedule(on) if reference == "goal" else None
    return FundingExplanation(
        reference=reference,
        target=target,
        funded=funded,
        top_up=top_up,
        funding=funding,
        opening=row.opening,
        allocated=row.allocated,
        closing=row.closing,
        monthly=_monthly_amount(report, on),
        up_to=plan.up_to,
        goal=plan.goal,
        by=plan.by,
        months_elapsed=schedule.elapsed if schedule is not None else None,
        months_total=schedule.total if schedule is not None else None,
        average_months=(
            _average_samples(report, on, _avg_window(plan.monthly))
            if isinstance(plan.monthly, str)
            else ()
        ),
    )


def funding_derivation_lines(
    explanation: FundingExplanation,
    currency: str = "",
) -> tuple[str, ...]:
    """Render the arithmetic behind a funding target, without the verdict.

    The lines spell out the target's formula and what the funded amount is
    measured from — the completed months an ``avgN`` averaged, the ``up-to``
    ceiling, or the goal schedule. Split out from
    :func:`funding_explanation_lines` so the Fava closing popover can lead with
    the verdict and the funded fraction, then show these lines beneath, while
    the CLI's ``explain`` composes them the other way round.

    Args:
        explanation: The explanation to render.
        currency: The operating currency, appended to each amount when given.

    Returns:
        The derivation lines.

    Examples:
        >>> from decimal import Decimal
        >>> explanation = FundingExplanation(
        ...     reference="monthly",
        ...     target=Decimal("550"),
        ...     funded=Decimal("500"),
        ...     top_up=Decimal("50"),
        ...     funding="under",
        ...     opening=Decimal(0),
        ...     allocated=Decimal("500"),
        ...     monthly=Decimal("550"),
        ... )
        >>> funding_derivation_lines(explanation)
        ('monthly 550.00 = plan', 'target 550.00 = monthly 550.00', 'funded 500.00 = allocated 500.00')
    """
    lines: list[str] = []
    if explanation.reference == "goal":
        window = ""
        if explanation.months_elapsed is not None and explanation.months_total:
            window = (
                f" ({explanation.months_elapsed}/{explanation.months_total} months)"
            )
        deadline = f" to {explanation.by}" if explanation.by is not None else ""
        lines.append(
            f"target {_money(explanation.target, currency)} = goal "
            f"{_money(explanation.goal, currency)}{window}{deadline}"
        )
        lines.append(
            f"funded {_money(explanation.funded, currency)} = cumulative contributions"
        )
    elif explanation.reference == "up-to":
        lines.append(
            f"target {_money(explanation.target, currency)} = min(ceiling "
            f"{_money(explanation.up_to, currency)}, opening "
            f"{_money(explanation.opening, currency)}"
            f" + monthly {_money(explanation.monthly, currency)})"
        )
        lines.append(f"funded {_money(explanation.funded, currency)} = closing balance")
    else:
        if explanation.average_months:
            samples = ", ".join(
                f"{month:%Y-%m} {spend:.2f}"
                for month, spend in explanation.average_months
            )
            lines.append(
                f"monthly {_money(explanation.monthly, currency)} = average of "
                f"{samples}"
            )
        else:
            lines.append(f"monthly {_money(explanation.monthly, currency)} = plan")
        lines.append(
            f"target {_money(explanation.target, currency)} = monthly "
            f"{_money(explanation.monthly, currency)}"
        )
        lines.append(
            f"funded {_money(explanation.funded, currency)} = allocated "
            f"{_money(explanation.allocated, currency)}"
        )
    return tuple(lines)


def funding_verdict(
    explanation: FundingExplanation,
    currency: str = "",
) -> str | None:
    """Describe how an envelope's funded amount compares with its target.

    Splits the "under plan by X" / "on plan" / "over plan by X" verdict out of
    :func:`funding_explanation_lines` so the Fava closing popover can lead with
    it, beside the funded fraction.

    Args:
        explanation: The explanation to render.
        currency: The operating currency, appended to each amount when given.

    Returns:
        The verdict line, or ``None`` when there is no funding status.

    Examples:
        >>> explanation = FundingExplanation(
        ...     reference="monthly",
        ...     target=Decimal("550"),
        ...     funded=Decimal("500"),
        ...     top_up=Decimal("50"),
        ...     funding="under",
        ... )
        >>> funding_verdict(explanation)
        'under plan by 50.00'
    """
    if explanation.funding is None:
        return None
    label = _FUNDING_TEXT[explanation.funding]
    difference = (
        None if explanation.target is None else explanation.funded - explanation.target
    )
    if explanation.funding == "under" and difference is not None:
        return f"{label} by {_money(-difference, currency)}"
    if explanation.funding == "over" and difference is not None:
        return f"{label} by {_money(difference, currency)}"
    return label


def funding_top_up_line(
    explanation: FundingExplanation,
    currency: str = "",
) -> str | None:
    """Render the top-up a plan still needs, or ``None`` when it needs none.

    Args:
        explanation: The explanation to render.
        currency: The operating currency, appended to the amount when given.

    Returns:
        The ``top up X`` line, or ``None`` when nothing is left to fund.

    Examples:
        >>> funding_top_up_line(
        ...     FundingExplanation("monthly", Decimal("550"), Decimal("500"), Decimal("50"))
        ... )
        'top up 50.00'
        >>> funding_top_up_line(
        ...     FundingExplanation("monthly", Decimal("550"), Decimal("500"), Decimal(0))
        ... ) is None
        True
    """
    if explanation.top_up <= 0:
        return None
    return f"top up {_money(explanation.top_up, currency)}"


def funding_explanation_lines(
    explanation: FundingExplanation,
    currency: str = "",
) -> tuple[str, ...]:
    """Render a funding explanation as labelled derivation lines.

    The lines spell out the target's formula, what the funded amount is measured
    from, whether the envelope is under, on or over plan, and the top-up the
    plan still needs. Shared by the CLI's ``explain`` command and — via the
    pieces above — the Fava closing popover, so the two cannot disagree.

    Args:
        explanation: The explanation to render.
        currency: The operating currency, appended to each amount when given.

    Returns:
        The derivation lines.

    Examples:
        >>> from decimal import Decimal
        >>> explanation = FundingExplanation(
        ...     reference="monthly",
        ...     target=Decimal("550"),
        ...     funded=Decimal("500"),
        ...     top_up=Decimal("50"),
        ...     funding="under",
        ...     opening=Decimal(0),
        ...     allocated=Decimal("500"),
        ...     monthly=Decimal("550"),
        ... )
        >>> funding_explanation_lines(explanation)
        ('monthly 550.00 = plan', 'target 550.00 = monthly 550.00', 'funded 500.00 = allocated 500.00', 'under plan by 50.00', 'top up 50.00')
    """
    lines = list(funding_derivation_lines(explanation, currency))
    verdict = funding_verdict(explanation, currency)
    if verdict is not None:
        lines.append(verdict)
    top_up = funding_top_up_line(explanation, currency)
    if top_up is not None:
        lines.append(top_up)
    return tuple(lines)


def month_funding(
    result: BudgetResult,
    on: date,
    *,
    available: bool = False,
    reserve: Decimal = Decimal(0),
) -> tuple[list[tuple[str, Decimal]], list[tuple[str, Decimal]]]:
    """Plan a month's funding across every envelope.

    Backs the month-level "fully fund" and "fund with available" actions. Each
    envelope's amount is its :func:`envelope_need`, so a planned envelope is
    funded to its plan and an overspent one is covered. Envelopes are ordered by
    plan ``priority`` (lower first, unplanned last), which matters when the pool
    caps the run.

    Args:
        result: The computed budget.
        on: A date in the month to fund.
        available: Whether to cap the run by the pool, leaving it no lower than
            ``reserve``. When ``False``, every envelope is funded in full.
        reserve: Cash to keep unallocated in the pool, for ``available``.

    Returns:
        The allocations ``(name, amount)``, and — only when ``available`` — the
        shortfalls ``(name, amount)`` that the pool could not cover.

    Examples:
        >>> pool = (MonthRow(date(2026, 1, 1), Decimal(0), Decimal(0), Decimal("250.00")),)
        >>> groceries = EnvelopeReport(
        ...     Envelope(
        ...         "Groceries",
        ...         date(2026, 1, 1),
        ...         None,
        ...         Plan(monthly=Decimal("300")),
        ...         (),
        ...     ),
        ...     (MonthRow(date(2026, 1, 1), Decimal(0), Decimal(0), Decimal(0)),),
        ... )
        >>> result = BudgetResult(
        ...     date(2026, 1, 1),
        ...     "USD",
        ...     (date(2026, 1, 1),),
        ...     (groceries,),
        ...     pool,
        ...     (),
        ...     (),
        ... )
        >>> month_funding(result, date(2026, 1, 31))
        ([('Groceries', Decimal('300.00'))], [])
        >>> month_funding(result, date(2026, 1, 31), available=True)
        ([('Groceries', Decimal('250.00'))], [('Groceries', Decimal('50.00'))])
    """
    remaining = row_for(result.pool, month_of(on)).closing - reserve
    candidates: list[tuple[bool, Decimal, int, str, Decimal]] = []
    for index, report in enumerate(result.envelopes):
        need = envelope_need(report, on)
        if need <= 0:
            continue
        plan = report.envelope.effective(on)
        rank = plan.priority if plan.priority is not None else Decimal(0)
        candidates.append((plan.priority is None, rank, index, report.name, need))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    allocations: list[tuple[str, Decimal]] = []
    unfunded: list[tuple[str, Decimal]] = []
    for _unset, _rank, _index, name, need in candidates:
        if not available:
            allocations.append((name, need))
            continue
        if remaining <= 0:
            unfunded.append((name, need))
            continue
        amount = min(need, remaining)
        remaining -= amount
        allocations.append((name, amount))
        if amount < need:
            unfunded.append((name, need - amount))
    return allocations, unfunded


def month_cleanup(
    result: BudgetResult,
    on: date,
) -> list[tuple[str, Decimal]]:
    """Plan the over-ceiling releases for a month.

    Backs the month-level "clean up" action: every ``up-to`` envelope whose
    balance sits above its ceiling contributes the excess to release, as a
    positive amount the caller writes as a negative allocation. Envelopes with
    no ``up-to`` plan, or a balance at or below their ceiling, contribute
    nothing, so the result is empty when there is nothing to clean up.

    Args:
        result: The computed budget.
        on: A date in the month to clean up.

    Returns:
        The releases ``(name, amount)``, each amount positive.

    Examples:
        >>> pool = (MonthRow(date(2026, 1, 1), Decimal(0), Decimal(0), Decimal(1000)),)
        >>> car = EnvelopeReport(
        ...     Envelope(
        ...         "Car",
        ...         date(2026, 1, 1),
        ...         None,
        ...         Plan(monthly=Decimal("250"), up_to=Decimal("600")),
        ...         (),
        ...     ),
        ...     (MonthRow(date(2026, 1, 1), Decimal(0), Decimal("750"), Decimal(0)),),
        ... )
        >>> result = BudgetResult(
        ...     date(2026, 1, 1), "USD", (date(2026, 1, 1),), (car,), pool, (), ()
        ... )
        >>> month_cleanup(result, date(2026, 1, 31))
        [('Car', Decimal('150.00'))]
    """
    releases: list[tuple[str, Decimal]] = []
    for report in result.envelopes:
        amount = cleanup_amount(report, on)
        if amount > 0:
            releases.append((report.name, amount))
    return releases


def _funding(target: Decimal | None, funded: Decimal) -> str | None:
    """Classify an envelope's funded amount against its funding target.

    Args:
        target: The month's funding target, or ``None``.
        funded: The amount credited toward the plan, from
            :meth:`~beancount_envelope_budget.core.EnvelopeReport.funded_at`.

    Returns:
        ``"under"``, ``"on"`` or ``"over"``, or ``None`` when there is no target.
    """
    if target is None:
        return None
    if funded < target:
        return "under"
    if funded > target:
        return "over"
    return "on"


def _fill(reference: Decimal | None, funded: Decimal) -> Decimal | None:
    """Return how full an envelope is toward a reference figure.

    Args:
        reference: The figure to measure against, or ``None``.
        funded: The amount credited toward the plan, from
            :meth:`~beancount_envelope_budget.core.EnvelopeReport.funded_at`.

    Returns:
        ``funded`` divided by ``reference``, clamped to ``0`` to ``1``, or
        ``None`` when there is no positive reference.

    Examples:
        >>> _fill(Decimal("200"), Decimal("50"))
        Decimal('0.25')
        >>> _fill(Decimal("200"), Decimal("500"))
        Decimal('1')
        >>> _fill(Decimal("0"), Decimal("50")) is None
        True
        >>> _fill(None, Decimal("50")) is None
        True
    """
    if reference is None or reference <= 0:
        return None
    return min(max(funded / reference, Decimal(0)), Decimal(1))


def _sort_key(name: str) -> str:
    """Return the sort key for an envelope or parent name.

    Names sort alphabetically, case-insensitively. A leading number is compared
    as text, not as a value, so a zero-padded prefix (``01``, ``02`` … ``10``)
    controls the order while a bare ``2`` would sort after ``10``.

    Args:
        name: The envelope or parent name.

    Returns:
        The key to sort by.

    Examples:
        >>> sorted(("Groceries", "car", "Rent"), key=_sort_key)
        ['car', 'Groceries', 'Rent']
    """
    return name.casefold()


def pool_ledger(
    result: BudgetResult,
    *,
    start: date | None = None,
    end: date | None = None,
) -> PoolLedger:
    """Build the pool's ledger of transactions and allocations, in a date window.

    The pool's balance moves for two reasons, and both are included: each
    transaction's net pooled effect (income, spending charged to the pool, a
    security's gain; a folded rounding residual is its own line) and allocations
    leaving the pool for an envelope. A transaction is one line, so its internal
    posting order never reads as a dip. Lines are ordered by date, with a day's
    activity before its allocations, so the running balance walks the pool's true
    per-day path. Each line carries the balance after it, so a dip that recovers
    by a month end — which :data:`W001` no longer reports — is still visible.

    ``result`` must have been computed with ``collect_activity=True``, or the
    pool's activity lines are absent and only allocations remain.

    Args:
        result: The computed budget.
        start: The first date to include, or ``None`` for the beginning.
        end: The last date to include, or ``None`` for the end.

    Returns:
        The :class:`PoolLedger`; the opening balance is the pool balance carried
        into the window, and each entry keeps its absolute running balance.
    """
    if result.start is None:
        return PoolLedger(result.pre_start_cash, ())
    # Each line as plain fields, so the running balance is filled in one pass
    # without rebuilding a PoolEntry per line.
    staged: list[
        tuple[date, str, Decimal, str, str | None, str | None, str | None, str | None]
    ] = [
        (
            event.date,
            POOL_ACTIVITY,
            event.amount,
            entry_hash(event.entry) if event.entry is not None else "",
            event.payee,
            event.transaction_narration,
            event.posting_narration,
            None,
        )
        for event in result.activity
        if event.destination == POOL
    ]
    staged += [
        (
            event.date,
            POOL_ALLOCATION,
            -event.amount,
            entry_hash(event.entry) if event.entry is not None else "",
            None,
            None,
            None,
            event.envelope,
        )
        for event in result.allocations
    ]
    # Sort by date and kind, keeping each list's own order within a day; that
    # puts a day's activity before its allocations, as the warning does.
    staged.sort(key=lambda item: (item[0], item[1]))

    balance = result.pre_start_cash
    built: list[PoolEntry] = []
    for when, kind, amount, digest, payee, txn, post, envelope in staged:
        balance += amount
        built.append(
            PoolEntry(
                date=when,
                kind=kind,
                amount=amount,
                balance=balance,
                entry_hash=digest,
                payee=payee,
                transaction_narration=txn,
                posting_narration=post,
                envelope=envelope,
            )
        )

    opening = result.pre_start_cash
    if start is not None:
        opening += sum(
            (entry.amount for entry in built if entry.date < start), Decimal(0)
        )
        built = [entry for entry in built if entry.date >= start]
    if end is not None:
        built = [entry for entry in built if entry.date <= end]
    return PoolLedger(opening, tuple(built))


def pool_entry_text(entry: PoolEntry) -> str:
    """Describe one pool-ledger line, for the CLI and the Fava popover.

    Args:
        entry: The pool entry.

    Returns:
        ``allocate <envelope>`` for an allocation, else ``payee - narration``
        (preferring the posting's narration), or ``(no description)``.

    Examples:
        >>> pool_entry_text(
        ...     PoolEntry(
        ...         date(2024, 1, 5),
        ...         POOL_ALLOCATION,
        ...         Decimal("-500"),
        ...         Decimal("-500"),
        ...         "",
        ...         envelope="Groceries",
        ...     )
        ... )
        'allocate Groceries'
    """
    if entry.kind == POOL_ALLOCATION:
        return f"allocate {entry.envelope}" if entry.envelope else "allocation"
    narration = entry.posting_narration or entry.transaction_narration
    parts = [part for part in (entry.payee, narration) if part]
    return " - ".join(parts) or "(no description)"


def pool_ledger_json(ledger: PoolLedger) -> dict[str, object]:
    """Serialise a pool ledger to plain JSON-compatible data.

    Args:
        ledger: The pool ledger.

    Returns:
        A JSON-serialisable dictionary with fixed two-decimal money strings and
        ISO dates.
    """
    return {
        "opening": f"{ledger.opening:.2f}",
        "entries": [_pool_entry_json(entry) for entry in ledger.entries],
        "low": _money_json(ledger.low),
        "low_date": ledger.low_date.isoformat() if ledger.low_date else None,
    }


@dataclass(frozen=True, slots=True)
class ViewIndex:
    """The history-wide lookups a view slices, built once per ledger load.

    :func:`build_view` derives these from the whole budget on every call — the
    activity detail grouped by envelope and month, the allocations likewise, and
    the pool's full ledger. A caller that renders the view repeatedly for one
    loaded ledger, such as the Fava report, builds a :class:`ViewIndex` once with
    :func:`prepare_view` and passes it back, so a request only slices the months
    it shows.

    Attributes:
        details: The activity events, by ``(destination, month)``.
        allocations: The allocation events, by ``(envelope, month)``.
        ledger: The pool's full ledger.
    """

    details: Mapping[tuple[str, date], list[ActivityEvent]]
    allocations: Mapping[tuple[str, date], list[AllocationEvent]]
    ledger: PoolLedger


def prepare_view(result: BudgetResult) -> ViewIndex:
    """Build the lookups :func:`build_view` slices a view from.

    Args:
        result: The computed budget.

    Returns:
        The :class:`ViewIndex`, ready to pass to :func:`build_view`.
    """
    return ViewIndex(
        details=_detail_index(result.activity),
        allocations=_allocation_index(result.allocations),
        ledger=pool_ledger(result),
    )


def build_view(
    result: BudgetResult,
    month: date | None = None,
    count: int = 1,
    *,
    index: ViewIndex | None = None,
) -> BudgetView:
    """Build a view over one to three months.

    Args:
        result: The computed budget.
        month: The first month to show; defaults to the latest month computed.
            Callers that want the current month — the CLI and the Fava report —
            pass :func:`today_month`, so a future-dated directive does not move
            the default window forward.
        count: The number of months to show, clamped to ``1..MAX_MONTHS``.
        index: The precomputed :func:`prepare_view`, or ``None`` to build one
            here. Pass one to avoid rebuilding the history-wide lookups on every
            call.

    Returns:
        The :class:`BudgetView`. When tracking is not configured, it has
        ``has_start = False`` and no months.

    Examples:
        >>> from decimal import Decimal
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_view(empty).has_start
        False
    """
    count = max(1, min(count, MAX_MONTHS))
    if result.start is None or not result.months:
        return BudgetView(
            has_start=False,
            currency=result.operating_currency,
            months=(),
            projected=(),
            month_status=(),
            envelopes=(),
            groups=(),
            pool=(),
            cash=(),
            warnings=(),
            errors=(),
            nav={},
        )

    first = result.months[0]
    start = month_of(month) if month is not None else result.months[-1]
    start = max(start, first)
    months = tuple(_shift(start, offset) for offset in range(count))
    available = set(result.months)
    projected = tuple(month not in available for month in months)
    if index is None:
        index = prepare_view(result)
    details = index.details
    allocations = index.allocations
    ledger = index.ledger

    envelopes = tuple(
        _envelope_view(report, months, available, details, allocations)
        for report in sorted(
            result.envelopes, key=lambda report: _sort_key(report.name)
        )
    )
    pool = tuple(
        _cell(
            row_for(result.pool, month),
            details.get((POOL, month), []),
            projected=month not in available,
            pool=_pool_entries(ledger, month),
        )
        for month in months
    )
    cash = tuple(_cash_cell(result, month, available) for month in months)
    return BudgetView(
        has_start=True,
        currency=result.operating_currency,
        months=months,
        projected=projected,
        month_status=tuple(_month_status(envelopes, index) for index in range(count)),
        envelopes=envelopes,
        groups=_group(envelopes),
        pool=pool,
        cash=cash,
        warnings=tuple(d for d in result.diagnostics if d.severity is Severity.WARNING),
        errors=tuple(d for d in result.diagnostics if d.severity is Severity.ERROR),
        nav=_nav(start, count),
    )


def month_statuses(
    result: BudgetResult,
    months: tuple[date, ...],
    *,
    index: ViewIndex | None = None,
) -> tuple[MonthStatus, ...]:
    """Summarise each month's funding health, for any months.

    The same tally :func:`build_view` puts in a view's ``month_status``, but for
    an arbitrary set of months, so a caller listing months outside the visible
    window — the Fava report's month strip — can label each with the status the
    grid shows for it. A month's status depends only on that month: each
    envelope's ``visible`` flag follows its own open and close months, not the
    window, so a month summarised here reads the same as in any view that shows
    it. It reuses the envelope views and :func:`_month_status` the grid uses, so
    the two can never disagree.

    Args:
        result: The computed budget.
        months: The months to summarise, ascending.
        index: The precomputed :func:`prepare_view`, or ``None`` to build one
            here. Pass one to avoid rebuilding the history-wide lookups.

    Returns:
        One :class:`MonthStatus` per month, aligned with ``months``.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> month_statuses(empty, ())
        ()
    """
    if not months:
        return ()
    if index is None:
        index = prepare_view(result)
    available = set(result.months)
    envelopes = tuple(
        _envelope_view(report, months, available, index.details, index.allocations)
        for report in result.envelopes
    )
    return tuple(_month_status(envelopes, position) for position in range(len(months)))


def build_reports(
    result: BudgetResult,
    *,
    start: date | None = None,
    end: date | None = None,
    index: ViewIndex | None = None,
) -> Reports:
    """Build a table-only reports view of a budget over a month range.

    Unlike :func:`build_view`, which spans one to three months for the ledger
    grid, this spans a run of computed months as report rows of month columns —
    newest first, so the latest month leads — the cash and pool balances, then
    the per-month top spending, allocated and ending-balance envelopes. It is
    pure and data only, so the Fava report and any future caller share the same
    numbers.

    ``start`` and ``end`` narrow the months shown, for the Fava window's date
    filter. They select whole months: a month is kept when its first day is on
    or after ``start`` and on or before ``end``. The cash and pool balances are
    cumulative, so they are still computed from the whole budget and only
    *displayed* for the months in range, never recomputed from a truncated
    history. The CLI, which has no window, passes neither and spans full
    history.

    Alongside the rows it carries each month's :class:`MonthStatus` (from
    :func:`month_statuses`), so the tab can show a funding-by-month overview that
    lines up with the columns.

    Args:
        result: The computed budget.
        start: The first month to show, or ``None`` for the beginning.
        end: The last month to show, or ``None`` for the end.
        index: The precomputed :func:`prepare_view`, or ``None`` to build one
            here. Pass one to avoid rebuilding the history-wide lookups.

    Returns:
        The :class:`Reports`. When tracking is not configured it has
        ``has_start = False`` and no rows; when the range excludes every month
        it has ``has_start = True`` and no rows.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_reports(empty).has_start
        False
    """
    if result.start is None or not result.months:
        return Reports(
            has_start=False,
            currency=result.operating_currency,
            rows=(),
        )
    months = tuple(
        month
        for month in result.months
        if (start is None or month >= start) and (end is None or month <= end)
    )
    if not months:
        return Reports(
            has_start=True,
            currency=result.operating_currency,
            rows=(),
        )
    # Newest first, so the most recent month is the leftmost column and the
    # report opens on what just happened rather than at the far end of a scroll.
    months = tuple(reversed(months))
    rows = (_balance_row(result, months), *_ranking_rows(result, months))
    return Reports(
        has_start=True,
        currency=result.operating_currency,
        rows=rows,
        name_chars=_report_name_chars(rows),
        amount_chars=_report_amount_chars(rows),
        months=months,
        month_status=month_statuses(result, months, index=index),
    )


def _balance_row(result: BudgetResult, months: tuple[date, ...]) -> ReportRow:
    """Build the cash-and-pool balance row.

    Each month's column carries the cash balance and the pool balance.

    Args:
        result: The computed budget.
        months: The months to show.

    Returns:
        The :class:`ReportRow`.
    """
    return ReportRow(
        BALANCE_TITLE,
        tuple(
            MonthReport(
                month,
                (
                    ReportEntry("Cash", _cash_balance(result, month)),
                    ReportEntry("Pool", row_for(result.pool, month).closing),
                ),
            )
            for month in months
        ),
    )


def _ranking_rows(
    result: BudgetResult,
    months: tuple[date, ...],
) -> tuple[ReportRow, ...]:
    """Rank envelopes by spending, allocation and ending balance each month.

    Only envelopes open in a month are ranked, and only positive figures — an
    envelope that did not spend, was not allocated to, or closed non-positive is
    omitted.

    Args:
        result: The computed budget.
        months: The months to rank.

    Returns:
        The spending, allocation and ending-balance :class:`ReportRow`s.
    """
    spend: list[MonthReport] = []
    allocated: list[MonthReport] = []
    closing: list[MonthReport] = []
    for month in months:
        spend_entries: list[ReportEntry] = []
        allocated_entries: list[ReportEntry] = []
        closing_entries: list[ReportEntry] = []
        for report in result.envelopes:
            if not _open_in(report.envelope, month):
                continue
            row = row_for(report.rows, month)
            if -row.activity > 0:
                spend_entries.append(ReportEntry(report.name, -row.activity))
            if row.allocated > 0:
                allocated_entries.append(ReportEntry(report.name, row.allocated))
            if row.closing > 0:
                closing_entries.append(ReportEntry(report.name, row.closing))
        spend.append(MonthReport(month, _top_entries(spend_entries)))
        allocated.append(MonthReport(month, _top_entries(allocated_entries)))
        closing.append(MonthReport(month, _top_entries(closing_entries)))
    return (
        ReportRow(RANKING_TITLES[0], tuple(spend)),
        ReportRow(RANKING_TITLES[1], tuple(allocated)),
        ReportRow(RANKING_TITLES[2], tuple(closing)),
    )


def _top_entries(entries: list[ReportEntry]) -> tuple[ReportEntry, ...]:
    """Sort ranked entries by amount, largest first, and cap them at ``TOP_N``.

    Args:
        entries: The ranked entries.

    Returns:
        The top entries, ties broken by name.
    """
    ordered = sorted(entries, key=lambda entry: (-entry.amount, _sort_key(entry.name)))
    return tuple(ordered[:TOP_N])


def _report_name_chars(rows: tuple[ReportRow, ...]) -> int:
    """Return the longest entry name across every report row.

    The Fava report uses it to give every column the same width.

    Args:
        rows: The report rows.

    Returns:
        The length of the longest name, or ``0`` when there is none.

    Examples:
        >>> row = ReportRow(
        ...     "Top",
        ...     (MonthReport(date(2024, 1, 1), (ReportEntry("Rent", Decimal(1)),)),),
        ... )
        >>> _report_name_chars((row,))
        4
    """
    return max(
        (
            len(entry.name)
            for row in rows
            for month in row.months
            for entry in month.entries
        ),
        default=0,
    )


def _report_amount_chars(rows: tuple[ReportRow, ...]) -> int:
    """Return the length of the longest formatted amount across every row.

    The Fava report uses it to size every table's amount column to fit its
    widest figure, in the ``f"{amount:.2f}"`` form the report displays.

    Args:
        rows: The report rows.

    Returns:
        The length of the longest amount, or ``0`` when there is none.

    Examples:
        >>> row = ReportRow(
        ...     "Top",
        ...     (MonthReport(date(2024, 1, 1), (ReportEntry("Rent", Decimal("1234.5")),)),),
        ... )
        >>> _report_amount_chars((row,))
        7
    """
    return max(
        (
            len(f"{entry.amount:.2f}")
            for row in rows
            for month in row.months
            for entry in month.entries
        ),
        default=0,
    )


def _open_in(envelope: Envelope, month: date) -> bool:
    """Whether an envelope is open in a month.

    Args:
        envelope: The declared envelope.
        month: The month to test.

    Returns:
        True when the month is on or after the envelope's ``open`` and on or
        before its ``close`` (when it has one).
    """
    return month >= month_of(envelope.opened) and (
        envelope.closed is None or month <= month_of(envelope.closed)
    )


def _pool_entries(ledger: PoolLedger, month: date) -> tuple[PoolEntry, ...]:
    """Return a pool ledger's lines dated within a month.

    Args:
        ledger: The pool ledger.
        month: The month to select.

    Returns:
        The month's pool entries, in order.
    """
    goal = month_of(month)
    return tuple(entry for entry in ledger.entries if month_of(entry.date) == goal)


def _detail_index(
    events: tuple[ActivityEvent, ...],
) -> dict[tuple[str, date], list[ActivityEvent]]:
    """Group activity events by destination and month.

    The events keep their source directive; a cell derives the hash of just the
    lines it shows, so hashing the whole ledger is avoided.

    Args:
        events: The per-posting activity events.

    Returns:
        A mapping from ``(destination, month)`` to its detail events.
    """
    index: dict[tuple[str, date], list[ActivityEvent]] = {}
    for event in events:
        index.setdefault((event.destination, month_of(event.date)), []).append(event)
    return index


def _allocation_index(
    events: tuple[AllocationEvent, ...],
) -> dict[tuple[str, date], list[AllocationEvent]]:
    """Group ``allocate`` directives by envelope and month.

    The events keep their source directive, for the same reason as
    :func:`_detail_index`.

    Args:
        events: The allocation events.

    Returns:
        A mapping from ``(envelope, month)`` to its allocation events.
    """
    index: dict[tuple[str, date], list[AllocationEvent]] = {}
    for event in events:
        index.setdefault((event.envelope, month_of(event.date)), []).append(event)
    return index


def _activity_line(event: ActivityEvent) -> ActivityLine:
    """Build an activity detail line, hashing its source transaction.

    Args:
        event: The activity event, carrying its source transaction.

    Returns:
        The :class:`ActivityLine`.
    """
    return ActivityLine(
        date=event.date,
        amount=event.amount,
        entry_hash=entry_hash(event.entry) if event.entry is not None else "",
        payee=event.payee,
        transaction_narration=event.transaction_narration,
        posting_narration=event.posting_narration,
    )


def _spend_line(event: ActivityEvent) -> ActivityLine:
    """Build an activity line whose amount reads as spend, not as an effect.

    The overview's cells read spend as positive, so a posting's effect on its
    envelope — negative for a purchase, positive for a refund — is negated to
    match the figure the popover hangs from.

    Args:
        event: The activity event, carrying its source transaction.

    Returns:
        The :class:`ActivityLine`, with the amount signed as spend.

    Examples:
        >>> from beancount_envelope_budget.core import ActivityEvent
        >>> _spend_line(
        ...     ActivityEvent("Groceries", date(2024, 1, 1), Decimal("-5"))
        ... ).amount
        Decimal('5')
    """
    line = _activity_line(event)
    return ActivityLine(
        date=line.date,
        amount=-line.amount,
        entry_hash=line.entry_hash,
        payee=line.payee,
        transaction_narration=line.transaction_narration,
        posting_narration=line.posting_narration,
    )


def _allocation_line(event: AllocationEvent) -> AllocationLine:
    """Build an allocation line, hashing its source directive.

    Args:
        event: The allocation event, carrying its source directive.

    Returns:
        The :class:`AllocationLine`.
    """
    return AllocationLine(
        date=event.date,
        amount=event.amount,
        entry_hash=entry_hash(event.entry) if event.entry is not None else "",
    )


def _plan_lines(envelope: Envelope) -> tuple[PlanLine, ...]:
    """List every plan directive for an envelope, in order.

    Args:
        envelope: The declared envelope.

    Returns:
        The ``open`` base plan first, then each dated ``plan``/``unplan`` change.
    """
    base = PlanLine(
        date=envelope.opened,
        entry_hash=envelope.source_hash,
        monthly=envelope.plan.monthly,
        priority=envelope.plan.priority,
        goal=envelope.plan.goal,
        goal_currency=envelope.plan.goal_currency,
        by=envelope.plan.by,
        up_to=envelope.plan.up_to,
        base=True,
    )
    history = tuple(
        PlanLine(
            date=change.date,
            entry_hash=change.entry_hash,
            monthly=change.monthly,
            priority=change.priority,
            goal=change.goal,
            goal_currency=change.goal_currency,
            by=change.by,
            up_to=change.up_to,
            clears=change.clears,
        )
        for change in envelope.plans
    )
    return (base, *history)


def plan_line_text(line: PlanLine) -> str:
    """Describe one plan directive in a few words.

    Args:
        line: The plan line.

    Returns:
        A short description, such as ``goal 15000.00 USD · by 2028-06-01``, or
        ``open: monthly 500`` for the base plan.

    Examples:
        >>> plan_line_text(
        ...     PlanLine(date(2024, 1, 1), "", monthly=Decimal("500"), base=True)
        ... )
        'open: monthly 500'
        >>> plan_line_text(PlanLine(date(2024, 2, 1), "", clears=True))
        'clear plan'
    """
    if line.clears:
        return "clear plan"
    parts: list[str] = []
    if line.monthly is not None:
        parts.append(f"monthly {line.monthly}")
    if line.up_to is not None:
        parts.append(f"up to {line.up_to:.2f}")
    if line.priority is not None:
        parts.append(f"priority {line.priority}")
    if line.goal is not None:
        currency = f" {line.goal_currency}" if line.goal_currency else ""
        parts.append(f"goal {line.goal:.2f}{currency}")
    if line.by is not None:
        parts.append(f"by {line.by.isoformat()}")
    label = " · ".join(parts) if parts else "no plan"
    return f"open: {label}" if line.base else label


def build_envelope_history(result: BudgetResult, name: str) -> EnvelopeHistory:
    """Build one envelope's whole history, grouped by month.

    The history is a ledger: every ``custom "envelope"`` directive that acts on
    the envelope — its ``open`` and base plan, each ``plan``/``unplan``, every
    ``allocate`` and its ``close`` — interleaved with the postings that moved it,
    each line carrying the running balance. Only allocations and activity move
    the balance; the plan directives frame the envelope and read as zero-effect.

    Each month's opening and closing come from the envelope's month row, so a
    line-by-line walk always ends on the closing balance the grid shows.

    Args:
        result: The computed budget, with ``collect_activity=True`` for the
            activity lines.
        name: The envelope's name.

    Returns:
        The :class:`EnvelopeHistory`; ``found`` is ``False`` when no such
        envelope exists.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_envelope_history(empty, "Groceries").found
        False
    """
    report = result.envelope(name)
    if report is None:
        return EnvelopeHistory(
            name,
            result.operating_currency,
            found=False,
            has_start=result.start is not None,
        )
    envelope = report.envelope
    events = _history_events(result, envelope)
    rows = {row.month: row for row in report.rows if _open_in(envelope, row.month)}
    # A plan or unplan can be dated after the last month the budget computes, so
    # the history spans every month an event touches, not just the rows. A month
    # with no row holds only zero-effect directives, so it carries the balance in.
    months: list[HistoryMonth] = []
    carried = report.rows[-1].closing if report.rows else Decimal(0)
    for month in sorted(set(rows) | {m for m in events if _open_in(envelope, m)}):
        row = rows.get(month)
        if row is not None:
            opening, allocated = row.opening, row.allocated
            activity, closing = row.activity, row.closing
        else:
            opening = closing = carried
            allocated = activity = Decimal(0)
        months.append(
            HistoryMonth(
                month=month,
                opening=opening,
                lines=_history_lines(events.get(month, []), opening),
                closing=closing,
                allocated=allocated,
                activity=activity,
            )
        )
        carried = closing
    return EnvelopeHistory(
        name=name,
        currency=result.operating_currency,
        found=True,
        months=tuple(months),
        plans=_plan_lines(envelope),
        has_start=True,
    )


def _history_events(
    result: BudgetResult,
    envelope: Envelope,
) -> dict[date, list[tuple[date, int, str, str, Decimal, str]]]:
    """Gather every history line for an envelope, keyed by month.

    Args:
        result: The computed budget.
        envelope: The declared envelope.

    Returns:
        A mapping from month to its raw ``(date, rank, kind, description,
        amount, entry_hash)`` events, unsorted and without a running balance.
    """
    events: list[tuple[date, int, str, str, Decimal, str]] = []
    for line in _plan_lines(envelope):
        kind = "open" if line.base else "unplan" if line.clears else "plan"
        description = plan_line_text(line)
        if kind == "open" and description == "open: no plan":
            description = "open"
        events.append(
            (
                line.date,
                _HISTORY_RANK[kind],
                kind,
                description,
                Decimal(0),
                line.entry_hash,
            )
        )
    for allocation in result.allocations:
        if allocation.envelope != envelope.name:
            continue
        events.append(
            (
                allocation.date,
                _HISTORY_RANK["allocate"],
                "allocate",
                "allocate",
                allocation.amount,
                entry_hash(allocation.entry) if allocation.entry is not None else "",
            )
        )
    for activity in result.activity:
        if activity.destination != envelope.name:
            continue
        events.append(
            (
                activity.date,
                _HISTORY_RANK["activity"],
                "activity",
                _history_activity_text(activity),
                activity.amount,
                entry_hash(activity.entry) if activity.entry is not None else "",
            )
        )
    if envelope.closed is not None:
        events.append(
            (
                envelope.closed,
                _HISTORY_RANK["close"],
                "close",
                "close",
                Decimal(0),
                envelope.close_hash,
            )
        )
    by_month: dict[date, list[tuple[date, int, str, str, Decimal, str]]] = {}
    for event in events:
        by_month.setdefault(month_of(event[0]), []).append(event)
    return by_month


def _history_lines(
    events: list[tuple[date, int, str, str, Decimal, str]],
    opening: Decimal,
) -> tuple[HistoryLine, ...]:
    """Sort a month's events and walk the running balance.

    Args:
        events: The month's raw events.
        opening: The balance carried into the month.

    Returns:
        The month's lines, in date order, each carrying the running balance.
    """
    balance = opening
    lines: list[HistoryLine] = []
    for when, _rank, kind, description, amount, digest in sorted(
        events, key=lambda event: (event[0], event[1])
    ):
        balance += amount
        lines.append(HistoryLine(when, kind, description, amount, balance, digest))
    return tuple(lines)


def _history_activity_text(event: ActivityEvent) -> str:
    """Describe one activity posting, as ``payee - narration``.

    Args:
        event: The activity event.

    Returns:
        The description, preferring the posting's own narration, or
        ``(no description)``.
    """
    narration = event.posting_narration or event.transaction_narration
    parts = [part for part in (event.payee, narration) if part]
    return " - ".join(parts) or "(no description)"


def envelope_history_json(history: EnvelopeHistory) -> dict[str, object]:
    """Serialise an envelope history for the CLI's ``--json``.

    Args:
        history: The history.

    Returns:
        A JSON-serialisable dictionary with fixed two-decimal money strings.
    """
    return {
        "envelope": history.name,
        "currency": history.currency,
        "found": history.found,
        "months": [
            {
                "month": month.month.isoformat(),
                "opening": _money_json(month.opening),
                "allocated": _money_json(month.allocated),
                "activity": _money_json(month.activity),
                "closing": _money_json(month.closing),
                "lines": [
                    {
                        "date": line.date.isoformat(),
                        "kind": line.kind,
                        "description": line.description,
                        "amount": _money_json(line.amount),
                        "balance": _money_json(line.balance),
                        "entry_hash": line.entry_hash,
                    }
                    for line in month.lines
                ],
            }
            for month in history.months
        ],
    }


def _cell(  # noqa: PLR0913 - the cell's many optional figures share one builder
    row: MonthRow,
    detail: Sequence[ActivityEvent],
    *,
    projected: bool,
    visible: bool = True,
    target: Decimal | None = None,
    funding: str | None = None,
    goal: Decimal | None = None,
    up_to: Decimal | None = None,
    fill: Decimal | None = None,
    allocations: Sequence[AllocationEvent] = (),
    pool: tuple[PoolEntry, ...] = (),
    explanation: FundingExplanation | None = None,
) -> Cell:
    """Build a cell from a monthly row and its detail.

    Args:
        row: The monthly row.
        detail: The contributing postings.
        projected: Whether the month is beyond the computed range.
        visible: Whether the row should be shown for the month.
        target: The month's funding target, or ``None``.
        funding: The month's funding status, or ``None``.
        goal: The month's goal total, or ``None``.
        up_to: The month's balance ceiling, or ``None``.
        fill: How full the envelope is toward its goal, or ``None``.
        allocations: The month's ``allocate`` directives.
        pool: The pool row's ledger lines for the month, if any.
        explanation: The arithmetic behind the month's plan verdict, or ``None``.

    Returns:
        The :class:`Cell`. Its detail lines and allocations are built, and their
        source hashes derived, here — for the ``MAX_DETAIL`` lines it keeps, not
        the whole index.
    """
    return Cell(
        month=row.month,
        projected=projected,
        opening=row.opening,
        allocated=row.allocated,
        activity=row.activity,
        closing=row.closing,
        detail=tuple(_activity_line(event) for event in detail[:MAX_DETAIL]),
        detail_total=len(detail),
        visible=visible,
        target=target,
        funding=funding,
        goal=goal,
        up_to=up_to,
        fill=fill,
        allocations=tuple(_allocation_line(event) for event in allocations),
        pool=pool,
        explanation=explanation,
    )


def _envelope_view(
    report: EnvelopeReport,
    months: tuple[date, ...],
    available: set[date],
    details: Mapping[tuple[str, date], list[ActivityEvent]],
    allocations: Mapping[tuple[str, date], list[AllocationEvent]],
) -> EnvelopeView:
    """Build an envelope view.

    Args:
        report: The envelope's report.
        months: The months shown.
        available: The computed months.
        details: The activity detail index.
        allocations: The allocation index.

    Returns:
        The :class:`EnvelopeView`.
    """
    envelope = report.envelope
    opened_month = month_of(envelope.opened)
    closed_month = month_of(envelope.closed) if envelope.closed is not None else None
    cells: list[Cell] = []
    for month in months:
        row = row_for(report.rows, month)
        on = _last_day(month)
        plan = envelope.effective(on)
        target = plan_target(report, on)
        funded = report.funded_at(on)
        if plan.up_to is not None:
            up_to = plan.up_to
            reference = _round_to_cent(plan.up_to)
            funding = "on" if plan_top_up(report, on) == 0 else "under"
            fill = _fill(reference, funded)
        elif plan.goal is not None:
            up_to = None
            reference = plan.goal
            funding = _funding(target, funded)
            fill = _fill(reference, funded)
        else:
            # A plain monthly plan fills its ring in proportion to the resolved
            # monthly target, like a goal or up-to ring: the month's allocation
            # against the plan, full at the target and clamped above it.
            up_to = None
            funding = _funding(target, funded)
            fill = _fill(target, funded)
        cells.append(
            _cell(
                row,
                details.get((report.name, month), []),
                projected=month not in available,
                visible=month >= opened_month
                and (closed_month is None or month <= closed_month),
                target=target,
                funding=funding,
                goal=plan.goal,
                up_to=up_to,
                fill=fill,
                allocations=allocations.get((report.name, month), []),
                explanation=funding_explanation(report, on),
            )
        )
    return EnvelopeView(
        name=report.name,
        plan=envelope.effective(_last_day(months[0])),
        cells=tuple(cells),
        parent=envelope.parent,
        plans=_plan_lines(envelope),
        note=envelope.note,
    )


def _month_status(envelopes: tuple[EnvelopeView, ...], index: int) -> MonthStatus:
    """Tally one month's envelope statuses for the header summary.

    Args:
        envelopes: The envelopes, each with cells aligned to the view's months.
        index: The month's position in the view.

    Returns:
        The month's :class:`MonthStatus`.
    """
    negative = under = over = on = 0
    for envelope in envelopes:
        cell = envelope.cells[index]
        if not cell.visible:
            continue
        if cell.closing < 0:
            negative += 1
        if cell.funding == "under":
            under += 1
        elif cell.funding == "over":
            over += 1
        elif cell.funding == "on":
            on += 1
    return MonthStatus(negative=negative, under=under, over=over, on=on)


def _group(envelopes: tuple[EnvelopeView, ...]) -> tuple[EnvelopeGroup, ...]:
    """Group envelopes by parent category.

    Args:
        envelopes: The envelopes, in alphabetical order.

    Returns:
        One :class:`EnvelopeGroup` per distinct parent, with the parent
        headings in alphabetical order; envelopes with no parent form a
        headingless group placed last. Each group's members keep the order of
        ``envelopes``.
    """
    buckets: dict[str | None, list[EnvelopeView]] = {}
    for envelope in envelopes:
        buckets.setdefault(envelope.parent, []).append(envelope)
    ordered_parents = sorted(
        (parent for parent in buckets if parent is not None), key=_sort_key
    )
    headings: list[str | None] = [*ordered_parents]
    if None in buckets:
        headings.append(None)
    return tuple(
        EnvelopeGroup(
            parent=parent,
            envelopes=tuple(buckets[parent]),
            subtotal=_subtotal(buckets[parent]),
        )
        for parent in headings
    )


def envelope_groups(
    result: BudgetResult,
) -> tuple[tuple[str | None, tuple[str, ...]], ...]:
    """Group the declared envelopes by parent, in the grid's order.

    The grid orders parent headings alphabetically with the parentless envelopes
    last, and the envelopes alphabetically within each group. The history tab's
    selector mirrors that, so a parent reads as a heading over its envelopes.

    Args:
        result: The computed budget.

    Returns:
        ``(parent, names)`` pairs; ``parent`` is ``None`` for the trailing group
        of envelopes with no parent.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> envelope_groups(BudgetResult(None, "USD", (), (), (), (), ()))
        ()
    """
    buckets: dict[str | None, list[str]] = {}
    for report in result.envelopes:
        buckets.setdefault(report.envelope.parent, []).append(report.name)
    ordered_parents = sorted(
        (parent for parent in buckets if parent is not None), key=_sort_key
    )
    headings: list[str | None] = [*ordered_parents]
    if None in buckets:
        headings.append(None)
    return tuple(
        (parent, tuple(sorted(buckets[parent], key=_sort_key))) for parent in headings
    )


def _subtotal(envelopes: list[EnvelopeView]) -> tuple[Cell, ...]:
    """Sum a group's member cells, month by month.

    Args:
        envelopes: The group's member envelopes.

    Returns:
        One summed :class:`Cell` per month, with no detail.
    """
    if not envelopes:
        return ()
    cells: list[Cell] = []
    for index in range(len(envelopes[0].cells)):
        reference = envelopes[0].cells[index]
        members = [
            envelope.cells[index]
            for envelope in envelopes
            if envelope.cells[index].visible
        ]
        cells.append(
            Cell(
                month=reference.month,
                projected=reference.projected,
                opening=sum((cell.opening for cell in members), Decimal(0)),
                allocated=sum((cell.allocated for cell in members), Decimal(0)),
                activity=sum((cell.activity for cell in members), Decimal(0)),
                closing=sum((cell.closing for cell in members), Decimal(0)),
                detail=(),
                detail_total=0,
                visible=bool(members),
            )
        )
    return tuple(cells)


def _cash_cell(result: BudgetResult, month: date, available: set[date]) -> Cell:
    """Build the cash cell for a month.

    Args:
        result: The computed budget.
        month: The month to show.
        available: The computed months.

    Returns:
        The :class:`Cell`.
    """
    closing = _cash_balance(result, month)
    opening = _cash_balance(result, _shift(month, -1))
    return Cell(
        month=month,
        projected=month not in available,
        opening=opening,
        allocated=Decimal(0),
        activity=closing - opening,
        closing=closing,
        detail=(),
        detail_total=0,
        accounts=_cash_accounts(result, month),
    )


def _cash_accounts(
    result: BudgetResult, month: date
) -> tuple[tuple[str, Decimal], ...]:
    """Return the cash-leg accounts contributing to a month's cash balance.

    Args:
        result: The computed budget.
        month: The month to evaluate.

    Returns:
        The ``(account, balance)`` pairs, or an empty tuple before the range.
    """
    goal = month_of(month)
    if not result.cash or goal < result.months[0]:
        return ()
    index = bisect_left(result.cash, goal, key=lambda row: row.month)
    if index < len(result.cash) and result.cash[index].month == goal:
        return result.cash[index].accounts
    return result.cash[-1].accounts


def _cash_balance(result: BudgetResult, month: date) -> Decimal:
    """Return the cash balance carried into or out of a month.

    Args:
        result: The computed budget.
        month: The month to evaluate.

    Returns:
        The balance for that month, the pre-start cash before the range, or the
        final balance after it.
    """
    goal = month_of(month)
    if not result.cash or goal < result.months[0]:
        return result.pre_start_cash
    index = bisect_left(result.cash, goal, key=lambda row: row.month)
    if index < len(result.cash) and result.cash[index].month == goal:
        return result.cash[index].balance
    return result.cash[-1].balance


def to_jsonable(view: BudgetView) -> dict[str, object]:
    """Serialise a view to plain JSON-compatible data.

    Money is emitted as fixed two-decimal strings and dates as ISO strings, so
    the output is stable and free of floating-point surprises.

    Args:
        view: The view to serialise.

    Returns:
        A JSON-serialisable dictionary.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> to_jsonable(build_view(BudgetResult(None, "USD", (), (), (), (), ())))["has_start"]
        False
    """
    return {
        "has_start": view.has_start,
        "currency": view.currency,
        "months": [month.isoformat() for month in view.months],
        "projected": list(view.projected),
        "month_status": [
            {
                "negative": status.negative,
                "under": status.under,
                "over": status.over,
                "on": status.on,
                "worst": status.worst,
            }
            for status in view.month_status
        ],
        "envelopes": [
            {
                "name": envelope.name,
                "parent": envelope.parent,
                "plan": _plan_json(envelope.plan),
                "plans": [_plan_line_json(line) for line in envelope.plans],
                "cells": [_cell_json(cell) for cell in envelope.cells],
            }
            for envelope in view.envelopes
        ],
        "groups": [
            {
                "parent": group.parent,
                "envelopes": [envelope.name for envelope in group.envelopes],
                "subtotal": [_cell_json(cell) for cell in group.subtotal],
            }
            for group in view.groups
        ],
        "pool": [_cell_json(cell) for cell in view.pool],
        "cash": [_cell_json(cell) for cell in view.cash],
        "warnings": [_diagnostic_json(d) for d in view.warnings],
        "errors": [_diagnostic_json(d) for d in view.errors],
        "nav": dict(view.nav),
    }


def _money_json(value: Decimal | None) -> str | None:
    """Format an optional amount for JSON.

    Args:
        value: The amount, or ``None``.

    Returns:
        A two-decimal string, or ``None``.
    """
    return None if value is None else f"{value:.2f}"


def _ratio_json(value: Decimal | None) -> str | None:
    """Format an optional ratio for JSON.

    Args:
        value: The ratio, or ``None``.

    Returns:
        A four-decimal string, or ``None``.
    """
    return None if value is None else f"{value:.4f}"


def _plan_json(plan: Plan) -> dict[str, object]:
    """Serialise an envelope's effective plan.

    Args:
        plan: The plan.

    Returns:
        A JSON-compatible dictionary.
    """
    monthly: str | None = None
    if isinstance(plan.monthly, Decimal):
        monthly = f"{plan.monthly:.2f}"
    elif isinstance(plan.monthly, str):
        monthly = plan.monthly
    return {
        "monthly": monthly,
        "priority": _money_json(plan.priority),
        "goal": _money_json(plan.goal),
        "goal_currency": plan.goal_currency,
        "by": plan.by.isoformat() if plan.by is not None else None,
        "up_to": _money_json(plan.up_to),
    }


def _pool_entry_json(entry: PoolEntry) -> dict[str, object]:
    """Serialise one pool-ledger line.

    Args:
        entry: The pool entry.

    Returns:
        A JSON-compatible dictionary with a fixed two-decimal money string and
        an ISO date.
    """
    return {
        "date": entry.date.isoformat(),
        "kind": entry.kind,
        "amount": f"{entry.amount:.2f}",
        "balance": f"{entry.balance:.2f}",
        "entry_hash": entry.entry_hash,
        "payee": entry.payee,
        "transaction_narration": entry.transaction_narration,
        "posting_narration": entry.posting_narration,
        "envelope": entry.envelope,
    }


def _cell_json(cell: Cell) -> dict[str, object]:
    """Serialise a cell.

    Args:
        cell: The cell.

    Returns:
        A JSON-compatible dictionary.
    """
    return {
        "month": cell.month.isoformat(),
        "projected": cell.projected,
        "visible": cell.visible,
        "opening": f"{cell.opening:.2f}",
        "allocated": f"{cell.allocated:.2f}",
        "activity": f"{cell.activity:.2f}",
        "closing": f"{cell.closing:.2f}",
        "target": _money_json(cell.target),
        "funding": cell.funding,
        "goal": _money_json(cell.goal),
        "up_to": _money_json(cell.up_to),
        "fill": _ratio_json(cell.fill),
        "detail": [
            {
                "date": line.date.isoformat(),
                "amount": f"{line.amount:.2f}",
                "entry_hash": line.entry_hash,
                "payee": line.payee,
                "transaction_narration": line.transaction_narration,
                "posting_narration": line.posting_narration,
            }
            for line in cell.detail
        ],
        "detail_total": cell.detail_total,
        "allocations": [
            {
                "date": line.date.isoformat(),
                "amount": f"{line.amount:.2f}",
                "entry_hash": line.entry_hash,
            }
            for line in cell.allocations
        ],
        "pool": [_pool_entry_json(entry) for entry in cell.pool],
        "explanation": _explanation_json(cell.explanation),
        "accounts": [
            {"account": account, "balance": f"{balance:.2f}"}
            for account, balance in cell.accounts
        ],
    }


def _explanation_json(
    explanation: FundingExplanation | None,
) -> dict[str, object] | None:
    """Serialise a funding explanation.

    Args:
        explanation: The explanation, or ``None``.

    Returns:
        A JSON-compatible dictionary, or ``None``.
    """
    if explanation is None:
        return None
    return {
        "reference": explanation.reference,
        "target": _money_json(explanation.target),
        "funded": f"{explanation.funded:.2f}",
        "top_up": f"{explanation.top_up:.2f}",
        "funding": explanation.funding,
        "opening": _money_json(explanation.opening),
        "allocated": _money_json(explanation.allocated),
        "closing": _money_json(explanation.closing),
        "monthly": _money_json(explanation.monthly),
        "up_to": _money_json(explanation.up_to),
        "goal": _money_json(explanation.goal),
        "by": explanation.by.isoformat() if explanation.by is not None else None,
        "months_elapsed": explanation.months_elapsed,
        "months_total": explanation.months_total,
        "average_months": [
            {"month": month.isoformat(), "spending": f"{spend:.2f}"}
            for month, spend in explanation.average_months
        ],
    }


def _plan_line_json(line: PlanLine) -> dict[str, object]:
    """Serialise one plan directive.

    Args:
        line: The plan line.

    Returns:
        A JSON-compatible dictionary.
    """
    monthly: str | None = None
    if isinstance(line.monthly, Decimal):
        monthly = f"{line.monthly:.2f}"
    elif isinstance(line.monthly, str):
        monthly = line.monthly
    return {
        "date": line.date.isoformat(),
        "entry_hash": line.entry_hash,
        "monthly": monthly,
        "priority": _money_json(line.priority),
        "goal": _money_json(line.goal),
        "goal_currency": line.goal_currency,
        "by": line.by.isoformat() if line.by is not None else None,
        "up_to": _money_json(line.up_to),
        "clears": line.clears,
        "base": line.base,
    }


def _diagnostic_json(diagnostic: Diagnostic) -> dict[str, object]:
    """Serialise a diagnostic.

    Args:
        diagnostic: The diagnostic.

    Returns:
        A JSON-compatible dictionary.
    """
    return {
        "code": diagnostic.code,
        "severity": diagnostic.severity.value,
        "message": diagnostic.message,
    }


def _nav(start: date, count: int) -> dict[str, str]:
    """Build navigation query strings.

    Args:
        start: The first month shown.
        count: The number of months shown.

    Returns:
        A mapping from a link label to its query string.
    """

    def query(month: date) -> str:
        return f"month={month:%Y-%m}&months={count}"

    return {
        "previous": query(_shift(start, -1)),
        "next": query(_shift(start, 1)),
    }


# --- Plan review ---------------------------------------------------------------

#: The default number of completed months the Plan Review averages over.
SUGGESTION_WINDOW = 12

#: The Plan Review table's column headings, shared by the CLI and the Fava tab.
SUGGESTION_HEADERS = (
    "Envelope",
    "Avg / month",
    "Months",
    "Plan",
    "Under / On / Over",
    "Overspent",
    "Reading",
)

#: Every reading a Plan Review row can carry, with a one-line meaning. Shared by
#: the CLI's legend and the Fava tab's, so the labels are self-documenting.
SUGGESTION_LEGEND = (
    ("no plan", "no monthly or up-to plan"),
    ("no history", "an avgN plan with too few completed months to resolve"),
    (
        "over-saving",
        "a monthly plan above its spending, or an up-to envelope at its ceiling",
    ),
    ("under-saving", "a monthly plan below its spending"),
    ("on track", "spending matches the plan"),
    ("sinking fund", "an up-to envelope filling toward its ceiling"),
    ("over allowance", "an up-to envelope spending above its monthly allowance"),
)

#: A caveat shown with the Plan Review, since its readings are heuristics.
SUGGESTION_NOTE = (
    "Plan Review is an experimental feature. Its readings are heuristics over a "
    "trailing window of completed months, so treat them as guidance, not gospel."
)


@dataclass(frozen=True, slots=True)
class SuggestionRow:
    """One envelope's spending-versus-plan review over the trailing window.

    Attributes:
        name: The envelope's name.
        parent: The envelope's grouping label, or ``None``.
        months: The number of completed months sampled (up to the window).
        average: The average monthly spending over those months.
        planned: The envelope's resolved planned monthly amount — the
            ``monthly`` (a number or an ``avgN`` resolved against history), or
            the ``up-to`` allowance — or ``None`` when it has no such plan. It
            is the figure the months are classified against.
        plan_label: The plan as written, for display — a number, an ``avgN``, or
            ``<monthly> up to <ceiling>`` — or ``"-"`` when there is none.
        reference: What ``planned`` is measured against: ``"monthly"``,
            ``"up-to"`` or ``None``.
        under: The months spending was below that month's plan.
        on: The months spending matched that month's plan.
        over: The months spending was above that month's plan.
        overspent: The months the envelope's closing balance was negative.
        reading: A short, kind-aware interpretation, one of the labels in
            :data:`SUGGESTION_LEGEND`.
    """

    name: str
    parent: str | None
    months: int
    average: Decimal
    planned: Decimal | None
    plan_label: str
    reference: str | None
    under: int
    on: int
    over: int
    overspent: int
    reading: str


@dataclass(frozen=True, slots=True)
class SuggestionGroup:
    """Review rows sharing a parent category.

    Mirrors :class:`EnvelopeGroup`, so the Plan Review tables group and order
    exactly as the Envelopes grid does.

    Attributes:
        parent: The grouping label, or ``None`` for envelopes with no parent.
        rows: The member rows, in alphabetical order.
    """

    parent: str | None
    rows: tuple[SuggestionRow, ...]


@dataclass(frozen=True, slots=True)
class SuggestionSummary:
    """The portfolio-level affordability check for the Plan Review.

    Attributes:
        planned_total: The planned monthly allocation across every envelope
            with a plan — the reviewed envelopes' resolved monthly amounts plus
            each goal envelope's on-track monthly contribution.
        unplanned_average: The summed average spend of open, non-goal envelopes
            with no plan, i.e. the monthly spending the plans do not cover.
        pool_average: The average monthly net pool activity: income, security
            gains and pool-charged spending, i.e. the money the pool receives.
        months: The number of completed months both averages cover.
    """

    planned_total: Decimal
    unplanned_average: Decimal
    pool_average: Decimal
    months: int

    @property
    def surplus(self) -> Decimal:
        """The pool's headroom over the plans and unplanned spending.

        Examples:
            >>> SuggestionSummary(
            ...     Decimal("1000"), Decimal("100"), Decimal("1200"), 12
            ... ).surplus
            Decimal('100')
        """
        return self.pool_average - self.planned_total - self.unplanned_average


@dataclass(frozen=True, slots=True)
class Suggestions:
    """A trailing-window spending-versus-plan review of a budget.

    Attributes:
        has_start: Whether the ledger has a start directive.
        currency: The operating currency.
        window: The requested window, in completed months.
        months: The completed months actually sampled, ascending.
        rows: One :class:`SuggestionRow` per reviewed envelope, in alphabetical
            order.
        groups: The rows grouped by parent, with the parent headings in
            alphabetical order and envelopes with no parent forming a
            headingless group placed last — the same order as the Envelopes
            grid.
        summary: The portfolio affordability check, or ``None`` when there is
            nothing to compare.
    """

    has_start: bool
    currency: str
    window: int
    months: tuple[date, ...]
    rows: tuple[SuggestionRow, ...]
    groups: tuple[SuggestionGroup, ...]
    summary: SuggestionSummary | None


def build_suggestions(
    result: BudgetResult,
    *,
    on: date | None = None,
    window: int = SUGGESTION_WINDOW,
) -> Suggestions:
    """Review each envelope's spending against its plan over a trailing window.

    A read-only analytics view: for every open, non-goal envelope it averages
    the last ``window`` completed months of spending, counts how those months
    fell against the month's plan (under, on or over) and how often the balance
    went negative, and gives a short, kind-aware reading. Goal envelopes —
    funded by contributions, not spending — and closed envelopes are left out.
    The CLI and the Fava Plan Review tab render the same rows. A summary
    compares the total planned monthly allocation against the average monthly
    pool inflow.

    The window is the ``window`` months ending with the month before the review
    date, capped so a future-dated directive cannot pull it forward and the
    current, partial month is never counted. A ledger with fewer months yields
    fewer samples rather than empty zero months.

    Args:
        result: The computed budget.
        on: A date in the review month — the current month is the caller's to
            choose, so the pure builder does not read the wall clock. The window
            ends the month before it, capped at the budget's last computed
            month. ``None`` uses the budget's own last month.
        window: How many completed months to average over.

    Returns:
        The :class:`Suggestions`. When tracking is not configured it has
        ``has_start = False`` and no rows.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_suggestions(empty).has_start
        False
    """
    if result.start is None or not result.months:
        return Suggestions(
            has_start=False,
            currency=result.operating_currency,
            window=window,
            months=(),
            rows=(),
            groups=(),
            summary=None,
        )
    anchor = _suggestion_anchor(result, on)
    months = _suggestion_months(result, window, anchor)
    if not months:
        return Suggestions(
            has_start=True,
            currency=result.operating_currency,
            window=window,
            months=(),
            rows=(),
            groups=(),
            summary=None,
        )
    rows: list[SuggestionRow] = []
    for report in sorted(result.envelopes, key=lambda item: _sort_key(item.name)):
        row = _suggestion_row(report, months, anchor)
        if row is not None:
            rows.append(row)
    return Suggestions(
        has_start=True,
        currency=result.operating_currency,
        window=window,
        months=months,
        rows=tuple(rows),
        groups=_suggestion_groups(rows),
        summary=_suggestion_summary(result, rows, months, anchor),
    )


def _suggestion_anchor(result: BudgetResult, on: date | None) -> date:
    """Return the exclusive end of the review window.

    The window runs up to but not including this month. It is the month after
    the budget's last computed month, capped at the caller's month, so a
    future-dated directive cannot pull the window into the future and the
    current, partial month is never counted. A ledger that ends before the
    caller's month keeps its own end, so its last month still counts.

    Args:
        result: The computed budget.
        on: A date in the review month, or ``None``.

    Returns:
        The first day of the month the window ends before.
    """
    after_last = _shift(result.months[-1], 1)
    if on is None:
        return after_last
    return min(after_last, month_of(on))


def _suggestion_months(
    result: BudgetResult,
    window: int,
    anchor: date,
) -> tuple[date, ...]:
    """Return the completed months a suggestion window covers.

    The window is the ``window`` months ending the month before ``anchor``.
    Months before the ledger's first are dropped, so a short ledger yields
    fewer samples rather than empty zero months.

    Args:
        result: The computed budget.
        window: How many completed months to cover.
        anchor: The exclusive end of the window.

    Returns:
        The sampled months, ascending.
    """
    available = set(result.months)
    candidates = [_shift(anchor, -offset) for offset in range(window, 0, -1)]
    return tuple(month for month in candidates if month in available)


def _suggestion_groups(
    rows: list[SuggestionRow],
) -> tuple[SuggestionGroup, ...]:
    """Group review rows by parent, matching the Envelopes grid's order.

    Parent headings sort alphabetically; envelopes with no parent form a
    headingless group placed last. Members keep the rows' order.

    Args:
        rows: The review rows, in alphabetical order.

    Returns:
        One :class:`SuggestionGroup` per distinct parent.
    """
    buckets: dict[str | None, list[SuggestionRow]] = {}
    for row in rows:
        buckets.setdefault(row.parent, []).append(row)
    ordered_parents = sorted(
        (parent for parent in buckets if parent is not None), key=_sort_key
    )
    headings: list[str | None] = [*ordered_parents]
    if None in buckets:
        headings.append(None)
    return tuple(
        SuggestionGroup(parent=parent, rows=tuple(buckets[parent]))
        for parent in headings
    )


def _is_reviewable(envelope: Envelope, on: date) -> bool:
    """Whether an envelope belongs in the Plan Review.

    A closed envelope has no live plan to revise, and a goal envelope is funded
    by contributions rather than spending, so both are left out — the goal
    ``suggest`` table covers the latter. Every other envelope, planned or not,
    is reviewed.

    Args:
        envelope: The declared envelope.
        on: The date to evaluate the plan at.

    Returns:
        True when the envelope should be reviewed.
    """
    if envelope.closed is not None:
        return False
    return envelope.effective(on).goal is None


def _suggestion_row(
    report: EnvelopeReport,
    months: tuple[date, ...],
    anchor: date,
) -> SuggestionRow | None:
    """Build one envelope's Plan Review row, or ``None`` when it has no history.

    Args:
        report: The envelope's report.
        months: The sampled months.
        anchor: The date the current plan is evaluated at.

    Returns:
        The :class:`SuggestionRow`, or ``None`` when the envelope is not
        reviewable or has no sampled month.
    """
    envelope = report.envelope
    if not _is_reviewable(envelope, anchor):
        return None
    spends, under, on, over, overspent = _sample_months(
        report, months, month_of(envelope.opened)
    )
    if not spends:
        return None
    average = _round_to_cent(sum(spends, Decimal(0)) / len(spends))
    plan = envelope.effective(anchor)
    if plan.up_to is not None:
        reference = "up-to"
    elif plan.monthly is not None:
        reference = "monthly"
    else:
        reference = None
    planned = _monthly_amount(report, anchor) if reference is not None else None
    closing = _maybe_row(report.rows, months[-1])
    at_ceiling = (
        reference == "up-to"
        and plan.up_to is not None
        and closing is not None
        and closing.closing >= plan.up_to
    )
    return SuggestionRow(
        name=envelope.name,
        parent=envelope.parent,
        months=len(spends),
        average=average,
        planned=planned,
        plan_label=_plan_label(plan),
        reference=reference,
        under=under,
        on=on,
        over=over,
        overspent=overspent,
        reading=_reading(
            reference, planned, average, under, over, at_ceiling=at_ceiling
        ),
    )


def _plan_label(plan: Plan) -> str:
    """Render a plan as written, for the Plan Review's Plan column.

    Args:
        plan: The effective plan.

    Returns:
        A number, an ``avgN``, ``<monthly> up to <ceiling>``, ``up to
        <ceiling>``, or ``"-"`` when the plan sets neither.

    Examples:
        >>> _plan_label(Plan(monthly=Decimal("500")))
        '500.00'
        >>> _plan_label(Plan(monthly="avg12"))
        'avg12'
        >>> _plan_label(Plan(monthly=Decimal("100"), up_to=Decimal("1200")))
        '100.00 up to 1200.00'
        >>> _plan_label(Plan())
        '-'
    """
    if isinstance(plan.monthly, Decimal):
        monthly = f"{plan.monthly:.2f}"
    elif isinstance(plan.monthly, str):
        monthly = plan.monthly
    else:
        monthly = None
    if monthly is not None and plan.up_to is not None:
        return f"{monthly} up to {plan.up_to:.2f}"
    if monthly is not None:
        return monthly
    if plan.up_to is not None:
        return f"up to {plan.up_to:.2f}"
    return "-"


def _sample_months(
    report: EnvelopeReport,
    months: tuple[date, ...],
    opened: date,
) -> tuple[list[Decimal], int, int, int, int]:
    """Average and classify an envelope's spending over the sampled months.

    Counts each opened month's spending against that month's resolved plan —
    under, on or over — and how often the balance closed negative.

    Args:
        report: The envelope's report.
        months: The sampled months.
        opened: The month the envelope opened, before which it has no history.

    Returns:
        The monthly spends, and the under, on, over and overspent counts.
    """
    spends: list[Decimal] = []
    under = on = over = overspent = 0
    for month in months:
        if month < opened:
            continue
        row = _maybe_row(report.rows, month)
        if row is None:
            continue
        spend = _round_to_cent(-row.activity)
        spends.append(spend)
        if row.closing < 0:
            overspent += 1
        monthly = _monthly_amount(report, _last_day(month))
        if monthly is None:
            continue
        if spend < monthly:
            under += 1
        elif spend > monthly:
            over += 1
        else:
            on += 1
    return spends, under, on, over, overspent


def _reading(
    reference: str | None,
    planned: Decimal | None,
    average: Decimal,
    under: int,
    over: int,
    *,
    at_ceiling: bool,
) -> str:
    """Give a short, kind-aware reading of a review row.

    A plain ``monthly`` envelope spending below its plan is over-saving; above
    it, under-saving. An ``up-to`` envelope is a sinking fund: spending below
    its allowance while it fills toward the ceiling is expected, so it reads
    ``sinking fund`` until it reaches the ceiling — when it is over-saving — or
    spends above its allowance, when it reads ``over allowance``.

    Args:
        reference: What the plan is measured against, or ``None``.
        planned: The resolved planned monthly amount, or ``None``.
        average: The average monthly spending.
        under: The months spending was below plan.
        over: The months spending was above plan.
        at_ceiling: Whether an ``up-to`` envelope's balance has reached its
            ceiling.

    Returns:
        The reading, one of :data:`SUGGESTION_LEGEND`'s labels.

    Examples:
        >>> _reading(None, None, Decimal(0), 0, 0, at_ceiling=False)
        'no plan'
        >>> _reading("monthly", Decimal("500"), Decimal("300"), 5, 0, at_ceiling=False)
        'over-saving'
        >>> _reading("monthly", Decimal("500"), Decimal("700"), 0, 5, at_ceiling=False)
        'under-saving'
        >>> _reading("up-to", Decimal("100"), Decimal("20"), 5, 0, at_ceiling=False)
        'sinking fund'
        >>> _reading("up-to", Decimal("100"), Decimal("20"), 5, 0, at_ceiling=True)
        'over-saving'
        >>> _reading("up-to", Decimal("100"), Decimal("150"), 0, 5, at_ceiling=True)
        'over allowance'
    """
    if reference is None:
        reading = "no plan"
    elif reference == "up-to":
        if over > under:
            reading = "over allowance"
        elif at_ceiling:
            reading = "over-saving"
        else:
            reading = "sinking fund"
    elif planned is None:
        reading = "no history"
    elif average < planned:
        reading = "over-saving"
    elif average > planned:
        reading = "under-saving"
    else:
        reading = "on track"
    return reading


def _suggestion_summary(
    result: BudgetResult,
    rows: list[SuggestionRow],
    months: tuple[date, ...],
    anchor: date,
) -> SuggestionSummary:
    """Build the portfolio affordability check.

    The planned total sums every open envelope's resolved monthly amount, plus
    each goal envelope's on-track monthly contribution (its goal spread over
    its schedule). The unplanned average adds the spending of open, non-goal
    envelopes with no plan, which the plans do not cover. The pool average is
    the mean monthly net pool activity — income and security gains, less
    pool-charged spending.

    Args:
        result: The computed budget.
        rows: The review rows, for the unplanned spending those with no plan
            contribute.
        months: The sampled months.
        anchor: The date the current plans are evaluated at.

    Returns:
        The :class:`SuggestionSummary`.
    """
    total = Decimal(0)
    for report in result.envelopes:
        envelope = report.envelope
        if envelope.closed is not None:
            continue
        plan = envelope.effective(anchor)
        if plan.monthly is not None:
            monthly = _monthly_amount(report, anchor)
            if monthly is not None:
                total += monthly
        elif plan.goal is not None:
            total += goal_monthly_contribution(envelope, anchor)
    unplanned = sum((row.average for row in rows if row.reference is None), Decimal(0))
    pool_rows = [_maybe_row(result.pool, month) for month in months]
    samples = [row.activity for row in pool_rows if row is not None]
    pool_average = (
        _round_to_cent(sum(samples, Decimal(0)) / len(samples))
        if samples
        else Decimal(0)
    )
    return SuggestionSummary(
        planned_total=_round_to_cent(total),
        unplanned_average=_round_to_cent(unplanned),
        pool_average=pool_average,
        months=len(months),
    )


def goal_monthly_contribution(envelope: Envelope, on: date) -> Decimal:
    """Return a goal envelope's on-track monthly contribution.

    The committed monthly allocation a goal plan implies: its goal spread evenly
    over the whole schedule, from the month the goal first took effect to its
    ``by`` month. It is the figure the affordability summary counts as planned,
    regardless of how much has already been saved — a fully saved goal is still
    a monthly commitment. (It is not the top-up still needed; the goal table's
    per-month figure answers that separate question.)

    Args:
        envelope: The declared envelope.
        on: The date to evaluate the plan at.

    Returns:
        The monthly contribution, rounded to the cent; zero when the envelope is
        not a goal or its schedule is empty.

    Examples:
        >>> from decimal import Decimal
        >>> envelope = Envelope(
        ...     "Emergency",
        ...     date(2026, 1, 1),
        ...     None,
        ...     Plan(
        ...         goal=Decimal("6000"),
        ...         goal_currency="USD",
        ...         by=date(2026, 12, 31),
        ...     ),
        ...     (),
        ... )
        >>> goal_monthly_contribution(envelope, date(2026, 3, 15))
        Decimal('500.00')
        >>> goal_monthly_contribution(
        ...     Envelope("Misc", date(2026, 1, 1), None, Plan(), ()),
        ...     date(2026, 3, 15),
        ... )
        Decimal('0')
    """
    plan = envelope.effective(on)
    if plan.goal is None or plan.by is None:
        return Decimal(0)
    schedule = envelope.goal_schedule(on)
    if schedule is None or schedule.total <= 0:
        return Decimal(0)
    return _round_to_cent(plan.goal / schedule.total)


def suggestion_cells(row: SuggestionRow) -> tuple[str, ...]:
    """Render a Plan Review row as table cells.

    Shared by the CLI's ``suggest`` table and the Fava Plan Review tab, so the
    two show identical figures.

    Args:
        row: The review row.

    Returns:
        The cells, aligned with :data:`SUGGESTION_HEADERS`.

    Examples:
        >>> row = SuggestionRow(
        ...     "Groceries",
        ...     None,
        ...     12,
        ...     Decimal("320.00"),
        ...     Decimal("300.00"),
        ...     "300.00",
        ...     "monthly",
        ...     1,
        ...     0,
        ...     11,
        ...     0,
        ...     "under-saving",
        ... )
        >>> suggestion_cells(row)
        ('Groceries', '320.00', '12', '300.00', '1/0/11', '0', 'under-saving')
    """
    return (
        row.name,
        f"{row.average:.2f}",
        str(row.months),
        row.plan_label,
        f"{row.under}/{row.on}/{row.over}",
        str(row.overspent),
        row.reading,
    )


def suggestion_summary_line(summary: SuggestionSummary, currency: str = "") -> str:
    """Describe the portfolio affordability check in one line.

    Args:
        summary: The summary.
        currency: The operating currency, appended to each amount when given.

    Returns:
        The line, such as ``Plans allocate 1000.00 and unplanned spending
        averages 100.00/month; the pool averages 1200.00/month over 12 months
        (surplus 100.00)``.

    Examples:
        >>> suggestion_summary_line(
        ...     SuggestionSummary(
        ...         Decimal(1000), Decimal(100), Decimal(1200), 12
        ...     )
        ... )
        'Plans allocate 1000.00 and unplanned spending averages 100.00/month; the pool averages 1200.00/month over 12 months (surplus 100.00)'
    """
    delta = summary.surplus
    note = (
        f"surplus {_money(delta, currency)}"
        if delta >= 0
        else f"shortfall {_money(-delta, currency)}"
    )
    span = "month" if summary.months == 1 else "months"
    return (
        f"Plans allocate {_money(summary.planned_total, currency)} and unplanned "
        f"spending averages {_money(summary.unplanned_average, currency)}/month; "
        f"the pool averages {_money(summary.pool_average, currency)}/month over "
        f"{summary.months} {span} ({note})"
    )


#: The default window, in completed months, the budget editor's ``Avg`` column
#: and its unplanned-spending figure sample.
BUDGET_WINDOW = 12

#: The short window the budget editor's ``Avg 3 mo`` column samples.
BUDGET_SHORT_WINDOW = 3

#: How far above a trailing average a plan must sit to read as "way over"
#: saving, as a multiple of the average. A plan at or below the average is
#: "over" saving (or "under" when below); one this far above it is flagged
#: separately, since over-committing is its own problem. A heuristic, easy to
#: tune.
BUDGET_OVER_SAVING_FACTOR = Decimal("1.5")


@dataclass(frozen=True, slots=True)
class BudgetEditorRow:
    """One envelope's row in the budget editor.

    A read-only projection of an envelope at the effective month: what its plan
    says now, what it has spent, and whether a later-dated change caps the new
    value. The editor's inputs, and every saved value, are recomputed by the
    server with :class:`~decimal.Decimal`; this only describes the starting
    point.

    Attributes:
        name: The envelope's name.
        parent: The grouping label, or ``None``.
        index: The row's position, used to name the editor form's fields.
        plan_label: The current plan as written — a number, an ``avgN``,
            ``<monthly> up to <ceiling>`` or ``"-"``.
        current_monthly: The resolved monthly amount in force at the effective
            month's end, or ``None`` when the plan sets no ``monthly``.
        up_to: The ``up-to`` ceiling in force, or ``None``.
        is_goal: Whether the envelope is a goal (read-only in the editor).
        has_plan: Whether the envelope has any active plan — a ``monthly``, a
            ``goal`` or an ``up-to`` — shared with the :data:`W004` check.
        goal_contribution: A goal's on-track monthly contribution, else zero.
        avg_short: The average spend over :data:`BUDGET_SHORT_WINDOW` completed
            months, or ``None`` with no history.
        avg_long: The average spend over :data:`BUDGET_WINDOW` completed months,
            or ``None`` with no history.
        cover_short: How the current plan reads against ``avg_short`` —
            ``"under"``, ``"over"`` or ``"high"`` (well over) — or ``None`` when
            there is no plan or no history to compare.
        cover_long: The same for ``avg_long``.
        later_plan: Whether a ``plan`` or ``unplan`` exists after the effective
            month, so a new value would only hold until then.
    """

    name: str
    parent: str | None
    index: int
    plan_label: str
    current_monthly: Decimal | None
    up_to: Decimal | None
    is_goal: bool
    has_plan: bool
    goal_contribution: Decimal
    avg_short: Decimal | None
    avg_long: Decimal | None
    cover_short: str | None
    cover_long: str | None
    later_plan: bool


@dataclass(frozen=True, slots=True)
class BudgetEditorGroup:
    """Budget editor rows sharing a parent category.

    Mirrors :class:`EnvelopeGroup`, so the editor groups and orders exactly as
    the Envelopes grid does.

    Attributes:
        parent: The grouping label, or ``None`` for envelopes with no parent.
        rows: The member rows, in alphabetical order.
    """

    parent: str | None
    rows: tuple[BudgetEditorRow, ...]


@dataclass(frozen=True, slots=True)
class BudgetFooting:
    """The budget editor's live affordability footer.

    Attributes:
        planned: The monthly allocation the plans commit to at the effective
            month — every row's resolved monthly amount plus each goal's
            on-track contribution.
        unplanned: The summed average spend of rows with no plan, which the
            plans do not cover.
        pool_average: The average monthly net pool activity, the footer's
            default expected income.
        expected_income: The expected income the footer was rendered with — the
            pool average by default; the form may edit it.
        left: ``expected_income - planned - unplanned``, negative when the plans
            and unplanned spending exceed the money reaching the pool.
        months: The completed months both averages cover.
    """

    planned: Decimal
    unplanned: Decimal
    pool_average: Decimal
    expected_income: Decimal
    left: Decimal
    months: int


@dataclass(frozen=True, slots=True)
class BudgetEditor:
    """A pure, editable view of a budget at one effective month.

    The Budget tab renders this: one row per envelope open in the effective
    month, grouped by parent, with the current plan, trailing spending, and the
    footer's affordability totals. It reads the plan at the effective month's
    end — so a future month is set, not just reviewed — while the history
    columns sample completed months relative to ``today``. Writes are appended
    as ordinary ``plan``/``unplan`` directives by the caller; this view never
    touches the ledger.

    Attributes:
        has_start: Whether the ledger has a start directive.
        currency: The operating currency.
        month: The first day of the effective month, or ``None`` without one.
        months: The completed months the history columns sampled, ascending.
        rows: One :class:`BudgetEditorRow` per open envelope, alphabetical.
        groups: The rows grouped by parent, matching the Envelopes grid.
        footing: The affordability footer, or ``None`` without a start.
    """

    has_start: bool
    currency: str
    month: date | None
    months: tuple[date, ...]
    rows: tuple[BudgetEditorRow, ...]
    groups: tuple[BudgetEditorGroup, ...]
    footing: BudgetFooting | None


def build_budget(
    result: BudgetResult,
    on: date,
    *,
    today: date | None = None,
    window: int = BUDGET_WINDOW,
) -> BudgetEditor:
    """Build the budget editor's view of a ledger at an effective month.

    Evaluates every envelope's plan at the end of ``on``'s month — including a
    future month, so the editor sets the plan rather than only reviewing it —
    while the history columns sample completed months relative to ``today``, so
    a future effective month never averages projected months. Pure: the wall
    clock is the caller's to pass as ``today``.

    Args:
        result: The computed budget.
        on: A date in the effective month.
        today: A date in the current month, the anchor for the completed months
            the history columns sample. ``None`` evaluates as of ``on``.
        window: How many completed months the long average and overspent count
            sample.

    Returns:
        The :class:`BudgetEditor`. When tracking is not configured it has
        ``has_start = False`` and no rows.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_budget(empty, date(2026, 1, 1)).has_start
        False
    """
    if today is None:
        today = on
    if result.start is None or not result.months:
        return BudgetEditor(
            has_start=False,
            currency=result.operating_currency,
            month=None,
            months=(),
            rows=(),
            groups=(),
            footing=None,
        )
    cutoff = _suggestion_anchor(result, today)
    months = _suggestion_months(result, window, cutoff)
    short = _suggestion_months(result, BUDGET_SHORT_WINDOW, cutoff)
    rows: list[BudgetEditorRow] = []
    for index, report in enumerate(
        sorted(result.envelopes, key=lambda item: _sort_key(item.name))
    ):
        row = _budget_row(report, index, on, months, short)
        if row is not None:
            rows.append(row)
    return BudgetEditor(
        has_start=True,
        currency=result.operating_currency,
        month=month_of(on),
        months=months,
        rows=tuple(rows),
        groups=_budget_groups(rows),
        footing=_budget_footing(result, rows, months),
    )


def _open_in_month(envelope: Envelope, month: date) -> bool:
    """Whether an envelope is open at any point in a month.

    Args:
        envelope: The declared envelope.
        month: Any date within the month.

    Returns:
        True when the envelope opened on or before the month's last day and had
        not closed before its first.
    """
    first = month.replace(day=1)
    last = _last_day(month)
    if envelope.opened > last:
        return False
    return envelope.closed is None or envelope.closed >= first


def _budget_row(
    report: EnvelopeReport,
    index: int,
    on: date,
    months: tuple[date, ...],
    short: tuple[date, ...],
) -> BudgetEditorRow | None:
    """Build one budget editor row, or ``None`` when the envelope is not open.

    Args:
        report: The envelope's report.
        index: The row's position among the editor rows.
        on: A date in the effective month.
        months: The completed months the long average samples.
        short: The completed months the short average samples.

    Returns:
        The :class:`BudgetEditorRow`, or ``None`` when the envelope is closed
        in the effective month.
    """
    envelope = report.envelope
    month = month_of(on)
    if not _open_in_month(envelope, month):
        return None
    at = _last_day(on)
    plan = envelope.effective(at)
    opened = month_of(envelope.opened)
    avg_short = _window_average(report, short, opened)
    avg_long = _window_average(report, months, opened)
    is_goal = plan.goal is not None
    current = _monthly_amount(report, at)
    allowance = plan.up_to is not None
    return BudgetEditorRow(
        name=envelope.name,
        parent=envelope.parent,
        index=index,
        plan_label=_plan_label(plan),
        current_monthly=current,
        up_to=plan.up_to,
        is_goal=is_goal,
        has_plan=envelope.has_plan(at),
        goal_contribution=(
            goal_monthly_contribution(envelope, at) if is_goal else Decimal(0)
        ),
        avg_short=avg_short,
        avg_long=avg_long,
        cover_short=_coverage_verdict(current, avg_short, allowance=allowance),
        cover_long=_coverage_verdict(current, avg_long, allowance=allowance),
        later_plan=any(change.date > at for change in envelope.plans),
    )


def _coverage_verdict(
    plan: Decimal | None,
    average: Decimal | None,
    *,
    allowance: bool,
) -> str | None:
    """Read a plan against a trailing spending average.

    A plain ``monthly`` plan below its average under-funds the envelope
    (``"under"``); above it, it saves ahead (``"over"``), and this far above it
    it is over-committing (``"high"``, at
    :data:`BUDGET_OVER_SAVING_FACTOR` times the average). An ``up-to`` envelope's
    ``monthly`` is a per-month allowance that is expected to sit above spending
    while it fills toward its ceiling, so only overspending the allowance reads
    (``"under"``); it is never ``"over"`` or ``"high"``. A goal, or a row with no
    plan or no history, has no verdict.

    Args:
        plan: The resolved monthly amount, or ``None``.
        average: The trailing spending average, or ``None``.
        allowance: Whether the plan's ``monthly`` is an ``up-to`` allowance.

    Returns:
        ``"under"``, ``"over"``, ``"high"`` or ``None``.

    Examples:
        >>> _coverage_verdict(Decimal("300"), Decimal("500"), allowance=False)
        'under'
        >>> _coverage_verdict(Decimal("550"), Decimal("500"), allowance=False)
        'over'
        >>> _coverage_verdict(Decimal("800"), Decimal("500"), allowance=False)
        'high'
        >>> _coverage_verdict(Decimal("800"), Decimal("500"), allowance=True) is None
        True
        >>> _coverage_verdict(None, Decimal("500"), allowance=False) is None
        True
        >>> _coverage_verdict(Decimal("300"), Decimal("500"), allowance=True)
        'under'
    """
    if plan is None or average is None:
        return None
    if plan < average:
        return "under"
    if allowance:
        return None
    if plan >= average * BUDGET_OVER_SAVING_FACTOR:
        return "high"
    return "over"


def _window_average(
    report: EnvelopeReport,
    months: tuple[date, ...],
    opened: date,
) -> Decimal | None:
    """Average an envelope's spending over sampled months.

    Args:
        report: The envelope's report.
        months: The completed months to sample.
        opened: The month the envelope opened, before which it has no history.

    Returns:
        The average spending over the sampled months, or ``None`` with none.
    """
    spends, _under, _on, _over, _overspent = _sample_months(report, months, opened)
    if not spends:
        return None
    return _round_to_cent(sum(spends, Decimal(0)) / len(spends))


def _budget_groups(rows: list[BudgetEditorRow]) -> tuple[BudgetEditorGroup, ...]:
    """Group budget editor rows by parent, matching the Envelopes grid's order.

    Args:
        rows: The editor rows, in alphabetical order.

    Returns:
        One :class:`BudgetEditorGroup` per distinct parent, with envelopes that
        have no parent forming a headingless group placed last.
    """
    buckets: dict[str | None, list[BudgetEditorRow]] = {}
    for row in rows:
        buckets.setdefault(row.parent, []).append(row)
    ordered_parents = sorted(
        (parent for parent in buckets if parent is not None), key=_sort_key
    )
    headings: list[str | None] = [*ordered_parents]
    if None in buckets:
        headings.append(None)
    return tuple(
        BudgetEditorGroup(parent=parent, rows=tuple(buckets[parent]))
        for parent in headings
    )


def _budget_footing(
    result: BudgetResult,
    rows: list[BudgetEditorRow],
    months: tuple[date, ...],
) -> BudgetFooting:
    """Build the editor's affordability footer.

    Args:
        result: The computed budget, for the pool average.
        rows: The editor rows.
        months: The completed months the pool average samples.

    Returns:
        The :class:`BudgetFooting`, defaulting expected income to the pool
        average.
    """
    planned = sum((row.current_monthly or Decimal(0) for row in rows), Decimal(0))
    planned += sum((row.goal_contribution for row in rows), Decimal(0))
    unplanned = sum(
        (row.avg_long or Decimal(0) for row in rows if not row.has_plan),
        Decimal(0),
    )
    pool_rows = [_maybe_row(result.pool, month) for month in months]
    samples = [row.activity for row in pool_rows if row is not None]
    pool_average = (
        _round_to_cent(sum(samples, Decimal(0)) / len(samples))
        if samples
        else Decimal(0)
    )
    planned = _round_to_cent(planned)
    unplanned = _round_to_cent(unplanned)
    return BudgetFooting(
        planned=planned,
        unplanned=unplanned,
        pool_average=pool_average,
        expected_income=pool_average,
        left=_round_to_cent(pool_average - planned - unplanned),
        months=len(months),
    )


# --- Overview: long-horizon spending shares and cash-flow health ---------------

#: How many months a row's sparkline shows, capped at the window's length.
OVERVIEW_SPARK = 12

#: The window a cash-flow month's rolling average inflow spans, for windfall
#: smoothing: a spike is read against the recent trend, not a bare month.
OVERVIEW_ROLLING = 12

#: The quantum the runway estimate is rounded to, so a wild division reads as a
#: stable number of months rather than a long tail.
_ONE_DECIMAL = Decimal("0.1")


@dataclass(frozen=True, slots=True)
class OverviewCell:
    """One row's figure for one month, with the postings behind it.

    Attributes:
        month: The first day of the month.
        amount: The row's net spend — or, for the inflow row, the money that
            reached the pool — that month.
        detail: The contributing postings, capped at :data:`MAX_DETAIL`, each
            linking back to its source transaction in Fava.
        detail_total: The full number of contributing postings, so the view can
            note how many the cap left out.
    """

    month: date
    amount: Decimal
    detail: tuple[ActivityLine, ...] = ()
    detail_total: int = 0


@dataclass(frozen=True, slots=True)
class OverviewRow:
    """One envelope, parent, the inflow or the unassigned row of the grid.

    A row's cells are the **net** spend charged to it in each month of the whole
    window — spending positive, a refund negative, so a refund reduces the
    spending it offsets. Its two summary shares read against the window's total
    net spending and its inflow, and each is deliberately uncapped, so a row that
    spends more than the money that came in reads above 100%; a net-positive
    (refunded) row reads negative.

    The first row is always the **inflow** — the money that reached the pool —
    the grid's 100% baseline; an optional **unassigned** row carries any
    deliberate pool-charged spending, so no money leaves the budget unaccounted.

    Attributes:
        name: The row's label — an envelope or parent name, ``Inflow`` or
            ``Unassigned``.
        kind: ``"envelope"``, ``"parent"``, ``"inflow"`` or ``"unassigned"``.
        cells: One :class:`OverviewCell` per month, aligned with the overview's
            months, each carrying its own contributing postings.
        total: The row's net spend summed over the window.
        average: The row's net spend divided by every month in the window.
        share_of_spend: The row's share of the window's total net spending, as a
            fraction; the rows sum to one.
        share_of_inflow: The row's net spend as a fraction of the window's
            inflow; it exceeds one when the row spends more than came in, and is
            negative for a net-positive (refunded) row.
        parent: The row's grouping label, or ``None``.
    """

    name: str
    kind: str
    cells: tuple[OverviewCell, ...]
    total: Decimal
    average: Decimal
    share_of_spend: Decimal
    share_of_inflow: Decimal
    parent: str | None = None

    @property
    def amounts(self) -> tuple[Decimal, ...]:
        """The row's figures per month, without the drill-down detail.

        Examples:
            >>> row = OverviewRow(
            ...     "Groceries",
            ...     "envelope",
            ...     (OverviewCell(date(2024, 1, 1), Decimal("5")),),
            ...     Decimal("5"),
            ...     Decimal("5"),
            ...     Decimal(0),
            ...     Decimal(0),
            ... )
            >>> row.amounts
            (Decimal('5'),)
        """
        return tuple(cell.amount for cell in self.cells)

    @property
    def spark(self) -> tuple[Decimal, ...]:
        """The last :data:`OVERVIEW_SPARK` months of net spend, oldest first.

        Examples:
            >>> row = OverviewRow(
            ...     "Groceries",
            ...     "envelope",
            ...     tuple(OverviewCell(date(2024, 1, 1), Decimal(i)) for i in range(20)),
            ...     Decimal(0),
            ...     Decimal(0),
            ...     Decimal(0),
            ...     Decimal(0),
            ... )
            >>> row.spark[0], row.spark[-1], len(row.spark)
            (Decimal('8'), Decimal('19'), 12)
        """
        return self.amounts[-OVERVIEW_SPARK:]


@dataclass(frozen=True, slots=True)
class CashFlowMonth:
    """One month of the overview's cash-flow panel.

    Attributes:
        month: The first day of the month.
        inflow: The money that reached the pool this month — its positive
            activity, the sum of income and other money coming in.
        spend: The money that left the budget this month, net of any refunds —
            envelope and unassigned spending together.
        net: ``inflow - spend``; negative when the month outspent its income.
        cumulative: The running sum of ``net`` from the window's first month.
        average_inflow: The mean monthly inflow over the last
            :data:`OVERVIEW_ROLLING` months ending here, so a windfall is read
            against the recent trend.
    """

    month: date
    inflow: Decimal
    spend: Decimal
    net: Decimal
    cumulative: Decimal
    average_inflow: Decimal

    @property
    def drought(self) -> bool:
        """Whether the month's outflow exceeds its inflow.

        Examples:
            >>> CashFlowMonth(
            ...     date(2024, 1, 1),
            ...     Decimal(100),
            ...     Decimal(120),
            ...     Decimal(-20),
            ...     Decimal(-20),
            ...     Decimal(0),
            ... ).drought
            True
        """
        return self.spend > self.inflow


@dataclass(frozen=True, slots=True)
class CashFlow:
    """The window's cash-flow health, month by month and summed.

    Attributes:
        months: One :class:`CashFlowMonth` per window month, oldest first.
        inflow: The window's total inflow — the money that reached the pool.
        spend: The window's total net spending, refunds netted off.
        net: The window's net cash flow, ``inflow - spend``.
        average_net: The window's mean monthly net.
        runway: The months the pool could absorb at the average net burn — the
            pool's closing balance divided by ``average_net`` — or ``None`` when
            the average net is non-negative (a surplus, not a burn).
        savings_rate: ``net / inflow`` as a fraction, or ``None`` when there was
            no inflow to save from.
    """

    months: tuple[CashFlowMonth, ...]
    inflow: Decimal
    spend: Decimal
    net: Decimal
    average_net: Decimal
    runway: Decimal | None
    savings_rate: Decimal | None

    @property
    def surplus(self) -> bool:
        """Whether the average net is non-negative, so there is no burn."""
        return self.average_net >= 0


@dataclass(frozen=True, slots=True)
class AccountRow:
    """One on-budget cash account's balance at each month end.

    The row-axis view of the accounts the plan draws on: the same on-budget
    accounts the grid's Cash popover lists for one month, now across the whole
    window. The rows sum, month by month, to the Cash figure the grid shows.

    Attributes:
        account: The account's full name.
        kind: The account's type — ``"Assets"`` or ``"Liabilities"``.
        cells: The account's balance at each month end, aligned with the
            overview's months; zero when the account held nothing that month.
        change: The balance's change over the window, last cell minus first.
        share: The account's share of the window's closing total cash, as a
            fraction, or ``None`` when the total is zero.
    """

    account: str
    kind: str
    cells: tuple[Decimal, ...]
    change: Decimal
    share: Decimal | None


@dataclass(frozen=True, slots=True)
class Overview:
    """A full-history, table-only view of spending shares and cash-flow health.

    The Overview tab renders this: per-envelope or per-parent spend across every
    month, with each row's average, its share of spending and its share of
    inflow, then a cash-flow panel and the on-budget accounts behind the Cash
    figure. It is pure and data only, so the tab — and any future caller — share
    one set of numbers.

    Attributes:
        has_start: Whether the ledger has a start directive.
        currency: The operating currency.
        months: Every month in the window, ascending.
        by_envelope: The inflow row, then one row per envelope, then the
            unassigned row when there is any pool-charged spending.
        by_parent: The inflow row, then one row per parent (its children rolled
            up) with the parentless envelopes standing alone, then the unassigned
            row when present.
        accounts: One row per on-budget account, assets before liabilities.
        cash_flow: The window's cash-flow panel.
        total_spend: The window's total net spending, the denominator of every
            row's share of spending.
        inflow: The window's total inflow, the denominator of every row's share
            of inflow.
        inflow_cells: The window's inflow per month, aligned with :attr:`months`,
            so a caller can read each row's share of that month's inflow.
    """

    has_start: bool
    currency: str
    months: tuple[date, ...]
    by_envelope: tuple[OverviewRow, ...]
    by_parent: tuple[OverviewRow, ...]
    accounts: tuple[AccountRow, ...]
    cash_flow: CashFlow
    total_spend: Decimal
    inflow: Decimal
    inflow_cells: tuple[Decimal, ...] = ()


def build_overview(
    result: BudgetResult,
    *,
    index: ViewIndex | None = None,
) -> Overview:
    """Build a full-history overview of spending shares and cash-flow health.

    Where :func:`build_reports` ranks envelopes per month, this pivots the same
    spending into a long-horizon view: rows are envelopes or parents across
    every month, each with its average net spend and its share of the window's
    spend and inflow, beside a cash-flow panel (inflow, spend, net, cumulative
    net, a rolling average inflow) and the on-budget accounts behind the Cash
    figure. Rows pivot by envelope or by parent so a category's combined spend
    reads beside its members, and every cell carries the postings behind it, so
    the tab can drill from a figure into its transactions.

    The first row is the **inflow** — the money that reached the pool — the
    grid's 100% baseline; any deliberate pool-charged spending gets an
    ``Unassigned`` row, so no money leaves the budget unaccounted.

    The shares are deliberately uncapped and un-netted: with inflow 10,000 and
    spend 12,000 a row can read 120%, because spending over income is the burn
    signal, even when the pool can absorb it. And a row's spend is **net** of
    its refunds, so a large refund can push a row's share negative.

    Args:
        result: The computed budget.
        index: The precomputed :func:`prepare_view`, or ``None`` to build one
            here. Pass one to avoid rebuilding the history-wide lookups on every
            call. Its activity detail fills each cell's drill-down; without it
            (no activity collected) the cells carry no postings.

    Returns:
        The :class:`Overview`. When tracking is not configured it has
        ``has_start = False`` and no rows.

    Examples:
        >>> from beancount_envelope_budget.core import BudgetResult
        >>> empty = BudgetResult(None, "USD", (), (), (), (), ())
        >>> build_overview(empty).has_start
        False
    """
    if result.start is None or not result.months:
        return Overview(
            has_start=False,
            currency=result.operating_currency,
            months=(),
            by_envelope=(),
            by_parent=(),
            accounts=(),
            cash_flow=CashFlow(
                months=(),
                inflow=Decimal(0),
                spend=Decimal(0),
                net=Decimal(0),
                average_net=Decimal(0),
                runway=None,
                savings_rate=None,
            ),
            total_spend=Decimal(0),
            inflow=Decimal(0),
            inflow_cells=(),
        )
    if index is None:
        index = prepare_view(result)
    months = result.months
    amounts, lines = _overview_envelope_spend(result, months, index.details)
    visible = _overview_visible(result, months)
    pool = _overview_pool(result, months, index.details)
    grid = _overview_grid(result, months, amounts, lines, visible, pool)
    cash_flow = _overview_cash_flow(
        result, months, pool.inflow, grid.spend_by_month, grid.total_spend, grid.inflow
    )
    return Overview(
        has_start=True,
        currency=result.operating_currency,
        months=months,
        by_envelope=grid.by_envelope,
        by_parent=grid.by_parent,
        accounts=_overview_accounts(result, months),
        cash_flow=cash_flow,
        total_spend=grid.total_spend,
        inflow=grid.inflow,
        inflow_cells=pool.inflow,
    )


@dataclass(frozen=True, slots=True)
class _OverviewPool:
    """The pool's activity, split into the grid's inflow and unassigned rows.

    The pool's positive activity is money coming in (income and equivalents);
    its negative activity is deliberate pool-charged spending. Split here so the
    inflow row carries the former and an optional unassigned row the latter.

    Attributes:
        inflow: Money that reached the pool each month.
        inflow_lines: The postings behind each inflow month.
        unassigned: Deliberate pool-charged spending each month.
        unassigned_lines: The postings behind each unassigned month.
    """

    inflow: tuple[Decimal, ...]
    inflow_lines: tuple[tuple[ActivityLine, ...], ...]
    unassigned: tuple[Decimal, ...]
    unassigned_lines: tuple[tuple[ActivityLine, ...], ...]


@dataclass(frozen=True, slots=True)
class _OverviewGrid:
    """The overview grid's rows and the totals its shares read against.

    Attributes:
        by_envelope: The rows pivoted by envelope.
        by_parent: The rows pivoted by parent.
        total_spend: The window's total net spending.
        inflow: The window's total inflow.
        spend_by_month: The window's net spend each month.
    """

    by_envelope: tuple[OverviewRow, ...]
    by_parent: tuple[OverviewRow, ...]
    total_spend: Decimal
    inflow: Decimal
    spend_by_month: tuple[Decimal, ...]


def _overview_envelope_spend(
    result: BudgetResult,
    months: tuple[date, ...],
    details: Mapping[tuple[str, date], Sequence[ActivityEvent]],
) -> tuple[
    dict[str, tuple[Decimal, ...]],
    dict[str, tuple[tuple[ActivityLine, ...], ...]],
]:
    """Collect each envelope's monthly net spend and the postings behind it.

    Args:
        result: The computed budget.
        months: The window's months.
        details: The activity events by ``(destination, month)``.

    Returns:
        ``(amounts, lines)``, each keyed by envelope name: the monthly net
        spend, and the contributing postings per month.
    """
    amounts = {
        report.name: tuple(_net_spend(row_for(report.rows, month)) for month in months)
        for report in result.envelopes
    }
    lines = {
        report.name: tuple(
            tuple(_spend_line(event) for event in details.get((report.name, month), []))
            for month in months
        )
        for report in result.envelopes
    }
    return amounts, lines


def _overview_visible(
    result: BudgetResult,
    months: tuple[date, ...],
) -> dict[str, bool]:
    """Whether each envelope is open in any of the window's months.

    Args:
        result: The computed budget.
        months: The window's months.

    Returns:
        A mapping from envelope name to whether it is visible in the window.
    """
    return {
        report.name: any(_open_in(report.envelope, month) for month in months)
        for report in result.envelopes
    }


def _overview_pool(
    result: BudgetResult,
    months: tuple[date, ...],
    details: Mapping[tuple[str, date], Sequence[ActivityEvent]],
) -> _OverviewPool:
    """Split the pool's activity into the inflow and unassigned rows.

    Args:
        result: The computed budget.
        months: The window's months.
        details: The activity events by ``(destination, month)``.

    Returns:
        The :class:`_OverviewPool`.
    """
    events = tuple(details.get((POOL, month), []) for month in months)
    return _OverviewPool(
        inflow=tuple(_inflow(row_for(result.pool, month)) for month in months),
        inflow_lines=tuple(
            tuple(_activity_line(event) for event in month if event.amount > 0)
            for month in events
        ),
        unassigned=tuple(_outflow(row_for(result.pool, month)) for month in months),
        unassigned_lines=tuple(
            tuple(_spend_line(event) for event in month if event.amount < 0)
            for month in events
        ),
    )


def _overview_cell(
    month: date,
    amount: Decimal,
    lines: tuple[ActivityLine, ...],
) -> OverviewCell:
    """Build one cell, capping its contributing postings at ``MAX_DETAIL``.

    Args:
        month: The first day of the month.
        amount: The cell's net spend (or inflow).
        lines: Every contributing posting, for the row and month.

    Returns:
        The :class:`OverviewCell`.
    """
    return OverviewCell(
        month=month,
        amount=amount,
        detail=lines[:MAX_DETAIL],
        detail_total=len(lines),
    )


def _overview_row(
    name: str,
    kind: str,
    parent: str | None,
    cells: tuple[OverviewCell, ...],
    *,
    total_spend: Decimal,
    inflow: Decimal,
    count: int,
) -> OverviewRow:
    """Build one grid row from its cells and the window's totals.

    Args:
        name: The row's label.
        kind: ``"envelope"``, ``"parent"``, ``"inflow"`` or ``"unassigned"``.
        parent: The row's grouping label, or ``None``.
        cells: The row's cells, aligned with the window's months.
        total_spend: The window's total net spending, the share denominator.
        inflow: The window's total inflow, the share denominator.
        count: The number of months in the window.

    Returns:
        The :class:`OverviewRow`.
    """
    total = sum((cell.amount for cell in cells), Decimal(0))
    return OverviewRow(
        name=name,
        kind=kind,
        parent=parent,
        cells=cells,
        total=total,
        average=_round_to_cent(total / count),
        share_of_spend=total / total_spend if total_spend else Decimal(0),
        share_of_inflow=total / inflow if inflow else Decimal(0),
    )


def _overview_parent_rows(
    result: BudgetResult,
    months: tuple[date, ...],
    amounts: dict[str, tuple[Decimal, ...]],
    lines: dict[str, tuple[tuple[ActivityLine, ...], ...]],
    visible: dict[str, bool],
    envelope_cells: dict[str, tuple[OverviewCell, ...]],
    total_spend: Decimal,
    inflow: Decimal,
) -> list[OverviewRow]:
    """Build the parent rows, rolling each parent's children up.

    A parent row sums its children's net spend and merges their postings;
    parentless envelopes stand on their own.

    Args:
        result: The computed budget.
        months: The window's months.
        amounts: Each envelope's monthly net spend.
        lines: Each envelope's contributing postings per month.
        visible: Whether each envelope is visible in the window.
        envelope_cells: Each envelope's built cells.
        total_spend: The window's total net spending.
        inflow: The window's total inflow.

    Returns:
        The parent and parentless-envelope rows, in the grid's order.
    """
    count = len(months)
    rows: list[OverviewRow] = []
    for parent, names in envelope_groups(result):
        members = [name for name in names if visible[name]]
        if not members:
            continue
        if parent is None:
            rows.extend(
                _overview_row(
                    name,
                    "envelope",
                    None,
                    envelope_cells[name],
                    total_spend=total_spend,
                    inflow=inflow,
                    count=count,
                )
                for name in members
            )
        else:
            cells = tuple(
                _overview_cell(
                    months[index],
                    sum((amounts[name][index] for name in members), Decimal(0)),
                    tuple(line for name in members for line in lines[name][index]),
                )
                for index in range(count)
            )
            rows.append(
                _overview_row(
                    parent,
                    "parent",
                    None,
                    cells,
                    total_spend=total_spend,
                    inflow=inflow,
                    count=count,
                )
            )
    return rows


def _overview_grid(
    result: BudgetResult,
    months: tuple[date, ...],
    amounts: dict[str, tuple[Decimal, ...]],
    lines: dict[str, tuple[tuple[ActivityLine, ...], ...]],
    visible: dict[str, bool],
    pool: _OverviewPool,
) -> _OverviewGrid:
    """Assemble the overview grid's rows and totals.

    Args:
        result: The computed budget.
        months: The window's months.
        amounts: Each envelope's monthly net spend.
        lines: Each envelope's contributing postings per month.
        visible: Whether each envelope is visible in the window.
        pool: The pool's split inflow and unassigned figures.

    Returns:
        The :class:`_OverviewGrid`.
    """
    count = len(months)
    envelope_cells = {
        name: tuple(
            _overview_cell(months[index], cells[index], lines[name][index])
            for index in range(count)
        )
        for name, cells in amounts.items()
    }
    unassigned_cells = tuple(
        _overview_cell(
            months[index], pool.unassigned[index], pool.unassigned_lines[index]
        )
        for index in range(count)
    )
    total_spend = sum(
        (sum(amounts[name], Decimal(0)) for name in amounts if visible[name]),
        Decimal(0),
    ) + sum(pool.unassigned, Decimal(0))
    inflow = sum(pool.inflow, Decimal(0))
    inflow_cells = tuple(
        _overview_cell(months[index], pool.inflow[index], pool.inflow_lines[index])
        for index in range(count)
    )
    inflow_row = OverviewRow(
        name="Inflow",
        kind="inflow",
        cells=inflow_cells,
        total=inflow,
        average=_round_to_cent(inflow / count),
        share_of_spend=Decimal(0),
        share_of_inflow=Decimal(1) if inflow else Decimal(0),
    )
    groups = envelope_groups(result)
    envelope_rows = tuple(
        _overview_row(
            name,
            "envelope",
            parent,
            envelope_cells[name],
            total_spend=total_spend,
            inflow=inflow,
            count=count,
        )
        for parent, names in groups
        for name in names
        if visible[name]
    )
    unassigned_rows = (
        (
            _overview_row(
                "Unassigned",
                "unassigned",
                None,
                unassigned_cells,
                total_spend=total_spend,
                inflow=inflow,
                count=count,
            ),
        )
        if any(pool.unassigned)
        else ()
    )
    parents = _overview_parent_rows(
        result, months, amounts, lines, visible, envelope_cells, total_spend, inflow
    )
    spend_by_month = tuple(
        sum(
            (
                amounts[report.name][index]
                for report in result.envelopes
                if visible[report.name]
            ),
            Decimal(0),
        )
        + pool.unassigned[index]
        for index in range(count)
    )
    return _OverviewGrid(
        by_envelope=(inflow_row, *envelope_rows, *unassigned_rows),
        by_parent=(inflow_row, *parents, *unassigned_rows),
        total_spend=total_spend,
        inflow=inflow,
        spend_by_month=spend_by_month,
    )


def _overview_cash_flow(
    result: BudgetResult,
    months: tuple[date, ...],
    inflow_cells: tuple[Decimal, ...],
    spend_by_month: tuple[Decimal, ...],
    total_spend: Decimal,
    inflow: Decimal,
) -> CashFlow:
    """Build the window's cash-flow panel.

    Args:
        result: The computed budget, for the pool's closing balance.
        months: The window's months.
        inflow_cells: The window's inflow each month.
        spend_by_month: The window's net spend each month.
        total_spend: The window's total net spending.
        inflow: The window's total inflow.

    Returns:
        The :class:`CashFlow`.
    """
    flow_months: list[CashFlowMonth] = []
    cumulative = Decimal(0)
    for index, month in enumerate(months):
        net = inflow_cells[index] - spend_by_month[index]
        cumulative += net
        window = inflow_cells[max(0, index - OVERVIEW_ROLLING + 1) : index + 1]
        flow_months.append(
            CashFlowMonth(
                month=month,
                inflow=inflow_cells[index],
                spend=spend_by_month[index],
                net=net,
                cumulative=cumulative,
                average_inflow=_round_to_cent(sum(window, Decimal(0)) / len(window)),
            )
        )
    window_net = inflow - total_spend
    average_net = _round_to_cent(window_net / len(months))
    pool_balance = result.pool[-1].closing
    runway = (
        (pool_balance / -average_net).quantize(_ONE_DECIMAL)
        if average_net < 0
        else None
    )
    return CashFlow(
        months=tuple(flow_months),
        inflow=inflow,
        spend=total_spend,
        net=window_net,
        average_net=average_net,
        runway=runway,
        savings_rate=window_net / inflow if inflow else None,
    )


def _overview_accounts(
    result: BudgetResult,
    months: tuple[date, ...],
) -> tuple[AccountRow, ...]:
    """Pivot the on-budget accounts into rows of month-end balances.

    Args:
        result: The computed budget.
        months: The window's months.

    Returns:
        One :class:`AccountRow` per on-budget account, assets before
        liabilities.
    """
    balances = {row.month: dict(row.accounts) for row in result.cash}
    closing_total = result.cash[-1].balance if result.cash else Decimal(0)
    rows: list[AccountRow] = []
    for account in sorted({name for row in result.cash for name, _ in row.accounts}):
        cells = tuple(
            balances.get(month, {}).get(account, Decimal(0)) for month in months
        )
        rows.append(
            AccountRow(
                account=account,
                kind=account.split(":", 1)[0],
                cells=cells,
                change=cells[-1] - cells[0],
                share=(cells[-1] / closing_total if closing_total else None),
            )
        )
    rows.sort(key=_account_sort_key)
    return tuple(rows)


def _net_spend(row: MonthRow) -> Decimal:
    """Return a monthly row's net spend: spending positive, a refund negative.

    Args:
        row: A monthly row for an envelope.

    Returns:
        The month's net spend, so a refund (an inflow into the row) reduces it
        and can make it negative.

    Examples:
        >>> _net_spend(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("-5")))
        Decimal('5')
        >>> _net_spend(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("5")))
        Decimal('-5')
    """
    return -row.activity


def _outflow(row: MonthRow) -> Decimal:
    """Return the money that left a row this month, ignoring money coming in.

    Args:
        row: A monthly row for the pool.

    Returns:
        The month's spending, never negative.

    Examples:
        >>> _outflow(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("-5")))
        Decimal('5')
        >>> _outflow(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("5")))
        Decimal('0')
    """
    return max(Decimal(0), -row.activity)


def _inflow(row: MonthRow) -> Decimal:
    """Return the money that reached a row this month, ignoring spending.

    Args:
        row: A monthly row for the pool.

    Returns:
        The month's inflow, never negative.

    Examples:
        >>> _inflow(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("5")))
        Decimal('5')
        >>> _inflow(MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal("-5")))
        Decimal('0')
    """
    return max(Decimal(0), row.activity)


def _account_sort_key(row: AccountRow) -> tuple[int, str]:
    """Order account rows so assets come before liabilities.

    Args:
        row: The account row.

    Returns:
        A sort key: the account type's rank (assets first, liabilities next,
        any other type last), then the account name.
    """
    ranks = {"Assets": 0, "Liabilities": 1}
    return (ranks.get(row.kind, 2), _sort_key(row.account))
