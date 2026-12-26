# Partdown 2 Quick-Reference Cheat Sheet (PartUp 0.2.5)

Start here to avoid reading all 12 reference chapters up front. Open a specific file in `reference/partdown-2/` (or `reference/partdown-3/index.md`) only when you need detailed options or edge cases.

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
- Explicit frame: `place(origin:[x,y,z], z:[nx,ny,nz], x:[ux,uy,uz])` (right-handed; `y = z × x`).
- Named feature caps: `plate.top`, `plate.bottom`, `plate.front`, `plate.back`, `plate.left`, `plate.right`, `pocket.floor` (finite blind cuts only!).
- **Plane normal reminder**: `xy` normal is `+Z`; `yz` normal is `+X`; **`xz` normal is `-Y`** (so `cut` on `xz` travels along `-normal = +Y` unless `down:true` / reversed). Always confirm direction via `partup info` / `partup render`.

## 2D Sketch Profiles & Boolean Regions (`partdown-2/profiles.md`, `partdown-2/paths.md`)
- Primitives: `rect(w, h, center:[x,y], corner:r)`, `circle(d:D, center:[x,y])` or `circle(r:R)`, `ellipse(w, h, center:[x,y])`, `ngon(n, across:W, center:[x,y], turn:A deg)`, `slot(from:[x1,y1], to:[x2,y2], width:W[, end_width:W2])`, `polygon([[x,y], ...], corner:r)`.
- Path outlines (auto-closed):
  `path([x0,y0], line([x1,y1]), arc([x2,y2], center:[cx,cy], way:ccw|cw), arc([x3,y3], via:[mx,my]), arc([x4,y4], r:R, way:ccw|cw))`
  - Endpoints of `arc(..., center:..., way:...)` must lie at the same radius from `center`; `way` is viewed from `+local Z`.
- Region operators: `a + b` (union), `a - b` (difference), `a * b` (intersection), `round(region, r)`, `offset(region, dist)` (`+` expand, `-` inset), `move(r, [dx,dy])`, `turn(r, A deg)`, `mirror(r, across:x|y)`.
- 2D Patterns: `repeat(region, at:[[x,y], ...])`, `spin(region, count:N, around:[cx,cy])`, `spread(...)`, `spline([[x,y], ...])`.

## 3D Solid Features (`partdown-2/features.md`, `partdown-2/drilling.md`, `partdown-2/sweeps.md`)
- `extrude(sketch, height[, down:true, both:true, draft:A deg])`
- `cut(sketch, depth:D[, from:F, draft:A deg, outside:true])` or through `cut(sketch)`
- `revolve(sketch, axis:x|y|[u,v][, angle:A deg])` (keep profile on one side of axis)
- `hole(face_or_plane, at:[[x,y], ...], d:D[, depth:H, counterbore_d:CD, counterbore_depth:CH, countersink_d:CSD])`
- `shell(open:[face, ...], wall:T)` (open shells; Partdown 3 adds closed inward shells)
- `loft([sk1, sk2, ...])` / `cut(loft:[sk1, sk2])` (monotonically ordered parallel sections)
- `tube(along:[[x,y,z], ...] | spline(...) | helix(...), d:OD[, wall:W, bend:R])`
- `sweep(sketch, along:[[x,y,z], ...][, bend:R])`
- Named booleans: `union(a, b)`, `difference(a, b)`, `intersection(a, b)`, `split(by:xy|xz|yz|plane, half:0|1)`.
- Feature patterns: `repeat(feat, ...)`, `mirror(feat, across:xy|xz|yz)`, `spin(feat, ...)`.

## Edge Selection & Finishes (`partdown-2/finishes.md`)
- `fillet(edges(...), r)` and `chamfer(edges(...), d)` (Partdown 3 adds two-distance chamfers & vertical cap `draft`).
- Selectors: `edges(feat)`, `edges(feat, vertical|circular)`, `edges(feat.top)`, `edges(feat.left, feat.sides)`, `edges(featA, featB)`, `edges(near:[x,y,z])`.
- **Gotchas**:
  - `.floor` requires a **finite blind cut** (`E_MODEL: ... requires a finite cut` if cut is through).
  - Rolling fillets can fail at multi-face / curved-junction vertices (`kernel: unsupported: a blend whose edge ends where more than one other face meets it...`) — apply fillets before intersecting features cut across the edge, or break into simpler edge loops.
  - Overlap/bury fused features by `0.5–1 mm` into parent stock if a tangent union produces `solids > 1`.

## Multi-View & Section Inspection Trick (with single-view `partup render`)
`partup render` uses one fixed isometric camera. To inspect interior section relief or the underside without touching `model.part`, render tiny scratch wrappers:
```text
// scratch/sec_xz.part — slice in half to check internal walls/depths
partdown 2
part "SecXZ" {
  s = import("model.part")
  c = split(by:xz, half:0)
}
```
```text
// scratch/bottom.part — flip upside-down to inspect underside features
partdown 2
part "Bottom" {
  s = import("output.step", origin:place(origin:[0,0,0], z:[0,0,-1], x:[1,0,0]))
}
```

## Chapter Index (`reference/partdown-2/`)
`expressions.md` · `profiles.md` · `paths.md` · `features.md` · `drilling.md` · `finishes.md` · `sweeps.md` · `surfaces.md` · `imports.md` · `assemblies.md` · `materials.md` · `export.md` · and `../partdown-3/index.md`
