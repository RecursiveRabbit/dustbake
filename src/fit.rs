//! Scale-independent camera fitting (dustbake issue #1 / failure class A).
//!
//! One code path frames a 0.1 m mug and a 10^6 m planet: project the object's
//! robust bounding box into each camera's right/up axes, then set the ortho
//! span so the projected bbox fills the frame with a declared margin. There is
//! no absolute distance or clip plane in the fit itself; callers derive those
//! from the same bbox.
//!
//! The default aspect policy is written here, not baked into a camera list:
//! side views of a non-cubic object get 2:1, front/back (end-on) views get 1:1;
//! near-cubic objects stay 1:1 in every direction.

use crate::geom::{self, Mesh};
use crate::views::{self, Camera};

#[derive(Clone, Copy, Debug)]
pub struct Bbox {
    pub min: [f32; 3],
    pub max: [f32; 3],
}

impl Bbox {
    pub fn center(&self) -> [f32; 3] {
        [(self.min[0] + self.max[0]) * 0.5,
         (self.min[1] + self.max[1]) * 0.5,
         (self.min[2] + self.max[2]) * 0.5]
    }
    pub fn size(&self) -> f32 {
        (self.max[0] - self.min[0])
            .max(self.max[1] - self.min[1])
            .max(self.max[2] - self.min[2])
    }
    pub fn extents(&self) -> [f32; 3] {
        [self.max[0] - self.min[0], self.max[1] - self.min[1], self.max[2] - self.min[2]]
    }
    /// Axis with the largest bbox extent and its extent vs the smallest.
    pub fn longest_axis(&self) -> (usize, f32, f32) {
        let e = self.extents();
        let mut ax = 0usize;
        if e[1] > e[ax] { ax = 1; }
        if e[2] > e[ax] { ax = 2; }
        let lo = e[0].min(e[1]).min(e[2]);
        (ax, e[ax], lo)
    }
}

#[derive(Clone, Debug)]
pub struct Fit {
    pub bbox: Bbox,
    pub margin: f32,
    pub aspect: f32,
    pub width_m: f32,
    pub height_m: f32,
    pub projected_x_m: f32,
    pub projected_y_m: f32,
    /// Fraction of the frame covered by the projected bbox (area, 0..1).
    pub fill: f32,
}

pub fn robust_bbox(meshes: &[Mesh]) -> Bbox {
    let (mn, mx) = geom::robust_bounds(meshes);
    Bbox { min: mn, max: mx }
}

pub fn raw_bbox(meshes: &[Mesh]) -> Bbox {
    let (mn, mx) = geom::bounds(meshes);
    Bbox { min: mn, max: mx }
}

/// Default per-camera aspect policy (issue #1): side views 2:1, end-on
/// (front/back) 1:1; near-cubic assets keep 1:1 so square views do not crop
/// labels or waste space. `fwd` points from the camera toward the subject.
pub fn aspect_policy(fwd: [f32; 3], bbox: &Bbox) -> f32 {
    let (ax, long, short) = bbox.longest_axis();
    if short <= 0.0 || long / short < 1.25 {
        return 1.0; // near-cubic: no meaningful side/end distinction
    }
    let along = fwd[ax].abs();
    let l = (fwd[0] * fwd[0] + fwd[1] * fwd[1] + fwd[2] * fwd[2]).sqrt().max(1e-9);
    let along = along / l;
    if along >= 0.5 { 1.0 } else { 2.0 }
}

pub const ASPECT_POLICY: &str = "side 2:1, front/back 1:1, near-cubic 1:1";

/// Fit one camera to the object's robust bbox.
///
/// `margin` is the linear breathing room (1.10 = 10 %); `aspect` is width/height.
/// The returned camera's `scale` is the horizontal world span of the frame.
pub fn fit_camera(meshes: &[Mesh], az: f32, el: f32, bbox: &Bbox, margin: f32, aspect: f32) -> (Camera, Fit) {
    let center = bbox.center();
    let size = bbox.size();
    let size_safe = if size.is_finite() && size > 0.0 { size } else { 1.0 };
    let margin = if margin.is_finite() && margin >= 1.0 { margin } else { 1.15 };
    let aspect = if aspect.is_finite() && aspect > 0.0 { aspect } else { 1.0 };
    let dist = size_safe * 4.0;

    // Direction only: the base camera's scale is irrelevant for projection.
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
        // Degenerate/empty point set: fall back to the bbox itself in camera space.
        let (ex, ey) = (size_safe.max(1e-6), size_safe.max(1e-6));
        x0 = -ex * 0.5; x1 = ex * 0.5; y0 = -ey * 0.5; y1 = ey * 0.5;
    }
    let dx = (x1 - x0).max(1e-6);
    let dy = (y1 - y0).max(1e-6);
    let width_m = dx.max(dy * aspect) * margin;
    let height_m = width_m / aspect;
    // Centre on the PROJECTED outline midpoint, not the 3-D bbox centre: a diagonal
    // view of an asymmetric object (the LastToll ship) puts the projected bounds
    // off-centre, so centring on the 3-D centre leaves views up to 53 px off and can
    // cut off the extreme geometry (Claude review, 2026-12-21). right/up depend only
    // on the view direction, so shifting the camera centre by (right*cx + up*cy)
    // moves the projected outline midpoint onto the frame centre.
    let cx = 0.5 * (x0 + x1);
    let cy = 0.5 * (y0 + y1);
    let center = [
        center[0] + base.right[0] * cx + base.up[0] * cy,
        center[1] + base.right[1] * cx + base.up[1] * cy,
        center[2] + base.right[2] * cx + base.up[2] * cy,
    ];
    let cam = views::camera_aspect(az, el, center, dist, width_m, aspect);
    let fill = (dx * dy / (width_m * height_m)).clamp(0.0, 1.0);
    let fit = Fit {
        bbox: *bbox, margin, aspect, width_m, height_m,
        projected_x_m: dx, projected_y_m: dy, fill,
    };
    (cam, fit)
}

/// Frame a direction and choose the aspect policy from the same bbox.
pub fn fit_camera_with_policy(meshes: &[Mesh], az: f32, el: f32, bbox: &Bbox, margin: f32) -> (Camera, Fit) {
    let base = views::camera(az, el, bbox.center(), bbox.size().max(1.0) * 4.0, 1.0);
    let aspect = aspect_policy(base.fwd, bbox);
    fit_camera(meshes, az, el, bbox, margin, aspect)
}

/// Re-frame an existing camera direction to the bbox with a new aspect/margin.
/// Used for per-view evidence and finish views; the direction/position stay as
/// the caller set them, only the ortho span/aspect changes.
pub fn refit_camera(meshes: &[Mesh], base: &Camera, bbox: &Bbox, margin: f32, aspect: f32) -> (Camera, Fit) {
    let size = bbox.size();
    let size_safe = if size.is_finite() && size > 0.0 { size } else { 1.0 };
    let margin = if margin.is_finite() && margin >= 1.0 { margin } else { 1.15 };
    let aspect = if aspect.is_finite() && aspect > 0.0 { aspect } else { 1.0 };
    let eps = size_safe * 1e-4 + 1e-12;
    let (mut x0, mut x1) = (f32::INFINITY, f32::NEG_INFINITY);
    let (mut y0, mut y1) = (f32::INFINITY, f32::NEG_INFINITY);
    let mut n = 0usize;
    for m in meshes {
        for p in &m.positions {
            if p[0] < bbox.min[0] - eps || p[0] > bbox.max[0] + eps
                || p[1] < bbox.min[1] - eps || p[1] > bbox.max[1] + eps
                || p[2] < bbox.min[2] - eps || p[2] > bbox.max[2] + eps { continue; }
            let (x, y, _) = base.project(*p);
            x0 = x0.min(x); x1 = x1.max(x); y0 = y0.min(y); y1 = y1.max(y);
            n += 1;
        }
    }
    if n == 0 {
        let e = size_safe.max(1e-6) * 0.5;
        x0 = -e; x1 = e; y0 = -e; y1 = e;
    }
    let dx = (x1 - x0).max(1e-6);
    let dy = (y1 - y0).max(1e-6);
    let width_m = dx.max(dy * aspect) * margin;
    let height_m = width_m / aspect;
    let mut cam = *base;
    cam.scale = width_m;
    cam.aspect = aspect;
    let fill = (dx * dy / (width_m * height_m)).clamp(0.0, 1.0);
    (cam, Fit { bbox: *bbox, margin, aspect, width_m, height_m,
                projected_x_m: dx, projected_y_m: dy, fill })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn box_mesh(size: f32, offset: [f32; 3]) -> Mesh {
        let h = size * 0.5;
        let (sx, sy, sz) = (h, h * 0.35, h * 0.45);
        let positions = vec![
            [offset[0]-sx, offset[1]-sy, offset[2]-sz], [offset[0]+sx, offset[1]-sy, offset[2]-sz],
            [offset[0]+sx, offset[1]+sy, offset[2]-sz], [offset[0]-sx, offset[1]+sy, offset[2]-sz],
            [offset[0]-sx, offset[1]-sy, offset[2]+sz], [offset[0]+sx, offset[1]-sy, offset[2]+sz],
            [offset[0]+sx, offset[1]+sy, offset[2]+sz], [offset[0]-sx, offset[1]+sy, offset[2]+sz],
        ];
        let uvs = vec![[0.0, 0.0]; 8];
        let indices = vec![
            [0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7],
            [0, 1, 5], [0, 5, 4], [2, 3, 7], [2, 7, 6],
            [1, 2, 6], [1, 6, 5], [0, 4, 7], [0, 7, 3],
        ];
        Mesh { name: "box".into(), low_priority: false, positions, uvs, normals: Vec::new(), indices }
    }

    #[test]
    fn fit_is_scale_independent_from_mug_to_planet() {
        // Same shape at 0.1 m, 11.8 m, 1e3 m and 1e6 m: fitted coverage must agree
        // and stay inside the 10-90 % band required by issue #1.
        let angles = [(0.0f32, 0.0f32), (90.0, 0.0), (180.0, 0.0), (270.0, 0.0), (45.0, 35.0)];
        let scales = [0.1f32, 11.8, 1_000.0, 1_000_000.0];
        let mut by_scale: Vec<Vec<f32>> = Vec::new();
        for &s in &scales {
            let m = vec![box_mesh(s, [0.0; 3])];
            let b = robust_bbox(&m);
            assert!((b.size() - s).abs() <= s * 1e-4, "bbox for {s}");
            let mut local = Vec::new();
            for (az, el) in angles {
                let (cam, fit) = fit_camera_with_policy(&m, az, el, &b, 1.15);
                assert!(cam.scale.is_finite() && cam.scale > 0.0, "scale at {s}");
                assert!(fit.margin == 1.15);
                assert!(fit.fill >= 0.10 && fit.fill <= 0.90, "fit fill {} at scale {s}", fit.fill);
                let (w, h) = ((64.0 * cam.aspect) as usize, 64usize);
                let d = views::render_rect(&m, &cam, w, h);
                let cov = d.mask.iter().filter(|x| **x == 1).count() as f32 / d.mask.len() as f32;
                assert!(cov >= 0.10 && cov <= 0.90, "coverage {cov} at scale {s} az {az} el {el}");
                local.push(cov);
            }
            by_scale.push(local);
        }
        for ai in 0..angles.len() {
            let vals: Vec<f32> = by_scale.iter().map(|v| v[ai]).collect();
            for w in vals.windows(2) {
                assert!((w[1] - w[0]).abs() < 0.03, "coverage varies by scale for angle {ai}: {vals:?}");
            }
        }
    }

    #[test]
    fn aspect_policy_side_is_two_to_one_front_is_one_to_one() {
        let m = vec![box_mesh(11.8, [0.0; 3])]; // long axis = X
        let b = robust_bbox(&m);
        let side = views::camera(90.0, 0.0, b.center(), 1.0, 1.0);
        let front = views::camera(0.0, 0.0, b.center(), 1.0, 1.0);
        assert_eq!(aspect_policy(side.fwd, &b), 2.0);
        assert_eq!(aspect_policy(front.fwd, &b), 1.0);
        // A cube is square from every side.
        let cube = vec![box_mesh(1.0, [0.0; 3])];
        let cb = Bbox { min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] };
        assert_eq!(aspect_policy(side.fwd, &cb), 1.0);
        let _ = cube;
    }

    #[test]
    fn fit_centres_the_projected_outline_not_the_3d_bbox() {
        // A long thin object seen diagonally: the projected outline's midpoint must sit
        // at the frame centre (Claude review 2026-12-21: views sat up to 53 px off).
        let m = vec![box_mesh(11.8, [0.0; 3])];
        let b = robust_bbox(&m);
        for (az, el) in [(45.0f32, 25.0f32), (30.0, -20.0), (75.0, 40.0)] {
            let (cam, _) = fit_camera(&m, az, el, &b, 1.15, 1.0);
            let mut x0 = f32::INFINITY; let mut x1 = f32::NEG_INFINITY;
            let mut y0 = f32::INFINITY; let mut y1 = f32::NEG_INFINITY;
            for mesh in &m {
                for p in &mesh.positions {
                    let (x, y, _) = cam.project(*p);
                    x0 = x0.min(x); x1 = x1.max(x); y0 = y0.min(y); y1 = y1.max(y);
                }
            }
            assert!(((x0 + x1) * 0.5).abs() < 1e-3, "x midpoint {} az {az} el {el}", (x0 + x1) * 0.5);
            assert!(((y0 + y1) * 0.5).abs() < 1e-3, "y midpoint {} az {az} el {el}", (y0 + y1) * 0.5);
            // and the outline must fit inside the frame
            let half_w = cam.scale * 0.5;
            let half_h = cam.scale / cam.aspect * 0.5;
            assert!(x1 - x0 <= 2.0 * half_w + 1e-4 && y1 - y0 <= 2.0 * half_h + 1e-4);
        }
    }

    #[test]
    fn rectangular_render_honours_aspect() {
        let m = vec![box_mesh(2.0, [0.0; 3])];
        let b = robust_bbox(&m);
        let (cam, _) = fit_camera(&m, 90.0, 0.0, &b, 1.15, 2.0);
        let d = views::render_rect(&m, &cam, 128, 64);
        assert_eq!((d.w, d.h), (128, 64));
        assert_eq!(d.z.len(), 128 * 64);
        assert!(d.mask.iter().any(|x| *x == 1));
        assert!(d.mask.iter().any(|x| *x == 0));
    }

    #[test]
    fn off_origin_object_is_still_framed() {
        // A tiny object far from the world origin (numerical cancellation check).
        let m = vec![box_mesh(0.2, [1_000_000.0, 500_000.0, -250_000.0])];
        let b = robust_bbox(&m);
        let (cam, _) = fit_camera_with_policy(&m, 35.0, 20.0, &b, 1.15);
        let d = views::render_rect(&m, &cam, 96, (96.0 / cam.aspect) as usize);
        let cov = d.mask.iter().filter(|x| **x == 1).count() as f32 / d.mask.len() as f32;
        assert!(cov >= 0.10 && cov <= 0.90, "off-origin coverage {cov}");
    }
}
