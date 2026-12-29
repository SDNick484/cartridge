// Box art is asked for only when its tile is about to be seen (issue #63). At first that means on screen: the
// browser's own lazy loading starts far enough ahead to fetch most of the first page. From the first scroll or key
// press on, covers are asked for a little ahead, so that they are there when they are reached.

import { el } from "./dom.js";

const AHEAD = "600px";

const waiting = new Map(); // a tile's .frame -> its <img>, which has no src yet
let margin = "0px";
let observer = watch();

function watch() {
  return new IntersectionObserver(
    (entries) => {
      for (const { isIntersecting, target } of entries) {
        const img = waiting.get(target);
        if (!isIntersecting || !img) continue;
        observer.unobserve(target);
        waiting.delete(target);
        img.src = img.dataset.src;
      }
    },
    { rootMargin: margin },
  );
}

function lookAhead() {
  if (margin === AHEAD) return;
  margin = AHEAD;
  observer.disconnect();
  observer = watch();
  for (const frame of waiting.keys()) observer.observe(frame);
}

// A window scroll only: a row or the ribbon scrolling sideways does not reach this listener.
window.addEventListener("scroll", lookAhead, { once: true, passive: true });
window.addEventListener("keydown", lookAhead, { once: true, capture: true });

/** The frame for one cover. `drawn` holds the URLs a redraw is replacing: those are already here, so set at once. */
export function coverFrame(url, drawn) {
  const img = el("img", { alt: "" });
  const frame = el("span", { class: "frame" }, img);
  if (drawn?.has(url)) img.src = url;
  else {
    img.dataset.src = url;
    waiting.set(frame, img);
    observer.observe(frame);
  }
  return frame;
}

/** A tile's cover changed: one that is still waiting goes on waiting, for the new picture. */
export function setCover(img, url) {
  img.dataset.src = url;
  if (img.hasAttribute("src")) img.src = url;
}

/** Call before the tiles in `container` are removed. Returns the URLs they had loaded. */
export function dropCovers(container) {
  for (const frame of waiting.keys()) {
    if (!container.contains(frame)) continue;
    observer.unobserve(frame);
    waiting.delete(frame);
  }
  return new Set([...container.querySelectorAll(".frame img[src]")].map((img) => img.getAttribute("src")));
}
