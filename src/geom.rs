//! GLB loading: every primitive becomes a triangle list with its own UVs.
use anyhow::{Context, Result};
use gltf::mesh::Mode;

#[derive(Clone, Debug, Default)]
pub struct Mesh {
    pub name: String,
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
                    Some(t) => t.into_f32().map(|uv| [uv[0], 1.0 - uv[1]]).collect(),
                    None => vec![[0.0, 0.0]; positions.len()],
                };
                let mut indices: Vec<[u32; 3]> = match reader.read_indices() {
                    Some(i) => i.into_u32().collect::<Vec<u32>>().chunks(3).map(|c| [c[0], c[1], c[2]]).collect(),
                    None => (0..positions.len() as u32).collect::<Vec<u32>>().chunks(3).map(|c| [c[0], c[1], c[2]]).collect(),
                };
                indices.retain(|t| (t[0] as usize) < positions.len() && (t[1] as usize) < positions.len() && (t[2] as usize) < positions.len());
                out.push(Mesh {
                    name: mesh.name().unwrap_or("part").to_string(),
                    positions,
                    uvs,
                    normals,
                    indices,
                });
            }
        }
    }
    pack_uvs(&mut out);
    Ok(out)
}

/// sculta unwraps each part into its own 0..1 chart. Overlapping charts make the atlas a
/// composite, so pack every part into its own slot of one shared atlas.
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
