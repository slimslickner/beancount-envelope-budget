# beancount-envelope-budget

Ledger-driven envelope budgeting for [Beancount](https://beancount.github.io/), with a read-only [Fava](https://beancount.github.io/fava/) report.

Every dollar in your cash accounts is either assigned to an envelope or sits in an unassigned pool. Envelope balances, positive or negative, carry from month to month. The Beancount ledger stays the only source of truth: allocations are dated `custom "envelope"` directives, and spending is derived from postings using `envelope` metadata.

This libary takes inspiration from Actual Budget in UI functionality.

> **Status:** until release `1.0.0`, all features are tentative to change without deprecation notice. However, the plugin, CLI and Fava report all work and feedback is welcome. See `docs/concepts.md` for the model.

## Install

This project is managed with [uv](https://docs.astral.sh/uv/).

```sh
uv sync              # create the environment from uv.lock
uv run beancount-envelope-budget --help
```

The Fava report is an optional extra:

```sh
uv sync --extra fava
```

## Quickstart

Create `main.bean`:

```beancount
option "operating_currency" "USD"

2020-01-01 open Assets:Checking USD
  on-budget: TRUE
2020-01-01 open Expenses:Groceries USD
  envelope: "Groceries"
2020-01-01 open Income:Salary USD
2020-01-01 open Equity:Opening-Balances USD

2023-12-31 * "Opening balance"
  Assets:Checking            1000.00 USD
  Equity:Opening-Balances   -1000.00 USD

2024-01-01 custom "envelope" "start"
2024-01-01 custom "envelope" "open" "Groceries"
2024-01-01 custom "envelope" "allocate" "Groceries" 500.00 USD

2024-01-05 * "Salary"
  Assets:Checking            3000.00 USD
  Income:Salary             -3000.00 USD

2024-01-06 * "Groceries"
  Expenses:Groceries          120.00 USD
  Assets:Checking            -120.00 USD
```

Then check it and print the report:

```sh
uv run beancount-envelope-budget check  main.bean
uv run beancount-envelope-budget report main.bean
```

`check` exits zero (no errors), and the report shows Groceries at 380, the pool at 3500 and cash at 3880 — `3500 + 380 = 3880`, the invariant holding.

### Loading it into your own ledger

Add two lines and load your ledger as usual:

```beancount
plugin "beancount_envelope_budget.plugin"
2024-01-01 custom "fava-extension" "beancount_envelope_budget.fava_ext"
```

Validation errors then appear as ordinary Beancount errors (on Fava's errors page). By default an open envelope with no plan — no `monthly`, `goal`/`by` or `monthly` with `up-to` — warns (`W004`); set `require-plans=false` on the plugin line to silence it. Add `"resolved"` after the plugin path to also write each posting's resolved envelope to `envelope-resolved` metadata for BQL. The report has an **Envelopes** tab (the ledger grid), a **Monthly Reports** tab, which shows the cash and pool balances and the per-month top envelopes over the budget's whole history, newest month first, an **Overview** tab, which pivots spending into a long-horizon view — per-envelope or per-parent spend with each row's share of spending and of inflow, a cash-flow panel of droughts, runway and savings rate, and the on-budget accounts behind the Cash figure — a **Budget** tab, which sets envelope plan amounts in one table — monthly or yearly values, history fill buttons, and a live "left to assign" footer, saving ordinary `plan`/`unplan` directives when a write target is configured — and an **Envelope History** tab, which shows one envelope's whole ledger — plan changes, allocations, spending and close — with a running balance.

### Backfilling history

If you already have years of transactions, generate the allocations to match what you actually spent, then include the output:

```sh
uv run beancount-envelope-budget fund main.bean --from 2024-01 --to 2025-12 > envelope_backfill.bean
```

Add `include "envelope_backfill.bean"` to your ledger and re-run `check`.

### Planning envelopes

An envelope's **plan** is its `monthly`, `priority`, `goal` and `by` metadata. Set it on `open`, change it from a date with `plan`, or clear it with `unplan`:

```beancount
2024-01-01 custom "envelope" "open" "Mortgage"
  monthly: 2500.00
  priority: 1

2028-01-01 custom "envelope" "plan" "Mortgage"
  monthly: 2600.00                              ;; only monthly changes

2029-01-01 custom "envelope" "unplan" "Mortgage"  ;; stop funding, keep balance
```

`plan` takes the same metadata as `open` and changes only the fields it names, so `open` and `plan` resolve to the same plan. `monthly` may be a number or `"avgN"` — the average of the last N completed months of spending — so `"avg3"` tracks spending without a fixed figure. A plan funds an envelope one of three ways: `monthly` is the month's funding target, `monthly` with an `up-to` ceiling adds that amount each month but stops at a balance, or a `goal` with a `by` date is a one-shot savings goal. A `goal` is mutually exclusive with `monthly` and with `up-to`, and a `goal` needs a `by`. A plan that names only one half of a pair, or conflicts, is reported as `E010` rather than silently ignored. `unplan` stops `fund month --mode topup` funding the envelope while it keeps its balance.

An `up-to` envelope treats `monthly` as a per-month contribution allowance: each month `fund` adds up to that amount, but never past the ceiling. Once it is full the allowance goes unspent and funding stops; spending re-opens room, but only the current month's remaining allowance can refill it.

A goal envelope's **target** is the contributions it should have made to stay on schedule — its `goal`, grown linearly from the month the goal took effect to its `by` month, counting both ends. `fund month --mode topup` funds up to that target and reports `; OVERFUNDED <name>: ... above plan` when a reduced plan leaves the envelope above it; `suggest` prints the monthly pace to reach the goal on time. A goal is funded by cumulative contributions, so spending before `by` — even paying for the thing you saved for — never un-funds it. A `monthly` envelope is a flow: it is funded by the money assigned that month, so a month with no allocation reads as unfunded even when a balance carried in. See [`docs/funding.md`](docs/funding.md) for each plan shape and every figure.

## Commands

```sh
beancount-envelope-budget check  LEDGER [--json]
beancount-envelope-budget report LEDGER [--month YYYY-MM] [--months N] [--json]
beancount-envelope-budget explain LEDGER [--month YYYY-MM] [--envelope REGEX] [--json]
beancount-envelope-budget history LEDGER --envelope REGEX [--json]
beancount-envelope-budget suggest LEDGER [--window N] [--json]
beancount-envelope-budget fund backfill LEDGER --from YYYY-MM --to YYYY-MM [--mode actuals|overspend|copy] [--envelopes REGEX] [--force]
beancount-envelope-budget fund month LEDGER --mode topup [--date YYYY-MM-DD] [--reserve AMOUNT] [--strict]
beancount-envelope-budget fund month LEDGER --mode fully-fund [--available] [--date YYYY-MM-DD] [--reserve AMOUNT] [--strict]
beancount-envelope-budget fund month LEDGER --mode cleanup [--date YYYY-MM-DD] [--envelopes REGEX]
beancount-envelope-budget pin LEDGER --account REGEX [--through YYYY-MM-DD] [--apply]
beancount-envelope-budget consolidate LEDGER [--envelope REGEX] [--month YYYY-MM] [--apply]
beancount-envelope-budget clear LEDGER [--envelope REGEX] [--month YYYY-MM] [--apply]
```

- `check` exits non-zero on any error.
- `report` prints one table spanning one to three months: a row per envelope with allocated, activity and closing per month, plus the pool and cash rows; `--show-opening` adds the window's opening balance column to the left. Parent headings and envelopes are ordered alphabetically; a zero-padded number prefix (`01`, `02`, `10`) puts a name in a chosen place.
- `explain` shows how each planned envelope is evaluated for a month: the resolved `monthly` and the completed months an `avgN` averaged, the `up-to` ceiling formula, or the goal schedule, plus the funding target, the funded amount, the under/on/over verdict and the suggested top-up.
- `history` prints one envelope's whole history as a vertical ledger, grouped by month — its `open` and plan directives, every allocation, the postings that moved it and its `close`, each with the running balance. `--envelope` selects the envelope; the Fava report has an **Envelope History** tab that shows the same and links each line to its source.
- `fund` prints `allocate` directives to stdout (redirect them into a file you include); it never edits your ledger. `fund backfill` funds a month range — `actuals` (the default), `overspend` or `copy` — and skips months that already have an allocation. `fund month` funds a single month: `topup` funds envelopes up to their target in priority order from the pool and reports any envelope already above its target; `fully-fund` funds every envelope to its plan or its overspend, whichever is greater, and `--available` stops before the pool would go negative; `cleanup` releases any `up-to` envelope's balance above its ceiling back to the pool, so the month reads on plan again. These are the same actions the Fava report offers on each month heading.
- `pin` freezes the resolved envelope onto matching postings as metadata, so you can change an account's envelope afterwards without reclassifying history. It prints a diff by default; `--apply` edits the files in place.
- `consolidate` merges an envelope-month's several `allocate` directives into one, dated the last day of the month (or today, for the current month), so a history funded in several passes reads as one line. The net amount is unchanged, so balances, the pool and the invariant are unchanged. With no filter it walks the whole ledger; `--envelope` and `--month` narrow it. It prints a diff by default; `--apply` edits the files in place. The Fava report offers the same for one envelope-month or one month.
- `clear` deletes every `allocate` directive in a month, or matching an envelope, so the month can be funded again from scratch; the funds return to the pool. At least one of `--month` and `--envelope` is required, so a bare run cannot wipe the whole ledger. It prints a diff by default; `--apply` edits the files in place. The Fava report offers the same as **Clear this month** on a month heading, with a confirmation first.
- Commands that generate directives (`fund`, `allocate`, `plan`, `unplan`) print them, or append them with `--write`: a bare `--write` uses the file the ledger declares as `write` metadata on its `start` directive, and `--write FILE` names one explicitly. The Fava report's write target defaults to the same ledger declaration.

See `docs/cli.md` for the full reference and `beancount-envelope-budget --help`.

### Shell completion

Tab completion covers subcommands, flags, files and — on commands that name an envelope or account — the names from your ledger. Enable it by adding one line to your shell's startup file:

```sh
# bash
eval "$(register-python-argcomplete --shell bash beancount-envelope-budget)"

# zsh
autoload -U compinit && compinit
eval "$(register-python-argcomplete --shell zsh beancount-envelope-budget)"
```

In zsh, `compinit` must run before the `eval`, because the generated script registers itself with `compdef`, which `compinit` provides; `bashcompinit` is not needed and will silently fail to register. With the completion in place, plugins such as `fzf-tab` can fuzzy-match the candidates.

## Documentation

- [`docs/concepts.md`](docs/concepts.md) — the model, syntax, resolution rules and computation, written for users.
- [`docs/funding.md`](docs/funding.md) — the funding reference: each plan shape, its target, funded amount, status, ring fill and top-up.
- [`docs/cli.md`](docs/cli.md) — generated CLI reference.
- [`docs/schema.md`](docs/schema.md) — generated directive, metadata and reserved-value reference.
- [`docs/errors.md`](docs/errors.md) — generated error and warning reference.
- [`docs/style-guide.md`](docs/style-guide.md) — conventions for code and docs.
- [`docs/releasing.md`](docs/releasing.md) — how a release is tagged and published.
- [`docs/original_design.md`](docs/original_design.md) — the original design spec (historical).
- [`AGENTS.md`](AGENTS.md) — repository guide for AI agents.
- [`examples/household.bean`](examples/household.bean) — a complete example ledger that also runs as an integration test.

## Development

A change is complete when the gate passes:

```sh
uv run ruff format --check && uv run ruff check && uv run ty check && uv run pytest && uv run python scripts/docs.py --check && uv run python scripts/sample_ledger.py --check
```

`pytest` runs the doctests, enforces a coverage floor on the core, and the fixture ledgers double as tests. `scripts/benchmark.py` times the loader and the budget over a generated ledger at scale; `scripts/sample_ledger.py` produces it, and the gate keeps the committed instance current with `--check`.

### Releasing

The version comes from the git tag, so a release is a button: **Actions → Release → Run workflow**, choose a `patch`/`minor`/`major` bump and publish to TestPyPI or PyPI. See [`docs/releasing.md`](docs/releasing.md).

### Commit messages

Commits follow [Conventional Commits](https://www.conventionalcommits.org/). Use a type and an optional scope, a short imperative subject, and reference the issue with `(#N)`:

```
fix(topup): fund goal envelopes to their on-track target (#8)
docs: document the plan target and the monthly flow (#8)
```

Common types: `feat`, `fix`, `docs`, `test`, `refactor`, `chore`.

Release notes are generated from **merged pull requests**, so give each PR a descriptive title and a label (`enhancement`, `bug`, …) — they become the notes.
