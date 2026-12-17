// The ribbon editor (spec 10): which systems are on the ribbon, and in what order. LAN app only.
// Opened by the "edit-ribbon" event (the Edit ribbon buttons are in grid.js). Nothing is sent until Save.

import { ApiFailure, del, getJSON, putImage, putJSON } from "./api.js";
import { imageFromPaste } from "./clipboard.js";
import { bus, confirmSheet, el, openSheet } from "./dom.js";

const ui = {};
let changed = async () => {};
let all = []; // /api/systems when the editor opened: every system, in the default order (the unchecked ones keep it)
let onIds = []; // the ids on the ribbon, in ribbon order: the one thing Save sends
let stored = false; // a ribbon chosen in the browser is in effect, so Reset means something
let busy = false;
const iconBusy = new Set(); // ids of the systems whose icon is being sent or removed

export function initRibbon(elements, { isRemote, changed: onChanged }) {
  if (isRemote) return; // the remote app is read-only: no button opens this, and nothing here would be accepted
  Object.assign(ui, elements);
  changed = onChanged;
  bus.addEventListener("edit-ribbon", openEditor);
  ui.save.addEventListener("click", save);
  ui.reset.addEventListener("click", reset);
}

async function openEditor() {
  if (ui.dialog.open) return;
  showError(null);
  try {
    const [systems, config] = await Promise.all([getJSON("/api/systems"), getJSON("/api/config")]);
    all = systems;
    onIds = systems.filter((s) => s.pinned).map((s) => s.id);
    stored = Boolean(config.ribbon_stored);
  } catch (error) {
    all = [];
    onIds = [];
    stored = false;
    draw();
    showError(error.message ?? "Couldn't read the ribbon; close this and try again.");
    openSheet(ui.dialog);
    return;
  }
  draw();
  openSheet(ui.dialog);
  ui.list.querySelector("input")?.focus();
}

/** Every system once: the ones on the ribbon first, in ribbon order, then the rest in the default order. */
function ordered() {
  const byId = new Map(all.map((s) => [s.id, s]));
  const on = onIds.map((id) => byId.get(id)).filter(Boolean);
  return { on, off: all.filter((s) => !onIds.includes(s.id)) };
}

function draw() {
  const { on, off } = ordered();
  ui.list.replaceChildren(
    ...on.map((s, i) => ribbonRow(s, { on: true, first: i === 0, last: i === on.length - 1 })),
    ...off.map((s) => ribbonRow(s, { on: false })),
  );
  ui.reset.hidden = !stored;
  ui.save.disabled = busy || all.length === 0;
  ui.reset.disabled = busy;
}

/**
 * One row of the editor: the checkbox, the system's picture, name and game count, and (for a system on the ribbon)
 * move up and move down. Built from the system and its state alone, so a control that belongs to one system (a
 * change-icon button, say) is one more child of the row and nothing here has to change. `first` and `last` say
 * whether a move is possible.
 */
export function ribbonRow(system, { on, first = false, last = false }) {
  const check = el("input", {
    type: "checkbox",
    checked: on,
    dataset: { id: system.id },
    "aria-label": `${system.name} is on the ribbon`,
    on: {
      change: () => toggle(system.id, check.checked),
      // A D-pad's OK key is Enter, which does not toggle a checkbox by itself.
      keydown: (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          check.click();
        }
      },
    },
  });
  const games = `${system.game_count} ${system.game_count === 1 ? "game" : "games"}`;
  return el(
    "li",
    {
      class: on ? "ribbon-row on" : "ribbon-row",
      dataset: { system: system.id },
      on: { paste: (event) => pasteIcon(system, event) },
    },
    el(
      "label",
      { class: "ribbon-main" },
      check,
      system.icon_url ? el("img", { class: iconClass(system.icon_url), src: system.icon_url, alt: "" }) : null,
      el("span", { class: "ribbon-name", text: system.name }),
      el("span", { class: "muted", text: games }),
    ),
    on
      ? el(
          "span",
          { class: "ribbon-moves" },
          moveButton(system, -1, "up", first),
          moveButton(system, 1, "down", last),
        )
      : null,
    iconControls(system),
  );
}

const iconClass = (url) => (url.startsWith("/static/icons/") ? "sys-icon bundled" : "sys-icon");

function moveButton(system, step, act, disabled) {
  return el("button", {
    type: "button",
    class: "btn move",
    text: step < 0 ? "Move up" : "Move down",
    disabled,
    "aria-label": `Move ${system.name} ${act}`,
    dataset: { id: system.id, act },
    on: { click: () => move(system.id, step, act) },
  });
}

// -- a system's icon (spec 10) -------------------------------------------------------------------

const ICON_TYPES = ["image/png", "image/webp"];
const ICON_MAX_BYTES = 256 * 1024;

/** Change icon (a file picker), Use default icon (only while the icon is an upload) and a line for progress or an error. */
function iconControls(system) {
  const working = iconBusy.has(system.id);
  const file = el("input", {
    type: "file",
    accept: ICON_TYPES.join(","),
    hidden: true,
    tabindex: "-1",
    "aria-hidden": "true",
    on: {
      change: () => {
        const chosen = file.files?.[0];
        file.value = ""; // picking the same file again still fires a change
        if (chosen) sendIcon(system, chosen);
      },
    },
  });
  return el(
    "div",
    { class: "ribbon-icon" },
    el("button", {
      type: "button",
      class: "btn icon-change",
      text: "Change icon",
      disabled: working,
      "aria-label": `Change icon for ${system.name}`,
      on: { click: () => file.click() },
    }),
    file,
    system.icon_uploaded
      ? el("button", {
          type: "button",
          class: "btn icon-default",
          text: "Use default icon",
          disabled: working,
          "aria-label": `Use default icon for ${system.name}`,
          on: { click: () => useDefaultIcon(system) },
        })
      : null,
    el("span", { class: "icon-status muted", role: "status", hidden: true }),
  );
}

const rowOf = (id) => [...ui.list.children].find((li) => li.dataset.system === id);

/** Progress or an error on a system's own row; an empty message hides the line. */
function iconNote(id, message, isError = false) {
  const line = rowOf(id)?.querySelector(".icon-status");
  if (!line) return;
  line.textContent = message ?? "";
  line.hidden = !message;
  line.classList.toggle("error", isError);
  line.classList.toggle("muted", !isError);
  line.setAttribute("role", isError ? "alert" : "status");
}

function iconDisabled(id, on) {
  for (const button of rowOf(id)?.querySelectorAll(".ribbon-icon button") ?? []) button.disabled = on;
}

/** The server's answer is the system as it now is: take its icon, keep what the editor has not saved yet. */
function iconChanged(fresh) {
  all = all.map((s) => (s.id === fresh.id ? { ...s, icon_url: fresh.icon_url, icon_uploaded: fresh.icon_uploaded } : s));
  draw();
  rowOf(fresh.id)?.querySelector(".icon-change")?.focus();
}

async function runIcon(system, start, send) {
  if (iconBusy.has(system.id)) {
    iconNote(system.id, "An icon is already changing; wait for it to finish.", true);
    return;
  }
  iconBusy.add(system.id);
  iconDisabled(system.id, true);
  iconNote(system.id, start);
  try {
    const fresh = await send();
    iconBusy.delete(system.id); // before the row is drawn again, so its buttons are enabled and can take focus
    iconChanged(fresh);
    iconNote(system.id, "Icon changed.");
  } catch (error) {
    iconNote(system.id, error instanceof ApiFailure ? error.message : "That didn't work; try again.", true);
  } finally {
    iconBusy.delete(system.id);
    iconDisabled(system.id, false);
  }
}

/** The one upload path: a chosen file and a pasted image both come here. */
async function sendIcon(system, file) {
  if (!ICON_TYPES.includes(file.type)) {
    const kind = file.type.replace(/^image\//, "").toUpperCase();
    iconNote(system.id, `An icon must be a PNG or WebP image${kind ? `; this is ${kind}` : ""}.`, true);
    return;
  }
  if (file.size > ICON_MAX_BYTES) {
    iconNote(system.id, `That image is too large; an icon can be up to ${ICON_MAX_BYTES / 1024} KB.`, true);
    return;
  }
  const path = `/api/systems/${encodeURIComponent(system.id)}/icon`;
  await runIcon(system, "Uploading… 0%", () =>
    putImage(path, file, (done) => iconNote(system.id, `Uploading… ${Math.round(done * 100)}%`)),
  );
}

function useDefaultIcon(system) {
  return runIcon(system, "Removing…", () => del(`/api/systems/${encodeURIComponent(system.id)}/icon`));
}

/** A paste while a row has focus (LAN app, not TV mode): the image on the clipboard becomes that system's icon. */
function pasteIcon(system, event) {
  if (document.body.classList.contains("tv")) return;
  const image = imageFromPaste(event);
  if (!image) {
    iconNote(system.id, "Copy the image itself, not its address, then paste.", true);
    return;
  }
  event.preventDefault();
  sendIcon(system, image);
}

function toggle(id, on) {
  onIds = on ? [...onIds.filter((x) => x !== id), id] : onIds.filter((x) => x !== id);
  draw();
  focusRow(id, "input");
}

function move(id, step, act) {
  const at = onIds.indexOf(id);
  const to = at + step;
  if (at < 0 || to < 0 || to >= onIds.length) return;
  [onIds[at], onIds[to]] = [onIds[to], onIds[at]];
  draw();
  focusRow(id, act);
}

/** Puts focus back on a row's control after the list is drawn again; the other move button when this one ended. */
function focusRow(id, act) {
  const row = [...ui.list.children].find((li) => li.dataset.system === id);
  if (!row) return;
  const wanted = act === "input" ? row.querySelector("input") : row.querySelector(`button[data-act="${act}"]`);
  const other = row.querySelector(".ribbon-moves button:not([disabled])");
  (wanted && !wanted.disabled ? wanted : (other ?? row.querySelector("input"))).focus();
}

function showError(message) {
  ui.error.hidden = !message;
  ui.error.textContent = message ?? "";
}

function setBusy(on) {
  busy = on;
  ui.save.disabled = on || all.length === 0;
  ui.reset.disabled = on;
}

async function finish(write) {
  if (busy) return;
  setBusy(true);
  showError(null);
  try {
    await write();
  } catch (error) {
    setBusy(false);
    showError(error instanceof ApiFailure ? error.message : "Couldn't save the ribbon; try again.");
    return;
  }
  setBusy(false);
  ui.dialog.close();
  await changed();
}

function save() {
  return finish(() => putJSON("/api/ribbon", { systems: [...onIds] }));
}

async function reset() {
  const yes = await confirmSheet({
    body: [
      el("p", { text: "Go back to the default ribbon?" }),
      el("p", { class: "muted", text: "The systems and order you chose are forgotten. The default is the one set in the server's configuration, or every system if none is set." }),
    ],
    confirmLabel: "Reset to default",
  });
  if (yes) await finish(() => del("/api/ribbon"));
}
