//! Camera-space normal maps, encoded the way control adapters expect: rgb = 0.5 + 0.5*n.
use crate::geom::Mesh;
use crate::views::Camera;

pub fn render(meshes: &[Mesh], cam: &Camera, size: usize) -> Vec<u8> {
    let bg = [128u8, 128u8, 255u8];
    let mut out = vec![bg; size * size].concat();
    let s = size as f32;
    for m in meshes {
        for (i, t) in m.indices.iter().enumerate() {
            let (p0, p1, p2) = (
                m.positions[t[0] as usize],
                m.positions[t[1] as usize],
                m.positions[t[2] as usize],
            );
            let n_at = |k: usize| -> [f32; 3] {
                if m.normals.len() == m.positions.len() { m.normals[k] } else { [0.0, 0.0, 1.0] }
            };
            let (n0, n1, n2) = (n_at(t[0] as usize), n_at(t[1] as usize), n_at(t[2] as usize));
            let proj = |p: [f32; 3]| {
                let (x, y, z) = cam.project(p);
                ((0.5 + x / cam.scale) * s, (0.5 - y / cam.scale) * s, z)
            };
            let (ax, ay, az) = proj(p0);
            let (bx, by, bz) = proj(p1);
            let (cx, cy, cz) = proj(p2);
            let minx = ax.min(bx).min(cx).floor().max(0.0) as i32;
            let maxx = ax.max(bx).max(cx).ceil().min(s - 1.0) as i32;
            let miny = ay.min(by).min(cy).floor().max(0.0) as i32;
            let maxy = ay.max(by).max(cy).ceil().min(s - 1.0) as i32;
            let den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
            if den.abs() < 1e-9 { continue; }
            for py in miny..=maxy {
                for px in minx..=maxx {
                    let (fx, fy) = (px as f32 + 0.5, py as f32 + 0.5);
                    let w0 = ((by - cy) * (fx - cx) + (cx - bx) * (fy - cy)) / den;
                    let w1 = ((cy - ay) * (fx - cx) + (ax - cx) * (fy - cy)) / den;
                    let w2 = 1.0 - w0 - w1;
                    if w0 < -1e-4 || w1 < -1e-4 || w2 < -1e-4 { continue; }
                    let z = w0 * az + w1 * bz + w2 * cz;
                    let _ = z;
                    let n = [
                        w0 * n0[0] + w1 * n1[0] + w2 * n2[0],
                        w0 * n0[1] + w1 * n1[1] + w2 * n2[1],
                        w0 * n0[2] + w1 * n1[2] + w2 * n2[2],
                    ];
                    let vx = n[0] * cam.right[0] + n[1] * cam.right[1] + n[2] * cam.right[2];
                    let vy = n[0] * cam.up[0] + n[1] * cam.up[1] + n[2] * cam.up[2];
                    let vz = n[0] * cam.fwd[0] + n[1] * cam.fwd[1] + n[2] * cam.fwd[2];
                    let o = (py as usize * size + px as usize) * 3;
                    out[o] = ((0.5 + 0.5 * vx).clamp(0.0, 1.0) * 255.0) as u8;
                    out[o + 1] = ((0.5 + 0.5 * -vy).clamp(0.0, 1.0) * 255.0) as u8;
                    out[o + 2] = ((0.5 + 0.5 * -vz).clamp(0.0, 1.0) * 255.0) as u8;
                    let _ = i;
                }
            }
        }
    }
    out
}
