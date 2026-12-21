//! Texel table + multi-view projection with a depth test and a median vote.
use crate::geom::Mesh;
use crate::views::{Camera, Depth};

#[derive(Clone, Copy, Debug)]
pub struct Texel {
    pub x: u32,
    pub y: u32,
    pub p: [f32; 3],
    /// face normal at this texel, for back-facing rejection
    pub n: [f32; 3],
    /// coplanar face group (triangulated polygons of one flat face share a group)
    pub group: u32,
    /// world surface area per atlas texel (m^2) for the density term in coherent scoring
    pub weight: f32,
}

/// Group triangles into coplanar patches by shared edge + identical normal.
/// A triangulated flat polygon (a quad, a cap, a flange disc) becomes one group so
/// view selection can commit to one camera per face instead of switching cameras per
/// texel (the "Dial Block": half of one body-side face came from the AZ53 EL-38
/// below-view while the other half came from AZ0 EL+38, leaving a rectangular patch).
pub fn coplanar_groups(meshes: &[Mesh]) -> Vec<u32> {
    use std::collections::HashMap;
    fn find(p: &mut [usize], mut x: usize) -> usize {
        while p[x] != x { p[x] = p[p[x]]; x = p[x]; }
        x
    }
    let mut normals: Vec<[f32; 3]> = Vec::new();
    let mut parent: Vec<usize> = Vec::new();
    let mut base = 0usize;
    for m in meshes {
        let mut edges: HashMap<(u32, u32), Vec<usize>> = HashMap::new();
        for (ti, t) in m.indices.iter().enumerate() {
            let (p0, p1, p2) = (m.positions[t[0] as usize], m.positions[t[1] as usize], m.positions[t[2] as usize]);
            let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
            let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
            let cr = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
            let ln = (cr[0]*cr[0]+cr[1]*cr[1]+cr[2]*cr[2]).sqrt();
            normals.push(if ln > 1e-12 { [cr[0]/ln, cr[1]/ln, cr[2]/ln] } else { [0.0, 0.0, 0.0] });
            parent.push(base + ti);
            for (a, b) in [(t[0], t[1]), (t[1], t[2]), (t[2], t[0])] {
                edges.entry((a.min(b), a.max(b))).or_default().push(base + ti);
            }
        }
        for list in edges.values() {
            for i in 0..list.len() {
                for j in (i + 1)..list.len() {
                    let (a, b) = (list[i], list[j]);
                    let d = normals[a][0]*normals[b][0] + normals[a][1]*normals[b][1] + normals[a][2]*normals[b][2];
                    if d > 0.9999 { // coplanar (within ~0.8 deg); a curved surface does not chain
                        let ra = find(&mut parent, a); let rb = find(&mut parent, b);
                        if ra != rb { parent[rb] = ra; }
                    }
                }
            }
        }
        base += m.indices.len();
    }
    let mut ids: HashMap<usize, u32> = HashMap::new();
    let mut out = Vec::with_capacity(parent.len());
    let mut next = 0u32;
    for i in 0..parent.len() {
        let r = find(&mut parent, i);
        let id = if let Some(&v) = ids.get(&r) { v } else { let v = next; next += 1; ids.insert(r, v); v };
        out.push(id);
    }
    out
}

/// Every texel centre inside a UV triangle, with its 3D point. Cache this per mesh.
pub fn texels(meshes: &[Mesh], atlas: usize) -> Vec<Texel> {
    let a = atlas as f32;
    let mut out = Vec::new();
    let (mut tris, mut denbad) = (0usize, 0usize);
    let groups = coplanar_groups(meshes);
    let mut tri_idx = 0usize;
    for m in meshes {
        let uvs: Vec<[f32; 2]> = m.uvs.clone();
        for (t, uv) in m.indices.iter().zip(m.tri_uvs()) {
            let this_group = groups.get(tri_idx).copied().unwrap_or(tri_idx as u32);
            tri_idx += 1;
            let (p0, p1, p2) = (m.positions[t[0] as usize], m.positions[t[1] as usize], m.positions[t[2] as usize]);
            let (uv0, uv1, uv2) = uv;
            let x0 = ((uv0[0].min(uv1[0]).min(uv2[0]) * a).floor().max(0.0)) as i64;
            let x1 = ((uv0[0].max(uv1[0]).max(uv2[0]) * a).ceil().min(a - 1.0)) as i64;
            let y0 = ((uv0[1].min(uv1[1]).min(uv2[1]) * a).floor().max(0.0)) as i64;
            let y1 = ((uv0[1].max(uv1[1]).max(uv2[1]) * a).ceil().min(a - 1.0)) as i64;
            let _ = &uvs;
            tris += 1;
            let den = (uv1[1] - uv2[1]) * (uv0[0] - uv2[0]) + (uv2[0] - uv1[0]) * (uv0[1] - uv2[1]);
            if den.abs() < 1e-12 { denbad += 1; continue; }
            let eps = 0.5 / a;
            let e12 = ((uv1[0]-uv2[0]).powi(2) + (uv1[1]-uv2[1]).powi(2)).sqrt();
            let e20 = ((uv2[0]-uv0[0]).powi(2) + (uv2[1]-uv0[1]).powi(2)).sqrt();
            let e01 = ((uv0[0]-uv1[0]).powi(2) + (uv0[1]-uv1[1]).powi(2)).sqrt();
            let (t0, t1, t2) = (-(eps*e12)/den.abs(), -(eps*e20)/den.abs(), -(eps*e01)/den.abs());
            for y in y0..=y1 {
                for x in x0..=x1 {
                    let (px, py) = ((x as f32 + 0.5) / a, (y as f32 + 0.5) / a);
                    let w0 = ((uv1[1] - uv2[1]) * (px - uv2[0]) + (uv2[0] - uv1[0]) * (py - uv2[1])) / den;
                    let w1 = ((uv2[1] - uv0[1]) * (px - uv2[0]) + (uv0[0] - uv2[0]) * (py - uv2[1])) / den;
                    let w2 = 1.0 - w0 - w1;
                    // Blender's scale-aware half-texel tolerance: lets a texel on an
                    // edge be claimed by both adjacent triangles, which is how its
                    // seams receive votes from both sides.
                    if w0 < t0 || w1 < t1 || w2 < t2 { continue; }
                    let (e1, e2) = ([p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]],
                                    [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]]);
                    let cr = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
                    let ln = (cr[0]*cr[0]+cr[1]*cr[1]+cr[2]*cr[2]).sqrt().max(1e-12);
                    let texel_area = (0.5 * den.abs() * a * a).max(1.0);
                    let weight = (0.5 * ln) / texel_area;
                    out.push(Texel {
                        weight,
                        x: x as u32,
                        y: y as u32,
                        n: [cr[0]/ln, cr[1]/ln, cr[2]/ln],
                        group: this_group,
                        p: [
                            w0 * p0[0] + w1 * p1[0] + w2 * p2[0],
                            w0 * p0[1] + w1 * p1[1] + w2 * p2[1],
                            w0 * p0[2] + w1 * p1[2] + w2 * p2[2],
                        ],
                    });
                }
            }
        }
    }
    if out.is_empty() && tris > 0 {
        let m = &meshes[0];
        let (mut u0, mut u1, mut v0, mut v1) = (f32::INFINITY, f32::NEG_INFINITY, f32::INFINITY, f32::NEG_INFINITY);
        for uv in &m.uvs { u0=u0.min(uv[0]); u1=u1.max(uv[0]); v0=v0.min(uv[1]); v1=v1.max(uv[1]); }
        eprintln!("DEBUG tris={} uvs={} uv bbox u {:.3}..{:.3} v {:.3}..{:.3} sample {:?}",
                  tris, m.uvs.len(), u0, u1, v0, v1, &m.uvs[..m.uvs.len().min(3)]);
    }
    if denbad == tris && tris > 0 {
        eprintln!("texels: every triangle has degenerate UVs — unwrap the mesh (sculta `| unwrap()`) before baking");
    }
    out
}

#[derive(Clone, Copy, PartialEq)]
pub enum Vote { Median, Min, Best, Weighted, HeadOn, WMedian, Coherent }

pub struct BakeReport {
    pub atlas: Vec<[f32; 3]>,
    /// 1 where at least one camera contributed a sample (before filling)
    pub direct: Vec<u8>,
    /// number of cameras that voted for each texel
    pub counts: Vec<u32>,
    /// 1 where the colour came from neighbour propagation
    pub filled: Vec<u8>,
    /// 1 where the colour came from the global fallback (no connected observation)
    pub fallback: Vec<u8>,
}

/// Pixel rectangle of one panel inside the sheet (th-e48 variable-tile sheets).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Rect {
    pub x: usize,
    pub y: usize,
    pub w: usize,
    pub h: usize,
}

pub struct Sheet {
    pub rgb: Vec<u8>,
    pub w: usize,
    pub h: usize,
    /// Pixel rect of each panel in the sheet; panels must not overlap. A uniform
    /// legacy grid is expressed as equal rects, so one code path serves both.
    pub rects: Vec<Rect>,
    /// 1 = usable sample; from `auto_mask` (flood fill from panel borders, eroded).
    /// `None` falls back to the chromatic key test.
    pub mask: Option<Vec<u8>>,
    pub key: [f32; 3],
    pub key_tol: f32,
}

/// A single camera's view into one sheet. Sheets may differ in size, aspect and
/// panel grid; only the cameras need to be in the same world space.
pub struct ViewRef {
    pub sheet: usize,
    pub panel: usize,
    pub cam: Camera,
    pub depth: Depth,
    /// [du0,du1,dv0,dv1, gu0,gu1,gv0,gv1] mapping depth frame -> generated panel frame
    pub reg: [f32; 8],
}

pub struct Bake {
    /// texels inside this world-space box use Vote::Best instead of `vote`
    pub region: Option<[f32; 6]>,
    pub vote: Vote,
    /// per-view offset in sheet texels: creates view disagreement -> emergent weathering
    pub jitter: f32,
    pub sheets: Vec<Sheet>,
    pub views: Vec<ViewRef>,
    pub atlas: usize,
    pub depth_tol: f32,
}

/// Minimum positive facing cosine for a camera to vote on a texel. Exactly
/// edge-on faces (cos == 0) project to a line; accepting them let AZ90 EL+7 own
/// the armrest inner faces in the 16-view chair bake (th-e48: camera 10 at
/// cos 0 projected the whole +x face onto one pixel column and won the
/// coherent group on the 0.05 weight floor).
pub const MIN_FACE_COS: f32 = 1e-3;

fn faces_camera(n: [f32; 3], fwd: [f32; 3]) -> bool {
    -(n[0] * fwd[0] + n[1] * fwd[1] + n[2] * fwd[2]) > MIN_FACE_COS
}

fn median(mut v: Vec<[f32; 3]>) -> Option<[f32; 3]> {
    if v.is_empty() { return None; }
    let n = v.len();
    let mut out = [0.0f32; 3];
    for ch in 0..3 {
        let mut vals: Vec<f32> = v.iter().map(|c| c[ch]).collect();
        vals.sort_by(|a, b| a.total_cmp(b));
        out[ch] = if n % 2 == 0 { (vals[n / 2 - 1] + vals[n / 2]) * 0.5 } else { vals[n / 2] };
    }
    Some(out)
}

impl Bake {
    pub fn run(&self, texels: &[Texel]) -> Vec<[f32; 3]> { self.run_report(texels).atlas }

    pub fn run_report(&self, texels: &[Texel]) -> BakeReport {
        let norm = std::env::var("DUSTBAKE_NORM").ok().as_deref() == Some("1");
        let normed: Vec<Vec<u8>> = if norm {
            self.sheets.iter().map(|s| normalise_panels(&s.rgb, s.w, s.h, &s.rects, s.key, s.key_tol)).collect()
        } else { Vec::new() };
        let mut direct = vec![0u8; self.atlas * self.atlas];
        let mut counts = vec![0u32; self.atlas * self.atlas];
        let (mut r_proj, mut r_mask, mut r_depth, mut r_key, mut r_back, mut r_auto) = (0usize, 0usize, 0usize, 0usize, 0usize, 0usize);
        let (mut n_att, mut n_acc) = (0usize, 0usize);
        let mut r_vis = 0usize;
        let mut r_unc = 0usize;
        let mut r_zero = 0usize;
        let dump = std::env::var("DUSTBAKE_SAMPLES").ok();
        let mut recs: Vec<String> = Vec::new();
        let stride: usize = std::env::var("DUSTBAKE_SAMPLE_STRIDE").ok().and_then(|v| v.parse().ok()).unwrap_or(997);

        // Read once, not per texel or per sample: these were millions of locked
        // environment reads and a fresh Vec allocation for every accepted sample.
        let only: Option<usize> = std::env::var("DUSTBAKE_ONLY_CAM").ok().and_then(|v| v.parse().ok());
        let noback = std::env::var("DUSTBAKE_NOBACK").ok().as_deref() == Some("1");
        let noreg = std::env::var("DUSTBAKE_NOREG").ok().as_deref() == Some("1");
        let flipu = std::env::var("DUSTBAKE_SHEETFLIPU").ok().as_deref() == Some("1");
        let flipv = std::env::var("DUSTBAKE_SHEETFLIP").ok().as_deref() == Some("1");
        let nomask = std::env::var("DUSTBAKE_NOMASKR").ok().as_deref() == Some("1");
        let cweights: Vec<f32> = std::env::var("DUSTBAKE_CAM_WEIGHTS").ok()
            .map(|v| v.split(',').filter_map(|x| x.trim().parse().ok()).collect())
            .unwrap_or_default();
        // per-view vote-count maps: a texel a view never voted on does not accept that
        // view's sample. This is visibility without a threshold or a light rig.
        let gate: Option<Vec<Vec<u8>>> = std::env::var("DUSTBAKE_GATE_DIR").ok().map(|dir| {
            (0..self.views.len()).map(|i| {
                let p = format!("{}/lit_{}_counts.png", dir, i);
                let im = image::open(&p).unwrap_or_else(|e| panic!("gate map {}: {}", p, e)).to_luma8();
                assert_eq!(im.width() as usize, self.atlas, "gate map {} has wrong size", p);
                im.into_raw()
            }).collect()
        });
        if gate.is_some() { eprintln!("gate: {} count maps at {}^2", self.views.len(), self.atlas); }
        let a = self.atlas;
        let mut atlas = vec![[0.0f32; 3]; a * a];
        let mut painted = vec![0u8; a * a];
        // Vote::Coherent: pick ONE camera per coplanar face group by total accepted
        // view weight (coverage x facing) before baking. Per-texel voting let a camera
        // that sees only part of a face (occluded by a flange, grazing sliver) own that
        // part and the other camera own the rest, leaving a hard block every run.
        let coherent = self.vote == Vote::Coherent;
        let mut group_best: Vec<Option<usize>> = Vec::new();
        if coherent {
            let mut ngroups = 0usize;
            for t in texels { ngroups = ngroups.max(t.group as usize + 1); }
            let mut score = vec![vec![0f32; self.views.len()]; ngroups];
            let mut seen = vec![vec![0u32; self.views.len()]; ngroups];
            let mut total = vec![0u32; ngroups];
            for t in texels {
                total[t.group as usize] += 1;
                for (i, vr) in self.views.iter().enumerate() {
                    if let Some(k) = only { if i != k { continue; } }
                    if let Some(g) = &gate {
                        if g[i][t.y as usize * a + t.x as usize] == 0 { continue; }
                    }
                    let cam = &vr.cam;
                    let sh = &self.sheets[vr.sheet];
                    let rect = sh.rects.get(vr.panel).copied().unwrap_or(Rect { x: 0, y: 0, w: sh.w, h: sh.h });
                    let cell_w = rect.w;
                    let cell_h = rect.h;
                    if !noback && !faces_camera(t.n, cam.fwd) { continue; }
                    let (x, y, z) = cam.project(t.p);
                    let (ud, vd) = cam.uv(x, y);
                    let mut u = ud; let mut v = vd;
                    let r = &vr.reg;
                    if !noreg && r[1] - r[0] > 1e-4 && r[3] - r[2] > 1e-4 {
                        u = (ud - r[0]) / (r[1] - r[0]) * (r[5] - r[4]) + r[4];
                        v = (vd - r[2]) / (r[3] - r[2]) * (r[7] - r[6]) + r[6];
                    }
                    if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
                    let d = &vr.depth;
                    let px = ((ud * d.w as f32) as usize).min(d.w - 1);
                    let py = (((1.0 - vd) * d.h as f32) as usize).min(d.h - 1);
                    let idx = py * d.w + px;
                    if d.mask[idx] == 0 { continue; }
                    let tol = if self.depth_tol > 0.0 { self.depth_tol }
                              else { cam.scale / d.w as f32 * 1.5 };
                    if z > d.z[idx] + tol { continue; }
                    let ux0 = if flipu { 1.0 - u } else { u };
                    let ux = (ux0 * cell_w as f32).max(0.0).min(cell_w as f32 - 1.0) as usize;
                    let vy = if flipv { v } else { 1.0 - v };
                    let uy = (vy * cell_h as f32).max(0.0).min(cell_h as f32 - 1.0) as usize;
                    let sx = rect.x + ux;
                    let sy = rect.y + uy;
                    if let Some(m) = &sh.mask {
                        if !nomask && m[sy * sh.w + sx] == 0 { continue; }
                    }
                    let cw_ = cweights.get(i).copied().unwrap_or(1.0);
                    if cw_ <= 0.0 { continue; }
                    let face = -(t.n[0] * cam.fwd[0] + t.n[1] * cam.fwd[1] + t.n[2] * cam.fwd[2]);
                    let g = t.group as usize;
                    // Resolution matters: a 1024 hero tile at cos 0.90 should beat a 512 tile at
                    // 0.95 (Claude review 2026-12-21). Density = projected pixels per atlas texel.
                    let fmax = face.max(0.05);
                    let k = (cell_w as f32 / cam.scale).powi(2);
                    let dens = (t.weight * fmax * k).min(1.0);
                    score[g][i] += cw_ * fmax * dens;
                    seen[g][i] += 1;
                }
            }
            // visible weight x coverage: a view that sees only the unoccluded half of a
            // face pays the missing half twice and cannot beat a view that sees it whole.
            group_best = (0..ngroups).map(|g| {
                let tot = total[g].max(1) as f32;
                let mut bi: Option<usize> = None;
                let mut bw = 0.0f32;
                for i in 0..self.views.len() {
                    let w = score[g][i] * (seen[g][i] as f32 / tot);
                    if w > bw { bw = w; bi = Some(i); }
                }
                bi
            }).collect();
        }
        for (ti, t) in texels.iter().enumerate() {
            let in_region = self.region.map(|r| {
                t.p[0] >= r[0] && t.p[0] <= r[1] && t.p[1] >= r[2] && t.p[1] <= r[3]
                    && t.p[2] >= r[4] && t.p[2] <= r[5]
            }).unwrap_or(false);
            let preferred = if coherent && !in_region {
                group_best.get(t.group as usize).copied().flatten()
            } else { None };
            let mut preferred_color: Option<[f32; 3]> = None;
            let mut votes: Vec<[f32; 3]> = Vec::with_capacity(self.views.len());
            let mut weights: Vec<f32> = Vec::with_capacity(self.views.len());
            for (i, vr) in self.views.iter().enumerate() {
                if let Some(k) = only { if i != k { continue; } }
                let cam = &vr.cam;
                let sh = &self.sheets[vr.sheet];
                let rgb: &[u8] = if norm { &normed[vr.sheet] } else { &sh.rgb };
                let rect = sh.rects.get(vr.panel).copied().unwrap_or(Rect { x: 0, y: 0, w: sh.w, h: sh.h });
                let cell_w = rect.w;
                let cell_h = rect.h;
                n_att += 1;
                if let Some(g) = &gate {
                    if g[i][t.y as usize * a + t.x as usize] == 0 { r_unc += 1; continue; }
                }
                if !noback && !faces_camera(t.n, cam.fwd) {
                    r_back += 1; continue;
                }
                let (x, y, z) = cam.project(t.p);
                // depth frame (what the depth buffer was rendered in)
                let (ud, vd) = cam.uv(x, y);
                // generated frame (where the generator drew it)
                let mut u = ud; let mut v = vd;
                let r = &vr.reg;
                if !noreg && r[1] - r[0] > 1e-4 && r[3] - r[2] > 1e-4 {
                    u = (ud - r[0]) / (r[1] - r[0]) * (r[5] - r[4]) + r[4];
                    v = (vd - r[2]) / (r[3] - r[2]) * (r[7] - r[6]) + r[6];
                }
                if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { r_proj += 1; continue; }
                let d = &vr.depth;
                let px = ((ud * d.w as f32) as usize).min(d.w - 1);
                let py = (((1.0 - vd) * d.h as f32) as usize).min(d.h - 1);
                let idx = py * d.w + px;
                if d.mask[idx] == 0 { r_mask += 1; continue; }
                // Visibility tolerance. A fixed metric value is meaningless: at 512 px an
                // ortho frame of 106 mm makes one pixel 0.2 mm, so a 20 mm tolerance let a
                // surface nearly 2 cm behind the front-most one take its colour (85% of all
                // observed disagreements). Default is scale-aware: ~1.5 pixel widths.
                let tol = if self.depth_tol > 0.0 { self.depth_tol }
                          else { cam.scale / d.w as f32 * 1.5 };
                if z > d.z[idx] + tol { r_depth += 1; continue; }
                // deterministic per-view offset: disagreement becomes grime, not error
                let (jx, jy) = if self.jitter > 0.0 {
                    let a = (i as f32 * 12.9898 + 78.233).sin() * 43758.5453;
                    let b = (i as f32 * 39.3467 + 11.135).sin() * 24634.6345;
                    ((a.fract() - 0.5) * 2.0 * self.jitter, (b.fract() - 0.5) * 2.0 * self.jitter)
                } else { (0.0, 0.0) };
                let ux0 = if flipu { 1.0 - u } else { u };
                let ux = ((ux0 * cell_w as f32) + jx).max(0.0).min(cell_w as f32 - 1.0) as usize;
                let vy = if flipv { v } else { 1.0 - v };
                let uy = (((vy * cell_h as f32) + jy).max(0.0).min(cell_h as f32 - 1.0)) as usize;
                let sx = rect.x + ux;
                let sy = rect.y + uy;
                if let Some(m) = &sh.mask {
                    if !nomask && m[sy * sh.w + sx] == 0 { r_auto += 1; continue; }
                }
                let o = (sy * sh.w + sx) * 3;
                if dump.is_some() && ti % stride == 0 {
                    recs.push(format!("{},{},{:.5},{:.5},{:.5},{},{:.5},{:.5},{:.5},{:.5},{:.4},{},{},{},{}",
                        t.x, t.y, t.p[0], t.p[1], t.p[2], i,
                        u, v, ud, vd, z,
                        rgb[o], rgb[o+1], rgb[o+2], 1));
                }
                let c = [
                    rgb[o] as f32 / 255.0,
                    rgb[o + 1] as f32 / 255.0,
                    rgb[o + 2] as f32 / 255.0,
                ];
                // The chromatic key is legacy: when a mask is present it is the only
                // foreground predicate. Two independent accept tests disagree, and the
                // black key aliases legitimate dark surfaces.
                if sh.mask.is_none() {
                    let kd = ((c[0] - sh.key[0]).powi(2) + (c[1] - sh.key[1]).powi(2) + (c[2] - sh.key[2]).powi(2)).sqrt();
                    if kd < sh.key_tol { r_key += 1; continue; }
                }
                let cw_ = cweights.get(i).copied().unwrap_or(1.0);
                if cw_ <= 0.0 { r_zero += 1; continue; }
                // pixels this polygon occupies in this view scale with |cos| under
                // orthographic projection: that is the vote's information content
                let face = -(t.n[0]*cam.fwd[0] + t.n[1]*cam.fwd[1] + t.n[2]*cam.fwd[2]);
                let wt = cw_ * face.max(0.05);
                if Some(i) == preferred { preferred_color = Some(c); }
                votes.push(c); weights.push(wt); n_acc += 1;
            }
            let vote_mode = if coherent { Vote::WMedian } else { self.vote };
            let chosen = if let Some(c) = preferred_color { Some(c) } else { match if in_region { Vote::Best } else { vote_mode } {
                Vote::Median => median(votes.clone()),
                Vote::Min => {
                    if votes.is_empty() { None } else {
                        let mut lo = votes[0];
                        for v in &votes { lo[0] = lo[0].min(v[0]); lo[1] = lo[1].min(v[1]); lo[2] = lo[2].min(v[2]); }
                        Some(lo)
                    }
                }
                Vote::Best => votes.first().copied(),
                Vote::WMedian | Vote::Coherent => {
                    if votes.is_empty() { None } else {
                        let tot: f32 = weights.iter().sum();
                        let mut out = [0f32; 3];
                        for k in 0..3 {
                            let mut pairs: Vec<(f32, f32)> =
                                votes.iter().zip(weights.iter()).map(|(c, w)| (c[k], *w)).collect();
                            pairs.sort_by(|a, b| a.0.total_cmp(&b.0));
                            let mut acc = 0.0f32; let mut val = pairs[0].0;
                            for (v, w) in &pairs { acc += *w; if acc >= tot * 0.5 { val = *v; break; } }
                            out[k] = val;
                        }
                        Some(out)
                    }
                }
                Vote::HeadOn => {
                    let mut bi = 0usize; let mut bw = -1.0f32;
                    for (k, w) in weights.iter().enumerate() { if *w > bw { bw = *w; bi = k; } }
                    votes.get(bi).copied()
                }
                Vote::Weighted => {
                    if votes.is_empty() { None } else {
                        let tot: f32 = weights.iter().sum();
                        let mut acc = [0.0f32; 3];
                        for (c, w) in votes.iter().zip(weights.iter()) {
                            for k in 0..3 { acc[k] += c[k] * w / tot; }
                        }
                        Some(acc)
                    }
                }
            } };
            if let Some(m) = chosen {
                let i = t.y as usize * a + t.x as usize;
                atlas[i] = m; painted[i] = 1; direct[i] = 1; counts[i] = votes.len() as u32;
            }
        }
        // fill only through texels inside a UV island: crossing the island margin is
        // how one part's colour bleeds onto another's unseen surfaces
        let mut inside = vec![0u8; a * a];
        for t in texels { inside[t.y as usize * a + t.x as usize] = 1; }
        let raw = std::env::var("DUSTBAKE_NOFILL").ok().as_deref() == Some("1");
        // Bound propagation: unbounded dilation turns a large unobserved region into
        // triangles and starbursts where four colour fronts meet along diagonals.
        let max_passes: usize = std::env::var("DUSTBAKE_FILL_PASSES").ok()
            .and_then(|v| v.parse().ok()).unwrap_or(12);
        if !raw { self.fill(&mut atlas, &mut painted, &inside, max_passes); }
        let filled: Vec<u8> = atlas.iter().zip(direct.iter())
            .map(|(_, d)| if *d == 1 { 0 } else { 1 }).collect();
        // Anything still unpainted after convergence gets the median of the painted
        // texels, not the nearest neighbour: nearest can be a different material
        // (the pin's end faces were filled from the dark case and read as a black dot).
        let mut fallback = vec![0u8; a * a];
        if !raw {
            // Unknown means no camera was pointed at it, which in practice means occluded.
            // So: take the DARKEST painted pixel nearby, darken it further and add grain.
            // A global median produced plausible-but-wrong surfaces (a red blotch under the
            // rocker that no camera could see); an honest shadow reads as shadow.
            let rad = std::env::var("DUSTBAKE_FALLBACK_RADIUS").ok()
                .and_then(|v| v.parse().ok()).unwrap_or(8usize);
            let darken = std::env::var("DUSTBAKE_FALLBACK_DARKEN").ok()
                .and_then(|v| v.parse::<f32>().ok()).unwrap_or(0.55);
            let mut order: Vec<(usize, f32)> = Vec::new();
            for i in 0..a * a { if painted[i] == 1 {
                let l = atlas[i][0] + atlas[i][1] + atlas[i][2];
                order.push((i, l));
            }}
            order.sort_by(|x, y| x.1.total_cmp(&y.1));
            let global_dark = order.first().map(|(i, _)| atlas[*i]).unwrap_or([0.05, 0.05, 0.05]);
            for y in 0..a { for x in 0..a {
                let i = y * a + x;
                if painted[i] == 1 || inside[i] == 0 { continue; }
                let mut best: Option<(f32, [f32; 3])> = None;
                for dy in -(rad as i32)..=(rad as i32) {
                    for dx in -(rad as i32)..=(rad as i32) {
                        let nx = x as i32 + dx; let ny = y as i32 + dy;
                        if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                        let j = ny as usize * a + nx as usize;
                        if painted[j] == 0 { continue; }
                        let l = atlas[j][0] + atlas[j][1] + atlas[j][2];
                        if best.map_or(true, |(bl, _)| l < bl) { best = Some((l, atlas[j])); }
                    }
                }
                let base = best.map(|(_, c)| c).unwrap_or(global_dark);
                // deterministic grain so a large unknown region does not read as flat paint
                let hsh = ((x as u32).wrapping_mul(73856093) ^ (y as u32).wrapping_mul(19349663)) % 1000;
                let g = (hsh as f32 / 1000.0 - 0.5) * 0.10;
                for k in 0..3 { atlas[i][k] = (base[k] * darken + g).clamp(0.0, 1.0); }
                fallback[i] = 1;
            }}
        }
        if let Some(path) = dump {
            let mut out = String::from("tx,ty,px,py,pz,cam,u,v,ud,vd,z,sr,sg,sb,stage\n");
            for r in &recs { out.push_str(r); out.push_str(",accept\n"); }
            let _ = std::fs::write(path, out);
        }
        let sum = r_proj + r_mask + r_back + r_depth + r_key + r_auto + r_vis + r_unc + r_zero;
        eprintln!("attempts {} = accept {} + proj {} + mask {} + back {} + depth {} + key {} + automask {} + shadow {} + ungated {}  conserved {}",
                  n_att, n_acc, r_proj, r_mask, r_back, r_depth, r_key, r_auto, r_vis, r_unc, n_att == n_acc + sum);
        BakeReport { atlas, direct, counts, filled, fallback }
    }

    /// Dilate colour into texels no camera saw. Counted, never hidden.
    fn fill(&self, atlas: &mut [[f32; 3]], painted: &mut [u8], inside: &[u8], max_passes: usize) {
        let a = (atlas.len() as f64).sqrt() as usize;
        // Propagation is bounded (DUSTBAKE_FILL_PASSES, default 12): unbounded dilation
        // turns a large unobserved region into triangular fronts and starbursts where four
        // colours meet along diagonals. Whatever stays unpainted here becomes the explicit
        // global fallback, which is reported separately rather than disguised as data.
        for _ in 0..max_passes {
            let mut changed = false;
            let src = atlas.to_vec();
        let src_painted = painted.to_vec();
            for y in 0..a {
                for x in 0..a {
                    let i = y * a + x;
                    if inside[i] == 0 { continue; }
                    if painted[i] == 1 { continue; }
                    let mut acc = [0.0; 3];
                    let mut n = 0.0;
                    for dy in -1i32..=1 {
                        for dx in -1i32..=1 {
                            let (nx, ny) = (x as i32 + dx, y as i32 + dy);
                            if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                            let c = src[ny as usize * a + nx as usize];
                            if src_painted[ny as usize * a + nx as usize] == 1 { acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; n += 1.0; }
                        }
                    }
                    if n > 0.0 { atlas[i] = [acc[0] / n, acc[1] / n, acc[2] / n]; painted[i] = 1; changed = true; }
                }
            }
            if !changed { break; }
        }
    }
}

/// Background mask derived from the sheet itself: the dominant border colour of
/// each panel is flood-filled inward from that panel's edges, then the foreground
/// is eroded. 1 = usable sample. This is deliberately a *connected* test: a green
/// ship on a green field keeps its own paint, because paint is not reachable from
/// the border without crossing a non-green edge.
pub fn auto_mask(sheet: &[u8], w: usize, h: usize, rects: &[Rect], tol: f32, erode: usize) -> Vec<u8> {
    use std::collections::HashMap;
    let mut bg = vec![0u8; w * h];
    let mut seen = vec![0u8; w * h];
    for rect in rects {
        {
            let (x0, y0) = (rect.x, rect.y);
            let (cw, ch) = (rect.w.min(w.saturating_sub(x0)), rect.h.min(h.saturating_sub(y0)));
            if cw == 0 || ch == 0 { continue; }
            let mut bins: HashMap<(u8, u8, u8), usize> = HashMap::new();
            let mut border: Vec<(usize, usize)> = Vec::new();
            for d in 0..3 {
                for x in 0..cw { border.push((x0 + x, y0 + d)); border.push((x0 + x, y0 + ch - 1 - d)); }
                for y in 0..ch { border.push((x0 + d, y0 + y)); border.push((x0 + cw - 1 - d, y0 + y)); }
            }
            for &(x, y) in &border {
                let o = (y * w + x) * 3;
                *bins.entry((sheet[o] / 32, sheet[o + 1] / 32, sheet[o + 2] / 32)).or_insert(0) += 1;
            }
            let best = match bins.iter().max_by_key(|(_, v)| **v) { Some((k, _)) => *k, None => continue };
            let (mut sum, mut n) = ([0f64; 3], 0f64);
            for &(x, y) in &border {
                let o = (y * w + x) * 3;
                if (sheet[o] / 32, sheet[o + 1] / 32, sheet[o + 2] / 32) == best {
                    for i in 0..3 { sum[i] += sheet[o + i] as f64 / 255.0; }
                    n += 1.0;
                }
            }
            if n == 0.0 { continue; }
            let key = [(sum[0] / n) as f32, (sum[1] / n) as f32, (sum[2] / n) as f32];
            let mut stack: Vec<(usize, usize)> = Vec::new();
            for x in x0..x0 + cw { stack.push((x, y0)); stack.push((x, y0 + ch - 1)); }
            for y in y0..y0 + ch { stack.push((x0, y)); stack.push((x0 + cw - 1, y)); }
            // Mark on push, not on pop: the naive version pushed every neighbour and
            // re-tested the same rejected pixels thousands of times.
            seen.fill(0);
            for &(x, y) in stack.iter() { if x < w && y < h { seen[y * w + x] = 1; } }
            while let Some((x, y)) = stack.pop() {
                if x < x0 || y < y0 || x >= x0 + cw || y >= y0 + ch { continue; }
                let i = y * w + x;
                if bg[i] == 1 { continue; }
                let o = i * 3;
                let d = ((sheet[o] as f32 / 255.0 - key[0]).powi(2)
                       + (sheet[o + 1] as f32 / 255.0 - key[1]).powi(2)
                       + (sheet[o + 2] as f32 / 255.0 - key[2]).powi(2)).sqrt();
                if d > tol { continue; }
                bg[i] = 1;
                let mut push = |x: usize, y: usize, st: &mut Vec<(usize, usize)>| {
                    let j = y * w + x;
                    if seen[j] == 0 { seen[j] = 1; st.push((x, y)); }
                };
                if x > 0 { push(x - 1, y, &mut stack); }
                if x + 1 < w { push(x + 1, y, &mut stack); }
                if y > 0 { push(x, y - 1, &mut stack); }
                if y + 1 < h { push(x, y + 1, &mut stack); }
            }
        }
    }
    let mut fg: Vec<u8> = bg.iter().map(|b| if *b == 1 { 0 } else { 1 }).collect();
    for _ in 0..erode {
        let src = fg.clone();
        for y in 0..h { for x in 0..w {
            if src[y * w + x] == 1 {
                let mut ok = true;
                for dy in -1i32..=1 { for dx in -1i32..=1 {
                    let (nx, ny) = (x as i32 + dx, y as i32 + dy);
                    if nx < 0 || ny < 0 || nx >= w as i32 || ny >= h as i32
                        || src[ny as usize * w + nx as usize] == 0 { ok = false; }
                }}
                fg[y * w + x] = if ok { 1 } else { 0 };
            }
        }}
    }
    fg
}

/// Registration for one panel: depth-frame bbox -> generated panel bbox, both
/// normalised inside the panel. Labels are excluded from the generated bbox by
/// skipping the top eighth of the cell (the label strip).
pub fn registration(d: &Depth, sheet: &[u8], sh_w: usize, sh_h: usize,
                    rect: Rect, mask: &[u8], label_frac: f32) -> [f32; 8] {
    let cell_w = rect.w.min(sh_w.saturating_sub(rect.x));
    let cell_h = rect.h.min(sh_h.saturating_sub(rect.y));
    let (mut dx0, mut dx1, mut dy0, mut dy1) = (1f32, 0f32, 1f32, 0f32);
    for py in 0..d.h { for px in 0..d.w {
        if d.mask[py * d.w + px] == 1 {
            let u = px as f32 / d.w as f32; let v = 1.0 - py as f32 / d.h as f32;
            dx0 = dx0.min(u); dx1 = dx1.max(u); dy0 = dy0.min(v); dy1 = dy1.max(v);
        }
    }}
    let (mut gx0, mut gx1, mut gy0, mut gy1) = (1f32, 0f32, 1f32, 0f32);
    let y_start = (cell_h as f32 * label_frac.clamp(0.0, 0.5)) as usize;
    for y in y_start..cell_h { for x in 0..cell_w {
        let sx = rect.x + x;
        let sy = rect.y + y;
        if mask[sy * sh_w + sx] == 1 {
            let u = x as f32 / cell_w as f32; let v = 1.0 - y as f32 / cell_h as f32;
            gx0 = gx0.min(u); gx1 = gx1.max(u); gy0 = gy0.min(v); gy1 = gy1.max(v);
        }
    }}
    let _ = sheet;
    [dx0, dx1, dy0, dy1, gx0, gx1, gy0, gy1]
}

/// Panel exposure normalisation, matching the Blender oracle exactly:
/// select pixels by chromatic distance from `key`, take the mean over all three
/// channels, average the panel means unweighted, scale each panel to the target,
/// clip. The mask is computed before scaling and never recomputed.
pub fn normalise_panels(sheet: &[u8], w: usize, h: usize, rects: &[Rect],
                        key: [f32; 3], tol: f32) -> Vec<u8> {
    let mut out = sheet.to_vec();
    let mut means = vec![0f64; rects.len()];
    for (pi, rect) in rects.iter().enumerate() {
        {
            let cw = rect.w.min(w.saturating_sub(rect.x));
            let ch = rect.h.min(h.saturating_sub(rect.y));
            let (mut sum, mut n) = (0f64, 0f64);
            for y in rect.y..rect.y + ch {
                for x in rect.x..rect.x + cw {
                    let o = (y * w + x) * 3;
                    let p = [sheet[o] as f32 / 255.0, sheet[o + 1] as f32 / 255.0, sheet[o + 2] as f32 / 255.0];
                    let d = ((p[0] - key[0]).powi(2) + (p[1] - key[1]).powi(2) + (p[2] - key[2]).powi(2)).sqrt();
                    if d > tol { sum += (p[0] + p[1] + p[2]) as f64 / 3.0; n += 1.0; }
                }
            }
            means[pi] = if n > 0.0 { sum / n } else { 0.0 };
        }
    }
    let valid: Vec<f64> = means.iter().copied().filter(|m| *m > 0.0).collect();
    if valid.is_empty() { return out; }
    let target = valid.iter().sum::<f64>() / valid.len() as f64;
    eprintln!("norm: panel means {:?}", means.iter().map(|m| (m * 1000.0).round() / 1000.0).collect::<Vec<f64>>());
    eprintln!("norm: target {:.4} gains {:?}", target, means.iter().map(|m| if *m > 0.0 { ((target / m) * 1000.0).round() / 1000.0 } else { 0.0 }).collect::<Vec<f64>>());
    for (pi, rect) in rects.iter().enumerate() {
        {
            let cw = rect.w.min(w.saturating_sub(rect.x));
            let ch = rect.h.min(h.saturating_sub(rect.y));
            let m = means[pi];
            if m <= 0.0 { continue; }
            let gain = (target / m) as f32;
            for y in rect.y..rect.y + ch {
                for x in rect.x..rect.x + cw {
                    let o = (y * w + x) * 3;
                    for k in 0..3 {
                        out[o + k] = ((sheet[o + k] as f32 / 255.0 * gain).clamp(0.0, 1.0) * 255.0).round() as u8;
                    }
                }
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::geom::Mesh;

    #[test]
    fn auto_mask_reads_panel_rects_for_variable_tiles() {
        // 1536x1024: a 1024 hero on the left + two 512 panels stacked on the right.
        // A uniform grid would slice the hero at 384 px and leak background/foreground.
        let (w, h) = (1536usize, 1024usize);
        let mut sheet = vec![0u8; w * h * 3];
        for px in sheet.chunks_mut(3) { px[0] = 7; px[1] = 9; px[2] = 12; }
        let rects = vec![
            Rect { x: 0, y: 0, w: 1024, h: 1024 },
            Rect { x: 1024, y: 0, w: 512, h: 512 },
            Rect { x: 1024, y: 512, w: 512, h: 512 },
        ];
        for y in 100..900 { for x in 100..900 {
            let o = (y * w + x) * 3; sheet[o] = 120; sheet[o + 1] = 120; sheet[o + 2] = 120;
        }}
        for y in 562..812 { for x in 1074..1324 {
            let o = (y * w + x) * 3; sheet[o] = 120; sheet[o + 1] = 120; sheet[o + 2] = 120;
        }}
        let mask = auto_mask(&sheet, w, h, &rects, 0.12, 0);
        let inside = |x: usize, y: usize| mask[y * w + x] == 1;
        assert!(inside(500, 500), "hero object must be foreground");
        assert!(!inside(1000, 500), "hero background must stay background");
        assert!(inside(1150, 700), "right-bottom object must be foreground");
        assert!(!inside(1150, 100), "right-top background must stay background");
        assert!(!inside(1013, 50), "no leak across the hero rect edge");
    }

    #[test]
    fn edge_on_faces_are_not_accepted_by_a_camera() {
        // armrest inner face normal +x; camera 10 (AZ 90 EL +7) is edge-on (cos 0)
        let n = [1.0f32, 0.0, 0.0];
        assert!(!faces_camera(n, [-0.0, -0.124034, -0.992278]), "exact zero must be rejected");
        assert!(faces_camera(n, [-0.087156, -0.996195, 0.0]), "grazing top-down cos .087 still valid");
        assert!(faces_camera(n, [-1.0, 0.0, 0.0]));
        assert!(!faces_camera(n, [1.0, 0.0, 0.0]), "back-facing");
    }

    #[test]
    fn coplanar_triangles_share_a_group_and_bent_ones_do_not() {
        let m = Mesh {
            name: "quad".into(),
            positions: vec![[0., 0., 0.], [1., 0., 0.], [1., 1., 0.], [0., 1., 0.], [0., 0., 1.]],
            uvs: vec![[0., 0.]; 5],
            normals: vec![[0., 0., 1.]; 5],
            indices: vec![[0, 1, 2], [0, 2, 3], [0, 1, 4]],
        };
        let g = coplanar_groups(std::slice::from_ref(&m));
        assert_eq!(g.len(), 3);
        assert_eq!(g[0], g[1], "two halves of the planar quad must be one face group");
        assert_ne!(g[0], g[2], "the bent triangle must not join the planar group");
    }
}
