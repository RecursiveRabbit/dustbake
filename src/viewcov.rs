//! Coverage-driven extra views (th-e48 Chair Line, #1233).
//!
//! A golden rig can be numerically complete and still leave one face half in
//! shadow: a face is mostly seen by a camera that sees it well, but an occluder
//! (chair armrest, flange, lip) cuts that camera off from part of the face. The
//! remainder is visible only from a grazing camera (e.g. AZ 0 EL +38 for the
//! chair backrest, cosine ~0.10). `coherent` bake commits one camera per
//! coplanar face group, so the cut-off part falls to the grazing camera and the
//! boundary between the two cameras reads as a diagonal seam across the face.
//!
//! This module detects those faces — mostly visible faces that keep a
//! non-trivial grazing-only remainder — and adds a face-on camera for each,
//! within the 2048x2048 sheet budget (16 tiles of 512 px, 4 columns). The grid
//! is kept full (views are a multiple of 4) by adding the best remaining
//! coverage views when an addition leaves an open row. If no face has a
//! coverage gap the requested camera list is returned unchanged.

use std::collections::{HashMap, HashSet};

use crate::bake::{self, Texel};
use crate::fit::{self, Bbox};
use crate::geom::Mesh;
use crate::views::{self, Camera};

/// A "good" view looks at the surface within 60 degrees of its normal.
pub const GOOD_COS: f32 = 0.5;
/// A face must be mostly visible before a grazing remainder is called a seam
/// (hidden undersides are a propagation problem, not a camera seam).
pub const MIN_VISIBLE_FRAC: f32 = 0.90;
/// The grazing remainder must be at least this share of the face ...
pub const MIN_POOR_FRAC: f32 = 0.02;
/// ... and at least this many texels (scaled with the analysis atlas).
pub const MIN_POOR_SAMPLE: usize = 64;
/// Selection raster: same visibility maths as bake, lower resolution for speed.
pub const PROBE: usize = 192;
/// 2048x2048 MOSS sheet / (512 px tile)^2 = 16 views.
pub const BUDGET_VIEWS: usize = 16;
/// A candidate view must recover at least this share of a face's poor texels.
pub const MIN_GAIN_FRAC: f32 = 0.25;

#[derive(Clone, Copy, Debug)]
pub struct AddedView {
    pub group: u32,
    pub az: f32,
    pub el: f32,
    /// poor texels of the face that the new camera now sees at GOOD_COS
    pub covered: usize,
    pub poor: usize,
    /// true = padding view that fills an open grid row, not a seam repair
    pub fill: bool,
}

struct CamMasks {
    /// visible from this camera at any facing angle accepted by bake
    seen: Vec<bool>,
    /// visible at a good incidence (cosine >= GOOD_COS)
    good: Vec<bool>,
}

fn masks_for(meshes: &[Mesh], cam: &Camera, texels: &[Texel]) -> CamMasks {
    let probe = PROBE;
    let d = views::render(meshes, cam, probe);
    let tol = cam.scale / probe as f32 * 1.5;
    let mut seen = vec![false; texels.len()];
    let mut good = vec![false; texels.len()];
    for (ti, t) in texels.iter().enumerate() {
        let cos = -(t.n[0] * cam.fwd[0] + t.n[1] * cam.fwd[1] + t.n[2] * cam.fwd[2]);
        if cos <= 0.0 {
            continue;
        }
        let (x, y, z) = cam.project(t.p);
        let (u, v) = cam.uv(x, y);
        if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) {
            continue;
        }
        let px = ((u * probe as f32) as usize).min(probe - 1);
        let py = (((1.0 - v) * probe as f32) as usize).min(probe - 1);
        let idx = py * probe + px;
        if d.mask[idx] == 0 {
            continue;
        }
        if z > d.z[idx] + tol {
            continue;
        }
        seen[ti] = true;
        if cos >= GOOD_COS {
            good[ti] = true;
        }
    }
    CamMasks { seen, good }
}

fn aggregate(masks: &[CamMasks], n: usize) -> (Vec<bool>, Vec<bool>) {
    let mut seen_any = vec![false; n];
    let mut good_any = vec![false; n];
    for m in masks {
        for i in 0..n {
            if m.seen[i] {
                seen_any[i] = true;
            }
            if m.good[i] {
                good_any[i] = true;
            }
        }
    }
    (seen_any, good_any)
}

/// Per-face coverage summary. A face is a coplanar triangle patch (bake group).
#[derive(Clone, Copy, Debug, Default)]
pub struct GroupStat {
    pub total: usize,
    pub visible: usize,
    pub poor: usize,
}

/// Does this face have a grazing-only remainder on a mostly visible surface?
pub fn is_gap(stat: &GroupStat, min_poor: usize) -> bool {
    if stat.total == 0 {
        return false;
    }
    let vis_frac = stat.visible as f32 / stat.total as f32;
    let poor_frac = stat.poor as f32 / stat.total as f32;
    vis_frac >= MIN_VISIBLE_FRAC && stat.poor >= min_poor && poor_frac >= MIN_POOR_FRAC
}

/// Camera direction (az, el in degrees) that looks straight down a face normal.
pub fn face_normal_direction(n: [f32; 3]) -> (f32, f32) {
    let l = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]).sqrt().max(1e-9);
    let (nx, ny, nz) = (n[0] / l, n[1] / l, n[2] / l);
    let mut az = nz.atan2(nx).to_degrees();
    if az < 0.0 {
        az += 360.0;
    }
    let el = ny.clamp(-1.0, 1.0).asin().to_degrees().clamp(-70.0, 70.0);
    (az, el)
}

fn min_poor_for(n_texels: usize) -> usize {
    (n_texels / 3000).clamp(16, MIN_POOR_SAMPLE)
}

fn angle_offsets() -> ([f32; 9], [f32; 5]) {
    ([0.0, -10.0, 10.0, -20.0, 20.0, -30.0, 30.0, -45.0, 45.0],
     [0.0, -10.0, 10.0, -20.0, 20.0])
}

fn near_existing(cams: &[Camera], cand: &Camera) -> bool {
    // ~10 degrees: a second copy of a camera we already have adds no pixel coverage.
    cams.iter().any(|c| {
        c.fwd[0] * cand.fwd[0] + c.fwd[1] * cand.fwd[1] + c.fwd[2] * cand.fwd[2] > 0.985
    })
}

/// Append face-on cameras for coverage gaps, keeping the sheet grid full and
/// respecting the 16-view (2048x2048) budget. Returns the chosen cameras and
/// a record of what was added. With no gaps the input list is returned as-is.
pub fn augment(
    meshes: &[Mesh],
    bbox: &Bbox,
    atlas: usize,
    initial: Vec<Camera>,
    margin: f32,
    budget: usize,
) -> (Vec<Camera>, Vec<AddedView>) {
    if initial.len() >= budget || meshes.is_empty() {
        return (initial, Vec::new());
    }
    let texels = bake::texels(meshes, atlas);
    if texels.is_empty() {
        return (initial, Vec::new());
    }
    // map bake's coplanar group ids to dense indices
    let mut gmap: HashMap<u32, usize> = HashMap::new();
    let mut group_of: Vec<usize> = Vec::with_capacity(texels.len());
    let mut totals: Vec<usize> = Vec::new();
    for t in &texels {
        let gi = *gmap.entry(t.group).or_insert_with(|| {
            totals.push(0);
            totals.len() - 1
        });
        totals[gi] += 1;
        group_of.push(gi);
    }
    let n_groups = totals.len();
    let min_poor = min_poor_for(texels.len());

    let mut cams = initial;
    let mut masks: Vec<CamMasks> = cams
        .iter()
        .map(|c| masks_for(meshes, c, &texels))
        .collect();
    let mut added: Vec<AddedView> = Vec::new();
    let mut skipped: HashSet<usize> = HashSet::new();
    let mut attempts: Vec<usize> = vec![0; n_groups];
    let (d_az, d_el) = angle_offsets();

    // 1. Face-on cameras for faces with a grazing-only remainder.
    while cams.len() < budget {
        let (seen_any, good_any) = aggregate(&masks, texels.len());
        let mut stats: Vec<GroupStat> = vec![GroupStat::default(); n_groups];
        for ti in 0..texels.len() {
            let gi = group_of[ti];
            stats[gi].total += 1;
            if seen_any[ti] {
                stats[gi].visible += 1;
                if !good_any[ti] {
                    stats[gi].poor += 1;
                }
            }
        }
        let mut flags: Vec<(usize, usize)> = Vec::new();
        for gi in 0..n_groups {
            if skipped.contains(&gi) || attempts[gi] >= 2 {
                continue;
            }
            if is_gap(&stats[gi], min_poor) {
                flags.push((stats[gi].poor, gi));
            }
        }
        if flags.is_empty() {
            break;
        }
        flags.sort_by(|a, b| b.0.cmp(&a.0));
        let (poor_n, gi) = flags[0];

        // Mean normal of the grazing-only texels of this face.
        let mut nm = [0.0f32; 3];
        let mut poor_idx: Vec<usize> = Vec::with_capacity(poor_n);
        for (ti, t) in texels.iter().enumerate() {
            if group_of[ti] == gi && seen_any[ti] && !good_any[ti] {
                for k in 0..3 {
                    nm[k] += t.n[k];
                }
                poor_idx.push(ti);
            }
        }
        if nm[0] * nm[0] + nm[1] * nm[1] + nm[2] * nm[2] < 1e-8 {
            skipped.insert(gi);
            continue;
        }
        let (base_az, base_el) = face_normal_direction(nm);
        let mut best: Option<(usize, f32, f32)> = None;
        for da in d_az.iter() {
            for de in d_el.iter() {
                let az = (base_az + da).rem_euclid(360.0);
                let el = (base_el + de).clamp(-70.0, 70.0);
                let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
                if near_existing(&cams, &cam) {
                    continue;
                }
                let m = masks_for(meshes, &cam, &texels);
                let gain = poor_idx.iter().filter(|&&ti| m.good[ti]).count();
                if best.map_or(true, |(g, _, _)| gain > g) {
                    best = Some((gain, az, el));
                }
            }
        }
        let need = ((poor_n as f32 * MIN_GAIN_FRAC).ceil() as usize).max(16);
        match best {
            Some((gain, az, el)) if gain >= need => {
                let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
                let m = masks_for(meshes, &cam, &texels);
                cams.push(cam);
                masks.push(m);
                attempts[gi] += 1;
                added.push(AddedView {
                    group: gi as u32,
                    az,
                    el,
                    covered: gain,
                    poor: poor_n,
                    fill: false,
                });
            }
            _ => {
                skipped.insert(gi);
            }
        }
    }

    if added.is_empty() {
        return (cams, added);
    }

    // 2. Keep the grid full: pad to the next multiple of 4 with the candidates
    //    that recover the most still-grazing texels. The sheet grid is 4 columns
    //    of 512 px tiles; a partly empty row would leave blank panels to MOSS.
    let target = (((cams.len() + 3) / 4) * 4).min(budget);
    while cams.len() < target {
        let (seen_any, good_any) = aggregate(&masks, texels.len());
        let poor: Vec<usize> = (0..texels.len())
            .filter(|&i| seen_any[i] && !good_any[i])
            .collect();
        let not_good: Vec<usize> = (0..texels.len()).filter(|&i| !good_any[i]).collect();
        let mut best: Option<(usize, usize, f32, f32)> = None; // (gain, covered, az, el)
        for ai in 0..12 {
            let az = ai as f32 * 30.0;
            for el in [-60.0f32, -30.0, 0.0, 30.0, 60.0] {
                let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
                if near_existing(&cams, &cam) {
                    continue;
                }
                let m = masks_for(meshes, &cam, &texels);
                let gain = not_good.iter().filter(|&&ti| m.good[ti]).count();
                let covered = (0..texels.len()).filter(|&ti| m.good[ti]).count();
                if covered == 0 {
                    continue;
                }
                // Prefer a candidate that fixes still-poor texels; if none remain,
                // any clean view still fills the open panel rather than leaving it blank.
                if best.map_or(true, |(bg, bc, _, _)| (gain, covered) > (bg, bc)) {
                    best = Some((gain, covered, az, el));
                }
            }
        }
        match best {
            Some((gain, _covered, az, el)) => {
                let cam = fit::fit_camera(meshes, az, el, bbox, margin, 1.0).0;
                let m = masks_for(meshes, &cam, &texels);
                cams.push(cam);
                masks.push(m);
                added.push(AddedView {
                    group: u32::MAX,
                    az,
                    el,
                    covered: gain,
                    poor: poor.len(),
                    fill: true,
                });
            }
            None => break,
        }
    }
    (cams, added)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gap_only_for_mostly_visible_face_with_grazing_remainder() {
        // mostly visible, 6% grazing-only -> a seam worth a face-on view
        assert!(is_gap(&GroupStat { total: 1000, visible: 980, poor: 70 }, 64));
        // hidden underside (half unseen) -> propagation, not a camera seam
        assert!(!is_gap(&GroupStat { total: 1000, visible: 500, poor: 60 }, 64));
        // small remainder below the share threshold
        assert!(!is_gap(&GroupStat { total: 1000, visible: 1000, poor: 10 }, 64));
        // fully good
        assert!(!is_gap(&GroupStat { total: 1000, visible: 1000, poor: 0 }, 64));
        // tiny asset: fewer absolute texels but same share can still clear min_poor
        assert!(is_gap(&GroupStat { total: 500, visible: 490, poor: 20 }, 16));
    }

    #[test]
    fn face_normal_direction_points_the_camera_along_the_normal() {
        // chair backrest front normal (0, 0.16, 0.99) -> level front camera
        let (az, el) = face_normal_direction([0.0, 0.16, 0.99]);
        assert!((az - 90.0).abs() < 0.5, "az {az}");
        assert!((el - 9.2).abs() < 0.5, "el {el}");
        let c = views::camera(az, el, [0.0; 3], 10.0, 1.0);
        // camera fwd points from the camera toward the subject, so -fwd ~ normal
        assert!((-c.fwd[2] - 0.99).abs() < 0.05);
        let (az, el) = face_normal_direction([-1.0, 0.0, 0.0]);
        assert!((az - 180.0).abs() < 0.5 && el.abs() < 0.5, "az {az} el {el}");
        // straight up clamps into the golden elevation range
        let (_, el) = face_normal_direction([0.0, 1.0, 0.0]);
        assert_eq!(el, 70.0);
    }

    fn quad_mesh() -> Vec<Mesh> {
        // one 2x2 quad at z=0 facing +z, UV 0..1
        vec![Mesh {
            name: "quad".into(),
            positions: vec![[-1.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0]],
            uvs: vec![[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
            normals: vec![[0.0, 0.0, 1.0]; 4],
            indices: vec![[0, 1, 2], [0, 2, 3]],
        }]
    }

    #[test]
    fn augment_adds_face_on_view_for_grazing_only_quad() {
        let meshes = quad_mesh();
        let bbox = Bbox { min: [-1.0, 0.0, 0.0], max: [1.0, 1.0, 0.0] };
        // one camera at az 90, el 70: the quad is visible but at cosine ~0.34
        let init = vec![fit::fit_camera(&meshes, 90.0, 70.0, &bbox, 1.08, 1.0).0];
        let (cams, added) = augment(&meshes, &bbox, 96, init, 1.08, BUDGET_VIEWS);
        assert!(!added.is_empty(), "grazing-only quad must trigger an added view");
        assert!(added.iter().any(|a| !a.fill), "expected a face-on seam repair");
        assert!(cams.len() % 4 == 0, "sheet grid must stay full, got {}", cams.len());
        // an added camera looks at the quad near head-on (cosine >= GOOD_COS)
        assert!(cams.iter().skip(1).any(|c| {
            let cos = -c.fwd[2];
            cos >= GOOD_COS
        }));
    }

    #[test]
    fn augment_leaves_a_well_covered_view_list_alone() {
        let meshes = quad_mesh();
        let bbox = Bbox { min: [-1.0, 0.0, 0.0], max: [1.0, 1.0, 0.0] };
        let init = vec![fit::fit_camera(&meshes, 90.0, 0.0, &bbox, 1.08, 1.0).0];
        let (cams, added) = augment(&meshes, &bbox, 96, init, 1.08, BUDGET_VIEWS);
        assert!(added.is_empty());
        assert_eq!(cams.len(), 1);
    }

    #[test]
    fn chair_backrest_gets_a_front_view_even_with_four_views() {
        // th-e48 regression: the 4-view golden rig leaves the chair backrest front
        // face (normal ~(0, 0.16, 0.99)) with a grazing-only remainder from AZ 0 EL +38.
        // The detector must add a face-on view and keep the 4-column grid full.
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("chair_geo_uv.glb");
        let meshes = crate::geom::load(&path).expect("load chair_geo.glb");
        let bbox = fit::robust_bbox(&meshes);
        let init: Vec<Camera> = views::golden(4, -70.0, 70.0).iter()
            .map(|(az, el)| fit::fit_camera(&meshes, *az, *el, &bbox, 1.2, 1.0).0)
            .collect();
        let (cams, added) = augment(&meshes, &bbox, 512, init, 1.2, BUDGET_VIEWS);
assert!(!added.is_empty(), "chair_geo should need a coverage view");
        assert!(added.iter().any(|a| !a.fill), "expected a seam-repair view");
        assert!(cams.len() % 4 == 0 && cams.len() <= BUDGET_VIEWS,
                "views must fill the 4-col grid within 16: {}", cams.len());
        let n = [0.0f32, 0.16, 0.99];
        let frontish = cams.iter().any(|c| {
            // camera fwd points at the subject; facing the +z backrest normal head-on
            // gives fwd ~ -normal (cos ~ 0.8+), which the 4 golden views never reach
            // with depth visibility for the occluded part.
            let cos = -(c.fwd[0] * n[0] + c.fwd[1] * n[1] + c.fwd[2] * n[2]);
            cos >= 0.8
        });
        assert!(frontish, "no added camera looks at the chair backrest face-on");
    }
}
