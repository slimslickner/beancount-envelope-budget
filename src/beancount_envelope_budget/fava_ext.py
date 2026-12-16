"""The Fava report for envelope balances, read-only by default.

Load with::

    2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext"

Set the default number of months shown (1 to
:data:`~beancount_envelope_budget.report.MAX_MONTHS`) with an optional config::

    2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext" "{'months': 2}"

The ``months`` query parameter overrides it.

The window's opening balance column is hidden by default. Set ``show-opening``
to ``True`` to add it back::

    2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext" "{'show-opening': True}"

Set ``color-closing-balance`` to ``False`` to drop the colour coding from the
closing balances (the ring's shape still tells the plan status)::

    2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext" "{'color-closing-balance': False}"

The report is **read-only unless a write goal is configured**. The target may be declared once in the ledger, as ``write`` metadata on the ``start`` directive::

    2024-01-01 custom "envelope" "start"
      write: "beans/Envelope.bean"

or in the extension config, which wins when both are present::

    2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext" "{'write': 'beans/Envelope.bean'}"

Either way the file is a Beancount file relative to the ledger's directory, and the CLI's bare ``--write`` defaults to the same ledger target. A path that escapes the ledger directory or is not a Beancount source file is
refused. Writes go through Fava's own file API (its lock, watcher and printer),
so Fava's editor and this report stay consistent; the directives themselves come
from :mod:`beancount_envelope_budget.actions`, the same module the CLI uses. With
writing on, the report can also consolidate an envelope-month's allocations into
one, through the CLI's own planner
(:mod:`beancount_envelope_budget.consolidate`).

The extension recomputes the budget in :meth:`Envelopes.after_load_file` and
renders a Jinja template. It is the only module that imports Fava. The view it
renders is built by :func:`beancount_envelope_budget.report.build_view`, the
same function the CLI uses, so the two cannot disagree. The Monthly Reports tab
spans the budget's whole history, narrowed to Fava's window date filter when one
is set.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, cast

from beancount.core.data import Custom
from beancount.parser import parser
from fava.core import file as fava_file
from fava.ext import ExtensionConfigError, FavaExtensionBase, extension_endpoint
from flask import g, has_app_context, jsonify, make_response, redirect, request

from beancount_envelope_budget import actions, consolidate, plugin, writer
from beancount_envelope_budget.core import (
    BudgetResult,
    EnvelopeReport,
    Plan,
    compute,
    iter_months,
)
from beancount_envelope_budget.report import (
    BUDGET_OVER_SAVING_FACTOR,
    MAX_MONTHS,
    ActivityLine,
    BudgetEditor,
    BudgetView,
    CashFlow,
    Cell,
    MonthStatus,
    Overview,
    PlanLine,
    PoolEntry,
    Reports,
    ViewIndex,
    active_plan,
    build_budget,
    build_envelope_history,
    build_overview,
    build_reports,
    build_view,
    envelope_groups,
    funding_derivation_lines,
    funding_top_up_line,
    funding_verdict,
    month_cleanup,
    month_funding,
    overspend_cover,
    plan_line_text,
    plan_top_up,
    pool_entry_text,
    prepare_view,
    today_month,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from beancount.core.data import Directive
    from fava.beans.abc import Directive as FavaDirective
    from fava.core import FavaLedger
    from flask import Response

    from beancount_envelope_budget.report import EnvelopeHistory

__all__ = ["Envelopes", "MonthLink"]

_DEFAULT_MONTHS = 3
_MONTH_PATTERN = re.compile(r"^\d{4}-\d{2}$")

#: How many projected months to render past the window, so the strip always has
#: enough months after the visible window to centre it. A screen's worth on each
#: side is what it takes; this is the right-hand half.
_STRIP_TAIL = 24

#: The size of an overview row's sparkline, in its own viewBox units; the CSS
#: scales it to the cell, so these only set the drawing's proportions.
_SPARK_WIDTH = 120
_SPARK_HEIGHT = 20


@dataclass(frozen=True, slots=True)
class MonthLink:
    """One month in the report's selectable month strip.

    A display-only record: the strip lists the budget's whole history so a user
    can jump several months at once, so this is built in the Fava layer from
    :attr:`~beancount_envelope_budget.core.BudgetResult.months` rather than added
    to the pure view model.

    Attributes:
        month: The first day of the month.
        label: The three-letter month abbreviation, such as ``Jan``.
        query: The report query string that makes this month the window's first
            month, preserving the current month count.
        current: Whether this is the current month.
        visible: Whether this month is in the currently visible window.
    """

    month: date
    label: str
    query: str
    current: bool
    visible: bool


class Envelopes(FavaExtensionBase):
    """A report of envelope balances that can edit the budget when configured."""

    report_title = "Envelopes"

    has_js_module = True

    def __init__(self, ledger: FavaLedger, config: str | None = None) -> None:
        """Initialise the extension.

        Args:
            ledger: The Fava ledger.
            config: The optional extension config. A mapping may set a ``months``
                key (1 to :data:`~beancount_envelope_budget.report.MAX_MONTHS`,
                the default number of months shown), a ``write`` key (the
                Beancount file to append directives to, relative to the ledger
                directory; it wins over the ledger's own ``write`` metadata), a
                ``show-opening`` key (a boolean; the window's opening balance
                column is hidden unless it is ``True``), and a
                ``color-closing-balance`` key (a boolean; the closing balances
                are colour-coded unless it is ``False``). A whole number sets the
                month count. The ``months`` query parameter overrides the month
                count. Writing stays off unless the config or the ledger's
                ``start`` directive declares a target.

        Raises:
            ExtensionConfigError: If the config is not valid, or the write goal
                escapes the ledger directory or is not a Beancount source file.
        """
        super().__init__(ledger, config)
        self.result: BudgetResult | None = None
        self._index: ViewIndex | None = None
        try:
            self.default_months = _default_months(self.config)
            self._config_target = self._resolve_write(_write_setting(self.config))
            self._show_opening = _show_opening_setting(self.config)
            self._color_closing_balance = _color_setting(self.config)
        except (TypeError, ValueError) as error:
            raise ExtensionConfigError(SyntaxError(str(error)), config or "") from error

    def _resolve_write(self, value: str | None) -> Path | None:
        """Resolve the configured write goal, refusing an unsafe path.

        Args:
            value: The configured ``write`` path, or ``None``.

        Returns:
            The absolute goal path, or ``None`` when writing is not configured.
        """
        if value is None:
            return None
        return writer.resolve_target(Path(value), self._ledger_dir())

    def _ledger_dir(self) -> Path:
        """Return the directory of the ledger being edited.

        Returns:
            The ledger's directory.
        """
        return Path(self.ledger.beancount_file_path).parent

    @property
    def write_target(self) -> Path | None:
        """The file the report appends generated directives to.

        The extension config's ``write`` key wins when it is set; otherwise the
        target the ledger declares as ``write`` metadata on its ``start``
        directive is used, so the report and the CLI share one source. A ledger
        target that escapes the ledger directory leaves the report read-only;
        the plugin reports it as an ordinary ledger error.

        Returns:
            The absolute goal path, or ``None`` when writing is not configured.
        """
        if self._config_target is not None:
            return self._config_target
        target = self._result().write_target
        if target is None:
            return None
        try:
            return writer.resolve_target(Path(target), self._ledger_dir())
        except ValueError:
            return None

    @property
    def writable(self) -> bool:
        """Whether a write goal is configured, so the report can edit.

        Returns:
            True when the report may append directives.
        """
        return self.write_target is not None

    @property
    def show_opening(self) -> bool:
        """Whether the window's opening balance column is shown.

        The report hides the opening column by default; ``show-opening`` adds it
        back, mirroring the CLI's ``--show-opening``.

        Returns:
            True only when ``show-opening`` is configured ``True``.
        """
        return self._show_opening

    @property
    def color_closing_balance(self) -> bool:
        """Whether the closing balances are colour-coded.

        The ring beside a planned balance still shows the plan status by shape
        (solid, dashed or dotted) when this is off; only the red/green/amber is
        dropped.

        Returns:
            True unless ``color-closing-balance`` is configured ``False``.
        """
        return self._color_closing_balance

    def _result(self) -> BudgetResult:
        """Return the computed budget, computing it once on first use.

        Returns:
            The :class:`BudgetResult`.
        """
        if self.result is None:
            self.result = _compute(self.ledger, self._entries())
            self._index = prepare_view(self.result)
        return self.result

    def prefill(self, envelope: str, month: date) -> str:
        """Suggest an allocation for an envelope-month, as ``fund`` would.

        The suggestion leads with the envelope's plan top-up; when there is
        nothing left to fund, it falls back to covering the month's overspend,
        and to zero when the month is neither under plan nor overspent. It is
        used to prefill the "add allocation" form and modal.

        Args:
            envelope: The envelope name.
            month: The month to fill.

        Returns:
            The suggested amount, formatted.
        """
        report = self._result().envelope(envelope)
        if report is None:
            return "0.00"
        on = _fill_day(month)
        top_up = plan_top_up(report, on)
        if top_up > 0:
            return f"{top_up:.2f}"
        return f"{overspend_cover(report, on):.2f}"

    def cover_prefill(self, envelope: str, month: date) -> str:
        """Suggest the amount that covers an envelope-month's overspending.

        Offered beside the prefill as a labelled quick-fill, so a partly funded
        envelope can be topped up to plan or brought back to zero directly.

        Args:
            envelope: The envelope name.
            month: The month to fill.

        Returns:
            The overspend cover, formatted; ``0.00`` when the month is not
            overspent.
        """
        report = self._result().envelope(envelope)
        if report is None:
            return "0.00"
        return f"{overspend_cover(report, _fill_day(month)):.2f}"

    def plan_text(self, line: PlanLine) -> str:
        """Describe one plan directive for the plan popover.

        Args:
            line: The plan line.

        Returns:
            A short description, such as ``goal 15000.00 USD · by 2028-06-01``.
        """
        return plan_line_text(line)

    def history_names(self) -> tuple[str, ...]:
        """Return the names of every declared envelope, for the selector.

        Returns:
            The envelope names, in declaration order.
        """
        return tuple(report.name for report in self._result().envelopes)

    def history_groups(self) -> tuple[tuple[str | None, tuple[str, ...]], ...]:
        """Return the envelope names grouped by parent, for the selector.

        Mirrors the grid's grouping: parent headings in alphabetical order with
        the parentless envelopes last, and the envelopes alphabetical within.

        Returns:
            ``(parent, names)`` pairs; ``parent`` is ``None`` for the trailing
            group of envelopes with no parent.
        """
        return envelope_groups(self._result())

    def history(self, envelope: str | None = None) -> EnvelopeHistory:
        """Build one envelope's whole history, for the drill-down tab.

        Args:
            envelope: The envelope to show, or ``None`` for the first declared
                envelope.

        Returns:
            The :class:`~beancount_envelope_budget.report.EnvelopeHistory`. An
            unknown name yields a history with ``found = False``.
        """
        result = self._result()
        names = [report.name for report in result.envelopes]
        name = envelope or (names[0] if names else "")
        return build_envelope_history(result, name)

    def perform(self, params: Mapping[str, str]) -> list[Custom]:
        """Apply a submitted edit form, appending its directive(s).

        With a ``source`` field — what the JavaScript modal posts — the
        Beancount text is parsed and every ``custom "envelope"`` directive it
        holds is appended. Otherwise the individual form fields are turned into
        one directive, the no-JS fallback. A ``consolidate`` action merges
        directives in place, and a ``clear`` action deletes them, so neither
        appends anything.

        Args:
            params: The submitted fields. ``source`` holds Beancount text; any
                other shape is the ``action``/arguments of the plain forms.

        Returns:
            The directives that were appended, empty for a consolidation or a
            clear.

        Raises:
            RuntimeError: If writing is not configured.
            ValueError: If the source does not parse or the form is malformed.
        """
        if self.write_target is None:
            message = "writing is not configured"
            raise RuntimeError(message)
        action = params.get("action")
        if action == "consolidate":
            self._consolidate(params)
            return []
        if action == "clear":
            self._clear(params)
            return []
        entries = self._entries_for(params)
        for entry in entries:
            _insert(self.ledger, self.write_target, entry)
        return entries

    def _consolidate(self, params: Mapping[str, str]) -> None:
        """Merge matching envelope-months' ``allocate`` directives in place.

        The plan is shared with the CLI's ``consolidate`` command, so the two
        agree. The edits are applied through Fava's own file API (its lock,
        watcher and editor), reusing the same in-memory splice the CLI uses, so
        the report and the CLI never disagree on the resulting text.

        Args:
            params: The submitted fields; an optional ``envelope`` regex and an
                optional ``month``.

        Raises:
            ValueError: If the envelope pattern is not a valid regular
                expression.
        """
        envelope = (params.get("envelope") or "").strip()
        try:
            pattern = re.compile(envelope) if envelope else None
        except re.error as error:
            message = f"invalid envelope pattern: {error}"
            raise ValueError(message) from error
        month = _parse_month(params.get("month"))
        result = self._result()
        plan = consolidate.plan_consolidation(
            self._entries(),
            currency=result.operating_currency,
            today=date.today(),  # noqa: DTZ011 - local today is intended
            envelope=pattern,
            month=month,
        )
        edits_by_file: dict[str, list[tuple[int, Custom | None]]] = {}
        for edit in plan.edits:
            edits_by_file.setdefault(edit.filename, []).append(
                (edit.lineno, edit.entry)
            )
        for filename in sorted(edits_by_file):
            _rewrite_source(self.ledger, Path(filename), edits_by_file[filename])

    def _clear(self, params: Mapping[str, str]) -> None:
        """Delete a month's or envelope's ``allocate`` directives in place.

        The plan is shared with the CLI's ``clear`` command, so the two agree.
        The edits are applied through Fava's own file API (its lock, watcher and
        editor), reusing the same in-memory splice the CLI uses, so the report
        and the CLI never disagree on the resulting text.

        Args:
            params: The submitted fields; an optional ``envelope`` regex and an
                optional ``month``. At least one is required.

        Raises:
            ValueError: If neither a month nor an envelope is given, or the
                envelope pattern is not a valid regular expression.
        """
        envelope = (params.get("envelope") or "").strip()
        try:
            pattern = re.compile(envelope) if envelope else None
        except re.error as error:
            message = f"invalid envelope pattern: {error}"
            raise ValueError(message) from error
        month = _parse_month(params.get("month"))
        if pattern is None and month is None:
            message = "a month or an envelope is required"
            raise ValueError(message)
        plan = consolidate.plan_clear(
            self._entries(),
            envelope=pattern,
            month=month,
        )
        edits_by_file: dict[str, list[tuple[int, Custom | None]]] = {}
        for edit in plan.edits:
            edits_by_file.setdefault(edit.filename, []).append(
                (edit.lineno, edit.entry)
            )
        for filename in sorted(edits_by_file):
            _rewrite_source(self.ledger, Path(filename), edits_by_file[filename])

    def _entries_for(self, params: Mapping[str, str]) -> list[Custom]:
        """Turn submitted fields into the directives they describe.

        A ``source`` field — what the JavaScript modal posts — is parsed; any
        other shape is the individual form fields, the no-JS fallback. A
        month-level action expands to one allocation per envelope.

        Args:
            params: The submitted fields.

        Returns:
            The directives.

        Raises:
            ValueError: If the source does not parse or the fields are malformed.
        """
        source = params.get("source")
        if source is not None and source.strip():
            return _parse_source(source)
        return _action_entries(params, self._result())

    def fill_date(self, month: date) -> str:
        """Return the date a new directive in a month is dated, as text.

        The form's date inputs and the rendered source both use this, so the
        modal opens on the date the form shows.

        Args:
            month: Any date within the month.

        Returns:
            The ISO date: the last day of the month, or today when earlier.
        """
        return _fill_day(month).isoformat()

    def plan_fields(self, envelope: str, month: date) -> dict[str, str]:
        """Return the plan in force as form field values, for the plan form.

        Args:
            envelope: The envelope name.
            month: The month the plan is being set in.

        Returns:
            ``monthly``, ``up_to``, ``priority``, ``goal`` and ``by`` as
            strings, each empty when the plan does not set it.
        """
        report = self._result().envelope(envelope)
        plan = report.envelope.effective(_fill_day(month)) if report else Plan()
        return {
            "monthly": "" if plan.monthly is None else str(plan.monthly),
            "up_to": "" if plan.up_to is None else f"{plan.up_to}",
            "priority": "" if plan.priority is None else str(plan.priority),
            "goal": "" if plan.goal is None else f"{plan.goal}",
            "by": "" if plan.by is None else plan.by.isoformat(),
        }

    def render_source(self, params: Mapping[str, str]) -> str:
        """Render the directive a create form's current fields describe.

        Used to seed the JavaScript modal, so what it opens with matches what
        the form shows.

        Args:
            params: The submitted form fields.

        Returns:
            The Beancount text.

        Raises:
            ValueError: If the fields do not describe a valid directive.
        """
        return "\n".join(actions.render(entry) for entry in self._entries_for(params))

    @extension_endpoint("source", ["POST"])
    def source(self) -> Response:
        """Render the directive a create form describes, without writing it.

        Returns:
            ``{"source": ...}``, or ``{"error": ...}`` when the fields are bad.
        """
        params = request.form.to_dict()
        try:
            text = self.render_source(params)
        except (ValueError, KeyError) as error:
            return make_response(jsonify({"error": str(error)}), 400)
        return make_response(jsonify({"source": text}))

    @extension_endpoint("commit", ["POST"])
    def commit(self) -> Response:
        """Append the directive a submitted form describes, then return.

        The JavaScript modal posts ``format=json`` and gets JSON back; the
        plain form gets a redirect to the report.

        Returns:
            JSON, or a redirect back to the report.
        """
        params = request.form.to_dict()
        as_json = params.get("format") == "json"
        try:
            self.perform(params)
        except (ValueError, RuntimeError) as error:
            if as_json:
                return make_response(jsonify({"error": str(error)}), 400)
            raise
        if as_json:
            return make_response(jsonify({"status": "ok"}))
        report = request.path.rpartition("/")[0] + "/"
        return cast("Response", redirect(request.referrer or report))

    def after_load_file(self) -> None:
        """Recompute the budget once the ledger has been loaded."""
        self.result = _compute(self.ledger, self._entries())
        self._index = prepare_view(self.result)

    def _entries(self) -> list[Directive]:
        """Return the ledger's entries as Beancount directives.

        Fava's type stubs describe its own bean model, but at runtime the
        entries are Beancount's own directive types.

        Returns:
            The entries.
        """
        return cast("list[Directive]", list(self.ledger.all_entries))

    def report(self, month: str | None = None, months: str | None = None) -> BudgetView:
        """Build the report view from query parameters.

        Args:
            month: The first month to show, as ``YYYY-MM``, or ``None`` for the
                current month.
            months: The number of months to show (1-3), or ``None`` for the
                default.

        Returns:
            The :class:`BudgetView`.
        """
        return build_view(
            self._result(),
            _parse_month(month) or self.today_month(),
            _parse_count(months, self.default_months),
            index=self._index,
        )

    def reports(self) -> Reports:
        """Build the table-only reports view, for the Monthly Reports tab.

        Delegates to :func:`beancount_envelope_budget.report.build_reports`, the
        single implementation, so the reports tab's numbers come from the same
        pure core as the rest of the report. The window's date filter is
        resolved here, in the Fava layer, and passed in as month bounds, so
        ``report.py`` stays pure.

        Returns:
            The :class:`Reports`, narrowed to the window's date filter when one
            is set.
        """
        bounds = self._filter_range()
        start, end = bounds if bounds is not None else (None, None)
        return build_reports(self._result(), start=start, end=end, index=self._index)

    def overview(self) -> Overview:
        """Build the long-horizon overview, for the Overview tab.

        Delegates to :func:`beancount_envelope_budget.report.build_overview`, the
        single pure implementation, so the tab's spending shares, cash-flow panel
        and on-budget accounts all come from the one builder the CLI can reuse
        too. The tab spans the budget's whole history; a date filter is out of
        scope for now.

        Returns:
            The :class:`Overview`.
        """
        return build_overview(self._result(), index=self._index)

    def sparkline(self, values: tuple[Decimal, ...]) -> str:
        """Render a row's recent net spend as an inline SVG bar sparkline.

        A plain, server-side graphic so the tab needs no JavaScript and no
        charting dependency. Values are signed — spending draws up from the
        baseline, a refund down — and scale to the row's own peak so the shape
        reads on its own. When nothing is negative the bars use the full height
        from the bottom, as a spending-only series should; a series with a refund
        splits around a mid-baseline. The markup is inert (``aria-hidden``); the
        tab shows the underlying figures in the month columns beside it.

        Args:
            values: The monthly net spend to plot, oldest first.

        Returns:
            The ``<svg>`` markup, or an empty string when there is nothing to
            plot.
        """
        if not values:
            return ""
        peak = max((abs(value) for value in values), default=Decimal(0))
        slot = _SPARK_WIDTH / len(values)
        gap = slot * 0.2
        half = _SPARK_HEIGHT / 2
        refunded = any(value < 0 for value in values)
        baseline = half if refunded else float(_SPARK_HEIGHT)
        scale = half if refunded else float(_SPARK_HEIGHT)
        bars: list[str] = []
        for index, value in enumerate(values):
            ratio = 0.0 if peak == 0 else float(value / peak)
            height = abs(ratio) * scale
            y = baseline - height if value >= 0 else baseline
            x = index * slot + gap / 2
            bars.append(
                f'<rect x="{x:.2f}" y="{y:.2f}"'
                f' width="{slot - gap:.2f}" height="{height:.2f}"></rect>'
            )
        base_rule = (
            f'<line class="envelope-spark-base" x1="0" y1="{half}"'
            f' x2="{_SPARK_WIDTH}" y2="{half}"></line>'
            if refunded
            else ""
        )
        return (
            f'<svg class="envelope-spark" viewBox="0 0 {_SPARK_WIDTH} {_SPARK_HEIGHT}"'
            ' preserveAspectRatio="none" aria-hidden="true">'
            + base_rule
            + "".join(bars)
            + "</svg>"
        )

    def percent(self, fraction: Decimal | None) -> str:
        """Format a share as a percentage.

        Args:
            fraction: The share as a fraction, or ``None``.

        Returns:
            The share to one decimal place, such as ``12.3%``, or an empty
            string when there is no figure.
        """
        return "" if fraction is None else f"{fraction * 100:.1f}%"

    def share_percent(self, value: Decimal, whole: Decimal) -> str:
        """Format a value as a percentage of a whole, guarding a zero whole.

        Args:
            value: The figure, which may be negative.
            whole: The figure it is measured against.

        Returns:
            The share to one decimal place, such as ``40.0%``, or an empty
            string when ``whole`` is zero.
        """
        return "" if whole == 0 else f"{value / whole * 100:.1f}%"

    def runway_text(self, flow: CashFlow) -> str:
        """Describe the window's runway or surplus in a few words.

        Args:
            flow: The window's cash-flow summary.

        Returns:
            ``surplus`` when the average net is non-negative, else the months
            the pool could absorb at the average burn.
        """
        if flow.surplus or flow.runway is None:
            return "surplus"
        return f"{flow.runway:.1f} months"

    def _filter_range(self) -> tuple[date, date] | None:
        """Resolve the window's active date filter as inclusive month bounds.

        Fava parses the top-of-window date filter into
        ``flask.g.filtered.date_range`` (a ``DateRange`` with ``begin`` and
        ``end_inclusive``). Reading it here keeps the wall-clock/request concern
        in the Fava module, the same way :func:`today_month` is handled, so
        :func:`~beancount_envelope_budget.report.build_reports` stays pure.

        Returns:
            ``(begin, end_inclusive)`` when a filter is set, else ``None`` —
            including when there is no Flask application context, so the
            template can render outside a request.
        """
        if not has_app_context():
            return None
        filtered = getattr(g, "filtered", None)
        date_range = getattr(filtered, "date_range", None)
        if date_range is None:
            return None
        return date_range.begin, date_range.end_inclusive

    def budget(self, month: str | None = None) -> BudgetEditor:
        """Build the budget editor's view for an effective month.

        Delegates to :func:`beancount_envelope_budget.report.build_budget`, the
        single pure implementation. The effective month defaults to the current
        month; the plan is read at that month's end (so a future month can be
        set), while the history columns sample completed months relative to
        today.

        Args:
            month: The effective month as ``YYYY-MM``, or ``None`` for the
                current month.

        Returns:
            The :class:`BudgetEditor`.
        """
        today = self.today_month()
        return build_budget(
            self._result(),
            _parse_month(month) or today,
            today=today,
        )

    @staticmethod
    def budget_money(value: Decimal | None) -> str:
        """Format an optional money amount for the editor.

        Args:
            value: The amount, or ``None``.

        Returns:
            The amount with two decimal places, or an empty string.
        """
        return "" if value is None else f"{value:.2f}"

    @staticmethod
    def budget_over_factor() -> str:
        """Return the factor above a trailing average that reads "way over".

        The editor compares each row's applied monthly amount against that
        average live in the browser, so it needs the same threshold the server
        used to render the row.

        Returns:
            :data:`~beancount_envelope_budget.report.BUDGET_OVER_SAVING_FACTOR`
            as text.
        """
        return str(BUDGET_OVER_SAVING_FACTOR)

    def money(self, value: Decimal) -> str:
        """Format a money amount for display.

        Args:
            value: The amount.

        Returns:
            The amount with two decimal places.
        """
        return f"{value:.2f}"

    def fill_percent(self, cell: Cell) -> str:
        """Format a cell's ring fill as a CSS percentage.

        Args:
            cell: The view cell.

        Returns:
            The fill from ``0%`` to ``100%``, or ``0%`` when the cell has no
            plan or target to measure against.
        """
        return f"{cell.fill * 100:.1f}%" if cell.fill is not None else "0%"

    def month_status_text(self, status: MonthStatus) -> str:
        """Describe a month's envelope status counts in one line.

        Used by the month header's popover, which opens from the summary marker.
        Only the non-zero counts are shown, so a month reads as, for example,
        ``2 under plan · 1 over plan``.

        Args:
            status: The month's :class:`MonthStatus`.

        Returns:
            The counts, or ``no plan`` when nothing applies.
        """
        counts = (
            (status.negative, "negative"),
            (status.under, "under plan"),
            (status.over, "over plan"),
            (status.on, "on plan"),
        )
        parts = [f"{count} {label}" for count, label in counts if count]
        return " · ".join(parts) or "no plan"

    def funding_lines(self, cell: Cell) -> tuple[str, ...]:
        """Describe how a cell's plan is evaluated, one line per part.

        Composes the shared pieces from
        :mod:`beancount_envelope_budget.report`, so the closing popover shows
        the same derivation the CLI's ``explain`` command prints — the target's
        formula, what the funded amount is measured from, and the top-up still
        needed — but leads with the verdict and the funded fraction together,
        such as ``on plan - 24.0% funded``, so the status and how full the
        envelope is read at a glance.

        Args:
            cell: The view cell.

        Returns:
            The derivation lines, or an empty tuple when the cell has no plan.
        """
        explanation = cell.explanation
        if explanation is None:
            return ()
        lead: list[str] = []
        verdict = funding_verdict(explanation)
        if verdict is not None:
            lead.append(verdict)
        if cell.fill is not None:
            lead.append(f"{cell.fill * 100:.1f}% funded")
        lines: list[str] = [" - ".join(lead)] if lead else []
        lines.extend(funding_derivation_lines(explanation))
        top_up = funding_top_up_line(explanation)
        if top_up is not None:
            lines.append(top_up)
        return tuple(lines)

    def funding_text(self, cell: Cell) -> str:
        """Describe a cell's plan status as plain text.

        The text-only form of :meth:`funding_lines`, joined with newlines — the
        fallback for a client that cannot render the lines separately.

        Args:
            cell: The view cell.

        Returns:
            The derivation, or an empty string when the cell has no plan.
        """
        return "\n".join(self.funding_lines(cell))

    def active_plan(self, plans: tuple[PlanLine, ...], month: date) -> PlanLine | None:
        """Return the plan directive in force in a month, for the closing popover.

        Delegates to :func:`~beancount_envelope_budget.report.active_plan`, the
        single implementation, so the directive the popover shows agrees with the
        funding target beside it.

        Args:
            plans: The envelope's plan directives, base first.
            month: Any date within the month.

        Returns:
            The governing plan line, or ``None`` when the plan has never been set.
        """
        return active_plan(plans, month)

    def today_month(self) -> date:
        """Return the first day of the current month.

        Delegates to :func:`~beancount_envelope_budget.report.today_month`, the
        single implementation shared with the CLI, so the two never disagree.
        The template highlights the current month's column and marks it in the
        month strip.

        Returns:
            The first day of the local current month.
        """
        return today_month()

    def month_nav(self, window: tuple[date, ...]) -> tuple[MonthLink, ...]:
        """Build the selectable month strip over the budget's whole history.

        The strip lists every month from the budget's first up to
        :data:`_STRIP_TAIL` months past the visible window, as three-letter
        abbreviations, so a user can jump several months at once rather than
        stepping with the coarse previous/next links. The trailing run is mostly
        projected months: it gives the report's JavaScript enough months on the
        right for the window to sit in the middle, and it lets a window at the
        end of the computed history — today, usually — centre like any other.
        The strip is deliberately wider than any screen: the template clips it
        to the available width, so the number of months on show adapts to the
        space — fewer when narrow, more when wide — and the window sits at the
        left edge once the budget's first month is reached (the scroll clamps at
        zero). Each link sets the window's first month and preserves the current
        month count; today's month and every month in the visible window are
        marked. It is a display concern built here from
        :attr:`~beancount_envelope_budget.core.BudgetResult.months`, so the view
        model and the CLI are untouched.

        Args:
            window: The currently visible months, ascending.

        Returns:
            One :class:`MonthLink` per month in the strip, ascending.
        """
        result = self._result()
        today = self.today_month()
        visible = set(window)
        count = len(window)
        start = result.months[0]
        last = max(window[-1], result.months[-1])
        end = _shift_month(last, _STRIP_TAIL)
        return tuple(
            MonthLink(
                month=month,
                label=f"{month:%b}",
                query=f"month={month:%Y-%m}&months={count}",
                current=month == today,
                visible=month in visible,
            )
            for month in iter_months(start, end)
        )

    def name_chars(self) -> int:
        """Return the longest label in the ledger's name column.

        The ledger table's name column is sized from this, so it does not resize
        as envelopes come in and out of the visible window while navigating. It
        covers the envelope names, their group labels, and the fixed
        ``Envelope``, ``Pool`` and ``Cash`` cells.

        Returns:
            The longest label's length, in characters.
        """
        result = self._result()
        names = {report.name for report in result.envelopes}
        names.update(
            report.envelope.parent
            for report in result.envelopes
            if report.envelope.parent is not None
        )
        names.update(("Envelope", "Pool", "Cash"))
        return max(map(len, names))

    def activity_title(self, cell: Cell) -> str:
        """Build the plain-text listing of an activity cell's transactions.

        This is the text-only fallback for the activity drill-down; the report
        renders the same lines as links into Fava's entry popup.

        Args:
            cell: The view cell.

        Returns:
            One line per contributing posting, with a remainder note when the
            list was capped.
        """
        lines = [
            f"{line.date.isoformat()}  {self.detail_text(line)}  {line.amount:.2f}"
            for line in cell.detail
        ]
        remaining = cell.detail_total - len(cell.detail)
        if remaining > 0:
            lines.append(f"and {remaining} more")
        return "\n".join(lines)

    def pool_text(self, entry: PoolEntry) -> str:
        """Describe one pool-ledger line for the pool popover.

        Args:
            entry: The pool-ledger line.

        Returns:
            The description, shared with the CLI so the two cannot disagree.
        """
        return pool_entry_text(entry)

    def detail_text(self, line: ActivityLine) -> str:
        """Describe one activity detail line.

        The line reads ``payee - narration``: the transaction's payee, then the
        posting's ``narration`` metadata (the ``autobean.narration`` convention),
        falling back to the transaction's narration. The posting's own narration
        wins, so a transaction whose narration ``autobean.narration`` synthesised
        from its postings does not repeat it.

        Args:
            line: The activity detail line.

        Returns:
            The description, or ``(no description)`` when there is nothing to
            show.
        """
        narration = line.posting_narration or line.transaction_narration
        parts = [part for part in (line.payee, narration) if part]
        return " - ".join(parts) or "(no description)"

    def errors_url(self) -> str:
        """Return a relative link to Fava's errors page.

        Returns:
            The relative URL, computed from the extension page's depth.
        """
        return "../../errors/"


def _shift_month(month: date, delta: int) -> date:
    """Shift a month by a signed number of months.

    Args:
        month: Any date within the month.
        delta: The number of months to shift.

    Returns:
        The first day of the shifted month.

    Examples:
        >>> _shift_month(date(2024, 1, 1), 1)
        datetime.date(2024, 2, 1)
        >>> _shift_month(date(2024, 1, 1), -1)
        datetime.date(2023, 12, 1)
    """
    index = month.year * 12 + (month.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


def _compute(ledger: FavaLedger, entries: list[Directive]) -> BudgetResult:
    """Compute the budget, reusing the plugin's result when it fits.

    The plugin runs during the load and leaves its (validation-only) budget
    pending. The report needs activity detail, so it cannot reuse that one, but
    consuming it here clears the pending budget; otherwise the budget is
    computed with the collection the report requires. Hashes are not collected
    here either: the view derives them for the detail lines it shows.

    Args:
        ledger: The Fava ledger, for its options and entries.
        entries: The ledger entries.

    Returns:
        The :class:`BudgetResult`.
    """
    result = plugin.cached_result(
        ledger.options,
        collect_resolved=False,
        collect_activity=True,
    )
    if result is not None:
        return result
    return compute(
        entries,
        ledger.options,
        collect_activity=True,
        today=date.today(),  # noqa: DTZ011 - local today is intended
    )


def _parse_month(value: object) -> date | None:
    """Parse a ``YYYY-MM`` query parameter.

    Args:
        value: The raw parameter.

    Returns:
        The first day of the month, or ``None`` when absent or malformed.
    """
    if not isinstance(value, str) or not _MONTH_PATTERN.match(value):
        return None
    year, month = (int(part) for part in value.split("-", 1))
    try:
        return date(year, month, 1)
    except ValueError:
        return None


def _default_months(config: object) -> int:
    """Resolve the default month count from an extension config.

    Args:
        config: The parsed extension config: a mapping with a ``months`` key, a
            whole number, or ``None`` for the built-in default.

    Returns:
        The default number of months to show, between 1 and ``MAX_MONTHS``.

    Raises:
        ValueError: If the config is not a valid month count.
    """
    if config is None:
        return _DEFAULT_MONTHS
    value = (
        config.get("months", _DEFAULT_MONTHS) if isinstance(config, dict) else config
    )
    if isinstance(value, bool) or not isinstance(value, int):
        message = "months must be a whole number"
        raise TypeError(message)
    if not 1 <= value <= MAX_MONTHS:
        message = f"months must be between 1 and {MAX_MONTHS}"
        raise ValueError(message)
    return value


def _parse_count(value: object, default: int = _DEFAULT_MONTHS) -> int:
    """Parse a month-count query parameter.

    Args:
        value: The raw parameter.
        default: The count to use when the parameter is absent or malformed.

    Returns:
        A count between 1 and ``MAX_MONTHS``.
    """
    count = default
    if isinstance(value, str):
        try:
            count = int(value)
        except ValueError:
            count = default
    return max(1, min(count, MAX_MONTHS))


def _write_setting(config: object) -> str | None:
    """Read the optional ``write`` path from an extension config.

    Args:
        config: The parsed extension config.

    Returns:
        The configured path, or ``None``.

    Raises:
        TypeError: If ``write`` is present but not a string.
    """
    if not isinstance(config, dict):
        return None
    value = config.get("write")
    if value is None:
        return None
    if not isinstance(value, str):
        message = "write must be a path string"
        raise TypeError(message)
    return value


def _show_opening_setting(config: object) -> bool:
    """Read the optional ``show-opening`` flag from an extension config.

    Args:
        config: The parsed extension config.

    Returns:
        Whether the window's opening balance column is shown; ``False`` when the
        key is absent.

    Raises:
        TypeError: If ``show-opening`` is present but not a boolean.
    """
    if not isinstance(config, dict):
        return False
    value = config.get("show-opening")
    if value is None:
        return False
    if not isinstance(value, bool):
        message = "show-opening must be true or false"
        raise TypeError(message)
    return value


def _color_setting(config: object) -> bool:
    """Read the optional ``color-closing-balance`` flag from an extension config.

    Args:
        config: The parsed extension config.

    Returns:
        Whether the closing balances are colour-coded; ``True`` when the key is
        absent.

    Raises:
        TypeError: If ``color-closing-balance`` is present but not a boolean.
    """
    if not isinstance(config, dict):
        return True
    value = config.get("color-closing-balance")
    if value is None:
        return True
    if not isinstance(value, bool):
        message = "color-closing-balance must be true or false"
        raise TypeError(message)
    return value


def _form_decimal(value: str) -> Decimal:
    """Parse a required decimal form field.

    Args:
        value: The raw field.

    Returns:
        The parsed decimal.
    """
    return Decimal(value)


def _form_optional_decimal(value: str | None) -> Decimal | None:
    """Parse an optional decimal form field.

    Args:
        value: The raw field, or ``None``.

    Returns:
        The parsed decimal, or ``None`` when blank.
    """
    return None if value is None or not value.strip() else Decimal(value)


def _form_optional_text(value: str | None) -> str | None:
    """Return an optional text form field, treated as unset when blank.

    Args:
        value: The raw field, or ``None``.

    Returns:
        The trimmed text, or ``None`` when blank.
    """
    if value is None:
        return None
    return value.strip() or None


def _form_monthly(value: str | None) -> Decimal | str | None:
    """Parse a ``monthly`` form field: a number or ``avgN``.

    Args:
        value: The raw field, or ``None``.

    Returns:
        The decimal or ``avgN`` string, or ``None`` when blank.
    """
    if value is None or not value.strip():
        return None
    try:
        return Decimal(value)
    except ArithmeticError:
        return value


def _form_day(value: str | None) -> date:
    """Parse a form date, defaulting to today.

    Args:
        value: The raw field, or ``None``.

    Returns:
        The parsed date, or the local current date when blank.
    """
    if value:
        return date.fromisoformat(value)
    return date.today()  # noqa: DTZ011 - local today is intended


def _form_optional_day(value: str | None) -> date | None:
    """Parse an optional form date.

    Args:
        value: The raw field, or ``None``.

    Returns:
        The parsed date, or ``None`` when blank.
    """
    return date.fromisoformat(value) if value else None


def _fill_day(month: date) -> date:
    """Return the date a new directive in a month is dated.

    The current month dates today, so a directive added mid-month is not pushed
    into the future; any other month dates its last day, so a future-dated
    directive counts toward the month being actioned. Reading the suggestion and
    fixing the date to the same month keeps a form for a projected month funding
    that month rather than the present one.

    Args:
        month: Any date within the month.

    Returns:
        The date a directive for that month is dated.
    """
    first = month.replace(day=1)
    last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    today = date.today()  # noqa: DTZ011 - local today is intended
    return today if first == today.replace(day=1) else last


def _parse_source(source: str) -> list[Custom]:
    """Parse submitted Beancount source into envelope directives.

    Args:
        source: The Beancount text from the JavaScript modal.

    Returns:
        The ``custom "envelope"`` directives it holds.

    Raises:
        ValueError: If the source does not parse, or holds no envelope directive.
    """
    entries, errors, _options = parser.parse_string(source)
    if errors:
        message = "; ".join(str(getattr(error, "message", error)) for error in errors)
        raise ValueError(message)
    directives = [
        entry
        for entry in entries
        if isinstance(entry, Custom) and entry.type == actions.TYPE
    ]
    if not directives:
        message = 'the source has no custom "envelope" directive'
        raise ValueError(message)
    return directives


def _action_entries(params: Mapping[str, str], result: BudgetResult) -> list[Custom]:
    """Turn submitted form fields into the directive(s) they describe.

    A month-level action expands to one ``allocate`` per envelope; every other
    action describes exactly one directive.

    Args:
        params: The submitted form fields.
        result: The computed budget.

    Returns:
        The directives.

    Raises:
        ValueError: If the action is unknown or a required field is missing.
    """
    action = params.get("action")
    if action in ("fully_fund", "fund_available", "cleanup"):
        return _month_entries(action, params, result)
    if action == "budget":
        return _budget_entries(params, result)
    return [_action_entry(params, result)]


def _month_entries(
    action: str,
    params: Mapping[str, str],
    result: BudgetResult,
) -> list[Custom]:
    """Build the allocations a month-level action funds.

    Args:
        action: ``fully_fund``, ``fund_available`` or ``cleanup``.
        params: The submitted form fields; ``month`` selects the month.
        result: The computed budget.

    Returns:
        One ``allocate`` directive per envelope the action acts on.

    Raises:
        ValueError: If the month is missing, or the action has nothing to do.
    """
    month = _parse_month(params.get("month"))
    if month is None:
        message = "a month is required, as YYYY-MM"
        raise ValueError(message)
    on = _fill_day(month)
    currency = result.operating_currency
    if action == "cleanup":
        releases = month_cleanup(result, on)
        if not releases:
            message = "nothing to clean up for this month"
            raise ValueError(message)
        return [
            actions.allocate(name, -amount, on, currency) for name, amount in releases
        ]
    allocations, _unfunded = month_funding(
        result,
        on,
        available=action == "fund_available",
    )
    if not allocations:
        message = "nothing to fund for this month"
        raise ValueError(message)
    return [
        actions.allocate(name, amount, on, currency) for name, amount in allocations
    ]


#: How the editor names the money unit of a row's new value.
BUDGET_UNITS = ("mo", "yr")

#: An ``avgN`` monthly value, the one string a plan amount accepts.
_AVG_PATTERN = re.compile(r"^avg[1-9]\d*$")

#: The quantum plan amounts are rounded to, matching the ledger's cents.
_CENT = Decimal("0.01")


def _budget_entries(
    params: Mapping[str, str],
    result: BudgetResult,
) -> list[Custom]:
    """Turn the budget editor's submitted rows into plan directives.

    Each changed row yields one ``plan`` (a new monthly amount, ``/yr`` divided
    by twelve) or one ``unplan`` (its clear checkbox). Rows whose value is
    blank, or equal to the plan already in force, yield nothing. Every row is
    validated before any directive is returned, so a bad row writes nothing.

    Args:
        params: The submitted fields: ``month``, ``rows``, and per-index
            ``envelope_N``, ``monthly_N``, ``unit_N`` and ``clear_N``.
        result: The computed budget.

    Returns:
        One directive per changed row, in row order.

    Raises:
        ValueError: If the month is missing or malformed, a row names an unknown
            envelope, a value is not a non-negative number (or ``avgN``), or no
            row changed.
    """
    month = _parse_month(params.get("month"))
    if month is None:
        message = "a month is required, as YYYY-MM"
        raise ValueError(message)
    try:
        count = int(params.get("rows", "0"))
    except ValueError as error:
        message = "the row count is not a number"
        raise ValueError(message) from error
    entries: list[Custom] = []
    for index in range(count):
        name = params.get(f"envelope_{index}")
        if not name:
            continue
        report = result.envelope(name)
        if report is None:
            message = f"no such envelope: {name}"
            raise ValueError(message)
        at = _month_end(month)
        day = _budget_day(report.envelope.opened, month)
        if params.get(f"clear_{index}"):
            entries.append(actions.unplan(name, day))
            continue
        raw = (params.get(f"monthly_{index}") or "").strip()
        if not raw:
            continue
        value = _budget_value(raw, params.get(f"unit_{index}") or "mo")
        if _same_plan(report, at, value):
            continue
        entries.append(actions.plan(name, day, monthly=value))
    if not entries:
        message = "no changes to save"
        raise ValueError(message)
    return entries


def _budget_value(raw: str, unit: str) -> Decimal | str:
    """Resolve a budget editor row's new value.

    Args:
        raw: The typed value: a number, or ``avgN`` for a monthly unit.
        unit: ``"mo"`` or ``"yr"``.

    Returns:
        The monthly amount as a :class:`~decimal.Decimal`, or an ``avgN`` string.

    Raises:
        ValueError: If the value is not a non-negative number (a monthly unit
            also accepts ``avgN``).
    """
    if unit == "yr":
        try:
            yearly = Decimal(raw)
        except ArithmeticError as error:
            message = f"a yearly value must be a number: {raw!r}"
            raise ValueError(message) from error
        if yearly < 0:
            message = "a plan amount cannot be negative"
            raise ValueError(message)
        return (yearly / 12).quantize(_CENT, rounding=ROUND_HALF_UP)
    value = _form_monthly(raw)
    if isinstance(value, str):
        if not _AVG_PATTERN.match(value):
            message = f"a monthly value must be a number or avgN: {raw!r}"
            raise ValueError(message)
        return value
    if value is None:
        message = "a monthly value is required"
        raise ValueError(message)
    if value < 0:
        message = "a plan amount cannot be negative"
        raise ValueError(message)
    return value


def _same_plan(report: EnvelopeReport, at: date, value: Decimal | str) -> bool:
    """Whether a new value matches the plan already in force.

    An ``avgN`` matches only the same ``avgN``; a number matches a numeric plan
    equal to the cent. So retyping what the plan already says writes nothing.

    Args:
        report: The envelope's report.
        at: The date to evaluate the plan at.
        value: The resolved new value.

    Returns:
        True when the plan in force already sets this value.
    """
    current = report.envelope.effective(at).monthly
    if isinstance(value, str):
        return current == value
    if isinstance(current, Decimal):
        return value.quantize(_CENT) == current.quantize(_CENT)
    return False


def _budget_day(opened: date, month: date) -> date:
    """Return the date a new plan for a row carries.

    The first of the effective month, or the envelope's ``open`` date when it
    opened later, so a ``plan`` is never dated before its ``open``.

    Args:
        opened: The envelope's ``open`` date.
        month: Any date within the effective month.

    Returns:
        The directive date.
    """
    first = month.replace(day=1)
    return max(first, opened)


def _month_end(month: date) -> date:
    """Return the last day of a month.

    Args:
        month: Any date within the month.

    Returns:
        The last calendar day of that month.
    """
    first = month.replace(day=1)
    return (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _action_entry(params: Mapping[str, str], result: BudgetResult) -> Custom:
    """Turn submitted form fields into the directive they describe.

    Args:
        params: The submitted form fields.
        result: The computed budget, for the operating currency.

    Returns:
        The directive.

    Raises:
        ValueError: If the action is unknown or a required field is missing.
    """
    action = params.get("action")
    day = _form_day(params.get("date"))
    currency = result.operating_currency
    if action == "open":
        return actions.open_envelope(
            params["envelope"],
            day,
            monthly=_form_monthly(params.get("monthly")),
            priority=_form_optional_decimal(params.get("priority")),
            goal=_form_optional_decimal(params.get("goal")),
            goal_currency=currency,
            by=_form_optional_day(params.get("by")),
            up_to=_form_optional_decimal(params.get("up_to")),
            parent=_form_optional_text(params.get("parent")),
            note=_form_optional_text(params.get("note")),
        )
    if action == "allocate":
        return actions.allocate(
            params["envelope"],
            _form_decimal(params.get("amount") or "0"),
            day,
            currency,
        )
    if action == "plan":
        return actions.plan(
            params["envelope"],
            day,
            monthly=_form_monthly(params.get("monthly")),
            priority=_form_optional_decimal(params.get("priority")),
            goal=_form_optional_decimal(params.get("goal")),
            goal_currency=currency,
            by=_form_optional_day(params.get("by")),
            up_to=_form_optional_decimal(params.get("up_to")),
        )
    if action == "unplan":
        return actions.unplan(params["envelope"], day)
    message = f"unknown action: {action!r}"
    raise ValueError(message)


def _insert(ledger: FavaLedger, path: Path, entry: Custom) -> None:
    """Append a directive through Fava's own file API.

    Reuses Fava's lock, watcher and printer, so its editor and this report stay
    consistent. The goal is the configured file, not Fava's default.

    Args:
        ledger: The Fava ledger.
        path: The file to append to.
        entry: The directive.
    """
    options = ledger.fava_options
    with ledger.file._lock:  # noqa: SLF001 - Fava's own lock is the point
        fava_entry = cast("FavaDirective", entry)
        written, _ = fava_file.insert_entry(
            fava_entry,
            str(path),
            [],
            options.currency_column,
            options.indent,
        )
        ledger.watcher.notify(written)
        ledger.extensions.after_insert_entry(fava_entry)


def _rewrite_source(
    ledger: FavaLedger,
    path: Path,
    edits: list[tuple[int, Custom | None]],
) -> None:
    """Rewrite a source file's directives through Fava's own file API.

    The current source is read, the edits are applied in memory with the same
    splice the CLI uses (:func:`beancount_envelope_budget.writer.apply_edits`),
    and the result is written back with Fava's conflict guard. That keeps Fava's
    lock, watcher and editor consistent with the report, and the file's line
    endings and inode intact.

    Args:
        ledger: The Fava ledger.
        path: The source file to rewrite.
        edits: ``(lineno, entry)`` pairs; ``None`` deletes the directive.
    """
    source, sha256sum = ledger.file.get_source(path)
    updated = writer.apply_edits(source.splitlines(keepends=True), edits)
    ledger.file.set_source(path, "".join(updated), sha256sum)
