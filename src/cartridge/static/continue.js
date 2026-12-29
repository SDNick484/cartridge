// The Continue playing row on the home view (spec 10): the last few distinct games, most recent first.
// It sits above the grid and replaces nothing; any filter or search hides it, and a game opens its sheet on the
// version that was played last.

import { getJSON } from "./api.js";
import { coverFrame, dropCovers } from "./covers.js";
import { bus, el } from "./dom.js";
import { unavailableReason } from "./grid.js";

const ui = {};
let onOpen = () => {};
let plain = true; // the grid shows the home view: no chip, no search
let generation = 0;
let cards = []; // [{ game, prefer }]
let limit = null;
let early = null; // the first load's games, asked for before the rest of the page's data

const FIRST_WAIT_MS = 1000; // the longest the first load keeps the grid back for this row

/**
 * Asks for the row ahead of everything else on the page: it takes two round trips, and asked for only when the grid
 * loads it arrives after the time limit on a slow phone. The first refresh uses the answer, if that is the home view.
 */
export function prefetchContinue() {
  early = fetchCards();
}

export function initContinue(elements, { open }) {
  Object.assign(ui, elements);
  onOpen = open;
  // The grid reloads on every filter, search and device change, so one listener keeps the row current.
  bus.addEventListener("grid-reloaded", (event) => {
    plain = event.detail.plain;
    limit ??= setTimeout(settle, FIRST_WAIT_MS);
    refreshContinue();
  });
}

export async function refreshContinue() {
  generation += 1;
  const mine = generation;
  const first = early;
  early = null; // one use: a later refresh reads the history again
  if (!plain) {
    render();
    return;
  }
  const found = await (first ?? fetchCards());
  if (found === null) {
    settle();
    return; // keep what is shown; the next history ingest tries again
  }
  if (mine !== generation) return; // a newer filter or update replaced this request
  cards = found;
  render();
}

/** The row's cards, or null when the history can't be read. It never rejects, so an unused answer is harmless. */
async function fetchCards() {
  let rows;
  try {
    rows = await getJSON("/api/continue");
  } catch {
    return null;
  }
  const found = await Promise.all(
    rows
      .filter((row) => row.game)
      .map((row) =>
        getJSON(`/api/games/${encodeURIComponent(row.game)}`)
          .then((game) => ({ game, prefer: row.last_game }))
          .catch(() => null),
      ),
  );
  return found.filter(Boolean);
}

/** Lets the grid into the layout (style.css keeps it out until then). Later reloads never take it out again. */
function settle() {
  ui.section.dataset.ready = "";
}

/** True when the home view is showing, so a live update is worth a refresh. */
export const showingContinue = () => plain;

function render() {
  const focused = document.activeElement;
  const focusId = ui.row.contains(focused) ? focused.dataset.id : null;
  const drawn = dropCovers(ui.row);
  ui.row.replaceChildren(...cards.map((found) => card(found, drawn)));
  ui.section.hidden = !plain || cards.length === 0;
  settle();
  if (focusId !== null) [...ui.row.children].find((c) => c.dataset.id === focusId)?.focus();
}

function card({ game, prefer }, drawn) {
  const reason = unavailableReason(game);
  return el(
    "button",
    {
      type: "button",
      class: reason ? "card unavailable" : "card",
      dataset: { id: game.id },
      on: { click: () => onOpen(game, prefer) },
    },
    coverFrame(`/art/${encodeURIComponent(game.id)}`, drawn),
    el("span", { class: "tile-title", text: game.title }),
    el("span", { class: "tile-sub", text: game.system_name }),
  );
}
