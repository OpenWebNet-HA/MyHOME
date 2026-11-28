/**
 * The drawings of the calibration wizard (A-05, A-06, A-07…), one per illustration id.
 *
 * The screens pick an id per mockup code (`screen.illustration`); this module is the only place that
 * knows what an id looks like: an inline SVG from `panel-calibration-illustrations-svg.js` (generated from
 * the Figma exports), drawn at the Figma size (1×) where there is room, its box always the drawing's own ratio and its
 * left edge on the text's. Its colours are the `--wiz-ill-*` properties of the wizard: Home Assistant's theme colours.
 * Never a picture of the live position: the same drawing for every cover and every moment of the step.
 */
const asset = (name) => { const url = new URL(name, import.meta.url); url.search = new URL(import.meta.url).search; return url.href; };
const { SVG } = await import(asset("panel-calibration-illustrations-svg.js"));

/** Width and height in px of each drawing in the Figma frames, rounded. Where the export is at 1× (its viewBox the
 * same size) they are the viewBox's, so the drawing is shown at scale 1; the window's masters (540 and 320 wide) are
 * shown at the size of their instance in the mockups. */
export const ILLUSTRATIONS = {
  "window-closed": { width: 259, height: 250 },
  "two-runs": { width: 552, height: 346 },
  "lift-sequence": { width: 555, height: 161 },
  "descent-sequence": { width: 525, height: 147 },
  "ascent-sequence": { width: 557, height: 142 },
  "lift-zoom": { width: 290, height: 222 },
  "curtain-open-tape": { width: 207, height: 200 },
  "curtain-partial-tape": { width: 207, height: 200 },
  check: { width: 208, height: 201 },
  "lift-sequence-mobile": { width: 338, height: 229 },
  // The edge at a quarter, half and three quarters with the tape (the ascent's quarter apart), and
  // the ascent and descent of a cover without slats.
  "curtain-tape-quarter": { width: 207, height: 200 },
  "curtain-tape-half": { width: 207, height: 200 },
  "curtain-tape-three-quarters": { width: 207, height: 200 },
  "curtain-tape-quarter-ascent": { width: 207, height: 200 },
  "ascent-sequence-no-slats": { width: 558, height: 143 },
  "descent-sequence-no-slats": { width: 528, height: 148 },
  // The touch versions (the hand on the ①/② pill instead of the pointer), laid out for the phone's column.
  "two-runs-mobile": { width: 552, height: 346 },
  "ascent-sequence-mobile": { width: 339, height: 203 },
  "descent-sequence-mobile": { width: 300, height: 211 },
  "descent-sequence-no-slats-mobile": { width: 301, height: 211 },
};

/** Drawings with a touch version (the «Interazione» pill with the hand, as the phone's buttons are laid out): shown
 * on a touch screen or in a narrow window, the stylesheet decides. A cover without slats rises to the same picture
 * (fully open, its slats are not seen), so both ascents share one touch version. */
export const PHONE_VERSION = {
  "two-runs": "two-runs-mobile",
  "lift-sequence": "lift-sequence-mobile",
  "ascent-sequence": "ascent-sequence-mobile",
  "ascent-sequence-no-slats": "ascent-sequence-mobile",
  "descent-sequence": "descent-sequence-mobile",
  "descent-sequence-no-slats": "descent-sequence-no-slats-mobile",
};

export { SVG };

/** The drawing of one illustration id, described as a whole for assistive technology. */
export function illustrationMarkup(id, label, escape, { small = false } = {}) {
  const one = (name, kind = "") => {
    // A drawing a little smaller than the others (A-08), so that its field is seen without scrolling.
    const extra = `${kind}${small ? " is-small" : ""}`;
    const size = ILLUSTRATIONS[name], svg = SVG[name];
    if (!size || !svg) return "";
    // The box takes the drawing's own ratio (its viewBox's, not the rounded size's): never an empty band inside it,
    // whatever squeezes it. The stylesheet sets its width from these two: the Figma width at most, the column's, and the
    // width the allowed height leaves (so a box limited in height narrows too). Pinned top left as a safety.
    // The ratio is set too: with only width and height attributes some browsers (Safari) keep the full height when the
    // column is narrower than the drawing, and it overlaps the text under it.
    const [, , boxWidth, boxHeight] = (svg.match(/viewBox="([^"]+)"/)?.[1] ?? `0 0 ${size.width} ${size.height}`).split(/\s+/);
    return svg.replace(/^<svg /, `<svg class="wiz-illustration${extra}" data-illustration="${escape(name)}" role="img" aria-label="${escape(label)}" width="${size.width}" height="${size.height}" preserveAspectRatio="xMinYMin meet" style="--wiz-drawing-w: ${size.width}; --wiz-drawing-ratio: ${boxWidth} / ${boxHeight}; aspect-ratio: ${boxWidth} / ${boxHeight}" focusable="false" `);
  };
  // A drawing with a touch version: both are in the page and the stylesheet shows one (touch screen or narrow window:
  // the touch one), so a resize or a turned tablet needs no redraw.
  const phone = PHONE_VERSION[id];
  return phone && SVG[phone] ? one(id, " wiz-ill-wide") + one(phone, " wiz-ill-phone") : one(id);
}
