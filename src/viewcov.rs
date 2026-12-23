//! Group-aware view-plan optimizer (th-e48 Chair Line, #1233).
//!
//! Replaces the earlier threshold heuristic. The job is an optimization problem:
//! choose a rect-packed sheet of cameras, within the 2048x2048 pixel budget, that
//! gives the highest certainty per texel for the lowest pixel expenditure, where
//! certainty includes the coherent bake's one-camera-per-coplanar-group rule.
//!
//! Samples: one canonical sample per occupied atlas pixel (stable ownership,
//! deterministic under shuffled triangle order), weighted by world surface area
//! per texel. Groups: coplanar triangle patches (bake's grouping, canonically
//! relabelled).
//!
//! For option o = (direction, tile size):
//!   q[t,o]  = visible * positive_cosine * min(1, world_area_per_texel * cos * (W/scale)^2)
//!   H[g,o]  = area-weighted fraction of group g seen with cos >= 0.5
//!   A[g,o]  = area-weighted mean q over all group samples (zeros included) * H[g,o]
//!   F(S)    = 0.4 * sum_t w[t] max_S q[t,o] + 0.6 * sum_g W[g] max_S A[g,o]
//!
//! F is monotone submodular, so greedy with deterministic tie-breaks plus a
//! bounded local-swap pass finds strong plans; the layout catalog bounds cost.
//! Shortlisted plans are re-verified at their actual tile resolution with a
//! simulation of the coherent bake's winner + owner fallback.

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
}

#[derive(Clone)]
pub struct Slot {
    pub rect: Rect,
}

#[derive(Clone)]
pub struct Template {
    pub name: &'static str,
    pub w: usize,
    pub h: usize,
    pub slots: Vec<Slot>,
    pub px: usize,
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
    pub template: &'static str,
    pub sheet_w: usize,
    pub sheet_h: usize,
    pub sheet_px: usize,
    pub views: Vec<PlanView>,
    pub objective: f64,
    pub stats: PlanStats,
}

#[derive(Clone, Debug)]
pub struct TemplateReport {
    pub name: &'static str,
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

// ---------------------------------------------------------------- catalog

pub fn catalog() -> Vec<Template> {
    // Full-budget templates only (exactly 2048x2048 = 4,194,304 px): the plan
    // fills the VRAM canvas and maximizes certainty; no smaller-budget preference.
    let mut out: Vec<Template> = Vec::new();
    let mut push = |name: &'static str, w: usize, h: usize, rects: Vec<Rect>| {
        let px: usize = rects.iter().map(|r| r.w * r.h).sum();
        let slots = rects.into_iter().map(|r| Slot { rect: r }).collect();
        out.push(Template { name, w, h, slots, px });
    };
    let grid = |cols: usize, rows: usize, t: usize| -> Vec<Rect> {
        (0..cols * rows).map(|i| Rect { x: (i % cols) * t, y: (i / cols) * t, w: t, h: t }).collect()
    };
    push("4x4-512", 2048, 2048, grid(4, 4, 512));
    push("2x2-1024", 2048, 2048, grid(2, 2, 1024));
    // 1x1-2048: one camera owns the whole canvas (exact partition, max tile).
    push("1x1-2048", 2048, 2048, vec![Rect { x: 0, y: 0, w: 2048, h: 2048 }]);
    // 1024 hero corner + 12 x 512 ring around the remaining L.
    push("hero1024-corner+12x512", 2048, 2048, vec![
        Rect { x: 0, y: 0, w: 1024, h: 1024 },
        Rect { x: 1024, y: 0, w: 512, h: 512 },
        Rect { x: 1536, y: 0, w: 512, h: 512 },
        Rect { x: 1024, y: 512, w: 512, h: 512 },
        Rect { x: 1536, y: 512, w: 512, h: 512 },
        Rect { x: 0, y: 1024, w: 512, h: 512 },
        Rect { x: 512, y: 1024, w: 512, h: 512 },
        Rect { x: 1024, y: 1024, w: 512, h: 512 },
        Rect { x: 1536, y: 1024, w: 512, h: 512 },
        Rect { x: 0, y: 1536, w: 512, h: 512 },
        Rect { x: 512, y: 1536, w: 512, h: 512 },
        Rect { x: 1024, y: 1536, w: 512, h: 512 },
        Rect { x: 1536, y: 1536, w: 512, h: 512 },
    ]);
    // 1024 hero in the centre of a 4x4 ring of 512 tiles.
    let mut hero_center = vec![Rect { x: 512, y: 512, w: 1024, h: 1024 }];
    for gy in 0..4usize {
        for gx in 0..4usize {
            if (1..=2).contains(&gx) && (1..=2).contains(&gy) { continue; }
            hero_center.push(Rect { x: gx * 512, y: gy * 512, w: 512, h: 512 });
        }
    }
    push("hero1024-center+12x512", 2048, 2048, hero_center);
    // Two 1024 heroes on top + eight 512 tiles below.
    let mut two_hero = vec![
        Rect { x: 0, y: 0, w: 1024, h: 1024 },
        Rect { x: 1024, y: 0, w: 1024, h: 1024 },
    ];
    for gy in 0..2usize {
        for gx in 0..4usize {
            two_hero.push(Rect { x: gx * 512, y: 1024 + gy * 512, w: 512, h: 512 });
        }
    }
    push("2x1024+8x512", 2048, 2048, two_hero);
    out.retain(|t| t.w == BUDGET_W && t.h == BUDGET_H && t.px == BUDGET_PX && valid_partition(t));
    out.sort_by(|a, b| (a.slots.len(), a.name).cmp(&(b.slots.len(), b.name)));
    out
}
pub fn valid_partition(t: &Template) -> bool {
    if t.slots.is_empty() { return false; }
    let mut area = 0usize;
    for s in &t.slots {
        if s.rect.w == 0 || s.rect.h == 0 { return false; }
        if s.rect.x + s.rect.w > t.w || s.rect.y + s.rect.h > t.h { return false; }
        area += s.rect.w * s.rect.h;
    }
    if area != t.w * t.h { return false; }
    for i in 0..t.slots.len() {
        for j in i + 1..t.slots.len() {
            let a = t.slots[i].rect;
            let b = t.slots[j].rect;
            if a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h {
                return false;
            }
        }
    }
    true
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
        let weight = tri_area[ti] / n;
        let (x, y) = (idx % atlas, idx / atlas);
        let g = tri_group[ti];
        let interior = x > 0 && y > 0 && x + 1 < atlas && y + 1 < atlas
            && ggrid[idx - 1] == g && ggrid[idx + 1] == g
            && ggrid[idx - atlas] == g && ggrid[idx + atlas] == g;
        out.push(Sample { x, y, p: pos[idx], n: nor[idx], group: g, weight, interior });
    }
    (out, ngroups)
}

// ---------------------------------------------------------------- candidates

#[derive(Clone, Debug)]
struct DirInfo {
    az: f32,
    el: f32,
    golden: bool,
    cam: Camera,
    scale: f32,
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

struct Cache {
    dirs: Vec<DirInfo>,
    samples: Vec<Sample>,
    ngroups: usize,
    group_w: Vec<f32>,
    group_n: Vec<usize>,
    /// per direction/sample: cos*255 when visible at probe, 0 otherwise
    base: Vec<Vec<u8>>,
    /// q for each direction, tile class, sparse (sample index, q*255) pairs
    q: Vec<Vec<Vec<(u32, u8)>>>,
    /// A[dir][tile class][group]
    a: Vec<Vec<Vec<f32>>>,
    /// H[dir][group] = area-weighted fraction of the group seen at cos >= 0.5
    h: Vec<Vec<f32>>,
    /// best achievable H per group over the candidate set
    h_ach: Vec<f32>,
    /// per-group coverage floor derived from achievable H (0 = no floor)
    target_h: Vec<f32>,
    class_sizes: Vec<usize>,
    /// objective weights are scaled by full_samples / opt_samples so the reported
    /// objective is comparable to area-weighted full-table sums
    sample_scale: f64,
}

impl Cache {
    fn class_of(&self, tile: usize) -> usize {
        self.class_sizes.iter().position(|&s| s == tile).unwrap_or_else(|| {
            // catalog uses 512/768/1024; any exotic tile maps to nearest class by clamping index
            let idx = self.class_sizes.iter().enumerate()
                .min_by_key(|(_, &s)| (s as i64 - tile as i64).abs()).map(|(i, _)| i).unwrap_or(0);
            idx
        })
    }
}

fn build_cache(meshes: &[Mesh], bbox: &Bbox, margin: f32, samples: &[Sample], ngroups: usize,
               class_sizes: &[usize], dirs_raw: &[(f32, f32, bool)], res_scale: f32) -> Cache {
    let mut dirs = Vec::with_capacity(dirs_raw.len());
    for &(az, el, golden) in dirs_raw {
        let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
        dirs.push(DirInfo { az, el, golden, scale: cam.scale, cam });
    }
    let n = samples.len();
    let mut group_w = vec![0.0f32; ngroups];
    let mut group_n = vec![0usize; ngroups];
    for s in samples {
        group_w[s.group] += s.weight;
        group_n[s.group] += 1;
    }
    let ncls = class_sizes.len();
    let mut base: Vec<Vec<u8>> = Vec::with_capacity(dirs.len());
    // cache visibility once per direction at PROBE
    for d in &dirs {
        let depth = views::render(meshes, &d.cam, PROBE);
        let tol = d.scale / PROBE as f32 * 1.5;
        let mut b = vec![0u8; n];
        for (si, s) in samples.iter().enumerate() {
            let cos = -(s.n[0] * d.cam.fwd[0] + s.n[1] * d.cam.fwd[1] + s.n[2] * d.cam.fwd[2]);
            if cos <= 0.0 { continue; }
            let (x, y, z) = d.cam.project(s.p);
            let (u, v) = d.cam.uv(x, y);
            if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
            let px = ((u * PROBE as f32) as usize).min(PROBE - 1);
            let py = (((1.0 - v) * PROBE as f32) as usize).min(PROBE - 1);
            let idx = py * PROBE + px;
            if depth.mask[idx] == 0 { continue; }
            if z > depth.z[idx] + tol { continue; }
            b[si] = (cos.min(1.0) * 255.0).round().clamp(0.0, 255.0) as u8;
        }
        base.push(b);
    }
    // q per direction/class/sample, A per direction/class/group
    let mut q: Vec<Vec<Vec<(u32, u8)>>> = Vec::with_capacity(dirs.len());
    let mut a: Vec<Vec<Vec<f32>>> = Vec::with_capacity(dirs.len());
    let mut h: Vec<Vec<f32>> = Vec::with_capacity(dirs.len());
    for (di, d) in dirs.iter().enumerate() {
        let mut sumgood0 = vec![0.0f64; ngroups];
        for (si, s) in samples.iter().enumerate() {
            let c = base[di][si] as f32 / 255.0;
            if c >= GOOD_COS { sumgood0[s.group] += s.weight as f64; }
        }
        let hv: Vec<f32> = (0..ngroups).map(|g| {
            if group_w[g] > 0.0 { (sumgood0[g] / group_w[g] as f64) as f32 } else { 0.0 }
        }).collect();
        h.push(hv);
        let mut qd: Vec<Vec<(u32, u8)>> = Vec::with_capacity(ncls);
        let mut ad: Vec<Vec<f32>> = Vec::with_capacity(ncls);
        for &tile in class_sizes {
            let k = (tile as f32 / d.scale).powi(2);
            let mut qv: Vec<(u32, u8)> = Vec::new();
            let mut sumq = vec![0.0f64; ngroups];
            let mut sumgood = vec![0.0f64; ngroups];
            for (si, s) in samples.iter().enumerate() {
                let c = base[di][si] as f32 / 255.0;
                if c <= 0.0 { continue; }
                // s.weight is world area per ANALYSIS-texel; scale by (analysis_atlas/atlas)^2 so
                // the density term measures real output pixels per atlas texel (Claude review 2026-12-21).
                let dens = (s.weight * res_scale * c * k).min(1.0);
                let val = c * dens;
                let q8 = (val * 255.0).round().clamp(0.0, 255.0) as u8;
                if q8 > 0 { qv.push((si as u32, q8)); }
                let w = s.weight as f64;
                sumq[s.group] += w * val as f64;
                if c >= GOOD_COS { sumgood[s.group] += w; }
            }
            let mut av = vec![0.0f32; ngroups];
            for g in 0..ngroups {
                if group_w[g] <= 0.0 { continue; }
                let meanq = sumq[g] / group_w[g] as f64;
                let h = sumgood[g] / group_w[g] as f64;
                av[g] = (meanq * h) as f32;
            }
            qd.push(qv);
            ad.push(av);
        }
        q.push(qd);
        a.push(ad);
    }
    let mut h_ach = vec![0.0f32; ngroups];
    for g in 0..ngroups {
        h_ach[g] = h.iter().map(|hv| hv[g]).fold(0.0f32, f32::max);
    }
    // Per-group coverage floor: every group that is meaningfully visible from
    // anywhere must reach 90% of its achievable good-angle coverage (capped at
    // the 95% coherent target). Groups below 10% achievable are effectively
    // enclosed and are not given a floor.
    let mut target_h = vec![0.0f32; ngroups];
    for g in 0..ngroups {
        let a = h_ach[g];
        target_h[g] = if a >= 0.10 { (0.90 * a).min(0.95) } else { 0.0 };
    }
    Cache { dirs, samples: samples.to_vec(), ngroups, group_w, group_n, base, q, a, h, h_ach, target_h,
            class_sizes: class_sizes.to_vec(), sample_scale: 1.0 }
}

fn objective_arrays(cache: &Cache, plan: &[(usize, usize)]) -> (Vec<f32>, Vec<f32>, Vec<f32>, f64) {
    let n = cache.samples.len();
    let mut bq = vec![0f32; n];
    let mut ba = vec![0f32; cache.ngroups];
    let mut bh = vec![0f32; cache.ngroups];
    for &(dir, cls) in plan {
        for &(i, q8) in &cache.q[dir][cls] {
            let v = q8 as f32 / 255.0;
            let idx = i as usize;
            if v > bq[idx] { bq[idx] = v; }
        }
        let av = &cache.a[dir][cls];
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
        f += OBJECTIVE_SAMPLE_W * cache.samples[i].weight as f64 * sc * bq[i] as f64;
    }
    for g in 0..cache.ngroups {
        let wg = cache.group_w[g] as f64 * sc;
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
    for &(i, q8) in &cache.q[cand.0][cand.1] {
        let idx = i as usize;
        let v = q8 as f32 / 255.0;
        if v > bq[idx] {
            gain += OBJECTIVE_SAMPLE_W * cache.samples[idx].weight as f64 * cache.sample_scale * (v - bq[idx]) as f64;
        }
    }
    let av = &cache.a[cand.0][cand.1];
    let sc = cache.sample_scale;
    for g in 0..cache.ngroups {
        if av[g] > ba[g] {
            gain += OBJECTIVE_GROUP_W * cache.group_w[g] as f64 * sc * (av[g] - ba[g]) as f64;
        }
    }
    let hv = &cache.h[cand.0];
    for g in 0..cache.ngroups {
        let t = cache.target_h[g];
        if t <= 0.0 || bh[g] >= t { continue; }
        let new_bh = bh[g].max(hv[g]);
        let old_def = (t - bh[g]).max(0.0) as f64;
        let new_def = (t - new_bh).max(0.0) as f64;
        gain += GROUP_PENALTY * cache.group_w[g] as f64 * sc * (old_def - new_def);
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

fn golden4_ids(cache: &Cache) -> Vec<usize> {
    cache.dirs.iter().enumerate().filter(|(_, d)| d.golden).map(|(i, _)| i).collect()
}

fn greedy_fill(cache: &Cache, tmpl: &Template, seed: &HashMap<usize, (usize, usize)>) -> Vec<(usize, usize)> {
    let nslots = tmpl.slots.len();
    let mut plan: Vec<Option<(usize, usize)>> = vec![None; nslots];
    let mut used: HashSet<usize> = HashSet::new();
    for (&slot, &(di, cls)) in seed {
        plan[slot] = Some((di, cls));
        used.insert(di);
    }
    // fill free slots, largest tile first, deterministic index order
    let mut order: Vec<usize> = (0..nslots).filter(|&i| plan[i].is_none()).collect();
    order.sort_by(|&a, &b| tmpl.slots[b].rect.w.cmp(&tmpl.slots[a].rect.w).then(a.cmp(&b)));
    for slot in order {
        let cls = cache.class_of(tmpl.slots[slot].rect.w);
        let cur: Vec<(usize, usize)> = plan.iter().filter_map(|x| *x).collect();
        let (bq, ba, bh, _) = objective_arrays(cache, &cur);
        let mut best: Option<(f64, bool, usize)> = None;
        for di in 0..cache.dirs.len() {
            if used.contains(&di) { continue; }
            let gain = marginal(cache, (di, cls), &bq, &ba, &bh);
            let key = (gain, cache.dirs[di].golden, di);
            if best.map_or(true, |b| better_cand(key, b)) { best = Some(key); }
        }
        if let Some((_, _, di)) = best {
            used.insert(di);
            plan[slot] = Some((di, cls));
        }
    }
    plan.into_iter().map(|x| x.unwrap_or((0, cache.class_of(512)))).collect()
}

fn local_search(cache: &Cache, plan: &mut Vec<(usize, usize)>, locked: &HashSet<usize>) -> f64 {
    let mut cur_f = objective_arrays(cache, plan).3;
    for _round in 0..2 {
        let mut improved = false;
        for s in 0..plan.len() {
            if locked.contains(&s) { continue; }
            let mut without: Vec<(usize, usize)> = plan.clone();
            without.remove(s);
            let (bq, ba, bh, _) = objective_arrays(cache, &without);
            let cls = plan[s].1;
            let used: HashSet<usize> = plan.iter().map(|p| p.0).collect();
            let mut best: Option<(f64, bool, usize)> = None;
            for di in 0..cache.dirs.len() {
                if used.contains(&di) && di != plan[s].0 { continue; }
                let gain = marginal(cache, (di, cls), &bq, &ba, &bh);
                let key = (gain, cache.dirs[di].golden, di);
                if best.map_or(true, |b| better_cand(key, b)) { best = Some(key); }
            }
            if let Some((_, _, di)) = best {
                if di != plan[s].0 {
                    let mut cand = plan.clone();
                    cand[s] = (di, cls);
                    let f = objective_arrays(cache, &cand).3;
                    if f > cur_f + 1e-12 {
                        *plan = cand;
                        cur_f = f;
                        improved = true;
                    }
                }
            }
        }
        if !improved { break; }
    }
    cur_f
}

// ---------------------------------------------------------------- full-res check

fn full_cos(meshes: &[Mesh], cam: &Camera, tile: usize, samples: &[Sample]) -> Vec<u8> {
    let d = views::render_rect(meshes, cam, tile, tile);
    let tol = cam.scale / tile as f32 * 1.5;
    let mut out = vec![0u8; samples.len()];
    for (si, s) in samples.iter().enumerate() {
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        if cos <= 1e-3 { continue; }
        let (x, y, z) = cam.project(s.p);
        let (u, v) = cam.uv(x, y);
        if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
        let px = ((u * tile as f32) as usize).min(tile - 1);
        let py = (((1.0 - v) * tile as f32) as usize).min(tile - 1);
        let idx = py * tile + px;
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
    // baseline plan (golden4): compute per-group visible and single-good fractions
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
    // Seam-risk *important* faces: a mostly visible face with a near-complete
    // single-camera owner; tiny bevels/chamfers are not seam-critical.
    let total: usize = size.iter().sum();
    let min_size = (total / 100).max(1000);
    let prot: Vec<usize> = (0..ngroups).filter(|&g| {
        if size[g] < min_size { return false; }
        let vf = vis[g] as f64 / size[g] as f64;
        let sf = single[g] as f64 / size[g] as f64;
        vf >= 0.90 && sf >= 0.90 && sf < 0.95
    }).collect();
    (prot, masks)
}

/// Clamped projected pixel density per sample for one view (same formula as the q term):
/// min(1, world_area_per_texel * cos * (tile / scale)^2), scaled to the real atlas.
fn dens_for(samples: &[Sample], cam: &Camera, tile: usize, res_scale: f32) -> Vec<f32> {
    let k = (tile as f32 / cam.scale).powi(2);
    samples.iter().map(|s| {
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        (s.weight * res_scale * cos.max(0.05) * k).min(1.0)
    }).collect()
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
    for g in 0..ngroups {
        single[g] = good_c.iter().map(|c| c[g]).max().unwrap_or(0);
    }
    let mut winner = vec![0usize; ngroups];
    for g in 0..ngroups {
        if size[g] == 0 { continue; }
        let mut best = -1.0f64;
        for (ci, m) in mas.iter().enumerate() {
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
    for &si in indices {
        let s = &samples[si];
        let cos = -(s.n[0] * cam.fwd[0] + s.n[1] * cam.fwd[1] + s.n[2] * cam.fwd[2]);
        if cos < GOOD_COS { continue; }
        let (x, y, z) = cam.project(s.p);
        let (u, v) = cam.uv(x, y);
        if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
        let px = ((u * PROBE as f32) as usize).min(PROBE - 1);
        let py = (((1.0 - v) * PROBE as f32) as usize).min(PROBE - 1);
        let idx = py * PROBE + px;
        if depth.mask[idx] == 0 { continue; }
        if z > depth.z[idx] + tol { continue; }
        sum += s.weight;
    }
    sum / group_w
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
    let cat = catalog();
    let mut class_sizes: Vec<usize> = Vec::new();
    for t in &cat {
        for s in &t.slots {
            if !class_sizes.contains(&s.rect.w) { class_sizes.push(s.rect.w); }
        }
    }
    class_sizes.sort_unstable();

    // Phase 1: base candidate directions (golden4 + axes + fib64 + every group normal).
    let mut dirs = candidate_directions(&opt_samples, ngroups);
    // Caller-forced camera angles: exact directions, locked into the plan.
    let mut forced_ids: Vec<usize> = Vec::new();
    for &(az, el) in forced {
        let a = az.rem_euclid(360.0);
        let e = el.clamp(-89.0, 89.0);
        // replace a near-duplicate base direction with the exact requested angle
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
    let cache0 = build_cache(meshes, bbox, margin, &opt_samples, ngroups, &class_sizes, &dirs, res_scale);
    // Phase 2: for every poorly-covered-but-visible group, search small angular
    // offsets around its normal and add the best face-on/offset view.
    let mut gidx: Vec<Vec<usize>> = vec![Vec::new(); ngroups];
    for (i, smp) in opt_samples.iter().enumerate() { gidx[smp.group].push(i); }
    let mut gw = vec![0.0f32; ngroups];
    for smp in &opt_samples { gw[smp.group] += smp.weight; }
    let mut poor: Vec<usize> = (0..ngroups)
        .filter(|&g| cache0.h_ach[g] >= 0.05 && cache0.h_ach[g] < 0.70)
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
            if h > cache0.h_ach[g] + 0.02 {
                add_dir(&mut dirs, az, el, false);
            }
        }
    }
    let mut cache = build_cache(meshes, bbox, margin, &opt_samples, ngroups, &class_sizes, &dirs, res_scale);
    cache.sample_scale = all_samples.len() as f64 / opt_samples.len().max(1) as f64;
    let golden = golden4_ids(&cache);

    // Baseline: golden-4 at 512 on the FULL sample table.
    let base_cls = cache.class_of(512);
    let base_cams: Vec<(Camera, usize)> = golden.iter()
        .map(|&d| (cache.dirs[d].cam, 512usize)).collect();
    let base_masks: Vec<Vec<u8>> = base_cams.iter().map(|(c, t)| full_cos(meshes, c, *t, &all_samples)).collect();
    let base_dens: Vec<Vec<f32>> = base_cams.iter().map(|(c, t)| dens_for(&all_samples, c, *t, res_scale)).collect();
    let mut baseline = stats_from_masks(&base_masks, &base_dens, &all_samples, ngroups);
    let base_full: Vec<(Vec<u8>, bool)> = base_masks.iter().map(|m| (m.clone(), false)).collect();
    let (protected, _bm) = protected_groups(&all_samples, ngroups, &base_full);
    let _ = base_cls;

    // Per-group target check helper (full sample counts).
    let th = (GOOD_COS * 255.0).round() as u8;
    let full_n = all_samples.len();
    let mut full_size = vec![0usize; ngroups];
    for s in &all_samples { full_size[s.group] += 1; }
    let check_targets = |masks: &[Vec<u8>]| -> (usize, usize, Vec<String>) {
        let mut single = vec![0usize; ngroups];
        for m in masks {
            let mut gc = vec![0usize; ngroups];
            for i in 0..full_n {
                if m[i] >= th { gc[all_samples[i].group] += 1; }
            }
            for g in 0..ngroups { if gc[g] > single[g] { single[g] = gc[g]; } }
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

    // Reference objective: all candidate directions at the largest tile class.
    // Per-camera cost is a fraction of this, so the penalty scales with object
    // size instead of being an absolute constant.
    let ref_plan: Vec<(usize, usize)> = (0..cache.dirs.len())
        .map(|d| (d, cache.class_sizes.len() - 1)).collect();
    let f_ref = objective_arrays(&cache, &ref_plan).3.abs().max(1.0);
    let view_cost = VIEW_COST_FRAC * f_ref;
    let seen_floor = (baseline.seen as f64 * (1.0 - BASELINE_SLACK)) as usize;
    let good_floor = (baseline.good as f64 * (1.0 - BASELINE_SLACK)) as usize;

    // Evaluate every full-budget template; pick the best objective *net of
    // per-camera cost* among feasible plans.
    let mut tried: Vec<TemplateReport> = Vec::new();
    let mut best_feasible: Option<Plan> = None;
    let mut best_feasible_score = f64::NEG_INFINITY;
    let mut best_fallback: Option<Plan> = None;
    let mut best_fallback_score = f64::NEG_INFINITY;
    for tmpl in &cat {
        if tmpl.slots.len() < forced_ids.len() {
            tried.push(TemplateReport {
                name: tmpl.name, sheet_w: tmpl.w, sheet_h: tmpl.h, px: tmpl.px,
                views: tmpl.slots.len(), objective: f64::NEG_INFINITY, feasible: false,
                reason: format!("too few slots ({}) for {} forced view(s)", tmpl.slots.len(), forced_ids.len()),
                stats: PlanStats::default(),
            });
            continue;
        }
        let mut plans: Vec<Vec<(usize, usize)>> = Vec::new();
        let mut locked_slots: HashSet<usize> = HashSet::new();
        if !forced_ids.is_empty() {
            // Put forced camera(s) on the largest tiles (hero first), lock them.
            let mut slots_by_size: Vec<usize> = (0..tmpl.slots.len()).collect();
            slots_by_size.sort_by(|&a, &b| tmpl.slots[b].rect.w.cmp(&tmpl.slots[a].rect.w).then(a.cmp(&b)));
            let mut seed: HashMap<usize, (usize, usize)> = HashMap::new();
            for (k, &di) in forced_ids.iter().enumerate() {
                let slot = slots_by_size[k];
                seed.insert(slot, (di, cache.class_of(tmpl.slots[slot].rect.w)));
                locked_slots.insert(slot);
            }
            plans.push(greedy_fill(&cache, tmpl, &seed));
        } else {
            plans.push(greedy_fill(&cache, tmpl, &HashMap::new()));
            let g512: Vec<usize> = (0..tmpl.slots.len()).filter(|&i| tmpl.slots[i].rect.w == 512).collect();
            if g512.len() >= 4 && golden.len() == 4 {
                let mut seed: HashMap<usize, (usize, usize)> = HashMap::new();
                for (k, &slot) in g512.iter().take(4).enumerate() {
                    seed.insert(slot, (golden[k], cache.class_of(512)));
                }
                plans.push(greedy_fill(&cache, tmpl, &seed));
            }
        }
        let mut best_t: Option<(f64, Vec<(usize, usize)>)> = None;
        for mut p in plans {
            let f = objective_arrays(&cache, &p).3;
            if best_t.as_ref().map_or(true, |(bf, _)| f > *bf + 1e-12) { best_t = Some((f, p)); }
        }
        let (_, mut pl) = best_t.unwrap();
        let f = local_search(&cache, &mut pl, &locked_slots);
        let forced_set: HashSet<usize> = forced_ids.iter().copied().collect();
        let mut views_pl: Vec<PlanView> = Vec::new();
        let mut cams_t: Vec<(Camera, usize)> = Vec::new();
        for (slot_i, &(di, cls)) in pl.iter().enumerate() {
            let rect = tmpl.slots[slot_i].rect;
            let cam = cache.dirs[di].cam;
            views_pl.push(PlanView { cam, rect, az: cache.dirs[di].az, el: cache.dirs[di].el,
                                     dir_id: di, golden: cache.dirs[di].golden,
                                     forced: forced_set.contains(&di) });
            cams_t.push((cam, cache.class_sizes[cls]));
        }
        let masks_full: Vec<Vec<u8>> = cams_t.iter()
            .map(|(c, t)| full_cos(meshes, c, *t, &all_samples)).collect();
        let dens_full: Vec<Vec<f32>> = cams_t.iter().map(|(c, t)| dens_for(&all_samples, c, *t, res_scale)).collect();
        let mut stats = stats_from_masks(&masks_full, &dens_full, &all_samples, ngroups);
        let (gt, gok, g_reasons) = check_targets(&masks_full);
        stats.group_targets = gt;
        stats.group_targets_ok = gok;
        // Protected seam-risk faces: >=95% single good AND zero interior fallback.
        let mut prot_ok = 0usize;
        let mut prot_reasons: Vec<String> = Vec::new();
        for &g in &protected {
            let mut single = 0usize;
            let mut best = -1.0f64; let mut win = 0usize;
            for (ci, m) in masks_full.iter().enumerate() {
                let mut gc = 0usize; let mut score = 0.0f64; let mut cnt = 0usize;
                for i in 0..full_n {
                    if all_samples[i].group != g { continue; }
                    if m[i] >= th { gc += 1; }
                    if m[i] > 0 { cnt += 1; score += ((m[i] as f32 / 255.0).max(0.05) * dens_full[ci][i]) as f64; }
                }
                if gc > single { single = gc; }
                let w = score * (cnt as f64 / full_size[g].max(1) as f64);
                if w > best + 1e-12 { best = w; win = ci; }
            }
            let mut fallback = 0usize;
            for i in 0..full_n {
                if all_samples[i].group != g || !all_samples[i].interior { continue; }
                if masks_full.iter().any(|m| m[i] > 0) && masks_full[win][i] == 0 { fallback += 1; }
            }
            if single as f64 >= 0.95 * full_size[g] as f64 && fallback == 0 { prot_ok += 1; } else {
                prot_reasons.push(format!("group{} single {:.3} fallback {}",
                    g, single as f64 / full_size[g].max(1) as f64, fallback));
            }
        }
        stats.protected = protected.len();
        stats.protected_ok = prot_ok;
        let mut reasons: Vec<String> = Vec::new();
        if stats.seen < seen_floor { reasons.push(format!("seen {} < baseline floor {} (baseline {})", stats.seen, seen_floor, baseline.seen)); }
        if stats.good < good_floor { reasons.push(format!("good {} < baseline floor {} (baseline {})", stats.good, good_floor, baseline.good)); }
        if gok < gt {
            let show: Vec<String> = g_reasons.iter().take(4).cloned().collect();
            reasons.push(format!("group floors {}/{}: {}", gok, gt, show.join("; ")));
        }
        if prot_ok < protected.len() {
            reasons.push(format!("protected {}/{}: {}", prot_ok, protected.len(), prot_reasons.join("; ")));
        }
        let feasible = reasons.is_empty();
        let plan = Plan {
            template: tmpl.name, sheet_w: tmpl.w, sheet_h: tmpl.h, sheet_px: tmpl.px,
            views: views_pl, objective: f, stats: stats.clone(),
        };
        tried.push(TemplateReport {
            name: tmpl.name, sheet_w: tmpl.w, sheet_h: tmpl.h, px: tmpl.px,
            views: tmpl.slots.len(), objective: f, feasible,
            reason: if feasible { "meets target".into() } else { reasons.join("; ") },
            stats: stats.clone(),
        });
        let net = f - view_cost * tmpl.slots.len() as f64;
        if feasible {
            if net > best_feasible_score + 1e-12 {
                best_feasible_score = net;
                best_feasible = Some(plan);
            }
        } else if net > best_fallback_score + 1e-12 {
            best_fallback_score = net;
            best_fallback = Some(plan);
        }
    }
    let plan = best_feasible.or(best_fallback).unwrap_or_else(|| {
        let tmpl = &catalog()[0];
        let views_pl: Vec<PlanView> = golden.iter().take(tmpl.slots.len()).zip(tmpl.slots.iter()).map(|(&d, s)| PlanView {
            cam: cache.dirs[d].cam, rect: s.rect, az: cache.dirs[d].az, el: cache.dirs[d].el,
            dir_id: d, golden: true, forced: false,
        }).collect();
        Plan { template: tmpl.name, sheet_w: tmpl.w, sheet_h: tmpl.h, sheet_px: tmpl.px,
               views: views_pl, objective: 0.0, stats: baseline.clone() }
    });
    Optimization { plan, baseline, tried, candidates: cache.dirs.len(),
                   samples: all_samples.len(), groups: ngroups }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalog_partitions_are_exact_and_fill_the_budget() {
        let cat = catalog();
        assert!(cat.len() >= 5);
        for t in &cat {
            assert!(valid_partition(t), "{} is not an exact partition", t.name);
            assert_eq!((t.w, t.h), (BUDGET_W, BUDGET_H));
            let px: usize = t.slots.iter().map(|s| s.rect.w * s.rect.h).sum();
            assert_eq!(px, t.px);
            assert_eq!(px, BUDGET_PX, "{} must fill 2048x2048", t.name);
        }
        let names: Vec<&str> = cat.iter().map(|t| t.name).collect();
        assert!(names.contains(&"4x4-512"));
        assert!(names.contains(&"2x2-1024"));
        assert!(names.contains(&"hero1024-corner+12x512"));
        assert!(names.contains(&"hero1024-center+12x512"));
        assert!(names.contains(&"2x1024+8x512"));
    }

    #[test]
    fn sample_table_is_deterministic_under_shuffled_triangles() {
        let base = Mesh {
            name: "chairlike".into(),
            positions: vec![
                [-1.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0],
                [-1.0, 0.0, -1.0], [1.0, 0.0, -1.0], [1.0, 1.0, -1.0], [-1.0, 1.0, -1.0],
            ],
            uvs: vec![
                [0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0],
                [0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0],
            ],
            normals: vec![[0.0, 0.0, 1.0]; 8],
            indices: vec![[0, 1, 2], [0, 2, 3], [4, 6, 5], [4, 7, 6]],
        };
        let mut shuf = base.clone();
        shuf.indices = vec![[0, 2, 3], [4, 6, 5], [0, 1, 2], [4, 7, 6]];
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
    fn simple_box_does_not_oversubscribe_cameras() {
        // A plain box used to get escalated to 13-16 cameras for a <1% objective
        // gain; camera count is a cost now (th-31t "too many cameras").
        let mut positions = Vec::new();
        let mut uvs = Vec::new();
        let mut normals = Vec::new();
        let mut indices = Vec::new();
        let faces: [([f32; 3], [f32; 3], [f32; 3]); 6] = [
            ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]),
            ([-1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, -1.0]),
            ([0.0, 1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]),
            ([0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, -1.0]),
            ([0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
            ([0.0, 0.0, -1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
        ];
        for (fi, (n, u, v)) in faces.iter().enumerate() {
            let base = (fi * 4) as u32;
            let cu = fi / 3; let cv = fi % 3;
            for (k, (su, sv)) in [(-1.0f32, -1.0f32), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)].iter().enumerate() {
                let p = [n[0] + u[0] * su + v[0] * sv,
                         n[1] + u[1] * su + v[1] * sv,
                         n[2] + u[2] * su + v[2] * sv];
                positions.push(p);
                normals.push(*n);
                uvs.push([(cu as f32 + 0.5 * (*su + 1.0)) / 3.0, (cv as f32 + 0.5 * (*sv + 1.0)) / 3.0]);
                let _ = k;
            }
            indices.push([base, base + 1, base + 2]);
            indices.push([base, base + 2, base + 3]);
        }
        let mesh = Mesh { name: "box".into(), positions, uvs, normals, indices };
        let meshes = vec![mesh];
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 512, 1.2, &[]);
        let plan = &opt.plan;
        assert!(plan.views.len() <= 8,
                "simple box got {} views: {:?}", plan.views.len(), opt.tried);
        assert_eq!(plan.stats.group_targets_ok, plan.stats.group_targets);
        println!("BOX PLAN {} views {} stats {:?}", plan.template, plan.views.len(), plan.stats);
        for t in &opt.tried { println!("BOX TRY {} {}v obj {:.4} feasible {} reason {}", t.name, t.views, t.objective, t.feasible, t.reason); }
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
        assert_eq!((plan.sheet_w, plan.sheet_h), (2048, 2048));
    }

    #[test]
    fn chair_plan_fixes_backrest_without_losing_baseline_coverage() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
        let meshes = crate::geom::load(&path).expect("load chair_geo_uv.glb");
        let bbox = fit::robust_bbox(&meshes);
        let opt = optimize(&meshes, &bbox, 512, 1.2, &[]);
        let plan = &opt.plan;
        assert_eq!((plan.sheet_w, plan.sheet_h, plan.sheet_px), (2048, 2048, BUDGET_PX),
                   "full 2048x2048 budget must be used");
        assert!(opt.tried.iter().any(|t| t.feasible), "no feasible plan: {:?}", opt.tried);
        // must not lose previously observed/good samples
        assert!(plan.stats.seen >= opt.baseline.seen);
        assert!(plan.stats.good >= opt.baseline.good);
        // every visible group reaches its achievable coverage floor
        assert!(plan.stats.group_targets > 0);
        assert_eq!(plan.stats.group_targets_ok, plan.stats.group_targets,
                   "group floors not met: {:?}", opt.tried);
        assert!(opt.baseline.group_targets_ok < opt.baseline.group_targets,
                "group floors should be active on the golden-4 baseline");
        // the protected backrest is owned with zero interior fallback
        assert_eq!(plan.stats.protected_ok, plan.stats.protected);
        // there is a face-on front camera near AZ 90 for the backrest
        let front = plan.views.iter().any(|v| {
            let n = [0.0f32, 0.16, 0.99];
            let cos = -(v.cam.fwd[0] * n[0] + v.cam.fwd[1] * n[1] + v.cam.fwd[2] * n[2]);
            cos >= 0.85
        });
        assert!(front, "plan has no face-on backrest view: {:?}", plan.views.iter().map(|v| (v.az, v.el)).collect::<Vec<_>>());
        println!("PLAN {} {}x{} views {} obj {:.4} stats {:?} baseline {:?} views {:?}", plan.template, plan.sheet_w, plan.sheet_h, plan.views.len(), plan.objective, plan.stats, opt.baseline, plan.views.iter().map(|v| (v.az.round(), v.el.round(), v.rect.x, v.rect.y, v.rect.w)).collect::<Vec<_>>());
        for t in &opt.tried {
            println!("TRY {} {}x{} {}v obj {:.4} feasible {} reason {}", t.name, t.sheet_w, t.sheet_h, t.views, t.objective, t.feasible, t.reason);
        }
    }
}
