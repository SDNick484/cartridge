// Entry point: wires the modules together and keeps them current from the SSE stream.

import { events, getJSON } from "./api.js";
import { registerSheet, toast } from "./dom.js";
import { initContinue, prefetchContinue, refreshContinue, showingContinue } from "./continue.js";
import { initDevices, setDevices, updateDevice } from "./devices.js";
import { initFocus } from "./focus.js";
import { initGrid, loadChips, refresh, reload, reloadRibbon, setSynced, showingRecent } from "./grid.js";
import { initRibbon } from "./ribbon.js";
import { initSheet, openGame } from "./sheet.js";
import { initStats, refreshStats } from "./stats.js";

const $ = (id) => document.getElementById(id);

async function loadConfig() {
  try {
    return await getJSON("/api/config");
  } catch {
    // Without a config we can't tell which app this is, so assume the safe one: browse only, no launching.
    toast("Couldn't reach Cartridge, so launching is turned off. Reload to try again.");
    return { mode: "remote", synced: true };
  }
}

async function refreshDevices() {
  try {
    setDevices(await getJSON("/api/devices"));
  } catch {
    // The stream's next hello replaces the list anyway.
  }
}

/** True when the catalog just went from never-synced to synced. */
async function syncedFlipped() {
  try {
    return setSynced(Boolean((await getJSON("/api/config")).synced));
  } catch {
    return false;
  }
}

async function main() {
  prefetchContinue(); // needs nothing from the config, so it doesn't wait for it
  const config = await loadConfig();
  const isRemote = config.mode === "remote";

  initFocus($("tv-toggle"));
  for (const dialog of document.querySelectorAll("dialog")) {
    registerSheet(dialog);
    for (const button of dialog.querySelectorAll("[data-close]")) button.addEventListener("click", () => dialog.close());
  }

  initDevices({ pillButton: $("device-pill"), deviceSheet: $("device-sheet"), deviceList: $("device-list"), isRemote });
  await refreshDevices();

  initSheet(
    {
      dialog: $("game-sheet"),
      art: $("sheet-art"),
      title: $("sheet-title"),
      system: $("sheet-system"),
      versionsWrap: $("sheet-versions-wrap"),
      versions: $("sheet-versions"),
      devices: $("sheet-devices"),
      history: $("sheet-history"),
      about: $("sheet-about"),
      star: $("star"),
      again: $("surprise-again"),
      play: $("play"),
      reason: $("play-reason"),
      remoteNote: $("remote-note"),
      error: $("sheet-error"),
      cover: $("sheet-cover"),
      coverChange: $("cover-change"),
      coverAuto: $("cover-auto"),
      coverFile: $("cover-file"),
      coverStatus: $("cover-status"),
    },
    { isRemote },
  );
  initGrid(
    {
      grid: $("grid"),
      chips: $("chips"),
      sentinel: $("sentinel"),
      empty: $("empty"),
      onlyWrap: $("only-wrap"),
      onlyBox: $("only-device"),
      onlyText: $("only-text"),
      favWrap: $("fav-wrap"),
      favBox: $("fav-only"),
      playedWrap: $("played-wrap"),
      facets: $("facets"),
      search: $("search"),
      surprise: $("surprise"),
      others: $("others"),
      head: $("view-head"),
      back: $("view-back"),
      title: $("view-title"),
    },
    { isRemote, hasSynced: Boolean(config.synced), open: openGame },
  );
  initContinue({ section: $("continue"), row: $("continue-row") }, { open: openGame });
  initStats(
    { button: $("stats-open"), dialog: $("stats-sheet"), period: $("stats-period"), body: $("stats-body") },
    { open: openGame },
  );
  initRibbon(
    {
      dialog: $("ribbon-sheet"),
      list: $("ribbon-list"),
      error: $("ribbon-error"),
      save: $("ribbon-save"),
      reset: $("ribbon-reset"),
    },
    { isRemote, changed: reloadRibbon },
  );
  await loadChips();
  reload();

  let wasDown = false;
  events(
    async (type, data) => {
      if (type === "hello") {
        setDevices(data);
        // After a reconnect the grid stays put unless the empty "never synced" state became stale.
        if (wasDown && (await syncedFlipped())) reload();
        wasDown = false;
      } else if (type === "ribbon") {
        reloadRibbon(); // another browser (or this one) saved or reset the ribbon
      } else if (type === "device") {
        updateDevice(data);
        if (showingRecent()) refresh(); // history ingest announces itself as a device event
        if (showingContinue()) refreshContinue();
        refreshStats(); // only does anything while the Stats sheet is open
      } else {
        // sync.started / sync.finished: the device card's sync state changed.
        refreshDevices();
        if (type !== "sync.finished") return;
        if (await syncedFlipped()) reload();
        else if (data.added > 0 || data.missing > 0) refresh(); // only a visible change touches the grid
      }
    },
    (up) => {
      $("conn").hidden = up;
      if (!up) wasDown = true;
    },
  );
}

main();
