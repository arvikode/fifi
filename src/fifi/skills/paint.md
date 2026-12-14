---
name: paint-drawing
apps: mspaint
triggers: paint, mspaint, draw, sketch, canvas, fill, color, colour, brush, brushes, pencil
priority: 35
---
- Open `paint` first (optionally maximize), read `PAINT CANVAS BOUNDS (norm [0..1000])`, and keep every stroke and fill strictly inside that white rectangle (never in the dark border above it).
- Paint starts with thick dark Brush ink already active—you can sketch outlines immediately (if `Colour 1` is non-black, click palette swatch `'Black'` first; avoid switching to thin 1px `'Pencil'` unless drawing fine pupils/whiskers).
- Sketch ONE cohesive, cute colored dog (do NOT draw a second overlapping dog on top!): plan clear separated proportions (~200-350 norm units adjusted for 16:9 `dx ≈ 0.56 * dy`) in 1-2 batched `drag` calls (`path='x1,y1->x2,y2; ...'`, up to 36 strokes): e.g. large rounded head with two floppy ears at top-left/top-right, closed rounded torso/body below/beside head, 4 distinct legs/paws, raised wagging tail, plus eye circles, triangular nose, and smile inside the face. Keep fillable contours tightly closed.
- To color: look for exact swatch names in `ELEMENTS` (like `'Brown'`, `'Gold'`, `'Yellow'`, `'Orange'`, `'Red'`, `'Light yellow'`), click the swatch name directly (NOT `'Colour 1: ...'`), click `'Fill'`, then click strictly INSIDE each closed outline (`coordinate_only=true`). If a tool says `already active/selected`, proceed immediately to clicking inside the canvas!
- Check the visible screenshot after drawing/filling: never repeat `inspect(query='Canvas')`. Call `inspect` once with empty `target_label` only when finished, and only mark `done` if a complete, cute colored dog is actually visible.
