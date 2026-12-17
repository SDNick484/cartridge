// Star ratings (spec 10): a rating is 0.5 to 5 stars in halves. Drawn with the page's own CSS (a glyph filled by
// halves), so there is no icon font, no image and no CDN. The text a screen reader gets is always `starsText`.

export const STAR_COUNT = 5;

/** "3.5 of 5 stars", "1 of 5 stars"; "Not rated" for none. */
export function starsText(stars) {
  return stars ? `${stars} of ${STAR_COUNT} stars` : "Not rated";
}

/** "3.5 stars", "1 star": the short form for lists. */
export function starsLabel(stars) {
  return `${stars} ${stars === 1 ? "star" : "stars"}`;
}

/** Five stars drawn for `stars` (0 for none): a span of `.star` spans, each empty, half or fully filled. */
export function starRow(stars) {
  const row = document.createElement("span");
  row.className = "stars";
  row.setAttribute("aria-hidden", "true");
  for (let i = 0; i < STAR_COUNT; i += 1) row.append(document.createElement("span"));
  paintStars(row, stars);
  return row;
}

/** Repaints a row made by `starRow`, or the stars inside a control, for a new value. */
export function paintStars(row, stars) {
  [...row.children].forEach((star, i) => {
    const filled = stars - i;
    star.className = filled >= 1 ? "star on" : filled >= 0.5 ? "star half" : "star";
  });
}

/** A rating as it shows under a tile's title: the stars, with the text for a screen reader on the span. */
export function ratingBadge(stars) {
  const badge = document.createElement("span");
  badge.className = "tile-rating";
  badge.setAttribute("role", "img");
  badge.setAttribute("aria-label", `Rated ${starsText(stars)}`);
  badge.append(starRow(stars));
  return badge;
}
