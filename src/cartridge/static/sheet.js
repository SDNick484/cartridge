// The game sheet and the launch / replace flow (spec 10, 9.8).
//
// A sheet shows one game: a group of versions with one tile (spec 6.2). `current` is the group as the API
// gives it; `selectedId` is the version Play, the star, the art and the device list act on. A group with one
// version shows no picker. Each section of the sheet is drawn by its own render function below.

import { ApiFailure, del, getJSON, newRequestId, postJSON, putImage, putJSON } from "./api.js";
import { bus, confirmSheet, el, emit, openSheet, toast } from "./dom.js";
import { canReadClipboardImage, imageFromPaste, readClipboardImage } from "./clipboard.js";
import { deviceByName, getSelected, stateText } from "./devices.js";
import { REASONS, surprise } from "./grid.js";
import { duration } from "./stats.js";
import { STAR_COUNT, paintStars, starRow, starsText } from "./stars.js";

const ui = {};
let remote = false;
let current = null;
let selectedId = null;
let busy = false;
let favoriteChanged = false;
let uploading = false;
let ratingDraft = null; // the stars a person is choosing and has not sent yet; null when nothing is pending
let ratingTimer = null;
let ratingSaving = false;
let edits = 0; // counts the changes made from this sheet, so an older read never replaces a newer answer
// The About section's answers for this sheet, by version id: an answer, or "loading" while it is being asked for.
let abouts = new Map();

const COVER_TYPES = ["image/png", "image/jpeg", "image/webp"];

export function initSheet(elements, { isRemote }) {
  Object.assign(ui, elements);
  remote = isRemote;
  ui.play.addEventListener("click", play);
  ui.star.addEventListener("click", toggleStar);
  ui.again.addEventListener("click", () => busy || surprise());
  ui.coverChange.addEventListener("click", () => ui.coverFile.click());
  ui.coverFile.addEventListener("change", uploadCover);
  ui.coverAuto.addEventListener("click", useAutomaticCover);
  ui.coverPaste = document.getElementById("cover-paste");
  ui.coverPasteHint = document.getElementById("cover-paste-hint");
  if (!remote) {
    ui.coverPaste.addEventListener("click", pasteCoverButton);
    document.addEventListener("paste", onPaste);
  }
  initRating();
  ui.dialog.addEventListener("close", () => {
    commitRating(); // a change still waiting for the person to stop is sent, not lost
    current = null;
    selectedId = null;
    abouts = new Map();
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
  const before = ++edits;
  try {
    const fresh = await getJSON(`/api/games/${encodeURIComponent(game.id)}`);
    if (current && current.id === game.id && edits === before) {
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
  return [{ id: game.id, label: game.title, favorite: game.favorite, devices: game.devices, art_url: game.art_url }];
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
  renderHistory(game);
  renderActions(game, version);
  renderCover(version);
  renderAbout(version);
  renderRating(game);
}

function renderArt(version) {
  const src = version.art_url ?? `/art/${encodeURIComponent(version.id)}`;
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

/**
 * "Your history": what this game's sessions say, over every version and device of the tile (spec 10). It is plain
 * text with no control in it, so in TV mode nothing sits between the D-pad and Play. A later line (saves, say) is one
 * more entry in `lines`. Hidden until the full game has arrived: the list's copy carries no `play` block.
 */
function renderHistory(game) {
  const play = game.play;
  ui.history.hidden = !play;
  if (!play) return;
  const lines = [];
  if (play.playing_on) lines.push(el("p", { text: `Playing now on ${deviceLabel(play.playing_on)}` }));
  else if (play.sessions === 0) lines.push(el("p", { class: "muted", text: "Not played yet" }));
  else lines.push(el("p", {}, "Last played ", timeAgo(play.last_played_at), ` on ${play.last_device.label}`));
  if (play.sessions > 0) {
    lines.push(el("p", { text: `${duration(play.total_seconds)} played in ${count(play.sessions, "session", "sessions")}` }));
    if (play.by_device.length > 0) {
      lines.push(
        el(
          "ul",
          { class: "plain history-list", "aria-label": "Time by device" },
          play.by_device.map((d) => el("li", {}, `${d.label}: ${duration(d.seconds)}, last played `, timeAgo(d.last_played_at))),
        ),
      );
    }
    if (play.by_version.length > 0) {
      lines.push(
        el(
          "ul",
          { class: "plain history-list", "aria-label": "Time by version" },
          play.by_version.map((v) => el("li", { text: `${v.label}: ${duration(v.seconds)}` })),
        ),
      );
    }
    lines.push(
      el(
        "ul",
        { class: "plain history-list", "aria-label": "Recent sessions" },
        play.recent.map((r) => el("li", { text: `${fullTime(r.started_at)} on ${r.device.label}, ${duration(r.seconds)}` })),
      ),
    );
  }
  if (play.as_of) {
    lines.push(el("p", { class: "muted" }, "A device that has this game is offline, so this may be behind: as of ", timeAgo(play.as_of), "."));
  }
  ui.history.replaceChildren(el("h3", { text: "Your history" }), ...lines);
}

const deviceLabel = (name) => deviceByName(name)?.label ?? name;
const count = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/** The local date and time in the browser's locale; the raw string when it isn't a date. */
function fullTime(iso) {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleString();
}

const UNITS = [
  ["year", 31536000],
  ["month", 2592000],
  ["week", 604800],
  ["day", 86400],
  ["hour", 3600],
  ["minute", 60],
];

/** "3 days ago" in the browser's locale, as a <time> whose hover text is the full local date and time. */
function timeAgo(iso) {
  const at = new Date(iso);
  let text = iso;
  if (!Number.isNaN(at.getTime())) {
    const seconds = Math.min(0, Math.round((at.getTime() - Date.now()) / 1000)); // a skewed clock never reads as the future
    const [unit, size] = UNITS.find(([, size]) => -seconds >= size) ?? [];
    text = unit ? new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(Math.round(seconds / size), unit) : "just now";
  }
  return el("time", { datetime: iso, title: fullTime(iso), text });
}

const PICTURES = { screenshot: "Screenshot", titleshot: "Title screen" };

/**
 * "About": what Zaparoo's tags and the device say about the selected version (spec 10): year, players, developer,
 * genres and boards, the description, and a screenshot and title shot. Asked for once per version while the sheet is
 * open (`/api/games/{id}/about`). Every string is set as text, never as HTML, and the section holds no control, so in
 * TV mode nothing sits between the D-pad and Play. Hidden while it loads and when there is nothing to say.
 */
function renderAbout(version) {
  const about = abouts.get(version.id);
  if (about === undefined) loadAbout(version.id);
  const facts = [];
  const parts = [];
  if (about && about !== "loading") {
    if (about.year) facts.push(String(about.year));
    if (about.players) facts.push(about.players === 1 ? "1 player" : `up to ${about.players} players`);
    if (about.developer) facts.push(about.developer);
    if (facts.length) parts.push(el("p", { class: "about-facts", text: facts.join(" · ") }));
    if (about.genres.length) parts.push(el("p", { class: "muted", text: `Genre: ${about.genres.join(", ")}` }));
    if (about.boards.length) parts.push(el("p", { class: "muted", text: `Board: ${about.boards.join(", ")}` }));
    if (about.description) parts.push(el("p", { class: "about-text", text: about.description }));
    if (about.images.length) {
      parts.push(
        el(
          "div",
          { class: "shots" },
          about.images.map((image) =>
            el("img", {
              src: image.url,
              alt: PICTURES[image.kind] ?? "",
              loading: "lazy",
              dataset: { kind: image.kind },
              on: { error: (event) => event.target.remove() }, // no picture after all: leave no broken frame
            }),
          ),
        ),
      );
    }
  }
  const key = JSON.stringify(about === "loading" ? null : (about ?? null));
  if (ui.about.dataset.key === key && ui.about.dataset.id === version.id) return; // unchanged: keep the pictures
  ui.about.dataset.key = key;
  ui.about.dataset.id = version.id;
  ui.about.hidden = parts.length === 0;
  ui.about.replaceChildren(el("h3", { text: "About" }), ...parts);
}

async function loadAbout(id) {
  abouts.set(id, "loading");
  const mine = abouts;
  let about = null;
  try {
    about = await getJSON(`/api/games/${encodeURIComponent(id)}/about`);
  } catch {
    about = null; // the sheet works without it
  }
  if (mine !== abouts) return; // the sheet was closed meanwhile
  abouts.set(id, about);
  if (current && selectedId === id) renderAbout(selectedVersion());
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

/**
 * Change cover / Use automatic cover (spec 10): the LAN app only, for the selected version. "Use automatic cover"
 * shows only when that version has an uploaded cover of its own. TV mode hides both (style.css), so the D-pad path
 * to Play is what it was.
 */
function renderCover(version) {
  ui.cover.hidden = remote;
  if (remote) return;
  ui.coverChange.disabled = uploading;
  ui.coverAuto.hidden = !version.uploaded_cover;
  ui.coverAuto.disabled = uploading;
  renderPasteControls();
}

/** Paste cover shows only where the browser can read the clipboard; elsewhere a hint says an image can be pasted. */
function renderPasteControls() {
  const readable = canReadClipboardImage();
  ui.coverPaste.hidden = !readable;
  ui.coverPaste.disabled = uploading;
  ui.coverPasteHint.hidden = readable;
}

function setCoverStatus(text) {
  ui.coverStatus.textContent = text;
  ui.coverStatus.hidden = !text;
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
    edits += 1;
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

/** The server's answer to a cover change is the whole game: the sheet and its tile take the new art_url. */
function coverChanged(game, fresh) {
  if (current && current.id === game.id && fresh) {
    edits += 1;
    current = fresh;
    if (!versionsOf(fresh).some((v) => v.id === selectedId)) selectedId = fresh.id;
  }
  if (fresh) emit("cover-changed", fresh);
}

async function uploadCover() {
  const file = ui.coverFile.files?.[0];
  ui.coverFile.value = ""; // picking the same file again still fires a change
  if (!file || !current || uploading) return;
  await sendCover(file);
}

/** The one upload path: a chosen file and a pasted image both come here, for the selected version. */
async function sendCover(file) {
  if (!current) return;
  const game = current;
  const version = selectedVersion();
  if (!COVER_TYPES.includes(file.type)) {
    setError("A cover must be a PNG, JPEG or WebP image.");
    return;
  }
  uploading = true;
  setError("");
  setCoverStatus("Uploading… 0%");
  render();
  try {
    const path = `/api/games/${encodeURIComponent(version.id)}/art`;
    const fresh = await putImage(path, file, (done) => setCoverStatus(`Uploading… ${Math.round(done * 100)}%`));
    coverChanged(game, fresh);
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  } finally {
    uploading = false;
    setCoverStatus("");
    if (current) render();
  }
}

async function useAutomaticCover() {
  if (!current || uploading) return;
  const game = current;
  const version = selectedVersion();
  uploading = true;
  setError("");
  render();
  try {
    coverChanged(game, await del(`/api/games/${encodeURIComponent(version.id)}/art`));
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  } finally {
    uploading = false;
    if (current) render();
  }
}

// -- paste --------------------------------------------------------------------------------------

const NO_IMAGE_MESSAGE = "Copy the image itself, not its address, then paste.";

/** A paste is for the open LAN sheet only: not in the remote app, not in TV mode, not into a text field. */
function pasteIsForCover(target) {
  if (remote || !ui.dialog.open || document.body.classList.contains("tv")) return false;
  return !(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target?.isContentEditable);
}

/** Sends a pasted image (or says why it can't); a Blob from the clipboard read or a File from a paste event. */
function receivePasted(image) {
  if (!current) return;
  if (uploading) {
    setError("A cover is already uploading; wait for it to finish.");
    return;
  }
  if (!image) {
    setError(NO_IMAGE_MESSAGE);
    return;
  }
  if (!COVER_TYPES.includes(image.type)) {
    const kind = image.type.replace(/^image\//, "").toUpperCase() || "an unknown type";
    setError(`A cover must be a PNG, JPEG or WebP image; the clipboard holds ${kind}.`);
    return;
  }
  setError("");
  sendCover(image);
}

function onPaste(event) {
  if (!pasteIsForCover(event.target)) return;
  receivePasted(imageFromPaste(event));
}

async function pasteCoverButton() {
  if (!current || uploading) return;
  let image = null;
  try {
    image = await readClipboardImage();
  } catch {
    setError("The browser wouldn't read the clipboard. Copy the image, then press Ctrl+V with this sheet open.");
    return;
  }
  receivePasted(image);
}

// -- rating -------------------------------------------------------------------------------------

const RATING_DELAY_MS = 700; // a keyboard change is sent once the person stops pressing, not on every step

/**
 * The rating control (spec 10): five stars that fill by halves. A pointer or a tap on the left half of a star sets
 * the half, on the right half the whole. For the keyboard and the D-pad it is one focus stop that behaves as a slider:
 * left and right move by half a star, Home and End go to the ends, and the change is sent when the person stops. In
 * the remote app the stars are shown and cannot be changed. It sits below Play, so in TV mode nothing is between the
 * D-pad and Play, and Up and Down are left alone so the D-pad can leave it.
 */
function initRating() {
  ui.rating = document.getElementById("sheet-rating");
  ui.ratingStars = document.getElementById("rating-stars");
  ui.ratingClear = document.getElementById("rating-clear");
  ui.ratingFace = starRow(0);
  ui.ratingStars.append(ui.ratingFace);
  if (remote) {
    ui.ratingStars.setAttribute("role", "img");
    return;
  }
  ui.ratingStars.setAttribute("role", "slider");
  ui.ratingStars.setAttribute("tabindex", "0");
  ui.ratingStars.setAttribute("aria-label", "Rating");
  ui.ratingStars.setAttribute("aria-valuemin", "0");
  ui.ratingStars.setAttribute("aria-valuemax", String(STAR_COUNT));
  ui.ratingStars.addEventListener("click", onRatingClick);
  ui.ratingStars.addEventListener("keydown", onRatingKey);
  ui.ratingStars.addEventListener("blur", commitRating);
  ui.ratingClear.addEventListener("click", clearRating);
}

function renderRating(game) {
  const stored = game.rating ?? null;
  const shown = ratingDraft ?? stored ?? 0;
  ui.rating.hidden = remote && stored === null;
  paintStars(ui.ratingFace, shown);
  if (remote) {
    ui.ratingStars.setAttribute("aria-label", stored === null ? "" : `Rated ${starsText(stored)}`);
    ui.ratingClear.hidden = true;
    return;
  }
  ui.ratingStars.setAttribute("aria-valuenow", String(shown));
  ui.ratingStars.setAttribute("aria-valuetext", starsText(shown));
  ui.ratingStars.setAttribute("aria-disabled", String(ratingSaving));
  ui.ratingClear.hidden = stored === null;
  ui.ratingClear.disabled = ratingSaving;
}

/** A tap or click: the half of the star it landed on, from where it is across the row of five (beside it: nothing). */
function onRatingClick(event) {
  const box = ui.ratingFace.getBoundingClientRect();
  if (!current || ratingSaving || box.width === 0 || event.clientX < box.left || event.clientX > box.right) return;
  const halves = Math.ceil(((event.clientX - box.left) / box.width) * STAR_COUNT * 2);
  clearTimeout(ratingTimer);
  saveRating(Math.min(STAR_COUNT * 2, Math.max(1, halves)) / 2);
}

function onRatingKey(event) {
  if (!current || ratingSaving || event.altKey || event.ctrlKey || event.metaKey) return;
  const base = ratingDraft ?? current.rating ?? 0;
  let next;
  if (event.key === "ArrowRight") next = Math.min(STAR_COUNT, base + 0.5);
  else if (event.key === "ArrowLeft") next = Math.max(0.5, base - 0.5);
  else if (event.key === "Home") next = 0.5;
  else if (event.key === "End") next = STAR_COUNT;
  else return;
  event.preventDefault(); // the TV navigation's own arrows stand down for a key the slider took
  if (base === 0 && event.key === "ArrowLeft") return; // nothing is below an unrated game; Clear rating is the way back
  ratingDraft = next;
  renderRating(current);
  clearTimeout(ratingTimer);
  ratingTimer = setTimeout(commitRating, RATING_DELAY_MS);
}

/** Sends the stars a person chose with the keyboard, now. A no-op when nothing is pending. */
function commitRating() {
  clearTimeout(ratingTimer);
  if (ratingDraft === null || ratingSaving) return;
  saveRating(ratingDraft);
}

/** Rates the game from the selected version; a rating belongs to the game, so the answer is the whole game. */
async function saveRating(stars) {
  const game = current;
  if (!game) return;
  if (stars === game.rating) {
    ratingDraft = null;
    renderRating(game);
    return;
  }
  const version = selectedVersion();
  ratingSaving = true;
  ratingDraft = stars;
  setError("");
  renderRating(game);
  try {
    ratingChanged(game, await putJSON(`/api/games/${encodeURIComponent(version.id)}/rating`, { stars }));
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  } finally {
    ratingSaving = false;
    ratingDraft = null; // a failed save shows the stored rating again
    if (current) renderRating(current);
  }
}

async function clearRating() {
  const game = current;
  if (!game || ratingSaving || game.rating == null) return;
  const version = selectedVersion();
  ratingSaving = true;
  setError("");
  renderRating(game);
  try {
    ratingChanged(game, await del(`/api/games/${encodeURIComponent(version.id)}/rating`));
  } catch (error) {
    setError(error instanceof ApiFailure ? error.message : "That didn't work; try again.");
  } finally {
    ratingSaving = false;
    if (current) renderRating(current);
  }
}

/** The server's answer to a rating change is the whole game: the sheet takes it, and the grid's tile is told. */
function ratingChanged(game, fresh) {
  if (current && current.id === game.id && fresh) {
    edits += 1;
    current = fresh;
    if (!versionsOf(fresh).some((v) => v.id === selectedId)) selectedId = fresh.id;
  }
  if (fresh) emit("rating-changed", fresh);
}
