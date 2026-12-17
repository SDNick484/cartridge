// The game sheet and the launch / replace flow (spec 10, 9.8).
//
// A sheet shows one game: a group of versions with one tile (spec 6.2). `current` is the group as the API
// gives it; `selectedId` is the version Play, the star, the art and the device list act on. A group with one
// version shows no picker. Each section of the sheet is drawn by its own render function below.

import { ApiFailure, del, getJSON, newRequestId, postJSON } from "./api.js";
import { bus, confirmSheet, el, emit, openSheet, toast } from "./dom.js";
import { deviceByName, getSelected, stateText } from "./devices.js";
import { REASONS, surprise } from "./grid.js";

const ui = {};
let remote = false;
let current = null;
let selectedId = null;
let busy = false;
let favoriteChanged = false;

export function initSheet(elements, { isRemote }) {
  Object.assign(ui, elements);
  remote = isRemote;
  ui.play.addEventListener("click", play);
  ui.star.addEventListener("click", toggleStar);
  ui.again.addEventListener("click", () => busy || surprise());
  ui.dialog.addEventListener("close", () => {
    current = null;
    selectedId = null;
    if (favoriteChanged) emit("favorite-changed");
    favoriteChanged = false;
  });
  bus.addEventListener("devices-changed", () => current && render());
  bus.addEventListener("selection-changed", () => current && render());
}

/**
 * Opens a game's sheet; `preferredId` preselects that version (a recently played one), else the primary.
 * A sheet opened by Surprise me carries its own button to pick another, since the sheet covers the header's.
 */
export async function openGame(game, preferredId = null, { viaSurprise: picked = false } = {}) {
  current = game;
  ui.again.hidden = !picked;
  selectedId = versionsOf(game).some((v) => v.id === preferredId) ? preferredId : game.id;
  setError("");
  render();
  openSheet(ui.dialog);
  try {
    const fresh = await getJSON(`/api/games/${encodeURIComponent(game.id)}`);
    if (current && current.id === game.id) {
      current = fresh;
      if (!versionsOf(fresh).some((v) => v.id === selectedId)) selectedId = fresh.id;
      render();
    }
  } catch {
    // The list's copy is good enough.
  }
}

function setError(text) {
  ui.error.textContent = text;
  ui.error.hidden = !text;
}

/** The versions a sheet offers, primary first; a game from an older page without them is its own one version. */
function versionsOf(game) {
  if (Array.isArray(game.variants) && game.variants.length > 0) return game.variants;
  return [{ id: game.id, label: game.title, favorite: game.favorite, devices: game.devices }];
}

function selectedVersion() {
  const versions = versionsOf(current);
  return versions.find((v) => v.id === selectedId) ?? versions[0];
}

const hasChoice = (game) => versionsOf(game).length > 1;

/** The game's name with the version when there is a choice: "Chrono Cross (Disc 2)". */
function versionTitle(game, version) {
  return hasChoice(game) ? `${game.title} (${version.label})` : game.title;
}

/** Why Play is unavailable right now, or null when it is not. */
function blocker(game, version) {
  const device = getSelected();
  if (!device) return "Choose a device to play on.";
  if (device.state !== "online") {
    return device.state === "offline"
      ? `${device.label} is offline.`
      : `${device.label} isn't ready (${stateText(device).toLowerCase()}).`;
  }
  const name = versionTitle(game, version);
  const entry = version.devices[device.name];
  if (!entry) return `${name} isn't on ${device.label}.`;
  if (entry.available) return null;
  switch (entry.reason) {
    case "not_on_device":
      return `${name} isn't on ${device.label}.`;
    case "core_missing":
      return `${device.label} doesn't have the core for ${game.system_name}.`;
    default:
      return `${name} isn't available on ${device.label}.`;
  }
}

// -- sections -----------------------------------------------------------------------------------

function render() {
  const game = current;
  const version = selectedVersion();
  renderArt(version);
  renderHeading(game);
  renderVersions(game, version);
  renderDevices(version);
  renderActions(game, version);
}

function renderArt(version) {
  const src = `/art/${encodeURIComponent(version.id)}`;
  if (ui.art.getAttribute("src") !== src) ui.art.src = src;
}

function renderHeading(game) {
  ui.title.textContent = game.title;
  ui.system.textContent = game.system_name;
}

/**
 * The version picker: one button per version, the selected one pressed. Buttons are rebuilt only when the
 * group's versions change, so the focused one keeps focus (a D-pad press in TV mode) while the rest re-render.
 */
function renderVersions(game, version) {
  const versions = hasChoice(game) ? versionsOf(game) : [];
  const key = versions.map((v) => `${v.id}:${v.label}`).join("|");
  if (ui.versions.dataset.key !== key) {
    ui.versions.dataset.key = key;
    ui.versions.replaceChildren(
      ...versions.map((v) =>
        el("button", {
          type: "button",
          class: "chip version",
          text: v.label,
          dataset: { id: v.id },
          on: { click: () => chooseVersion(v.id) },
        }),
      ),
    );
  }
  for (const button of ui.versions.children) button.setAttribute("aria-pressed", String(button.dataset.id === version.id));
  ui.versionsWrap.hidden = versions.length === 0;
}

function chooseVersion(id) {
  if (!current || id === selectedId) return;
  selectedId = id;
  setError("");
  render();
}

function renderDevices(version) {
  ui.devices.replaceChildren(
    ...Object.entries(version.devices).map(([name, entry]) => {
      const device = deviceByName(name);
      const status = entry.available ? "ready to play" : (REASONS[entry.reason] ?? "not available");
      return el("li", { text: `${device ? device.label : name}: ${status}` });
    }),
  );
  if (Object.keys(version.devices).length === 0) ui.devices.append(el("li", { text: "Not on any device right now." }));
}

function renderActions(game, version) {
  ui.remoteNote.hidden = !remote;
  ui.play.hidden = remote;
  ui.star.hidden = remote;
  ui.reason.hidden = remote;
  if (remote) return;

  ui.star.setAttribute("aria-pressed", String(version.favorite));
  ui.star.textContent = version.favorite ? "★ Favorite" : "☆ Add to favorites";
  const device = getSelected();
  const why = blocker(game, version);
  if (busy && device) {
    ui.play.textContent = `Starting on ${device.label}…`;
    ui.play.disabled = true;
    ui.reason.textContent = `Starting on ${device.label}…`;
    return;
  }
  ui.play.textContent = device ? `Play on ${device.label}` : "Play";
  ui.play.disabled = Boolean(why);
  ui.reason.textContent = why ?? "";
}

// -- actions ------------------------------------------------------------------------------------

/** Stars the selected version; the tile counts as a favorite while any of its versions is one. */
async function toggleStar() {
  const game = current;
  const version = selectedVersion();
  const want = !version.favorite;
  const path = `/api/favorites/${encodeURIComponent(version.id)}`;
  try {
    await (want ? postJSON(path) : del(path));
    favoriteChanged = true;
    if (current && current.id === game.id) {
      const variants = versionsOf(current).map((v) => (v.id === version.id ? { ...v, favorite: want } : v));
      current = { ...current, variants, favorite: variants.some((v) => v.favorite) };
      render();
    }
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  }
}

function launchBody(version, device, replace, requestId) {
  return { device: device.name, game: version.id, replace, request_id: requestId };
}

async function play() {
  const game = current;
  const device = getSelected();
  if (!game || !device || busy) return;
  const version = selectedVersion();
  busy = true;
  setError("");
  render();
  const requestId = newRequestId(); // fresh per tap; reused only for the confirm resend below
  let result = null;
  try {
    try {
      result = await postJSON("/api/launch", launchBody(version, device, false, requestId));
    } catch (error) {
      if (!(error instanceof ApiFailure && error.status === 409 && error.code === "playing")) throw error;
      const running = error.body?.now_playing?.title ?? "Another game";
      const yes = await confirmSheet({
        body: [el("p", {}, el("em", { text: running }), ` is running on ${device.label}. Replace it? Unsaved progress will be lost.`)],
        confirmLabel: "Replace",
      });
      if (!yes) return;
      result = await postJSON("/api/launch", launchBody(version, device, true, requestId));
    }
    ui.dialog.close();
    // A note means it started but something around it didn't work (the pre-launch hook): show that instead.
    toast(typeof result?.note === "string" ? result.note : `Started ${versionTitle(game, version)} on ${device.label}.`);
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  } finally {
    busy = false;
    if (current) render();
  }
}
