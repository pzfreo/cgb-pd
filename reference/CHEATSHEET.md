# Partdown 2 & PartUp 0.2.23 Quick-Reference Cheat Sheet

Start here to avoid reading all 12 reference chapters up front. Run `partup docs cheatsheet` or `partup docs <topic1> <topic2> --json` (25 canonical syntax cards) or open a specific file in `reference/partdown-2/` (`reference/partdown-3/index.md`) only when you need detailed options or edge cases.

## PartUp 0.2.23 CLI Commands (all accept `--json --compact`; `info`, `survey`, `inspect`, `audit`, `heal`, `render`, `diff` also accept `.step` directly)
- **Check**: `partup check model.part --json --compact` (returns `dimensions_mm`, `bbox_min_mm`, `bbox_max_mm`, `centroid_mm`, `volume_mm3`, computed `density_kg_m3`/`mass_g`/`mass_lb` whenever `material "..." (density: ...)` is declared, `faces`, `solids`, `topology` (`genus`, `voids`), 1-based `line`/`column`, inline `"hint"`, and `"nearest"` edge/face candidates on selector misses).
- **Audit (B-rep + mesh validity & defect localization)**: `partup audit FILE --json [--strict]` (checks `solid_invalid`, `self_intersection`, `open_mesh_edges`, `non_manifold_mesh_edges`, `non_manifold_mesh_vertices`, `untriangulated_faces`, `fine_tessellation_failed`, `edge_gap`, `corner_gap`, `sliver_face`, `thin_wall`, and reports `topology` plus 3D `location_mm` / `bbox_mm` / `faces` for each finding).
- **Heal dirty STEP inputs**: `partup heal INPUT.step -o OUTPUT.step --force --json [--strict] [--tolerance MM] [--max-move MM]` (runs opt-in STEP repair passes, writes healed AP214 STEP, and emits `defects_before`, `defects_after`, `actions`, `max_displacement_mm`, and `clean`).
- **Info + cross-sections**: `partup info FILE --json [--slices x|y|z[:N]]` (default 11 stations; reports `topology` (`genus`, `voids`) plus section areas & 2D extents along an axis).
- **Feature survey (semantic feature recognition)**: `partup survey FILE --json [--part N]` (recognizes holes, counterbores, bosses, pockets, slots, fillets, chamfers, repeated patterns, and PMI with exact dimensions & locations, plus top-level `hole_summary` with `through_count`, `blind_count`, and grouped diameters/axes).
- **Analytic B-rep & edge inspection**: `partup inspect FILE --json --compact [--planes] [--cylinders] [--cones] [--tori] [--edges] [--stacks] [--blends] [--cavities] [--near X,Y,Z --radius R]` (surfaces with bounds/spans/sense; `--edges` returns midpoints, lengths, curve kinds, radii, and dihedral angles `sharp`/`smooth`).
- **Built-in syntax lookup**: `partup docs cheatsheet` or `partup docs [TOPIC...] --json` (25 canonical Partdown 2/3 syntax cards, e.g. `partup docs fillet edges shell --json`).
- **Geometric, ranked feature & visual diff**: `partup diff A.step B.step --json [--render diff_sheet.png --view sheet [--clip ...] [--focus X,Y,Z --radius R] [--hidden-lines] [--grid] [--mm-per-px VAL] --force]` (accepts `.step` or `.part`; reports `unchanged`, volume/bbox/face/solid deltas, `changed_region_bbox_mm`, added/removed analytic surfaces, ranked `"analysis"` feature diffs, and pixel-exact Z-buffer visual diff renders where neutral gray = unchanged, emerald green = added, coral-red = removed).
- **Multi-view, line-art, close-up & section rendering**: `partup render FILE --json --force -o out.png [--view iso|iso-back|iso-bottom|front|back|right|left|top|bottom|sheet] [--line-art] [--hidden-lines] [--grid] [--mm-per-px VAL] [--clip [+-]x|y|z[=<mm>]] [--focus X,Y,Z --radius R | --box X0,Y0,Z0,X1,Y1,Z1] [--edges|--no-edges]` (`sheet` writes a 2×2 labeled iso/front/top/right contact sheet; `--line-art --hidden-lines --grid` renders white-background technical drawing silhouettes with dashed occluded edges and a calibrated mm scale bar; `--clip` is repeatable and renders warm-shaded section caps; `--focus`/`--radius` zooms tightly onto a target region).
- **Single-pass build + verify + render**: `partup build model.part --json --force -o output.step [--verify] [--render preview.png --view sheet [--clip ...] [--focus X,Y,Z --radius R]]` (compiles once, writes STEP and optional PNG, and with `--verify` round-trip audits the written STEP file immediately).

## Structure, Parameters & Expressions (`partdown-2/expressions.md`)
```text
partdown 2
part "Name" {
  param w: length = 50 in 10..200
  param a: angle = 30 deg
  param n: count = 6
  param k: ratio = 0.5
  let r = w / 2
  let pts = [[-10, 0], [10, 0]]
  let f = formula(x, is: rect(x, 10))
}
```
- Built-in math: `sin`, `cos`, `tan`, `asin`, `acos`, `atan`, `atan2`, `sqrt`, `abs`, `min`, `max`, `pi`, `deg`, `rad`.
- Units: lengths default to `mm`; angles require `deg` (or `rad`).

## Planes & Frames (`partdown-2/features.md`, `partdown-2/drilling.md`)
- Principal planes: `xy`, `xz`, `yz`; signed offset along normal: `xy(10)`, `xz(-5)`, `yz(20)`.
- Explicit frame: `place(origin:[x,y,z], z:[nx,ny,nz], x:[ux,uy,uz])` (right-handed; `y = z × x`) or point-selected planar face frame `place(base.near([x,y,z]), at: ...)`.
- Named feature caps: `plate.top`, `plate.bottom` (resolve world `±Z` planar faces independently of extrusion plane, including revolution caps), `plate.start`, `plate.end`, `plate.front`, `plate.back`, `plate.left`, `plate.right`, `pocket.floor` (finite blind cuts, `cut(above:/below:)`, and `split` floors).
- **Plane normal reminder**: `xy` normal is `+Z`; `yz` normal is `+X`; **`xz` normal is `-Y`** (so `cut` on `xz` travels along `-normal = +Y` unless `down:true` / reversed). Always confirm direction via `partup check` / `partup render --view sheet`.

## 2D Sketch Profiles & Boolean Regions (`partdown-2/profiles.md`, `partdown-2/paths.md`)
- Primitives: `rect(w, h, center:[x,y], corner:r)`, `circle(d:D, center:[x,y])` or `circle(r:R)`, `ellipse(w, h, center:[x,y])`, `ngon(n, across:W, center:[x,y], turn:A deg)`, `slot(from:[x1,y1], to:[x2,y2], width:W[, end_width:W2])`, `polygon([[x,y], ...], corner:r)`.
- Path outlines (auto-closed):
  `path([x0,y0], line([x1,y1]), arc([x2,y2], center:[cx,cy], way:ccw|cw), arc([x3,y3], through:[mx,my]), arc([x4,y4], radius:R, way:ccw|cw))`
  - Endpoints of `arc(..., center:..., way:...)` must lie at the same radius from `center` (use ≥9 decimal digits from `python3` or prefer `radius:` / `through:`); `way` is viewed from `+local Z`.
- Region operators: `a + b` (union), `a - b` (difference), `a & b` (intersection — including `ellipse(...)` in 2D Booleans!), `round(region, r)`, `offset(region, dist)` (`+` expand, `-` inset), `move(r, [dx,dy])`, `turn(r, A deg)`, `mirror(r, across:x|y)`.
- `path(...)` may freely mix `line(...)`, `arc(...)`, and `spline(...)` segments; `formula(...)` supports standard math (`sqrt`, `sin`, `cos`, `tan`, `abs`, `min`, `max`).
- 2D Patterns: `repeat(region, at:[[x,y], ...])`, `spin(region, count:N, around:[cx,cy])`, `spread(...)`, `spline([[x,y], ...])`.

## 3D Solid Features (`partdown-2/features.md`, `partdown-2/drilling.md`, `partdown-2/sweeps.md`, `partdown-2/imports.md`)
- `stock = import("input.step")` (or `import("input.step", origin:place(...), scale:[sx,sy,sz])` for placed/scaled `.step` or `.part` stock; additive sibling `import(...)` on non-empty stock unions cleanly into the running body; `cut(import: ...)` subtracts an imported tool).
- **Direct face edits (official Partdown 2/3, works directly on `stock.near([x,y,z])` or `+`-joined face sets)**:
  - `offset(stock.near([x,y,z]) + ..., by: d)` (unmasked whole-face offset along face normals — do NOT pass `within:`; for masked side patches use `offset(feat.side(...), by: d, within: mask)`)
  - `move(stock.near([x,y,z]) + ..., by: [dx, dy, dz])` (translate selected faces rigidly)
  - `delete(stock.near([x,y,z]) + ...)` (defeature/remove selected fillet, chamfer, or boss faces and heal adjacent faces)
  - `draft(faces, angle: A deg, from: xy(z) | frame)` (apply draft tilt to selected planar/cylindrical faces)
- `extrude(sketch, height[, down:true, both:true, draft:A deg])`
- `cut(sketch, depth:D[, from:F, draft:A deg, outside:true])`, through `cut(sketch)`, or planar trim `cut(above:xy(z0))` / `cut(below:xy(z0))`
- `revolve(sketch, axis:x|y|[u,v][, angle:A deg])` (keep profile on one side of axis)
- `hole(face_or_plane, at:[[x,y], ...], d:D | thread:"M3".."M12"[, depth:H, counterbore_d:CD, counterbore_depth:CH, countersink_d:CSD, countersink_angle:A deg])`
- `shell(open:[face, ...], wall:T)` (supports multi-feature and two-end lofted openings, including `top`/`bottom`/`.near(...)`) or closed inward `shell(wall:T)` (both Partdown 2 and 3)
- `loft([sk1, sk2, ...])` / `cut(loft:[sk1, sk2])` (monotonically ordered parallel sections)
- `tube(along:[[x,y,z], ...] | spline(...) | helix(...), d:OD[, wall:W, bend:R])`
- `sweep(sketch, along:[[x,y,z], ...] | spline(...)[, bend:R])` (`bend:` applies to polylines only)
- `split(by:xy|xz|yz|plane, half:0|1)` and feature patterns: `repeat(feat, ...)`, `mirror(feat, across:xy|xz|yz)`, `spin(feat, ...)`.

## Edge Selection & Finishes (`partdown-2/finishes.md`)
- `fillet(edges(...), r)`, variable-radius `fillet(edges(...), [r0, r1, ...], at: [p0, p1, ...])`, full-round `fillet(between: [f1, f2], full: f_mid)`.
- `chamfer(edges(...), d)`, two-distance `chamfer(edges(...), [d1, d2], along: face)`, distance-angle `chamfer(edges(...), d, angle: A deg, along: face)`.
- Reusable edge-set bindings: `let e = edges(...) + edges(...)`.
- Selectors: `edges(feat)`, `edges(feat, vertical|circular)`, `edges(feat.top)`, `edges(feat.left, feat.sides)`, `edges(featA, featB)`, `edges(near:[x,y,z])`.
- **Gotchas**:
  - `.floor` requires a **finite blind cut** (`E_MODEL: ... requires a finite cut` if cut is through).
  - Rolling fillets can fail at multi-face / curved-junction vertices — apply fillets before intersecting features cut across the edge, or select simpler edge loops.
  - Overlap/bury fused features by `0.5–1 mm` into parent stock if a tangent union produces `solids > 1`.

## Chapter Index (`reference/partdown-2/`)
`expressions.md` · `profiles.md` · `paths.md` · `features.md` · `drilling.md` · `finishes.md` · `sweeps.md` · `surfaces.md` · `imports.md` · `assemblies.md` · `materials.md` · `export.md` · and `../partdown-3/index.md`
