// Filter chips, search, the box-art grid with infinite scroll, and its empty states (spec 10).

import { getJSON } from "./api.js";
import { coverFrame, dropCovers, setCover } from "./covers.js";
import { bus, clear, el, emit, toast } from "./dom.js";
import { deviceByName, getDevices, getSelected, syncNow, usable } from "./devices.js";
import { ratingBadge } from "./stars.js";

const PAGE_SIZE = 120;
const MAX_LIMIT = 500; // the server caps a page here
const SEARCH_DELAY_MS = 250;
const README_URL = "https://github.com/SDNick484/cartridge#readme";
export const REASONS = { not_on_device: "not on this device", core_missing: "core not installed" };

const ui = {};
let remote = false;
let synced = true;
let onOpen = () => {};
let view = "all"; // all | favorites | recent | others | system:<id>
let fromOthers = false; // a system:<id> view that was opened from the Others page (its chip stays Others)
let systems = []; // /api/systems: the pinned ones first, in ribbon order
let query = "";
let onlyDevice = true;
// The narrowing controls in #filters (the device toggle, Favorites only, Played, and the metadata chips). Favorites
// only and Played are kept while moving between views; the metadata chips belong to one system and are released when
// the view changes. `setNarrowing` is the one place their state is written and drawn, and `narrowingParams` the one
// that sends it. A control that would say nothing on a view (Favorites only on Favorites, either on Recently played,
// the metadata chips anywhere but a system) is hidden.
// played: "" (all) | "yes" | "no"; each metadata one: null (any) or a value from /api/facets.
const narrow = { favorites: false, played: "", genre: null, players: null, decade: null, board: null };
const SHOWN = {
  favorites: () => !["favorites", "recent", "others"].includes(view),
  played: () => !["recent", "others"].includes(view),
  facets: () => view.startsWith("system:"),
};
// The metadata chips (spec 10): [key in /api/facets, the list's parameter, the row's name]. Boards only on Arcade.
const FACETS = [
  ["genres", "genre", "Genre"],
  ["players", "players", "Players"],
  ["decades", "decade", "Decade"],
  ["boards", "board", "Board"],
];
const FACET_PARAMS = FACETS.map(([, param]) => param);
let facets = null; // the last /api/facets answer for the view on screen
let count = 0;
let total = null;
let loading = false;
let generation = 0;
let observer = null;
let searchTimer = null;

export function initGrid(elements, { isRemote, hasSynced, open }) {
  Object.assign(ui, elements);
  remote = isRemote;
  synced = hasSynced;
  onOpen = open;
  ui.onlyBox.addEventListener("change", () => {
    onlyDevice = ui.onlyBox.checked;
    reload();
  });
  ui.favBox.addEventListener("change", () => setNarrowing({ favorites: ui.favBox.checked }));
  ui.playedWrap.addEventListener("click", (event) => {
    const button = event.target.closest("[data-played]");
    if (button && button.dataset.played !== narrow.played) setNarrowing({ played: button.dataset.played });
  });
  ui.surprise.addEventListener("click", surprise);
  ui.back.addEventListener("click", backToOthers);
  ui.search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      query = ui.search.value.trim();
      if (query && view === "others") setView("all"); // a search covers the whole library, not the list of systems
      reload();
    }, SEARCH_DELAY_MS);
  });
  observer = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && loadMore(), {
    rootMargin: "600px",
  });
  // Not observed yet: loadMore observes the sentinel after each page, so only reload() asks for the first one.
  bus.addEventListener("selection-changed", () => {
    renderToggle();
    reload();
  });
  bus.addEventListener("devices-changed", renderToggle);
  bus.addEventListener("favorite-changed", () => {
    if (view === "favorites" || narrowing().favorites) refresh();
  });
  bus.addEventListener("cover-changed", (event) => showCover(event.detail));
  bus.addEventListener("rating-changed", (event) => showRating(event.detail));
  renderToggle();
}

/** Returns true when the catalog went from never-synced to synced (the empty state is stale). */
export function setSynced(value) {
  const flipped = value && !synced;
  synced = value;
  return flipped;
}

export async function loadChips() {
  try {
    systems = await getJSON("/api/systems");
  } catch {
    systems = []; // The grid still works without system chips.
  }
  const others = systems.some((s) => !s.pinned);
  const chips = [
    ["all", "A–Z"],
    ["favorites", "Favorites"],
    ["recent", "Recently played"],
    ...systems.filter((s) => s.pinned).map((s) => [`system:${s.id}`, s.name, s.icon_url]),
    ...(others ? [["others", "Others"]] : []),
  ];
  ui.chips.replaceChildren(...chips.map(([key, label, icon]) => makeChip(key, label, icon)), editRibbonButton());
}

/** The control that opens the ribbon editor (ribbon.js listens for it); LAN app only, since the remote one is read-only. */
function editRibbonButton() {
  if (remote) return null;
  return el("button", { type: "button", class: "btn edit-ribbon", text: "Edit ribbon", on: { click: () => emit("edit-ribbon") } });
}

/** The ribbon changed (saved here, or in another browser): draw its chips again and reload what the view shows. */
export async function reloadRibbon() {
  await loadChips();
  reload();
}

/**
 * A system's picture, before its name. Decorative (alt is empty: the name is read once), at a fixed size set in
 * CSS so nothing shifts as it loads. A bundled icon is a white outline that the pressed chip darkens; a custom
 * picture is shown as it is.
 */
function makeIcon(url) {
  if (!url) return null;
  return el("img", { class: url.startsWith("/static/icons/") ? "sys-icon bundled" : "sys-icon", src: url, alt: "" });
}

/** One ribbon chip: the view it chooses is its `key`. A system chip has its icon before the name. */
function makeChip(key, label, icon) {
  return el(
    "button",
    {
      type: "button",
      class: "chip",
      dataset: { key },
      "aria-pressed": String(key === activeKey()),
      on: { click: () => chooseView(key) },
    },
    makeIcon(icon),
    el("span", { text: label }),
  );
}

/** One card on the Others page: a system that is not on the ribbon. */
function makeCard(system) {
  return el(
    "button",
    { type: "button", class: "system-card", dataset: { system: system.id }, on: { click: () => openFromOthers(system) } },
    el("span", { class: "card-head" }, makeIcon(system.icon_url), el("span", { class: "card-name", text: system.name })),
    system.manufacturer ? el("span", { class: "card-sub", text: system.manufacturer }) : null,
    el("span", { class: "card-sub", text: `${system.game_count} ${system.game_count === 1 ? "game" : "games"}` }),
    el("span", { class: "card-sub", text: `id ${system.id}` }), // what RIBBON_SYSTEMS takes
  );
}

/** The chip that shows as pressed: a system opened from the Others page keeps Others lit. */
const activeKey = () => (fromOthers && view.startsWith("system:") ? "others" : view);

function setView(key, viaOthers = false) {
  if (key !== view) {
    for (const param of FACET_PARAMS) narrow[param] = null; // another system's values mean nothing here
    facets = null;
  }
  view = key;
  fromOthers = viaOthers;
  const active = activeKey();
  for (const chip of ui.chips.querySelectorAll("[data-key]")) chip.setAttribute("aria-pressed", String(chip.dataset.key === active));
}

function chooseView(key) {
  if (key === activeKey()) {
    if (key === "all") return;
    key = "all"; // a pressed chip releases when pressed again
  }
  setView(key);
  reload();
}

function openFromOthers(system) {
  setView(`system:${system.id}`, true);
  reload();
  ui.back.focus();
}

/**
 * Opens a system's grid from outside the grid (a Library row on the Stats sheet). The search and the Favorites and
 * Played narrowing are cleared first, so the grid shows the whole system the row counted. A system that is not on the
 * ribbon opens as it does from the Others page.
 */
export function showSystem(id) {
  const system = systems.find((s) => s.id === id);
  query = "";
  ui.search.value = "";
  setView(`system:${id}`, !system?.pinned);
  setNarrowing({ favorites: false, played: "" }); // draws the controls and reloads
  if (!system?.pinned) ui.back.focus();
}

function backToOthers() {
  const id = view.slice("system:".length);
  setView("others");
  reload();
  [...ui.others.querySelectorAll(".system-card")].find((card) => card.dataset.system === id)?.focus();
}

/** The Others page, or the heading with Back over a system opened from it; neither on any other view. */
function renderOthersChrome() {
  const page = view === "others";
  const system = fromOthers ? systems.find((s) => `system:${s.id}` === view) : null;
  ui.others.hidden = !page;
  ui.head.hidden = !system;
  ui.grid.hidden = page;
  if (page) {
    const cards = systems.filter((s) => !s.pinned).map(makeCard);
    ui.others.replaceChildren(
      el("div", { class: "others-head" }, el("h2", { text: "Other systems" }), editRibbonButton()),
      cards.length
        ? el("div", { class: "system-cards" }, ...cards)
        : el("p", { class: "muted", text: "Every system is on the ribbon." }),
    );
  }
  if (system) ui.title.textContent = system.name;
}

/** What narrows the grid right now: the controls that are showing and set. */
function narrowing() {
  const out = {
    favorites: SHOWN.favorites() && narrow.favorites,
    played: SHOWN.played() ? narrow.played : "",
  };
  for (const param of FACET_PARAMS) out[param] = SHOWN.facets() ? narrow[param] : null;
  return out;
}

const facetSet = (state) => FACET_PARAMS.some((param) => state[param] !== null);
const onArcade = () => view.toLowerCase() === "system:arcade";

/** Writes a change to the narrowing state (if any), draws the controls for the current view and reloads on a change. */
function setNarrowing(patch = {}) {
  const changed = Object.keys(patch).length > 0;
  Object.assign(narrow, patch);
  ui.favWrap.hidden = !SHOWN.favorites();
  ui.favBox.checked = narrow.favorites;
  ui.playedWrap.hidden = !SHOWN.played();
  for (const button of ui.playedWrap.querySelectorAll("[data-played]")) {
    button.setAttribute("aria-pressed", String(button.dataset.played === narrow.played));
  }
  renderFacets();
  if (changed) reload();
}

/** Adds the narrowing controls' parameters to a list or pick request. */
function narrowingParams(params) {
  const state = narrowing();
  if (state.favorites) params.set("favorites", "1");
  if (state.played) params.set("played", state.played);
  for (const param of FACET_PARAMS) if (state[param] !== null) params.set(param, state[param]);
}

/**
 * The metadata chips: one row per kind that has values on this system (a pressed value always shows, even when
 * nothing is left under the other filters), each chip a value and its tile count. Pressing a chip narrows the grid;
 * pressing it again releases it. The rows are redrawn on every load, so a focused chip gets focus back by its value.
 */
function renderFacets() {
  const rows = [];
  if (SHOWN.facets() && facets) {
    for (const [key, param, name] of FACETS) {
      if (param === "board" && !onArcade()) continue;
      const values = [...(facets[key] ?? [])];
      const pressed = narrow[param];
      if (pressed !== null && !values.some((v) => v.value === pressed)) values.unshift({ value: pressed, label: pressed, count: 0 });
      if (values.length === 0) continue;
      rows.push(
        el(
          "div",
          { class: "facet", role: "group", "aria-label": name, dataset: { facet: param } },
          el("span", { class: "facet-name", text: name }),
          el("div", { class: "facet-chips" }, ...values.map((v) => facetChip(param, v, v.value === pressed))),
        ),
      );
    }
  }
  const focused = ui.facets.contains(document.activeElement) ? document.activeElement.dataset : null;
  ui.facets.replaceChildren(...rows);
  ui.facets.hidden = rows.length === 0;
  if (focused) {
    const again = [...ui.facets.querySelectorAll(".facet-chip")].find(
      (chip) => chip.dataset.param === focused.param && chip.dataset.value === focused.value,
    );
    (again ?? ui.facets.querySelector(".facet-chip"))?.focus();
  }
}

function facetChip(param, value, pressed) {
  return el(
    "button",
    {
      type: "button",
      class: "chip facet-chip",
      dataset: { param, value: value.value },
      "aria-pressed": String(pressed),
      on: { click: () => setNarrowing({ [param]: pressed ? null : value.value }) },
    },
    el("span", { text: value.label }),
    el("span", { class: "facet-count", text: String(value.count) }),
  );
}

/** Reads the metadata chips for what the grid shows now (a system view only); a newer load wins. */
async function loadFacets() {
  if (!SHOWN.facets()) {
    facets = null;
    renderFacets();
    return;
  }
  const mine = generation;
  let found;
  try {
    found = await getJSON(`/api/facets?${filterParams()}`);
  } catch {
    return; // the chips stay as they were; the grid still works without them
  }
  if (mine !== generation) return;
  facets = found;
  renderFacets();
}

function renderToggle() {
  const device = getSelected();
  ui.onlyWrap.hidden = !device;
  if (device) ui.onlyText.textContent = `Only games for ${device.label}`;
  ui.onlyBox.checked = onlyDevice;
}

// -- loading ------------------------------------------------------------------------------------

export const showingRecent = () => view === "recent";

export function reload() {
  generation += 1;
  count = 0;
  total = null;
  loading = false;
  dropCovers(ui.grid);
  clear(ui.grid);
  clear(ui.empty);
  ui.empty.hidden = true;
  const state = narrowing();
  // The home view: the Continue playing row shows, unless a filter or a search is on.
  emit("grid-reloaded", { plain: view === "all" && !query && !state.favorites && !state.played && !facetSet(state) });
  setNarrowing();
  renderOthersChrome();
  loadMore();
  loadFacets();
}

/**
 * The filter the list and the random pick share: the view's system or favorites, the search, the device, and the
 * narrowing controls.
 * The home grid (all games, no search) lists only the ribbon's systems; every other view covers the library.
 */
function filterParams() {
  const params = new URLSearchParams();
  if (view.startsWith("system:")) params.set("system", view.slice("system:".length));
  if (view === "favorites") params.set("favorites", "1");
  if (view === "all" && !query) params.set("pinned", "1");
  if (query) params.set("q", query);
  const device = getSelected();
  if (device) {
    params.set("device", device.name);
    params.set("only_device", onlyDevice ? "1" : "0");
  }
  narrowingParams(params);
  return params;
}

function gamesPath(offset, limit) {
  const params = filterParams();
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return `/api/games?${params}`;
}

/** A version of the tile that is playable on the chosen device when the tile's own is not, else null. */
function playableVersion(game) {
  const device = getSelected();
  if (!device || !onlyDevice || !Array.isArray(game.variants)) return null;
  const ready = (v) => Boolean(v.devices[device.name]?.available);
  if (game.variants.length === 0 || ready(game.variants[0])) return null;
  return game.variants.find(ready)?.id ?? null;
}

let surprising = false;

/**
 * Surprise me: opens the sheet of a random game from what is on screen (spec 7.4, 10). It never launches.
 * Recently played has no filter route, so it picks from the tiles shown there.
 */
export async function surprise() {
  if (surprising) return;
  surprising = true;
  try {
    let game;
    let preferred = null;
    if (view === "recent") {
      const games = await recentGames();
      if (games.length === 0) throw new Error("Nothing has been played yet, so there is nothing to pick from.");
      game = games[Math.floor(Math.random() * games.length)];
      preferred = game.recent.game;
    } else {
      game = await getJSON(`/api/games/random?${filterParams()}`);
      preferred = playableVersion(game);
    }
    onOpen(game, preferred, { viaSurprise: true });
  } catch (error) {
    toast(error.message ?? "Couldn't pick a game; try again in a moment.");
  } finally {
    surprising = false;
  }
}

/**
 * The recently played list is small and unpaged: resolve each entry to a game and show them all. Two versions
 * of one game are one tile, the newest one played; its sheet opens on that version.
 */
async function recentGames() {
  const device = getSelected();
  const rows = await getJSON("/api/recent");
  const seen = new Set();
  const picked = [];
  for (const row of rows) {
    if (!row.game || seen.has(row.game)) continue;
    if (device && onlyDevice && row.device !== device.name) continue;
    seen.add(row.game);
    picked.push(row);
  }
  const games = await Promise.all(
    picked.map((row) =>
      getJSON(`/api/games/${encodeURIComponent(row.game)}`)
        .then((game) => ({ ...game, recent: row }))
        .catch(() => null),
    ),
  );
  const needle = query.toLowerCase();
  const tiles = new Set();
  return games.filter((g) => {
    if (!g || tiles.has(g.id) || !g.title.toLowerCase().includes(needle)) return false;
    tiles.add(g.id);
    return true;
  });
}

/**
 * Re-reads what is already on screen (at least one page) and swaps it in place, so a live update keeps the
 * scroll position and puts focus back on the same tile, or the one now at its position.
 */
export async function refresh() {
  if (view === "others") return; // a list of systems: nothing on it changes with the games
  generation += 1;
  const mine = generation;
  loading = false;
  let games;
  let all;
  try {
    if (view === "recent") {
      games = await recentGames();
      all = games.length;
    } else {
      const page = await getJSON(gamesPath(0, Math.min(Math.max(count, PAGE_SIZE), MAX_LIMIT)));
      games = page.games;
      all = page.total;
    }
  } catch {
    return; // keep what is shown; the next event or reload tries again
  }
  if (mine !== generation) return;
  const focused = document.activeElement;
  const tiles = [...ui.grid.children];
  const focusId = tiles.includes(focused) ? focused.dataset.id : null;
  const focusAt = tiles.indexOf(focused);
  const drawn = dropCovers(ui.grid);
  ui.grid.replaceChildren(...games.map((game) => tile(game, drawn)));
  count = games.length;
  total = all;
  ui.empty.hidden = true;
  if (count === 0) showEmpty();
  if (focusId !== null && count > 0) {
    const same = [...ui.grid.children].find((t) => t.dataset.id === focusId);
    (same ?? ui.grid.children[Math.min(focusAt, count - 1)]).focus();
  }
  observer.unobserve(ui.sentinel);
  observer.observe(ui.sentinel);
}

async function loadMore() {
  if (view === "others" || loading || (total !== null && count >= total)) return;
  loading = true;
  const mine = generation;
  let games;
  try {
    if (view === "recent") {
      games = await recentGames();
      total = games.length;
    } else {
      const page = await getJSON(gamesPath(count, PAGE_SIZE));
      games = page.games;
      total = page.total;
    }
  } catch (error) {
    if (mine !== generation) return;
    loading = false;
    showMessage("Couldn't load games", error.message ?? "Try again in a moment.");
    return;
  }
  if (mine !== generation) return; // a newer filter replaced this request
  loading = false;
  count += games.length;
  ui.grid.append(...games.map((game) => tile(game)));
  if (count === 0) showEmpty();
  if (games.length === 0) total = count; // never loop on an empty page
  observer.unobserve(ui.sentinel); // re-observing fires again if the sentinel is still in view
  observer.observe(ui.sentinel);
}

// -- tiles and empty states ---------------------------------------------------------------------

export function unavailableReason(game) {
  const device = getSelected();
  if (!device) return null;
  const entry = game.devices[device.name];
  if (!entry) return REASONS.not_on_device;
  if (entry.available) return null;
  return REASONS[entry.reason] ?? "not available";
}

const tileArt = (game) => game.art_url ?? `/art/${encodeURIComponent(game.id)}`;

/** A cover was uploaded or removed in the sheet: its tile shows the game's new art_url without a reload. */
function showCover(game) {
  for (const node of ui.grid.querySelectorAll(".tile")) {
    const img = node.dataset.id === game.id ? node.querySelector(".frame img") : null;
    if (img) setCover(img, tileArt(game));
  }
}

/** A game was rated or cleared in the sheet: its tile shows the stars under the title (or none) without a reload. */
function showRating(game) {
  for (const node of ui.grid.querySelectorAll(".tile")) {
    if (node.dataset.id !== game.id) continue;
    node.querySelector(".tile-rating")?.remove();
    if (node._game) node._game.rating = game.rating; // the sheet this tile opens starts from the new stars
    if (game.rating != null) node.querySelector(".tile-title").after(ratingBadge(game.rating));
  }
}

const versionCount = (game) => (Array.isArray(game.variants) ? game.variants.length : 1);

function tile(game, drawn) {
  const reason = unavailableReason(game);
  const node = el(
    "button",
    {
      type: "button",
      class: reason ? "tile unavailable" : "tile",
      dataset: { id: game.id },
      on: { click: () => onOpen(game, game.recent ? game.recent.game : null) },
    },
    coverFrame(tileArt(game), drawn),
    el("span", { class: "tile-title", text: game.title }),
    game.rating != null ? ratingBadge(game.rating) : null,
    el("span", { class: "tile-sub", text: game.system_name }),
    versionCount(game) > 1 ? el("span", { class: "tile-versions", text: `${versionCount(game)} versions` }) : null,
    game.recent ? el("span", { class: "tile-sub", text: recentLine(game.recent) }) : null,
    reason ? el("span", { class: "tile-reason", text: reason }) : null,
  );
  node._game = game;
  return node;
}

/** Which device it was played on (spec 7.2), and how stale that device's history is when it is offline. */
function recentLine(row) {
  const device = deviceByName(row.device);
  const tag = device ? device.label : row.device;
  if (!row.as_of) return tag;
  const at = new Date(row.as_of);
  return `${tag}, as of ${Number.isNaN(at.getTime()) ? row.as_of : at.toLocaleString()}`;
}

function showMessage(heading, text, ...extra) {
  ui.empty.replaceChildren(el("h2", { text: heading }), el("p", { text }), ...extra);
  ui.empty.hidden = false;
}

function showEmpty() {
  const plain = view === "all" && !query;
  if (!synced && plain) {
    const devices = remote ? [] : getDevices();
    const usableDevices = devices.filter(usable);
    const buttons = usableDevices.map((device) => syncButton(device, usableDevices.length > 1));
    // A misconfigured device can't sync until its config is fixed, so say what is wrong instead.
    const problems = devices
      .filter((device) => !usable(device))
      .map((device) => el("p", { class: "device-message", text: device.message ?? `${device.label} is misconfigured.` }));
    showMessage(
      "Nothing has been indexed yet",
      remote
        ? "No games have been synced yet; sync from home first."
        : `Cartridge lists what Zaparoo has indexed on each device. Open Zaparoo's own web UI and update its media index on the device${buttons.length ? ", then press Sync now here" : ""}.`,
      el("p", {}, el("a", { href: README_URL, text: "Read the README for the full setup", rel: "noreferrer" })),
      ...problems,
      el("div", { class: "actions" }, ...buttons),
    );
    return;
  }
  const narrowed = narrowingHint();
  if (narrowed) return showMessage("No games match", narrowed);
  const hint = {
    favorites: "Star a game in its sheet to see it here.",
    recent: "Games you launch will show up here.",
  }[view];
  showMessage("No games match", hint ?? "Try another search, pick another chip, or turn off the device filter.");
}

/** Why a narrowed list is empty and what to do about it; null when no narrowing control is set. */
function narrowingHint() {
  const state = narrowing();
  const { favorites, played } = state;
  const here = view.startsWith("system:") ? "on this system" : "here";
  if (facetSet(state)) {
    return `No games ${here} match every chip that is pressed. Press one again to release it, or pick another.`;
  }
  if (favorites && played === "yes") {
    return `No favorites ${here} have been played yet. Choose All or Not played to see them.`;
  }
  if (favorites && played === "no") {
    return `No unplayed favorites ${here}. Every starred game has been played, or none is starred yet.`;
  }
  if (favorites) return `No favorites ${here} yet. Star a game from its sheet.`;
  if (played === "yes") return "Nothing played here yet.";
  if (played === "no") return "Everything here has been played. Choose All to see it.";
  return null;
}

function syncButton(device, many) {
  return el("button", {
    type: "button",
    class: "btn primary",
    text: many ? `Sync ${device.label}` : "Sync now",
    on: { click: () => syncNow(device) },
  });
}
