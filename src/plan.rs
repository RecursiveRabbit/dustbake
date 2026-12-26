//! Camera planning without any generation: analytic visibility + greedy set cover.
//! (2026-12-26, #1351: no behaviour change — a comment-only src touch to exercise the
//! deploy's auto-stage of a src-change candidate; see deploy/deploy.sh.)
use crate::geom::Mesh;
use crate::views::{self, Camera};

#[derive(Clone, Copy, Debug)]
pub struct Face {
    pub c: [f32; 3],
    pub n: [f32; 3],
}

pub fn faces(meshes: &[Mesh]) -> Vec<Face> {
    let mut out = Vec::new();
    for m in meshes {
        for (a, b, c) in m.triangles() {
            let u = [b[0] - a[0], b[1] - a[1], b[2] - a[2]];
            let v = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
            let mut n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]];
            let l = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]).sqrt().max(1e-9);
            n = [n[0] / l, n[1] / l, n[2] / l];
            out.push(Face {
                c: [(a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0, (a[2] + b[2] + c[2]) / 3.0],
                n,
            });
        }
    }
    out
}

/// Which faces does this camera see? Facing test plus a z-buffer test at low res.
pub fn visible(meshes: &[Mesh], faces: &[Face], cam: &Camera, res: usize, tol: f32) -> Vec<bool> {
    let d = views::render(meshes, cam, res);
    faces
        .iter()
        .map(|f| {
            let v = [cam.pos[0] - f.c[0], cam.pos[1] - f.c[1], cam.pos[2] - f.c[2]];
            let vl = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt().max(1e-9);
            let dot = (f.n[0] * v[0] + f.n[1] * v[1] + f.n[2] * v[2]) / vl;
            if dot < 0.15 { return false; }
            let (x, y, z) = cam.project(f.c);
            let (u, vv) = cam.uv(x, y);
            if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&vv) { return false; }
            let px = ((u * res as f32) as usize).min(res - 1);
            let py = (((1.0 - vv) * res as f32) as usize).min(res - 1);
            let i = py * res + px;
            d.mask[i] == 1 && z <= d.z[i] + tol
        })
        .collect()
}

pub struct Plan {
    pub cams: Vec<(f32, f32)>,
    pub coverage: Vec<u32>,
    pub unreachable: usize,
}

/// Greedy set cover over a candidate grid: fewest cameras that see every face.
pub fn greedy(meshes: &[Mesh], centre: [f32; 3], size: f32, max_cams: usize, min_sep: f32, forced: &[(f32, f32)]) -> (Vec<(f32, f32)>, usize) {
    let fs = faces(meshes);
    let mut cands = Vec::new();
    for az in (0..360).step_by(30) {
        for el in [-60.0f32, -30.0, 0.0, 30.0, 60.0, 80.0] {
            cands.push((az as f32, el));
        }
    }
    let cams: Vec<Camera> = cands
        .iter()
        .map(|(az, el)| views::camera(*az, *el, centre, size * 4.0, size * 1.08))
        .collect();
    let vis: Vec<Vec<bool>> = cams.iter().map(|c| visible(meshes, &fs, c, 128, 0.02 * size)).collect();
    let mut covered = vec![false; fs.len()];
    let mut chosen: Vec<usize> = Vec::new();
    // caller-named cameras come first and cannot be argued with
    let mut out: Vec<(f32, f32)> = Vec::new();
    for (az, el) in forced {
        let c = views::camera(*az, *el, centre, size * 4.0, size * 1.08);
        for (cv, s) in covered.iter_mut().zip(visible(meshes, &fs, &c, 128, 0.02 * size)) { *cv |= s; }
        out.push((*az, *el));
    }
    loop {
        let mut best = None;
        let mut best_gain = 0;
        for (i, v) in vis.iter().enumerate() {
            if chosen.contains(&i) { continue; }
            let far_enough = chosen.iter().all(|&j| {
                let (a1, e1) = cands[i];
                let (a2, e2) = cands[j];
                let da = ((a1 - a2 + 180.0).rem_euclid(360.0) - 180.0).abs();
                (da * da + (e1 - e2) * (e1 - e2)).sqrt() >= min_sep
            });
            if !far_enough { continue; }
            let gain = v.iter().zip(&covered).filter(|(s, c)| **s && !**c).count();
            if gain > best_gain { best_gain = gain; best = Some(i); }
        }
        match best {
            Some(i) if chosen.len() < max_cams => {
                chosen.push(i);
                for (c, s) in covered.iter_mut().zip(&vis[i]) { *c |= *s; }
            }
            _ => break,
        }
    }
    let unreachable = covered.iter().filter(|c| !**c).count();
    out.extend(chosen.iter().map(|&i| cands[i]));
    (out, unreachable)
}
