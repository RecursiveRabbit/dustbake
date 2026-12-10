//! Compare a baked asset against the sheet it was baked from, per camera.
use crate::geom::Mesh;
use crate::views::{self, Camera};
use anyhow::Result;
use serde::Serialize;

#[derive(Serialize)]
pub struct ViewReport {
    pub view: usize,
    pub iou: f32,
    pub corr: f32,
    pub mean_abs_diff: f32,
    pub covered: f32,
}

#[derive(Serialize)]
pub struct Report {
    pub views: Vec<ViewReport>,
    pub min_iou: f32,
    pub min_corr: f32,
    pub ok: bool,
}

pub fn run(
    meshes: &[Mesh], cams: &[Camera], atlas: &[u8], an: usize,
    sheet: &[u8], sheet_w: usize, sheet_h: usize, cols: usize,
    key: [f32; 3], key_tol: f32, tile: usize, reg: &[[f32; 8]],
) -> Result<(Report, image::RgbImage)> {
    let rows = (cams.len() + cols - 1) / cols;
    let cw = sheet_w / cols;
    let ch = sheet_h / rows;
    let mut cmp = image::RgbImage::new((cw * cols * 3) as u32, (ch * rows) as u32);
    let mut views_rep = Vec::new();
    for (i, cam) in cams.iter().enumerate() {
        let (rgb, mask) = views::render_colour(meshes, cam, tile, atlas, an);
        let ox = (i % cols) * cw;
        let oy = (i / cols) * ch;
        let mut inter = 0u32;
        let mut uni = 0u32;
        let mut sx = 0f64; let mut sy = 0f64; let mut sxx = 0f64; let mut syy = 0f64; let mut sxy = 0f64;
        let mut diff = 0f64; let mut dn = 0u32; let mut cov = 0u32;
        for y in 0..ch {
            for x in 0..cw {
                let si = ((oy + y) * sheet_w + (ox + x)) * 3;
                let sc = [
                    sheet[si] as f32 / 255.0, sheet[si + 1] as f32 / 255.0, sheet[si + 2] as f32 / 255.0];
                let obj = ((sc[0] - key[0]).powi(2) + (sc[1] - key[1]).powi(2) + (sc[2] - key[2]).powi(2)).sqrt() > key_tol;
                // map generated-frame (x,y) back into the depth frame, then to the render pixel
                let (mut ug, mut vg) = ((x as f32 + 0.5) / cw as f32, 1.0 - (y as f32 + 0.5) / ch as f32);
                let r = &reg[i];
                let (mut ud, mut vd) = (ug, vg);
                if r[5] - r[4] > 1e-4 && r[7] - r[6] > 1e-4 {
                    ud = (ug - r[4]) / (r[5] - r[4]) * (r[1] - r[0]) + r[0];
                    vd = (vg - r[6]) / (r[7] - r[6]) * (r[3] - r[2]) + r[2];
                }
                let rx = ((ud * tile as f32) as usize).min(tile - 1);
                let ry = (((1.0 - vd) * tile as f32) as usize).min(tile - 1);
                let ri = (ry * tile + rx) * 3;
                let rm = mask[ry * tile + rx] == 1 && ud >= 0.0 && ud <= 1.0 && vd >= 0.0 && vd <= 1.0;
                if obj { uni += 1; }
                if rm { uni += 1; cov += 1; }
                if obj && rm { inter += 1; }
                if obj && rm {
                    let l1 = (sc[0] + sc[1] + sc[2]) / 3.0;
                    let l2 = (rgb[ri] as f32 + rgb[ri + 1] as f32 + rgb[ri + 2] as f32) / 765.0;
                    sx += l1 as f64; sy += l2 as f64; sxx += (l1 * l1) as f64; syy += (l2 * l2) as f64; sxy += (l1 * l2) as f64;
                    diff += ((rgb[ri] as f32 / 255.0 - sc[0]).abs()
                        + (rgb[ri + 1] as f32 / 255.0 - sc[1]).abs()
                        + (rgb[ri + 2] as f32 / 255.0 - sc[2]).abs()) as f64 / 3.0;
                    dn += 1;
                }
                let d = cmp.get_pixel_mut((ox + x) as u32, (oy + y) as u32);
                *d = image::Rgb([sheet[si], sheet[si + 1], sheet[si + 2]]);
                let d2 = cmp.get_pixel_mut((cw * cols + ox + x) as u32, (oy + y) as u32);
                *d2 = image::Rgb([rgb[ri], rgb[ri + 1], rgb[ri + 2]]);
                let dv = ((rgb[ri] as i32 - sheet[si] as i32).abs().min(255)) as u8;
                let d3 = cmp.get_pixel_mut((2 * cw * cols + ox + x) as u32, (oy + y) as u32);
                *d3 = image::Rgb([dv, dv / 2, 0]);
            }
        }
        let n = dn.max(1) as f64;
        let cov_n = (sxx / n - (sx / n).powi(2)).max(1e-9).sqrt();
        let cov_m = (syy / n - (sy / n).powi(2)).max(1e-9).sqrt();
        let corr = (((sxy / n) - (sx / n) * (sy / n)) / (cov_n * cov_m)) as f32;
        views_rep.push(ViewReport {
            view: i,
            iou: inter as f32 / uni.max(1) as f32,
            corr,
            mean_abs_diff: (diff / n) as f32,
            covered: cov as f32 / (cw * ch) as f32,
        });
    }
    let min_iou = views_rep.iter().map(|v| v.iou).fold(1.0, f32::min);
    let min_corr = views_rep.iter().map(|v| v.corr).fold(1.0, f32::min);
    Ok((Report { views: views_rep, min_iou, min_corr, ok: min_iou > 0.90 && min_corr > 0.30 }, cmp))
}
