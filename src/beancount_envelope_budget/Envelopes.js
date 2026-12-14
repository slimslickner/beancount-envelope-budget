// Opt-in editing for the Envelopes report.
//
// The server renders a plain `commit` form for every create action, prefilled
// with sensible fields. Without JavaScript those forms submit those fields
// directly. With it, this module asks the `source` endpoint to render the
// Beancount those fields describe, shows it in a small modal for editing, and
// posts the result to `commit` — so the ledger is still written by the server,
// through Fava's own file API, and the client talks to it through Fava's
// extension API (which builds the endpoint URLs correctly).
//
// A consolidate or clear form has no directive to edit, so this module submits
// it straight to `commit` and refreshes, giving it the same in-place reload a
// created allocation gets rather than a full page navigation. A clear is
// destructive, so it is confirmed first.

/** @type {{ init(): void, onPageLoad(): void, onExtensionPageLoad(ctx: unknown): void }} */
export default {
  init() {},
  onPageLoad() {},
  onExtensionPageLoad(ctx) {
    discard_stray_popovers();
    track_scroll();
    scroll_to_window();
    watch_month_strip();
    measure_sticky_heights();
    watch_sticky_heights();
    setup_collapse();
    setup_popovers();
    setup_budget();
    const api = ctx && ctx.api;
    if (!api) {
      return;
    }
    for (const form of document.querySelectorAll("form[data-create]")) {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        create(form, api);
      });
    }
    for (const form of document.querySelectorAll("form[data-consolidate]")) {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        submit_month_action(form, api, "Could not consolidate");
      });
    }
    for (const form of document.querySelectorAll("form[data-clear]")) {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        const message =
          "Clear this month's allocations?\n\n" +
          "This deletes the month's allocate directives and cannot be undone.";
        if (!window.confirm(message)) {
          return;
        }
        submit_month_action(form, api, "Could not clear allocations");
      });
    }
  },
};

// Remember the table's scroll position across reloads.
//
// Every navigation (the month links) and every edit reload swaps the page's
// contents in place, recreating the scroll box at the top. Its position lives
// in sessionStorage, keyed by path so it survives a month change but not a move
// to another report; the hook that Fava calls after each render restores it and
// keeps saving as the box scrolls.
const SCROLL_KEY = "beancount-envelope:scroll";

/** @returns {string} The sessionStorage key for the current report page. */
function store_key() {
  return `${SCROLL_KEY}:${window.location.pathname}`;
}

/** Restore the scroll box, then keep its position saved as it scrolls. */
function track_scroll() {
  const box = document.querySelector(".envelope-content");
  if (!box) {
    return;
  }
  let saved = null;
  try {
    saved = JSON.parse(sessionStorage.getItem(store_key()) || "null");
  } catch {
    saved = null;
  }
  if (saved) {
    box.scrollTop = saved.top;
    box.scrollLeft = saved.left;
  }
  let queued = false;
  box.addEventListener(
    "scroll",
    () => {
      if (queued) {
        return;
      }
      queued = true;
      requestAnimationFrame(() => {
        queued = false;
        try {
          sessionStorage.setItem(
            store_key(),
            JSON.stringify({ top: box.scrollTop, left: box.scrollLeft }),
          );
        } catch {
          // Storage can be unavailable (private mode); losing the position is fine.
        }
      });
    },
    { passive: true },
  );
}

// Remember which parent groups are collapsed across reloads.
//
// A month change (or any in-place reload) recreates the group toggles, so
// without this the collapsed state would reset on every navigation. The set of
// collapsed parents is kept in sessionStorage keyed by path, like the scroll
// position, so it survives a month change but not a move to another report.
// Groups are matched by their label text, not their id, since the id index
// shifts when a group is not visible in the chosen window.
const COLLAPSE_KEY = "beancount-envelope:collapsed";

/** @returns {string} The sessionStorage key for the current report page. */
function collapse_key() {
  return `${COLLAPSE_KEY}:${window.location.pathname}`;
}

/**
 * The parent name a group toggle belongs to.
 *
 * @param {Element} toggle
 * @returns {string | null}
 */
function group_name(toggle) {
  const label = toggle.closest("tr")?.querySelector("th label");
  return label ? label.textContent.trim() : null;
}

/** Restore the collapsed parents, then keep them saved as they change. */
function setup_collapse() {
  const all = document.querySelector(".envelope-collapse-all");
  const toggles = document.querySelectorAll(".envelope-toggle");
  let saved = { all: false, groups: [] };
  try {
    const raw = JSON.parse(sessionStorage.getItem(collapse_key()) || "null");
    if (raw) {
      saved = { all: !!raw.all, groups: raw.groups || [] };
    }
  } catch {
    saved = { all: false, groups: [] };
  }
  if (all instanceof HTMLInputElement) {
    all.checked = saved.all;
  }
  for (const toggle of toggles) {
    if (toggle instanceof HTMLInputElement) {
      const name = group_name(toggle);
      toggle.checked = name !== null && saved.groups.includes(name);
    }
  }
  const save = () => {
    const groups = [];
    for (const toggle of toggles) {
      if (toggle instanceof HTMLInputElement && toggle.checked) {
        const name = group_name(toggle);
        if (name !== null) {
          groups.push(name);
        }
      }
    }
    try {
      sessionStorage.setItem(
        collapse_key(),
        JSON.stringify({
          all: all instanceof HTMLInputElement && all.checked,
          groups,
        }),
      );
    } catch {
      // Storage can be unavailable (private mode); losing the state is fine.
    }
  };
  for (const toggle of toggles) {
    toggle.addEventListener("change", save);
  }
  if (all instanceof HTMLElement) {
    all.addEventListener("change", save);
  }
}

/**
 * Centre the visible window in the month strip.
 *
 * The strip lists the budget's whole history and is clipped to the nav's spare
 * width, so the months on show adapt to the screen. Sliding the strip itself
 * (rather than `scrollIntoView`) keeps the window in view without moving the
 * page. The browser clamps the scroll at the budget's first month, so near the
 * start the window rests against the left edge instead of centring.
 */
function scroll_to_window() {
  const strip = document.querySelector(".envelope-months");
  if (!(strip instanceof HTMLElement)) {
    return;
  }
  const active = strip.querySelectorAll(".envelope-month-visible");
  if (active.length === 0) {
    return;
  }
  const first = active[0].getBoundingClientRect();
  const last = active[active.length - 1].getBoundingClientRect();
  const strip_box = strip.getBoundingClientRect();
  const width = last.right - first.left;
  strip.scrollLeft +=
    first.left - strip_box.left - strip.clientWidth / 2 + width / 2;
}

// The observer that re-centres the month strip as its width changes. One per
// report, replaced on every reload; null when there is no strip to watch.
let month_strip_observer = null;

/**
 * Re-fit the month strip whenever the space it has to spare changes.
 *
 * A window resize or a sidebar collapse changes how many months fit, so the
 * window has to be re-centred rather than left where the previous width put it.
 */
function watch_month_strip() {
  const strip = document.querySelector(".envelope-months");
  if (month_strip_observer) {
    month_strip_observer.disconnect();
    month_strip_observer = null;
  }
  if (!(strip instanceof HTMLElement)) {
    return;
  }
  month_strip_observer = new ResizeObserver(() => {
    scroll_to_window();
  });
  month_strip_observer.observe(strip);
}

// The observer that re-measures the grid's sticky rows as their height changes.
let sticky_heights_observer = null;

/**
 * Pin the grid's sticky rows to the measured header height.
 *
 * The second header row and the parent headings stick below the first at a
 * fixed offset. The first row's real height depends on its content — the month
 * label, the status ring, the actions label, its border — so a hard-coded
 * offset is a pixel or so out and the rows show through the seam. Measure the
 * real heights and write them back as custom properties the sticky offsets
 * read (kept apart from the row height itself, so this cannot feed back into
 * the layout and loop).
 */
function measure_sticky_heights() {
  const report = document.querySelector(".envelope-report");
  const table = document.querySelector(".envelope-table");
  if (!(report instanceof HTMLElement) || !(table instanceof HTMLElement)) {
    return;
  }
  const rows = table.querySelectorAll("thead tr");
  const first = rows[0];
  if (!(first instanceof HTMLElement)) {
    return;
  }
  const first_height = first.getBoundingClientRect().height;
  report.style.setProperty("--envelope-header-first-height", `${first_height}px`);
  const second = rows[1];
  if (second instanceof HTMLElement) {
    const total = first_height + second.getBoundingClientRect().height;
    report.style.setProperty("--envelope-header-height", `${total}px`);
  }
}

/** Re-measure the sticky row heights whenever the table's size changes. */
function watch_sticky_heights() {
  const table = document.querySelector(".envelope-table");
  if (sticky_heights_observer) {
    sticky_heights_observer.disconnect();
    sticky_heights_observer = null;
  }
  if (!(table instanceof HTMLElement)) {
    return;
  }
  sticky_heights_observer = new ResizeObserver(() => {
    measure_sticky_heights();
  });
  sticky_heights_observer.observe(table);
}

// How much space to keep between a popover and the viewport edge, and between a
// popover and the cell that opened it, in pixels.
const POPOVER_MARGIN = 8;
const POPOVER_GAP = 4;
// Never shrink a popover below this before letting it scroll instead.
const POPOVER_MIN_WIDTH = 160;
const POPOVER_MIN_HEIGHT = 96;

// The toggle whose popover is currently open, and that popover, so it can be
// repositioned as the page or the report's scroll box moves. Null when closed.
let open_toggle = null;
let open_pop = null;

// Where a floated popover came from, so it can be put back on close. A popover
// is moved to the document body while open to escape the table cell's stacking
// context — a fixed element nested in a z-indexed cell is still painted under
// Fava's sidebar, however high its z-index.
const popover_home = new WeakMap();

// Window-level listeners are bound once; the report re-renders in place, so the
// per-cell listeners are re-added on each load but these must not pile up.
let popovers_bound = false;

/**
 * Size popovers to their content and keep them inside the viewport.
 *
 * The popovers are pure CSS — a hidden checkbox reveals them, and the stylesheet
 * anchors them to the cell. This is a progressive enhancement: on open it
 * measures the popover and the space around the cell, switches the popover to a
 * fixed overlay so the report's scroll box cannot clip it and Fava's sidebar
 * cannot cover it, and sizes it to the wider of its content and the available
 * space. Without JavaScript the popovers still open, anchored as before.
 */
function setup_popovers() {
  for (const toggle of document.querySelectorAll(".envelope-pop-toggle")) {
    toggle.addEventListener("change", () => {
      if (toggle.checked) {
        open_toggle = toggle;
        open_pop = popover_of(toggle);
        const host = toggle.closest(".envelope-pop-host");
        if (open_pop && host instanceof HTMLElement) {
          place_popover(host, open_pop);
        }
      } else if (open_toggle === toggle) {
        close_open_popover();
      }
    });
  }
  if (!popovers_bound) {
    popovers_bound = true;
    window.addEventListener("resize", place_open_popover);
    // Capture phase, so the report's own scroll box is caught as well as the page.
    window.addEventListener("scroll", place_open_popover, true);
  }
}

/**
 * The popover a toggle reveals, or null when the cell has none.
 *
 * @param {Element} toggle
 * @returns {HTMLElement | null}
 */
function popover_of(toggle) {
  const host = toggle.closest(".envelope-pop-host");
  const pop = host && host.querySelector(".envelope-pop, .envelope-detail");
  return pop instanceof HTMLElement ? pop : null;
}

/**
 * Wire the budget editor: live totals and the history fill buttons.
 *
 * The row inputs and the expected-income field drive a footer that the server
 * has already rendered; this only recalculates it as values are typed, so the
 * calculator works with or without a save. Every saved value is recomputed
 * server-side in Decimal, so this never decides what the ledger holds. A blank
 * row keeps the plan in force; an `avgN` value has no numeric figure here, so
 * it is shown as typed and left out of the running total.
 */
function setup_budget() {
  const form = document.querySelector("form[data-budget]");
  if (!(form instanceof HTMLFormElement)) {
    return;
  }
  const rows = [...form.querySelectorAll(".envelope-budget-row[data-row]")];
  const income = form.querySelector(".envelope-budget-income");
  const planned_out = form.querySelector(".envelope-budget-planned");
  const unplanned_out = form.querySelector(".envelope-budget-unplanned");
  const left_out = form.querySelector(".envelope-budget-left");
  const factor = Number.parseFloat(form.dataset.overFactor ?? "") || 1.5;

  const cents = (value) => {
    const number = Number.parseFloat(value);
    return Number.isFinite(number) ? Math.round(number * 100) : null;
  };

  // How an applied monthly amount reads against one trailing average:
  // "under" (below it), "over" (above but within the factor), "high" (this far
  // above it — over-committing), or null. An up-to allowance is expected above
  // spending while the fund fills, so it only ever reads "under".
  const coverage = (plan, average, allowance) => {
    if (plan === null || average === null) {
      return null;
    }
    if (plan < average) {
      return "under";
    }
    if (allowance) {
      return null;
    }
    return plan >= average * factor ? "high" : "over";
  };

  const paint = (cell, verdict, span) => {
    if (!(cell instanceof HTMLElement)) {
      return;
    }
    for (const name of ["under", "over", "high"]) {
      cell.classList.toggle(`envelope-budget-cover-${name}`, verdict === name);
    }
    if (verdict === null) {
      cell.removeAttribute("title");
      return;
    }
    const word =
      verdict === "under" ? "below" : verdict === "high" ? "well above" : "above";
    cell.title = `the plan is ${word} the ${span} average`;
  };

  const row_monthly = (row) => {
    const input = row.querySelector(".envelope-budget-value");
    const unit = row.querySelector("select[name^='unit_']");
    if (!(input instanceof HTMLInputElement)) {
      return null;
    }
    const raw = input.value.trim();
    if (!raw) {
      return { cents: null, text: "" };
    }
    if (/^avg\d+$/i.test(raw)) {
      return { cents: null, text: raw };
    }
    const amount = cents(raw);
    if (amount === null || amount < 0) {
      return { cents: null, text: "" };
    }
    if (unit instanceof HTMLSelectElement && unit.value === "yr") {
      const monthly = Math.round(amount / 12);
      return { cents: monthly, text: (monthly / 100).toFixed(2) };
    }
    return { cents: amount, text: (amount / 100).toFixed(2) };
  };

  const recalc = () => {
    let planned = 0;
    let unplanned = 0;
    for (const row of rows) {
      const goal = row.dataset.goal === "1";
      const current = cents(row.dataset.current ?? "");
      const contribution = cents(row.dataset.contribution ?? "");
      const monthly_out = row.querySelector(".envelope-budget-monthly");
      const change_out = row.querySelector(".envelope-budget-change");
      if (goal) {
        planned += contribution ?? 0;
        continue;
      }
      const resolved = row_monthly(row);
      const edited = Boolean(resolved && (resolved.cents !== null || resolved.text));
      let monthly = current;
      if (resolved && resolved.cents !== null) {
        monthly = resolved.cents;
      } else if (resolved && resolved.text) {
        monthly = null;
      }
      if (monthly_out instanceof HTMLElement) {
        monthly_out.textContent =
          monthly === null ? (resolved?.text ?? "") : cents_text(monthly);
      }
      if (change_out instanceof HTMLElement) {
        change_out.textContent =
          edited && monthly !== null ? cents_text(monthly - (current ?? 0)) : "";
      }
      const allowance = row.dataset.upTo === "1";
      const avg_cells = row.querySelectorAll(".envelope-budget-avg");
      paint(
        avg_cells[0],
        coverage(monthly, cents(row.dataset.avgShort ?? ""), allowance),
        "3-month",
      );
      paint(
        avg_cells[1],
        coverage(monthly, cents(row.dataset.avgLong ?? ""), allowance),
        "12-month",
      );
      planned += monthly ?? 0;
      if (row.dataset.hasPlan !== "1" && !edited) {
        unplanned += cents(row.dataset.avgLong ?? "") ?? 0;
      }
    }
    const income_cents = cents(
      income instanceof HTMLInputElement ? income.value : "",
    );
    const expected = income_cents ?? 0;
    const left = expected - planned - unplanned;
    if (planned_out instanceof HTMLElement) {
      planned_out.textContent = cents_text(planned);
    }
    if (unplanned_out instanceof HTMLElement) {
      unplanned_out.textContent = cents_text(unplanned);
    }
    if (left_out instanceof HTMLElement) {
      left_out.textContent = cents_text(left);
      left_out.classList.toggle("envelope-neg", left < 0);
    }
  };

  for (const input of form.querySelectorAll(".envelope-budget-value, .envelope-budget-income, select[name^='unit_']")) {
    input.addEventListener("input", recalc);
    input.addEventListener("change", recalc);
  }

  for (const row of rows) {
    for (const button of row.querySelectorAll(".envelope-budget-fill")) {
      button.addEventListener("click", () => {
        const which = button.dataset.fill === "12" ? "avgLong" : "avgShort";
        const value = row.dataset[which] ?? "";
        const input = row.querySelector(".envelope-budget-value");
        const unit = row.querySelector("select[name^='unit_']");
        if (input instanceof HTMLInputElement && value) {
          input.value = value;
          if (unit instanceof HTMLSelectElement) {
            unit.value = "mo";
          }
          recalc();
        }
      });
    }
  }

  const fill_all = form.querySelector(".envelope-budget-fill-all");
  if (fill_all instanceof HTMLElement) {
    fill_all.addEventListener("click", () => {
      for (const row of rows) {
        if (row.dataset.goal === "1" || row.dataset.hasPlan === "1") {
          continue;
        }
        const input = row.querySelector(".envelope-budget-value");
        if (input instanceof HTMLInputElement && !input.value.trim()) {
          const value = row.dataset.avgLong ?? "";
          if (value) {
            input.value = value;
          }
        }
      }
      recalc();
    });
  }

  recalc();
}

/**
 * Format a whole number of cents as a two-decimal string.
 *
 * @param {number} amount
 * @returns {string}
 */
function cents_text(amount) {
  return (amount / 100).toFixed(2);
}

/**
 * Reposition the open popover, if any, after a scroll or resize.
 *
 * A scroll inside the popover itself is ignored, so its own scrolling does not
 * make it re-measure and jitter.
 *
 * @param {Event} [event]
 */
function place_open_popover(event) {
  if (!open_toggle || !open_toggle.checked || !open_pop) {
    return;
  }
  const target = event && event.target;
  if (target instanceof Node && open_pop.contains(target)) {
    return;
  }
  const host = open_toggle.closest(".envelope-pop-host");
  if (host instanceof HTMLElement) {
    place_popover(host, open_pop);
  }
}

/**
 * Close and reset the open popover, if any.
 *
 * The toggle is unchecked as well as reset, so the popover hides at once rather
 * than snapping back to its CSS-anchored shape: the stylesheet reveals a
 * popover through its checked checkbox, so clearing the floating position alone
 * would show it again in the cell.
 */
function close_open_popover() {
  if (open_toggle) {
    open_toggle.checked = false;
  }
  if (open_pop) {
    reset_popover(open_pop);
  }
  open_pop = null;
  open_toggle = null;
}

/**
 * Remove popovers and modals a previous render left floating on the body.
 *
 * A popover is moved to the body while open (see :func:`float_popover`), but a
 * Fava reload replaces only the report's own content (`<article>`), not the
 * body. A popover still floated when the new content arrives is an orphan: its
 * checkbox and backdrop were in the replaced content, so it can no longer be
 * closed and would sit over the report. Clear it, along with an editor a reload
 * left open mid-edit. It runs on every page load, so it also covers reloads the
 * module did not trigger (Fava's watcher, the reload button, month navigation).
 */
function discard_stray_popovers() {
  for (const pop of document.body.querySelectorAll(".envelope-pop-floating")) {
    pop.remove();
  }
  for (const dialog of document.body.querySelectorAll(".envelope-edit-dialog")) {
    dialog.remove();
  }
  open_pop = null;
  open_toggle = null;
}

/**
 * Move a popover to the document body so nothing can clip or cover it.
 *
 * Its original place is remembered so :func:`reset_popover` can restore it.
 *
 * @param {HTMLElement} pop
 */
function float_popover(pop) {
  if (pop.parentNode === document.body) {
    return;
  }
  popover_home.set(pop, { parent: pop.parentNode, next: pop.nextSibling });
  pop.classList.add("envelope-pop-floating");
  // The stylesheet reveals the popover through the cell's checked checkbox; once
  // it is moved out of the cell, show it directly instead.
  pop.style.display = "block";
  document.body.append(pop);
}

/**
 * Place one popover relative to its cell, in the document.
 *
 * It is switched to `position: absolute` (via the floating class, so the
 * stylesheet anchors are cleared) and given an explicit left/top, width and
 * max-height, all within an 8px viewport margin. It grows from the side of the
 * cell with the most room, hanging below the cell when there is space and above
 * it when there is not. The width is the popover's measured content width,
 * capped by the room on the chosen side, so a ledger line is never wrapped —
 * only scrolled if it still cannot fit.
 *
 * Document coordinates (the cell's rect plus the page scroll) are used rather
 * than viewport coordinates, because a `position: fixed` popover drifts when a
 * page is pinch-zoomed: the fixed element stays in the layout viewport while
 * the cell is magnified with the visual viewport. An absolute element is part
 * of the document, so it magnifies and pans with its cell for free.
 *
 * @param {HTMLElement} host
 * @param {HTMLElement} pop
 */
function place_popover(host, pop) {
  const host_box = host.getBoundingClientRect();
  const scroll_x = window.scrollX;
  const scroll_y = window.scrollY;
  const viewport_width = document.documentElement.clientWidth || window.innerWidth;
  const viewport_height = document.documentElement.clientHeight || window.innerHeight;

  // Move it out of the cell and fix it in the document, then measure the
  // natural width: unclamped, at the origin, with the popover's own wrapping
  // rules (ledger lines stay on one line).
  float_popover(pop);
  pop.style.visibility = "hidden";
  pop.style.boxSizing = "border-box";
  pop.style.width = "max-content";
  pop.style.maxWidth = "none";
  pop.style.maxHeight = "none";
  pop.style.left = "0px";
  pop.style.top = "0px";
  pop.style.right = "auto";
  pop.style.bottom = "auto";
  const natural_width = pop.getBoundingClientRect().width;

  // The stylesheet's `min-width` keeps a comfortable floor; drop it here so the
  // measured width can shrink to fit a narrow side rather than overflow.
  pop.style.minWidth = "0px";

  const left_space = host_box.right - POPOVER_MARGIN;
  const right_space = viewport_width - host_box.left - POPOVER_MARGIN;
  // The month actions popover always hangs right-aligned under its header, so
  // every month's "actions" reads the same; the other popovers grow from the
  // side with more room, matching the stylesheet default (right) unless the
  // left has less room.
  const is_month = host.classList.contains("envelope-month-host");
  const grow_left = is_month || left_space >= right_space || natural_width > right_space;
  const available = Math.max(
    grow_left ? left_space : right_space,
    POPOVER_MIN_WIDTH,
  );
  const width = Math.min(natural_width, available);
  pop.style.width = `${width}px`;
  pop.style.maxWidth = `${available}px`;
  const left = grow_left
    ? host_box.right + scroll_x - width
    : host_box.left + scroll_x;
  pop.style.left = `${left}px`;
  pop.style.right = "auto";

  // Hang below the cell, or above it when there is not enough room below. The
  // popover's height is measured once its width and cap are set, so hanging
  // above can place its bottom at the cell's top edge.
  const below_space =
    viewport_height - (host_box.bottom + POPOVER_GAP) - POPOVER_MARGIN;
  const above_space = host_box.top - POPOVER_GAP - POPOVER_MARGIN;
  const below = below_space >= POPOVER_MIN_HEIGHT || below_space >= above_space;
  const room = Math.max(below ? below_space : above_space, POPOVER_MIN_HEIGHT);
  pop.style.maxHeight = `${room}px`;
  const height = pop.getBoundingClientRect().height;
  const top = below
    ? host_box.bottom + scroll_y + POPOVER_GAP
    : host_box.top + scroll_y - POPOVER_GAP - height;
  pop.style.top = `${Math.max(top, scroll_y + POPOVER_MARGIN)}px`;
  pop.style.bottom = "auto";
  pop.style.visibility = "";
}

/**
 * Undo :func:`place_popover`: clear its inline styles and return it to the cell.
 *
 * @param {HTMLElement | null} pop
 */
function reset_popover(pop) {
  if (!pop) {
    return;
  }
  for (const property of [
    "top",
    "right",
    "bottom",
    "left",
    "width",
    "min-width",
    "max-width",
    "max-height",
    "visibility",
    "box-sizing",
  ]) {
    pop.style.removeProperty(property);
  }
  pop.classList.remove("envelope-pop-floating");
  pop.style.removeProperty("display");
  const home = popover_home.get(pop);
  popover_home.delete(pop);
  if (home && home.parent) {
    if (home.next && home.next.parentNode === home.parent) {
      home.parent.insertBefore(pop, home.next);
    } else {
      home.parent.append(pop);
    }
  }
}

/**
 * Render a form's fields, edit the Beancount, and save it.
 *
 * @param {Element} form
 * @param {{ post(endpoint: string, body: FormData): Promise<any> }} api
 */
async function create(form, api) {
  if (!(form instanceof HTMLFormElement)) {
    return;
  }
  let preview;
  try {
    preview = await api.post("source", new FormData(form));
  } catch (error) {
    window.alert(`Could not prepare the entry:\n\n${describe(error)}`);
    return;
  }
  if (!preview || preview.error) {
    window.alert(`Could not prepare the entry:\n\n${preview?.error ?? "unknown error"}`);
    return;
  }
  const text = await edit_source(preview.source || "");
  if (text === null) {
    return;
  }
  const body = new FormData();
  body.append("source", text);
  body.append("format", "json");
  let result;
  try {
    result = await api.post("commit", body);
  } catch (error) {
    window.alert(`Could not save:\n\n${describe(error)}`);
    return;
  }
  if (result && result.error) {
    window.alert(`Could not save:\n\n${result.error}`);
    return;
  }
  // Close the popover the save came from before refreshing. The refresh swaps
  // only the report's content, not the body where an open popover floats, so a
  // popover left open would survive as an orphan that cannot be closed. Do this
  // only after a successful commit, so a failed save still leaves it open to
  // retry.
  close_open_popover();
  // We made the change, so refresh now rather than waiting for Fava's watcher to
  // notice it (up to five seconds, then only the yellow reload button when
  // auto-reload is off). The refresh's own request reloads the ledger first.
  refresh();
}

/**
 * Submit a month-level action form and refresh the report in place.
 *
 * Used by both the consolidate and clear forms. Unlike :func:`create` there is
 * no directive to preview or edit — the server only merges or deletes existing
 * ones — so this posts the form's own fields with `format=json` and then
 * refreshes, giving the same in-place reload a created allocation gets instead
 * of a full page navigation.
 *
 * @param {Element} form
 * @param {{ post(endpoint: string, body: FormData): Promise<any> }} api
 * @param {string} failure The prefix for an alert when the request fails.
 */
async function submit_month_action(form, api, failure) {
  if (!(form instanceof HTMLFormElement)) {
    return;
  }
  const body = new FormData(form);
  body.append("format", "json");
  let result;
  try {
    result = await api.post("commit", body);
  } catch (error) {
    window.alert(`${failure}:\n\n${describe(error)}`);
    return;
  }
  if (result && result.error) {
    window.alert(`${failure}:\n\n${result.error}`);
    return;
  }
  close_open_popover();
  refresh();
}

/**
 * Refresh the report the way Fava's yellow reload button does.
 *
 * The button's click handler is Fava's own `router.reload()`, which an
 * extension cannot call directly; clicking the button reaches the same code.
 * It is hidden until a change is detected, but a programmatic click fires its
 * handler regardless. `window.location.reload()` is the fallback if a future
 * Fava renames the button.
 */
function refresh() {
  const button = document.querySelector("button.reload-page");
  if (button instanceof HTMLElement) {
    button.click();
  } else {
    window.location.reload();
  }
}

/**
 * Describe an unknown thrown value.
 *
 * @param {unknown} error
 * @returns {string}
 */
function describe(error) {
  return error && typeof error === "object" && "message" in error
    ? String(error.message)
    : String(error);
}

/**
 * Show a modal editor and resolve with the text, or null when cancelled.
 *
 * @param {string} initial
 * @returns {Promise<string | null>}
 */
function edit_source(initial) {
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    dialog.className = "envelope-edit-dialog";

    const editor = document.createElement("textarea");
    editor.rows = 6;
    editor.spellcheck = false;
    editor.value = initial;

    const actions = document.createElement("div");
    actions.className = "envelope-edit-actions";
    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "Cancel";
    save.addEventListener("click", () => {
      dialog.close();
      resolve(editor.value);
    });
    cancel.addEventListener("click", () => {
      dialog.close();
      resolve(null);
    });
    actions.append(save, cancel);

    dialog.append(editor, actions);
    dialog.addEventListener("close", () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
    editor.focus();
    editor.setSelectionRange(editor.value.length, editor.value.length);
  });
}
