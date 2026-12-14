"""Pure envelope-budget computation over a parsed Beancount ledger.

This module performs no I/O and imports neither the CLI nor Fava. It converts
Beancount entries into the core's own typed records, applies the resolution
rules, folds the results into per-month rows for every envelope plus the pool
and the cash balance, and reports diagnostics.

The one piece of Beancount-specific knowledge is confined to the adapter
helpers at the top of the module (``_unwrap``, ``_scan_accounts`` and friends);
everything below them works on plain records.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from beancount.core import compare, convert, interpolate
from beancount.core.amount import Amount
from beancount.core.data import Custom, Directive, Open, Posting, Transaction
from beancount.core.display_context import DisplayContext

from beancount_envelope_budget.schema import Severity, get_diagnostic, render_message

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "POOL",
    "ActivityEvent",
    "AllocationEvent",
    "BudgetResult",
    "CashRow",
    "Diagnostic",
    "Envelope",
    "EnvelopeReport",
    "GoalSchedule",
    "MonthRow",
    "Plan",
    "PlanChange",
    "PluginConfig",
    "Source",
    "compute",
    "entry_hash",
    "existing_allocations",
    "format_amount",
    "iter_months",
    "month_end",
    "month_of",
    "parse_plugin_config",
    "row_for",
    "row_index",
]

#: The reserved name of the unassigned pool.
POOL = "pool"

#: A planned monthly amount: a number, or the literal ``"avgN"``.
Monthly = Decimal | str

_ROOT_INCOME = "Income"
_ROOT_EQUITY = "Equity"
_INCOME_OR_EQUITY = frozenset({_ROOT_INCOME, _ROOT_EQUITY})
_CASH_ROOTS = frozenset({"Assets", "Liabilities"})
_MONTHS_PER_YEAR = 12
_ALLOCATE_ARGS = 3
#: The ``(module, config)`` pair shape of a Beancount ``options["plugin"]`` entry.
_PLUGIN_ENTRY_ARGS = 2

#: The shape of an average-of-N-months monthly amount, e.g. ``"avg3"``.
_AVG_PATTERN = re.compile(r"^avg(\d+)$")


# --- Records -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """A location in the ledger.

    Attributes:
        filename: The ledger file name.
        lineno: The one-based line number.
    """

    filename: str
    lineno: int


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A validation error or warning produced by the core.

    Attributes:
        code: The registered code, such as ``E001`` or ``W001``.
        severity: Whether the code is an error or a warning.
        message: The rendered, human-readable message.
        entry: The Beancount directive the diagnostic refers to, if any.
        source: A ledger location, when no directive is available.
    """

    code: str
    severity: Severity
    message: str
    entry: Directive | None = None
    source: Source | None = None


@dataclass(frozen=True, slots=True)
class ActivityEvent:
    """The effect of one posting on an envelope or the pool.

    Attributes:
        destination: An envelope name or :data:`POOL`.
        date: The transaction date.
        amount: The signed effect on the destination.
        entry: The source transaction, for linking back to it (its Beancount
            hash is derived from this when a view builds a detail line). It is
            excluded from equality.
        payee: The transaction's payee, if any.
        transaction_narration: The transaction's narration, if any.
        posting_narration: The posting's ``narration`` metadata, if any. This is
            the convention used by the ``autobean.narration`` plugin; it is
            read, not validated.
    """

    destination: str
    date: date
    amount: Decimal
    entry: Directive | None = field(default=None, compare=False, repr=False)
    payee: str | None = None
    transaction_narration: str | None = None
    posting_narration: str | None = None


@dataclass(frozen=True, slots=True)
class AllocationEvent:
    """One ``allocate`` directive.

    The report lists these per envelope-month so the Fava report can link each
    allocation back to its source directive.

    Attributes:
        date: The directive's date.
        envelope: The envelope that was funded.
        amount: The amount allocated; negative moves money back to the pool.
        entry: The source directive, for linking back to it in Fava (its
            Beancount hash is derived from this when a view builds an allocation
            line). It is excluded from equality.
    """

    date: date
    envelope: str
    amount: Decimal
    entry: Directive | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class Plan:
    """An envelope's funding parameters at one point in time.

    The same record is used for an envelope's base parameters, for the result of
    :meth:`Envelope.effective`, and as the fields an override may change.

    Attributes:
        monthly: The planned monthly amount, a number or ``"avgN"``, or ``None``.
        priority: The funding priority, lower first, or ``None``.
        goal: A savings goal — the total to contribute by ``by`` — or ``None``.
        goal_currency: The currency of the goal, if any.
        by: The date the goal should be reached by, if any.
        up_to: A balance ceiling paired with ``monthly``, if any.

    Examples:
        >>> Plan()
        Plan(monthly=None, priority=None, goal=None, goal_currency=None, by=None, up_to=None)
    """

    monthly: Monthly | None = None
    priority: Decimal | None = None
    goal: Decimal | None = None
    goal_currency: str | None = None
    by: date | None = None
    up_to: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PlanChange:
    """A dated change to an envelope's plan.

    Every field is ``None`` when the change does not name it, so applying a
    change touches only the fields it sets. A clearing change (from ``unplan``)
    resets the accumulated plan to defaults.

    Attributes:
        date: The date the change takes effect.
        monthly: The new monthly amount, or ``None`` when unchanged.
        priority: The new priority, or ``None`` when unchanged.
        goal: The new goal total, or ``None`` when unchanged.
        goal_currency: The currency of the new goal, or ``None``.
        by: The new deadline, or ``None`` when unchanged.
        up_to: The new balance ceiling, or ``None`` when unchanged.
        clears: Whether applying the change resets the plan to defaults.
        entry_hash: The Beancount hash of the source directive, for linking back
            to it in Fava (empty when the change has no source, as in a doctest).
    """

    date: date
    monthly: Monthly | None = None
    priority: Decimal | None = None
    goal: Decimal | None = None
    goal_currency: str | None = None
    by: date | None = None
    up_to: Decimal | None = None
    clears: bool = False
    entry_hash: str = ""


@dataclass(frozen=True, slots=True)
class GoalSchedule:
    """A goal envelope's funding schedule at one point in time.

    A goal is grown linearly from the month it first took effect to its ``by``
    month, counting both ends. This records the schedule behind
    :meth:`Envelope.funding_target`, so a report can explain the target: the
    ``goal`` is reached over ``total`` months, of which ``elapsed`` have passed.

    Attributes:
        start: The date the goal first took effect.
        by: The deadline the goal should be reached by.
        elapsed: The number of months counted so far, capped at ``total``.
        total: The total number of months from ``start`` to ``by``, inclusive.
        target: The on-track contribution target at the evaluated date.
    """

    start: date
    by: date
    elapsed: int
    total: int
    target: Decimal


@dataclass(frozen=True, slots=True)
class Envelope:
    """A declared envelope and its funding parameters.

    Attributes:
        name: The envelope's name.
        opened: The date the envelope was declared.
        closed: The date the envelope was retired, if any.
        plan: The base plan, from the ``open`` metadata.
        plans: Dated overrides, sorted by date.
        parent: A grouping label set on ``open``, or ``None``.
        note: Free text set on ``open``, or ``None``.
        source_hash: The Beancount hash of the ``open`` directive, for linking
            back to it in Fava (empty when there is no source).
        close_hash: The Beancount hash of the ``close`` directive, for linking
            back to it in Fava (empty when the envelope is open or has no
            source).
    """

    name: str
    opened: date
    closed: date | None
    plan: Plan
    plans: tuple[PlanChange, ...]
    parent: str | None = None
    note: str | None = None
    source_hash: str = ""
    close_hash: str = ""

    def effective(self, on: date) -> Plan:
        """Return the plan in force on a date.

        Args:
            on: The date to evaluate.

        Returns:
            The base plan with every override dated on or before ``on`` applied
            in order; a clearing override resets it to a default :class:`Plan`.
        """
        plan = self.plan
        for change in self.plans:
            if change.date > on:
                break
            if change.clears:
                plan = Plan()
                continue
            plan = replace(
                plan,
                monthly=(
                    change.monthly if change.monthly is not None else plan.monthly
                ),
                priority=(
                    change.priority if change.priority is not None else plan.priority
                ),
                goal=change.goal if change.goal is not None else plan.goal,
                goal_currency=(
                    change.goal_currency
                    if change.goal_currency is not None
                    else plan.goal_currency
                ),
                by=change.by if change.by is not None else plan.by,
                up_to=change.up_to if change.up_to is not None else plan.up_to,
            )
        return plan

    def has_plan(self, on: date) -> bool:
        """Return whether the envelope has a plan in force on a date.

        A plan is any of the forms the ledger funds: a ``monthly`` amount
        (with an optional ``up-to`` ceiling) or a savings ``goal`` with a
        ``by`` date. An envelope whose plan was cleared by ``unplan`` before
        ``on``, or whose only plan is dated after ``on``, has none.

        Args:
            on: The date to evaluate.

        Returns:
            ``True`` when the effective plan sets a funding parameter.

        Examples:
            >>> from decimal import Decimal
            >>> envelope = Envelope(
            ...     name="Groceries",
            ...     opened=date(2024, 1, 1),
            ...     closed=None,
            ...     plan=Plan(monthly=Decimal("100")),
            ...     plans=(),
            ... )
            >>> envelope.has_plan(date(2024, 1, 1))
            True
            >>> Envelope(
            ...     name="X", opened=date(2024, 1, 1), closed=None,
            ...     plan=Plan(), plans=(),
            ... ).has_plan(date(2024, 1, 1))
            False
        """
        plan = self.effective(on)
        return (
            plan.monthly is not None or plan.goal is not None or plan.up_to is not None
        )

    def funding_target(self, on: date) -> Decimal | None:
        """Return the on-track contribution target for a goal envelope.

        A goal envelope is one funded by a ``goal``. Its target is the total it
        should have contributed at ``on`` to be on schedule: ``goal`` grown
        linearly from the month the goal first took effect to its ``by`` month,
        both ends inclusive, so the target is ``goal`` once ``by`` arrives and a
        fraction of it before. It is compared against the envelope's cumulative
        contributions (see
        :meth:`EnvelopeReport.funded_at`), not its balance.

        Args:
            on: The date to evaluate.

        Returns:
            The target, or ``None`` when the envelope has no goal (or no
            ``by``).

        Examples:
            >>> emergency = Envelope(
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
            >>> emergency.funding_target(date(2026, 6, 15))
            Decimal('3000')
            >>> emergency.funding_target(date(2026, 12, 31))
            Decimal('6000')
            >>> Envelope("Misc", date(2026, 1, 1), None, Plan(), ()).funding_target(
            ...     date(2026, 6, 15)
            ... ) is None
            True
        """
        schedule = self.goal_schedule(on)
        return None if schedule is None else schedule.target

    def goal_schedule(self, on: date) -> GoalSchedule | None:
        """Return the funding schedule for a goal envelope.

        The schedule is the arithmetic behind :meth:`funding_target`: the month
        the goal first took effect, its deadline, the months elapsed and total,
        and the resulting target. A report uses it to explain why a goal reads
        under, on or over plan.

        Args:
            on: The date to evaluate.

        Returns:
            The :class:`GoalSchedule`, or ``None`` when the envelope has no
            goal (or no ``by``).

        Examples:
            >>> emergency = Envelope(
            ...     "Emergency",
            ...     date(2026, 1, 1),
            ...     None,
            ...     Plan(
            ...         goal=Decimal("6000"),
            ...         goal_currency="USD",
            ...         by=date(2026, 6, 30),
            ...     ),
            ...     (),
            ... )
            >>> schedule = emergency.goal_schedule(date(2026, 3, 15))
            >>> schedule.start, schedule.elapsed, schedule.total
            (datetime.date(2026, 1, 1), 3, 6)
            >>> schedule.target
            Decimal('3000')
        """
        plan = self.effective(on)
        if plan.goal is None or plan.by is None:
            return None
        start = _goal_start(self, on)
        if start is None:
            return None
        total = _months_inclusive(start, plan.by)
        if total <= 0:
            return GoalSchedule(start, plan.by, total, total, plan.goal)
        elapsed = max(0, min(_months_inclusive(start, on), total))
        return GoalSchedule(start, plan.by, elapsed, total, plan.goal * elapsed / total)


def _goal_start(envelope: Envelope, on: date) -> date | None:
    """Return the date an envelope's current goal first took effect.

    Args:
        envelope: The envelope.
        on: The date to evaluate.

    Returns:
        The ``open`` date when the base plan sets a goal, the date of the
        first ``plan`` on or before ``on`` that introduced one otherwise, or
        ``None`` when no goal is in effect. A clearing ``unplan`` drops the
        goal, so a later plan that sets one starts the clock again; changing
        ``goal`` or ``by`` does not.
    """
    start = envelope.opened if envelope.plan.goal is not None else None
    for change in envelope.plans:
        if change.date > on:
            break
        if change.clears:
            start = None
        elif change.goal is not None and start is None:
            start = change.date
    return start


def _months_inclusive(start: date, end: date) -> int:
    """Count whole months from one month to another, counting both ends.

    Args:
        start: Any date; only its month matters.
        end: Any date; only its month matters.

    Returns:
        The number of months, one when both dates fall in the same month, and
        negative when ``end``'s month is before ``start``'s.

    Examples:
        >>> _months_inclusive(date(2024, 1, 15), date(2024, 1, 31))
        1
        >>> _months_inclusive(date(2024, 1, 1), date(2024, 6, 10))
        6
    """
    return (end.year - start.year) * _MONTHS_PER_YEAR + (end.month - start.month) + 1


@dataclass(frozen=True, slots=True)
class MonthRow:
    """One month of an envelope's or the pool's ledger.

    Attributes:
        month: The first day of the month.
        opening: The balance carried in.
        allocated: Money assigned (or, for the pool, removed) this month.
        activity: The summed effects of postings this month.
    """

    month: date
    opening: Decimal
    allocated: Decimal
    activity: Decimal

    @property
    def closing(self) -> Decimal:
        """The balance carried out, opening plus allocated plus activity."""
        return self.opening + self.allocated + self.activity


@dataclass(frozen=True, slots=True)
class EnvelopeReport:
    """An envelope and its monthly rows.

    Attributes:
        envelope: The declared envelope.
        rows: One :class:`MonthRow` per month in the result.
    """

    envelope: Envelope
    rows: tuple[MonthRow, ...]

    @property
    def name(self) -> str:
        """The envelope's name."""
        return self.envelope.name

    @property
    def closing(self) -> Decimal:
        """The balance at the end of the final month, or zero."""
        return self.rows[-1].closing if self.rows else Decimal(0)

    def closing_at(self, month: date) -> Decimal:
        """Return the closing balance for a month.

        Args:
            month: The first day of the month, or any date within it.

        Returns:
            The closing balance for that month, or zero when the month is out
            of range.
        """
        index = row_index(self.rows, month)
        return Decimal(0) if index is None else self.rows[index].closing

    def funded_at(self, on: date) -> Decimal:
        """Return the amount credited toward the envelope's plan on a date.

        A ``monthly`` envelope is funded by the money assigned that month — the
        month's allocation — so the plan is judged as a flow: a month with no
        allocation reads as unfunded even when a balance carried in. An envelope
        with an ``up-to`` ceiling is measured by its closing balance, the balance
        the ceiling caps. A goal envelope — one with a ``goal`` and no
        ``monthly`` — is funded by its cumulative contributions, not its balance:
        the goal-start month's opening balance plus allocations, income and
        refunds since. Spending is ignored, so a goal that has been fully saved
        still reads as funded after the money is spent. The precedence matches
        :func:`~beancount_envelope_budget.report.plan_target`: a plan with a
        ``monthly`` and an ``up-to`` is measured as an up-to plan.

        Args:
            on: A date in the month to evaluate.

        Returns:
            The amount credited toward the plan.

        Examples:
            >>> row = MonthRow(
            ...     date(2026, 10, 1), Decimal(0), Decimal(550), Decimal("-403.69")
            ... )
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
            >>> report.funded_at(date(2026, 10, 31))
            Decimal('550')
            >>> report.closing_at(date(2026, 10, 31))
            Decimal('146.31')

            A month funded by carryover alone is not counted: the flow is the
            month's own allocation.

            >>> carried = EnvelopeReport(
            ...     Envelope(
            ...         "Rent",
            ...         date(2026, 10, 1),
            ...         None,
            ...         Plan(monthly=Decimal("550")),
            ...         (),
            ...     ),
            ...     (
            ...         MonthRow(
            ...             date(2026, 11, 1), Decimal("550"), Decimal(0), Decimal(0)
            ...         ),
            ...     ),
            ... )
            >>> carried.funded_at(date(2026, 11, 30))
            Decimal('0')
        """
        plan = self.envelope.effective(on)
        if plan.up_to is not None:
            return row_for(self.rows, on).closing
        if plan.monthly is None and plan.goal is not None:
            return self._goal_progress(on)
        return row_for(self.rows, on).allocated

    def _goal_progress(self, on: date) -> Decimal:
        """Return the cumulative contributions toward a goal envelope.

        The goal-start month's opening balance seeds the count, so a goal added
        to an already-funded envelope credits the money already there; then every
        allocation, income and refund since is added, while spending and
        other outflows are ignored. It equals the balance at ``on`` plus
        everything spent since the goal began, and it is what a goal's funding
        target is compared against. Month granularity matches the rest of the
        budget.

        Args:
            on: A date in the month to evaluate.

        Returns:
            The cumulative contributions, never reduced by spending.

        Examples:
            >>> rows = (
            ...     MonthRow(date(2026, 1, 1), Decimal(0), Decimal(500), Decimal(0)),
            ...     MonthRow(
            ...         date(2026, 2, 1), Decimal(500), Decimal(0), Decimal("-400")
            ...     ),
            ... )
            >>> report = EnvelopeReport(
            ...     Envelope(
            ...         "Trip",
            ...         date(2026, 1, 1),
            ...         None,
            ...         Plan(
            ...             goal=Decimal("1000"),
            ...             goal_currency="USD",
            ...             by=date(2026, 3, 31),
            ...         ),
            ...         (),
            ...     ),
            ...     rows,
            ... )
            >>> report.funded_at(date(2026, 2, 28))
            Decimal('500')
            >>> report.closing_at(date(2026, 2, 28))
            Decimal('100')
        """
        start = _goal_start(self.envelope, on)
        if start is None:
            return row_for(self.rows, on).closing
        start_index = row_index(self.rows, start)
        if start_index is None:
            return Decimal(0)
        stop_index = bisect_right(self.rows, month_of(on), key=lambda row: row.month)
        if start_index >= stop_index:
            return Decimal(0)
        progress = self.rows[start_index].opening
        for row in self.rows[start_index:stop_index]:
            progress += row.allocated + max(row.activity, Decimal(0))
        return progress


@dataclass(frozen=True, slots=True)
class CashRow:
    """The cash balance at one month end.

    Attributes:
        month: The first day of the month.
        balance: The ledger's cash balance on the last day of that month.
        accounts: The cash-leg accounts contributing to ``balance`` and their
            balances that month, in account order. The balances sum to
            ``balance``.
    """

    month: date
    balance: Decimal
    accounts: tuple[tuple[str, Decimal], ...] = ()


@dataclass(frozen=True, slots=True)
class BudgetResult:
    """The full outcome of a computation.

    Attributes:
        start: The start date, or ``None`` when tracking is not configured.
        operating_currency: The single operating currency, or ``""``.
        months: Every month in range, as first days.
        envelopes: Per-envelope reports, in declaration order.
        pool: Monthly rows for the unassigned pool.
        cash: The cash balance at each month end.
        diagnostics: Every error and warning, sorted deterministically.
        resolved: ``(id(posting), envelope)`` pairs for non-cash postings,
            when requested by ``collect_resolved``.
        activity: Per-posting activity detail, when requested by
            ``collect_activity``.
        allocations: Every ``allocate`` directive, for linking each allocation
            back to its source.
        pre_start_cash: The cash held on the day before the start date; the
            pool's opening balance and the cash carried into the first month.
        write_target: The file generated directives are appended to, from the
            ``write`` metadata on the ``start`` directive, or ``None``.
    """

    start: date | None
    operating_currency: str
    months: tuple[date, ...]
    envelopes: tuple[EnvelopeReport, ...]
    pool: tuple[MonthRow, ...]
    cash: tuple[CashRow, ...]
    diagnostics: tuple[Diagnostic, ...]
    resolved: tuple[tuple[int, str], ...] = ()
    activity: tuple[ActivityEvent, ...] = ()
    allocations: tuple[AllocationEvent, ...] = ()
    pre_start_cash: Decimal = Decimal(0)
    write_target: str | None = None

    def envelope(self, name: str) -> EnvelopeReport | None:
        """Return the report for an envelope by name.

        Args:
            name: The envelope's name.

        Returns:
            The matching report, or ``None``.
        """
        return next((report for report in self.envelopes if report.name == name), None)


# --- Adapter helpers (the only Beancount-aware section) ------------------------


@dataclass(frozen=True, slots=True)
class AccountInfo:
    """The envelope-relevant metadata of an account.

    Attributes:
        on_budget: Whether the account is marked ``on-budget: TRUE``.
        envelope: The account's ``envelope`` metadata, if any.
    """

    on_budget: bool
    envelope: str | None


@dataclass(frozen=True, slots=True)
class _RawDirective:
    """A parsed ``custom "envelope"`` directive.

    Attributes:
        date: The directive's date.
        verb: The first value after the ``envelope`` type.
        args: The remaining values, unwrapped from ``ValueType``.
        meta: The directive's metadata.
        entry: The source directive.
    """

    date: date
    verb: str
    args: tuple[object, ...]
    meta: dict[str, object]
    entry: Custom


@dataclass
class _Draft:
    """A mutable envelope under construction.

    Args:
        name: The envelope's name.
        opened: The declaration date.
    """

    name: str
    opened: date
    plan: Plan = field(default_factory=Plan)
    plans: list[PlanChange] = field(default_factory=list)
    closed: date | None = None
    parent: str | None = None
    note: str | None = None
    source_hash: str = ""
    close_hash: str = ""
    entry: Directive | None = None

    def freeze(self) -> Envelope:
        """Return the immutable envelope.

        Returns:
            The frozen :class:`Envelope`.
        """
        return Envelope(
            name=self.name,
            opened=self.opened,
            closed=self.closed,
            plan=self.plan,
            plans=tuple(sorted(self.plans, key=lambda change: change.date)),
            parent=self.parent,
            note=self.note,
            source_hash=self.source_hash,
            close_hash=self.close_hash,
        )

    def effective(self, on: date) -> Plan:
        """Return the plan in force on a date, before the draft is frozen.

        Args:
            on: The date to evaluate.

        Returns:
            The plan as :meth:`Envelope.effective` would resolve it.
        """
        return self.freeze().effective(on)


def _unwrap(value: object) -> object:
    """Unwrap a Beancount ``ValueType`` into its value.

    Args:
        value: A custom-directive value, possibly a ``ValueType``.

    Returns:
        The underlying value.
    """
    return getattr(value, "value", value)


def _meta(entry: Directive) -> dict[str, object]:
    """Return an entry's user metadata.

    Args:
        entry: Any Beancount directive.

    Returns:
        The metadata without Beancount's ``filename`` and ``lineno`` keys.
    """
    return {
        key: value
        for key, value in (entry.meta or {}).items()
        if key not in {"filename", "lineno"}
    }


def _source(entry: Directive | None) -> Source | None:
    """Return the ledger location of an entry.

    Args:
        entry: A directive, or ``None``.

    Returns:
        The :class:`Source`, or ``None`` when unavailable.
    """
    if entry is None or entry.meta is None:
        return None
    filename = entry.meta.get("filename")
    lineno = entry.meta.get("lineno")
    if filename is None or lineno is None:
        return None
    return Source(str(filename), int(lineno))


def _diag(
    code: str,
    *,
    entry: Directive | None = None,
    **fields: object,
) -> Diagnostic:
    """Build a diagnostic from the registry.

    Args:
        code: The registered diagnostic code.
        entry: The directive the diagnostic refers to, if any.
        **fields: Values for the message template.

    Returns:
        The constructed :class:`Diagnostic`.
    """
    return Diagnostic(
        code=code,
        severity=get_diagnostic(code).severity,
        message=render_message(code, **fields),
        entry=entry,
        source=_source(entry),
    )


def _root(account: str) -> str:
    """Return an account's top-level component.

    Args:
        account: A full account name.

    Returns:
        The first colon-separated component.
    """
    return account.split(":", 1)[0]


def _amount_number(units: Amount | None) -> Decimal | None:
    """Return the numeric part of an amount, when present.

    Beancount types an amount's number as optional; a booked posting always
    carries one, but the type checker cannot know that.

    Args:
        units: A posting's units, or ``None``.

    Returns:
        The number, or ``None`` when there is no amount or no number.
    """
    if units is None or units.number is None:
        return None
    return units.number


def _operating_value(posting: Posting, operating_currency: str) -> Decimal | None:
    """Return a posting's signed value in the operating currency.

    A posting is valued at its Beancount weight, the same value Beancount
    balances a transaction by, so a commodity posting is converted through its
    cost or price: ``5 VTI {200.00 USD}`` counts as ``1000.00 USD``, and
    ``2 VTI @ 210.00 USD`` as ``420.00 USD``. A posting already in the operating
    currency is normally its own weight, but a cost or price on it is honoured
    too. A posting with no units, or whose weight is in a different currency, has
    no operating value.

    Args:
        posting: The posting.
        operating_currency: The single operating currency, or ``""`` when none.

    Returns:
        The signed amount in the operating currency, or ``None`` when the
        posting has no amount or cannot be converted.
    """
    units = posting.units
    if units is None:
        return None
    if not operating_currency:
        return units.number if isinstance(units.number, Decimal) else None
    weight = convert.get_weight(posting)
    if not isinstance(weight.number, Decimal):
        return None
    if weight.currency != operating_currency:
        return None
    return weight.number


# --- Small public helpers ------------------------------------------------------


def month_of(value: date) -> date:
    """Return the first day of the month containing a date.

    Args:
        value: Any date.

    Returns:
        The first day of that month.

    Examples:
        >>> month_of(date(2024, 2, 15))
        datetime.date(2024, 2, 1)
    """
    return value.replace(day=1)


def month_end(value: date) -> date:
    """Return the last calendar day of the month containing a date.

    Args:
        value: Any date.

    Returns:
        The last day of that month.

    Examples:
        >>> month_end(date(2024, 2, 15))
        datetime.date(2024, 2, 29)
        >>> month_end(date(2024, 12, 1))
        datetime.date(2024, 12, 31)
    """
    first = month_of(value)
    nxt = (
        date(first.year + 1, 1, 1)
        if first.month == _MONTHS_PER_YEAR
        else date(first.year, first.month + 1, 1)
    )
    return nxt - timedelta(days=1)


def existing_allocations(
    entries: list[Directive],
) -> dict[tuple[str, date], Decimal]:
    r"""Sum existing ``allocate`` directives by envelope and month.

    ``Custom`` directives have no natural key, so "does this envelope-month
    already have an allocation?" is a semantic, summed question over the
    ledger, not a lookup. The CLI's ``fund`` and the Fava report both ask it.

    Args:
        entries: The ledger entries.

    Returns:
        A mapping from ``(envelope, month)`` to the summed allocation.

    Examples:
        A pool allocation is keyed by the month of its date:

        >>> from beancount.parser import parser
        >>> entries, _errors, _options = parser.parse_string(
        ...     '2024-01-31 custom "envelope" "allocate" "Groceries" 600.00 USD\n'
        ... )
        >>> existing_allocations(entries)
        {('Groceries', datetime.date(2024, 1, 1)): Decimal('600.00')}
    """
    totals: dict[tuple[str, date], Decimal] = {}
    for entry in entries:
        if not isinstance(entry, Custom) or entry.type != "envelope":
            continue
        values = [_unwrap(value) for value in entry.values]
        if len(values) < _ALLOCATE_ARGS or values[0] != "allocate":
            continue
        name, amount = values[1], values[2]
        if not isinstance(name, str) or not isinstance(amount, Amount):
            continue
        key = (name, month_of(entry.date))
        totals[key] = totals.get(key, Decimal(0)) + (amount.number or Decimal(0))
    return totals


def iter_months(start: date, end: date) -> list[date]:
    """List the first day of every month from ``start`` to ``end`` inclusive.

    Args:
        start: Any date; only its month matters.
        end: Any date; only its month matters.

    Returns:
        The first day of each month in range, ascending.

    Examples:
        >>> [day.isoformat() for day in iter_months(date(2024, 1, 15), date(2024, 3, 2))]
        ['2024-01-01', '2024-02-01', '2024-03-01']
    """
    months: list[date] = []
    cursor = month_of(start)
    last = month_of(end)
    while cursor <= last:
        months.append(cursor)
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == _MONTHS_PER_YEAR
            else date(cursor.year, cursor.month + 1, 1)
        )
    return months


def row_index(rows: Sequence[MonthRow], month: date) -> int | None:
    """Return the index of a month's row, or ``None`` when it is not in range.

    Args:
        rows: The computed rows, ascending by month.
        month: Any date; only its month matters.

    Returns:
        The index of the row for that month, or ``None`` when the month falls
        between the rows' months.

    Examples:
        >>> rows = (
        ...     MonthRow(date(2024, 1, 1), Decimal(0), Decimal(0), Decimal(0)),
        ...     MonthRow(date(2024, 3, 1), Decimal(0), Decimal(0), Decimal(0)),
        ... )
        >>> row_index(rows, date(2024, 3, 15))
        1
        >>> row_index(rows, date(2024, 2, 1)) is None
        True
    """
    goal = month_of(month)
    index = bisect_left(rows, goal, key=lambda row: row.month)
    if index < len(rows) and rows[index].month == goal:
        return index
    return None


def row_for(rows: Sequence[MonthRow], month: date) -> MonthRow:
    """Return a monthly row for any month, projecting outside the range.

    Args:
        rows: The computed rows, ascending by month.
        month: The month to evaluate.

    Returns:
        The row for that month; before the range it is all zeros, and after the
        range it carries the final closing balance forward with no activity.
    """
    goal = month_of(month)
    if not rows or goal < rows[0].month:
        return MonthRow(goal, Decimal(0), Decimal(0), Decimal(0))
    row = rows[bisect_right(rows, goal, key=lambda item: item.month) - 1]
    if row.month == goal:
        return row
    return MonthRow(goal, row.closing, Decimal(0), Decimal(0))


def format_amount(value: Decimal, currency: str = "") -> str:
    """Format an amount for a diagnostic message.

    Args:
        value: The amount.
        currency: The currency code, appended when non-empty.

    Returns:
        The amount with two decimal places, and the currency if given.

    Examples:
        >>> format_amount(Decimal("-500"), "USD")
        '-500.00 USD'
        >>> format_amount(Decimal("0"))
        '0.00'
    """
    text = f"{value:.2f}"
    return f"{text} {currency}" if currency else text


def entry_hash(entry: Directive) -> str:
    """Return Beancount's hash of a directive, for linking back to it.

    The report stores the source directive on each activity, allocation and pool
    event and derives its hash here when a view is built, so ``compute`` never
    hashes the whole ledger. The value is the same Beancount's
    ``compare.hash_entry`` yields, so Fava can resolve it to the entry.

    Args:
        entry: The source directive.

    Returns:
        The entry's hash.

    Examples:
        >>> from beancount.parser import parser
        >>> entries, _errors, _options = parser.parse_string(
        ...     '2024-01-01 custom "envelope" "open" "Groceries"'
        ... )
        >>> len(entry_hash(entries[0]))
        32
    """
    return compare.hash_entry(entry)


# --- Scanning ------------------------------------------------------------------


def _operating_currency(
    options: Mapping[str, object],
    diagnostics: list[Diagnostic],
) -> str:
    """Read the single operating currency from the ledger options.

    Args:
        options: The Beancount options map.
        diagnostics: The list to append a diagnostic to on failure.

    Returns:
        The operating currency, or ``""`` when it is missing or ambiguous.
    """
    value = options.get("operating_currency")
    if isinstance(value, str):
        return value
    if isinstance(value, list | tuple) and len(value) == 1:
        return str(value[0])
    diagnostics.append(_diag("E009"))
    return ""


def _scan_accounts(
    entries: list[Directive],
    diagnostics: list[Diagnostic],
) -> dict[str, AccountInfo]:
    """Collect the envelope-relevant metadata of every opened account.

    Args:
        entries: The ledger entries.
        diagnostics: The list to append diagnostics to.

    Returns:
        A mapping from account name to :class:`AccountInfo`.
    """
    accounts: dict[str, AccountInfo] = {}
    for entry in entries:
        if not isinstance(entry, Open):
            continue
        meta = _meta(entry)
        on_budget = False
        marker = meta.get("on-budget")
        if marker is True:
            if _root(entry.account) in _CASH_ROOTS:
                on_budget = True
            else:
                diagnostics.append(_diag("E004", entry=entry, account=entry.account))
        elif marker is not None and marker is not False:
            diagnostics.append(_diag("E004", entry=entry, account=entry.account))
        envelope = meta.get("envelope")
        if envelope is not None and not isinstance(envelope, str):
            diagnostics.append(
                _diag(
                    "E008",
                    entry=entry,
                    detail=f"envelope on {entry.account} must be a string",
                )
            )
            envelope = None
        accounts[entry.account] = AccountInfo(on_budget=on_budget, envelope=envelope)
    return accounts


def _start_date(
    entries: list[Directive],
    diagnostics: list[Diagnostic],
) -> date | None:
    """Find the start date.

    Args:
        entries: The ledger entries.
        diagnostics: The list to append diagnostics to.

    Returns:
        The earliest start date, or ``None`` when there is no start directive.
    """
    starts = [
        entry
        for entry in entries
        if isinstance(entry, Custom) and entry.type == "envelope" and _is_start(entry)
    ]
    if not starts:
        diagnostics.append(_diag("W003"))
        return None
    starts.sort(key=lambda entry: entry.date)
    diagnostics.extend(
        _diag("E008", entry=duplicate, detail="duplicate start directive")
        for duplicate in starts[1:]
    )
    return starts[0].date


def _is_start(entry: Custom) -> bool:
    """Report whether a custom directive is the ``start`` verb.

    Args:
        entry: A custom directive.

    Returns:
        ``True`` when the first value is ``start``.
    """
    return bool(entry.values) and _unwrap(entry.values[0]) == "start"


def _write_target(
    entries: list[Directive],
    start: date | None,
    options: Mapping[str, object],
    diagnostics: list[Diagnostic],
) -> str | None:
    """Read and check the optional write target on the ``start`` directive.

    The target is the ledger's own declaration of where generated directives go,
    so the CLI's ``--write`` and the Fava report share one source. It must be a
    non-empty string naming a Beancount file inside the ledger's directory; a bad
    path is reported rather than used.

    Args:
        entries: The ledger entries.
        start: The start date, or ``None`` when tracking is not configured.
        options: The Beancount options map, for the ledger's directory.
        diagnostics: The list to append diagnostics to.

    Returns:
        The write target path text, or ``None`` when none is declared.
    """
    if start is None:
        return None
    for entry in entries:
        if (
            not isinstance(entry, Custom)
            or entry.type != "envelope"
            or not _is_start(entry)
            or entry.date != start
        ):
            continue
        value = entry.meta.get("write")
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            diagnostics.append(
                _diag("E008", entry=entry, detail="write must be a path string")
            )
            return None
        target = value.strip()
        problem = _write_target_problem(target, options)
        if problem is not None:
            diagnostics.append(_diag("E008", entry=entry, detail=problem))
            return None
        return target
    return None


def _write_target_problem(target: str, options: Mapping[str, object]) -> str | None:
    """Describe why a write target is unusable, or ``None`` when it is fine.

    Args:
        target: The ``write`` metadata text.
        options: The Beancount options map, for the ledger's directory.

    Returns:
        A diagnostic detail, or ``None`` when the target is a Beancount file
        inside the ledger's directory.
    """
    path = Path(target)
    if path.suffix not in (".bean", ".beancount"):
        return f"write target {target} is not a .bean or .beancount file"
    base = _ledger_base(options)
    if base is None:
        return None
    resolved = (base / path).resolve() if not path.is_absolute() else path.resolve()
    if not resolved.is_relative_to(base):
        return f"write target {target} is outside the ledger directory"
    return None


def _ledger_base(options: Mapping[str, object]) -> Path | None:
    """Return the ledger's directory, resolved, or ``None`` when unknown.

    Args:
        options: The Beancount options map.

    Returns:
        The resolved directory of the loaded ledger, or ``None`` for a
        synthetic ledger such as one loaded from a string.
    """
    filename = options.get("filename")
    if not isinstance(filename, str) or filename.startswith("<"):
        return None
    return Path(filename).resolve().parent


def _custom_directives(
    entries: list[Directive],
    diagnostics: list[Diagnostic],
) -> list[_RawDirective]:
    """Parse every ``custom "envelope"`` directive, in order.

    Args:
        entries: The ledger entries.
        diagnostics: The list to append diagnostics to.

    Returns:
        The parsed directives, sorted by date (stable for equal dates).
    """
    raw: list[_RawDirective] = []
    for entry in entries:
        if not isinstance(entry, Custom) or entry.type != "envelope":
            continue
        if _is_start(entry):
            continue
        values = [_unwrap(value) for value in entry.values]
        verb = values[0] if values else None
        if not isinstance(verb, str) or not verb:
            diagnostics.append(
                _diag("E008", entry=entry, detail="missing envelope verb")
            )
            continue
        raw.append(
            _RawDirective(
                date=entry.date,
                verb=verb,
                args=tuple(values[1:]),
                meta=_meta(entry),
                entry=entry,
            )
        )
    return raw


# --- Metadata parsing ----------------------------------------------------------


def _as_decimal(value: object) -> Decimal | None:
    """Coerce a metadata value to :class:`~decimal.Decimal`.

    Args:
        value: A metadata value.

    Returns:
        The decimal value, or ``None`` when it is not numeric.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    return None


def _parse_monthly(
    value: object,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> Monthly | None:
    """Parse a ``monthly`` metadata value.

    Args:
        value: The raw metadata value.
        name: The envelope or directive name, for the diagnostic.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The parsed value, or ``None`` on error.
    """
    if value is None:
        return None
    if isinstance(value, str):
        match = _AVG_PATTERN.match(value)
        if match is not None and int(match.group(1)) >= 1:
            return value
        diagnostics.append(
            _diag(
                "E008",
                entry=entry,
                detail=f'monthly for {name} must be a number or "avgN"',
            )
        )
        return None
    number = _as_decimal(value)
    if number is None:
        diagnostics.append(
            _diag(
                "E008",
                entry=entry,
                detail=f'monthly for {name} must be a number or "avgN"',
            )
        )
    return number


def _parse_priority(
    value: object,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> Decimal | None:
    """Parse a ``priority`` metadata value.

    Args:
        value: The raw metadata value.
        name: The envelope or directive name, for the diagnostic.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The parsed number, or ``None`` on error.
    """
    if value is None:
        return None
    number = _as_decimal(value)
    if number is None:
        diagnostics.append(
            _diag(
                "E008",
                entry=entry,
                detail=f"priority for {name} must be a number",
            )
        )
    return number


def _parse_up_to(
    value: object,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> Decimal | None:
    """Parse an ``up-to`` metadata value.

    Args:
        value: The raw metadata value, expected to be a positive number.
        name: The envelope name, for the diagnostic.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The parsed number, or ``None`` on error.
    """
    if value is None:
        return None
    number = _as_decimal(value)
    if number is None or number <= 0:
        diagnostics.append(
            _diag(
                "E008",
                entry=entry,
                detail=f"up-to for {name} must be a positive number",
            )
        )
        return None
    return number


def _parse_target(
    value: object,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> tuple[Decimal, str] | None:
    """Parse a ``goal`` metadata value.

    Args:
        value: The raw metadata value, expected to be an amount.
        name: The envelope name, for the diagnostic.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        A ``(amount, currency)`` pair, or ``None`` on error.
    """
    if value is None:
        return None
    if isinstance(value, Amount):
        number = _amount_number(value)
        if number is not None:
            return number, value.currency
    diagnostics.append(
        _diag("E008", entry=entry, detail=f"goal for {name} must be an amount")
    )
    return None


def _parse_by(
    value: object,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> date | None:
    """Parse a ``by`` metadata value.

    Args:
        value: The raw metadata value, expected to be a date.
        name: The envelope name, for the diagnostic.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The parsed date, or ``None`` on error.
    """
    if value is None:
        return None
    if isinstance(value, date):
        return value
    diagnostics.append(
        _diag("E008", entry=entry, detail=f"by for {name} must be a date")
    )
    return None


# --- Declaration processing ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Declarations:
    """The outcome of processing envelope directives.

    Attributes:
        envelopes: Declared envelopes, in declaration order.
        allocate: The ``allocate`` directives.
    """

    envelopes: tuple[Envelope, ...]
    allocate: tuple[AllocationEvent, ...]


def _validate_plan(
    plan: Plan,
    name: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> None:
    """Report a plan whose metadata has no effect or conflicts.

    Args:
        plan: The resulting plan.
        name: The envelope name.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.
    """
    detail: str | None = None
    if plan.monthly is not None and plan.goal is not None:
        detail = "monthly and goal are mutually exclusive"
    elif plan.goal is not None and plan.by is None:
        detail = "goal requires by"
    elif plan.by is not None and plan.goal is None:
        detail = "by requires goal"
    elif plan.up_to is not None and plan.goal is not None:
        detail = "up-to and goal are mutually exclusive"
    elif plan.up_to is not None and plan.monthly is None:
        detail = "up-to requires monthly"
    if detail is not None:
        diagnostics.append(_diag("E010", entry=entry, name=name, detail=detail))


def _handle_open(
    raw: _RawDirective,
    drafts: dict[str, _Draft],
    order: list[str],
    diagnostics: list[Diagnostic],
) -> None:
    """Handle an ``open`` directive.

    Args:
        raw: The parsed directive.
        drafts: The in-progress envelopes, keyed by name.
        order: Declaration order, extended in place.
        diagnostics: The list to append diagnostics to.
    """
    name = raw.args[0] if raw.args else None
    if not isinstance(name, str) or not name:
        diagnostics.append(
            _diag("E008", entry=raw.entry, detail="envelope name must be a string")
        )
        return
    if name == POOL:
        diagnostics.append(
            _diag("E008", entry=raw.entry, detail=f'"{POOL}" is a reserved name')
        )
        return
    if name in drafts:
        diagnostics.append(_diag("E003", entry=raw.entry, name=name))
        return
    goal = _parse_target(raw.meta.get("goal"), name, raw.entry, diagnostics)
    parent = raw.meta.get("parent")
    if parent is not None and not isinstance(parent, str):
        diagnostics.append(
            _diag(
                "E008",
                entry=raw.entry,
                detail=f"parent for {name} must be a string",
            )
        )
        parent = None
    note = raw.meta.get("note")
    if note is not None and not isinstance(note, str):
        diagnostics.append(
            _diag(
                "E008",
                entry=raw.entry,
                detail=f"note for {name} must be a string",
            )
        )
        note = None
    plan = Plan(
        monthly=_parse_monthly(raw.meta.get("monthly"), name, raw.entry, diagnostics),
        priority=_parse_priority(
            raw.meta.get("priority"), name, raw.entry, diagnostics
        ),
        goal=goal[0] if goal is not None else None,
        goal_currency=goal[1] if goal is not None else None,
        by=_parse_by(raw.meta.get("by"), name, raw.entry, diagnostics),
        up_to=_parse_up_to(raw.meta.get("up-to"), name, raw.entry, diagnostics),
    )
    _validate_plan(plan, name, raw.entry, diagnostics)
    drafts[name] = _Draft(
        name=name,
        opened=raw.date,
        plan=plan,
        parent=parent,
        note=note,
        source_hash=compare.hash_entry(raw.entry),
        entry=raw.entry,
    )
    order.append(name)


def _handle_plan(
    raw: _RawDirective,
    drafts: dict[str, _Draft],
    diagnostics: list[Diagnostic],
) -> None:
    """Handle a ``plan`` directive.

    Args:
        raw: The parsed directive.
        drafts: The in-progress envelopes, keyed by name.
        diagnostics: The list to append diagnostics to.
    """
    name = raw.args[0] if raw.args else None
    if not isinstance(name, str) or name not in drafts:
        diagnostics.append(_diag("E001", entry=raw.entry, name=name))
        return
    goal = _parse_target(raw.meta.get("goal"), name, raw.entry, diagnostics)
    drafts[name].plans.append(
        PlanChange(
            date=raw.date,
            monthly=_parse_monthly(
                raw.meta.get("monthly"), name, raw.entry, diagnostics
            ),
            priority=_parse_priority(
                raw.meta.get("priority"), name, raw.entry, diagnostics
            ),
            goal=goal[0] if goal is not None else None,
            goal_currency=goal[1] if goal is not None else None,
            by=_parse_by(raw.meta.get("by"), name, raw.entry, diagnostics),
            up_to=_parse_up_to(raw.meta.get("up-to"), name, raw.entry, diagnostics),
            entry_hash=compare.hash_entry(raw.entry),
        )
    )
    _validate_plan(drafts[name].effective(raw.date), name, raw.entry, diagnostics)


def _handle_unplan(
    raw: _RawDirective,
    drafts: dict[str, _Draft],
    diagnostics: list[Diagnostic],
) -> None:
    """Handle an ``unplan`` directive.

    Clears the envelope's plan from the directive's date on, without touching
    its balance or removing it from reports.

    Args:
        raw: The parsed directive.
        drafts: The in-progress envelopes, keyed by name.
        diagnostics: The list to append diagnostics to.
    """
    name = raw.args[0] if raw.args else None
    if not isinstance(name, str) or name not in drafts:
        diagnostics.append(_diag("E001", entry=raw.entry, name=name))
        return
    drafts[name].plans.append(
        PlanChange(
            date=raw.date,
            clears=True,
            entry_hash=compare.hash_entry(raw.entry),
        )
    )


def _parse_amount(
    value: object,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> Amount | None:
    """Parse a positional amount argument.

    Args:
        value: The raw positional value.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The amount, or ``None`` on error.
    """
    if isinstance(value, Amount):
        return value
    diagnostics.append(
        _diag("E008", entry=entry, detail="amount must be a number and currency")
    )
    return None


def _valid_target(
    name: object,
    drafts: dict[str, _Draft],
    on: date,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> str | None:
    """Validate that an envelope reference names a live envelope.

    Args:
        name: The referenced envelope name.
        drafts: The declared envelopes, keyed by name.
        on: The date of the reference.
        entry: The source directive.
        diagnostics: The list to append diagnostics to.

    Returns:
        The valid name, or ``None`` when the reference is invalid.
    """
    if not isinstance(name, str) or name not in drafts:
        diagnostics.append(_diag("E001", entry=entry, name=name))
        return None
    closed = drafts[name].closed
    if closed is not None and closed < on:
        diagnostics.append(_diag("E003", entry=entry, name=name))
        return None
    return name


def _process_declarations(
    raw_directives: list[_RawDirective],
    start: date,
    operating_currency: str,
    diagnostics: list[Diagnostic],
    *,
    reference: date,
    require_plans: bool,
) -> _Declarations:
    """Process every envelope directive on or after the start date.

    Args:
        raw_directives: The parsed directives, in order.
        start: The start date.
        operating_currency: The single operating currency.
        diagnostics: The list to append diagnostics to.
        reference: The date to judge an envelope's plan against, for
            :data:`W004`.
        require_plans: Whether to emit :data:`W004` for an open envelope with no
            active plan.

    Returns:
        The declared envelopes and the allocation events.
    """
    drafts: dict[str, _Draft] = {}
    order: list[str] = []
    allocate: list[AllocationEvent] = []
    for raw in raw_directives:
        if raw.date < start and raw.verb in {"open", "allocate"}:
            diagnostics.append(
                _diag(
                    "W002",
                    entry=raw.entry,
                    kind=f'"{raw.verb}" directive',
                    name=_label(raw),
                )
            )
            continue
        if not _directive_currency_ok(raw, operating_currency, diagnostics):
            continue
        if raw.verb == "open":
            _handle_open(raw, drafts, order, diagnostics)
        elif raw.verb == "plan":
            _handle_plan(raw, drafts, diagnostics)
        elif raw.verb == "unplan":
            _handle_unplan(raw, drafts, diagnostics)
        elif raw.verb == "allocate":
            _handle_allocate(raw, drafts, allocate, diagnostics)
        elif raw.verb == "close":
            _handle_close(raw, drafts, diagnostics)
        else:
            diagnostics.append(
                _diag("E008", entry=raw.entry, detail=f"unknown verb {raw.verb!r}")
            )
    if require_plans:
        _report_planless(drafts, order, reference, diagnostics)
    return _Declarations(
        envelopes=tuple(drafts[name].freeze() for name in order),
        allocate=tuple(allocate),
    )


def _report_planless(
    drafts: dict[str, _Draft],
    order: list[str],
    reference: date,
    diagnostics: list[Diagnostic],
) -> None:
    """Warn about each open envelope whose plan sets nothing as of a date.

    The warning attaches to the envelope's ``open`` directive so the report can
    link to it. Envelopes not yet open at ``reference``, and closed envelopes,
    are never reported. The check reads the effective plan at ``reference``, so a
    plan cleared by ``unplan`` or dated after ``reference`` counts as no plan,
    while an earlier plan that a later directive left untouched does.

    Args:
        drafts: The in-progress envelopes, keyed by name.
        order: The declaration order.
        reference: The date to judge the plan against.
        diagnostics: The list to append diagnostics to.
    """
    for name in order:
        draft = drafts[name]
        if draft.opened > reference or draft.closed is not None:
            continue
        if draft.freeze().has_plan(reference):
            continue
        diagnostics.append(_diag("W004", entry=draft.entry, name=name))


def _check_currency(
    amount: Amount,
    entry: Directive,
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> bool:
    """Check a directive amount against the operating currency.

    Args:
        amount: The amount to check.
        entry: The source directive.
        operating_currency: The single operating currency.
        diagnostics: The list to append diagnostics to.

    Returns:
        ``True`` when the amount is in the operating currency (or there is
        none).
    """
    if not operating_currency or amount.currency == operating_currency:
        return True
    diagnostics.append(
        _diag(
            "E006",
            entry=entry,
            currency=amount.currency,
            date=entry.date.isoformat(),
            operating_currency=operating_currency,
        )
    )
    return False


def _directive_currency_ok(
    raw: _RawDirective,
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> bool:
    """Check every amount in a directive against the operating currency.

    Args:
        raw: The parsed directive.
        operating_currency: The single operating currency.
        diagnostics: The list to append diagnostics to.

    Returns:
        ``True`` when every amount is in the operating currency.
    """
    amounts = [arg for arg in raw.args if isinstance(arg, Amount)]
    goal = raw.meta.get("goal")
    if isinstance(goal, Amount):
        amounts.append(goal)
    return all(
        _check_currency(amount, raw.entry, operating_currency, diagnostics)
        for amount in amounts
    )


def _label(raw: _RawDirective) -> str:
    """Return a human label for a directive, for diagnostics.

    Args:
        raw: The parsed directive.

    Returns:
        The first argument when it is a string, else the verb.
    """
    first = raw.args[0] if raw.args else None
    return first if isinstance(first, str) else raw.verb


def _handle_allocate(
    raw: _RawDirective,
    drafts: dict[str, _Draft],
    allocate: list[AllocationEvent],
    diagnostics: list[Diagnostic],
) -> None:
    """Handle an ``allocate`` directive.

    Args:
        raw: The parsed directive.
        drafts: The declared envelopes, keyed by name.
        allocate: The allocation events, extended in place.
        diagnostics: The list to append diagnostics to.
    """
    name = raw.args[0] if raw.args else None
    amount = _parse_amount(
        raw.args[1] if len(raw.args) > 1 else None, raw.entry, diagnostics
    )
    envelope_name = _valid_target(name, drafts, raw.date, raw.entry, diagnostics)
    number = _amount_number(amount)
    if envelope_name is None or number is None:
        return
    allocate.append(
        AllocationEvent(
            date=raw.date,
            envelope=envelope_name,
            amount=number,
            entry=raw.entry,
        )
    )


def _handle_close(
    raw: _RawDirective,
    drafts: dict[str, _Draft],
    diagnostics: list[Diagnostic],
) -> None:
    """Handle a ``close`` directive.

    Args:
        raw: The parsed directive.
        drafts: The declared envelopes, keyed by name.
        diagnostics: The list to append diagnostics to.
    """
    name = raw.args[0] if raw.args else None
    if not isinstance(name, str) or name not in drafts:
        diagnostics.append(_diag("E001", entry=raw.entry, name=name))
        return
    if drafts[name].closed is not None:
        diagnostics.append(_diag("E003", entry=raw.entry, name=name))
        return
    drafts[name].closed = raw.date
    drafts[name].close_hash = compare.hash_entry(raw.entry)


# --- Transaction processing ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Effects:
    """The effects gathered from transactions.

    Attributes:
        activity: ``(envelope or pool, month, amount)`` activity events.
        cash: ``(date, amount)`` cash changes.
        cash_accounts: ``(account, date, amount)`` cash-leg movements, so the cash
            balance can be broken down by account.
        resolved: ``(id(posting), envelope)`` resolutions, when requested.
    """

    activity: tuple[tuple[str, date, Decimal], ...]
    cash: tuple[tuple[date, Decimal], ...]
    resolved: tuple[tuple[int, str], ...] = ()
    details: tuple[ActivityEvent, ...] = ()
    cash_accounts: tuple[tuple[str, date, Decimal], ...] = ()


def _resolve_envelope(
    posting_meta: dict[str, object],
    transaction_meta: dict[str, object],
    account: str,
    info: AccountInfo | None,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> str:
    """Resolve a non-cash posting's destination envelope or the pool.

    A transaction-level override applies only to postings whose account names a
    real envelope; an account set to the reserved value ``pool`` stays in the
    pool regardless, so an override never redirects a posting that goes to the
    pool.

    Args:
        posting_meta: The posting's metadata.
        transaction_meta: The transaction's metadata.
        account: The posting's account.
        info: The account's :class:`AccountInfo`, if opened.
        entry: The source transaction.
        diagnostics: The list to append diagnostics to.

    Returns:
        An envelope name or :data:`POOL`.
    """
    posting_env = posting_meta.get("envelope")
    if posting_env is not None:
        if isinstance(posting_env, str):
            return posting_env
        diagnostics.append(
            _diag(
                "E008",
                entry=entry,
                detail=f"envelope on posting {account} must be a string",
            )
        )
        return POOL
    if info is None or info.envelope is None:
        return _default_destination(account, entry, diagnostics)
    if info.envelope == POOL:
        return POOL
    transaction_env = transaction_meta.get("envelope")
    if isinstance(transaction_env, str):
        return transaction_env
    return info.envelope


def _default_destination(
    account: str,
    entry: Directive,
    diagnostics: list[Diagnostic],
) -> str:
    """Return the pool for an account with no envelope of its own.

    Income and Equity accounts resolve to the pool; any other account is an
    error (``E002``) and also resolves to the pool.

    Args:
        account: The posting's account.
        entry: The source transaction.
        diagnostics: The list to append diagnostics to.

    Returns:
        The pool.
    """
    if _root(account) in _INCOME_OR_EQUITY:
        return POOL
    diagnostics.append(_diag("E002", entry=entry, account=account))
    return POOL


@dataclass(frozen=True, slots=True)
class _Valuation:
    """The operating currency and the options used to value and tolerate.

    Attributes:
        currency: The single operating currency, or ``""`` when none.
        options: The ledger options map, for the display context and the
            inferred rounding tolerance.
    """

    currency: str
    options: Mapping[str, object]

    def quantize(self, value: Decimal) -> Decimal:
        """Return an amount at the ledger's Beancount display precision.

        Beancount records the precision it renders each currency at in the
        ``dcontext`` option. An amount carrying more digits than the ledger
        displays — the cost-basis weight of an imported trade, say — has a
        sub-cent tail that would otherwise linger in a balance and show up as
        ``-0.00``. Rounding to that precision keeps every operating amount the
        same figure Beancount prints. When the option is absent, or the currency
        has no recorded precision, the value is returned unchanged.

        Args:
            value: An amount in the operating currency.

        Returns:
            The amount rounded to the ledger's display precision.
        """
        dcontext = self.options.get("dcontext")
        if not self.currency or not isinstance(dcontext, DisplayContext):
            return value
        return dcontext.quantize(value, self.currency)

    def value(self, posting: Posting) -> Decimal | None:
        """Return a posting's signed operating value, at display precision.

        Args:
            posting: The posting.

        Returns:
            The posting's value in the operating currency rounded for display,
            or ``None`` when it has none.
        """
        number = _operating_value(posting, self.currency)
        return None if number is None else self.quantize(number)


@dataclass(frozen=True, slots=True)
class _Collect:
    """What the transaction scan should record alongside the balances.

    Attributes:
        resolved: Whether to record each posting's resolved envelope.
        activity: Whether to record per-posting activity detail.
    """

    resolved: bool = False
    activity: bool = False


@dataclass(frozen=True, slots=True)
class _Scan:
    """The state a transaction scan accumulates into.

    Attributes:
        valuation: The operating currency and display context.
        accounts: The account metadata.
        envelopes: The declared envelopes, keyed by name, for live lookups.
        diagnostics: The list to append diagnostics to.
        activity: The ``(destination, date, amount)`` events, extended in place.
        details: The per-posting detail events, extended in place.
        resolved: The ``(id(posting), envelope)`` pairs, extended in place.
        cash_accounts: The ``(account, date, amount)`` cash-leg movements,
            extended in place, so the cash balance can be broken down by account.
        collect: What to record alongside the balances.
    """

    valuation: _Valuation
    accounts: dict[str, AccountInfo]
    envelopes: dict[str, Envelope]
    diagnostics: list[Diagnostic]
    activity: list[tuple[str, date, Decimal]]
    details: list[ActivityEvent]
    resolved: list[tuple[int, str]]
    cash_accounts: list[tuple[str, date, Decimal]]
    collect: _Collect


def _process_transactions(
    entries: list[Directive],
    accounts: dict[str, AccountInfo],
    declarations: _Declarations,
    start: date,
    valuation: _Valuation,
    diagnostics: list[Diagnostic],
    collect: _Collect,
) -> _Effects:
    """Gather envelope effects and cash changes from cash-moving transactions.

    Args:
        entries: The ledger entries.
        accounts: The account metadata.
        declarations: The declared envelopes.
        start: The start date.
        valuation: The operating currency and tolerance options.
        diagnostics: The list to append diagnostics to.
        collect: What to record alongside the balances.

    Returns:
        The gathered :class:`_Effects`.
    """
    activity: list[tuple[str, date, Decimal]] = []
    cash: list[tuple[date, Decimal]] = []
    resolved: list[tuple[int, str]] = []
    details: list[ActivityEvent] = []
    cash_accounts: list[tuple[str, date, Decimal]] = []
    scan = _Scan(
        valuation,
        accounts,
        {envelope.name: envelope for envelope in declarations.envelopes},
        diagnostics,
        activity,
        details,
        resolved,
        cash_accounts,
        collect,
    )
    operating_currency = valuation.currency
    for entry in entries:
        if not isinstance(entry, Transaction) or entry.date < start:
            continue
        cash_postings = _cash_postings(entry, accounts)
        if not cash_postings:
            continue
        raw_values = {
            id(posting): _operating_value(posting, operating_currency)
            for posting in entry.postings
        }
        if _has_foreign_currency(entry, raw_values, operating_currency, diagnostics):
            continue
        cash.append(
            (entry.date, _gather_transaction(entry, cash_postings, raw_values, scan))
        )
    return _Effects(
        activity=tuple(activity),
        cash=tuple(cash),
        resolved=tuple(resolved),
        details=tuple(details),
        cash_accounts=tuple(cash_accounts),
    )


def _gather_transaction(
    entry: Transaction,
    cash_postings: list[Posting],
    raw_values: dict[int, Decimal | None],
    scan: _Scan,
) -> Decimal:
    """Record one cash-moving transaction and return its cash change.

    A transaction is atomic, so its pool postings are netted into one event: a
    payroll's withholding and its deposit are not a dip between them.

    Args:
        entry: The transaction.
        cash_postings: Its postings to cash accounts.
        raw_values: Each posting's ``id`` mapped to its raw operating value.
        scan: The state to accumulate into.

    Returns:
        The transaction's signed cash change in the operating currency.
    """
    display = {
        key: None if value is None else scan.valuation.quantize(value)
        for key, value in raw_values.items()
    }
    cash_ids = {id(posting) for posting in cash_postings}
    cash_total = sum(
        (display[id(posting)] or Decimal(0) for posting in cash_postings), Decimal(0)
    )
    for posting in cash_postings:
        number = display[id(posting)]
        if number is not None:
            scan.cash_accounts.append((posting.account, entry.date, number))
    _absorb_rounding(
        entry,
        scan.valuation,
        raw_values,
        display,
        scan.activity,
        scan.details,
        scan.collect,
    )
    txn_meta = _meta(entry)
    payee, narration = _txn_parts(entry)
    pool_net = Decimal(0)
    for posting in entry.postings:
        number = display[id(posting)]
        if number is None or id(posting) in cash_ids:
            continue
        dest = _resolve_destination(
            posting,
            txn_meta,
            scan.accounts,
            scan.envelopes,
            entry,
            scan.diagnostics,
        )
        if scan.collect.resolved:
            scan.resolved.append((id(posting), dest))
        amount = -number
        if dest == POOL:
            pool_net += amount
            continue
        if scan.collect.activity:
            scan.details.append(
                ActivityEvent(
                    dest,
                    entry.date,
                    amount,
                    entry,
                    payee,
                    narration,
                    _posting_narration(posting),
                )
            )
        scan.activity.append((dest, entry.date, amount))
    if pool_net != 0:
        scan.activity.append((POOL, entry.date, pool_net))
        if scan.collect.activity:
            scan.details.append(
                ActivityEvent(POOL, entry.date, pool_net, entry, payee, narration)
            )
    return cash_total


def _txn_parts(entry: Transaction) -> tuple[str | None, str | None]:
    """Return a transaction's payee and narration, trimmed.

    Args:
        entry: The transaction.

    Returns:
        The payee and narration, each ``None`` when it is empty.

    Examples:
        >>> _txn_parts(
        ...     Transaction(
        ...         None, date(2024, 1, 1), "*", "Amazon", "Order",
        ...         frozenset(), frozenset(), (),
        ...     )
        ... )
        ('Amazon', 'Order')
        >>> _txn_parts(
        ...     Transaction(
        ...         None, date(2024, 1, 1), "*", None, "  ",
        ...         frozenset(), frozenset(), (),
        ...     )
        ... )
        (None, None)
    """
    payee = (entry.payee or "").strip() or None
    narration = (entry.narration or "").strip() or None
    return payee, narration


def _posting_narration(posting: Posting) -> str | None:
    """Return a posting's narration metadata, when it has one.

    This surfaces the ``narration`` metadata convention used by the
    ``autobean.narration`` plugin: a line item's own description, which can
    differ from its transaction's narration. It is read, not validated.

    Args:
        posting: The posting.

    Returns:
        The trimmed narration, or ``None`` when it is absent, empty or not a
        string.

    Examples:
        >>> _posting_narration(Posting("Expenses:E", None, None, None, None, {"narration": "Escrow"}))
        'Escrow'
        >>> _posting_narration(Posting("Expenses:E", None, None, None, None, {"narration": "  "})) is None
        True
        >>> _posting_narration(Posting("Expenses:E", None, None, None, None, None)) is None
        True
    """
    meta = posting.meta
    value = meta.get("narration") if meta else None
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _tolerance_options(options: Mapping[str, object]) -> Mapping[str, object]:
    """Return the option subset Beancount needs to infer a tolerance.

    :func:`beancount.core.interpolate.infer_tolerances` reads three options
    directly; a hand-built options map may omit them, so they are defaulted here.

    Args:
        options: The ledger options map.

    Returns:
        A mapping with the tolerance options always present.
    """
    return {
        "infer_tolerance_from_cost": options.get("infer_tolerance_from_cost", False),
        "tolerance_multiplier": options.get("tolerance_multiplier", Decimal("0.5")),
        "inferred_tolerance_default": options.get("inferred_tolerance_default", {}),
    }


def _absorb_rounding(
    entry: Transaction,
    valuation: _Valuation,
    raw_values: dict[int, Decimal | None],
    display_values: dict[int, Decimal | None],
    activity: list[tuple[str, date, Decimal]],
    details: list[ActivityEvent],
    collect: _Collect,
) -> None:
    """Fold a sub-tolerance residual into the pool so the invariant stays exact.

    Beancount accepts a small imbalance, sized by ``inferred_tolerance_default``
    and the precision of the numbers involved. The budget cannot ignore it, so a
    residual within that tolerance is treated as rounding and routed to the pool —
    the same place an ``Equity:Rounding-Errors`` posting would land. A residual
    beyond the tolerance is left alone: Beancount reports the imbalance and the
    month-end invariant (``E007``) reflects it until it is booked.

    The tolerance is judged on the raw Beancount weights, but what is folded is
    the display-precision residual: the cash and envelope effects are themselves
    rounded, so folding their leftover keeps ``pool + envelopes == cash`` exact to
    the cent even when a trade's cost-basis weight carried a sub-cent tail.

    Args:
        entry: The transaction.
        valuation: The operating currency and tolerance options.
        raw_values: Each posting's ``id`` mapped to its raw operating value.
        display_values: Each posting's ``id`` mapped to its display value.
        activity: The activity events, extended in place.
        details: The detail events, extended in place when ``collect.activity``.
        collect: What to record alongside the balances.
    """
    operating_currency = valuation.currency
    if not operating_currency:
        return
    residual = sum(
        (value for value in raw_values.values() if value is not None), Decimal(0)
    )
    rounded = sum(
        (value for value in display_values.values() if value is not None), Decimal(0)
    )
    if residual == 0 and rounded == 0:
        return
    tolerance = interpolate.infer_tolerances(
        entry.postings, _tolerance_options(valuation.options)
    ).get(operating_currency, Decimal(0))
    if abs(residual) <= tolerance and rounded != 0:
        activity.append((POOL, entry.date, rounded))
        if collect.activity:
            payee, narration = _txn_parts(entry)
            details.append(
                ActivityEvent(
                    POOL,
                    entry.date,
                    rounded,
                    entry,
                    payee,
                    narration,
                )
            )


def _cash_postings(
    entry: Transaction,
    accounts: dict[str, AccountInfo],
) -> list[Posting]:
    """Return a transaction's postings to cash accounts.

    Detection is currency-agnostic: a cash posting in a foreign currency is
    still returned so the transaction is checked and reported rather than
    silently skipped.

    Args:
        entry: The transaction.
        accounts: The account metadata.

    Returns:
        The postings to cash accounts, in ledger order. Auto-balanced postings
        with no amount are excluded.
    """
    found: list[Posting] = []
    for posting in entry.postings:
        info = accounts.get(posting.account)
        number = _amount_number(posting.units)
        if info is not None and info.on_budget and number is not None:
            found.append(posting)
    return found


def _has_foreign_currency(
    entry: Transaction,
    raw_values: dict[int, Decimal | None],
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> bool:
    """Check a transaction for an unconvertible foreign currency.

    A posting in a foreign currency is accepted when its cost or price converts
    it to the operating currency — a security bought with USD is an
    operating-currency posting at cost, not a foreign one. Any posting whose
    value in the operating currency cannot be determined is reported, including
    an operating-currency posting whose price or cost is in another currency.

    Args:
        entry: The transaction.
        raw_values: Each posting's ``id`` mapped to its raw operating value.
        operating_currency: The single operating currency.
        diagnostics: The list to append diagnostics to.

    Returns:
        ``True`` when the transaction uses an unconvertible foreign currency.
    """
    if not operating_currency:
        return False
    for posting in entry.postings:
        units = posting.units
        if units is None or units.number is None:
            continue
        if raw_values[id(posting)] is not None:
            continue
        weight = convert.get_weight(posting)
        diagnostics.append(
            _diag(
                "E006",
                entry=entry,
                currency=weight.currency,
                date=entry.date.isoformat(),
                operating_currency=operating_currency,
            )
        )
        return True
    return False


def _resolve_destination(
    posting: Posting,
    txn_meta: dict[str, object],
    accounts: dict[str, AccountInfo],
    envelopes: dict[str, Envelope],
    entry: Transaction,
    diagnostics: list[Diagnostic],
) -> str:
    """Resolve a posting to a live envelope name or the pool.

    Effects that name an unknown envelope, or one used before it was opened or
    after it was closed, are redirected to the pool and reported.

    Args:
        posting: The posting.
        txn_meta: The transaction's metadata.
        accounts: The account metadata.
        envelopes: The declared envelopes, keyed by name.
        entry: The source transaction.
        diagnostics: The list to append diagnostics to.

    Returns:
        A live envelope name or :data:`POOL`.
    """
    info = accounts.get(posting.account)
    name = _resolve_envelope(
        posting.meta or {}, txn_meta, posting.account, info, entry, diagnostics
    )
    if name == POOL:
        return POOL
    envelope = envelopes.get(name)
    if envelope is None:
        diagnostics.append(_diag("E001", entry=entry, name=name))
        return POOL
    if entry.date < envelope.opened:
        diagnostics.append(_diag("E003", entry=entry, name=name))
        return POOL
    if envelope.closed is not None and entry.date > envelope.closed:
        diagnostics.append(_diag("E003", entry=entry, name=name))
        return POOL
    return name


# --- Aggregation ---------------------------------------------------------------


def _by_month(events: list[tuple[date, Decimal]]) -> dict[date, Decimal]:
    """Sum ``(date, amount)`` events by month.

    Args:
        events: The dated events.

    Returns:
        A mapping from month to the summed amount.
    """
    totals: dict[date, Decimal] = defaultdict(Decimal)
    for when, amount in events:
        totals[month_of(when)] += amount
    return totals


def _rows(
    months: list[date],
    allocated: dict[date, Decimal],
    activity: dict[date, Decimal],
    opening: Decimal = Decimal(0),
) -> tuple[MonthRow, ...]:
    """Build monthly rows with carryover.

    Args:
        months: The months in range.
        allocated: Allocated amounts by month.
        activity: Activity amounts by month.
        opening: The balance carried into the first month.

    Returns:
        One :class:`MonthRow` per month.
    """
    rows: list[MonthRow] = []
    carried = opening
    for month in months:
        row = MonthRow(
            month=month,
            opening=carried,
            allocated=allocated.get(month, Decimal(0)),
            activity=activity.get(month, Decimal(0)),
        )
        rows.append(row)
        carried = row.closing
    return tuple(rows)


# --- Entry point ---------------------------------------------------------------


#: The module name the ledger's ``plugin`` directive names.
_PLUGIN_MODULE = "beancount_envelope_budget.plugin"


@dataclass(frozen=True, slots=True)
class PluginConfig:
    """The plugin's options, parsed from its config string.

    A ledger configures the plugin with a comma-separated list, e.g.
    ``plugin "beancount_envelope_budget.plugin" "resolved, require-plans=false"``.

    Attributes:
        resolved: Whether to annotate postings with the ``envelope-resolved``
            metadata (the ``resolved`` option).
        require_plans: Whether to warn (:data:`W004`) about an open envelope
            with no active plan (the ``require-plans`` option, default ``True``).
    """

    resolved: bool = False
    require_plans: bool = True


def parse_plugin_config(config: str | None) -> PluginConfig:
    """Parse the plugin's config string into its options.

    Options are comma-separated and case-insensitive. A bare ``resolved``
    enables the annotation; ``require-plans=true`` or ``require-plans=false``
    sets the warning. Unknown options and malformed values are ignored, so a
    typo cannot silently disable a check that is on by default.

    Args:
        config: The config string, such as ``"resolved, require-plans=false"``,
            or ``None``.

    Returns:
        The parsed :class:`PluginConfig`.

    Examples:
        >>> parse_plugin_config("resolved, require-plans=false")
        PluginConfig(resolved=True, require_plans=False)
        >>> parse_plugin_config(None)
        PluginConfig(resolved=False, require_plans=True)
        >>> parse_plugin_config("resolved, require-plans=maybe")
        PluginConfig(resolved=True, require_plans=True)
    """
    resolved = False
    require_plans = True
    if isinstance(config, str):
        for token in config.split(","):
            option = token.strip().lower()
            if option == "resolved":
                resolved = True
            elif option.startswith("require-plans"):
                _, _, value = option.partition("=")
                if value.strip() in {"true", "false"}:
                    require_plans = value.strip() == "true"
    return PluginConfig(resolved=resolved, require_plans=require_plans)


def _plugin_config(options: Mapping[str, object]) -> PluginConfig:
    """Read the plugin's own config out of a Beancount options map.

    Beancount records every ``plugin`` directive in ``options["plugin"]`` as
    ``(module, config)`` pairs, so the ledger's plugin line is the single source
    of truth for the plugin's options. The CLI and the Fava report read it here
    rather than being handed the config separately.

    Args:
        options: The Beancount options map.

    Returns:
        The parsed config, or the defaults when the ledger does not name the
        plugin.
    """
    plugins = options.get("plugin")
    if isinstance(plugins, list | tuple):
        for entry in plugins:
            if not isinstance(entry, tuple) or len(entry) != _PLUGIN_ENTRY_ARGS:
                continue
            module, config = entry
            if module == _PLUGIN_MODULE:
                return parse_plugin_config(config if isinstance(config, str) else None)
    return PluginConfig()


def compute(
    entries: Sequence[Directive],
    options: Mapping[str, object],
    *,
    collect_resolved: bool = False,
    collect_activity: bool = False,
    today: date | None = None,
    require_plans: bool | None = None,
) -> BudgetResult:
    """Compute envelope balances, the pool and the cash balance.

    Args:
        entries: The ledger entries.
        options: The Beancount options map, used for ``operating_currency`` and
            the plugin's own config.
        collect_resolved: Whether to record each non-cash posting's resolved
            envelope in :attr:`BudgetResult.resolved`.
        collect_activity: Whether to record per-posting activity detail in
            :attr:`BudgetResult.activity`.
        today: The date to judge plans against, so an envelope whose only plan
            starts in the future is reported as unplanned. ``None`` judges at
            the ledger's last month, which keeps direct calls deterministic.
        require_plans: Whether to emit :data:`W004` for an open envelope with no
            active plan. ``None`` reads the ``require-plans`` option from
            ``options`` (default ``True``).

    Returns:
        The :class:`BudgetResult`, including every diagnostic. The activity and
        allocation events carry their source directive rather than its hash; a
        view derives the hash for the lines it shows (see
        :func:`entry_hash`).

    Examples:
        >>> [d.code for d in compute([], {}).diagnostics]
        ['E009', 'W003']
    """
    diagnostics: list[Diagnostic] = []
    entries = list(entries)
    if require_plans is None:
        require_plans = _plugin_config(options).require_plans
    operating_currency = _operating_currency(options, diagnostics)
    accounts = _scan_accounts(entries, diagnostics)
    start = _start_date(entries, diagnostics)
    write_target = _write_target(entries, start, options, diagnostics)
    if start is None:
        return BudgetResult(
            start=None,
            operating_currency=operating_currency,
            months=(),
            envelopes=(),
            pool=(),
            cash=(),
            diagnostics=tuple(_sorted(diagnostics)),
        )

    reference = today if today is not None else month_end(max(e.date for e in entries))
    raw = _custom_directives(entries, diagnostics)
    declarations = _process_declarations(
        raw,
        start,
        operating_currency,
        diagnostics,
        reference=reference,
        require_plans=require_plans,
    )
    valuation = _Valuation(operating_currency, options)
    effects = _process_transactions(
        entries,
        accounts,
        declarations,
        start,
        valuation,
        diagnostics,
        _Collect(collect_resolved, collect_activity),
    )
    pre_start_accounts = _pre_start_cash(entries, accounts, start, valuation)
    pre_start_cash = sum(pre_start_accounts.values(), Decimal(0))
    return _build_result(
        start=start,
        operating_currency=operating_currency,
        declarations=declarations,
        effects=effects,
        pre_start_cash=pre_start_cash,
        pre_start_accounts=pre_start_accounts,
        diagnostics=diagnostics,
        write_target=write_target,
    )


def _pre_start_cash(
    entries: list[Directive],
    accounts: dict[str, AccountInfo],
    start: date,
    valuation: _Valuation,
) -> dict[str, Decimal]:
    """Sum the cash balance on the day before the start date, by account.

    Args:
        entries: The ledger entries.
        accounts: The account metadata.
        start: The start date.
        valuation: The operating currency and display context.

    Returns:
        The cash held before the start date, at display precision, keyed by the
        account that holds it.
    """
    balances: dict[str, Decimal] = defaultdict(Decimal)
    for entry in entries:
        if not isinstance(entry, Transaction) or entry.date >= start:
            continue
        for posting in entry.postings:
            info = accounts.get(posting.account)
            if info is None or not info.on_budget:
                continue
            value = valuation.value(posting)
            if value is None:
                continue
            balances[posting.account] += value
    return balances


def _build_result(
    *,
    start: date,
    operating_currency: str,
    declarations: _Declarations,
    effects: _Effects,
    pre_start_cash: Decimal,
    pre_start_accounts: dict[str, Decimal],
    diagnostics: list[Diagnostic],
    write_target: str | None,
) -> BudgetResult:
    """Assemble the result from the gathered events.

    Args:
        start: The start date.
        operating_currency: The single operating currency.
        declarations: The declared envelopes and allocation events.
        effects: The activity, cash, resolution and detail events.
        pre_start_cash: The cash held before the start date.
        pre_start_accounts: The pre-start cash, keyed by account.
        diagnostics: The list to append diagnostics to.
        write_target: The write target declared on the start directive, if any.

    Returns:
        The assembled :class:`BudgetResult`.
    """
    activity = effects.activity
    cash = effects.cash
    allocation_events: list[tuple[date, Decimal]] = [
        (event.date, event.amount) for event in declarations.allocate
    ]
    pool_alloc: list[tuple[date, Decimal]] = list(allocation_events)
    env_alloc: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
    for event in declarations.allocate:
        env_alloc[event.envelope].append((event.date, event.amount))

    env_activity: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
    pool_activity: list[tuple[date, Decimal]] = []
    for dest, when, amount in activity:
        if dest == POOL:
            pool_activity.append((when, amount))
        else:
            env_activity[dest].append((when, amount))

    months = _month_range(start, declarations, activity, cash)
    pool_rows = _rows(
        months,
        allocated={m: -v for m, v in _by_month(pool_alloc).items()},
        activity=_by_month(pool_activity),
        opening=pre_start_cash,
    )
    envelope_reports = tuple(
        EnvelopeReport(
            envelope=envelope,
            rows=_rows(
                months,
                allocated=_by_month(env_alloc.get(envelope.name, [])),
                activity=_by_month(env_activity.get(envelope.name, [])),
            ),
        )
        for envelope in declarations.envelopes
    )

    cash_rows = _cash_rows(months, cash, effects.cash_accounts, pre_start_accounts)
    _check_invariant(
        pool_rows, envelope_reports, cash_rows, operating_currency, diagnostics
    )
    _check_envelope_closes(
        declarations, env_activity, env_alloc, operating_currency, diagnostics
    )
    _check_pool_floor(pool_rows, operating_currency, diagnostics)
    return BudgetResult(
        start=start,
        operating_currency=operating_currency,
        months=tuple(months),
        envelopes=envelope_reports,
        pool=pool_rows,
        cash=cash_rows,
        diagnostics=tuple(_sorted(diagnostics)),
        resolved=effects.resolved,
        activity=effects.details,
        allocations=declarations.allocate,
        pre_start_cash=pre_start_cash,
        write_target=write_target,
    )


def _month_range(
    start: date,
    declarations: _Declarations,
    activity: tuple[tuple[str, date, Decimal], ...],
    cash: tuple[tuple[date, Decimal], ...],
) -> list[date]:
    """Determine the span of months to report.

    Args:
        start: The start date.
        declarations: The declared envelopes and allocation events.
        activity: The validated activity events.
        cash: The cash changes.

    Returns:
        The months in range, ascending.
    """
    dates = [start]
    dates.extend(when for _dest, when, _amount in activity)
    dates.extend(event.date for event in declarations.allocate)
    dates.extend(when for when, _amount in cash)
    dates.extend(
        envelope.closed for envelope in declarations.envelopes if envelope.closed
    )
    return iter_months(start, max(dates))


def _cash_rows(
    months: list[date],
    cash: tuple[tuple[date, Decimal], ...],
    cash_accounts: tuple[tuple[str, date, Decimal], ...],
    pre_start_accounts: dict[str, Decimal],
) -> tuple[CashRow, ...]:
    """Build the month-end cash balance rows, broken down by account.

    Each row carries the total balance, which the invariant checks, and the
    accounts contributing to it, so the report can show where the cash sits.
    The accounts are the cash-leg accounts the total is summed from, so their
    balances always add up to the row's ``balance``.

    Args:
        months: The months in range.
        cash: The ``(date, amount)`` cash changes.
        cash_accounts: The ``(account, date, amount)`` cash-leg movements.
        pre_start_accounts: The pre-start cash, keyed by account.

    Returns:
        One :class:`CashRow` per month.
    """
    by_month = _by_month(list(cash))
    changes: dict[str, dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for account, when, amount in cash_accounts:
        changes[account][month_of(when)] += amount
    balances = defaultdict(Decimal, pre_start_accounts)
    rows: list[CashRow] = []
    total = sum(pre_start_accounts.values(), Decimal(0))
    for month in months:
        total += by_month.get(month, Decimal(0))
        for account, by_date in changes.items():
            balances[account] += by_date.get(month, Decimal(0))
        accounts = tuple(
            (account, balance)
            for account, balance in sorted(balances.items())
            if balance != 0
        )
        rows.append(CashRow(month=month, balance=total, accounts=accounts))
    return tuple(rows)


def _check_invariant(
    pool_rows: tuple[MonthRow, ...],
    envelopes: tuple[EnvelopeReport, ...],
    cash_rows: tuple[CashRow, ...],
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Check that the pool plus envelopes equals cash at each month end.

    Args:
        pool_rows: The pool's monthly rows.
        envelopes: The envelope reports.
        cash_rows: The month-end cash balances.
        operating_currency: The currency, for the message.
        diagnostics: The list to append diagnostics to.
    """
    for pool_row, cash_row in zip(pool_rows, cash_rows, strict=True):
        actual = pool_row.closing + sum(
            (report.closing_at(pool_row.month) for report in envelopes), Decimal(0)
        )
        if actual != cash_row.balance:
            diagnostics.append(
                _diag(
                    "E007",
                    month=pool_row.month.strftime("%Y-%m"),
                    actual=format_amount(actual, operating_currency),
                    expected=format_amount(cash_row.balance, operating_currency),
                    difference=format_amount(
                        actual - cash_row.balance, operating_currency
                    ),
                )
            )


def _check_envelope_closes(
    declarations: _Declarations,
    env_activity: dict[str, list[tuple[date, Decimal]]],
    env_alloc: dict[str, list[tuple[date, Decimal]]],
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Check that every closed envelope holds a zero balance.

    Args:
        declarations: The declared envelopes.
        env_activity: Activity events by envelope.
        env_alloc: Allocation events by envelope.
        operating_currency: The currency, for the message.
        diagnostics: The list to append diagnostics to.
    """
    for envelope in declarations.envelopes:
        if envelope.closed is None:
            continue
        balance = sum(
            (
                amount
                for when, amount in (
                    env_activity.get(envelope.name, [])
                    + env_alloc.get(envelope.name, [])
                )
                if when <= envelope.closed
            ),
            Decimal(0),
        )
        if balance != 0:
            diagnostics.append(
                _diag(
                    "E005",
                    name=envelope.name,
                    balance=format_amount(balance, operating_currency),
                )
            )


def _check_pool_floor(
    pool_rows: Sequence[MonthRow],
    operating_currency: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Warn when the pool closes a month negative, naming its lowest month.

    Only month ends are judged. The budget carries balances from month to
    month, so a dip *within* a month that recovers by its end has no bearing on
    any later month and is not a shortfall — the money arrived after it was
    assigned, which is timing, not an error. This keeps the warning on the same
    month-end cadence as the invariant (:data:`E007`) and independent of the
    ledger's intra-month timing. A true over-allocation still shows: the month
    closes negative. The pool's per-transaction dips remain visible through
    ``beancount-envelope-budget pool`` and the report's pool ledger.

    Args:
        pool_rows: The pool's monthly rows.
        operating_currency: The currency, for the message.
        diagnostics: The list to append diagnostics to.
    """
    losing = [row for row in pool_rows if row.closing < 0]
    if not losing:
        return
    low = min(losing, key=lambda row: (row.closing, row.month))
    diagnostics.append(
        _diag(
            "W001",
            month=f"{low.month:%Y-%m}",
            balance=format_amount(low.closing, operating_currency),
            opening=format_amount(low.opening, operating_currency),
        )
    )


def _sorted(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    """Sort diagnostics deterministically.

    Args:
        diagnostics: The diagnostics to sort.

    Returns:
        The diagnostics, errors before warnings, then by code and location.
    """
    return sorted(
        diagnostics,
        key=lambda diagnostic: (
            diagnostic.severity != Severity.ERROR,
            diagnostic.code,
            diagnostic.source.filename if diagnostic.source else "",
            diagnostic.source.lineno if diagnostic.source else 0,
        ),
    )
