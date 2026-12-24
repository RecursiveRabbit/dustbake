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

/// Bounds of the dense core of the model. A stray part far from the rest (an aerial
/// model with an outlier, a forgotten helper object) inflates the plain bbox so much
/// that the object itself covers 0% of the frame ("object out of frame").
pub fn robust_bounds(meshes: &[Mesh]) -> ([f32; 3], [f32; 3]) {
    let mut pts: Vec<[f32; 3]> = Vec::new();
    let total: usize = meshes.iter().map(|m| m.positions.len()).sum();
    let stride = (total / 200_000).max(1);
    for m in meshes {
        for (i, p) in m.positions.iter().enumerate() {
            if i % stride == 0 { pts.push(*p); }
        }
    }
    if pts.len() < 16 { return bounds(meshes); }
    let mut med = [0f32; 3];
    for a in 0..3 {
        let mut v: Vec<f32> = pts.iter().map(|p| p[a]).collect();
        v.sort_by(|x, y| x.total_cmp(y));
        med[a] = v[v.len() / 2];
    }
    let mut d: Vec<f32> = pts.iter().map(|p| ((p[0]-med[0]).powi(2)+(p[1]-med[1]).powi(2)+(p[2]-med[2]).powi(2)).sqrt()).collect();
    d.sort_by(|x, y| x.total_cmp(y));
    let md = d[d.len() / 2];
    if !(md > 0.0) { return bounds(meshes); }
    let keep_r = md * 8.0;
    let mut mn = [f32::INFINITY; 3];
    let mut mx = [f32::NEG_INFINITY; 3];
    let mut kept = 0usize;
    for p in &pts {
        let dist = ((p[0]-med[0]).powi(2)+(p[1]-med[1]).powi(2)+(p[2]-med[2]).powi(2)).sqrt();
        if dist > keep_r { continue; }
        kept += 1;
        for a in 0..3 { mn[a] = mn[a].min(p[a]); mx[a] = mx[a].max(p[a]); }
    }
    if kept < 8 { return bounds(meshes); }
    (mn, mx)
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
}
