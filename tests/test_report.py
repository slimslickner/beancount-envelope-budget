"""Tests for the shared report view models, especially the pool ledger."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import cast

from beancount import loader

from beancount_envelope_budget.core import BudgetResult, compute
from beancount_envelope_budget.report import (
    POOL_ACTIVITY,
    POOL_ALLOCATION,
    ReportEntry,
    SuggestionSummary,
    _coverage_verdict,
    _top_entries,
    build_budget,
    build_overview,
    build_reports,
    build_suggestions,
    build_view,
    funding_explanation,
    funding_explanation_lines,
    goal_monthly_contribution,
    month_statuses,
    plan_top_up,
    pool_ledger,
    pool_ledger_json,
    prepare_view,
    suggestion_cells,
    suggestion_summary_line,
    to_jsonable,
)

D = Decimal

_LEDGERS = Path(__file__).parent / "ledgers"


def _compute(name: str, *, collect_activity: bool = True) -> BudgetResult:
    """Compute the budget for a fixture ledger.

    Args:
        name: The fixture file name.
        collect_activity: Whether to collect per-posting activity detail.

    Returns:
        The computed :class:`BudgetResult`.
    """
    entries, _errors, options = loader.load_file(_LEDGERS / name)
    return compute(entries, options, collect_activity=collect_activity)


def test_pool_ledger_reports_lines_and_low() -> None:
    """The ledger's lines, order, low and opening are reported."""
    result = _compute("mid_month_dip.bean")
    ledger = pool_ledger(result)
    assert ledger.opening == D("0")
    assert [(e.date, e.kind, e.amount, e.balance) for e in ledger.entries] == [
        (date(2024, 1, 1), POOL_ALLOCATION, D("-500"), D("-500")),
        (date(2024, 1, 15), POOL_ACTIVITY, D("3000"), D("2500")),
    ]
    assert ledger.low == D("-500")
    assert ledger.low_date == date(2024, 1, 1)


def test_pool_warning_uses_the_month_end() -> None:
    """W001 reports a month that closes negative, not an intra-month dip."""
    result = _compute("pool_shortfall.bean")
    warning = next(d for d in result.diagnostics if d.code == "W001")
    assert "2024-01" in warning.message
    assert "-450.00" in warning.message
    assert "opened the month at 0.00 USD" in warning.message


def test_pool_ledger_window_carries_opening() -> None:
    """A window starts at the pool balance carried in, and filters the lines."""
    result = _compute("mid_month_dip.bean")
    ledger = pool_ledger(result, start=date(2024, 1, 15), end=date(2024, 1, 31))
    assert ledger.opening == D("-500")
    assert len(ledger.entries) == 1
    entry = ledger.entries[0]
    assert entry.kind == POOL_ACTIVITY
    assert entry.balance == D("2500")


def test_pool_ledger_by_day() -> None:
    """A single-day window opens at the balance before that day."""
    result = _compute("mid_month_dip.bean")
    ledger = pool_ledger(result, start=date(2024, 1, 1), end=date(2024, 1, 1))
    assert ledger.opening == D("0")
    assert [e.kind for e in ledger.entries] == [POOL_ALLOCATION]
    assert ledger.low == D("-500")


def test_pool_ledger_nets_each_transaction() -> None:
    """A transaction's pool postings net into one line, so payroll is not a dip."""
    result = _compute("payroll.bean")
    ledger = pool_ledger(result)
    pool_lines = [e for e in ledger.entries if e.kind == POOL_ACTIVITY]
    assert [e.amount for e in pool_lines] == [D("3500")]
    assert ledger.low == D("3500")
    assert "W001" not in [d.code for d in result.diagnostics]


def test_pool_ledger_includes_rounding() -> None:
    """A folded rounding residual appears as a pool activity line."""
    result = _compute("rounding_residual.bean")
    ledger = pool_ledger(result)
    pool_lines = [e for e in ledger.entries if e.kind == POOL_ACTIVITY]
    assert any(e.amount == D("0.01") for e in pool_lines)


def test_pool_ledger_without_start() -> None:
    """A ledger with no start has an empty pool ledger."""
    result = _compute("no_start.bean")
    ledger = pool_ledger(result)
    assert ledger.entries == ()
    assert ledger.low is None
    assert ledger.low_date is None


def test_pool_ledger_json_is_stable() -> None:
    """The JSON serialisation uses fixed money strings and ISO dates."""
    result = _compute("mid_month_dip.bean")
    payload = pool_ledger_json(pool_ledger(result))
    assert payload["opening"] == "0.00"
    assert payload["low"] == "-500.00"
    assert payload["low_date"] == "2024-01-01"
    entries = cast("list[dict[str, object]]", payload["entries"])
    assert entries[0]["kind"] == POOL_ALLOCATION
    assert entries[0]["envelope"] == "Groceries"
    assert entries[0]["amount"] == "-500.00"


def test_build_view_pool_cell_carries_ledger() -> None:
    """The pool cell for a month carries that month's ledger lines."""
    result = _compute("mid_month_dip.bean")
    view = build_view(result, date(2024, 1, 1))
    assert [e.kind for e in view.pool[0].pool] == [POOL_ALLOCATION, POOL_ACTIVITY]
    assert view.pool[0].pool[0].balance == D("-500")


def test_reports_balances_row_spans_every_month() -> None:
    """The first report row is the cash and pool balance, per month."""
    reports = build_reports(_compute("parent_groups.bean"))
    assert reports.has_start is True
    assert reports.currency == "USD"
    assert [row.months[0].month for row in reports.rows] == [date(2024, 1, 1)] * 4
    balance = reports.rows[0]
    assert balance.title == "Cash and pool"
    assert [(e.name, e.amount) for e in balance.months[0].entries] == [
        ("Cash", D("3030")),
        ("Pool", D("2300")),
    ]


def test_reports_row_titles() -> None:
    """The rows are the balance, then the three top-ten rankings."""
    reports = build_reports(_compute("parent_groups.bean"))
    assert [row.title for row in reports.rows] == [
        "Cash and pool",
        "Top spending",
        "Top allocated",
        "Top ending balance",
    ]


def test_reports_column_widths() -> None:
    """The report exposes the longest name and amount, for uniform columns."""
    reports = build_reports(_compute("parent_groups.bean"))
    assert reports.name_chars == 9
    assert reports.amount_chars == len("3030.00")
    empty = build_reports(_compute("no_start.bean"))
    assert empty.name_chars == 0
    assert empty.amount_chars == 0


def test_reports_rankings_order_and_filter() -> None:
    """Each ranking is envelope-level, ordered high to low, positive only."""
    reports = build_reports(_compute("parent_groups.bean"))
    _balance, spending, allocated, closing = reports.rows
    assert [e.name for e in spending.months[0].entries] == ["Rent", "Groceries", "Car"]
    assert [e.name for e in allocated.months[0].entries] == [
        "Rent",
        "Groceries",
        "Car",
        "Misc",
    ]
    # Rent closes at zero, so it is not a "top ending balance".
    assert [e.name for e in closing.months[0].entries] == [
        "Groceries",
        "Car",
        "Misc",
    ]
    assert closing.months[0].entries[0].amount == D("380")


def test_reports_without_start() -> None:
    """A ledger with no start has an empty reports view."""
    reports = build_reports(_compute("no_start.bean"))
    assert reports.has_start is False
    assert reports.rows == ()


def test_reports_filter_to_a_month_range() -> None:
    """A start/end range narrows the months shown."""
    reports = build_reports(
        _compute("fund_backfill.bean"),
        start=date(2024, 2, 1),
        end=date(2024, 2, 28),
    )
    assert [month.month for month in reports.rows[0].months] == [date(2024, 2, 1)]


def test_reports_balances_stay_cumulative_when_filtered() -> None:
    """A narrowed range still shows balances from the whole history.

    The pool holds money that earlier months moved through, so a balance
    recomputed from only the visible month would be wrong; it must be drawn
    from the whole budget.
    """
    reports = build_reports(
        _compute("fund_backfill.bean"),
        start=date(2024, 2, 1),
        end=date(2024, 2, 28),
    )
    balance = reports.rows[0].months[0]
    assert [(entry.name, entry.amount) for entry in balance.entries] == [
        ("Cash", D("4750")),
        ("Pool", D("5000")),
    ]


def test_reports_empty_range_has_no_rows() -> None:
    """A range with no computed months leaves the rows empty but started."""
    reports = build_reports(_compute("fund_backfill.bean"), start=date(2030, 1, 1))
    assert reports.has_start is True
    assert reports.rows == ()


def test_top_entries_caps_and_breaks_ties() -> None:
    """Ranked entries cap at TOP_N and break ties by name."""
    entries = [ReportEntry(f"env{index:02d}", D(1)) for index in range(12)]
    top = _top_entries(entries)
    assert len(top) == 10
    assert [entry.name for entry in top] == [f"env{index:02d}" for index in range(10)]


def test_up_to_cell_caps_the_target_and_reads_under() -> None:
    """An ``up-to`` cell caps its target and reports the room left (#22)."""
    view = build_view(_compute("up_to.bean"), date(2024, 3, 1))
    car = next(e for e in view.envelopes if e.name == "Car")
    cell = car.cells[0]
    assert cell.opening == D("500")
    assert cell.target == D("600")
    assert cell.up_to == D("600")
    assert cell.goal is None
    assert cell.funding == "under"
    assert cell.fill == D("500") / D("600")


def test_up_to_cell_reads_on_at_the_ceiling() -> None:
    """An ``up-to`` cell at its ceiling has no room left and reads on plan."""
    view = build_view(_compute("up_to_full.bean"), date(2024, 4, 1))
    car = next(e for e in view.envelopes if e.name == "Car")
    cell = car.cells[0]
    assert cell.opening == D("600")
    assert cell.closing == D("600")
    assert cell.funding == "on"
    assert cell.fill == D("1")


def test_monthly_partial_allocation_reads_under() -> None:
    """A ``monthly`` envelope rows only what the month allocated."""
    view = build_view(_compute("monthly_flow.bean"), date(2024, 1, 1), 1)
    partial = next(e for e in view.envelopes if e.name == "Partial")
    cell = partial.cells[0]
    assert cell.target == D("100")
    assert cell.funding == "under"
    assert cell.fill == D("50") / D("100")


def test_monthly_over_allocation_reads_over() -> None:
    """A ``monthly`` envelope allocated above its plan reads over, ring full."""
    view = build_view(_compute("monthly_flow.bean"), date(2024, 1, 1), 1)
    over = next(e for e in view.envelopes if e.name == "Over")
    cell = over.cells[0]
    assert cell.funding == "over"
    assert cell.fill == D("1")


def test_monthly_carried_balance_does_not_fund_the_next_month() -> None:
    """A carried balance is not this month's funding: the plan is a flow."""
    result = _compute("monthly_flow.bean")
    report = next(r for r in result.envelopes if r.name == "Carried")
    # January is funded to plan by its own allocation.
    assert report.funded_at(date(2024, 1, 31)) == D("100")
    # February opens with the January balance but allocates nothing, so the
    # flow is zero and the month still needs the full monthly amount.
    assert report.funded_at(date(2024, 2, 29)) == D("0")
    assert plan_top_up(report, date(2024, 2, 29)) == D("100.00")

    view = build_view(result, date(2024, 2, 1), 1)
    carried = next(e for e in view.envelopes if e.name == "Carried")
    cell = carried.cells[0]
    assert cell.opening == D("100")
    assert cell.allocated == D("0")
    assert cell.funding == "under"
    assert cell.fill == D("0")


def test_build_view_with_a_prepared_index_matches() -> None:
    """A view built from a prepared index is identical to one built afresh."""
    result = _compute("parent_groups.bean")
    index = prepare_view(result)
    for count in (1, 2, 3):
        view = build_view(result, result.months[0], count)
        cached = build_view(result, result.months[0], count, index=index)
        assert to_jsonable(view) == to_jsonable(cached)


def test_month_status_counts_and_worst() -> None:
    """A month's summary tallies each status and reports the worst one."""
    view = build_view(_compute("funding_colors.bean"), date(2024, 1, 1), 1)
    status = view.month_status[0]
    assert status.under == 1
    assert status.on == 1
    assert status.over == 1
    assert status.negative == 0
    assert status.worst == "under"


def test_month_status_negative_wins() -> None:
    """A negative closing balance outranks every funding status."""
    view = build_view(_compute("overspend_carry.bean"), date(2024, 1, 1), 1)
    status = view.month_status[0]
    assert status.negative == 1
    assert status.worst == "negative"


def test_month_status_without_a_plan_is_none() -> None:
    """A month with no planned envelopes and no negative balance has no status."""
    view = build_view(_compute("basic.bean"), date(2024, 1, 1), 1)
    assert view.month_status[0].worst is None


def test_month_status_is_serialised() -> None:
    """``to_jsonable`` carries the per-month status counts and worst reading."""
    view = build_view(_compute("funding_colors.bean"), date(2024, 1, 1), 1)
    as_json = cast("list[dict[str, object]]", to_jsonable(view)["month_status"])
    assert as_json == [
        {"negative": 0, "under": 1, "over": 1, "on": 1, "worst": "under"}
    ]


def test_month_statuses_match_a_view() -> None:
    """Statuses for a view's own months agree with the view's month_status."""
    result = _compute("funding_colors.bean")
    view = build_view(result, date(2024, 1, 1), 3)
    assert month_statuses(result, view.months) == view.month_status


def test_month_statuses_reach_outside_the_window() -> None:
    """A month's status is the same whether or not it is in the window."""
    result = _compute("disney_2028.bean")
    months = (result.months[0], result.months[3], result.months[6])
    for month, status in zip(months, month_statuses(result, months), strict=True):
        assert status == build_view(result, month, 1).month_status[0]


def test_month_statuses_with_a_prepared_index_matches() -> None:
    """A prepared index gives the same statuses as building one each time."""
    result = _compute("funding_colors.bean")
    months = result.months
    index = prepare_view(result)
    assert month_statuses(result, months, index=index) == month_statuses(result, months)


def test_month_statuses_without_months_is_empty() -> None:
    """No months requested yields no statuses, without touching the budget."""
    result = _compute("basic.bean")
    assert month_statuses(result, ()) == ()


def test_build_reports_carries_month_status() -> None:
    """The reports carry a status per month, aligned with the month list."""
    result = _compute("funding_colors.bean")
    reports = build_reports(result)
    assert reports.months == result.months
    assert reports.month_status == month_statuses(result, result.months)


def test_build_reports_month_status_respects_the_range() -> None:
    """A narrowed range narrows the overview months and their statuses."""
    result = _compute("fund_backfill.bean")
    reports = build_reports(result, start=date(2024, 2, 1), end=date(2024, 2, 29))
    assert reports.months == (date(2024, 2, 1),)
    assert reports.month_status == month_statuses(result, reports.months)


def test_build_reports_without_a_start_has_no_months() -> None:
    """A ledger without a start has no overview months or statuses."""
    empty = BudgetResult(None, "USD", (), (), (), (), ())
    reports = build_reports(empty)
    assert reports.months == ()
    assert reports.month_status == ()


def test_build_reports_with_a_prepared_index_matches() -> None:
    """A prepared index gives the same reports as building one each time."""
    result = _compute("funding_colors.bean")
    index = prepare_view(result)
    assert build_reports(result, index=index) == build_reports(result)


def test_funding_explanation_for_monthly() -> None:
    """A monthly plan's explanation shows its level, funded amount and top-up."""
    result = _compute("funding_colors.bean")
    report = next(r for r in result.envelopes if r.name == "Under")
    explanation = funding_explanation(report, date(2024, 1, 31))
    assert explanation is not None
    assert explanation.reference == "monthly"
    assert explanation.monthly == D("100")
    assert explanation.target == D("100.00")
    assert explanation.funded == D("50")
    assert explanation.top_up == D("50.00")
    assert explanation.funding == "under"
    assert funding_explanation_lines(explanation) == (
        "monthly 100.00 = plan",
        "target 100.00 = monthly 100.00",
        "funded 50.00 = allocated 50.00",
        "under plan by 50.00",
        "top up 50.00",
    )


def test_funding_explanation_for_avg() -> None:
    """An avgN plan lists the completed months it averaged, oldest first."""
    result = _compute("topup_avg3.bean")
    report = next(r for r in result.envelopes if r.name == "Groceries")
    explanation = funding_explanation(report, date(2024, 4, 30))
    assert explanation is not None
    assert explanation.monthly == D("520.00")
    assert explanation.average_months == (
        (date(2024, 1, 1), D("500")),
        (date(2024, 2, 1), D("540")),
        (date(2024, 3, 1), D("520")),
    )
    assert funding_explanation_lines(explanation)[0] == (
        "monthly 520.00 = average of 2024-01 500.00, 2024-02 540.00, 2024-03 520.00"
    )


def test_funding_explanation_for_up_to() -> None:
    """An up-to plan shows the ceiling formula, the closing balance and the room."""
    result = _compute("up_to.bean")
    report = next(r for r in result.envelopes if r.name == "Car")
    explanation = funding_explanation(report, date(2024, 3, 31))
    assert explanation is not None
    assert explanation.reference == "up-to"
    assert explanation.target == D("600.00")
    assert explanation.funded == D("500")
    assert explanation.top_up == D("100.00")
    assert explanation.funding == "under"
    assert funding_explanation_lines(explanation) == (
        "target 600.00 = min(ceiling 600.00, opening 500.00 + monthly 250.00)",
        "funded 500.00 = closing balance",
        "under plan by 100.00",
        "top up 100.00",
    )


def test_funding_explanation_for_goal() -> None:
    """A goal plan shows its schedule, cumulative contributions and surplus."""
    result = _compute("savings_goal.bean")
    report = next(r for r in result.envelopes if r.name == "Car")
    explanation = funding_explanation(report, date(2024, 3, 31))
    assert explanation is not None
    assert explanation.reference == "goal"
    assert explanation.goal == D("15000")
    assert explanation.by == date(2028, 6, 1)
    assert (explanation.months_elapsed, explanation.months_total) == (3, 54)
    assert explanation.target == D("833.33")
    assert explanation.funded == D("1000")
    assert explanation.funding == "over"
    assert funding_explanation_lines(explanation) == (
        "target 833.33 = goal 15000.00 (3/54 months) to 2028-06-01",
        "funded 1000.00 = cumulative contributions",
        "over plan by 166.67",
    )


def test_funding_explanation_is_absent_without_a_plan() -> None:
    """An unplanned envelope carries no funding explanation."""
    view = build_view(_compute("basic.bean"), date(2024, 1, 1))
    assert all(
        cell.explanation is None
        for envelope in view.envelopes
        for cell in envelope.cells
    )


def test_explanation_is_serialised() -> None:
    """``to_jsonable`` carries each cell's funding explanation."""
    view = build_view(_compute("up_to.bean"), date(2024, 3, 1))
    car = next(e for e in view.envelopes if e.name == "Car")
    explanation = car.cells[0].explanation
    assert explanation is not None
    assert funding_explanation_lines(explanation)[0].startswith("target 600.00")
    as_json = cast("list[dict[str, object]]", to_jsonable(view)["envelopes"])
    car_json = next(entry for entry in as_json if entry["name"] == "Car")
    cells = cast("list[dict[str, object]]", car_json["cells"])
    cell_json = cast("dict[str, object]", cells[0]["explanation"])
    assert cell_json["reference"] == "up-to"
    assert cell_json["top_up"] == "100.00"


# --- Plan review ------------------------------------------------------------


def test_build_suggestions_reviews_spending_against_plan() -> None:
    """Every open, non-goal envelope is reviewed over the completed months."""
    suggestions = build_suggestions(_compute("plan_review.bean"))
    assert suggestions.months == (
        date(2024, 1, 1),
        date(2024, 2, 1),
        date(2024, 3, 1),
    )
    rows = {row.name: row for row in suggestions.rows}
    # The goal envelope is left to the goal `suggest` table.
    assert set(rows) == {"Car", "Fun", "Gifts", "Groceries", "Insurance", "Repairs"}
    groceries = rows["Groceries"]
    assert groceries.average == D("600.00")
    assert groceries.planned == D("500.00")
    assert groceries.plan_label == "500.00"
    assert (groceries.under, groceries.on, groceries.over) == (0, 0, 3)
    assert groceries.reading == "under-saving"


def test_build_suggestions_reads_up_to_envelopes_by_their_ceiling() -> None:
    """An up-to envelope is a sinking fund until it fills or overspends."""
    rows = {
        row.name: row for row in build_suggestions(_compute("plan_review.bean")).rows
    }
    assert rows["Gifts"].plan_label == "100.00 up to 1200.00"
    assert rows["Gifts"].reading == "sinking fund"
    assert rows["Insurance"].reading == "over-saving"
    assert rows["Repairs"].reading == "over allowance"
    assert rows["Car"].reading == "over-saving"
    assert rows["Fun"].planned is None
    assert rows["Fun"].plan_label == "-"
    assert rows["Fun"].reading == "no plan"


def test_build_suggestions_groups_by_parent_like_the_envelopes() -> None:
    """Rows group by parent, headings alphabetical, no-parent group last."""
    suggestions = build_suggestions(_compute("plan_review.bean"))
    assert [
        (group.parent, [row.name for row in group.rows]) for group in suggestions.groups
    ] == [
        ("Home", ["Groceries", "Insurance"]),
        ("Transport", ["Car", "Repairs"]),
        (None, ["Fun", "Gifts"]),
    ]


def test_build_suggestions_window_excludes_the_current_month() -> None:
    """The window ends the month before the review date, capped there."""
    result = _compute("plan_review.bean")
    # Reviewing in March leaves January and February completed.
    suggestions = build_suggestions(result, on=date(2024, 3, 1))
    assert suggestions.months == (date(2024, 1, 1), date(2024, 2, 1))
    # A future-dated directive cannot pull the window past the review date.
    capped = build_suggestions(result, on=date(2024, 2, 1))
    assert capped.months == (date(2024, 1, 1),)


def test_build_suggestions_summary_includes_goals_and_the_pool() -> None:
    """The affordability total adds goal contributions and measures the pool."""
    summary = build_suggestions(_compute("plan_review.bean")).summary
    assert summary is not None
    assert summary.months == 3
    # Groceries 500 + Insurance 100 + Car 200 + Repairs 100 + Gifts 100
    # + Vacation's goal spread (333.33).
    assert summary.planned_total == D("1333.33")
    # Fun has no plan and spends 40/month, which the plans do not cover.
    assert summary.unplanned_average == D("40.00")
    assert summary.pool_average == D("2000.00")
    assert summary.surplus == D("626.67")


def test_build_suggestions_counts_overspent_months() -> None:
    """A month whose balance closed negative is counted as overspent."""
    suggestions = build_suggestions(_compute("overspend_carry.bean"))
    groceries = next(row for row in suggestions.rows if row.name == "Groceries")
    assert groceries.months == 2
    assert groceries.overspent == 1
    assert groceries.planned is None


def test_build_suggestions_without_start() -> None:
    """A ledger without a start has nothing to review."""
    empty = BudgetResult(None, "USD", (), (), (), (), ())
    assert build_suggestions(empty).has_start is False


def test_suggestion_cells_and_summary_line() -> None:
    """The shared formatters render the row and the affordability line."""
    line = suggestion_summary_line(SuggestionSummary(D(1000), D(100), D(800), 12))
    assert "Plans allocate 1000.00" in line
    assert "unplanned spending averages 100.00/month" in line
    assert "shortfall 300.00" in line
    suggestions = build_suggestions(_compute("plan_review.bean"))
    cells = {
        suggestion_cells(row)[0]: suggestion_cells(row) for row in suggestions.rows
    }
    assert cells["Groceries"] == (
        "Groceries",
        "600.00",
        "3",
        "500.00",
        "0/0/3",
        "0",
        "under-saving",
    )


def test_view_carries_an_envelope_note() -> None:
    """The open directive's note reaches the envelope view."""
    result = _compute("sample.bean")
    view = build_view(result)
    vacation = next(e for e in view.envelopes if e.name == "Vacation")
    assert vacation.note == "Family trip: flights, hotel and food."


def test_view_note_is_none_without_one() -> None:
    """An envelope with no note has ``None``."""
    result = _compute("sample.bean")
    view = build_view(result)
    groceries = next(e for e in view.envelopes if e.name == "Groceries")
    assert groceries.note is None


def test_cash_cell_carries_contributing_accounts() -> None:
    """The cash cell lists the accounts behind the month's balance."""
    result = _compute("sample.bean")
    view = build_view(result)
    cell = view.cash[-1]
    assert dict(cell.accounts)["Assets:Checking"] is not None
    assert sum((balance for _, balance in cell.accounts), D(0)) == cell.closing


def test_envelope_cells_have_no_cash_accounts() -> None:
    """Only the cash row carries contributing accounts."""
    view = build_view(_compute("sample.bean"))
    assert all(not envelope.cells[0].accounts for envelope in view.envelopes)


def test_reports_months_run_newest_first() -> None:
    """The report columns lead with the most recent month."""
    reports = build_reports(_compute("fund_backfill.bean"))
    months = [month.month for month in reports.rows[0].months]
    assert months == sorted(months, reverse=True)
    assert reports.months == tuple(months)


def test_reports_rankings_match_their_labeled_month() -> None:
    """Each ranking column's figures belong to its own month, not a neighbour.

    The columns run newest first, so a positional lookup against the ascending
    per-envelope rows would line a month's header up with another month's
    figures.
    """
    reports = build_reports(_compute("fund_backfill.bean"))
    spending = next(row for row in reports.rows if row.title == "Top spending")
    by_month = {
        column.month: [(entry.name, entry.amount) for entry in column.entries]
        for column in spending.months
    }
    assert by_month == {
        date(2024, 1, 1): [("Groceries", D("100"))],
        date(2024, 2, 1): [("Groceries", D("150"))],
        date(2024, 3, 1): [],
    }


def test_build_budget_rows_history_and_footer() -> None:
    """The budget editor projects plans, history and the affordability footer."""
    editor = build_budget(
        _compute("plan_review.bean"),
        date(2024, 3, 1),
        today=date(2024, 4, 1),
    )
    assert [row.name for row in editor.rows] == [
        "Car",
        "Fun",
        "Gifts",
        "Groceries",
        "Insurance",
        "Repairs",
        "Vacation",
    ]
    groceries = next(row for row in editor.rows if row.name == "Groceries")
    assert groceries.current_monthly == D("500.00")
    assert groceries.avg_short == D("600.00")
    assert groceries.avg_long == D("600.00")
    # A plan below its trailing spending reads under on both averages.
    assert groceries.cover_short == "under"
    assert groceries.cover_long == "under"
    fun = next(row for row in editor.rows if row.name == "Fun")
    assert fun.current_monthly is None
    assert fun.avg_long == D("40.00")
    assert fun.plan_label == "-"
    assert fun.cover_long is None
    # An up-to envelope shows its ceiling; a goal is read-only with a contribution.
    insurance = next(row for row in editor.rows if row.name == "Insurance")
    assert insurance.up_to == D("300.00")
    assert insurance.plan_label == "100.00 up to 300.00"
    # An allowance above spending is expected, so it is not marked over-saving.
    assert insurance.cover_long is None
    vacation = next(row for row in editor.rows if row.name == "Vacation")
    assert vacation.is_goal is True
    assert vacation.goal_contribution == D("333.33")
    assert vacation.cover_long is None
    # Grouped by parent, matching the Envelopes grid.
    assert [group.parent for group in editor.groups] == ["Home", "Transport", None]
    footing = editor.footing
    assert footing is not None
    assert footing.planned == D("1333.33")
    assert footing.unplanned == D("40.00")
    assert footing.pool_average == D("2000.00")
    assert footing.left == D("626.67")


def test_coverage_verdict_reads_a_plan_against_average() -> None:
    """A plan reads under, over or high against an average; allowance caps it."""
    assert _coverage_verdict(D("300"), D("500"), allowance=False) == "under"
    assert _coverage_verdict(D("500"), D("500"), allowance=False) == "over"
    assert _coverage_verdict(D("550"), D("500"), allowance=False) == "over"
    assert _coverage_verdict(D("800"), D("500"), allowance=False) == "high"
    assert _coverage_verdict(D("300"), D("500"), allowance=True) == "under"
    assert _coverage_verdict(D("800"), D("500"), allowance=True) is None
    assert _coverage_verdict(None, D("500"), allowance=False) is None
    assert _coverage_verdict(D("300"), None, allowance=False) is None


def test_build_budget_flags_a_later_plan() -> None:
    """A plan after the effective month is flagged; one before it is not."""
    result = _compute("budget_editor.bean")
    before = build_budget(result, date(2024, 3, 1), today=date(2024, 4, 1))
    groceries = next(row for row in before.rows if row.name == "Groceries")
    assert groceries.later_plan is True
    after = build_budget(result, date(2024, 7, 1), today=date(2024, 8, 1))
    groceries = next(row for row in after.rows if row.name == "Groceries")
    assert groceries.later_plan is False


def test_build_budget_opened_mid_month() -> None:
    """An envelope opened mid-month still appears, with no earlier history."""
    editor = build_budget(
        _compute("budget_editor.bean"),
        date(2024, 2, 1),
        today=date(2024, 2, 1),
    )
    rent = next(row for row in editor.rows if row.name == "Rent")
    assert rent.current_monthly == D("2000.00")
    # Every sampled month is before the envelope opened, so there is no history.
    assert rent.avg_long is None


def test_build_budget_without_start() -> None:
    """A ledger without a start has no editor view."""
    empty = BudgetResult(None, "USD", (), (), (), (), ())
    assert build_budget(empty, date(2024, 1, 1)).has_start is False


def test_goal_monthly_contribution() -> None:
    """A goal's contribution is its goal spread over the whole schedule."""
    envelope = _compute("plan_review.bean").envelope("Vacation")
    assert envelope is not None
    assert goal_monthly_contribution(envelope.envelope, date(2024, 3, 1)) == D("333.33")


def test_overview_shares_sum_to_100() -> None:
    """Every row's share of total spending sums to one across the window."""
    overview = build_overview(_compute("overview.bean"))
    assert overview.total_spend == D("2000")
    assert sum((row.share_of_spend for row in overview.by_envelope), D(0)) == D(1)
    assert sum((row.share_of_spend for row in overview.by_parent), D(0)) == D(1)


def test_overview_parents_roll_up_their_children() -> None:
    """A parent row's spend equals the sum of its children's."""
    overview = build_overview(_compute("overview.bean"))
    by_name = {row.name: row for row in overview.by_parent}
    children = [row for row in overview.by_envelope if row.parent == "Living"]
    assert by_name["Living"].kind == "parent"
    assert by_name["Living"].total == sum((row.total for row in children), D(0))
    # The inflow baseline leads both pivots; parentless envelopes stand alone.
    assert overview.by_envelope[0].kind == "inflow"
    assert overview.by_parent[0].kind == "inflow"
    assert by_name["Inflow"].total == D("1500")


def test_overview_share_of_inflow_can_exceed_100() -> None:
    """A row that spends more than the window's inflow reads above 100%."""
    overview = build_overview(_compute("overview.bean"))
    groceries = next(row for row in overview.by_envelope if row.name == "Groceries")
    assert overview.inflow == D("1500")
    assert groceries.share_of_inflow > 1
    assert round(groceries.share_of_inflow * 100, 1) == D("113.3")


def test_overview_cash_flow_flags_droughts_and_runway() -> None:
    """The panel marks drought months and reports the pool's runway."""
    flow = build_overview(_compute("overview.bean")).cash_flow
    assert [month.month for month in flow.months] == [
        date(2024, 1, 1),
        date(2024, 2, 1),
        date(2024, 3, 1),
    ]
    assert [month.drought for month in flow.months] == [True, False, True]
    assert flow.inflow == D("1500")
    assert flow.spend == D("2000")
    assert flow.net == D("-500")
    assert flow.average_net == D("-166.67")
    assert flow.runway == D("12.0")
    assert flow.surplus is False
    assert flow.savings_rate == D("-500") / D("1500")
    assert flow.months[-1].cumulative == D("-500")
    # The rolling average smooths the window's inflow.
    assert [month.average_inflow for month in flow.months] == [
        D("1000"),
        D("750"),
        D("500"),
    ]


def test_overview_reports_a_surplus_not_a_runway() -> None:
    """A window that takes in more than it spends reads as a surplus."""
    flow = build_overview(_compute("basic.bean")).cash_flow
    assert flow.surplus is True
    assert flow.runway is None


def test_overview_accounts_reconcile_to_cash() -> None:
    """The account rows sum to the Cash figure in every month."""
    result = _compute("overview.bean")
    overview = build_overview(result)
    assert [row.kind for row in overview.accounts] == ["Assets", "Liabilities"]
    checking = next(
        row for row in overview.accounts if row.account == "Assets:Checking"
    )
    assert checking.cells == (D("700"), D("900"), D("900"))
    assert checking.change == D("200")
    for index, cash in enumerate(result.cash):
        assert sum(row.cells[index] for row in overview.accounts) == cash.balance


def test_overview_spark_is_capped_at_12_months() -> None:
    """A long history's sparkline shows only the last 12 months."""
    overview = build_overview(_compute("disney_2028.bean"))
    assert len(overview.months) > 12
    for row in overview.by_envelope:
        assert len(row.spark) == 12
        assert row.spark == row.amounts[-12:]


def test_overview_without_start() -> None:
    """A ledger without a start has no overview."""
    empty = BudgetResult(None, "USD", (), (), (), (), ())
    overview = build_overview(empty)
    assert overview.has_start is False
    assert overview.months == ()
    assert overview.cash_flow.months == ()
    assert overview.cash_flow.runway is None


def test_overview_net_spend_lets_a_refund_go_negative() -> None:
    """A refund reduces an envelope's spend, and its share can go negative."""
    overview = build_overview(_compute("overview_refund.bean"))
    travel = next(row for row in overview.by_envelope if row.name == "Travel")
    assert travel.amounts == (D("1200"), D("-1500"))
    assert travel.total == D("-300")
    assert travel.average == D("-150")
    assert travel.share_of_spend == D("-0.6")
    assert travel.share_of_inflow == D("-0.15")
    # The rows still sum to 100% of net spend.
    assert sum((row.share_of_spend for row in overview.by_envelope), D(0)) == D(1)


def test_overview_inflow_row_is_the_baseline() -> None:
    """The top row carries the inflow, and reads 100% of it."""
    overview = build_overview(_compute("overview_refund.bean"))
    inflow = overview.by_envelope[0]
    assert inflow.kind == "inflow"
    assert inflow.amounts == overview.inflow_cells == (D("1000"), D("1000"))
    assert inflow.total == D("2000")
    assert inflow.share_of_inflow == D(1)
    assert inflow.share_of_spend == 0


def test_overview_cash_flow_sees_a_refund() -> None:
    """A refund month's net reflects money coming back."""
    flow = build_overview(_compute("overview_refund.bean")).cash_flow
    assert [month.spend for month in flow.months] == [D("1200"), D("-700")]
    assert [month.net for month in flow.months] == [D("-200"), D("1700")]
    assert flow.net == D("1500")
    assert flow.savings_rate == D("0.75")
    assert flow.months[0].drought is True
    assert flow.months[1].drought is False


def test_overview_unassigned_row_only_when_pool_charged() -> None:
    """Deliberate pool-charged spending gets an Unassigned row."""
    overview = build_overview(_compute("overview_unassigned.bean"))
    assert [row.kind for row in overview.by_envelope] == ["inflow", "unassigned"]
    unassigned = overview.by_envelope[1]
    assert unassigned.amounts == (D("20"),)
    assert unassigned.total == D("20")
    assert unassigned.share_of_spend == D(1)
    # An all-enveloped ledger shows no such row.
    enveloped = build_overview(_compute("overview.bean"))
    assert all(row.kind != "unassigned" for row in enveloped.by_envelope)


def test_overview_cells_carry_the_contributing_postings() -> None:
    """Each cell lists the transactions behind its net spend."""
    overview = build_overview(_compute("overview_refund.bean"))
    travel = next(row for row in overview.by_envelope if row.name == "Travel")
    spend, refund = travel.cells
    assert spend.detail_total == 1
    assert spend.detail[0].amount == D("1200")
    assert spend.detail[0].entry_hash
    # The refund month carries the refund, signed.
    assert refund.detail_total == 1
    assert refund.detail[0].amount == D("-1500")


def test_overview_inflow_cell_lists_income_postings() -> None:
    """The inflow row's cells list the income postings that reached the pool."""
    overview = build_overview(_compute("overview_refund.bean"))
    inflow = overview.by_envelope[0]
    assert inflow.cells[0].detail_total == 1
    assert inflow.cells[0].detail[0].amount == D("1000")
    # An envelope with no activity that month has nothing to drill into.
    rent = next(row for row in overview.by_envelope if row.name == "Rent")
    assert rent.cells[0].detail == ()


def test_overview_parent_cells_merge_their_children() -> None:
    """A parent cell's figure and postings are its children's rolled up."""
    overview = build_overview(_compute("overview.bean"))
    living = next(row for row in overview.by_parent if row.name == "Living")
    children = [row for row in overview.by_envelope if row.parent == "Living"]
    assert living.cells[0].amount == sum(
        (cell.cells[0].amount for cell in children), D(0)
    )
    assert living.cells[0].detail_total == sum(
        cell.cells[0].detail_total for cell in children
    )
