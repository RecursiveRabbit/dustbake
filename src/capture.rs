//! Capture plan: render per-pass depth sheets with explicit cameras.
//!
//! The plan is the contract between geometry and generation. Each pass has its
//! own panel size, grid, cameras and padding, so a hero angle can be 1 MP while
//! a fill pass is a 4x4 grid of 512 px tiles. `groups.json` records the cameras
//! so the bake never has to re-derive them.
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::path::Path;

use crate::geom;
use crate::label;
use crate::views;

#[derive(Deserialize)]
pub struct Plan {
    pub passes: Vec<Pass>,
}

#[derive(Deserialize)]
pub struct Pass {
    pub name: String,
    pub cols: usize,
    #[serde(default)]
    pub rows: usize,
    pub tile: usize,
    #[serde(default)]
    pub pad: Option<f32>,
    pub views: Vec<ViewSpec>,
}

#[derive(Deserialize)]
pub struct ViewSpec {
    #[serde(default)]
    pub id: Option<String>,
    pub az: f32,
    pub el: f32,
    #[serde(default)]
    pub pad: Option<f32>,
    /// Absolute ortho scale in metres. Overrides pad when present.
    #[serde(default)]
    pub scale: Option<f32>,
}

#[derive(Serialize)]
struct Groups {
    model: String,
    passes: Vec<GroupOut>,
}

#[derive(Serialize)]
struct GroupOut {
    name: String,
    depth: String,
    labels: String,
    cols: usize,
    rows: usize,
    tile: usize,
    views: Vec<ViewOut>,
}

#[derive(Serialize)]
struct ViewOut {
    id: String,
    az: f32,
    el: f32,
    cam: CamOut,
}

#[derive(Serialize)]
struct CamOut {
    pos: [f32; 3],
    right: [f32; 3],
    up: [f32; 3],
    fwd: [f32; 3],
    scale: f32,
    aspect: f32,
}

pub fn run(glb: &Path, plan_path: &Path, out: &Path) -> Result<()> {
    let plan: Plan = serde_json::from_str(&std::fs::read_to_string(plan_path)
        .with_context(|| format!("read plan {}", plan_path.display()))?)?;
    let meshes = geom::load(glb)?;
    let (mn, mx) = geom::bounds(&meshes);
    let centre = [(mn[0] + mx[0]) / 2.0, (mn[1] + mx[1]) / 2.0, (mn[2] + mx[2]) / 2.0];
    let size = (mx[0] - mn[0]).max(mx[1] - mn[1]).max(mx[2] - mn[2]);
    std::fs::create_dir_all(out)?;

    let mut groups = Vec::new();
    for p in &plan.passes {
        let rows = if p.rows > 0 { p.rows } else { (p.views.len() + p.cols - 1) / p.cols };
        if rows * p.cols != p.views.len() {
            anyhow::bail!("pass {}: {}x{} grid must exactly match {} views (got {} slots)",
                          p.name, p.cols, rows, p.views.len(), rows * p.cols);
        }
        let mut planes = Vec::new();
        let mut outs = Vec::new();
        for (i, v) in p.views.iter().enumerate() {
            let pad = v.pad.or(p.pad).unwrap_or(1.08);
            let scale = v.scale.unwrap_or(size * pad);
            let cam = views::camera(v.az, v.el, centre, size * 4.0, scale);
            let d = views::render(&meshes, &cam, p.tile);
            let (zlo, zhi) = views::z_range(&meshes, &cam);
            planes.push(d.normalised_range(zlo, zhi));
            outs.push(ViewOut {
                id: v.id.clone().unwrap_or_else(|| format!("{}-{}", p.name, i)),
                az: v.az,
                el: v.el,
                cam: CamOut { pos: cam.pos, right: cam.right, up: cam.up, fwd: cam.fwd, scale: cam.scale, aspect: cam.aspect },
            });
        }
        let (px, w, h) = views::sheet(&planes, p.tile, p.cols);
        let depth_name = format!("{}_depth.png", p.name);
        let labels_name = format!("{}_depth_labels.png", p.name);
        image::save_buffer(out.join(&depth_name), &px, w as u32, h as u32, image::ColorType::L8)?;

        let mut lp = px.clone();
        let sc = (p.tile / 170).max(1);
        for (i, v) in p.views.iter().enumerate() {
            let txt = match &v.id {
                Some(id) if !id.is_empty() => id.clone(),
                _ => format!("AZ {:.0} EL {:+.0}", v.az, v.el),
            };
            let x = (i % p.cols) * p.tile + 8 * sc;
            let y = (i / p.cols) * p.tile + 6 * sc;
            label::draw_text(&mut lp, w, h, x, y, sc, &txt);
        }
        image::save_buffer(out.join(&labels_name), &lp, w as u32, h as u32, image::ColorType::L8)?;

        groups.push(GroupOut {
            name: p.name.clone(),
            depth: depth_name,
            labels: labels_name,
            cols: p.cols,
            rows,
            tile: p.tile,
            views: outs,
        });
        println!("capture: pass {} {}x{} of {}px -> {}x{}", p.name, p.cols, rows, p.tile, w, h);
    }

    let manifest = Groups { model: glb.display().to_string(), passes: groups };
    let text = serde_json::to_string_pretty(&manifest)?;
    std::fs::write(out.join("groups.json"), text)?;
    println!("capture: {} passes -> {}", manifest.passes.len(), out.join("groups.json").display());
    Ok(())
}
