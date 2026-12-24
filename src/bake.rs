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
pub enum Vote { Median, Min, Best, Weighted, HeadOn, WMedian, Coherent, Blend }

/// A texel filled more than this many 512-UV pixels away from any observation on
/// its own face is a smear (propagation leaving a visible streak), scaled by atlas size.
pub const SMEAR_PX_512: f32 = 4.0;

#[derive(Clone, Debug, Default)]
pub struct SmearReport {
    pub total: usize,
    pub direct: usize,
    pub propagated: usize,
    pub fallback: usize,
    pub far_thresh: u16,
    pub far: usize,
    pub max_dist: u16,
    /// top offending groups: (group id, fraction of the group far, max fill distance)
    pub worst: Vec<(u32, f32, u16)>,
}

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
    /// per-texel fill distance (0 = observed, u16::MAX = fallback/unreached)
    pub fill_dist: Vec<u16>,
    pub smear: SmearReport,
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

/// BFS distance (4-neighbour, inside one coplanar face group) from the nearest
/// observed texel. `u16::MAX` = no observation in the group (fallback). This is the
/// quantity the smear report uses: propagation fill gets one texel per step.
pub(crate) fn fill_distances(a: usize, direct: &[u8], inside: &[u8], group_of: &[u32]) -> Vec<u16> {
    use std::collections::VecDeque;
    let mut dist = vec![u16::MAX; a * a];
    let mut q: VecDeque<usize> = VecDeque::new();
    for i in 0..a * a {
        if inside[i] == 1 && direct[i] == 1 { dist[i] = 0; q.push_back(i); }
    }
    while let Some(i) = q.pop_front() {
        let d = dist[i];
        if d >= u16::MAX - 1 { continue; }
        let x = i % a; let y = i / a; let g = group_of[i];
        for (dx, dy) in [(-1i32, 0i32), (1, 0), (0, -1), (0, 1)] {
            let nx = x as i32 + dx; let ny = y as i32 + dy;
            if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
            let j = ny as usize * a + nx as usize;
            if inside[j] == 1 && group_of[j] == g && dist[j] == u16::MAX {
                dist[j] = d + 1; q.push_back(j);
            }
        }
    }
    dist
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
        let coherent = matches!(self.vote, Vote::Coherent | Vote::Blend);
        let is_blend = self.vote == Vote::Blend;
        let mut group_best: Vec<Option<usize>> = Vec::new();
        let mut group_occluded: Vec<Vec<bool>> = Vec::new();
        let mut group_has_unoccluded: Vec<bool> = Vec::new();
        if coherent {
            let mut ngroups = 0usize;
            for t in texels { ngroups = ngroups.max(t.group as usize + 1); }
            let mut score = vec![vec![0f32; self.views.len()]; ngroups];
            let mut seen = vec![vec![0u32; self.views.len()]; ngroups];
            let mut total = vec![0u32; ngroups];
            // Face occlusion check (Evans review 2026-12-22, Shadows): a camera that
            // sees only part of a coplanar plane is casting that view's falloff/shadows
            // onto the hidden remainder; ALL of its input on that face is discarded.
            // Only cameras that see every interior texel of the group may own it.
            // Screen/UV-boundary texels are excluded from the test: the texel table
            // keeps half-texel edge texels outside the triangle and they are not
            // evidence of an occluder.
            let mut grp_grid = vec![u32::MAX; a * a];
            for t in texels { grp_grid[t.y as usize * a + t.x as usize] = t.group; }
            let interior: Vec<bool> = texels.iter().map(|t| {
                let x = t.x as usize; let y = t.y as usize;
                if x == 0 || y == 0 || x + 1 >= a || y + 1 >= a { return false; }
                let g = t.group;
                grp_grid[y * a + (x - 1)] == g && grp_grid[y * a + (x + 1)] == g
                    && grp_grid[(y - 1) * a + x] == g && grp_grid[(y + 1) * a + x] == g
            }).collect();
            let mut interior_tot = vec![0u32; ngroups];
            let mut geom_seen = vec![vec![0u32; self.views.len()]; ngroups];
            for (ti, t) in texels.iter().enumerate() {
                let g = t.group as usize;
                total[g] += 1;
                if interior[ti] { interior_tot[g] += 1; }
                for (i, vr) in self.views.iter().enumerate() {
                    if let Some(k) = only { if i != k { continue; } }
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
                    // geometric visibility (before the sheet mask/gate): the face is
                    // unobscured from this camera
                    if interior[ti] { geom_seen[g][i] += 1; }
                    if let Some(gt) = &gate {
                        if gt[i][t.y as usize * a + t.x as usize] == 0 { continue; }
                    }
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
                    // Resolution matters: a 1024 hero tile at cos 0.90 should beat a 512 tile at
                    // 0.95 (Claude review 2026-12-21). Density = projected pixels per atlas texel.
                    let fmax = face.max(0.05);
                    let k = (cell_w as f32 / cam.scale).powi(2);
                    let dens = (t.weight * fmax * k).min(1.0);
                    score[g][i] += cw_ * fmax * dens;
                    seen[g][i] += 1;
                }
            }
            group_occluded = vec![vec![false; self.views.len()]; ngroups];
            group_has_unoccluded = vec![false; ngroups];
            // A small miss allowance (1% of interior texels) keeps bolts and raised
            // attachments on a face from disqualifying every camera; the monolith
            // shadows that motivated the rule hid 20-80% of a face.
            for g in 0..ngroups {
                let itot = interior_tot[g];
                let allowed = itot / 100;
                for i in 0..self.views.len() {
                    let occ = itot > 0 && geom_seen[g][i] + (allowed as u32) < itot;
                    group_occluded[g][i] = occ;
                    if !occ { group_has_unoccluded[g] = true; }
                }
            }
            // A whole-face camera only counts if its MOSS panel actually supplied the
            // face (>= half its interior texels accepted). On job 3cd45ca5d6b9 the
            // generator left the top-down panel black (116/23051 texels accepted);
            // trusting it suppressed every camera that really saw the face and filled
            // 98% of it by propagation.
            for g in 0..ngroups {
                if total[g] == 0 { continue; }
                if group_has_unoccluded[g] {
                    let itot = interior_tot[g] as u32;
                    let mut usable = false;
                    for i in 0..self.views.len() {
                        if group_occluded[g][i] { continue; }
                        if (seen[g][i] as u32) * 2 >= itot { usable = true; }
                        else { group_occluded[g][i] = true; }
                    }
                    group_has_unoccluded[g] = usable;
                }
                // No usable whole-face camera in this plan: keep the old best-camera
                // owner (attached bolts/arm leave the shade ceiling and plate no
                // whole-face view anywhere; discarding darkened 52 faces / 135k texels).
                if !group_has_unoccluded[g] {
                    for i in 0..self.views.len() { group_occluded[g][i] = false; }
                }
            }
            let no_full = (0..ngroups).filter(|&g| !group_has_unoccluded[g] && total[g] > 0).count();
            if no_full > 0 {
                eprintln!("occlusion: {} group(s) have no whole-face camera in this plan; keeping the best partial owner", no_full);
            }
            // Pick ONE camera per coplanar face group, only among cameras that see
            // the whole face, by accepted view weight (coverage x facing).
            group_best = (0..ngroups).map(|g| {
                let tot = total[g].max(1) as f32;
                let mut bi: Option<usize> = None;
                let mut bw = 0.0f32;
                for i in 0..self.views.len() {
                    if group_occluded[g][i] { continue; }
                    let w = score[g][i] * (seen[g][i] as f32 / tot);
                    if w > bw { bw = w; bi = Some(i); }
                }
                bi
            }).collect();
        }
        // For Blend: distance (in texels) from each texel to its coplanar group's boundary.
        // Interior texels lean to the one-camera (coherent) colour; edge texels lean to the
        // cosine-weighted average where views disagree.
        let mut inside = vec![0u8; a * a];
        let mut group_of = vec![u32::MAX; a * a];
        for t in texels {
            let i = t.y as usize * a + t.x as usize;
            inside[i] = 1;
            group_of[i] = t.group;
        }
        // Blend width in 512-texel UV units, scaled with the bake resolution so a
        // 2048 master downsampled to 512 keeps the same edge blend width (th-bn4).
        let blend_r: f32 = std::env::var("DUSTBAKE_BLEND_R").ok().and_then(|v| v.parse().ok()).unwrap_or(6.0 * a as f32 / 512.0);
        let mut edge_dist = vec![0u16; a * a];
        if is_blend {
            use std::collections::VecDeque;
            let mut d = vec![u16::MAX; a * a];
            let mut q: VecDeque<usize> = VecDeque::new();
            for t in texels {
                let x = t.x as usize; let y = t.y as usize;
                let i = y * a + x;
                let g = t.group;
                let mut boundary = false;
                for (dx, dy) in [(-1i32, 0i32), (1, 0), (0, -1), (0, 1)] {
                    let nx = x as i32 + dx; let ny = y as i32 + dy;
                    if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { boundary = true; break; }
                    let j = ny as usize * a + nx as usize;
                    if inside[j] == 0 || group_of[j] != g { boundary = true; break; }
                }
                if boundary { d[i] = 0; q.push_back(i); }
            }
            // The BFS must reach past the blend width so the far interior is known
            // to be interior. Texels the BFS never visits (farther than edge_cap
            // from any boundary) are deep interior, not edges (th-jdw).
            let edge_cap = ((32.0 * a as f32 / 512.0) as u16).max(blend_r.ceil() as u16).max(1);
            while let Some(i) = q.pop_front() {
                let di = d[i];
                if di >= edge_cap { continue; }
                let x = i % a; let y = i / a; let g = group_of[i];
                for (dx, dy) in [(-1i32, 0i32), (1, 0), (0, -1), (0, 1)] {
                    let nx = x as i32 + dx; let ny = y as i32 + dy;
                    if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                    let j = ny as usize * a + nx as usize;
                    if inside[j] == 0 || group_of[j] != g { continue; }
                    if d[j] > di + 1 { d[j] = di + 1; q.push_back(j); }
                }
            }
            // Unreached texels are farther than edge_cap (> r) from the boundary:
            // they must keep the coherent owner (h = 1), not default to the average
            // (edge_dist 0 = h 0 drew a centered block of averaged colour inside every
            // large coplanar face: Evans review "Weird square" on 163b7aaf1424).
            for i in 0..a * a { edge_dist[i] = if d[i] == u16::MAX { edge_cap } else { d[i] }; }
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
                // Face occlusion check: a camera that sees only part of this face is
                // discarded on the whole face when a whole-face camera exists.
                if coherent && !in_region {
                    if let Some(occ) = group_occluded.get(t.group as usize) {
                        if occ.get(i).copied().unwrap_or(false) { continue; }
                    }
                }
                // Coherent mode commits a face group to ONE camera. Texels that the
                // committed camera cannot see (sheet mask) are left to same-face
                // propagation instead of letting another camera with a different
                // exposure/shadow drop a patch inside the face.
                if let Some(pc) = preferred { if i != pc && !is_blend { continue; } }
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
                // Resolution matters in the vote too: an 80x96 backup panel must not
                // average its hallucinated colour into a face a 752x1392 hero covers
                // (the brown oval on job 3cd45ca5d6b9's mounting plate). Same density
                // term the coherent owner score uses.
                let kden = (cell_w as f32 / cam.scale).powi(2);
                let dens = (t.weight * face.max(0.05) * kden).min(1.0);
                let wt = cw_ * face.max(0.05) * dens;
                if Some(i) == preferred { preferred_color = Some(c); }
                votes.push(c); weights.push(wt); n_acc += 1;
            }
            let vote_mode = if coherent { Vote::WMedian } else { self.vote };
            let chosen = if is_blend && !in_region {
                let avg = if votes.is_empty() { None } else {
                    let tot: f32 = weights.iter().sum();
                    let mut acc = [0.0f32; 3];
                    for (c, w) in votes.iter().zip(weights.iter()) {
                        for k in 0..3 { acc[k] += c[k] * w / tot; }
                    }
                    Some(acc)
                };
                let i = t.y as usize * a + t.x as usize;
                let h = ((edge_dist[i] as f32) / blend_r).clamp(0.0, 1.0);
                let h = h * h * (3.0 - 2.0 * h);
                match (preferred_color, avg) {
                    (Some(c), Some(av)) => Some([av[0] + (c[0]-av[0])*h, av[1] + (c[1]-av[1])*h, av[2] + (c[2]-av[2])*h]),
                    // Texels the committed owner cannot see take the density-weighted
                    // vote of the cameras that do see them (an 80x96 backup now weighs
                    // ~1% of a hero, so it cannot tint the plate); only texels no camera
                    // sees fall through to same-face fill.
                    (None, Some(av)) => Some(av),
                    (Some(c), None) => Some(c),
                    (None, None) => None,
                }
            } else if is_blend {
                if let Some(c) = preferred_color { Some(c) } else { match if in_region { Vote::Best } else { Vote::Weighted } {
                    Vote::Weighted => { if votes.is_empty() { None } else { let tot: f32 = weights.iter().sum(); let mut acc=[0.0f32;3]; for (c,w) in votes.iter().zip(weights.iter()) { for k in 0..3 { acc[k]+=c[k]*w/tot; } } Some(acc) } }
                    _ => None,
                } }
            } else if let Some(c) = preferred_color { Some(c) } else { match if in_region { Vote::Best } else { vote_mode } {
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
                Vote::Blend => None,
            } };
            if let Some(m) = chosen {
                let i = t.y as usize * a + t.x as usize;
                atlas[i] = m; painted[i] = 1; direct[i] = 1; counts[i] = votes.len() as u32;
            }
        }
        // fill only through texels inside the same coplanar face group: crossing the
        // island margin (or a UV boundary shared by two UV-touching parts) is how one
        // surface's colour bleeds onto another's unseen surfaces
        let raw = std::env::var("DUSTBAKE_NOFILL").ok().as_deref() == Some("1");
        // Propagate to convergence within a group (frontier wavefront, O(texels)): a
        // fixed 12 px cap left large occluded faces (inner armrests, seat underside,
        // pedestal column) to the noisy fallback, which read as splotches.
        // DUSTBAKE_FILL_PASSES still bounds it for experiments.
        let max_passes: usize = std::env::var("DUSTBAKE_FILL_PASSES").ok()
            .and_then(|v| v.parse().ok()).unwrap_or(a);
        if !raw { self.fill(&mut atlas, &mut painted, &inside, &group_of, max_passes); }
        let filled: Vec<u8> = atlas.iter().zip(direct.iter())
            .map(|(_, d)| if *d == 1 { 0 } else { 1 }).collect();
        // Anything still unpainted after convergence gets the median of the painted
        // texels, not the nearest neighbour: nearest can be a different material
        // (the pin's end faces were filled from the dark case and read as a black dot).
        let mut fallback = vec![0u8; a * a];
        if !raw {
            // Unknown means no camera was pointed at it, which in practice means occluded.
            // So: take the DARKEST painted pixel nearby and darken it further. A global
            // median produced plausible-but-wrong surfaces (a red blotch under the rocker
            // that no camera could see); an honest shadow reads as shadow. No per-pixel
            // grain: the hash noise was a visible salt-and-pepper splotch on any large
            // unknown island.
            let rad = std::env::var("DUSTBAKE_FALLBACK_RADIUS").ok()
                .and_then(|v| v.parse().ok()).unwrap_or((8.0 * a as f32 / 512.0).round() as usize);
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
                let g = group_of[i];
                let mut best: Option<(f32, [f32; 3])> = None;
                for dy in -(rad as i32)..=(rad as i32) {
                    for dx in -(rad as i32)..=(rad as i32) {
                        let nx = x as i32 + dx; let ny = y as i32 + dy;
                        if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                        let j = ny as usize * a + nx as usize;
                        if painted[j] == 0 || group_of[j] != g { continue; }
                        let l = atlas[j][0] + atlas[j][1] + atlas[j][2];
                        if best.map_or(true, |(bl, _)| l < bl) { best = Some((l, atlas[j])); }
                    }
                }
                let base = best.map(|(_, c)| c).unwrap_or(global_dark);
                for k in 0..3 { atlas[i][k] = (base[k] * darken).clamp(0.0, 1.0); }
                fallback[i] = 1;
            }}
        }
        if let Some(path) = dump {
            let mut out = String::from("tx,ty,px,py,pz,cam,u,v,ud,vd,z,sr,sg,sb,stage\n");
            for r in &recs { out.push_str(r); out.push_str(",accept\n"); }
            let _ = std::fs::write(path, out);
        }
        // Smear detection (Evans review 2026-12-24, job 3cd45ca5d6b9 "look into whether
        // we can detect when we are smearing like that"): fill propagates one texel per
        // wavefront step inside a coplanar face; the BFS distance from the nearest
        // observed texel measures how far. Long fills are the streaks seen on the lamp.
        let fill_dist = fill_distances(a, &direct, &inside, &group_of);
        let far_thresh = ((SMEAR_PX_512 * a as f32 / 512.0).round() as u16).max(1);
        let ng = texels.iter().map(|t| t.group as usize + 1).max().unwrap_or(0);
        let mut gtot = vec![0u32; ng];
        let mut gfar = vec![0u32; ng];
        let mut gmax = vec![0u16; ng];
        let (mut n_direct, mut n_prop, mut n_fb, mut n_far) = (0usize, 0usize, 0usize, 0usize);
        let mut max_dist = 0u16;
        for t in texels {
            let i = t.y as usize * a + t.x as usize;
            let g = t.group as usize;
            gtot[g] += 1;
            if direct[i] == 1 { n_direct += 1; continue; }
            let d = fill_dist[i];
            if d == u16::MAX { n_fb += 1; continue; }
            n_prop += 1;
            if d > max_dist { max_dist = d; }
            if d > gmax[g] { gmax[g] = d; }
            if d > far_thresh {
                n_far += 1;
                gfar[g] += 1;
            }
        }
        let mut worst: Vec<(u32, f32, u16)> = (0..ng)
            .filter(|&g| gfar[g] > 0)
            .map(|g| (g as u32, gfar[g] as f32 / gtot[g].max(1) as f32, gmax[g]))
            .collect();
        worst.sort_by(|a, b| gfar[b.0 as usize].cmp(&gfar[a.0 as usize]).then(b.1.total_cmp(&a.1)));
        worst.truncate(3);
        let smear = SmearReport {
            total: texels.len(), direct: n_direct, propagated: n_prop, fallback: n_fb,
            far_thresh, far: n_far, max_dist, worst,
        };
        let sum = r_proj + r_mask + r_back + r_depth + r_key + r_auto + r_vis + r_unc + r_zero;
        eprintln!("attempts {} = accept {} + proj {} + mask {} + back {} + depth {} + key {} + automask {} + shadow {} + ungated {}  conserved {}",
                  n_att, n_acc, r_proj, r_mask, r_back, r_depth, r_key, r_auto, r_vis, r_unc, n_att == n_acc + sum);
        BakeReport { atlas, direct, counts, filled, fallback, fill_dist, smear }
    }

    /// Dilate colour into texels no camera saw. Counted, never hidden.
    fn fill(&self, atlas: &mut [[f32; 3]], painted: &mut [u8], inside: &[u8],
            group_of: &[u32], max_passes: usize) {
        let a = (atlas.len() as f64).sqrt() as usize;
        // Wavefront propagation: one pixel per pass, averaging painted 8-neighbours of
        // the SAME coplanar face group. Each texel is painted once, so running to
        // convergence costs O(inside texels), not passes * atlas.
        let mut in_front = vec![0u8; a * a];
        let mut frontier: Vec<usize> = Vec::new();
        for y in 0..a { for x in 0..a {
            let i = y * a + x;
            if inside[i] == 0 || painted[i] == 1 { continue; }
            let g = group_of[i];
            let mut adj = false;
            for dy in -1i32..=1 { for dx in -1i32..=1 {
                if dx == 0 && dy == 0 { continue; }
                let (nx, ny) = (x as i32 + dx, y as i32 + dy);
                if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                let j = ny as usize * a + nx as usize;
                if painted[j] == 1 && group_of[j] == g { adj = true; }
            }}
            if adj { in_front[i] = 1; frontier.push(i); }
        }}
        let mut passes = 0usize;
        while !frontier.is_empty() && passes < max_passes {
            let src = atlas.to_vec();
            let mut fresh: Vec<(usize, [f32; 3])> = Vec::with_capacity(frontier.len());
            for &i in &frontier {
                let (y, x) = (i / a, i % a);
                let g = group_of[i];
                let mut acc = [0.0f32; 3];
                let mut n = 0.0f32;
                for dy in -1i32..=1 { for dx in -1i32..=1 {
                    if dx == 0 && dy == 0 { continue; }
                    let (nx, ny) = (x as i32 + dx, y as i32 + dy);
                    if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                    let j = ny as usize * a + nx as usize;
                    if painted[j] == 1 && group_of[j] == g {
                        let c = src[j];
                        acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; n += 1.0;
                    }
                }}
                if n > 0.0 { fresh.push((i, [acc[0] / n, acc[1] / n, acc[2] / n])); }
            }
            if fresh.is_empty() { break; }
            let mut next: Vec<usize> = Vec::new();
            for (i, c) in fresh {
                atlas[i] = c;
                painted[i] = 1;
                in_front[i] = 0;
                let (y, x) = (i / a, i % a);
                let g = group_of[i];
                for dy in -1i32..=1 { for dx in -1i32..=1 {
                    if dx == 0 && dy == 0 { continue; }
                    let (nx, ny) = (x as i32 + dx, y as i32 + dy);
                    if nx < 0 || ny < 0 || nx >= a as i32 || ny >= a as i32 { continue; }
                    let j = ny as usize * a + nx as usize;
                    if inside[j] == 1 && painted[j] == 0 && group_of[j] == g && in_front[j] == 0 {
                        in_front[j] = 1;
                        next.push(j);
                    }
                }}
            }
            frontier = next;
            passes += 1;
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

    fn quad_mesh() -> Mesh {
        Mesh {
            name: "quad".into(),
            low_priority: false,
            positions: vec![[0., 0., 0.], [1., 0., 0.], [1., 1., 0.], [0., 1., 0.]],
            uvs: vec![[0., 0.], [1., 0.], [1., 1.], [0., 1.]],
            normals: vec![[0., 0., 1.]; 4],
            indices: vec![[0, 1, 2], [0, 2, 3]],
        }
    }

    fn top_camera(aspect: f32) -> crate::views::Camera {
        crate::views::Camera {
            pos: [0.5, 0.5, 3.0], right: [1., 0., 0.], up: [0., 1., 0.],
            fwd: [0., 0., -1.], scale: 1.0, aspect,
        }
    }

    fn flat_depth(sz: usize, mask_fn: impl Fn(usize, usize) -> u8) -> crate::views::Depth {
        let mut mask = vec![0u8; sz * sz];
        for y in 0..sz { for x in 0..sz { mask[y * sz + x] = mask_fn(x, y); } }
        crate::views::Depth { w: sz, h: sz, z: vec![3.0; sz * sz], mask }
    }

    fn two_panel_sheet(sz: usize, a: [u8; 3], b: [u8; 3]) -> Sheet {
        let (w, h) = (sz * 2, sz);
        let mut rgb = vec![0u8; w * h * 3];
        for y in 0..h { for x in 0..w {
            let o = (y * w + x) * 3;
            let c = if x < sz { a } else { b };
            rgb[o] = c[0]; rgb[o + 1] = c[1]; rgb[o + 2] = c[2];
        }}
        Sheet { rgb, w, h,
            rects: vec![Rect { x: 0, y: 0, w: sz, h: sz }, Rect { x: sz, y: 0, w: sz, h: sz }],
            mask: None, key: [0.0, 0.0, 0.0], key_tol: 0.0 }
    }

    #[test]
    fn coherent_group_never_takes_a_second_cameras_colour_on_its_face() {
        // Camera A sees the left half of the quad (red); camera B sees the right half
        // (green). Coherent bake commits the face group to one camera: the uncovered
        // half must be propagated from A, not patched with B's green (the stand/base
        // splotches: cam 6/0/13/15 each owned a block of the base top).
        let m = quad_mesh();
        let tx = texels(std::slice::from_ref(&m), 16);
        let sz = 16;
        let mut mask_a = vec![0u8; sz * sz];
        for y in 0..sz { for x in 0..sz / 2 { mask_a[y * sz + x] = 1; } }
        let mut mask_b = vec![0u8; sz * sz];
        for y in 0..sz { for x in sz / 2..sz { mask_b[y * sz + x] = 1; } }
        // Both cameras geometrically see the whole face (full depth); each sheet
        // is usable on only half the face. Occlusion is geometric, sheet masks are
        // the evidence gap the coherent fill has to propagate across.
        let full_depth = flat_depth(sz, |_, _| 1);
        let one = |c: [u8; 3], mask: Vec<u8>| -> Sheet {
            let mut rgb = vec![0u8; sz * sz * 3];
            for px in rgb.chunks_mut(3) { px[0] = c[0]; px[1] = c[1]; px[2] = c[2]; }
            Sheet { rgb, w: sz, h: sz,
                rects: vec![Rect { x: 0, y: 0, w: sz, h: sz }],
                mask: Some(mask), key: [0.0, 0.0, 0.0], key_tol: 0.0 }
        };
        let views = vec![
            ViewRef { sheet: 0, panel: 0, cam: top_camera(1.0),
                depth: full_depth.clone(), reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
            ViewRef { sheet: 1, panel: 0, cam: top_camera(1.0),
                depth: full_depth, reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
        ];
        let b = Bake { region: None, vote: Vote::Coherent, jitter: 0.0,
            sheets: vec![one([255, 0, 0], mask_a), one([0, 255, 0], mask_b)],
            views, atlas: 16, depth_tol: 0.0 };
        let r = b.run_report(&tx);
        let mut n_direct = 0;
        let mut n_filled = 0;
        for t in &tx {
            let i = t.y as usize * 16 + t.x as usize;
            let c = r.atlas[i];
            assert!(c[1] < 1e-4, "green from camera B leaked into the coherent face at ({},{}): {:?}", t.x, t.y, c);
            assert!(c[0] > 0.9, "face texel not covered by camera A's red: {:?}", c);
            n_direct += r.direct[i] as usize;
            n_filled += r.filled[i] as usize;
        }
        assert!(n_direct > 0, "camera A should own some texels");
        assert!(n_filled > 0, "uncovered half of a coherent face must be propagated");
        assert!(r.fallback.iter().all(|&f| f == 0), "no fallback needed on a partly seen face");
    }

    #[test]
    fn blend_far_interior_keeps_the_owner_camera_not_the_average() {
        // Blend leans to the average only near a group boundary. Texels farther than
        // the BFS cap from any boundary are deep interior and must keep the owner's
        // colour; defaulting their edge distance to 0 put a centered block of averaged
        // colour inside every large coplanar face (Evans review "Weird square",
        // job 163b7aaf1424: seat 24x63 px and back 58x60 px at 512).
        let m = quad_mesh();
        let sz = 256; // edge_cap = 32*256/512 = 16 px, blend_r = 6*256/512 = 3 px
        let tx = texels(std::slice::from_ref(&m), sz);
        let full_depth = flat_depth(sz, |_, _| 1);
        let mut rgb_red = vec![0u8; sz * sz * 3];
        for px in rgb_red.chunks_mut(3) { px[0] = 255; }
        let mut rgb_green = vec![0u8; sz * sz * 3];
        for px in rgb_green.chunks_mut(3) { px[1] = 255; }
        let sheet = |rgb: Vec<u8>| Sheet {
            rgb, w: sz, h: sz,
            rects: vec![Rect { x: 0, y: 0, w: sz, h: sz }],
            mask: Some(vec![1u8; sz * sz]), key: [0.0, 0.0, 0.0], key_tol: 0.0,
        };
        let views = vec![
            ViewRef { sheet: 0, panel: 0, cam: top_camera(1.0),
                depth: full_depth.clone(), reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
            ViewRef { sheet: 1, panel: 0, cam: top_camera(1.0),
                depth: full_depth, reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
        ];
        let b = Bake { region: None, vote: Vote::Blend, jitter: 0.0,
            sheets: vec![sheet(rgb_red), sheet(rgb_green)],
            views, atlas: sz, depth_tol: 0.0 };
        let r = b.run_report(&tx);
        let center = 128usize * sz + 128;
        let c = r.atlas[center];
        assert!(c[1] < 1e-4, "second camera tinted the face interior at its center: {:?}", c);
        assert!(c[0] > 0.9, "center of the face must keep owner camera A's red: {:?}", c);
    }

    #[test]
    fn partially_occluded_camera_is_discarded_on_the_whole_face() {
        // Target quad (normal +z) at z=0 with an occluder quad over its left half at
        // z=1. Camera A is head-on (higher fmax x density) but sees only the right
        // half; camera B is oblique and sees the whole face. The old coherent score
        // let A win (fmax x coverage 0.5 > B's 0.285) and baked A's colour plus
        // propagated fill onto a face A only partly saw. The face occlusion check
        // must discard A on that face and give the whole face camera B's green.
        let m = Mesh {
            name: "occluded_quad".into(),
            low_priority: false,
            positions: vec![
                [0., 0., 0.], [1., 0., 0.], [1., 1., 0.], [0., 1., 0.],
                [0., 0., 1.], [0.5, 0., 1.], [0.5, 1., 1.], [0., 1., 1.],
            ],
            uvs: vec![
                [0., 0.], [0.4, 0.], [0.4, 1.], [0., 1.],
                [0.6, 0.], [1., 0.], [1., 1.], [0.6, 1.],
            ],
            normals: vec![[0., 0., 1.]; 8],
            indices: vec![[0, 1, 2], [0, 2, 3], [4, 5, 6], [4, 6, 7]],
        };
        let sz = 16usize;
        let cam_a = crate::views::Camera {
            pos: [0.5, 0.5, 3.0], right: [1., 0., 0.], up: [0., 1., 0.],
            fwd: [0., 0., -1.], scale: 1.0, aspect: 1.0,
        };
        let fwd_b = { let l = (0.9f32 * 0.9 + 0.436 * 0.436).sqrt(); [-0.9 / l, 0.0, -0.436 / l] };
        let right_b = { let r = [0.436f32, 0.0, -0.9f32]; let l = (r[0]*r[0]+r[2]*r[2]).sqrt(); [r[0]/l, 0.0, r[2]/l] };
        let up_b = [0.0f32, 1.0, 0.0];
        let cam_b = crate::views::Camera {
            pos: [0.5 + 0.9 * 3.0, 0.5, 0.0 + 0.436 * 3.0], right: right_b, up: up_b,
            fwd: fwd_b, scale: 1.5, aspect: 1.0,
        };
        let depth_a = crate::views::render(std::slice::from_ref(&m), &cam_a, sz);
        let depth_b = crate::views::render(std::slice::from_ref(&m), &cam_b, sz);
        // sanity: A sees only half the target, B sees all of it
        let tx = texels(std::slice::from_ref(&m), sz);
        let target: Vec<&Texel> = tx.iter().filter(|t| t.group == 0).collect();
        let faces = |n: [f32; 3], cam: &crate::views::Camera| -(n[0]*cam.fwd[0] + n[1]*cam.fwd[1] + n[2]*cam.fwd[2]) > 1e-3;
        assert!(faces([0., 0., 1.], &cam_a) && faces([0., 0., 1.], &cam_b));
        let views = vec![
            ViewRef { sheet: 0, panel: 0, cam: cam_a, depth: depth_a.clone(),
                reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
            ViewRef { sheet: 0, panel: 1, cam: cam_b, depth: depth_b,
                reg: [0., 1., 0., 1., 0., 1., 0., 1.] },
        ];
        let b = Bake { region: None, vote: Vote::Coherent, jitter: 0.0,
            sheets: vec![two_panel_sheet(sz, [255, 0, 0], [0, 255, 0])], views, atlas: sz, depth_tol: 0.0 };
        let r = b.run_report(&tx);
        for t in &target {
            let c = r.atlas[t.y as usize * sz + t.x as usize];
            assert!(c[0] < 1e-4, "partially occluded camera A red leaked onto face at ({},{}): {:?}", t.x, t.y, c);
            assert!(c[1] > 0.9, "whole-face camera B green missing at ({},{}): {:?}", t.x, t.y, c);
        }
        // With no whole-face camera in the plan, the best partial owner is kept (not
        // discarded to fallback): attached parts leave big faces with no whole-face
        // view and wiping them darkened the lamp's shade ceiling (3cd45ca5d6b9).
        // The unseen half propagates and the smear report records how far.
        let views_a = vec![ViewRef { sheet: 0, panel: 0, cam: cam_a, depth: depth_a,
            reg: [0., 1., 0., 1., 0., 1., 0., 1.] }];
        let b2 = Bake { region: None, vote: Vote::Coherent, jitter: 0.0,
            sheets: vec![two_panel_sheet(sz, [255, 0, 0], [0, 255, 0])], views: views_a,
            atlas: sz, depth_tol: 0.0 };
        let r2 = b2.run_report(&tx);
        let mut n_direct = 0usize; let mut n_fill = 0usize;
        for t in &target {
            let i = t.y as usize * sz + t.x as usize;
            if r2.direct[i] == 1 { n_direct += 1; }
            if r2.filled[i] == 1 && r2.fallback[i] == 0 { n_fill += 1; }
        }
        assert!(n_direct > 0, "best partial owner should supply the visible half");
        assert!(n_fill > 0, "unseen half of a partial-only face propagates");
        assert!(r2.smear.far > 0, "long propagation on a partly seen face must be reported as smear");
    }

    #[test]
    fn fill_distance_counts_long_smear_within_a_group_only() {
        // 8x8 group 0 observed only at its corner: far corner is 14 steps away and
        // must be flagged; an adjacent group 1 with its own observation must not leak.
        let a = 8usize;
        let mut direct = vec![0u8; a * a];
        let mut inside = vec![0u8; a * a];
        let mut group_of = vec![u32::MAX; a * a];
        for y in 0..a { for x in 0..a {
            let i = y * a + x;
            inside[i] = 1;
            group_of[i] = if y < 6 { 0 } else { 1 };
        }}
        direct[0] = 1;            // group 0 observation
        direct[7 * a + 7] = 1;    // group 1 observation
        let d = fill_distances(a, &direct, &inside, &group_of);
        assert_eq!(d[0], 0);
        assert_eq!(d[5 * a + 7], 5 + 7, "far corner of group 0: 12 steps from (0,0)");
        assert_eq!(d[6 * a + 7], 1, "group 1 propagates from its own observation, not group 0");
        assert_eq!(d.iter().filter(|&&v| v > 4).count(), 40,
                   "40 texels (33 in group 0, 7 in group 1) sit >4 steps from an observation");
        // a cell in its own group with no observation stays fallback (u16::MAX)
        let mut d2_group = group_of.clone();
        d2_group[1] = 2;
        let d2 = fill_distances(a, &direct, &inside, &d2_group);
        assert_eq!(d2[1], u16::MAX, "group 2 has no observation and must not inherit group 0");
    }

    #[test]
    fn fill_runs_to_convergence_within_a_group_and_not_across() {
        // Two adjacent 16x16 blocks (group 1 red seed, group 2 blue seed). An old
        // 12-pass cap left far corners on the noisy darkest-neighbour fallback; fill
        // must reach every texel of its own group and never bleed across the seam.
        let a = 32usize;
        let mut atlas = vec![[0.0f32; 3]; a * a];
        let mut painted = vec![0u8; a * a];
        let mut inside = vec![0u8; a * a];
        let mut group_of = vec![u32::MAX; a * a];
        for y in 0..a { for x in 0..a {
            let i = y * a + x;
            inside[i] = 1;
            group_of[i] = if x < 16 { 0 } else { 1 };
        }}
        atlas[0] = [1.0, 0.0, 0.0]; painted[0] = 1;
        atlas[31 * a + 31] = [0.0, 0.0, 1.0]; painted[31 * a + 31] = 1;
        let b = Bake { region: None, vote: Vote::Coherent, jitter: 0.0,
            sheets: vec![], views: vec![], atlas: a, depth_tol: 0.0 };
        b.fill(&mut atlas, &mut painted, &inside, &group_of, a);
        assert!(painted.iter().all(|&p| p == 1), "fill must reach every texel");
        for y in 0..a { for x in 0..a {
            let c = atlas[y * a + x];
            if x < 16 {
                assert!((c[0] - 1.0).abs() < 1e-6 && c[2] < 1e-6, "left group wrong at ({x},{y}): {:?}", c);
            } else {
                assert!((c[2] - 1.0).abs() < 1e-6 && c[0] < 1e-6, "right group bled at ({x},{y}): {:?}", c);
            }
        }}
    }

    #[test]
    fn fallback_is_uniform_without_hash_grain() {
        // No camera sees anything: the whole face is unknown. It should read as one
        // shadow tone, not salt-and-pepper deterministic grain.
        let m = quad_mesh();
        let tx = texels(std::slice::from_ref(&m), 16);
        let sz = 16;
        let views = vec![ViewRef { sheet: 0, panel: 0, cam: top_camera(1.0),
            depth: flat_depth(sz, |_, _| 0), reg: [0., 1., 0., 1., 0., 1., 0., 1.] }];
        let b = Bake { region: None, vote: Vote::Coherent, jitter: 0.0,
            sheets: vec![two_panel_sheet(sz, [255, 0, 0], [0, 255, 0])], views, atlas: 16, depth_tol: 0.0 };
        let r = b.run_report(&tx);
        let vals: Vec<[f32; 3]> = tx.iter().map(|t| r.atlas[t.y as usize * 16 + t.x as usize]).collect();
        let lo = vals.iter().fold(f32::INFINITY, |m, c| m.min(c[0]));
        let hi = vals.iter().fold(0.0f32, |m, c| m.max(c[0]));
        assert!(hi - lo < 1e-6, "fallback grain varies across face: {}..{}", lo, hi);
        assert!(r.fallback.iter().any(|&f| f == 1), "unseen face must be reported as fallback");
    }

    #[test]
    fn coplanar_triangles_share_a_group_and_bent_ones_do_not() {
        let m = Mesh {
            name: "quad".into(),
            low_priority: false,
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
