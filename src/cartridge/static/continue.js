// The Continue playing row on the home view (spec 10): the last few distinct games, most recent first.
// It sits above the grid and replaces nothing; any filter or search hides it, and a game opens its sheet on the
// version that was played last.

import { getJSON } from "./api.js";
import { bus, el } from "./dom.js";
import { unavailableReason } from "./grid.js";

const ui = {};
let onOpen = () => {};
let plain = true; // the grid shows the home view: no chip, no search
let generation = 0;
let cards = []; // [{ game, prefer }]
let limit = null;

const FIRST_WAIT_MS = 1000; // the longest the first load keeps the grid back for this row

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
  if (!plain) {
    render();
    return;
  }
  let rows;
  try {
    rows = await getJSON("/api/continue");
  } catch {
    settle();
    return; // keep what is shown; the next history ingest tries again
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
  if (mine !== generation) return; // a newer filter or update replaced this request
  cards = found.filter(Boolean);
  render();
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
  ui.row.replaceChildren(...cards.map(card));
  ui.section.hidden = !plain || cards.length === 0;
  settle();
  if (focusId !== null) [...ui.row.children].find((c) => c.dataset.id === focusId)?.focus();
}

function card({ game, prefer }) {
  const reason = unavailableReason(game);
  return el(
    "button",
    {
      type: "button",
      class: reason ? "card unavailable" : "card",
      dataset: { id: game.id },
      on: { click: () => onOpen(game, prefer) },
    },
    el("span", { class: "frame" }, el("img", { src: `/art/${encodeURIComponent(game.id)}`, loading: "lazy", alt: "" })),
    el("span", { class: "tile-title", text: game.title }),
    el("span", { class: "tile-sub", text: game.system_name }),
  );
}
