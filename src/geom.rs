//! GLB loading: every primitive becomes a triangle list with its own UVs.
use anyhow::{Context, Result};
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

pub fn load(path: &std::path::Path) -> Result<Vec<Mesh>> {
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
    if std::env::var("DUSTBAKE_PACK").ok().as_deref() == Some("1") { pack_uvs(&mut out); }
    Ok(out)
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

/// Bounds of the object: connected components (parts) vote once each, not per
/// vertex. A stray part far from the rest (an aerial model with an outlier, a
/// forgotten helper object) is trimmed only when its AABB gap from the core is
/// larger than a few of its own sizes; parts whose AABBs overlap or sit close
/// stay in the union (th-p9a: 1396 lettering vertices inside a 1780-vertex
/// freight pod must not collapse the frame onto the lettering).
pub fn robust_bounds(meshes: &[Mesh]) -> ([f32; 3], [f32; 3]) {
    let total: usize = meshes.iter().map(|m| m.positions.len()).sum();
    if total < 16 { return bounds(meshes); }

    // One AABB per connected vertex component per mesh.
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
    if comps.is_empty() { return bounds(meshes); }

    fn diag(b: &([f32; 3], [f32; 3])) -> f64 {
        let mut s = 0.0f64;
        for k in 0..3 {
            let d = (b.1[k] - b.0[k]) as f64;
            s += d * d;
        }
        s.sqrt()
    }
    fn gap(a: &([f32; 3], [f32; 3]), b: &([f32; 3], [f32; 3])) -> f64 {
        let mut s = 0.0f64;
        for k in 0..3 {
            let d = if a.1[k] < b.0[k] { (b.0[k] - a.1[k]) as f64 }
                    else if b.1[k] < a.0[k] { (a.0[k] - b.1[k]) as f64 }
                    else { 0.0 };
            s += d * d;
        }
        s.sqrt()
    }
    fn union(a: ([f32; 3], [f32; 3]), b: &([f32; 3], [f32; 3])) -> ([f32; 3], [f32; 3]) {
        let mut out = a;
        for k in 0..3 {
            out.0[k] = out.0[k].min(b.0[k]);
            out.1[k] = out.1[k].max(b.1[k]);
        }
        out
    }

    // Start from the biggest part (by AABB diagonal), then absorb components
    // that overlap it or are within a few part-diagonals. Vertex count is
    // deliberately irrelevant: dense lettering cannot outvote the body.
    let main_i = comps.iter().enumerate()
        .max_by(|(_, a), (_, b)| diag(a).total_cmp(&diag(b)))
        .map(|(i, _)| i).unwrap();
    let mut kept = vec![false; comps.len()];
    kept[main_i] = true;
    let mut core = comps[main_i];
    loop {
        let mut changed = false;
        for i in 0..comps.len() {
            if kept[i] { continue; }
            let tol = 4.0 * diag(&comps[i]).max(1e-6);
            if gap(&core, &comps[i]) <= tol {
                kept[i] = true;
                core = union(core, &comps[i]);
                changed = true;
            }
        }
        if !changed { break; }
    }
    core
}

#[cfg(test)]
mod tests {
    use super::is_low_priority_name;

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
        let meshes = vec![body, lettering, outlier];
        let (mn, mx) = robust_bounds(&meshes);
        assert!((mn[0] - (-1.0)).abs() < 1e-4 && (mx[0] - 1.0).abs() < 1e-4,
                "lettering outvoted the body / outlier leaked: {mn:?}..{mx:?}");
        // Same shape as one joined mesh with disconnected lettering islands.
        let mut joined = box_mesh_at([-1.0, -1.0, -1.0], [1.0, 1.0, 1.0]);
        let base = joined.positions.len() as u32;
        joined.positions.extend_from_slice(&lettering.positions);
        joined.indices.extend(lettering.indices.iter().map(|t| [t[0] + base, t[1] + base, t[2] + base]));
        let (mn2, mx2) = robust_bounds(&[joined, outlier]);
        assert!((mn2[0] - (-1.0)).abs() < 1e-4 && (mx2[0] - 1.0).abs() < 1e-4,
                "joined-mesh components not separated: {mn2:?}..{mx2:?}");
    }
}
