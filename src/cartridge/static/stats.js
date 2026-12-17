// The Stats sheet (spec 10): what the household plays most, and how the time splits across systems and devices.
// Plain lists with bars (no chart library); a bar's width is set through the style object, which the CSP allows
// (an inline style attribute would not be). Every game row is a button, so arrows reach it in TV mode.

import { getJSON } from "./api.js";
import { clear, el, openSheet } from "./dom.js";
import { deviceByName } from "./devices.js";
import { showSystem } from "./grid.js";
import { starsLabel } from "./stars.js";

const PERIODS = [
  ["7d", "7 days"],
  ["30d", "30 days"],
  ["all", "All time"],
];
const ui = {};
let onOpen = () => {};
let period = "30d";
let generation = 0;

export function initStats(elements, { open }) {
  Object.assign(ui, elements);
  onOpen = open;
  ui.period.replaceChildren(
    ...PERIODS.map(([key, label]) =>
      el("button", {
        type: "button",
        class: "chip",
        text: label,
        dataset: { period: key },
        "aria-pressed": String(key === period),
        on: { click: () => choosePeriod(key) },
      }),
    ),
  );
  ui.button.addEventListener("click", () => {
    openSheet(ui.dialog);
    refreshStats();
  });
}

function choosePeriod(key) {
  if (key === period) return;
  period = key;
  for (const chip of ui.period.children) chip.setAttribute("aria-pressed", String(chip.dataset.period === key));
  refreshStats();
}

/** Re-reads the stats for the chosen period; a live update calls it while the sheet is open. */
export async function refreshStats() {
  if (!ui.dialog.open) return;
  generation += 1;
  const mine = generation;
  let stats;
  try {
    stats = await getJSON(`/api/stats?period=${encodeURIComponent(period)}`);
  } catch (error) {
    if (mine === generation) ui.body.replaceChildren(el("p", { class: "error", text: error.message ?? "Couldn't load stats." }));
    return;
  }
  if (mine !== generation) return;
  render(stats);
}

// -- formatting ---------------------------------------------------------------------------------

/** "45 s", "12 min", "3 h 5 min": time played, never a clock. */
export function duration(seconds) {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest === 0 ? `${hours} h` : `${hours} h ${rest} min`;
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function when(iso) {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleDateString();
}

const deviceLabel = (name) => deviceByName(name)?.label ?? name;

// -- sections -----------------------------------------------------------------------------------

function render(stats) {
  clear(ui.body);
  const { totals } = stats;
  if (totals.sessions === 0) {
    ui.body.append(el("p", { class: "muted", text: "Nothing has been played in this period." }),
      librarySection(stats.library),
      ratingsSection(stats.ratings),
    );
    return;
  }
  ui.body.append(
    el("p", {
      class: "summary",
      text: `${duration(totals.seconds)} played across ${plural(totals.sessions, "session", "sessions")} of ${plural(totals.games, "game", "games")}.`,
    }),
    section("Most played by time", stats.most_time, (g) => duration(g.seconds), (g) => g.seconds),
    section("Most played by sessions", stats.most_sessions, (g) => plural(g.sessions, "session", "sessions"), (g) => g.sessions),
    slices("Time by system", stats.systems, (s) => s.name),
    slices("Time by device", stats.devices, (d) => d.label),
    sessions(stats.recent),
    librarySection(stats.library),
    ratingsSection(stats.ratings),
  );
}

function block(heading, ...children) {
  return el("section", { class: "stats-block" }, el("h3", { text: heading }), ...children);
}

/** A bar as wide as `value` is of `max`. */
function bar(value, max) {
  const fill = el("span", { class: "fill" });
  fill.style.width = `${max > 0 ? Math.max(2, Math.round((value / max) * 100)) : 0}%`;
  return el("span", { class: "bar", "aria-hidden": "true" }, fill);
}

/** A game row: a button when the game is in the catalog (it opens its sheet), plain text when nothing matched. */
function row({ game, version, title, sub, value, share }) {
  const body = [
    el("span", { class: "stat-name", text: title }),
    el("span", { class: "stat-value", text: value }),
    share ?? null,
    sub ? el("span", { class: "stat-sub", text: sub }) : null,
  ];
  if (!game) return el("li", {}, el("div", { class: "stat-row" }, ...body));
  return el("li", {}, el("button", { type: "button", class: "stat-row", on: { click: () => open(game, version) } }, ...body));
}

async function open(game, version) {
  try {
    onOpen(await getJSON(`/api/games/${encodeURIComponent(game)}`), version);
  } catch {
    // The game left the catalog; the list refreshes with the next live update.
  }
}

function section(heading, games, label, measure) {
  const max = Math.max(0, ...games.map(measure));
  return block(
    heading,
    el(
      "ol",
      { class: "stat-list" },
      games.map((g) =>
        row({
          game: g.game,
          version: g.last_game,
          title: g.title,
          sub: `${g.system_name}, last played ${when(g.last_played)}`,
          value: label(g),
          share: bar(measure(g), max),
        }),
      ),
    ),
  );
}

function slices(heading, items, name) {
  const max = Math.max(0, ...items.map((i) => i.seconds));
  return block(
    heading,
    el(
      "ul",
      { class: "stat-list" },
      items.map((i) =>
        row({
          title: name(i),
          value: duration(i.seconds),
          sub: plural(i.sessions, "session", "sessions"),
          share: bar(i.seconds, max),
        }),
      ),
    ),
  );
}

function sessions(items) {
  return block(
    "Last sessions",
    el(
      "ul",
      { class: "stat-list" },
      items.map((s) =>
        row({
          game: s.game,
          version: s.game,
          title: s.title,
          value: s.ended_at ? duration(s.seconds) : "playing now",
          sub: `${deviceLabel(s.device)}, ${when(s.started_at)}`,
        }),
      ),
    ),
  );
}

// -- the Library section (spec 10): the whole library, whatever the period ---------------------

/** One figure of the totals row: a number and what it counts. */
function figure(value, label) {
  return el("div", { class: "figure" }, el("span", { class: "figure-value", text: String(value) }), el("span", { class: "figure-label", text: label }));
}

/** A system row opens that system's grid, so it is a button (arrows reach it in TV mode). */
function systemRow(system, max) {
  const sub = `${plural(system.versions, "version", "versions")}, ${system.played} played, ${plural(system.favorites, "favorite", "favorites")}`;
  return el(
    "li",
    {},
    el(
      "button",
      { type: "button", class: "stat-row", dataset: { system: system.id }, on: { click: () => openSystem(system.id) } },
      el("span", { class: "stat-name", text: system.name }),
      el("span", { class: "stat-value", text: plural(system.games, "game", "games") }),
      bar(system.games, max),
      el("span", { class: "stat-sub", text: sub }),
    ),
  );
}

/** Closes the sheet, then opens the grid: after the close, so the focus the sheet hands back doesn't undo the grid's. */
function openSystem(id) {
  ui.dialog.addEventListener("close", () => showSystem(id), { once: true });
  ui.dialog.close();
}

function deviceRow(device) {
  const synced = device.last_good_sync_at ? `last synced ${when(device.last_good_sync_at)}` : "not synced yet";
  return el(
    "li",
    {},
    el(
      "div",
      { class: "stat-row" },
      el("span", { class: "stat-name", text: device.label }),
      el("span", { class: "stat-value", text: plural(device.games, "game", "games") }),
      el("span", { class: "stat-sub", text: `${device.only_here} only here, ${synced}` }),
    ),
  );
}

function coversText(covers) {
  const parts = [
    `${covers.found} found`,
    `${covers.uploaded} uploaded`,
    `${covers.generated} generated`,
    `${covers.not_looked_up} not yet looked up`,
  ];
  return `Covers: ${parts.join(", ")}.`;
}

function librarySection(library) {
  const { totals } = library;
  const max = Math.max(0, ...library.systems.map((s) => s.games));
  return block(
    "Library",
    el("p", { class: "muted", text: "All of it, whatever the period above." }),
    el(
      "div",
      { class: "figures" },
      figure(totals.systems, totals.systems === 1 ? "system" : "systems"),
      figure(totals.games, totals.games === 1 ? "game" : "games"),
      figure(totals.versions, totals.versions === 1 ? "version" : "versions"),
      figure(totals.favorites, totals.favorites === 1 ? "favorite" : "favorites"),
      figure(totals.played, "played"),
      figure(totals.never_played, "never played"),
    ),
    el("h4", { text: "By system" }),
    el("ul", { class: "stat-list" }, library.systems.map((s) => systemRow(s, max))),
    el("h4", { text: "By device" }),
    el("ul", { class: "stat-list" }, library.devices.map(deviceRow)),
    el("p", { class: "muted", text: coversText(library.covers) }),
  );
}

// -- the Ratings section (spec 10): what the household rated, whatever the period -------------------

/** An average to at most two decimals: 4.5, 4.17. */
const averageText = (average) => String(Number(average.toFixed(2)));

/** Tiles at each half star as plain bars, the best first. */
function spread(counts) {
  const max = Math.max(0, ...counts.map((c) => c.count));
  return el(
    "ul",
    { class: "stat-list" },
    [...counts].reverse().map((c) => row({ title: starsLabel(c.stars), value: String(c.count), share: c.count > 0 ? bar(c.count, max) : bar(0, 0) })),
  );
}

/** A rated game opens its sheet; `sub` says what else about it is worth seeing here. */
function ratedRow(game, sub) {
  return row({ game: game.game, version: game.game, title: game.title, value: starsLabel(game.stars), sub });
}

function ratingsSection(ratings) {
  if (ratings.rated === 0) {
    return block(
      "Ratings",
      el("p", { class: "muted", text: "Nothing is rated yet. Rate a game from its sheet to see it here." }),
    );
  }
  const played = (g) => (g.seconds > 0 ? `${duration(g.seconds)} played` : "not played");
  return block(
    "Ratings",
    el("p", { class: "muted", text: "All of it, whatever the period above." }),
    el(
      "div",
      { class: "figures" },
      figure(ratings.rated, ratings.rated === 1 ? "game rated" : "games rated"),
      figure(averageText(ratings.average), "average, of 5 stars"),
    ),
    el("h4", { text: "How they are rated" }),
    spread(ratings.counts),
    el("h4", { text: "Top rated" }),
    el("ol", { class: "stat-list" }, ratings.top.map((g) => ratedRow(g, `${g.system_name}, ${played(g)}`))),
    el("h4", { text: "By system" }),
    el(
      "ul",
      { class: "stat-list" },
      ratings.systems.map((s) =>
        row({ title: s.name, value: `${averageText(s.average)} average`, sub: `${s.rated} rated` }),
      ),
    ),
    el("h4", { text: "Rated four stars or more and not played in 90 days" }),
    ratings.revisit.length === 0
      ? el("p", { class: "muted", text: "Nothing to go back to: every game you rated highly has been played lately." })
      : el(
          "ul",
          { class: "stat-list" },
          ratings.revisit.map((g) =>
            ratedRow(g, g.last_played ? `${g.system_name}, last played ${when(g.last_played)}` : `${g.system_name}, never played`),
          ),
        ),
  );
}
