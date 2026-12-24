//! Group-aware view-plan optimizer (th-e48 Chair Line, #1233; th-kss golden ladder).
//!
//! Replaces the fixed template catalog. The job is an optimization problem:
//! choose a set of cameras and arbitrary rectangular panels packed into the
//! 2048x2048 pixel budget, maximising certainty per texel for the lowest pixel
//! and camera expenditure, where certainty includes the coherent bake's
//! one-camera-per-coplanar-group rule.
//!
//! Samples: one canonical sample per occupied atlas pixel (stable ownership,
//! deterministic under shuffled triangle order), weighted by world surface area
//! per texel. Groups: coplanar triangle patches (bake's grouping, canonically
//! relabelled).
//!
//! For option o = (direction, panel rect w x h):
//!   k[o]    = w*h / (frame_w_m * frame_h_m), pixels per m^2 at face-on
//!   q[t,o]  = visible * positive_cosine * min(1, world_area_per_texel * cos * k)
//!   H[g,o]  = area-weighted fraction of group g seen with cos >= 0.5
//!   A[g,o]  = area-weighted mean q over all group samples (zeros included) * H[g,o]
//!   F(S)    = 0.4 * sum_t w[t] max_S q[t,o] + 0.6 * sum_g W[g] max_S A[g,o]
//!
//! Panel sizing follows marginal coverage (th-kss): each candidate direction is
//! projected through the mesh bbox for its natural aspect (capped 1:4..4:1);
//! panel sides follow a golden (phi) ladder from a 1024 hero down to a tail
//! (floor 256 px = 0.25k, 16 px quantisation; th-dfe Evans review "Cameras too
//! small": no generator render smaller than 0.25k). Directions are picked
//! greedily by marginal certainty, then pixel area is allocated by marginal
//! certainty per pixel; rectangles are guillotine-packed, never gridded, and a
//! flat object may stop at two views. Shortlisted plans are re-verified at
//! their actual w x h with a simulation of the coherent bake's winner + owner
//! fallback.

use std::collections::{HashMap, HashSet};

use crate::bake::{self, Rect};
use crate::fit::{self, Bbox};
use crate::geom::Mesh;
use crate::views::{self, Camera};

pub const PROBE: usize = 192;
pub const GOOD_COS: f32 = 0.5;
pub const OBJECTIVE_SAMPLE_W: f64 = 0.4;
pub const OBJECTIVE_GROUP_W: f64 = 0.6;
/// Small retention weight for the four golden directions (ties and near-ties).
pub const GOLDEN_BONUS: f64 = 0.005;
/// Camera count is a cost: taking one more camera must buy at least this
/// fraction of the reference objective (all candidate directions) to pay for
/// itself. Without it, tiny (<1%) coverage gains escalate 4-view objects to
/// 13-16 cameras (th-31t review reject "too many cameras").
pub const VIEW_COST_FRAC: f64 = 0.01;
/// Feasibility may not fall more than this fraction below the golden-4
/// baseline seen/good counts; the objective (and group floors) do the rest.
pub const BASELINE_SLACK: f64 = 0.01;
/// Strong reward for closing a per-group coverage-floor shortfall (dominates
/// ordinary certainty gains so no visible face is left behind).
pub const GROUP_PENALTY: f64 = 20.0;
pub const BUDGET_W: usize = 2048;
pub const BUDGET_H: usize = 2048;
pub const BUDGET_PX: usize = BUDGET_W * BUDGET_H;
/// Hero panel side (geometric-mean side for non-square panels).
pub const HERO_SIDE: usize = 1024;
/// Smallest allowed panel side: 256 px (0.25k). Evans review 2026-12-24 on
/// job a62297cb8ce5 ("Cameras too small"): "MOSS can't do versions that
/// small. .25k is the smallest a render is allowed to be. Cap the minimum
/// size." The tail tile delivers colour only, but never below 0.25k.
pub const MIN_SIDE: usize = 256;
/// Panel sides are multiples of this many pixels.
pub const QUANT: usize = 16;
/// Panel aspect (w/h) is capped to [1/MAX_ASPECT, MAX_ASPECT].
pub const MAX_ASPECT: f32 = 4.0;
pub const MIN_VIEWS: usize = 2;
pub const MAX_VIEWS: usize = 16;
/// A group needs at least this share of the sample table to carry a coverage
/// floor: below it, the face is a sliver (e.g. the 32 knurl ridges on a knob)
/// and thousands of such floors cannot be met by a bounded view count. Small
/// groups still contribute to the objective, just not as hard constraints.
pub const GROUP_MIN_FRAC: usize = 200; // 1 / GROUP_MIN_FRAC of samples
/// Depth/MOSS sheets are padded up to this multiple.
pub const SHEET_ALIGN: usize = 64;
/// Golden ratio: adjacent ladder sides shrink by ~phi.
pub const PHI: f32 = 1.618_034;
/// Multiplier for input geometry tagged low-priority (th-01o): such faces keep
/// colour coverage and can still get a small tile, but their sample/group
/// weights drop so they cannot win the hero or carry coverage floors.
pub const LOW_PRIORITY_WEIGHT: f32 = 0.1;
/// A candidate direction whose visible surface weight is at least this share
/// low-priority is kept at the smallest ladder rung: it still delivers colour
/// coverage for the tagged faces, but can never buy or fill its way to hero.
pub const LOW_PRIORITY_DIR_SHARE: f32 = 0.9;

#[derive(Clone)]
pub struct Sample {
    pub x: usize,
    pub y: usize,
    pub p: [f32; 3],
    pub n: [f32; 3],
    pub group: usize,
    /// world surface area this sample represents (m^2 per atlas texel)
    pub weight: f32,
    /// true when all four UV neighbours belong to the same group (not a face edge)
    pub interior: bool,
    /// true when the input mesh was tagged low-priority (th-01o)
    pub low_priority: bool,
}

impl Sample {
    /// Objective weight: physical surface weight, times LOW_PRIORITY_WEIGHT
    /// for tagged geometry. Density (world area per texel) stays physical so
    /// the q term is unchanged; only the planner's preference drops.
    #[inline]
    pub fn obj_weight(&self) -> f32 {
        if self.low_priority { self.weight * LOW_PRIORITY_WEIGHT } else { self.weight }
    }
}

#[derive(Clone, Debug)]
pub struct PlanView {
    pub cam: Camera,
    pub rect: Rect,
    pub az: f32,
    pub el: f32,
    pub dir_id: usize,
    pub golden: bool,
    pub forced: bool,
}

#[derive(Clone, Debug, Default)]
pub struct PlanStats {
    pub seen: usize,
    pub good: usize,
    pub single: usize,
    pub groups95: usize,
    pub groups: usize,
    pub group_count: usize,
    /// samples seen by some camera but not by their group's coherent winner
    pub owner_fallback: usize,
    pub protected: usize,
    pub protected_ok: usize,
    pub group_targets: usize,
    pub group_targets_ok: usize,
    pub certainty_mean: f64,
    pub certainty_p05: f64,
    pub certainty_p50: f64,
    pub certainty_p95: f64,
}

#[derive(Clone, Debug)]
pub struct Plan {
    pub template: String,
    pub sheet_w: usize,
    pub sheet_h: usize,
    pub sheet_px: usize,
    pub views: Vec<PlanView>,
    pub objective: f64,
    pub stats: PlanStats,
}

#[derive(Clone, Debug)]
pub struct TemplateReport {
    pub name: String,
    pub sheet_w: usize,
    pub sheet_h: usize,
    pub px: usize,
    pub views: usize,
    pub objective: f64,
    pub feasible: bool,
    pub reason: String,
    pub stats: PlanStats,
}

#[derive(Clone, Debug)]
pub struct Optimization {
    pub plan: Plan,
    pub baseline: PlanStats,
    pub tried: Vec<TemplateReport>,
    pub candidates: usize,
    pub samples: usize,
    pub groups: usize,
}

// ---------------------------------------------------------------- ladder

/// Panel ladder sides (geometric-mean side of a panel), hero first: 1024,
/// 640, 400, 256 (each ~phi below the last, quantised to 16 px, floor
/// MIN_SIDE = 256 px = 0.25k).
pub fn ladder() -> Vec<usize> {
    let mut out = vec![HERO_SIDE];
    loop {
        let prev = *out.last().unwrap() as f32;
        let next = quant_side(prev / PHI);
        if next <= MIN_SIDE || next >= *out.last().unwrap() { break; }
        out.push(next);
    }
    if *out.last().unwrap() != MIN_SIDE { out.push(MIN_SIDE); }
    out
}

fn quant_side(v: f32) -> usize {
    let q = ((v / QUANT as f32).round() as usize) * QUANT;
    q.max(QUANT)
}

/// Panel (w, h) for a direction aspect and ladder side. Both sides are
/// multiples of QUANT, at least MIN_SIDE, and the aspect stays within
/// [1/MAX_ASPECT, MAX_ASPECT].
pub fn rect_for_aspect(aspect: f32, side: usize) -> (usize, usize) {
    let a = if aspect.is_finite() && aspect > 0.0 { aspect } else { 1.0 }
        .clamp(1.0 / MAX_ASPECT, MAX_ASPECT);
    let mut w = quant_side(side as f32 * a.sqrt()).max(MIN_SIDE);
    let mut h = quant_side(side as f32 / a.sqrt()).max(MIN_SIDE);
    if w > MAX_ASPECT as usize * h { w = MAX_ASPECT as usize * h; }
    if h > MAX_ASPECT as usize * w { h = MAX_ASPECT as usize * w; }
    (w, h)
}

// ---------------------------------------------------------------- packing

/// Deterministic MaxRects packer: place panel sizes (w, h) in the sheet,
/// largest area first, splitting every intersecting maximal free rectangle.
/// Arbitrary rects, never a grid. Returns rects in input order with x/y set,
/// or None if they do not fit.
pub fn pack_rects(sizes: &[(usize, usize)], sw: usize, sh: usize) -> Option<Vec<Rect>> {
    let mut order: Vec<usize> = (0..sizes.len()).collect();
    order.sort_by(|&a, &b| {
        let (aw, ah) = sizes[a];
        let (bw, bh) = sizes[b];
        (bw * bh).cmp(&(aw * ah))
            .then(bh.max(bw).cmp(&ah.max(aw)))
            .then(a.cmp(&b))
    });
    // maximal free rectangles as (x, y, w, h)
    let mut free: Vec<(usize, usize, usize, usize)> = vec![(0, 0, sw, sh)];
    let mut out = vec![Rect { x: 0, y: 0, w: 0, h: 0 }; sizes.len()];
    for &i in &order {
        let (w, h) = sizes[i];
        if w == 0 || h == 0 || w > sw || h > sh { return None; }
        // best short side fit, then long side fit
        let mut best: Option<(usize, usize, usize)> = None;
        for (fi, &(_, _, fw, fh)) in free.iter().enumerate() {
            if w > fw || h > fh { continue; }
            let lw = fw - w;
            let lh = fh - h;
            let key = (lw.min(lh), lw.max(lh));
            if best.map_or(true, |(bs, bl, bfi)| key < (bs, bl) || (key == (bs, bl) && fi < bfi)) {
                best = Some((key.0, key.1, fi));
            }
        }
        let Some((_, _, fi)) = best else { return None; };
        let (fx, fy, _, _) = free[fi];
        out[i] = Rect { x: fx, y: fy, w, h };
        let px0 = fx;
        let py0 = fy;
        let px1 = fx + w;
        let py1 = fy + h;
        let mut next: Vec<(usize, usize, usize, usize)> = Vec::with_capacity(free.len() + 4);
        for &(rx, ry, rw, rh) in &free {
            let rx1 = rx + rw;
            let ry1 = ry + rh;
            if px0 >= rx1 || px1 <= rx || py0 >= ry1 || py1 <= ry {
                next.push((rx, ry, rw, rh));
                continue;
            }
            if px0 > rx { next.push((rx, ry, px0 - rx, rh)); }
            if px1 < rx1 { next.push((px1, ry, rx1 - px1, rh)); }
            if py0 > ry { next.push((rx, ry, rw, py0 - ry)); }
            if py1 < ry1 { next.push((rx, py1, rw, ry1 - py1)); }
        }
        // prune free rects contained in another (or duplicates)
        let mut keep = vec![true; next.len()];
        for a in 0..next.len() {
            if !keep[a] { continue; }
            for b in 0..next.len() {
                if a == b || !keep[b] { continue; }
                let (ax, ay, aw, ah) = next[a];
                let (bx, by, bw, bh) = next[b];
                if ax >= bx && ay >= by && ax + aw <= bx + bw && ay + ah <= by + bh
                    && (a > b || (ax, ay, aw, ah) != (bx, by, bw, bh)) {
                    keep[a] = false;
                    break;
                }
            }
        }
        free = next.into_iter().enumerate().filter(|(i, _)| keep[*i]).map(|(_, r)| r).collect();
    }
    Some(out)
}

fn align_up(v: usize, a: usize) -> usize {
    ((v + a - 1) / a) * a
}

// ---------------------------------------------------------------- samples

fn canon_groups(meshes: &[Mesh]) -> (Vec<u32>, usize) {
    let raw = bake::coplanar_groups(meshes);
    // Deterministic group relabel: order groups by geometry sums, so shuffled
    // triangle order produces the same group ids.
    let mut sums: HashMap<u32, (usize, [f64; 3], [f64; 3], f64)> = HashMap::new();
    let mut base = 0usize;
    for m in meshes {
        for (ti, t) in m.indices.iter().enumerate() {
            let gid = raw.get(base + ti).copied().unwrap_or((base + ti) as u32);
            let (p0, p1, p2) = (m.positions[t[0] as usize], m.positions[t[1] as usize], m.positions[t[2] as usize]);
            let e1 = [p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]];
            let e2 = [p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]];
            let cr = [e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0]];
            let area = 0.5 * (cr[0] * cr[0] + cr[1] * cr[1] + cr[2] * cr[2]).sqrt();
            let e = sums.entry(gid).or_insert((0, [0.0; 3], [0.0; 3], 0.0));
            e.0 += 1;
            for k in 0..3 {
                e.1[k] += (p0[k] + p1[k] + p2[k]) as f64 / 3.0;
                e.2[k] += cr[k] as f64 * area as f64;
            }
            e.3 += area as f64;
        }
        base += m.indices.len();
    }
    let mut ids: Vec<u32> = sums.keys().copied().collect();
    ids.sort_by(|a, b| {
        let x = sums[a];
        let y = sums[b];
        let r = |v: f64| (v * 1e4).round();
        (r(x.3), r(x.1[0]), r(x.1[1]), r(x.1[2]), r(x.2[0]), r(x.2[1]), r(x.2[2]))
            .partial_cmp(&(r(y.3), r(y.1[0]), r(y.1[1]), r(y.1[2]), r(y.2[0]), r(y.2[1]), r(y.2[2])))
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let mut map: HashMap<u32, usize> = HashMap::new();
    for (i, g) in ids.iter().enumerate() { map.insert(*g, i); }
    let out: Vec<u32> = (0..raw.len()).map(|i| *map.get(&raw[i]).unwrap_or(&0) as u32).collect();
    (out, ids.len())
}

pub fn samples(meshes: &[Mesh], atlas: usize) -> (Vec<Sample>, usize) {
    let a = atlas as f32;
    let (groups, ngroups) = canon_groups(meshes);
    let mut owner: Vec<i64> = vec![-1; atlas * atlas]; // tri flat index (canonical id)
    let mut margin: Vec<f32> = vec![f32::NEG_INFINITY; atlas * atlas];
    let mut pos: Vec<[f32; 3]> = vec![[0.0; 3]; atlas * atlas];
    let mut nor: Vec<[f32; 3]> = vec![[0.0; 3]; atlas * atlas];
    let mut tri_key: Vec<(f64, [f64; 3], [f64; 3])> = Vec::new();
    let mut tri_samples: Vec<usize> = Vec::new();
    let mut tri_area: Vec<f32> = Vec::new();
    let mut tri_group: Vec<usize> = Vec::new();
    let mut tri_low: Vec<bool> = Vec::new();
    let mut base = 0usize;
    let mut global_tri = 0usize;
    for m in meshes {
        for (ti, t) in m.indices.iter().enumerate() {
            let p0 = m.positions[t[0] as usize];
            let p1 = m.positions[t[1] as usize];
            let p2 = m.positions[t[2] as usize];
            let uv0 = m.uvs[t[0] as usize];
            let uv1 = m.uvs[t[1] as usize];
            let uv2 = m.uvs[t[2] as usize];
            let e1 = [p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]];
            let e2 = [p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]];
            let cr = [e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0]];
            let ln = (cr[0] * cr[0] + cr[1] * cr[1] + cr[2] * cr[2]).sqrt();
            let area3 = 0.5 * ln;
            let fnrm = if ln > 1e-12 { [cr[0] / ln, cr[1] / ln, cr[2] / ln] } else { [0.0; 3] };
            let cen = [(p0[0] + p1[0] + p2[0]) / 3.0, (p0[1] + p1[1] + p2[1]) / 3.0, (p0[2] + p1[2] + p2[2]) / 3.0];
            tri_key.push((area3 as f64, cen.map(|x| x as f64), fnrm.map(|x| x as f64)));
            tri_area.push(area3);
            tri_samples.push(0);
            tri_group.push(groups.get(base + ti).copied().unwrap_or(0) as usize);
            tri_low.push(m.low_priority);
            tri_key[global_tri].1 = cen.map(|x| x as f64);
            // rasterize this face in UV space
            let auv = [uv0[0] * a, uv0[1] * a];
            let buv = [uv1[0] * a, uv1[1] * a];
            let cuv = [uv2[0] * a, uv2[1] * a];
            let x0 = auv[0].min(buv[0]).min(cuv[0]).floor().max(0.0) as i64;
            let x1 = auv[0].max(buv[0]).max(cuv[0]).ceil().min(a - 1.0) as i64;
            let y0 = auv[1].min(buv[1]).min(cuv[1]).floor().max(0.0) as i64;
            let y1 = auv[1].max(buv[1]).max(cuv[1]).ceil().min(a - 1.0) as i64;
            let den = (buv[1] - cuv[1]) * (auv[0] - cuv[0]) + (cuv[0] - buv[0]) * (auv[1] - cuv[1]);
            if den.abs() < 1e-12 { global_tri += 1; continue; }
            // half-texel edge tolerance, same spirit as bake::texels
            let eps = 0.25f32;
            for yy in y0..=y1 {
                for xx in x0..=x1 {
                    let px = xx as f32 + 0.5;
                    let py = yy as f32 + 0.5;
                    let w0 = ((buv[1] - cuv[1]) * (px - cuv[0]) + (cuv[0] - buv[0]) * (py - cuv[1])) / den;
                    let w1 = ((cuv[1] - auv[1]) * (px - cuv[0]) + (auv[0] - cuv[0]) * (py - cuv[1])) / den;
                    let w2 = 1.0 - w0 - w1;
                    // interior-first ownership: accept slightly negative edge weights,
                    // prefer the face that owns the pixel most deeply
                    let e12 = ((buv[0] - cuv[0]).powi(2) + (buv[1] - cuv[1]).powi(2)).sqrt().max(1e-6);
                    let e20 = ((cuv[0] - auv[0]).powi(2) + (cuv[1] - auv[1]).powi(2)).sqrt().max(1e-6);
                    let e01 = ((auv[0] - buv[0]).powi(2) + (auv[1] - buv[1]).powi(2)).sqrt().max(1e-6);
                    if w0 < -eps / e12 || w1 < -eps / e20 || w2 < -eps / e01 { continue; }
                    let m = w0.min(w1).min(w2);
                    let idx = yy as usize * atlas + xx as usize;
                    let better = if m > margin[idx] + 1e-6 {
                        true
                    } else if (m - margin[idx]).abs() <= 1e-6 {
                        let nk = (fnrm[0], fnrm[1], fnrm[2]);
                        let old = owner[idx] as usize;
                        let ok = if old < tri_key.len() {
                            let o = tri_key[old];
                            (nk.0 as f64, nk.1 as f64, nk.2 as f64) < (o.2[0], o.2[1], o.2[2])
                        } else { true };
                        ok
                    } else { false };
                    if better {
                        margin[idx] = m;
                        owner[idx] = global_tri as i64;
                        let p = [w0 * p0[0] + w1 * p1[0] + w2 * p2[0],
                                 w0 * p0[1] + w1 * p1[1] + w2 * p2[1],
                                 w0 * p0[2] + w1 * p1[2] + w2 * p2[2]];
                        pos[idx] = p;
                        nor[idx] = fnrm;
                        tri_samples[global_tri] += 1;
                    }
                }
            }
            global_tri += 1;
        }
        base += m.indices.len();
    }
    // group grid for interior ownership (4 neighbours same group, all occupied)
    let mut ggrid = vec![usize::MAX; atlas * atlas];
    for idx in 0..owner.len() {
        if owner[idx] >= 0 {
            ggrid[idx] = tri_group[owner[idx] as usize];
        }
    }
    let mut out = Vec::new();
    for idx in 0..owner.len() {
        let o = owner[idx];
        if o < 0 { continue; }
        let ti = o as usize;
        let n = tri_samples[ti].max(1) as f32;
        let low_priority = tri_low.get(ti).copied().unwrap_or(false);
        let weight = tri_area[ti] / n;
        let (x, y) = (idx % atlas, idx / atlas);
        let g = tri_group[ti];
        let interior = x > 0 && y > 0 && x + 1 < atlas && y + 1 < atlas
            && ggrid[idx - 1] == g && ggrid[idx + 1] == g
            && ggrid[idx - atlas] == g && ggrid[idx + atlas] == g;
        out.push(Sample { x, y, p: pos[idx], n: nor[idx], group: g, weight, interior, low_priority });
    }
    (out, ngroups)
}

// ---------------------------------------------------------------- candidates

#[derive(Clone, Debug)]
struct DirGeom {
    az: f32,
    el: f32,
    golden: bool,
    dist: f32,
    base: Camera,
    shift_center: [f32; 3],
    x0: f32,
    x1: f32,
    y0: f32,
    y1: f32,
    natural_aspect: f32,
    probe_cam: Camera,
    probe_w: usize,
    probe_h: usize,
    margin: f32,
}

impl DirGeom {
    /// Camera fitted to the projected mesh outline with an arbitrary panel
    /// aspect, matching `fit::fit_camera` (same shift, margin and scale rule).
    fn camera_for_aspect(&self, aspect: f32) -> Camera {
        let a = if aspect.is_finite() && aspect > 0.0 { aspect } else { 1.0 }
            .clamp(1.0 / MAX_ASPECT, MAX_ASPECT);
        let dx = (self.x1 - self.x0).max(1e-6);
        let dy = (self.y1 - self.y0).max(1e-6);
        let width_m = dx.max(dy * a) * self.margin;
        views::camera_aspect(self.az, self.el, self.shift_center, self.dist, width_m, a)
    }
    fn camera_for_rect(&self, w: usize, h: usize) -> Camera {
        self.camera_for_aspect(w as f32 / h.max(1) as f32)
    }
}

fn dir_geom(meshes: &[Mesh], bbox: &Bbox, az: f32, el: f32, golden: bool, margin: f32) -> DirGeom {
    let center = bbox.center();
    let size = bbox.size();
    let size_safe = if size.is_finite() && size > 0.0 { size } else { 1.0 };
    let margin = if margin.is_finite() && margin >= 1.0 { margin } else { 1.15 };
    let dist = size_safe * 4.0;
    let base = views::camera(az, el, center, dist, 1.0);
    let eps = size_safe * 1e-4 + 1e-12;
    let (mut x0, mut x1) = (f32::INFINITY, f32::NEG_INFINITY);
    let (mut y0, mut y1) = (f32::INFINITY, f32::NEG_INFINITY);
    let mut n = 0usize;
    for m in meshes {
        for p in &m.positions {
            if p[0] < bbox.min[0] - eps || p[0] > bbox.max[0] + eps
                || p[1] < bbox.min[1] - eps || p[1] > bbox.max[1] + eps
                || p[2] < bbox.min[2] - eps || p[2] > bbox.max[2] + eps {
                continue;
            }
            let (x, y, _) = base.project(*p);
            x0 = x0.min(x); x1 = x1.max(x);
            y0 = y0.min(y); y1 = y1.max(y);
            n += 1;
        }
    }
    if n == 0 {
        let e = size_safe.max(1e-6) * 0.5;
        x0 = -e; x1 = e; y0 = -e; y1 = e;
    }
    let dx = (x1 - x0).max(1e-6);
    let dy = (y1 - y0).max(1e-6);
    let natural_aspect = (dx / dy).clamp(1.0 / MAX_ASPECT, MAX_ASPECT);
    let cx = 0.5 * (x0 + x1);
    let cy = 0.5 * (y0 + y1);
    let shift_center = [
        center[0] + base.right[0] * cx + base.up[0] * cy,
        center[1] + base.right[1] * cx + base.up[1] * cy,
        center[2] + base.right[2] * cx + base.up[2] * cy,
    ];
    let mut dg = DirGeom {
        az, el, golden, dist, base, shift_center,
        x0, x1, y0, y1, natural_aspect,
        probe_cam: base, probe_w: PROBE, probe_h: PROBE, margin,
    };
    let pc = dg.camera_for_aspect(natural_aspect);
    let (pw, ph) = if natural_aspect >= 1.0 {
        (PROBE, ((PROBE as f32 / natural_aspect).round() as usize).max(8))
    } else {
        (((PROBE as f32 * natural_aspect).round() as usize).max(8), PROBE)
    };
    dg.probe_cam = pc;
    dg.probe_w = pw;
    dg.probe_h = ph;
    dg
}

fn add_dir(list: &mut Vec<(f32, f32, bool)>, az: f32, el: f32, golden: bool) -> usize {
    let a = az.rem_euclid(360.0);
    let e = el.clamp(-89.0, 89.0);
    let (ar, er) = (a.to_radians(), e.to_radians());
    let d = [er.cos() * ar.cos(), er.sin(), er.cos() * ar.sin()];
    for (i, (pa, pe, _)) in list.iter().enumerate() {
        let (pr, er2) = (pa.to_radians(), pe.to_radians());
        let pd = [er2.cos() * pr.cos(), er2.sin(), er2.cos() * pr.sin()];
        let dot = d[0] * pd[0] + d[1] * pd[1] + d[2] * pd[2];
        if dot > 0.9997 { return i; }
    }
    list.push((a, e, golden));
    list.len() - 1
}

fn candidate_directions(samples: &[Sample], ngroups: usize) -> Vec<(f32, f32, bool)> {
    let mut out: Vec<(f32, f32, bool)> = Vec::new();
    for (az, el) in views::golden(4, -70.0, 70.0) { add_dir(&mut out, az, el, true); }
    for (az, el) in [(0.0, 0.0), (90.0, 0.0), (180.0, 0.0), (270.0, 0.0), (0.0, 70.0), (0.0, -70.0)] {
        add_dir(&mut out, az, el, false);
    }
    for i in 0..64 {
        let z = 1.0 - 2.0 * (i as f32 + 0.5) / 64.0;
        let el = z.asin().to_degrees();
        let az = (i as f32 * 137.507) % 360.0;
        add_dir(&mut out, az, el, false);
    }
    // Every face group's own normal (the targeted offset pass adds better angles
    // for groups that are still poorly covered).
    let mut gstats: Vec<(usize, f32, [f32; 3])> = vec![(0, 0.0, [0.0; 3]); ngroups];
    for s in samples {
        let e = &mut gstats[s.group];
        e.0 += 1; e.1 += s.weight;
        for k in 0..3 { e.2[k] += s.n[k] * s.weight; }
    }
    let mut order: Vec<usize> = (0..ngroups).filter(|&g| gstats[g].0 > 0).collect();
    order.sort_by(|&a, &b| gstats[b].1.total_cmp(&gstats[a].1).then(a.cmp(&b)));
    for &g in &order {
        let n = gstats[g].2;
        let l = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]).sqrt().max(1e-9);
        let n = [n[0] / l, n[1] / l, n[2] / l];
        let base_az = n[2].atan2(n[0]).to_degrees().rem_euclid(360.0);
        let base_el = n[1].clamp(-1.0, 1.0).asin().to_degrees().clamp(-85.0, 85.0);
        add_dir(&mut out, base_az, base_el, false);
    }
    out
}

fn group_normal(samples: &[Sample], gi: usize) -> [f32; 3] {
    let mut n = [0.0f32; 3];
    for s in samples {
        if s.group == gi { for k in 0..3 { n[k] += s.n[k] * s.weight; } }
    }
    let l = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]).sqrt().max(1e-9);
    [n[0] / l, n[1] / l, n[2] / l]
}

fn normal_angles(n: [f32; 3]) -> (f32, f32) {
    let az = n[2].atan2(n[0]).to_degrees().rem_euclid(360.0);
    let el = n[1].clamp(-1.0, 1.0).asin().to_degrees().clamp(-85.0, 85.0);
    (az, el)
}

/// q8 for one sample at one direction/level (same formula the old catalog
/// tables used, computed inline so the cache does not store a full table).
#[inline]
fn q8_of(s: &Sample, c8: u8, k: f32, res_scale: f32) -> u8 {
    let c = c8 as f32 / 255.0;
    let dens = (s.weight * res_scale * c * k).min(1.0);
    (c * dens * 255.0).round().clamp(0.0, 255.0) as u8
}

struct Cache {
    dirs: Vec<DirGeom>,
    samples: Vec<Sample>,
    ngroups: usize,
    group_w: Vec<f32>,
    group_obj_w: Vec<f32>,
    group_low: Vec<bool>,
    /// dir_low_share[di] = share of visible surface weight tagged low-priority
    dir_low_share: Vec<f32>,
    /// per direction: sparse (sample index, visible cos*255) pairs
    base: Vec<Vec<(u32, u8)>>,
    /// H[dir][group] = area-weighted fraction of the group seen at cos >= 0.5
    /// (zero for a direction that only partly sees a group that can be seen whole)
    h: Vec<Vec<f32>>,
    /// full[dir][group] = this direction sees every interior sample of the face
    full: Vec<Vec<bool>>,
    /// full_any[group] = some candidate direction sees the whole face
    full_any: Vec<bool>,
    /// A[dir][level][group]
    a: Vec<Vec<Vec<f32>>>,
    /// pixels per m^2 at face-on for [dir][level]
    k: Vec<Vec<f32>>,
    /// panel (w,h) for [dir][level]
    rects: Vec<Vec<(usize, usize)>>,
    levels: Vec<usize>,
    h_ach: Vec<f32>,
    target_h: Vec<f32>,
    res_scale: f32,
    sample_scale: f64,
}

fn build_cache(meshes: &[Mesh], bbox: &Bbox, margin: f32, samples: &[Sample], ngroups: usize,
               levels: &[usize], dirs_raw: &[(f32, f32, bool)], res_scale: f32) -> Cache {
    let dirs: Vec<DirGeom> = dirs_raw.iter()
        .map(|&(az, el, golden)| dir_geom(meshes, bbox, az, el, golden, margin))
        .collect();
    let n = samples.len();
    let mut group_w = vec![0.0f32; ngroups];
    let mut group_low = vec![false; ngroups];
    for s in samples {
        group_w[s.group] += s.weight;
        if s.low_priority { group_low[s.group] = true; }
    }
    let group_obj_w: Vec<f32> = (0..ngroups).map(|g| {
        if group_low[g] { group_w[g] * LOW_PRIORITY_WEIGHT } else { group_w[g] }
    }).collect();
    let nlev = levels.len();
    let mut base: Vec<Vec<(u32, u8)>> = Vec::with_capacity(dirs.len());
    // Pass 1: geometric visibility of each sample from each candidate direction.
    for d in &dirs {
        let pw = d.probe_w;
        let ph = d.probe_h;
        let depth = views::render_rect(meshes, &d.probe_cam, pw, ph);
        let tol = d.probe_cam.scale / pw as f32 * 1.5;
        let mut b: Vec<(u32, u8)> = Vec::new();
        for (si, s) in samples.iter().enumerate() {
            let cos = -(s.n[0] * d.probe_cam.fwd[0] + s.n[1] * d.probe_cam.fwd[1] + s.n[2] * d.probe_cam.fwd[2]);
            if cos <= 0.0 { continue; }
            let (x, y, z) = d.probe_cam.project(s.p);
            let (u, v) = d.probe_cam.uv(x, y);
            if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
            let px = ((u * pw as f32) as usize).min(pw - 1);
            let py = (((1.0 - v) * ph as f32) as usize).min(ph - 1);
            let idx = py * pw + px;
            if depth.mask[idx] == 0 { continue; }
            if z > depth.z[idx] + tol { continue; }
            let c8 = (cos.min(1.0) * 255.0).round().clamp(0.0, 255.0) as u8;
            if c8 == 0 { continue; }
            b.push((si as u32, c8));
        }
        base.push(b);
    }
    // Face occlusion check (Evans review 2026-12-22 Shadows, th-4vj; re-measured
    // on the wall lamp 3cd45ca5 th-yih Bad shot choice): a direction that sees
    // only part of a coplanar face group contributes nothing on that face (the
    // bake discards all of its input there), so it earns no coverage/certainty
    // for the group and the planner looks for a position that sees it whole.
    // Groups no candidate sees whole keep the old partial-visibility scoring.
    let mut g_int_total = vec![0usize; ngroups];
    let mut g_all_total = vec![0usize; ngroups];
    for smp in samples {
        g_all_total[smp.group] += 1;
        if smp.interior { g_int_total[smp.group] += 1; }
    }
    let mut full = vec![vec![false; ngroups]; dirs.len()];
    let mut full_any = vec![false; ngroups];
    for di in 0..dirs.len() {
        let mut vis_int = vec![0usize; ngroups];
        let mut vis_all = vec![0usize; ngroups];
        for &(si, c8) in &base[di] {
            if c8 == 0 { continue; }
            let g = samples[si as usize].group;
            vis_all[g] += 1;
            if samples[si as usize].interior { vis_int[g] += 1; }
        }
        for g in 0..ngroups {
            let ok = if g_int_total[g] > 0 {
                vis_int[g] + g_int_total[g] / 100 >= g_int_total[g]
            } else {
                vis_all[g] + g_all_total[g] / 100 >= g_all_total[g]
            };
            full[di][g] = ok;
            if ok { full_any[g] = true; }
        }
    }
    // Drop partial-view samples on groups that have a whole-face candidate so every
    // downstream consumer (objective, marginal, allocation, reference) agrees.
    for di in 0..dirs.len() {
        base[di].retain(|&(si, _)| {
            let g = samples[si as usize].group;
            !full_any[g] || full[di][g]
        });
    }
    // Pass 2: H/A per direction/level over the eligible samples.
    let mut h: Vec<Vec<f32>> = Vec::with_capacity(dirs.len());
    let mut a: Vec<Vec<Vec<f32>>> = Vec::with_capacity(dirs.len());
    let mut kfull: Vec<Vec<f32>> = Vec::with_capacity(dirs.len());
    let mut rects: Vec<Vec<(usize, usize)>> = Vec::with_capacity(dirs.len());
    for (di, d) in dirs.iter().enumerate() {
        let b = &base[di];
        let mut sumgood = vec![0.0f64; ngroups];
        let mut cosv = vec![0f32; n];
        for &(si, c8) in b {
            let idx = si as usize;
            cosv[idx] = c8 as f32 / 255.0;
            if c8 as f32 / 255.0 >= GOOD_COS { sumgood[samples[idx].group] += samples[idx].weight as f64; }
        }
        let hv: Vec<f32> = (0..ngroups).map(|g| {
            if group_w[g] > 0.0 { (sumgood[g] / group_w[g] as f64) as f32 } else { 0.0 }
        }).collect();
        let mut ad: Vec<Vec<f32>> = Vec::with_capacity(nlev);
        let mut kd: Vec<f32> = Vec::with_capacity(nlev);
        let mut rd: Vec<(usize, usize)> = Vec::with_capacity(nlev);
        for &side in levels {
            let (w, hh) = rect_for_aspect(d.natural_aspect, side);
            let cam = d.camera_for_rect(w, hh);
            let frame_area = (cam.scale * (cam.scale / cam.aspect)).max(1e-9);
            let kk = (w * hh) as f32 / frame_area;
            let mut sumq = vec![0.0f64; ngroups];
            for &(si, _) in b {
                let idx = si as usize;
                let c = cosv[idx];
                let dens = (samples[idx].weight * res_scale * c * kk).min(1.0);
                let val = c * dens;
                sumq[samples[idx].group] += samples[idx].weight as f64 * val as f64;
            }
            let mut av = vec![0.0f32; ngroups];
            for g in 0..ngroups {
                if group_w[g] <= 0.0 { continue; }
                let meanq = sumq[g] / group_w[g] as f64;
                av[g] = (meanq * hv[g] as f64) as f32;
            }
            ad.push(av);
            kd.push(kk);
            rd.push((w, hh));
        }
        h.push(hv);
        a.push(ad);
        kfull.push(kd);
        rects.push(rd);
    }
    let mut h_ach = vec![0.0f32; ngroups];
    for g in 0..ngroups {
        h_ach[g] = h.iter().map(|hv| hv[g]).fold(0.0f32, f32::max);
    }
    // Per-group coverage floor: every group that is meaningfully visible from
    // anywhere must reach 90% of its achievable good-angle coverage (capped at
    // the 95% coherent target). Groups below 10% achievable are effectively
    // enclosed, and groups below 0.5% of the sample table are slivers (knurl
    // ridges, bevel rims): neither is given a floor.
    let mut group_n = vec![0usize; ngroups];
    for s in samples { group_n[s.group] += 1; }
    let min_group_n = (samples.len() / GROUP_MIN_FRAC).max(1);
    let mut target_h = vec![0.0f32; ngroups];
    for g in 0..ngroups {
        let ach = h_ach[g];
        target_h[g] = if !group_low[g] && ach >= 0.10 && group_n[g] >= min_group_n {
            (0.90 * ach).min(0.95)
        } else { 0.0 };
    }
    let dir_low_share: Vec<f32> = base.iter().map(|b| {
        let (mut all, mut low) = (0.0f64, 0.0f64);
        for &(si, _) in b {
            let s = &samples[si as usize];
            all += s.weight as f64;
            if s.low_priority { low += s.weight as f64; }
        }
        if all > 0.0 { (low / all) as f32 } else { 0.0 }
    }).collect();
    Cache { dirs, samples: samples.to_vec(), ngroups, group_w, group_obj_w, group_low, dir_low_share,
            base, h, full, full_any,
            a, k: kfull, rects, levels: levels.to_vec(), h_ach, target_h, res_scale, sample_scale: 1.0 }
}

fn objective_arrays(cache: &Cache, plan: &[(usize, usize)]) -> (Vec<f32>, Vec<f32>, Vec<f32>, f64) {
    let n = cache.samples.len();
    let mut bq = vec![0f32; n];
    let mut ba = vec![0f32; cache.ngroups];
    let mut bh = vec![0f32; cache.ngroups];
    for &(dir, lev) in plan {
        let kk = cache.k[dir][lev];
        for &(si, c8) in &cache.base[dir] {
            let idx = si as usize;
            let v = q8_of(&cache.samples[idx], c8, kk, cache.res_scale) as f32 / 255.0;
            if v > bq[idx] { bq[idx] = v; }
        }
        let av = &cache.a[dir][lev];
        for g in 0..cache.ngroups {
            if av[g] > ba[g] { ba[g] = av[g]; }
        }
        let hv = &cache.h[dir];
        for g in 0..cache.ngroups {
            if hv[g] > bh[g] { bh[g] = hv[g]; }
        }
    }
    let mut f = 0.0f64;
    let sc = cache.sample_scale;
    for i in 0..n {
        f += OBJECTIVE_SAMPLE_W * cache.samples[i].obj_weight() as f64 * sc * bq[i] as f64;
    }
    for g in 0..cache.ngroups {
        let wg = cache.group_obj_w[g] as f64 * sc;
        f += OBJECTIVE_GROUP_W * wg * ba[g] as f64;
        let short = (cache.target_h[g] - bh[g]).max(0.0) as f64;
        f -= GROUP_PENALTY * wg * short;
    }
    let golds = plan.iter().filter(|(d, _)| cache.dirs[*d].golden).count();
    f += GOLDEN_BONUS * golds as f64;
    (bq, ba, bh, f)
}

fn marginal(cache: &Cache, cand: (usize, usize), bq: &[f32], ba: &[f32], bh: &[f32]) -> f64 {
    let mut gain = 0.0f64;
    let sc = cache.sample_scale;
    let kk = cache.k[cand.0][cand.1];
    for &(si, c8) in &cache.base[cand.0] {
        let idx = si as usize;
        let v = q8_of(&cache.samples[idx], c8, kk, cache.res_scale) as f32 / 255.0;
        if v > bq[idx] {
            gain += OBJECTIVE_SAMPLE_W * cache.samples[idx].obj_weight() as f64 * sc * (v - bq[idx]) as f64;
        }
    }
    let av = &cache.a[cand.0][cand.1];
    for g in 0..cache.ngroups {
        if av[g] > ba[g] {
            gain += OBJECTIVE_GROUP_W * cache.group_obj_w[g] as f64 * sc * (av[g] - ba[g]) as f64;
        }
    }
    let hv = &cache.h[cand.0];
    for g in 0..cache.ngroups {
        let t = cache.target_h[g];
        if t <= 0.0 || bh[g] >= t { continue; }
        let new_bh = bh[g].max(hv[g]);
        let old_def = (t - bh[g]).max(0.0) as f64;
        let new_def = (t - new_bh).max(0.0) as f64;
        gain += GROUP_PENALTY * cache.group_obj_w[g] as f64 * sc * (old_def - new_def);
    }
    if cache.dirs[cand.0].golden { gain += GOLDEN_BONUS; }
    gain
}

fn better_cand(a: (f64, bool, usize), b: (f64, bool, usize)) -> bool {
    let tol = 1e-9 * (1.0 + a.0.abs().max(b.0.abs()));
    if a.0 > b.0 + tol { return true; }
    if a.0 < b.0 - tol { return false; }
    if a.1 != b.1 { return a.1; } // prefer a golden direction on a tie
    a.2 < b.2
}

// ---------------------------------------------------------------- allocation

/// Allocate ladder levels for `dirs` by marginal coverage: panel area follows
/// the marginal objective gain each view bought when it was added (hero
/// largest, tail down to the colour-only floor), snapped to the golden ladder;
/// the total is kept inside the 2048x2048 budget, then any remaining budget
/// upgrades the highest marginal-gain-per-pixel step until the objective stops
/// improving.
fn allocate_levels(cache: &Cache, dirs: &[usize], pinned_n: usize, forced_n: usize,
                   gains: &[f64]) -> Vec<usize> {
    let nlev = cache.levels.len();
    let last = nlev - 1;
    let mut levs = vec![last; dirs.len()];
    // Pinned views start at rung 0 = hero: the first `forced_n` are
    // caller-forced shots, `forced_n..pinned_n` are protected owners. Below,
    // the budget shrink loop keeps both kinds at hero as long as any non-pinned
    // panel can shrink; then protected pinned panels step down, and forced
    // pinned panels step down only when even that cannot fit. A pinned shot is
    // never removed.
    for vi in 0..pinned_n.min(dirs.len()) { levs[vi] = 0; }
    let mmax = (pinned_n..dirs.len())
        .map(|vi| gains.get(vi).copied().unwrap_or(0.0).max(0.0))
        .fold(0.0f64, f64::max);
    if mmax > 0.0 {
        for vi in pinned_n..dirs.len() {
            let m = gains.get(vi).copied().unwrap_or(0.0).max(0.0);
            if m <= 0.0 { continue; }
            let side_target = HERO_SIDE as f32 * ((m / mmax).sqrt() as f32);
            let mut best_lev = last;
            let mut best_d = f32::INFINITY;
            for (li, &side) in cache.levels.iter().enumerate() {
                let dd = (side as f32 / side_target).ln().abs();
                if dd < best_d { best_d = dd; best_lev = li; }
            }
            levs[vi] = best_lev;
        }
    }
    for vi in pinned_n..dirs.len() {
        if cache.dir_low_share[dirs[vi]] >= LOW_PRIORITY_DIR_SHARE { levs[vi] = last; }
    }
    let area_of = |vi: usize, lev: usize| -> usize {
        let (w, h) = cache.rects[dirs[vi]][lev];
        w * h
    };
    let mut total: usize = (0..dirs.len()).map(|vi| area_of(vi, levs[vi])).sum();
    // Shrink the largest panels until the budget fits: non-pinned first, then
    // protected pinned, then forced pinned only if unavoidable.
    let tier_of = |vi: usize| -> u8 {
        if vi >= pinned_n { 0 } else if vi >= forced_n { 1 } else { 2 }
    };
    while total > BUDGET_PX {
        let mut pick: Option<(usize, usize)> = None;
        for tier in 0..3u8 {
            for vi in 0..dirs.len() {
                if levs[vi] >= last || tier_of(vi) != tier { continue; }
                let a = area_of(vi, levs[vi]);
                if pick.map_or(true, |(ba, bv)| a > ba || (a == ba && vi < bv)) {
                    pick = Some((a, vi));
                }
            }
            if pick.is_some() { break; }
        }
        match pick {
            Some((_, vi)) => {
                let old_a = area_of(vi, levs[vi]);
                levs[vi] += 1;
                total = total - old_a + area_of(vi, levs[vi]);
            }
            None => break,
        }
    }
    // Spend any remaining budget on the best marginal-gain-per-pixel upgrade.
    let n = cache.samples.len();
    let ng = cache.ngroups;
    let sc = cache.sample_scale;
    loop {
        // top-1 / top-2 of every sample and group across the current views,
        // so excluding one view is O(1) per entry.
        let mut b1 = vec![0u8; n];
        let mut b2 = vec![0u8; n];
        let mut own = vec![u16::MAX; n];
        let mut a1 = vec![0f32; ng];
        let mut a2 = vec![0f32; ng];
        let mut aown = vec![u16::MAX; ng];
        for vi in 0..dirs.len() {
            let d = dirs[vi];
            let lev = levs[vi];
            let kk = cache.k[d][lev];
            for &(si, c8) in &cache.base[d] {
                let val = q8_of(&cache.samples[si as usize], c8, kk, cache.res_scale);
                if val == 0 { continue; }
                let idx = si as usize;
                if val > b1[idx] {
                    b2[idx] = b1[idx];
                    b1[idx] = val;
                    own[idx] = vi as u16;
                } else if val == b1[idx] {
                    if own[idx] != vi as u16 && val > b2[idx] { b2[idx] = val; }
                } else if val > b2[idx] {
                    b2[idx] = val;
                }
            }
            let av = &cache.a[d][lev];
            for g in 0..ng {
                let val = av[g];
                if val > a1[g] {
                    a2[g] = a1[g];
                    a1[g] = val;
                    aown[g] = vi as u16;
                } else if val == a1[g] {
                    if aown[g] != vi as u16 && val > a2[g] { a2[g] = val; }
                } else if val > a2[g] {
                    a2[g] = val;
                }
            }
        }
        let mut best: Option<(f64, usize, usize, usize)> = None;
        for vi in 0..dirs.len() {
            if vi < pinned_n { continue; } // pinned views stay at the hero size
            let cur = levs[vi];
            if cur == 0 { continue; }
            let d = dirs[vi];
            if cache.dir_low_share[d] >= LOW_PRIORITY_DIR_SHARE { continue; }
            let (ow, oh) = cache.rects[d][cur];
            let area_o = ow * oh;
            let kcur = cache.k[d][cur];
            // Try every higher rung, not just one step: a small tile can be
            // dominated at the next rung and only pay off a jump or two up.
            for cand in 0..cur {
            let (cw, ch) = cache.rects[d][cand];
            let area_c = cw * ch;
            let dpx = area_c.saturating_sub(area_o);
            if dpx == 0 || total + dpx > BUDGET_PX { continue; }
            let kcand = cache.k[d][cand];
            let mut df = 0.0f64;
            for &(si, c8) in &cache.base[d] {
                let idx = si as usize;
                let ex = if own[idx] == vi as u16 { b2[idx] } else { b1[idx] } as f32 / 255.0;
                let qc = q8_of(&cache.samples[idx], c8, kcur, cache.res_scale) as f32 / 255.0;
                let qn = q8_of(&cache.samples[idx], c8, kcand, cache.res_scale) as f32 / 255.0;
                let dc = (qc - ex).max(0.0) - (qn - ex).max(0.0);
                if dc != 0.0 {
                    df -= OBJECTIVE_SAMPLE_W * cache.samples[idx].obj_weight() as f64 * sc * dc as f64;
                }
            }
            let acur = &cache.a[d][cur];
            let acand = &cache.a[d][cand];
            for g in 0..ng {
                let ex = if aown[g] == vi as u16 { a2[g] } else { a1[g] };
                let cur_v = acur[g].max(ex);
                let new_v = acand[g].max(ex);
                if new_v > cur_v {
                    df += OBJECTIVE_GROUP_W * cache.group_obj_w[g] as f64 * sc * (new_v - cur_v) as f64;
                }
            }
            if df <= 1e-12 { continue; }
            let score = df / dpx as f64;
            let better = match best {
                None => true,
                Some((bs, bvi, _, _)) => {
                    let tol = 1e-15 * (1.0 + bs.abs().max(score.abs()));
                    score > bs + tol || ((score - bs).abs() <= tol && vi < bvi)
                }
            };
            if better { best = Some((score, vi, cand, dpx)); }
            }
        }
        match best {
            Some((_, vi, cand, dpx)) => {
                levs[vi] = cand;
                total += dpx;
            }
            None => break,
        }
    }
    levs
}

fn pack_levels(cache: &Cache, dirs: &[usize], levs: &mut [usize], pinned_n: usize,
               forced_n: usize) -> Option<(Vec<Rect>, usize, usize)>
{
    let nlev = cache.levels.len();
    loop {
        let sizes: Vec<(usize, usize)> = (0..dirs.len())
            .map(|vi| cache.rects[dirs[vi]][levs[vi]]).collect();
        if pack_rects(&sizes, BUDGET_W, BUDGET_H).is_some() {
            break;
        }
        // Fragmentation: shrink the panel whose one-rung downgrade costs the
        // least objective until the rects pack: non-pinned first, then
        // protected pinned, then forced pinned only if unavoidable.
        let cur_plan: Vec<(usize, usize)> = (0..dirs.len()).map(|i| (dirs[i], levs[i])).collect();
        let fcur = objective_arrays(cache, &cur_plan).3;
        let tier_of = |vi: usize| -> u8 {
            if vi >= pinned_n { 0 } else if vi >= forced_n { 1 } else { 2 }
        };
        let mut pick: Option<(f64, usize)> = None;
        for pass in 0..3u8 {
            for vi in 0..dirs.len() {
                if levs[vi] >= nlev - 1 || tier_of(vi) != pass { continue; }
                let mut pl = cur_plan.clone();
                pl[vi] = (dirs[vi], levs[vi] + 1);
                let loss = fcur - objective_arrays(cache, &pl).3;
                if pick.map_or(true, |(bl, bvi)| loss < bl - 1e-12
                    || ((loss - bl).abs() <= 1e-12 && vi < bvi)) {
                    pick = Some((loss, vi));
                }
            }
            if pick.is_some() { break; }
        }
        match pick {
            Some((_, vi)) => levs[vi] += 1,
            None => return None,
        }
    }
    // The repair above can leave a large pool of freed pixels (and views at the
    // floor rung) even while the sheet still has room.  Spend that room on the
    // best objective-per-pixel rung upgrades that keep the rect set packable;
    // stop when nothing improves.  (th-udp: 13 knurl views stuck at the then
    // 80x80 floor with 38% of the sheet empty.)
    loop {
        let cur_plan: Vec<(usize, usize)> = (0..dirs.len()).map(|i| (dirs[i], levs[i])).collect();
        let fcur = objective_arrays(cache, &cur_plan).3;
        let mut best: Option<(f64, i64, usize, usize)> = None;
        for vi in 0..dirs.len() {
            if vi < pinned_n { continue; }
            let cur = levs[vi];
            if cur == 0 { continue; }
            if cache.dir_low_share[dirs[vi]] >= LOW_PRIORITY_DIR_SHARE { continue; }
            let cur_area = {
                let (w, h) = cache.rects[dirs[vi]][cur];
                w * h
            };
            for cand in 0..cur {
                let mut nlevs = levs.to_vec();
                nlevs[vi] = cand;
                let sizes: Vec<(usize, usize)> = (0..dirs.len())
                    .map(|j| cache.rects[dirs[j]][nlevs[j]]).collect();
                if pack_rects(&sizes, BUDGET_W, BUDGET_H).is_none() { continue; }
                let nd = (cache.rects[dirs[vi]][cand].0 * cache.rects[dirs[vi]][cand].1) as i64;
                let dpx = nd - cur_area as i64;
                if dpx <= 0 { continue; }
                let np: Vec<(usize, usize)> = (0..dirs.len()).map(|j| (dirs[j], nlevs[j])).collect();
                let df = objective_arrays(cache, &np).3 - fcur;
                if df < -1e-12 { continue; }
                // Objective-plateau (q-saturated) upgrades pay no objective
                // gain but still buy effective resolution and fill the sheet
                // (Evans: scale up existing views to fill the page). Rank by
                // gain per pixel, then prefer the larger area and earlier view.
                let score = if df > 1e-12 { df / dpx as f64 } else { 0.0 };
                let better = match best {
                    None => true,
                    Some((bs, bdp, bvi, _)) => {
                        let tol = 1e-15 * (1.0 + bs.abs().max(score.abs()));
                        score > bs + tol
                            || ((score - bs).abs() <= tol
                                && (dpx > bdp || (dpx == bdp && vi < bvi)))
                    }
                };
                if better { best = Some((score, dpx, vi, cand)); }
            }
        }
        match best {
            Some((_, _, vi, cand)) => levs[vi] = cand,
            None => break,
        }
    }
    let sizes: Vec<(usize, usize)> = (0..dirs.len())
        .map(|vi| cache.rects[dirs[vi]][levs[vi]]).collect();
    let rects = pack_rects(&sizes, BUDGET_W, BUDGET_H)?;
    let ext_w = rects.iter().map(|r| r.x + r.w).max().unwrap_or(1);
    let ext_h = rects.iter().map(|r| r.y + r.h).max().unwrap_or(1);
    let sw = align_up(ext_w, SHEET_ALIGN).min(BUDGET_W);
    let sh = align_up(ext_h, SHEET_ALIGN).min(BUDGET_H);
    Some((rects, sw, sh))
}

// ---------------------------------------------------------------- verification

fn full_cos(meshes: &[Mesh], cam: &Camera, w: usize, h: usize, samples: &[Sample]) -> Vec<u8> {
    let d = views::render_rect(meshes, cam, w, h);
    let tol = cam.scale / w.max(1) as f32 * 1.5;
    let mut out = vec![0u8; samples.len()];
    for (si, s) in samples.iter().enumerate() {
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        if cos <= 1e-3 { continue; }
        let (x, y, z) = cam.project(s.p);
        let (u, v) = cam.uv(x, y);
        if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
        let px = ((u * w as f32) as usize).min(w - 1);
        let py = (((1.0 - v) * h as f32) as usize).min(h - 1);
        let idx = py * w + px;
        if d.mask[idx] == 0 { continue; }
        if z > d.z[idx] + tol { continue; }
        out[si] = (cos.min(1.0) * 255.0).round().clamp(0.0, 255.0) as u8;
    }
    out
}

fn quantile(sorted: &[f64], q: f64) -> f64 {
    if sorted.is_empty() { return 0.0; }
    let i = ((sorted.len() - 1) as f64 * q).round() as usize;
    sorted[i.min(sorted.len() - 1)]
}

fn protected_groups(samples: &[Sample], ngroups: usize, baseline: &[(Vec<u8>, bool)]) -> (Vec<usize>, Vec<Vec<u8>>) {
    let n = samples.len();
    let mut size = vec![0usize; ngroups];
    let mut vis = vec![0usize; ngroups];
    let mut single = vec![0usize; ngroups];
    let mut masks: Vec<Vec<u8>> = Vec::new();
    for (m, _) in baseline { masks.push(m.clone()); }
    let th = (GOOD_COS * 255.0).round() as u8;
    let mut goodc = vec![vec![0usize; ngroups]; masks.len()];
    for i in 0..n {
        let g = samples[i].group;
        size[g] += 1;
        if masks.iter().any(|m| m[i] > 0) { vis[g] += 1; }
        for (ci, m) in masks.iter().enumerate() {
            if m[i] >= th { goodc[ci][g] += 1; }
        }
    }
    for g in 0..ngroups {
        single[g] = goodc.iter().map(|c| c[g]).max().unwrap_or(0);
    }
    let total: usize = size.iter().sum();
    let min_size = (total / 100).max(1000);
    let mut group_low = vec![false; ngroups];
    for s in samples { if s.low_priority { group_low[s.group] = true; } }
    let prot: Vec<usize> = (0..ngroups).filter(|&g| {
        if group_low[g] || size[g] < min_size { return false; }
        let vf = vis[g] as f64 / size[g] as f64;
        let sf = single[g] as f64 / size[g] as f64;
        vf >= 0.90 && sf >= 0.90 && sf < 0.95
    }).collect();
    (prot, masks)
}

/// Clamped projected pixel density per sample for one view (same formula as the q term).
fn dens_for(samples: &[Sample], cam: &Camera, w: usize, h: usize, res_scale: f32) -> Vec<f32> {
    let frame_area = (cam.scale * (cam.scale / cam.aspect)).max(1e-9);
    let k = (w * h) as f32 / frame_area;
    samples.iter().map(|s| {
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        (s.weight * res_scale * cos.max(0.05) * k).min(1.0)
    }).collect()
}

/// Which cameras see every interior sample of each coplanar face group?
/// (Same face occlusion rule the bake uses: a camera that sees only part of a
/// plane is discarded on that face.) If a group has no interior samples the
/// whole group is tested.
fn full_visibility(samples: &[Sample], masks: &[Vec<u8>], ngroups: usize) -> Vec<Vec<bool>> {
    let n = samples.len();
    let mut total = vec![0usize; ngroups];
    let mut itotal = vec![0usize; ngroups];
    for s in samples {
        total[s.group] += 1;
        if s.interior { itotal[s.group] += 1; }
    }
    let mut vis_i = vec![vec![0usize; ngroups]; masks.len()];
    let mut vis_a = vec![vec![0usize; ngroups]; masks.len()];
    for (ci, m) in masks.iter().enumerate() {
        for i in 0..n {
            if m[i] > 0 {
                let g = samples[i].group;
                vis_a[ci][g] += 1;
                if samples[i].interior { vis_i[ci][g] += 1; }
            }
        }
    }
    (0..masks.len()).map(|ci| (0..ngroups).map(|g| {
        if itotal[g] > 0 { vis_i[ci][g] + itotal[g] / 100 >= itotal[g] }
        else { vis_a[ci][g] + total[g] / 100 >= total[g] }
    }).collect()).collect()
}

fn stats_from_masks(mas: &[Vec<u8>], dens: &[Vec<f32>], samples: &[Sample], ngroups: usize) -> PlanStats {
    let n = samples.len();
    let th = (GOOD_COS * 255.0).round() as u8;
    let mut seen = vec![false; n];
    let mut good = vec![false; n];
    let mut best_q = vec![0f32; n];
    for m in mas {
        for i in 0..n {
            let v = m[i];
            if v > 0 { seen[i] = true; }
            if v >= th { good[i] = true; }
            let q = v as f32 / 255.0;
            if q > best_q[i] { best_q[i] = q; }
        }
    }
    let mut size = vec![0usize; ngroups];
    let mut single = vec![0usize; ngroups];
    let mut good_c = vec![vec![0usize; ngroups]; mas.len()];
    for i in 0..n {
        let g = samples[i].group;
        size[g] += 1;
        for (ci, m) in mas.iter().enumerate() {
            if m[i] >= th { good_c[ci][g] += 1; }
        }
    }
    // Face occlusion rule: only cameras that see the whole face are eligible
    // for it; groups no camera sees whole keep the old partial selection.
    let fullc = full_visibility(samples, mas, ngroups);
    let any_full: Vec<bool> = (0..ngroups).map(|g| (0..mas.len()).any(|ci| fullc[ci][g])).collect();
    for g in 0..ngroups {
        single[g] = (0..mas.len()).filter(|&ci| !any_full[g] || fullc[ci][g])
            .map(|ci| good_c[ci][g]).max().unwrap_or(0);
    }
    let mut winner = vec![0usize; ngroups];
    for g in 0..ngroups {
        if size[g] == 0 { continue; }
        let mut best = -1.0f64;
        for (ci, m) in mas.iter().enumerate() {
            if any_full[g] && !fullc[ci][g] { continue; }
            let mut score = 0.0f64; let mut cnt = 0usize;
            for i in 0..n {
                if samples[i].group != g { continue; }
                let face = (m[i] as f32 / 255.0).max(0.05) as f64;
                if m[i] > 0 { cnt += 1; score += face * if ci < dens.len() { dens[ci][i] as f64 } else { 1.0 }; }
            }
            let w = score * (cnt as f64 / size[g] as f64);
            if w > best + 1e-12 { best = w; winner[g] = ci; }
        }
    }
    let mut owner_fallback = 0usize;
    for g in 0..ngroups {
        let m = &mas[winner[g]];
        for i in 0..n {
            if samples[i].group != g || !seen[i] || !samples[i].interior { continue; }
            if m[i] == 0 { owner_fallback += 1; }
        }
    }
    let groups = (0..ngroups).filter(|&g| size[g] > 0).count();
    let groups95 = (0..ngroups).filter(|&g| size[g] > 0 && single[g] as f64 >= 0.95 * size[g] as f64).count();
    let mut qsf: Vec<f64> = best_q.iter().map(|&x| x as f64).collect();
    qsf.sort_by(|a, b| a.total_cmp(b));
    let mean = qsf.iter().sum::<f64>() / qsf.len().max(1) as f64;
    PlanStats {
        seen: seen.iter().filter(|&&b| b).count(),
        good: good.iter().filter(|&&b| b).count(),
        single: single.iter().sum(),
        groups95,
        groups,
        group_count: ngroups,
        owner_fallback,
        protected: 0,
        protected_ok: 0,
        group_targets: 0,
        group_targets_ok: 0,
        certainty_mean: mean,
        certainty_p05: quantile(&qsf, 0.05),
        certainty_p50: quantile(&qsf, 0.50),
        certainty_p95: quantile(&qsf, 0.95),
    }
}

// ---------------------------------------------------------------- optimize

fn group_h_for_cam(meshes: &[Mesh], cam: &Camera, samples: &[Sample], indices: &[usize],
                    group_w: f32) -> f32 {
    if group_w <= 0.0 || indices.is_empty() { return 0.0; }
    let depth = views::render(meshes, cam, PROBE);
    let tol = cam.scale / PROBE as f32 * 1.5;
    let mut sum = 0.0f32;
    let mut int_total = 0usize;
    let mut int_vis = 0usize;
    let mut all_total = 0usize;
    let mut all_vis = 0usize;
    for &si in indices {
        let s = &samples[si];
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        let mut vis = false;
        if cos > 1e-3 {
            let (x, y, z) = cam.project(s.p);
            let (u, v) = cam.uv(x, y);
            if (0.0..1.0).contains(&u) && (0.0..1.0).contains(&v) {
                let px = ((u * PROBE as f32) as usize).min(PROBE - 1);
                let py = (((1.0 - v) * PROBE as f32) as usize).min(PROBE - 1);
                let idx = py * PROBE + px;
                if depth.mask[idx] == 1 && z <= depth.z[idx] + tol { vis = true; }
            }
        }
        all_total += 1;
        if vis { all_vis += 1; }
        if s.interior { int_total += 1; if vis { int_vis += 1; } }
        if vis && cos >= GOOD_COS { sum += s.weight; }
    }
    if int_total > 0 && int_vis + int_total / 100 < int_total { return 0.0; }
    if int_total == 0 && all_vis + all_total / 100 < all_total { return 0.0; }
    sum / group_w
}

/// th-31t camera-cost reference: all candidate directions scored as if each
/// had the old square 2048 tile, so VIEW_COST_FRAC keeps its calibrated meaning
/// while the ladder itself changes panel sizes.
fn reference_objective(cache: &Cache) -> f64 {
    let n = cache.samples.len();
    let ng = cache.ngroups;
    let mut bq = vec![0f32; n];
    let mut ba = vec![0f32; ng];
    let mut bh = vec![0f32; ng];
    for di in 0..cache.dirs.len() {
        let d = &cache.dirs[di];
        let cam = d.camera_for_aspect(1.0);
        let frame_area = (cam.scale * cam.scale).max(1e-9);
        let kref = (BUDGET_W * BUDGET_H) as f32 / frame_area;
        let mut sumq = vec![0.0f64; ng];
        for &(si, c8) in &cache.base[di] {
            let idx = si as usize;
            let s = &cache.samples[idx];
            let c = c8 as f32 / 255.0;
            let dens = (s.weight * cache.res_scale * c * kref).min(1.0);
            let val = c * dens;
            let q8 = (val * 255.0).round().clamp(0.0, 255.0) as u8 as f32 / 255.0;
            if q8 > bq[idx] { bq[idx] = q8; }
            sumq[s.group] += s.weight as f64 * val as f64;
        }
        for g in 0..ng {
            let hv = cache.h[di][g];
            if hv > bh[g] { bh[g] = hv; }
            if cache.group_w[g] > 0.0 {
                let av = ((sumq[g] / cache.group_w[g] as f64) * hv as f64) as f32;
                if av > ba[g] { ba[g] = av; }
            }
        }
    }
    let sc = cache.sample_scale;
    let mut f = 0.0f64;
    for i in 0..n {
        f += OBJECTIVE_SAMPLE_W * cache.samples[i].obj_weight() as f64 * sc * bq[i] as f64;
    }
    for g in 0..ng {
        let wg = cache.group_obj_w[g] as f64 * sc;
        f += OBJECTIVE_GROUP_W * wg * ba[g] as f64;
        let short = (cache.target_h[g] - bh[g]).max(0.0) as f64;
        f -= GROUP_PENALTY * wg * short;
    }
    let golds = cache.dirs.iter().filter(|d| d.golden).count();
    f += GOLDEN_BONUS * golds as f64;
    f
}

fn group_targets_check(cache: &Cache, all_samples: &[Sample], ngroups: usize,
                        masks: &[Vec<u8>], full_size: &[usize]) -> (usize, usize, Vec<String>) {
    let th = (GOOD_COS * 255.0).round() as u8;
    let full_n = all_samples.len();
    let mut single = vec![0usize; ngroups];
    let fullc = full_visibility(all_samples, masks, ngroups);
    let any_full: Vec<bool> = (0..ngroups).map(|g| (0..masks.len()).any(|ci| fullc[ci][g])).collect();
    let mut good_c: Vec<Vec<usize>> = vec![vec![0usize; ngroups]; masks.len()];
    for (ci, m) in masks.iter().enumerate() {
        for i in 0..full_n {
            if m[i] >= th { good_c[ci][all_samples[i].group] += 1; }
        }
    }
    for g in 0..ngroups {
        single[g] = (0..masks.len()).filter(|&ci| !any_full[g] || fullc[ci][g])
            .map(|ci| good_c[ci][g]).max().unwrap_or(0);
    }
    let mut total = 0usize; let mut ok = 0usize; let mut reasons = Vec::new();
    for g in 0..ngroups {
        let t = cache.target_h[g];
        if t <= 0.0 || full_size[g] == 0 { continue; }
        total += 1;
        let need = (t * 0.97) as f64 * full_size[g] as f64;
        if single[g] as f64 >= need { ok += 1; } else {
            reasons.push(format!("group{} single {:.2} < floor {:.2}", g,
                single[g] as f64 / full_size[g] as f64, t * 0.97));
        }
    }
    (total, ok, reasons)
}

fn protected_face_check(all_samples: &[Sample], full_size: &[usize], ngroups: usize,
                        protected: &[usize], masks: &[Vec<u8>], dens: &[Vec<f32>])
    -> (usize, Vec<String>) {
    let th = (GOOD_COS * 255.0).round() as u8;
    let full_n = all_samples.len();
    let mut prot_ok = 0usize;
    let mut reasons: Vec<String> = Vec::new();
    let fullc = full_visibility(all_samples, masks, ngroups);
    for &g in protected {
        let mut single = 0usize;
        let mut best = -1.0f64; let mut win = 0usize;
        let any_full = masks.iter().enumerate().any(|(ci, _)| fullc[ci][g]);
        for (ci, m) in masks.iter().enumerate() {
            if any_full && !fullc[ci][g] { continue; }
            let mut gc = 0usize; let mut score = 0.0f64; let mut cnt = 0usize;
            for i in 0..full_n {
                if all_samples[i].group != g { continue; }
                if m[i] >= th { gc += 1; }
                if m[i] > 0 { cnt += 1; score += ((m[i] as f32 / 255.0).max(0.05) * dens[ci][i]) as f64; }
            }
            if gc > single { single = gc; }
            let w = score * (cnt as f64 / full_size[g].max(1) as f64);
            if w > best + 1e-12 { best = w; win = ci; }
        }
        let mut fallback = 0usize;
        for i in 0..full_n {
            if all_samples[i].group != g || !all_samples[i].interior { continue; }
            if masks.iter().any(|m| m[i] > 0) && masks[win][i] == 0 { fallback += 1; }
        }
        if single as f64 >= 0.95 * full_size[g] as f64 && fallback == 0 { prot_ok += 1; } else {
            reasons.push(format!("group{} single {:.3} fallback {}",
                g, single as f64 / full_size[g].max(1) as f64, fallback));
        }
    }
    let _ = ngroups;
    (prot_ok, reasons)
}

struct Assessed { plan: Plan, report: TemplateReport, levs: Vec<usize> }

struct AssessCtx<'a> {
    meshes: &'a [Mesh],
    all_samples: &'a [Sample],
    ngroups: usize,
    cache: &'a Cache,
    baseline: &'a PlanStats,
    seen_floor: usize,
    good_floor: usize,
    protected: &'a [usize],
    res_scale: f32,
    forced_set: &'a HashSet<usize>,
    full_size: &'a [usize],
}

fn assess_plan(ctx: &AssessCtx, dirs: &[usize], levs_in: &[usize], pinned_n: usize,
               forced_n: usize,
               mask_cache: &mut HashMap<(usize, usize, usize), Vec<u8>>,
               dens_cache: &mut HashMap<(usize, usize, usize), Vec<f32>>)
    -> Result<Assessed, TemplateReport> {
    let k = dirs.len();
    let mut levs = levs_in.to_vec();
    let Some((rects, sw, sh)) = pack_levels(ctx.cache, dirs, &mut levs, pinned_n, forced_n) else {
        return Err(TemplateReport {
            name: format!("ladder-{}v", k), sheet_w: 0, sheet_h: 0, px: 0,
            views: k, objective: f64::NEG_INFINITY, feasible: false,
            reason: "does not pack into 2048x2048".into(), stats: PlanStats::default(),
        });
    };
    let plan_pairs: Vec<(usize, usize)> = (0..k).map(|i| (dirs[i], levs[i])).collect();
    let f = objective_arrays(ctx.cache, &plan_pairs).3;
    let used_px: usize = rects.iter().map(|r| r.w * r.h).sum();
    let mut views_pl: Vec<PlanView> = Vec::with_capacity(k);
    let mut masks_full: Vec<Vec<u8>> = Vec::with_capacity(k);
    let mut dens_full: Vec<Vec<f32>> = Vec::with_capacity(k);
    for i in 0..k {
        let r = rects[i];
        let d = dirs[i];
        let cam = ctx.cache.dirs[d].camera_for_rect(r.w, r.h);
        views_pl.push(PlanView {
            cam, rect: r,
            az: ctx.cache.dirs[d].az, el: ctx.cache.dirs[d].el,
            dir_id: d, golden: ctx.cache.dirs[d].golden,
            forced: ctx.forced_set.contains(&d),
        });
        let key = (d, r.w, r.h);
        if !mask_cache.contains_key(&key) {
            let m = full_cos(ctx.meshes, &cam, r.w, r.h, ctx.all_samples);
            mask_cache.insert(key, m);
        }
        if !dens_cache.contains_key(&key) {
            let dn = dens_for(ctx.all_samples, &cam, r.w, r.h, ctx.res_scale);
            dens_cache.insert(key, dn);
        }
        masks_full.push(mask_cache.get(&key).unwrap().clone());
        dens_full.push(dens_cache.get(&key).unwrap().clone());
    }
    let mut stats = stats_from_masks(&masks_full, &dens_full, ctx.all_samples, ctx.ngroups);
    let (gt, gok, g_reasons) = group_targets_check(ctx.cache, ctx.all_samples, ctx.ngroups,
                                                   &masks_full, ctx.full_size);
    stats.group_targets = gt;
    stats.group_targets_ok = gok;
    let (prot_ok, prot_reasons) = protected_face_check(ctx.all_samples, ctx.full_size,
        ctx.ngroups, ctx.protected, &masks_full, &dens_full);
    stats.protected = ctx.protected.len();
    stats.protected_ok = prot_ok;
    let mut reasons: Vec<String> = Vec::new();
    if stats.seen < ctx.seen_floor {
        reasons.push(format!("seen {} < baseline floor {} (baseline {})",
            stats.seen, ctx.seen_floor, ctx.baseline.seen));
    }
    if stats.good < ctx.good_floor {
        reasons.push(format!("good {} < baseline floor {} (baseline {})",
            stats.good, ctx.good_floor, ctx.baseline.good));
    }
    if gok < gt {
        let show: Vec<String> = g_reasons.iter().take(4).cloned().collect();
        reasons.push(format!("group floors {}/{}: {}", gok, gt, show.join("; ")));
    }
    if prot_ok < ctx.protected.len() {
        reasons.push(format!("protected {}/{}: {}", prot_ok, ctx.protected.len(), prot_reasons.join("; ")));
    }
    let feasible = reasons.is_empty();
    let name = format!("ladder-{}v", k);
    let plan = Plan {
        template: name.clone(), sheet_w: sw, sheet_h: sh, sheet_px: used_px,
        views: views_pl, objective: f, stats: stats.clone(),
    };
    let report = TemplateReport {
        name, sheet_w: sw, sheet_h: sh, px: used_px,
        views: k, objective: f, feasible,
        reason: if feasible { "meets target".into() } else { reasons.join("; ") },
        stats: stats.clone(),
    };
    Ok(Assessed { plan, report, levs })
}

/// Direction swap pass: keep each view's rung, reselect its direction against
/// the objective (golden tie-break), accept only improvements that still pack.
fn local_search_dirs(cache: &Cache, dirs: &mut [usize], levs: &[usize], pinned_n: usize) -> f64 {
    let plan_of = |d: &[usize]| -> Vec<(usize, usize)> {
        d.iter().enumerate().map(|(i, &di)| (di, levs[i])).collect()
    };
    let mut cur_f = objective_arrays(cache, &plan_of(dirs)).3;
    for _round in 0..2 {
        let mut improved = false;
        for vi in pinned_n..dirs.len() {
            let without: Vec<(usize, usize)> = (0..dirs.len()).filter(|&i| i != vi)
                .map(|i| (dirs[i], levs[i])).collect();
            let (bq, ba, bh, _) = objective_arrays(cache, &without);
            let used: HashSet<usize> = (0..dirs.len()).filter(|&i| i != vi)
                .map(|i| dirs[i]).collect();
            let mut best: Option<(f64, bool, usize)> = None;
            for di in 0..cache.dirs.len() {
                if used.contains(&di) { continue; }
                let gain = marginal(cache, (di, levs[vi]), &bq, &ba, &bh);
                let key = (gain, cache.dirs[di].golden, di);
                if best.map_or(true, |b| better_cand(key, b)) { best = Some(key); }
            }
            let Some((_, _, di)) = best else { continue; };
            if di == dirs[vi] { continue; }
            let mut nd = dirs.to_vec();
            nd[vi] = di;
            let sizes: Vec<(usize, usize)> = (0..nd.len())
                .map(|i| cache.rects[nd[i]][levs[i]]).collect();
            if pack_rects(&sizes, BUDGET_W, BUDGET_H).is_none() { continue; }
            let nf = objective_arrays(cache, &plan_of(&nd)).3;
            if nf > cur_f + 1e-9 {
                dirs[vi] = di;
                cur_f = nf;
                improved = true;
            }
        }
        if !improved { break; }
    }
    cur_f
}

fn refine_plan(ctx: &AssessCtx, mut a: Assessed, pinned_n: usize, forced_n: usize,
               view_cost: f64,
               mask_cache: &mut HashMap<(usize, usize, usize), Vec<u8>>,
               dens_cache: &mut HashMap<(usize, usize, usize), Vec<f32>>,
               tried: &mut Vec<TemplateReport>) -> Assessed {
    if !a.report.feasible { return a; }
    let mut dirs: Vec<usize> = a.plan.views.iter().map(|v| v.dir_id).collect();
    let orig = dirs.clone();
    let f_ls = local_search_dirs(ctx.cache, &mut dirs, &a.levs, pinned_n);
    if dirs != orig && f_ls > a.plan.objective + 1e-9 {
        if let Ok(mut la) = assess_plan(ctx, &dirs, &a.levs, pinned_n, forced_n,
                                        mask_cache, dens_cache) {
            la.plan.template = format!("{}-ls", la.plan.template);
            la.report.name = la.plan.template.clone();
            tried.push(la.report.clone());
            if la.report.feasible {
                let net_new = la.plan.objective - view_cost * la.plan.views.len() as f64;
                let net_old = a.plan.objective - view_cost * a.plan.views.len() as f64;
                if net_new > net_old + 1e-9 { a = la; }
            }
        }
    }
    a
}

pub fn optimize(meshes: &[Mesh], bbox: &Bbox, atlas: usize, margin: f32,
                forced: &[(f32, f32)]) -> Optimization {
    let analysis_atlas = atlas.min(512);
    let res_scale = (analysis_atlas as f32 / atlas.max(1) as f32).powi(2);
    let (all_samples, ngroups) = samples(meshes, analysis_atlas);
    // Optimization cache uses every second sample (~100k) for speed; final
    // verification and reporting always use the full sample table.
    let opt_samples: Vec<Sample> = all_samples.iter().enumerate()
        .filter(|(i, _)| i % 2 == 0).map(|(_, s)| s.clone()).collect();
    let levels = ladder();

    // Phase 1: base candidate directions (golden4 + axes + fib64 + every group normal).
    let mut dirs = candidate_directions(&opt_samples, ngroups);
    // Caller-forced camera angles: exact directions, locked into the plan.
    // Every forced view is added to pinned_ids (below), so it is locked into
    // the order and pinned to ladder rung 0 (hero) by allocate_levels. The
    // minimum view count becomes MIN_VIEWS.max(pinned_ids.len()): if more
    // than MAX_VIEWS shots are forced, all of them are still kept and packed
    // (the API caps a request at 16, the 4x4 @ 512 tile grid of the depth
    // sheet). If the 2048x2048 budget cannot hold every pinned panel at hero
    // size, allocate_levels shrinks non-pinned panels first and then the
    // largest pinned panels until the set packs — forced shots are never
    // dropped.
    let mut forced_ids: Vec<usize> = Vec::new();
    for &(az, el) in forced {
        let a = az.rem_euclid(360.0);
        let e = el.clamp(-89.0, 89.0);
        let mut found = None;
        {
            let (ar, er) = (a.to_radians(), e.to_radians());
            let d = [er.cos() * ar.cos(), er.sin(), er.cos() * ar.sin()];
            for (i, (pa, pe, _)) in dirs.iter().enumerate() {
                let (pr, er2) = (pa.to_radians(), pe.to_radians());
                let pd = [er2.cos() * pr.cos(), er2.sin(), er2.cos() * pr.sin()];
                if d[0] * pd[0] + d[1] * pd[1] + d[2] * pd[2] > 0.9997 { found = Some(i); break; }
            }
        }
        let id = match found {
            Some(i) => { dirs[i].0 = a; dirs[i].1 = e; i }
            None => add_dir(&mut dirs, a, e, false),
        };
        if !forced_ids.contains(&id) { forced_ids.push(id); }
    }
    let cache0 = build_cache(meshes, bbox, margin, &opt_samples, ngroups, &levels, &dirs, res_scale);
    // Phase 2: for every poorly-covered-but-visible group, search small angular
    // offsets around its normal and add the best face-on/offset view.
    let mut gidx: Vec<Vec<usize>> = vec![Vec::new(); ngroups];
    for (i, smp) in opt_samples.iter().enumerate() { gidx[smp.group].push(i); }
    let mut gw = vec![0.0f32; ngroups];
    for smp in &opt_samples { gw[smp.group] += smp.weight; }
    let mut poor: Vec<usize> = (0..ngroups)
        .filter(|&g| gw[g] > 0.0 && !cache0.group_low[g] && (!cache0.full_any[g]
            || (cache0.h_ach[g] >= 0.05 && cache0.h_ach[g] < 0.70)))
        .collect();
    poor.sort_by(|&a, &b| gw[b].total_cmp(&gw[a]).then(a.cmp(&b)));
    poor.truncate(16);
    let offs: [f32; 5] = [0.0, -20.0, 20.0, -40.0, 40.0];
    for &g in &poor {
        let n = group_normal(&opt_samples, g);
        let (baz, bel) = normal_angles(n);
        let mut best: Option<(f32, f32, f32)> = None;
        for da in offs {
            for de in offs {
                let az = (baz + da).rem_euclid(360.0);
                let el = (bel + de).clamp(-89.0, 89.0);
                let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
                let h = group_h_for_cam(meshes, &cam, &opt_samples, &gidx[g], gw[g]);
                if best.map_or(true, |(bh, _, _)| h > bh) { best = Some((h, az, el)); }
            }
        }
        if let Some((h, az, el)) = best {
            if h > cache0.h_ach[g] + 0.02 || (!cache0.full_any[g] && h > 0.0) {
                add_dir(&mut dirs, az, el, false);
            }
        }
    }
    let mut cache = build_cache(meshes, bbox, margin, &opt_samples, ngroups, &levels, &dirs, res_scale);
    cache.sample_scale = all_samples.len() as f64 / opt_samples.len().max(1) as f64;
    let golden = views::golden(4, -70.0, 70.0);
    let _ = &golden;

    // Baseline: golden-4 at square 512 on the FULL sample table (unchanged
    // reference from th-e48/th-31t so floors stay comparable).
    let base_cams: Vec<(Camera, usize)> = golden.iter()
        .map(|&(az, el)| (fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0, 512usize))
        .collect();
    let base_masks: Vec<Vec<u8>> = base_cams.iter()
        .map(|(c, t)| full_cos(meshes, c, *t, *t, &all_samples)).collect();
    let base_dens: Vec<Vec<f32>> = base_cams.iter()
        .map(|(c, t)| dens_for(&all_samples, c, *t, *t, res_scale)).collect();
    let mut baseline = stats_from_masks(&base_masks, &base_dens, &all_samples, ngroups);
    let base_full: Vec<(Vec<u8>, bool)> = base_masks.iter().map(|m| (m.clone(), false)).collect();
    let (protected_raw, _bm) = protected_groups(&all_samples, ngroups, &base_full);
    // Protected seam-risk floors only apply where a whole-face camera is possible;
    // a face that no direction sees whole (plate behind its own shade) cannot get a
    // single zero-fallback owner and must not make every plan infeasible.
    let protected: Vec<usize> = protected_raw.into_iter().filter(|&g| cache.full_any[g]).collect();
    // Coherent owners for protected seam-risk faces: pin each protected
    // group's face-on candidate direction into the plan as a hero view so the
    // group has a full-resolution single owner with zero interior fallback
    // (th-kss carry-over of the th-e48 protected-face floor).
    let mut pinned_ids: Vec<usize> = forced_ids.clone();
    for &g in &protected {
        let n = group_normal(&opt_samples, g);
        let mut best: Option<(f32, usize)> = None;
        for (di, d) in cache.dirs.iter().enumerate() {
            let val = -(d.base.fwd[0] * n[0] + d.base.fwd[1] * n[1] + d.base.fwd[2] * n[2]);
            if best.map_or(true, |(bv, _)| val > bv) { best = Some((val, di)); }
        }
        if let Some((dot, di)) = best {
            if dot > 0.5 && !pinned_ids.contains(&di) { pinned_ids.push(di); }
        }
    }

    // Per-group target check helper (full sample counts).
    let th = (GOOD_COS * 255.0).round() as u8;
    let full_n = all_samples.len();
    let mut full_size = vec![0usize; ngroups];
    for s in &all_samples { full_size[s.group] += 1; }
    let check_targets = |masks: &[Vec<u8>]| -> (usize, usize, Vec<String>) {
        let mut single = vec![0usize; ngroups];
        let fullc = full_visibility(&all_samples, masks, ngroups);
        let any_full: Vec<bool> = (0..ngroups).map(|g| (0..masks.len()).any(|ci| fullc[ci][g])).collect();
        let mut good_c: Vec<Vec<usize>> = vec![vec![0usize; ngroups]; masks.len()];
        for (ci, m) in masks.iter().enumerate() {
            for i in 0..full_n {
                if m[i] >= th { good_c[ci][all_samples[i].group] += 1; }
            }
        }
        for g in 0..ngroups {
            single[g] = (0..masks.len()).filter(|&ci| !any_full[g] || fullc[ci][g])
                .map(|ci| good_c[ci][g]).max().unwrap_or(0);
        }
        let mut total = 0usize; let mut ok = 0usize; let mut reasons = Vec::new();
        for g in 0..ngroups {
            let t = cache.target_h[g];
            if t <= 0.0 || full_size[g] == 0 { continue; }
            total += 1;
            let need = (t * 0.97) as f64 * full_size[g] as f64;
            if single[g] as f64 >= need { ok += 1; } else {
                reasons.push(format!("group{} single {:.2} < floor {:.2}", g,
                    single[g] as f64 / full_size[g] as f64, t * 0.97));
            }
        }
        (total, ok, reasons)
    };
    let (bt, bok, _) = check_targets(&base_masks);
    baseline.group_targets = bt;
    baseline.group_targets_ok = bok;

    // Reference objective (th-31t calibration): all candidate directions at a
    // square 2048 framing. Per-camera cost is a fraction of this, so the
    // penalty scales with object size instead of being an absolute constant.
    let f_ref = reference_objective(&cache).abs().max(1.0);
    let view_cost = VIEW_COST_FRAC * f_ref;
    let seen_floor = (baseline.seen as f64 * (1.0 - BASELINE_SLACK)) as usize;
    let good_floor = (baseline.good as f64 * (1.0 - BASELINE_SLACK)) as usize;

    // Greedy direction order: each step takes the unused direction with the
    // largest marginal objective at the reference (mid) ladder level, golden
    // directions winning ties. Stop when the next camera cannot pay its own
    // per-camera cost (after the minimum view count / forced views).
    // Rank directions at the hero density: marginal coverage at a lower rung
    // is dominated by q saturation and picks redundant backups (chair, th-kss).
    let ref_lev = 0usize;
    let k_min = MIN_VIEWS.max(pinned_ids.len());
    let mut order: Vec<usize> = pinned_ids.clone();
    let mut order_gains: Vec<f64> = vec![0.0; order.len()];
    let mut used: HashSet<usize> = order.iter().copied().collect();
    loop {
        if order.len() >= MAX_VIEWS.max(k_min) { break; }
        let plan_ref: Vec<(usize, usize)> = order.iter().map(|&d| (d, ref_lev)).collect();
        let (bq, ba, bh, _) = objective_arrays(&cache, &plan_ref);
        let mut best: Option<(f64, bool, usize)> = None;
        for di in 0..cache.dirs.len() {
            if used.contains(&di) { continue; }
            let gain = marginal(&cache, (di, ref_lev), &bq, &ba, &bh);
            let key = (gain, cache.dirs[di].golden, di);
            if best.map_or(true, |b| better_cand(key, b)) { best = Some(key); }
        }
        let Some((gain, _, di)) = best else { break; };
        if order.len() >= k_min && gain <= view_cost { break; }
        order.push(di);
        used.insert(di);
        order_gains.push(gain.max(0.0));
    }
    // Make sure the minimum number of views is present even if marginal was 0.
    while order.len() < k_min {
        let used_now: HashSet<usize> = order.iter().copied().collect();
        if let Some(di) = (0..cache.dirs.len()).find(|d| !used_now.contains(d)) {
            order.push(di);
            order_gains.push(0.0);
        } else { break; }
    }

    let forced_set: HashSet<usize> = forced_ids.iter().copied().collect();
    let mut full_size = vec![0usize; ngroups];
    for smp in &all_samples { full_size[smp.group] += 1; }
    let ctx = AssessCtx {
        meshes, all_samples: &all_samples, ngroups, cache: &cache,
        baseline: &baseline, seen_floor, good_floor, protected: &protected,
        res_scale, forced_set: &forced_set, full_size: &full_size,
    };
    let mut tried: Vec<TemplateReport> = Vec::new();
    let mut best_feasible: Option<Assessed> = None;
    let mut best_feasible_score = f64::NEG_INFINITY;
    let mut best_fallback: Option<Assessed> = None;
    let mut best_fallback_score = f64::NEG_INFINITY;
    let mut mask_cache: HashMap<(usize, usize, usize), Vec<u8>> = HashMap::new();
    let mut dens_cache: HashMap<(usize, usize, usize), Vec<f32>> = HashMap::new();
    let mut evaluated: HashSet<usize> = HashSet::new();

    // Rank every prefix length by the cheap cache objective net of camera
    // cost, then full-verify the most promising candidates (plus the minimum
    // view plan). This lets a plan choose fewer views when extra cameras do
    // not pay for themselves (th-31t "too many cameras").
    let mut prefix_alloc: Vec<(usize, Vec<usize>, f64)> = Vec::new();
    for k in k_min..=order.len() {
        if k == 0 { continue; }
        let dirs = &order[..k];
        let pinned_n = pinned_ids.len().min(k);
        let forced_n = forced_ids.len().min(k);
        let levs = allocate_levels(&cache, dirs, pinned_n, forced_n, &order_gains[..k]);
        let pairs: Vec<(usize, usize)> = (0..k).map(|i| (dirs[i], levs[i])).collect();
        let f = objective_arrays(&cache, &pairs).3;
        prefix_alloc.push((k, levs, f - view_cost * k as f64));
    }
    let mut ranked: Vec<&(usize, Vec<usize>, f64)> = prefix_alloc.iter().collect();
    ranked.sort_by(|a, b| b.2.total_cmp(&a.2).then(a.0.cmp(&b.0)));
    let mut pick_ks: Vec<usize> = ranked.iter().take(2).map(|x| x.0).collect();
    if !pick_ks.contains(&k_min) { pick_ks.push(k_min); }
    pick_ks.sort_unstable();

    let update_best = |a: Assessed,
                           best_feasible: &mut Option<Assessed>, best_feasible_score: &mut f64,
                           best_fallback: &mut Option<Assessed>, best_fallback_score: &mut f64| {
        let net = a.plan.objective - view_cost * a.plan.views.len() as f64;
        if a.report.feasible {
            if net > *best_feasible_score + 1e-12 {
                *best_feasible_score = net;
                *best_feasible = Some(a);
            }
        } else if net > *best_fallback_score + 1e-12 {
            *best_fallback_score = net;
            *best_fallback = Some(a);
        }
    };

    let mut assessed: Vec<Assessed> = Vec::new();
    for &k in &pick_ks {
        if !evaluated.insert(k) { continue; }
        let Some((_, levs, _)) = prefix_alloc.iter().find(|(kk, _, _)| *kk == k) else { continue; };
        let dirs = &order[..k];
        let pinned_n = pinned_ids.len().min(k);
        let forced_n = forced_ids.len().min(k);
        match assess_plan(&ctx, dirs, levs, pinned_n, forced_n, &mut mask_cache, &mut dens_cache) {
            Ok(a) => { tried.push(a.report.clone()); assessed.push(a); }
            Err(rep) => tried.push(rep),
        }
    }
    for a in assessed {
        let k = a.plan.views.len();
        let pinned_n = pinned_ids.len().min(k);
        let forced_n = forced_ids.len().min(k);
        let a = refine_plan(&ctx, a, pinned_n, forced_n, view_cost,
                            &mut mask_cache, &mut dens_cache, &mut tried);
        update_best(a, &mut best_feasible, &mut best_feasible_score,
                    &mut best_fallback, &mut best_fallback_score);
    }
    // Extend the greedy order (ignoring camera cost) until some plan is
    // feasible or MAX_VIEWS is reached.
    while best_feasible.is_none() && order.len() < MAX_VIEWS.max(k_min) {
        let plan_ref: Vec<(usize, usize)> = order.iter().map(|&d| (d, ref_lev)).collect();
        let (bq, ba, bh, _) = objective_arrays(&cache, &plan_ref);
        let used_now: HashSet<usize> = order.iter().copied().collect();
        let mut best: Option<(f64, bool, usize)> = None;
        for di in 0..cache.dirs.len() {
            if used_now.contains(&di) { continue; }
            let gain = marginal(&cache, (di, ref_lev), &bq, &ba, &bh);
            let key = (gain, cache.dirs[di].golden, di);
            if best.map_or(true, |b| better_cand(key, b)) { best = Some(key); }
        }
        let Some((gain, _, di)) = best else { break; };
        if gain <= 0.0 && order.len() >= k_min { break; }
        order.push(di);
        order_gains.push(gain.max(0.0));
        let k = order.len();
        if evaluated.insert(k) {
            let dirs = &order[..k];
            let pinned_n = pinned_ids.len().min(k);
            let forced_n = forced_ids.len().min(k);
            let levs = allocate_levels(&cache, dirs, pinned_n, forced_n, &order_gains[..k]);
            match assess_plan(&ctx, dirs, &levs, pinned_n, forced_n,
                              &mut mask_cache, &mut dens_cache) {
                Ok(a) => {
                    tried.push(a.report.clone());
                    let a = refine_plan(&ctx, a, pinned_n, forced_n, view_cost,
                                        &mut mask_cache, &mut dens_cache, &mut tried);
                    update_best(a, &mut best_feasible, &mut best_feasible_score,
                                &mut best_fallback, &mut best_fallback_score);
                }
                Err(rep) => tried.push(rep),
            }
        }
    }

    let plan = best_feasible.or(best_fallback).map(|a| a.plan).unwrap_or_else(|| {
        let k = k_min.min(order.len()).max(1);
        let dirs: Vec<usize> = order.iter().take(k).copied().collect();
        let pinned_n = pinned_ids.len().min(dirs.len());
        let forced_n = forced_ids.len().min(dirs.len());
        let mut levs = allocate_levels(&cache, &dirs, pinned_n, forced_n, &order_gains[..k]);
        let (rects, sw, sh) = pack_levels(&cache, &dirs, &mut levs, pinned_n, forced_n)
            .unwrap_or_else(|| {
                let r = Rect { x: 0, y: 0, w: 512, h: 512 };
                (vec![r], 512, 512)
            });
        let views_pl: Vec<PlanView> = dirs.iter().enumerate().map(|(i, &d)| {
            let r = rects.get(i).copied().unwrap_or(Rect { x: 0, y: 0, w: 512, h: 512 });
            PlanView {
                cam: cache.dirs[d].camera_for_rect(r.w, r.h), rect: r,
                az: cache.dirs[d].az, el: cache.dirs[d].el, dir_id: d,
                golden: cache.dirs[d].golden, forced: forced_set.contains(&d),
            }
        }).collect();
        let used_px: usize = rects.iter().map(|r| r.w * r.h).sum();
        Plan { template: format!("ladder-{}v", views_pl.len()), sheet_w: sw, sheet_h: sh,
               sheet_px: used_px, views: views_pl, objective: 0.0, stats: baseline.clone() }
    });
    Optimization { plan, baseline, tried, candidates: cache.dirs.len(),
                   samples: all_samples.len(), groups: ngroups }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn full_visibility_requires_every_interior_sample_seen() {
        let mk = |x: usize, interior: bool| Sample {
            x, y: 0, p: [0.0; 3], n: [0.0, 0.0, 1.0], group: 0, weight: 1.0, interior,
            low_priority: false,
        };
        let samples = vec![mk(0, false), mk(1, true), mk(2, true)];
        let full_mask = vec![1u8, 1, 1];
        let part_mask = vec![1u8, 1, 0]; // misses one interior sample
        let edge_mask = vec![0u8, 1, 1]; // misses only an edge sample
        let masks = vec![full_mask, part_mask, edge_mask];
        let fl = full_visibility(&samples, &masks, 1);
        assert!(fl[0][0], "camera seeing all interior samples is whole-face");
        assert!(!fl[1][0], "camera missing any interior sample is occluded on the face");
        assert!(fl[2][0], "boundary-only misses do not count as face occlusion");
    }

    fn box_mesh_dims(sx: f32, sy: f32, sz: f32) -> Mesh {
        let h = [sx * 0.5, sy * 0.5, sz * 0.5];
        // outward winding: u x v == n on every face
        let faces: [([f32; 3], [f32; 3], [f32; 3]); 6] = [
            ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]),
            ([-1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, 1.0, 0.0]),
            ([0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]),
            ([0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]),
            ([0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
            ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]),
        ];
        let mut positions = Vec::new();
        let mut uvs = Vec::new();
        let mut normals = Vec::new();
        let mut indices = Vec::new();
        for (fi, (n, u, v)) in faces.iter().enumerate() {
            let base = (fi * 4) as u32;
            let cu = fi / 3; let cv = fi % 3;
            for (su, sv) in [(-1.0f32, -1.0f32), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)] {
                positions.push([
                    n[0] * h[0] + u[0] * su * h[0] + v[0] * sv * h[0],
                    n[1] * h[1] + u[1] * su * h[1] + v[1] * sv * h[1],
                    n[2] * h[2] + u[2] * su * h[2] + v[2] * sv * h[2],
                ]);
                normals.push(*n);
                uvs.push([(cu as f32 + 0.5 * (su + 1.0)) / 3.0, (cv as f32 + 0.5 * (sv + 1.0)) / 3.0]);
            }
            indices.push([base, base + 1, base + 2]);
            indices.push([base, base + 2, base + 3]);
        }
        Mesh { name: "box".into(), low_priority: false, positions, uvs, normals, indices }
    }

    #[test]
    fn ladder_follows_golden_ratio_with_floor_and_quantum() {
        let l = ladder();
        assert_eq!(l[0], HERO_SIDE);
        assert_eq!(*l.last().unwrap(), MIN_SIDE, "floor rung {:?}", l);
        // th-dfe "Cameras too small": 0.25k (256 px) is the smallest render allowed.
        assert!(MIN_SIDE >= 256, "minimum render side below 0.25k: {}", MIN_SIDE);
        for &side in &l { assert!(side >= 256, "ladder rung below 0.25k: {side} in {:?}", l); }
        for w in l.windows(2) {
            assert!(w[0] > w[1], "descending: {:?}", l);
            assert_eq!(w[0] % QUANT, 0); assert_eq!(w[1] % QUANT, 0);
            let ratio = w[0] as f32 / w[1] as f32;
            if w[1] != MIN_SIDE { assert!((ratio - PHI).abs() < 0.25, "ratio {ratio} in {:?}", l); }
        }
        assert!(l.len() >= 4 && l.len() <= 10, "ladder len {}", l.len());
    }

    #[test]
    fn rect_for_aspect_fits_long_skinny_and_square() {
        let (w, h) = rect_for_aspect(1.0, 1024);
        assert_eq!((w, h), (1024, 1024));
        let (w, h) = rect_for_aspect(4.0, 1024);
        assert_eq!((w, h), (2048, 512));
        assert!((w as f32 / h as f32 - 4.0).abs() < 1e-6);
        let (w, h) = rect_for_aspect(0.25, 1024);
        assert_eq!((w, h), (512, 2048));
        // cap
        let (w, h) = rect_for_aspect(9.0, 240);
        assert!((w as f32 / h as f32) <= MAX_ASPECT + 1e-6);
        // floor and quantum
        for a in [0.25f32, 0.5, 1.0, 2.0, 4.0] {
            for &side in &ladder() {
                let (w, h) = rect_for_aspect(a, side);
                assert!(w >= MIN_SIDE && h >= MIN_SIDE, "{w}x{h} aspect {a}");
                assert_eq!(w % QUANT, 0); assert_eq!(h % QUANT, 0);
                let r = w as f32 / h as f32;
                assert!(r >= 1.0 / MAX_ASPECT - 1e-6 && r <= MAX_ASPECT + 1e-6);
            }
        }
    }

    #[test]
    fn packer_places_arbitrary_rects_without_grid_or_overlap() {
        let sizes = vec![(1024, 640), (400, 240), (240, 400), (144, 144), (96, 240), (80, 80), (300, 300)];
        let rects = pack_rects(&sizes, 2048, 2048).expect("must pack");
        assert_eq!(rects.len(), sizes.len());
        for (r, &(w, h)) in rects.iter().zip(sizes.iter()) {
            assert_eq!((r.w, r.h), (w, h));
            assert!(r.x + r.w <= 2048 && r.y + r.h <= 2048);
        }
        for i in 0..rects.len() {
            for j in i + 1..rects.len() {
                let a = rects[i]; let b = rects[j];
                assert!(!(a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h),
                        "overlap {} vs {}", i, j);
            }
        }
        // Not a grid: at least one rect is not on a uniform lattice / two differ in aspect.
        assert!(rects.iter().any(|r| r.w != r.h));
    }

    #[test]
    fn sample_table_is_deterministic_under_shuffled_triangles() {
        let base = box_mesh_dims(2.0, 2.0, 2.0);
        let mut shuf = base.clone();
        shuf.indices.swap(0, 2);
        let (a, ga) = samples(std::slice::from_ref(&base), 96);
        let (b, gb) = samples(std::slice::from_ref(&shuf), 96);
        assert_eq!(ga, gb);
        assert_eq!(a.len(), b.len());
        let mut ka: Vec<(i64, i64, i64)> = a.iter().map(|s| (
            (s.p[0] * 1e4) as i64, (s.p[1] * 1e4) as i64, (s.p[2] * 1e4) as i64)).collect();
        let mut kb: Vec<(i64, i64, i64)> = b.iter().map(|s| (
            (s.p[0] * 1e4) as i64, (s.p[1] * 1e4) as i64, (s.p[2] * 1e4) as i64)).collect();
        ka.sort(); kb.sort();
        assert_eq!(ka, kb, "sample positions must not depend on triangle order");
    }

    #[test]
    fn camera_for_rect_matches_fit_camera() {
        let meshes = vec![box_mesh_dims(3.0, 1.0, 0.5)];
        let bbox = fit::robust_bbox(&meshes);
        let dg = dir_geom(&meshes, &bbox, 90.0, 20.0, false, 1.2);
        for aspect in [0.25f32, 0.5, 1.0, 2.0, 4.0] {
            let (c, _) = fit::fit_camera(&meshes, 90.0, 20.0, &bbox, 1.2, aspect);
            let d = dg.camera_for_aspect(aspect);
            assert!((c.scale - d.scale).abs() < 1e-4, "scale {} vs {}", c.scale, d.scale);
            assert!((c.aspect - d.aspect).abs() < 1e-6);
            for k in 0..3 {
                assert!((c.pos[k] - d.pos[k]).abs() < 1e-4, "pos aspect {aspect} k {k}");
            }
        }
        // natural aspect of the long box seen from the side (az 90) is wide
        let side = dir_geom(&meshes, &bbox, 90.0, 0.0, false, 1.2);
        assert!(side.natural_aspect > 2.0, "side aspect {}", side.natural_aspect);
    }

    #[test]
    fn simple_box_does_not_oversubscribe_cameras() {
        let mesh = box_mesh_dims(2.0, 2.0, 2.0);
        let meshes = vec![mesh];
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 512, 1.2, &[]);
        let plan = &opt.plan;
        assert!(plan.views.len() >= 2 && plan.views.len() <= 8,
                "simple box got {} views: {:?}", plan.views.len(), opt.tried);
        assert_eq!(plan.stats.group_targets_ok, plan.stats.group_targets);
        assert!(plan.sheet_w <= 2048 && plan.sheet_h <= 2048);
        assert_eq!(plan.sheet_w % SHEET_ALIGN, 0);
        assert_eq!(plan.sheet_h % SHEET_ALIGN, 0);
        // panels follow the ladder and each camera matches its rect aspect
        for v in &plan.views {
            assert_eq!(v.rect.w % QUANT, 0); assert_eq!(v.rect.h % QUANT, 0);
            assert!(v.rect.w >= MIN_SIDE && v.rect.h >= MIN_SIDE);
            let a = v.rect.w as f32 / v.rect.h as f32;
            assert!((v.cam.aspect - a).abs() < 1e-5);
        }
        println!("BOX PLAN {} views {} sheet {}x{} px {} obj {:.4} stats {:?} rects {:?}",
            plan.template, plan.views.len(), plan.sheet_w, plan.sheet_h, plan.sheet_px,
            plan.objective, plan.stats,
            plan.views.iter().map(|v| (v.az.round(), v.el.round(), v.rect.x, v.rect.y, v.rect.w, v.rect.h)).collect::<Vec<_>>());
        for t in &opt.tried { println!("BOX TRY {} {}v {}x{} px {} obj {:.4} feasible {} reason {}",
            t.name, t.views, t.sheet_w, t.sheet_h, t.px, t.objective, t.feasible, t.reason); }
    }

    #[test]
    fn flat_two_sided_panel_takes_two_views() {
        // A flat double-sided panel: each face is its own coplanar group; two
        // face-on views (front and back) meet the floors, so the planner may
        // stop at two views (th-kss: 2-view layout allowed for flat objects).
        let positions = vec![
            [-1.0, -1.0, 0.0], [1.0, -1.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0],
            [-1.0, -1.0, 0.0], [1.0, -1.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0],
        ];
        // disjoint UV halves so both faces own samples (overlapping UVs would
        // let one side win every texel and leave the other unsampled)
        let uvs = vec![
            [0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0],
            [0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0],
        ];
        let normals = vec![[0.0, 0.0, 1.0]; 4].into_iter()
            .chain(vec![[0.0, 0.0, -1.0]; 4]).collect();
        let indices = vec![[0, 1, 2], [0, 2, 3], [4, 6, 5], [4, 7, 6]];
        let mesh = Mesh { name: "panel".into(), low_priority: false, positions, uvs, normals, indices };
        let meshes = vec![mesh];
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 256, 1.2, &[]);
        assert_eq!(opt.plan.views.len(), 2, "flat panel should use 2 views: {:?}", opt.tried);
        assert_eq!(opt.plan.stats.group_targets_ok, opt.plan.stats.group_targets);
        // two opposite face-on cameras
        let fwds: Vec<[f32; 3]> = opt.plan.views.iter().map(|v| v.cam.fwd).collect();
        assert!(fwds[0][2] * fwds[1][2] < 0.0, "views must face opposite sides");
    }

    #[test]
    fn forced_view_is_locked_into_the_chair_plan() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
        let meshes = crate::geom::load(&path).expect("load chair_geo_uv.glb");
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 512, 1.2, &[(180.0, 0.0)]);
        let plan = &opt.plan;
        let v = plan.views.iter().find(|v| v.forced).expect("forced view missing");
        assert_eq!((v.az.round() as i32, v.el.round() as i32), (180, 0));
        assert!(opt.tried.iter().any(|t| t.feasible));
        assert!(plan.sheet_w <= 2048 && plan.sheet_h <= 2048);
    }

    #[test]
    fn multiple_forced_views_are_all_pinned_to_the_hero_rung() {
        // th-s3q: every forced shot is automatically a hero (rung 0) and none
        // are dropped even when several are specified.
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
        let meshes = crate::geom::load(&path).expect("load chair_geo_uv.glb");
        let bbox = fit::robust_bbox(&meshes);
        let forced = &[(0.0f32, 89.0f32), (180.0, 0.0)];
        let opt = optimize(&meshes, &bbox, 512, 1.2, forced);
        let plan = &opt.plan;
        for &(az, el) in forced {
            let v = plan.views.iter().find(|v| v.forced
                && (v.az - az).abs() < 1.0 && (v.el - el).abs() < 1.0)
                .unwrap_or_else(|| panic!("forced view {az}/{el} missing from plan"));
            // Hero rung: panel side (geometric mean of the aspect-fit rect) is
            // HERO_SIDE up to QUANT rounding of each side.
            let side = (v.rect.w as f32 * v.rect.h as f32).sqrt();
            assert!((side - HERO_SIDE as f32).abs() <= QUANT as f32,
                    "forced view {az}/{el} not at hero rung: {}x{} (side {side:.0})",
                    v.rect.w, v.rect.h);
        }
        assert!(plan.sheet_w <= 2048 && plan.sheet_h <= 2048);
    }

    #[test]
    fn chair_plan_fixes_backrest_without_losing_baseline_coverage() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
        let meshes = crate::geom::load(&path).expect("load chair_geo_uv.glb");
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 512, 1.2, &[]);
        let plan = &opt.plan;
        assert!(plan.sheet_w <= 2048 && plan.sheet_h <= 2048,
                "sheet {}x{} exceeds budget", plan.sheet_w, plan.sheet_h);
        assert_eq!(plan.sheet_w % SHEET_ALIGN, 0);
        assert_eq!(plan.sheet_h % SHEET_ALIGN, 0);
        // Freed packing pixels must be re-spent on useful rungs (th-udp):
        // no floor-rung-only tails left behind while the sheet still has free room.
        let free = plan.sheet_w * plan.sheet_h - plan.sheet_px;
        let tiny = plan.views.iter()
            .filter(|v| v.rect.w < MIN_SIDE || v.rect.h < MIN_SIDE).count();
        assert!(tiny == 0,
                "{tiny} sub-floor panels (<{MIN_SIDE}px) with {free} px free: {:?}",
                plan.views.iter().map(|v| (v.rect.w, v.rect.h)).collect::<Vec<_>>());
        assert!(opt.tried.iter().any(|t| t.feasible), "no feasible plan: {:?}", opt.tried);
        assert!(plan.stats.seen as f64 >= baseline_seen_floor(&opt));
        assert!(plan.stats.good as f64 >= baseline_good_floor(&opt));
        assert!(plan.stats.group_targets > 0);
        assert_eq!(plan.stats.group_targets_ok, plan.stats.group_targets,
                   "group floors not met: {:?}", opt.tried);
        assert!(opt.baseline.group_targets_ok < opt.baseline.group_targets,
                "group floors should be active on the golden-4 baseline");
        assert_eq!(plan.stats.protected_ok, plan.stats.protected);
        let front = plan.views.iter().any(|v| {
            let n = [0.0f32, 0.16, 0.99];
            let cos = -(v.cam.fwd[0] * n[0] + v.cam.fwd[1] * n[1] + v.cam.fwd[2] * n[2]);
            cos >= 0.85
        });
        assert!(front, "plan has no face-on backrest view: {:?}",
                plan.views.iter().map(|v| (v.az, v.el)).collect::<Vec<_>>());
        // marginal-coverage sizing: more than one tile size, hero larger than tail
        let areas: Vec<usize> = plan.views.iter().map(|v| v.rect.w * v.rect.h).collect();
        let maxa = *areas.iter().max().unwrap();
        let mina = *areas.iter().min().unwrap();
        assert!(maxa > mina, "all tiles same size: {:?}", areas);
        println!("PLAN {} {}x{} px {} views {} obj {:.4} stats {:?} baseline {:?} rects {:?}",
            plan.template, plan.sheet_w, plan.sheet_h, plan.sheet_px, plan.views.len(),
            plan.objective, plan.stats, opt.baseline,
            plan.views.iter().map(|v| (v.az.round(), v.el.round(), v.rect.x, v.rect.y, v.rect.w, v.rect.h)).collect::<Vec<_>>());
        for t in &opt.tried {
            println!("TRY {} {}x{} {}v px {} obj {:.4} feasible {} reason {}",
                t.name, t.sheet_w, t.sheet_h, t.views, t.px, t.objective, t.feasible, t.reason);
        }
    }

    fn baseline_seen_floor(opt: &Optimization) -> f64 { opt.baseline.seen as f64 * (1.0 - BASELINE_SLACK) }
    fn baseline_good_floor(opt: &Optimization) -> f64 { opt.baseline.good as f64 * (1.0 - BASELINE_SLACK) }

    #[test]
    fn elongated_object_gets_aspect_fitted_panels() {
        // A long girder-like box: side views must be wide panels fitted to the
        // projected outline, not square templates.
        let meshes = vec![box_mesh_dims(3.0, 0.5, 0.5)];
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 128, 1.2, &[]);
        let p = &opt.plan;
        assert!(opt.tried.iter().any(|t| t.feasible));
        assert!(p.views.iter().any(|v| v.rect.w as f32 / v.rect.h as f32 >= 2.0),
                "no aspect-fitted wide panel: {:?}",
                p.views.iter().map(|v| (v.rect.w, v.rect.h)).collect::<Vec<_>>());
        for v in &p.views {
            let a = v.rect.w as f32 / v.rect.h as f32;
            assert!(a >= 1.0 / MAX_ASPECT - 1e-6 && a <= MAX_ASPECT + 1e-6, "aspect {a}");
            assert!((v.cam.aspect - a).abs() < 1e-5, "camera aspect must match panel");
            assert_eq!(v.rect.w % QUANT, 0); assert_eq!(v.rect.h % QUANT, 0);
        }
        assert!(p.sheet_w <= 2048 && p.sheet_h <= 2048);
        assert_eq!(p.sheet_w % SHEET_ALIGN, 0);
        assert_eq!(p.sheet_h % SHEET_ALIGN, 0);
    }

    #[test]
    #[ignore]
    fn plan_asset_from_env() {
        let p = std::env::var("DUSTBAKE_PLAN_GLB").expect("DUSTBAKE_PLAN_GLB");
        let atlas: usize = std::env::var("DUSTBAKE_PLAN_ATLAS").ok().and_then(|v| v.parse().ok()).unwrap_or(2048);
        let meshes = crate::geom::load(std::path::Path::new(&p)).expect("load glb");
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, atlas, 1.2, &[]);
        let plan = &opt.plan;
        println!("ASSET {} views={} sheet={}x{} px={} obj={:.4} template={}",
            p, plan.views.len(), plan.sheet_w, plan.sheet_h, plan.sheet_px, plan.objective, plan.template);
        for v in &plan.views {
            println!("  VIEW az={:.1} el={:.1} rect=[{},{},{}x{}] golden={} forced={}",
                v.az, v.el, v.rect.x, v.rect.y, v.rect.w, v.rect.h, v.golden, v.forced);
        }
        println!("  stats {:?}", plan.stats);
        {
            let (all_s, ng) = samples(&meshes, atlas.min(512));
            let mut sz = vec![0usize; ng];
            for s in &all_s { sz[s.group] += 1; }
            let mut hist = [0usize; 6];
            for &n in &sz {
                if n == 0 { hist[0] += 1; }
                else if n <= 2 { hist[1] += 1; }
                else if n <= 10 { hist[2] += 1; }
                else if n <= 100 { hist[3] += 1; }
                else if n <= 1000 { hist[4] += 1; }
                else { hist[5] += 1; }
            }
            println!("  grouphist zero={} <=2={} <=10={} <=100={} <=1000={} >1000={} total_samples={}",
                hist[0], hist[1], hist[2], hist[3], hist[4], hist[5], all_s.len());
        }
        println!("  baseline {:?}", opt.baseline);
        for t in &opt.tried {
            println!("  TRY {} {}v sheet {}x{} px {} obj {:.4} feasible {} reason {}",
                t.name, t.views, t.sheet_w, t.sheet_h, t.px, t.objective, t.feasible, t.reason);
        }
    }

    // ------------------------------------------------------------ fixture survey

    struct CellAlloc { cols: usize, rows: usize, next: usize }
    impl CellAlloc {
        fn new(nfaces: usize) -> Self {
            let cols = 6usize;
            CellAlloc { cols, rows: (nfaces + cols - 1) / cols, next: 0 }
        }
        fn next_rect(&mut self) -> [f32; 4] {
            let c = self.next % self.cols;
            let r = self.next / self.cols;
            self.next += 1;
            let du = 1.0 / self.cols as f32;
            let dv = 1.0 / self.rows as f32;
            [c as f32 * du, r as f32 * dv, (c + 1) as f32 * du, (r + 1) as f32 * dv]
        }
    }

    fn push_box_cells(pos: &mut Vec<[f32; 3]>, uvs: &mut Vec<[f32; 2]>, normals: &mut Vec<[f32; 3]>,
                      idx: &mut Vec<[u32; 3]>, c: [f32; 3], half: [f32; 3], cells: &mut CellAlloc) {
        let faces: [([f32; 3], [f32; 3], [f32; 3]); 6] = [
            ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]),
            ([-1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, 1.0, 0.0]),
            ([0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]),
            ([0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]),
            ([0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
            ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]),
        ];
        for (n, u, v) in faces.iter() {
            let uv = cells.next_rect();
            let base = pos.len() as u32;
            for (su, sv) in [(-1.0f32, -1.0f32), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)] {
                let mut p = [0.0f32; 3];
                for k in 0..3 {
                    p[k] = c[k] + n[k] * half[k] + u[k] * su * half[k] + v[k] * sv * half[k];
                }
                pos.push(p);
                normals.push(*n);
                uvs.push([
                    uv[0] + 0.5 * (su + 1.0) * (uv[2] - uv[0]),
                    uv[1] + 0.5 * (sv + 1.0) * (uv[3] - uv[1]),
                ]);
            }
            idx.push([base, base + 1, base + 2]);
            idx.push([base, base + 2, base + 3]);
        }
    }

    fn boxes_mesh(name: &str, boxes: &[([f32; 3], [f32; 3])]) -> Mesh {
        let mut pos = Vec::new(); let mut uvs = Vec::new(); let mut normals = Vec::new(); let mut idx = Vec::new();
        let mut cells = CellAlloc::new(boxes.len() * 6);
        for &(c, h) in boxes {
            push_box_cells(&mut pos, &mut uvs, &mut normals, &mut idx, c, h, &mut cells);
        }
        Mesh { name: name.into(), low_priority: false, positions: pos, uvs, normals, indices: idx }
    }

    fn torus_mesh(name: &str, rmaj: f32, rtube: f32, seg: usize, sides: usize) -> Mesh {
        let mut pos = Vec::new(); let mut uvs = Vec::new(); let mut idx = Vec::new();
        for i in 0..=seg {
            let th = std::f32::consts::TAU * i as f32 / seg as f32;
            for j in 0..=sides {
                let ph = std::f32::consts::TAU * j as f32 / sides as f32;
                let rr = rmaj + rtube * ph.cos();
                pos.push([rr * th.cos(), rtube * ph.sin(), rr * th.sin()]);
                uvs.push([i as f32 / seg as f32, j as f32 / sides as f32]);
            }
        }
        for i in 0..seg {
            for j in 0..sides {
                let a = (i * (sides + 1) + j) as u32;
                let b = ((i + 1) * (sides + 1) + j) as u32;
                let c = ((i + 1) * (sides + 1) + j + 1) as u32;
                let d = (i * (sides + 1) + j + 1) as u32;
                for tri in [[a, b, c], [a, c, d]] {
                    let p0 = pos[tri[0] as usize]; let p1 = pos[tri[1] as usize]; let p2 = pos[tri[2] as usize];
                    let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
                    let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
                    let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                    let cen = [(p0[0]+p1[0]+p2[0])/3.0, (p0[1]+p1[1]+p2[1])/3.0, (p0[2]+p1[2]+p2[2])/3.0];
                    let thc = cen[2].atan2(cen[0]);
                    let refv = [cen[0] - rmaj * thc.cos(), cen[1], cen[2] - rmaj * thc.sin()];
                    if n[0]*refv[0] + n[1]*refv[1] + n[2]*refv[2] < 0.0 {
                        idx.push([tri[0], tri[2], tri[1]]);
                    } else {
                        idx.push(tri);
                    }
                }
            }
        }
        Mesh { name: name.into(), low_priority: false, positions: pos, uvs, normals: Vec::new(), indices: idx }
    }

    fn cylinder_mesh(name: &str, radius: f32, height: f32, seg: usize) -> Mesh {
        // Y-up shallow cylinder (disk/dish body): side quads + top and bottom
        // caps, each face outward-wound, UV regions side/top/bottom disjoint.
        let mut pos = Vec::new(); let mut uvs = Vec::new(); let mut idx = Vec::new();
        let hy = height * 0.5;
        // side: u in [0,1], v in [0,0.12]
        for i in 0..=seg {
            let th = std::f32::consts::TAU * i as f32 / seg as f32;
            let (cx, cz) = (th.cos(), th.sin());
            for (j, y) in [(0usize, -hy), (1, hy)] {
                pos.push([radius * cx, y, radius * cz]);
                uvs.push([i as f32 / seg as f32, j as f32 * 0.12]);
            }
        }
        for i in 0..seg {
            let a = (i * 2) as u32; let b = (i * 2 + 1) as u32;
            let c = ((i + 1) * 2 + 1) as u32; let d = ((i + 1) * 2) as u32;
            // outward: order (a,b,c),(a,c,d)? check and fix per-triangle below
            for tri in [[a, b, c], [a, c, d]] {
                let p0 = pos[tri[0] as usize]; let p1 = pos[tri[1] as usize]; let p2 = pos[tri[2] as usize];
                let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
                let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
                let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                let cen = [(p0[0]+p1[0]+p2[0])/3.0, (p0[1]+p1[1]+p2[1])/3.0, (p0[2]+p1[2]+p2[2])/3.0];
                let refv = [cen[0], 0.0, cen[2]];
                if n[0]*refv[0] + n[2]*refv[2] < 0.0 { idx.push([tri[0], tri[2], tri[1]]); } else { idx.push(tri); }
            }
        }
        // caps: circle fans in UV squares [0,0.5]x[0.5,1] (top) and [0,0.5]x[0,0.5] (bottom)
        for (top, uvbase) in [(true, 0.5f32), (false, 0.0f32)] {
            let y = if top { hy } else { -hy };
            let center_index = pos.len() as u32;
            pos.push([0.0, y, 0.0]);
            uvs.push([0.25, uvbase + 0.25]);
            for i in 0..seg {
                let th = std::f32::consts::TAU * i as f32 / seg as f32;
                pos.push([radius * th.cos(), y, radius * th.sin()]);
                uvs.push([0.25 + 0.25 * th.cos(), uvbase + 0.25 + 0.25 * th.sin()]);
            }
            for i in 0..seg {
                let a = center_index;
                let b = center_index + 1 + i as u32;
                let c = center_index + 1 + ((i + 1) % seg) as u32;
                let tri = if top { [a, c, b] } else { [a, b, c] };
                let p0 = pos[tri[0] as usize]; let p1 = pos[tri[1] as usize]; let p2 = pos[tri[2] as usize];
                let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
                let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
                let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                let want_up = top;
                if (n[1] > 0.0) != want_up { idx.push([tri[0], tri[2], tri[1]]); } else { idx.push(tri); }
            }
        }
        Mesh { name: name.into(), low_priority: false, positions: pos, uvs, normals: Vec::new(), indices: idx }
    }

    /// Knob-like frustum split into side, top and underside meshes so the
    /// underside can carry the low-priority tag independently (th-01o).
    /// Bottom cap is wider than the top so, untagged, it naturally competes
    /// for the hero panel.
    fn knob_parts(tag_underside: bool) -> Vec<Mesh> {
        let (rb, rt, height, seg) = (1.0f32, 0.45f32, 0.7f32, 24usize);
        let hy = height * 0.5;
        let mut side = Mesh { name: "knob-side".into(), low_priority: false,
            positions: Vec::new(), uvs: Vec::new(), normals: Vec::new(), indices: Vec::new() };
        for i in 0..=seg {
            let th = std::f32::consts::TAU * i as f32 / seg as f32;
            let (cx, cz) = (th.cos(), th.sin());
            for (j, y, r) in [(0usize, -hy, rb), (1, hy, rt)] {
                side.positions.push([r * cx, y, r * cz]);
                side.uvs.push([i as f32 / seg as f32, j as f32 * 0.12]);
            }
        }
        for i in 0..seg {
            let a = (i * 2) as u32; let b = (i * 2 + 1) as u32;
            let c = ((i + 1) * 2 + 1) as u32; let d = ((i + 1) * 2) as u32;
            for tri in [[a, b, c], [a, c, d]] {
                let p0 = side.positions[tri[0] as usize]; let p1 = side.positions[tri[1] as usize]; let p2 = side.positions[tri[2] as usize];
                let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
                let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
                let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                let cen = [(p0[0]+p1[0]+p2[0])/3.0, (p0[1]+p1[1]+p2[1])/3.0, (p0[2]+p1[2]+p2[2])/3.0];
                if n[0]*cen[0] + n[2]*cen[2] < 0.0 { side.indices.push([tri[0], tri[2], tri[1]]); } else { side.indices.push(tri); }
            }
        }
        let cap = |name: &str, top: bool, r: f32, uvbase: f32, low: bool| -> Mesh {
            let y = if top { hy } else { -hy };
            let mut m = Mesh { name: name.into(), low_priority: low,
                positions: Vec::new(), uvs: Vec::new(), normals: Vec::new(), indices: Vec::new() };
            let ci = 0u32;
            m.positions.push([0.0, y, 0.0]);
            m.uvs.push([0.25, uvbase + 0.25]);
            for i in 0..seg {
                let th = std::f32::consts::TAU * i as f32 / seg as f32;
                m.positions.push([r * th.cos(), y, r * th.sin()]);
                m.uvs.push([0.25 + 0.25 * th.cos(), uvbase + 0.25 + 0.25 * th.sin()]);
            }
            for i in 0..seg {
                let a = ci;
                let b = ci + 1 + i as u32;
                let c = ci + 1 + ((i + 1) % seg) as u32;
                let tri = [a, b, c];
                let p0 = m.positions[tri[0] as usize]; let p1 = m.positions[tri[1] as usize]; let p2 = m.positions[tri[2] as usize];
                let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
                let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
                let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                if (n[1] > 0.0) != top { m.indices.push([tri[0], tri[2], tri[1]]); } else { m.indices.push(tri); }
            }
            m
        };
        vec![
            side,
            cap("knob-top", true, rt, 0.5, false),
            cap("knob-underside", false, rb, 0.0, tag_underside),
        ]
    }

    fn hero_view(plan: &Plan) -> &PlanView {
        plan.views.iter().max_by(|a, b| (a.rect.w * a.rect.h).cmp(&(b.rect.w * b.rect.h))).unwrap()
    }

    #[test]
    fn low_priority_measures_underside_without_letting_it_win_the_hero() {
        // th-01o: a tagged underside keeps colour coverage and weight 0.1,
        // loses its coverage floor, and cannot take the hero rung.
        let untagged = knob_parts(false);
        let tagged = knob_parts(true);
        let bbox = fit::robust_bbox(&untagged);
        let (s_un, _) = samples(&untagged, 128);
        let (s_tg, _) = samples(&tagged, 128);
        let is_under = |s: &Sample| s.p[1] < 0.0 && s.n[1] < -0.5;
        let n_un = s_un.iter().filter(|s| is_under(s)).count();
        let n_tg = s_tg.iter().filter(|s| is_under(s)).count();
        assert!(n_un > 0 && n_tg > 0, "underside must own samples");
        assert!(s_un.iter().filter(|s| is_under(s)).all(|s| !s.low_priority));
        assert!(s_tg.iter().filter(|s| is_under(s)).all(|s| s.low_priority));
        // physical weight (density) is unchanged; only the objective weight drops
        let w_un: f32 = s_un.iter().filter(|s| is_under(s)).map(|s| s.obj_weight()).sum();
        let w_tg: f32 = s_tg.iter().filter(|s| is_under(s)).map(|s| s.obj_weight()).sum();
        let phys_un: f32 = s_un.iter().filter(|s| is_under(s)).map(|s| s.weight).sum();
        let phys_tg: f32 = s_tg.iter().filter(|s| is_under(s)).map(|s| s.weight).sum();
        let ratio = w_tg / w_un;
        assert!((phys_tg / phys_un - 1.0).abs() < 0.02, "physical weight changed: {phys_tg} vs {phys_un}");
        assert!((ratio - LOW_PRIORITY_WEIGHT).abs() < 0.02,
                "underside objective weight ratio {ratio:.3}, want {LOW_PRIORITY_WEIGHT}");

        let opt_un = optimize(&untagged, &bbox, 512, 1.2, &[]);
        let opt_tg = optimize(&tagged, &bbox, 512, 1.2, &[]);
        let hero_un = hero_view(&opt_un.plan);
        let hero_tg = hero_view(&opt_tg.plan);
        assert!(hero_un.el < -20.0,
                "fixture sanity: untagged underside should win hero, got AZ {:.0} EL {:.0}",
                hero_un.az, hero_un.el);
        assert!(hero_tg.el > -20.0,
                "tagged underside still won hero: AZ {:.0} EL {:.0} {}x{}",
                hero_tg.az, hero_tg.el, hero_tg.rect.w, hero_tg.rect.h);
        let under_tg = opt_tg.plan.views.iter()
            .find(|v| v.el < -20.0).expect("tagged underside should still get a colour tile");
        assert!(under_tg.rect.w < HERO_SIDE && under_tg.rect.h < HERO_SIDE,
                "tagged underside tile {}x{} is at hero size", under_tg.rect.w, under_tg.rect.h);
        // Low-priority groups carry no coverage floor, so the tagged plan has
        // strictly fewer floor targets (the underside's floor is dropped) and
        // still meets every remaining floor.
        assert!(opt_tg.plan.stats.group_targets < opt_un.plan.stats.group_targets,
                "tagged floors {} vs untagged {}",
                opt_tg.plan.stats.group_targets, opt_un.plan.stats.group_targets);
        assert_eq!(opt_tg.plan.stats.group_targets_ok, opt_tg.plan.stats.group_targets,
                   "tagged plan floors: {:?}", opt_tg.tried);
        assert!(opt_tg.tried.iter().any(|t| t.feasible), "tagged plan infeasible: {:?}", opt_tg.tried);
        // Worth keeping the panel on record: tagged underside still gets some
        // sample coverage in the plan (it was not deleted from the object).
        assert!(opt_tg.plan.stats.seen > 0);
    }

    fn combine(name: &str, parts: Vec<Mesh>) -> Mesh {
        let mut pos = Vec::new(); let mut uvs = Vec::new(); let mut normals = Vec::new(); let mut idx = Vec::new();
        for m in parts {
            let base = pos.len() as u32;
            pos.extend_from_slice(&m.positions);
            uvs.extend_from_slice(&m.uvs);
            normals.extend_from_slice(&m.normals);
            for t in &m.indices { idx.push([t[0] + base, t[1] + base, t[2] + base]); }
        }
        Mesh { name: name.into(), low_priority: false, positions: pos, uvs, normals, indices: idx }
    }

    fn fixture_meshes(which: &str) -> Vec<Mesh> {
        match which {
            "dish" => {
                if let Ok(p) = std::env::var("DUSTBAKE_SURVEY_DISH") {
                    if std::path::Path::new(&p).is_file() {
                        return crate::geom::load(std::path::Path::new(&p)).expect("load survey dish");
                    }
                }
                // synthetic shallow dish (disk body) + feed arm and tip
                let body = cylinder_mesh("dish-body", 0.6, 0.12, 24);
                let arm = boxes_mesh("dish-arm", &[
                    ([0.0, 0.34, 0.0], [0.03, 0.28, 0.03]),
                    ([0.0, 0.62, 0.08], [0.10, 0.025, 0.025]),
                ]);
                // re-home the arm UV cells into the unused right half of the atlas
                let mut a = arm;
                for uv in a.uvs.iter_mut() { uv[0] = 0.55 + uv[0] * 0.45; }
                vec![combine("dish", vec![body, a])]
            }
            "ring" => vec![torus_mesh("ring", 0.5, 0.12, 24, 8)],
            "chair" => {
                let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
                crate::geom::load(&path).expect("load chair_geo_uv.glb")
            }
            "girder" => vec![boxes_mesh("girder", &[
                // long I-beam along X: top flange, bottom flange, web
                ([0.0, 0.175, 0.0], [1.2, 0.02, 0.13]),
                ([0.0, -0.175, 0.0], [1.2, 0.02, 0.13]),
                ([0.0, 0.0, 0.0], [1.2, 0.155, 0.02]),
            ])],
            "mast" => vec![boxes_mesh("mast", &[
                // tall thin mast with a cross-arm and a small head
                ([0.0, 0.0, 0.0], [0.07, 1.2, 0.07]),
                ([0.35, 0.45, 0.0], [0.28, 0.035, 0.035]),
                ([0.0, 1.25, 0.0], [0.12, 0.05, 0.12]),
            ])],
            "bars" => vec![boxes_mesh("bars", &[
                // two separate parallel thin strips with a gap
                ([0.0, 0.0, 0.2], [0.55, 0.04, 0.006]),
                ([0.0, 0.0, -0.2], [0.55, 0.04, 0.006]),
            ])],
            other => panic!("unknown fixture {other}"),
        }
    }

    #[test]
    #[ignore = "measurement survey (slow); run with --ignored and DUSTBAKE_SURVEY_ATLAS=1024"]
    fn planner_fixture_survey() {
        let names = ["dish", "ring", "chair", "girder", "mast", "bars"];
        let atlas: usize = std::env::var("DUSTBAKE_SURVEY_ATLAS").ok()
            .and_then(|v| v.parse().ok()).unwrap_or(512);
        let only = std::env::var("DUSTBAKE_SURVEY_ONLY").ok();
        let mut dish_real = false;
        if let Ok(p) = std::env::var("DUSTBAKE_SURVEY_DISH") {
            dish_real = std::path::Path::new(&p).is_file();
        }
        for name in names {
            if let Some(o) = &only { if o.split(',').all(|x| x.trim() != name) { continue; } }
            let meshes = fixture_meshes(name);
            let bbox = fit::robust_bbox(&meshes);
            let opt = optimize(&meshes, &bbox, atlas, 1.2, &[]);
            let p = &opt.plan;
            let mut sizes: Vec<String> = p.views.iter()
                .map(|v| format!("{}x{}", v.rect.w, v.rect.h)).collect();
            sizes.sort();
            let mut aspects: Vec<f32> = p.views.iter()
                .map(|v| v.rect.w as f32 / v.rect.h as f32).collect();
            aspects.sort_by(|a, b| a.total_cmp(b));
            let tag = if name == "dish" && dish_real { "dish-real" } else { name };
            println!("SURVEY {} views={} sheet={}x{} px={} obj={:.4} feasible={} floors={}/{} protected={}/{} seen={} good={} baseline={}/{} sizes=[{}] aspects=[{}]",
                tag, p.views.len(), p.sheet_w, p.sheet_h, p.sheet_px, p.objective,
                opt.tried.iter().any(|t| t.feasible),
                p.stats.group_targets_ok, p.stats.group_targets,
                p.stats.protected_ok, p.stats.protected,
                p.stats.seen, p.stats.good, opt.baseline.seen, opt.baseline.good,
                sizes.join(","),
                aspects.iter().map(|a| format!("{:.2}", a)).collect::<Vec<_>>().join(","));
            if std::env::var("DUSTBAKE_SURVEY_VERBOSE").is_ok() {
                for v in &p.views {
                    println!("  VIEW az={:.0} el={:.0} rect=[{},{},{}x{}] forced={} golden={}",
                        v.az, v.el, v.rect.x, v.rect.y, v.rect.w, v.rect.h, v.forced, v.golden);
                }
            }
            for t in &opt.tried {
                println!("  TRY {} views={} sheet={}x{} px={} obj={:.4} feasible={} reason={}",
                    t.name, t.views, t.sheet_w, t.sheet_h, t.px, t.objective, t.feasible, t.reason);
            }
            assert!(p.views.len() >= 2 && p.views.len() <= MAX_VIEWS, "{name}: {}", p.views.len());
            assert!(p.sheet_w <= 2048 && p.sheet_h <= 2048, "{name}: {}x{}", p.sheet_w, p.sheet_h);
            let free = p.sheet_w * p.sheet_h - p.sheet_px;
            let tiny = p.views.iter()
                .filter(|v| v.rect.w < MIN_SIDE || v.rect.h < MIN_SIDE).count();
            assert!(tiny == 0,
                    "{name}: {tiny} sub-floor panels (<{MIN_SIDE}px) with {free} px free");
            assert!(opt.tried.iter().any(|t| t.feasible), "{name}: no feasible plan: {:?}", opt.tried);
            assert_eq!(p.stats.group_targets_ok, p.stats.group_targets,
                       "{name}: group floors: {:?}", opt.tried.iter().map(|t| (&t.name, &t.reason)).collect::<Vec<_>>());
        }
    }

}
