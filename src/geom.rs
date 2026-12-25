//! GLB loading: every primitive becomes a triangle list with its own UVs.
use anyhow::{Context, Result};
use std::collections::HashMap;
use gltf::mesh::Mode;

#[derive(Clone, Debug, Default)]
pub struct Mesh {
    pub name: String,
    /// Marked low-priority by input naming: material `dustbake_lowprio*`
    /// or node/mesh name `lowprio*`/`dustbake_lowprio*` (case-insensitive).
    pub low_priority: bool,
    pub positions: Vec<[f32; 3]>,
    pub uvs: Vec<[f32; 2]>,
    pub normals: Vec<[f32; 3]>,
    pub indices: Vec<[u32; 3]>,
}

impl Mesh {
    pub fn triangles(&self) -> impl Iterator<Item = ([f32; 3], [f32; 3], [f32; 3])> + '_ {
        self.indices.iter().map(move |t| {
            (
                self.positions[t[0] as usize],
                self.positions[t[1] as usize],
                self.positions[t[2] as usize],
            )
        })
    }
    pub fn tri_uvs(&self) -> impl Iterator<Item = ([f32; 2], [f32; 2], [f32; 2])> + '_ {
        self.indices.iter().map(move |t| {
            (
                self.uvs[t[0] as usize],
                self.uvs[t[1] as usize],
                self.uvs[t[2] as usize],
            )
        })
    }
}

/// Input convention for low-priority geometry (th-01o): a glTF material
/// named `dustbake_lowprio` (or prefixed with it), or a node/mesh name
/// prefixed `lowprio` or `dustbake_lowprio` (case-insensitive, `-`/`_` equal).
pub fn is_low_priority_name(name: &str) -> bool {
    let n = name.trim().to_ascii_lowercase().replace('-', "_");
    n.starts_with("dustbake_lowprio") || n.starts_with("lowprio")
}

fn xform(p: [f32; 3], m: &[[f32; 4]; 4]) -> [f32; 3] {
    [
        m[0][0] * p[0] + m[1][0] * p[1] + m[2][0] * p[2] + m[3][0],
        m[0][1] * p[0] + m[1][1] * p[1] + m[2][1] * p[2] + m[3][1],
        m[0][2] * p[0] + m[1][2] * p[1] + m[2][2] * p[2] + m[3][2],
    ]
}

/// Result of `orient_outward`: welded connected components examined and how
/// many had inward winding (flipped to outward).
#[derive(Clone, Copy, Debug, Default)]
pub struct OrientReport {
    pub components: usize,
    pub flipped: usize,
}

/// Repair inward face winding (and vertex normals) per welded connected
/// component. Some exported GLBs — the 2026-12-25 space-station batch —
/// carry box walls with normals and winding pointing INTO the box; the
/// planner/bake facing tests then treat every outer face as back-facing,
/// plans collapse to 3 views and the bake paints <1% of texels. Weld positions
/// so UV/normal seams stay one component (a face-split box is one component),
/// then flip any component whose area-weighted `(centroid - component centre) .
/// face normal` sum is strongly negative. Open single-sided sheets (letters)
/// sum to ~0 and are left alone.
pub fn orient_outward(meshes: &mut [Mesh]) -> OrientReport {
    let mut rep = OrientReport::default();
    for m in meshes.iter_mut() {
        let n = m.positions.len();
        if n == 0 || m.indices.is_empty() { continue; }
        let (mut mn, mut mx) = ([f32::INFINITY; 3], [f32::NEG_INFINITY; 3]);
        for p in &m.positions { for k in 0..3 { mn[k] = mn[k].min(p[k]); mx[k] = mx[k].max(p[k]); } }
        let diag = ((mx[0]-mn[0]).powi(2) + (mx[1]-mn[1]).powi(2) + (mx[2]-mn[2]).powi(2)).sqrt().max(1e-9);
        let eps = (diag as f64 * 1e-5).max(1e-6);
        let mut parent: Vec<usize> = (0..n).collect();
        fn find(parent: &mut [usize], mut x: usize) -> usize {
            while parent[x] != x { parent[x] = parent[parent[x]]; x = parent[x]; }
            x
        }
        fn unite(parent: &mut [usize], a: usize, b: usize) {
            let ra = find(parent, a); let rb = find(parent, b);
            if ra != rb { parent[rb] = ra; }
        }
        let mut weld: HashMap<(i64, i64, i64), usize> = HashMap::new();
        for (i, p) in m.positions.iter().enumerate() {
            let key = ((p[0] as f64 / eps).round() as i64,
                       (p[1] as f64 / eps).round() as i64,
                       (p[2] as f64 / eps).round() as i64);
            if let Some(&first) = weld.get(&key) { unite(&mut parent, first, i); }
            else { weld.insert(key, i); }
        }
        for t in &m.indices {
            let (a, b, c) = (t[0] as usize, t[1] as usize, t[2] as usize);
            if a < n && b < n && c < n { unite(&mut parent, a, b); unite(&mut parent, a, c); }
        }
        // signed (centroid-centre)·normal and absolute sums per component
        let mut signed: HashMap<usize, f64> = HashMap::new();
        let mut abs_sum: HashMap<usize, f64> = HashMap::new();
        let mut vsum: HashMap<usize, [f64; 3]> = HashMap::new();
        let mut vcnt: HashMap<usize, f64> = HashMap::new();
        for (i, p) in m.positions.iter().enumerate() {
            let r = find(&mut parent, i);
            let e = vsum.entry(r).or_insert([0.0; 3]);
            for k in 0..3 { e[k] += p[k] as f64; }
            *vcnt.entry(r).or_insert(0.0) += 1.0;
        }
        for t in &m.indices {
            let (a, b, c) = (t[0] as usize, t[1] as usize, t[2] as usize);
            if a >= n || b >= n || c >= n { continue; }
            let r = find(&mut parent, a);
            let (p0, p1, p2) = (m.positions[a], m.positions[b], m.positions[c]);
            let e1 = [p1[0]-p0[0], p1[1]-p0[1], p1[2]-p0[2]];
            let e2 = [p2[0]-p0[0], p2[1]-p0[1], p2[2]-p0[2]];
            let g = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
            let gc = [((p0[0]+p1[0]+p2[0]) / 3.0) as f64,
                      ((p0[1]+p1[1]+p2[1]) / 3.0) as f64,
                      ((p0[2]+p1[2]+p2[2]) / 3.0) as f64];
            let centre = { let s = vsum[&r]; let c = vcnt[&r]; [s[0]/c, s[1]/c, s[2]/c] };
            let d = (gc[0]-centre[0]) * g[0] as f64 + (gc[1]-centre[1]) * g[1] as f64 + (gc[2]-centre[2]) * g[2] as f64;
            *signed.entry(r).or_insert(0.0) += d;
            *abs_sum.entry(r).or_insert(0.0) += d.abs();
        }
        // decide flips
        let mut flip_root: HashMap<usize, bool> = HashMap::new();
        for (&r, &sgn) in &signed {
            let abs = abs_sum.get(&r).copied().unwrap_or(0.0);
            let flip = abs > 0.0 && sgn < -0.05 * abs;
            flip_root.insert(r, flip);
            rep.components += 1;
            if flip { rep.flipped += 1; }
        }
        if rep.flipped == 0 { continue; }
        // flip winding of triangles in flipped components
        let mut flip_vert = vec![false; n];
        for i in 0..n {
            let r = find(&mut parent, i);
            if flip_root.get(&r).copied().unwrap_or(false) { flip_vert[i] = true; }
        }
        for t in m.indices.iter_mut() {
            let r = find(&mut parent, t[0] as usize);
            if flip_root.get(&r).copied().unwrap_or(false) { t.swap(1, 2); }
        }
        if m.normals.len() == n {
            for (i, nv) in m.normals.iter_mut().enumerate() {
                if flip_vert[i] { *nv = [-nv[0], -nv[1], -nv[2]]; }
            }
        }
    }
    rep
}

pub fn load_report(path: &std::path::Path) -> Result<(Vec<Mesh>, OrientReport)> {
    let (doc, buffers, _images) = gltf::import(path).with_context(|| format!("import {}", path.display()))?;
    let mut out = Vec::new();
    for node in doc.nodes() {
        let m: [[f32; 4]; 4] = node.transform().matrix();
        if let Some(mesh) = node.mesh() {
            let node_low = node.name().map(is_low_priority_name).unwrap_or(false);
            let mesh_low = mesh.name().map(is_low_priority_name).unwrap_or(false);
            for prim in mesh.primitives() {
                if prim.mode() != Mode::Triangles {
                    continue;
                }
                let reader = prim.reader(|b| Some(&buffers[b.index()]));
                let positions: Vec<[f32; 3]> = match reader.read_positions() {
                    Some(p) => p.map(|p| xform(p, &m)).collect(),
                    None => continue,
                };
                let normals: Vec<[f32; 3]> = match reader.read_normals() {
                    Some(n) => n.map(|n| {
                        let r = [
                            m[0][0]*n[0] + m[1][0]*n[1] + m[2][0]*n[2],
                            m[0][1]*n[0] + m[1][1]*n[1] + m[2][1]*n[2],
                            m[0][2]*n[0] + m[1][2]*n[1] + m[2][2]*n[2],
                        ];
                        let l = (r[0]*r[0]+r[1]*r[1]+r[2]*r[2]).sqrt().max(1e-9);
                        [r[0]/l, r[1]/l, r[2]/l]
                    }).collect(),
                    None => Vec::new(),
                };
                // glTF UV origin is top-left; our rasteriser and Blender are bottom-left.
                let uvs: Vec<[f32; 2]> = match reader.read_tex_coords(0) {
                    Some(t) => t.into_f32().collect(),
                    None => vec![[0.0, 0.0]; positions.len()],
                };
                let mut indices: Vec<[u32; 3]> = match reader.read_indices() {
                    Some(i) => i.into_u32().collect::<Vec<u32>>().chunks(3).map(|c| [c[0], c[1], c[2]]).collect(),
                    None => (0..positions.len() as u32).collect::<Vec<u32>>().chunks(3).map(|c| [c[0], c[1], c[2]]).collect(),
                };
                indices.retain(|t| (t[0] as usize) < positions.len() && (t[1] as usize) < positions.len() && (t[2] as usize) < positions.len());
                let mat_low = prim.material().name().map(is_low_priority_name).unwrap_or(false);
                out.push(Mesh {
                    name: mesh.name().unwrap_or("part").to_string(),
                    low_priority: node_low || mesh_low || mat_low,
                    positions,
                    uvs,
                    normals,
                    indices,
                });
            }
        }
    }
    for m in out.iter_mut() {
        let degenerate = if m.uvs.is_empty() { true } else {
            let (mut u0, mut u1, mut v0, mut v1) = (f32::INFINITY, f32::NEG_INFINITY, f32::INFINITY, f32::NEG_INFINITY);
            for uv in &m.uvs { u0=u0.min(uv[0]); u1=u1.max(uv[0]); v0=v0.min(uv[1]); v1=v1.max(uv[1]); }
            (u1-u0).abs() < 1e-4 || (v1-v0).abs() < 1e-4
        };
        if degenerate { box_uvs(m); }
    }
    // Packing rewrites UVs, which puts the atlas in a space no renderer knows.
    // Off by default; opt in only when exporting a GLB with the packed UVs.
    let orient = orient_outward(&mut out);
    if orient.flipped > 0 {
        eprintln!("orientation: flipped {} of {} welded component(s) with inward winding/normals",
                  orient.flipped, orient.components);
    }
    if std::env::var("DUSTBAKE_PACK").ok().as_deref() == Some("1") { pack_uvs(&mut out); }
    Ok((out, orient))
}

pub fn load(path: &std::path::Path) -> Result<Vec<Mesh>> {
    Ok(load_report(path)?.0)
}

/// sculta unwraps each part into its own 0..1 chart. Overlapping charts make the atlas a
/// composite, so pack every part into its own slot of one shared atlas.
/// Box-projection UVs for meshes that ship none: per TRIANGLE axis, vertices split so
/// every face gets a projection that cannot collapse.
fn box_uvs(m: &mut Mesh) {
    let (mut mn, mut mx) = ([f32::INFINITY;3], [f32::NEG_INFINITY;3]);
    for p in &m.positions { for k in 0..3 { mn[k]=mn[k].min(p[k]); mx[k]=mx[k].max(p[k]); } }
    let ext = [(mx[0]-mn[0]).max(1e-6),(mx[1]-mn[1]).max(1e-6),(mx[2]-mn[2]).max(1e-6)];
    let (mut pos, mut uvs, mut idx) = (Vec::new(), Vec::new(), Vec::new());
    for t in &m.indices {
        let (a,b,c) = (m.positions[t[0] as usize], m.positions[t[1] as usize], m.positions[t[2] as usize]);
        let e1 = [b[0]-a[0], b[1]-a[1], b[2]-a[2]];
        let e2 = [c[0]-a[0], c[1]-a[1], c[2]-a[2]];
        let n = [e1[1]*e2[2]-e1[2]*e2[1], e1[2]*e2[0]-e1[0]*e2[2], e1[0]*e2[1]-e1[1]*e2[0]];
        let an = [n[0].abs(), n[1].abs(), n[2].abs()];
        let (ax, ay) = if an[1] >= an[0] && an[1] >= an[2] { (0,2) } else if an[0] >= an[2] { (1,2) } else { (0,1) };
        let base = pos.len() as u32;
        for &p in &[a,b,c] {
            pos.push(p);
            uvs.push([ (p[ax]-mn[ax])/ext[ax], (p[ay]-mn[ay])/ext[ay] ]);
        }
        idx.push([base, base+1, base+2]);
    }
    m.positions = pos; m.uvs = uvs; m.indices = idx;
    m.normals.clear();
}

fn pack_uvs(meshes: &mut [Mesh]) {
    let n = meshes.len();
    if n == 0 { return; }
    let cols = (n as f64).sqrt().ceil() as usize;
    let cell = 1.0f32 / cols as f32;
    let margin = 0.02 * cell;
    for (i, m) in meshes.iter_mut().enumerate() {
        if m.uvs.is_empty() { continue; }
        let (mut u0, mut u1, mut v0, mut v1) = (f32::INFINITY, f32::NEG_INFINITY, f32::INFINITY, f32::NEG_INFINITY);
        for uv in &m.uvs { u0 = u0.min(uv[0]); u1 = u1.max(uv[0]); v0 = v0.min(uv[1]); v1 = v1.max(uv[1]); }
        let du = (u1 - u0).max(1e-6); let dv = (v1 - v0).max(1e-6);
        let cx = (i % cols) as f32 * cell; let cy = (i / cols) as f32 * cell;
        let inner = cell - 2.0 * margin;
        for uv in m.uvs.iter_mut() {
            uv[0] = cx + margin + (uv[0] - u0) / du * inner;
            uv[1] = cy + margin + (uv[1] - v0) / dv * inner;
        }
    }
}

pub fn bounds(meshes: &[Mesh]) -> ([f32; 3], [f32; 3]) {
    let mut mn = [f32::INFINITY; 3];
    let mut mx = [f32::NEG_INFINITY; 3];
    for m in meshes {
        for p in &m.positions {
            for i in 0..3 {
                mn[i] = mn[i].min(p[i]);
                mx[i] = mx[i].max(p[i]);
            }
        }
    }
    (mn, mx)
}

/// Bounds report for the object: raw union, kept union, and cluster counts
/// (th-p9a). Kept bounds come from welded connected components clustered by
/// AABB adjacency — see `robust_bounds_report`.
#[derive(Clone, Debug)]
pub struct BoundsReport {
    pub min: [f32; 3],
    pub max: [f32; 3],
    pub raw_min: [f32; 3],
    pub raw_max: [f32; 3],
    pub parts: usize,
    pub clusters: usize,
    pub kept_parts: usize,
    pub dropped_parts: usize,
}

/// Bounds of the object: welded connected components (parts) vote once each,
/// not per vertex. A stray part far from the rest (an aerial model with an
/// outlier, a forgotten helper object) is trimmed only when its cluster is an
/// outlier vs the kept union; parts whose boxes overlap or sit within 5% of the
/// largest part's extent stay in the union (th-p9a: 1396 lettering vertices on
/// a 96-vertex freight pod must not collapse the frame onto the lettering).
pub fn robust_bounds(meshes: &[Mesh]) -> ([f32; 3], [f32; 3]) {
    let r = robust_bounds_report(meshes);
    (r.min, r.max)
}

pub fn robust_bounds_report(meshes: &[Mesh]) -> BoundsReport {
    let raw = bounds(meshes);
    let empty = |parts: usize, clusters: usize, kept: usize| BoundsReport {
        min: raw.0, max: raw.1, raw_min: raw.0, raw_max: raw.1,
        parts, clusters, kept_parts: kept, dropped_parts: parts.saturating_sub(kept),
    };
    let total: usize = meshes.iter().map(|m| m.positions.len()).sum();
    if total == 0 { return empty(0, 0, 0); }

    // One AABB per welded connected vertex component per mesh. UV/normal seams
    // split vertices in glTF; weld positions on a 1e-5 grid before unioning
    // triangles so a face-split box is one part and lettering glyphs are a few
    // parts, not hundreds of face fragments.
    let mut comps: Vec<([f32; 3], [f32; 3])> = Vec::new();
    for m in meshes {
        let n = m.positions.len();
        if n == 0 { continue; }
        let mut parent: Vec<usize> = (0..n).collect();
        fn find(parent: &mut [usize], mut x: usize) -> usize {
            while parent[x] != x { parent[x] = parent[parent[x]]; x = parent[x]; }
            x
        }
        fn unite(parent: &mut [usize], a: usize, b: usize) {
            let ra = find(parent, a);
            let rb = find(parent, b);
            if ra != rb { parent[rb] = ra; }
        }
        let mut weld: HashMap<(i64, i64, i64), usize> = HashMap::new();
        for (i, p) in m.positions.iter().enumerate() {
            let key = ((p[0] as f64 / 1e-5).round() as i64,
                       (p[1] as f64 / 1e-5).round() as i64,
                       (p[2] as f64 / 1e-5).round() as i64);
            if let Some(&first) = weld.get(&key) { unite(&mut parent, first, i); }
            else { weld.insert(key, i); }
        }
        if m.indices.is_empty() {
            for i in 1..n { unite(&mut parent, 0, i); }
        } else {
            for t in &m.indices {
                let (a, b, c) = (t[0] as usize, t[1] as usize, t[2] as usize);
                if a < n && b < n && c < n {
                    unite(&mut parent, a, b);
                    unite(&mut parent, a, c);
                }
            }
        }
        let mut local: Vec<Option<([f32; 3], [f32; 3])>> = vec![None; n];
        for (i, p) in m.positions.iter().enumerate() {
            let r = find(&mut parent, i);
            let e = local[r].get_or_insert(([f32::INFINITY; 3], [f32::NEG_INFINITY; 3]));
            for k in 0..3 { e.0[k] = e.0[k].min(p[k]); e.1[k] = e.1[k].max(p[k]); }
        }
        for e in local.into_iter().flatten() { comps.push(e); }
    }
    if comps.is_empty() { return empty(0, 0, 0); }
    if comps.len() == 1 { return empty(1, 1, 1); }

    fn extents(b: &([f32; 3], [f32; 3])) -> [f64; 3] {
        [0, 1, 2].map(|k| (b.1[k] - b.0[k]) as f64)
    }
    fn diag(b: &([f32; 3], [f32; 3])) -> f64 {
        let e = extents(b);
        (e[0] * e[0] + e[1] * e[1] + e[2] * e[2]).sqrt()
    }
    fn max_ext(b: &([f32; 3], [f32; 3])) -> f64 {
        extents(b).into_iter().fold(0.0f64, f64::max)
    }
    fn volume(b: &([f32; 3], [f32; 3])) -> f64 {
        let e = extents(b);
        e[0].max(1e-9) * e[1].max(1e-9) * e[2].max(1e-9)
    }
    // Interval gap per axis, then Chebyshev (max axis) gap: 0 when boxes overlap.
    fn gap(a: &([f32; 3], [f32; 3]), b: &([f32; 3], [f32; 3])) -> f64 {
        let mut g = 0.0f64;
        for k in 0..3 {
            let d = if a.1[k] < b.0[k] { (b.0[k] - a.1[k]) as f64 }
                    else if b.1[k] < a.0[k] { (a.0[k] - b.1[k]) as f64 }
                    else { 0.0 };
            g = g.max(d);
        }
        g
    }
    fn union(a: ([f32; 3], [f32; 3]), b: &([f32; 3], [f32; 3])) -> ([f32; 3], [f32; 3]) {
        let mut out = a;
        for k in 0..3 {
            out.0[k] = out.0[k].min(b.0[k]);
            out.1[k] = out.1[k].max(b.1[k]);
        }
        out
    }

    // Main part = largest bbox volume (tie: diagonal); vertex count is irrelevant.
    let main_i = comps.iter().enumerate()
        .max_by(|(_, a), (_, b)| {
            volume(a).total_cmp(&volume(b)).then_with(|| diag(a).total_cmp(&diag(b)))
        })
        .map(|(i, _)| i).unwrap();
    let tol = 0.05 * max_ext(&comps[main_i]);
    let nc = comps.len();
    let mut cparent: Vec<usize> = (0..nc).collect();
    fn cfind(parent: &mut [usize], mut x: usize) -> usize {
        while parent[x] != x { parent[x] = parent[parent[x]]; x = parent[x]; }
        x
    }
    fn cunite(parent: &mut [usize], a: usize, b: usize) {
        let ra = cfind(parent, a);
        let rb = cfind(parent, b);
        if ra != rb { parent[rb] = ra; }
    }
    for i in 0..nc {
        for j in (i + 1)..nc {
            if gap(&comps[i], &comps[j]) <= tol { cunite(&mut cparent, i, j); }
        }
    }
    let mut groups: HashMap<usize, Vec<usize>> = HashMap::new();
    for i in 0..nc {
        let r = cfind(&mut cparent, i);
        groups.entry(r).or_default().push(i);
    }
    let main_root = cfind(&mut cparent, main_i);
    let mut kept: Vec<usize> = groups.get(&main_root).cloned().unwrap_or_else(|| vec![main_i]);
    let mut core = comps[main_i];
    for &i in &kept { if i != main_i { core = union(core, &comps[i]); } }
    let mut others: Vec<(usize, [f32; 3], [f32; 3])> = groups.iter()
        .filter(|(r, _)| **r != main_root)
        .map(|(_, ids)| {
            let mut b = comps[ids[0]];
            for &i in &ids[1..] { b = union(b, &comps[i]); }
            (ids[0], b.0, b.1)
        })
        .collect();
    others.sort_by_key(|(first, _, _)| *first);
    loop {
        let mut changed = false;
        let mut rest = Vec::new();
        for (first, mn, mx) in others {
            let gb = (mn, mx);
            let outlier = (0.5 * diag(&core)).max(4.0 * tol);
            if gap(&core, &gb) <= outlier {
                // keep this detached cluster (not an outlier); add its components
                if let Some(ids) = groups.iter().find(|(_, ids)| ids.first() == Some(&first)).map(|(_, ids)| ids) {
                    kept.extend(ids.iter().copied());
                }
                core = union(core, &gb);
                changed = true;
            } else {
                rest.push((first, mn, mx));
            }
        }
        others = rest;
        if !changed || others.is_empty() { break; }
    }
    let kept_n = kept.len().min(nc);
    BoundsReport { min: core.0, max: core.1, raw_min: raw.0, raw_max: raw.1,
                   parts: nc, clusters: groups.len(), kept_parts: kept_n,
                   dropped_parts: nc.saturating_sub(kept_n) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn low_priority_names_follow_the_input_convention() {
        for n in ["dustbake_lowprio", "dustbake_lowprio_gloss", "DUSTBAKE-LOWPRIO",
                  "lowprio", "lowprio_underside", "LowPrio-bottom"] {
            assert!(is_low_priority_name(n), "{n} should tag low priority");
        }
        for n in ["brass", "knob_underside", "low", "priority", "dustbake_low"] {
            assert!(!is_low_priority_name(n), "{n} must not tag low priority");
        }
    }

    fn box_mesh_at(lo: [f32; 3], hi: [f32; 3]) -> Mesh {
        let p = [
            [lo[0], lo[1], lo[2]], [hi[0], lo[1], lo[2]], [hi[0], hi[1], lo[2]], [lo[0], hi[1], lo[2]],
            [lo[0], lo[1], hi[2]], [hi[0], lo[1], hi[2]], [hi[0], hi[1], hi[2]], [lo[0], hi[1], hi[2]],
        ];
        let indices = vec![
            [0,2,1],[0,3,2],[4,5,6],[4,6,7],[0,1,5],[0,5,4],
            [2,3,7],[2,7,6],[1,2,6],[1,6,5],[0,4,7],[0,7,3],
        ];
        Mesh { name: "box".into(), positions: p.to_vec(), uvs: vec![[0.0,0.0]; 8],
               normals: Vec::new(), indices, low_priority: false }
    }

    #[test]
    fn orient_outward_flips_inverted_box_and_leaves_open_sheets_alone() {
        let outward = box_mesh_at([0.0, 0.0, 0.0], [2.0, 1.0, 3.0]);
        let mut m1 = vec![outward.clone()];
        let r1 = orient_outward(&mut m1);
        // box_mesh_at winding: compute whether it is already outward; either way the
        // repaired mesh must agree with the outward test and stay unchanged if already out.
        assert_eq!(r1.components, 1);
        let mut inverted = outward.clone();
        for t in inverted.indices.iter_mut() { t.swap(1, 2); }
        inverted.normals = Vec::new();
        let mut m2 = vec![inverted];
        let r2 = orient_outward(&mut m2);
        assert_eq!(r2.flipped, if r1.flipped == 0 { 1 } else { 0 },
                   "exactly one of the pair is inward and must be flipped");
        assert_eq!(m2[0].indices, m1[0].indices, "repaired winding matches outward box");
        // open single triangle: ambiguous orientation, must not be flipped
        let sheet = Mesh { name: "sheet".into(), positions: vec![[0.0,0.0,0.0],[1.0,0.0,0.0],[0.0,1.0,0.0]],
            uvs: vec![[0.0,0.0],[1.0,0.0],[0.0,1.0]], normals: Vec::new(), indices: vec![[0,1,2]], low_priority: false };
        let idx0 = sheet.indices.clone();
        let mut m3 = vec![sheet];
        orient_outward(&mut m3);
        assert_eq!(m3[0].indices, idx0, "open sheet left as authored");
    }

    #[test]
    fn orient_outward_flips_normals_with_winding() {
        let mut box2 = box_mesh_at([0.0, 0.0, 0.0], [1.0, 1.0, 1.0]);
        // build outward normals for box_mesh_at by checking its own orientation first
        let mut probe = vec![box2.clone()];
        let already = orient_outward(&mut probe).flipped == 0;
        box2.indices = probe[0].indices.clone();
        let n = box2.positions.len();
        let flip_all = !already;
        let mut normals: Vec<[f32;3]> = vec![[0.0,0.0,0.0]; n];
        // normals consistent with current (possibly inward) winding
        for t in &box2.indices {
            let (p0,p1,p2)=(box2.positions[t[0] as usize],box2.positions[t[1] as usize],box2.positions[t[2] as usize]);
            let e1=[p1[0]-p0[0],p1[1]-p0[1],p1[2]-p0[2]]; let e2=[p2[0]-p0[0],p2[1]-p0[1],p2[2]-p0[2]];
            let g=[e1[1]*e2[2]-e1[2]*e2[1],e1[2]*e2[0]-e1[0]*e2[2],e1[0]*e2[1]-e1[1]*e2[0]];
            for &i in t { normals[i as usize] = g; }
        }
        let before = normals.clone();
        box2.normals = normals;
        let mut m = vec![box2];
        let rep = orient_outward(&mut m);
        if flip_all { assert_eq!(rep.flipped, 1); } else { assert_eq!(rep.flipped, 0); }
        // after repair normals point outward (away from box centre (0.5,0.5,0.5))
        for (i, nv) in m[0].normals.iter().enumerate() {
            let p = m[0].positions[i];
            let d = (p[0]-0.5)*nv[0] + (p[1]-0.5)*nv[1] + (p[2]-0.5)*nv[2];
            assert!(d > 0.0, "normal at vertex {i} should point away from centre after repair (was {})",
                    before[i][0] + before[i][1] + before[i][2]);
        }
    }

    #[test]
    fn robust_bounds_votes_by_component_not_by_vertex_count() {
        // A 2m body with 600 tiny lettering-face vertices inside its bbox (78%
        // of vertices, like th-p9a's freight pod) plus a tiny far outlier.
        let body = box_mesh_at([-1.0, -1.0, -1.0], [1.0, 1.0, 1.0]);
        let mut letter_pos = Vec::new();
        let mut letter_idx = Vec::new();
        for i in 0..200u32 {
            let x = 0.2 + 0.002 * (i as f32);
            let y = 0.2 + 0.001 * (i as f32 % 7.0);
            let base = letter_pos.len() as u32;
            letter_pos.push([x, y, 0.9]);
            letter_pos.push([x + 0.001, y, 0.9]);
            letter_pos.push([x, y + 0.001, 0.9]);
            letter_idx.push([base, base + 1, base + 2]);
        }
        let lettering = Mesh { name: "lettering".into(), positions: letter_pos,
            uvs: vec![[0.0, 0.0]; 600], normals: Vec::new(), indices: letter_idx,
            low_priority: false };
        let outlier = box_mesh_at([100.0, 100.0, 100.0], [100.1, 100.1, 100.1]);
        // Same shape as one joined mesh with disconnected lettering islands.
        let mut joined = box_mesh_at([-1.0, -1.0, -1.0], [1.0, 1.0, 1.0]);
        let base = joined.positions.len() as u32;
        joined.positions.extend_from_slice(&lettering.positions);
        joined.indices.extend(lettering.indices.iter().map(|t| [t[0] + base, t[1] + base, t[2] + base]));
        let meshes = vec![body, lettering, outlier.clone()];
        let (mn, mx) = robust_bounds(&meshes);
        assert!((mn[0] - (-1.0)).abs() < 1e-4 && (mx[0] - 1.0).abs() < 1e-4,
                "lettering outvoted the body / outlier leaked: {mn:?}..{mx:?}");
        let (mn2, mx2) = robust_bounds(&[joined, outlier]);
        assert!((mn2[0] - (-1.0)).abs() < 1e-4 && (mx2[0] - 1.0).abs() < 1e-4,
                "joined-mesh components not separated: {mn2:?}..{mx2:?}");
    }

    fn box_mesh_face_split(lo: [f32; 3], hi: [f32; 3]) -> Mesh {
        // UV-seam/glTF-style split vertices: 24 positions (4 per face), no shared indices.
        let faces: [[[f32; 3]; 4]; 6] = [
            [[lo[0],lo[1],lo[2]],[hi[0],lo[1],lo[2]],[hi[0],lo[1],hi[2]],[lo[0],lo[1],hi[2]]],
            [[lo[0],hi[1],lo[2]],[hi[0],hi[1],lo[2]],[hi[0],hi[1],hi[2]],[lo[0],hi[1],hi[2]]],
            [[lo[0],lo[1],lo[2]],[hi[0],lo[1],lo[2]],[hi[0],hi[1],lo[2]],[lo[0],hi[1],lo[2]]],
            [[lo[0],lo[1],hi[2]],[hi[0],lo[1],hi[2]],[hi[0],hi[1],hi[2]],[lo[0],hi[1],hi[2]]],
            [[lo[0],lo[1],lo[2]],[lo[0],lo[1],hi[2]],[lo[0],hi[1],hi[2]],[lo[0],hi[1],lo[2]]],
            [[hi[0],lo[1],lo[2]],[hi[0],lo[1],hi[2]],[hi[0],hi[1],hi[2]],[hi[0],hi[1],lo[2]]],
        ];
        let mut positions = Vec::new();
        let mut indices = Vec::new();
        for f in &faces {
            let b = positions.len() as u32;
            positions.extend_from_slice(f);
            indices.push([b, b+1, b+2]); indices.push([b, b+2, b+3]);
        }
        let n = positions.len();
        Mesh { name: "split".into(), positions, uvs: vec![[0.0,0.0]; n], normals: Vec::new(),
               indices, low_priority: false }
    }

    #[test]
    fn robust_bounds_welds_seams_and_keeps_detached_parts_within_tolerance() {
        // UV-seam split box is one welded part (not 6 faces / 6 components).
        let split = box_mesh_face_split([0.0, 0.0, 0.0], [1.0, 1.0, 1.0]);
        let far = box_mesh_at([10.0, 10.0, 10.0], [10.1, 10.1, 10.1]);
        let r = robust_bounds_report(&[split, far]);
        assert!(r.dropped_parts >= 1, "far helper must be dropped");
        assert!((r.max[0] - 1.0).abs() < 1e-4, "split box bounds: {:?}..{:?}", r.min, r.max);
        // Two legitimately separated parts ~5% of the largest extent stay together.
        let a = box_mesh_at([0.0, 0.0, 0.0], [1.0, 1.0, 1.0]);
        let b = box_mesh_at([1.04, 0.0, 0.0], [1.24, 0.2, 0.2]); // gap 0.04 = 4% of 1.0
        let r2 = robust_bounds(&[a, b]);
        assert!((r2.1[0] - 1.24).abs() < 1e-4, "detached accessory trimmed: {:?}", r2);
        // Far helper at 10 m is still trimmed with the same pair.
        let helper = box_mesh_at([10.0, 0.0, 0.0], [10.2, 0.2, 0.2]);
        let r3 = robust_bounds(&[box_mesh_at([0.0,0.0,0.0],[1.0,1.0,1.0]), helper]);
        assert!((r3.1[0] - 1.0).abs() < 1e-4, "far helper leaked: {:?}", r3);
    }
}
