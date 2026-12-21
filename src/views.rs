//! Orthographic depth views: golden-angle cameras, z-buffer raster of the mesh.
use crate::geom::Mesh;

#[derive(Clone, Copy, Debug)]
pub struct Camera {
    pub pos: [f32; 3],
    pub right: [f32; 3],
    pub up: [f32; 3],
    pub fwd: [f32; 3],
    pub scale: f32,  // metres across the frame (horizontal span)
    pub aspect: f32, // width / height of the frame; 1.0 is square
}

#[derive(Clone)]
pub struct Depth {
    pub w: usize,
    pub h: usize,
    pub z: Vec<f32>,
    pub mask: Vec<u8>,
}

/// Even sphere coverage with no mirrored pairs: az steps by the golden angle.
pub fn golden(n: usize, elev_lo: f32, elev_hi: f32) -> Vec<(f32, f32)> {
    (0..n)
        .map(|i| {
            let z = 1.0 - 2.0 * (i as f32 + 0.5) / n as f32;
            let el = (z.asin().to_degrees() + 90.0) / 180.0 * (elev_hi - elev_lo) + elev_lo;
            (((i as f32 * 137.507) % 360.0), el)
        })
        .collect()
}

/// 3x3 ring: centre looks straight down, eight cameras above the plane only.
pub fn ring(elev: f32) -> Vec<(f32, f32)> {
    vec![
        (315.0, elev), (0.0, elev), (45.0, elev),
        (270.0, elev), (0.0, 89.9), (90.0, elev),
        (225.0, elev), (180.0, elev), (135.0, elev),
    ]
}

fn norm(v: [f32; 3]) -> [f32; 3] {
    let l = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt().max(1e-9);
    [v[0] / l, v[1] / l, v[2] / l]
}
fn cross(a: [f32; 3], b: [f32; 3]) -> [f32; 3] {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
fn dot(a: [f32; 3], b: [f32; 3]) -> f32 { a[0] * b[0] + a[1] * b[1] + a[2] * b[2] }

/// Label for a camera, derived from its forward vector rather than a parallel angle list.
/// Uses the same azimuth/elevation convention as `camera()`: `fwd` points at the subject,
/// so the camera sits along `-fwd`.
pub fn camera_label(fwd: [f32; 3]) -> String {
    let l = (fwd[0] * fwd[0] + fwd[1] * fwd[1] + fwd[2] * fwd[2]).sqrt().max(1e-9);
    let (dx, dy, dz) = (-fwd[0] / l, -fwd[1] / l, -fwd[2] / l);
    let el = dy.clamp(-1.0, 1.0).asin().to_degrees();
    let mut az = dz.atan2(dx).to_degrees();
    if az < 0.0 { az += 360.0; }
    if el >= 89.0 { return "TOP-DOWN".to_string(); }
    let el_r = if el.abs() < 0.5 { 0.0 } else { el };
    let az_r = if az < 0.5 || az >= 359.5 { 0.0 } else { az };
    format!("AZ {:.0} EL {:+.0}", az_r, el_r)
}

pub fn camera(az_deg: f32, el_deg: f32, center: [f32; 3], dist: f32, scale: f32) -> Camera {
    let (a, e) = (az_deg.to_radians(), el_deg.to_radians());
    // glTF is Y-up: elevation runs in Y, azimuth in the XZ plane
    let dir = [e.cos() * a.cos(), e.sin(), e.cos() * a.sin()];
    let pos = [center[0] + dir[0] * dist, center[1] + dir[1] * dist, center[2] + dir[2] * dist];
    let fwd = norm([-dir[0], -dir[1], -dir[2]]);
    let world_up = if fwd[1].abs() > 0.99 { [0.0, 0.0, 1.0] } else { [0.0, 1.0, 0.0] };
    let right = norm(cross(fwd, world_up));
    let up = cross(right, fwd);
    Camera { pos, right, up, fwd, scale, aspect: 1.0 }
}

/// Camera with an explicit aspect ratio (width / height). Constructors that do
/// not name an aspect remain square for sheet/bake compatibility.
pub fn camera_aspect(az_deg: f32, el_deg: f32, center: [f32; 3], dist: f32, scale: f32, aspect: f32) -> Camera {
    let mut c = camera(az_deg, el_deg, center, dist, scale);
    c.aspect = if aspect.is_finite() && aspect > 0.0 { aspect } else { 1.0 };
    c
}

impl Camera {
    pub fn project(&self, p: [f32; 3]) -> (f32, f32, f32) {
        let d = [p[0] - self.pos[0], p[1] - self.pos[1], p[2] - self.pos[2]];
        (dot(d, self.right), dot(d, self.up), dot(d, self.fwd))
    }

    /// Project a world point to frame-relative (u, v) in metres. The vertical
    /// span is `scale / aspect`; with aspect = 1 this is the old square mapping.
    pub fn uv(&self, x: f32, y: f32) -> (f32, f32) {
        let a = if self.aspect.is_finite() && self.aspect > 0.0 { self.aspect } else { 1.0 };
        (0.5 + x / self.scale, 0.5 + y * a / self.scale)
    }
}

/// Nearest-surface z per pixel, plus a coverage mask.
pub fn render(meshes: &[Mesh], cam: &Camera, size: usize) -> Depth {
    render_rect(meshes, cam, size, size)
}

/// Rectangular render: width x height pixels, using the camera's declared aspect.
pub fn render_rect(meshes: &[Mesh], cam: &Camera, w: usize, h: usize) -> Depth {
    let mut z = vec![f32::INFINITY; w * h];
    let mut mask = vec![0u8; w * h];
    let (sw, sh) = (w as f32, h as f32);
    let to_px = |x: f32, y: f32| -> (f32, f32) {
        let (u, v) = cam.uv(x, y);
        (u * sw, (1.0 - v) * sh)
    };
    for m in meshes {
        for (a, b, c) in m.triangles() {
            let (ax, ay, az) = cam.project(a);
            let (bx, by, bz) = cam.project(b);
            let (cx, cy, cz) = cam.project(c);
            let (ax, ay) = to_px(ax, ay);
            let (bx, by) = to_px(bx, by);
            let (cx, cy) = to_px(cx, cy);
            let minx = ax.min(bx).min(cx).floor().max(0.0) as i32;
            let maxx = ax.max(bx).max(cx).ceil().min(sw - 1.0) as i32;
            let miny = ay.min(by).min(cy).floor().max(0.0) as i32;
            let maxy = ay.max(by).max(cy).ceil().min(sh - 1.0) as i32;
            let den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
            if den.abs() < 1e-9 { continue; }
            for py in miny..=maxy {
                for px in minx..=maxx {
                    let (fx, fy) = (px as f32 + 0.5, py as f32 + 0.5);
                    let w0 = ((by - cy) * (fx - cx) + (cx - bx) * (fy - cy)) / den;
                    let w1 = ((cy - ay) * (fx - cx) + (ax - cx) * (fy - cy)) / den;
                    let w2 = 1.0 - w0 - w1;
                    if w0 < -1e-4 || w1 < -1e-4 || w2 < -1e-4 { continue; }
                    let zi = w0 * az + w1 * bz + w2 * cz;
                    let idx = py as usize * w + px as usize;
                    if zi < z[idx] { z[idx] = zi; mask[idx] = 1; }
                }
            }
        }
    }
    Depth { w, h, z, mask }
}

impl Depth {
    /// near = 1.0, background = 0.0, normalised over the covered pixels only.
    pub fn normalised(&self) -> Vec<f32> {
        let (mut lo, mut hi) = (f32::INFINITY, f32::NEG_INFINITY);
        for i in 0..self.z.len() {
            if self.mask[i] == 1 {
                lo = lo.min(self.z[i]);
                hi = hi.max(self.z[i]);
            }
        }
        self.normalised_range(lo, hi)
    }

    /// Near = 1.0, far = 0.0 over an explicit [lo, hi] depth range. `run`/`views`
    /// use the camera's FULL MESH depth span (see `z_range`): normalising over the
    /// visible pixels alone maps a view's farthest visible surface to 0, which is
    /// also the background value. Side-on views of the chair put the recessed
    /// stand column at the far end of the visible span, so it vanished into black
    /// on the depth sheet (th-e48).
    pub fn normalised_range(&self, lo: f32, hi: f32) -> Vec<f32> {
        if !lo.is_finite() || !hi.is_finite() || hi - lo < 1e-6 { return vec![0.0; self.z.len()]; }
        (0..self.z.len())
            .map(|i| if self.mask[i] == 1 { ((hi - self.z[i]) / (hi - lo)).clamp(0.0, 1.0) } else { 0.0 })
            .collect()
    }
}

/// Depth span of the whole mesh through this camera: min/max z over all vertices.
/// Orthographic projection is linear, so every triangle lies inside this span.
pub fn z_range(meshes: &[Mesh], cam: &Camera) -> (f32, f32) {
    let (mut lo, mut hi) = (f32::INFINITY, f32::NEG_INFINITY);
    for m in meshes {
        for p in &m.positions {
            let (_, _, z) = cam.project(*p);
            lo = lo.min(z);
            hi = hi.max(z);
        }
    }
    (lo, hi)
}

/// Tile views row-major into one sheet. (Labels are added by the caller.)
pub fn sheet(views: &[Vec<f32>], size: usize, cols: usize) -> (Vec<u8>, usize, usize) {
    let rows = (views.len() + cols - 1) / cols;
    let (w, h) = (cols * size, rows * size);
    let mut out = vec![0u8; w * h];
    for (i, v) in views.iter().enumerate() {
        let (ox, oy) = ((i % cols) * size, (i / cols) * size);
        for y in 0..size {
            for x in 0..size {
                out[(oy + y) * w + ox + x] = (v[y * size + x].clamp(0.0, 1.0) * 255.0) as u8;
            }
        }
    }
    (out, w, h)
}

/// Colour raster of the textured mesh from one camera, sampling an RGB atlas.
pub fn render_colour(meshes: &[Mesh], cam: &Camera, size: usize, atlas: &[u8], an: usize) -> (Vec<u8>, Vec<u8>) {
    let mut z = vec![f32::INFINITY; size * size];
    let mut mask = vec![0u8; size * size];
    let mut rgb = vec![0u8; size * size * 3];
    let s = size as f32;
    let to_px = |x: f32, y: f32| -> (f32, f32) { let (u, v) = cam.uv(x, y); (u * s, (1.0 - v) * s) };
    for m in meshes {
        let uvs = m.tri_uvs();
        for (tri, uv) in m.triangles().zip(uvs) {
            let (a, b, c) = tri;
            let (ax, ay, az) = cam.project(a);
            let (bx, by, bz) = cam.project(b);
            let (cx, cy, cz) = cam.project(c);
            let (ax, ay) = to_px(ax, ay);
            let (bx, by) = to_px(bx, by);
            let (cx, cy) = to_px(cx, cy);
            let (uv0, uv1, uv2) = uv;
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
                    let zi = w0 * az + w1 * bz + w2 * cz;
                    let idx = py as usize * size + px as usize;
                    if zi < z[idx] {
                        z[idx] = zi; mask[idx] = 1;
                        let u = w0 * uv0[0] + w1 * uv1[0] + w2 * uv2[0];
                        let v = w0 * uv0[1] + w1 * uv1[1] + w2 * uv2[1];
                        let tx = ((u.clamp(0.0, 0.999) * an as f32) as usize).min(an - 1);
                        // The atlas is indexed top-down: bake's texels() puts uv v at row
                        // v*a. Sampling at (1-v) was the opposite convention (th-1er:
                        // corr 0.13 -> 0.93 with the flip taken out).
                        let ty = ((v.clamp(0.0, 0.999) * an as f32) as usize).min(an - 1);
                        let o = (ty * an + tx) * 3;
                        let d = idx * 3;
                        rgb[d] = atlas[o]; rgb[d + 1] = atlas[o + 1]; rgb[d + 2] = atlas[o + 2];
                    }
                }
            }
        }
    }
    (rgb, mask)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn depth_range_keeps_far_visible_surfaces_off_background() {
        // A far surface (z=2.14) inside a full-mesh span of 1.95..2.45 must stay
        // clearly above the 0 background (it is the chair stand in side views).
        let d = Depth { w: 2, h: 1, z: vec![1.95, 2.14], mask: vec![1, 1] };
        let vis_only = d.normalised();
        assert!((vis_only[1] - 0.0).abs() < 1e-6, "visible-only range maps far to 0");
        let full = d.normalised_range(1.95, 2.45);
        assert!((full[0] - 1.0).abs() < 1e-6);
        assert!(full[1] > 0.5, "stand must not vanish into black: {}", full[1]);
        let bg = Depth { w: 2, h: 1, z: vec![2.2, 0.0], mask: vec![1, 0] };
        assert_eq!(bg.normalised_range(1.95, 2.45)[1], 0.0, "background stays 0");
    }

    #[test]
    fn label_matches_camera_angles() {
        let origin = [0.0, 0.0, 0.0];
        for (az, el) in [(0.0, 0.0), (90.0, 0.0), (180.0, 0.0), (270.0, 0.0),
                         (45.0, 35.0), (315.0, -35.0), (225.0, 47.0), (359.0, 10.0)] {
            let c = camera(az, el, origin, 10.0, 1.0);
            let want = format!("AZ {:.0} EL {:+.0}", az, el);
            assert_eq!(camera_label(c.fwd), want, "az={az} el={el}");
        }
    }

    #[test]
    fn label_uses_manifest_forward_vector_not_golden_list() {
        // Axial set + oblique, as selected into cams.json.
        let origin = [0.0, 0.0, 0.0];
        let cams = [
            (0.0, 0.0), (90.0, 0.0), (180.0, 0.0), (270.0, 0.0),
            (45.0, 30.0), (135.0, -20.0), (225.0, 45.0), (315.0, 60.0),
        ];
        let got: Vec<String> = cams.iter()
            .map(|&(az, el)| camera_label(camera(az, el, origin, 10.0, 1.0).fwd))
            .collect();
        let want: Vec<String> = cams.iter()
            .map(|&(az, el)| format!("AZ {:.0} EL {:+.0}", az, el))
            .collect();
        assert_eq!(got, want);
        assert_ne!(got[0], camera_label(camera(0.0, 70.0, origin, 10.0, 1.0).fwd));
    }

    #[test]
    fn top_down_and_azimuth_wrap() {
        let top = camera(12.0, 89.9, [0.0; 3], 10.0, 1.0);
        assert_eq!(camera_label(top.fwd), "TOP-DOWN");
        let wrap = camera(359.8, 0.0, [0.0; 3], 10.0, 1.0);
        assert_eq!(camera_label(wrap.fwd), "AZ 0 EL +0");
        let level_neg_zero = camera(0.0, -0.0, [0.0; 3], 10.0, 1.0);
        assert_eq!(camera_label(level_neg_zero.fwd), "AZ 0 EL +0");
    }
}
