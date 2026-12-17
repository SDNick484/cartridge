// Images from the clipboard (spec 10): a paste event's picture, or the async clipboard read where the browser offers it.
//
// Nothing here takes view state: the caller decides what the picture is for and whether it may be sent. Only image
// data is read. Text, links and HTML on the clipboard are never fetched, so the "no cover from a URL" rule holds here
// as it does on the server. Nothing is converted: the bytes read are the bytes the caller gets.

/** The image on a paste event as a File, or null when the paste carries no image. */
export function imageFromPaste(event) {
  const items = event?.clipboardData?.items;
  if (!items) return null;
  for (const item of items) {
    if (item.kind === "file" && item.type.startsWith("image/")) return item.getAsFile();
  }
  return null;
}

/** True where the browser offers the async clipboard read: a secure context only, so not a plain http LAN address. */
export function canReadClipboardImage() {
  return window.isSecureContext === true && typeof navigator.clipboard?.read === "function";
}

/**
 * The first image on the clipboard as a Blob, or null when it holds no image. Rejects when the browser refuses
 * the read (permission, focus), so the caller can say so.
 */
export async function readClipboardImage() {
  const items = await navigator.clipboard.read();
  for (const item of items) {
    const type = item.types.find((t) => t.startsWith("image/"));
    if (type) return item.getType(type);
  }
  return null;
}
