// deploy-rebuild-marker: triggers the deploy timer to rebuild runner/dustbake
mod bake;
mod comfy;
mod http;
mod export;
mod geom;
mod views;
mod viewcov;
mod normals;
mod plan;
mod label;
mod check;
mod capture;
mod fit;

use anyhow::{Context, Result};
use clap::{Parser, Subcommand};
use std::path::{Path, PathBuf};

#[derive(Parser)]
#[command(name = "dustbake", about = "Sculta -> depth views -> MOSS -> baked atlas -> GLB")]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Choose n cameras that maximise texel coverage from many candidates.
    Select {
        glb: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 1000)] candidates: usize,
        #[arg(long, default_value_t = 16)] pick: usize,
        #[arg(long, default_value_t = 512)] atlas: usize,
        #[arg(long, default_value_t = 128)] probe: usize,
        #[arg(long, default_value_t = 0.15)] min_cos: f32,
        /// minimum angular separation between chosen cameras, degrees
        #[arg(long, default_value_t = 40.0)] min_sep: f32,
        /// reserve straight-on level views (az 0/90/180/270) first
        #[arg(long, default_value_t = false)] axial: bool,
    },
    /// Rasterise golden-angle depth views into one sheet.
    Views {
        glb: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 8)] views: usize,
        #[arg(long, default_value_t = 512)] tile: usize,
        #[arg(long, default_value_t = 4)] cols: usize,
        #[arg(long, default_value = "ring")] layout: String,
        #[arg(long, default_value_t = 35.0)] elev: f32,
        #[arg(long, default_value_t = true)] labels: bool,
        /// Omit the AZ/EL text labels (they travel as layout-prompt boxes instead).
        #[arg(long, default_value_t = false)] no_labels: bool,
    },
    /// Project a generated sheet back onto the UV atlas.
    Bake {
        glb: PathBuf,
        sheet: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 8)] views: usize,
        #[arg(long, default_value_t = 2048)] atlas: usize,
        /// Also write a downsampled copy at this size beside OUT (atlas_<N>.png);
        /// repeatable. Downsampling is an sRGB-aware area (box) filter.
        #[arg(long = "export-atlas")] export_atlas: Vec<usize>,
        #[arg(long, default_value_t = 4)] cols: usize,
        #[arg(long, default_value = "ring")] layout: String,
        #[arg(long, default_value_t = 35.0)] elev: f32,
        #[arg(long, default_value = "0,0,0")] key: String,
        #[arg(long, default_value_t = 0.08)] key_tol: f32,
        #[arg(long, default_value = "wmedian")] vote: String,
        /// x0,x1,y0,y1,z0,z1 — texels inside this box use the first usable view
        #[arg(long)] region_best: Option<String>,
        #[arg(long, default_value_t = 0.0)] jitter: f32,
        #[arg(long, default_value_t = 0.0)] mottle: f32,
        #[arg(long, default_value_t = 0)] dither: u32,
        #[arg(long, default_value = "none")] style: String,
    },
    /// Bake from a multi-pass manifest (groups.json): per-pass sheets, cameras and depths.
    BakeGroups {
        glb: PathBuf,
        groups: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 2048)] atlas: usize,
        /// Also write a downsampled copy at this size beside OUT (atlas_<N>.png); repeatable.
        #[arg(long = "export-atlas")] export_atlas: Vec<usize>,
        #[arg(long, default_value = "0,0,0")] key: String,
        #[arg(long, default_value_t = 0.08)] key_tol: f32,
        #[arg(long, default_value = "wmedian")] vote: String,
        #[arg(long)] region_best: Option<String>,
        #[arg(long, default_value_t = 0.0)] jitter: f32,
        #[arg(long, default_value_t = 0.0)] mottle: f32,
        #[arg(long, default_value_t = 0)] dither: u32,
        #[arg(long, default_value = "none")] style: String,
    },
    /// Render the baked asset from the same cameras and compare it to the sheet.
    Check {
        glb: PathBuf,
        atlas: PathBuf,
        sheet: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 8)] views: usize,
        #[arg(long, default_value_t = 4)] cols: usize,
        #[arg(long, default_value = "ring")] layout: String,
        #[arg(long, default_value_t = 35.0)] elev: f32,
        #[arg(long, default_value = "0,0,0")] key: String,
        #[arg(long, default_value_t = 0.08)] key_tol: f32,
        #[arg(long, default_value_t = 512)] tile: usize,
    },
    /// Render camera-space normal maps (MOSS normal control maps).
    Normals {
        glb: PathBuf,
        out: PathBuf,
        #[arg(long, default_value_t = 8)] views: usize,
        #[arg(long, default_value_t = 512)] tile: usize,
        #[arg(long, default_value_t = 4)] cols: usize,
    },
    /// Render a multi-pass capture plan (hero / 3/4 / fill) with explicit cameras.
    Capture {
        glb: PathBuf,
        plan: PathBuf,
        out: PathBuf,
    },
    /// Choose the fewest cameras that see every face, without generating anything.
    Plan {
        glb: PathBuf,
        #[arg(long, default_value_t = 8)] max_cams: usize,
        #[arg(long, default_value_t = 25.0)] min_sep: f32,
        /// Force a camera as AZ/EL (e.g. --view 0/0) or shorthand
        /// top/bottom/front/back (repeatable)
        #[arg(long = "view")] views_forced: Vec<String>,
    },
    /// Four-assertion unit test of the UV -> sheet mapping (no GLB, no model).
    Selftest,
    /// Full pipeline: sculta source -> glb -> views -> (MOSS) -> bake.
    Run {
        sculta: PathBuf,
        #[arg(long)] desc: String,
        out: PathBuf,
        #[arg(long, default_value_t = 8)] views: usize,
        /// Export/embed atlas size. The bake master is always 2048x2048;
        /// a smaller value writes a downsampled atlas_<N>.png beside atlas.png.
        #[arg(long, default_value_t = 2048)] atlas: usize,
        #[arg(long)] graph: Option<PathBuf>,
        #[arg(long, default_value = "http://127.0.0.1:8188")] comfy: String,
        /// Pin an important camera angle as AZ/EL or shorthand top/bottom/front/back
        /// (repeatable); each forced shot is pinned to the hero rung and the solver fills
        /// the rest.
        #[arg(long = "view")] views_forced: Vec<String>,
        /// Extra layout box X,Y,W,H,LABEL (repeatable), e.g. 150,180,215,193,engine.
        #[arg(long = "box")] extra_boxes: Vec<String>,
    },
}


/// The depth sheet grid `run` draws: 4 columns of 512 px tiles. The generator sheet
/// must have these same dimensions or the bake cannot align it (failure class B,
/// #1172/#1148), so `run` derives the MOSS resolution from this one grid.
const RUN_COLS: usize = 4;
const RUN_TILE: usize = 512;
/// Master atlas resolution (th-bn4). The bake always runs at this size — texels,
/// vote, fill and the observability maps — and samples the MOSS sheet without
/// shrinking it first. `run --atlas` is the export/embed size: a downsampled
/// atlas_<N>.png is written from this master, never baked directly.
const MASTER_ATLAS: usize = 2048;

/// Size of the texture packed into model_textured.glb: the master unless an
/// explicit cap (DUSTBAKE_TEXTURE_CAP) below it applies. Caps above the master
/// never upsample.
fn embed_atlas_size(cap: usize) -> usize {
    if cap > 0 && cap < MASTER_ATLAS { cap } else { MASTER_ATLAS }
}

fn sheet_resolution(views: usize, cols: usize, tile: usize) -> String {
    let rows = (views + cols - 1) / cols;
    format!("{}x{}", cols * tile, rows * tile)
}

/// Parse a forced view spec for `--view`: `AZ/EL` in degrees (e.g. `0/0`), or a
/// cardinal shorthand (`top` = 0/90, `bottom` = 0/-90, `front` = 0/0, `back` = 180/0).
/// AZ is normalised to [0, 360); EL must be within [-90, 90].
fn parse_view_spec(spec: &str) -> anyhow::Result<(f32, f32)> {
    let s = spec.trim().to_ascii_lowercase();
    match s.as_str() {
        "top" => return Ok((0.0, 90.0)),
        "bottom" => return Ok((0.0, -90.0)),
        "front" => return Ok((0.0, 0.0)),
        "back" => return Ok((180.0, 0.0)),
        _ => {}
    }
    let parts: Vec<&str> = s.split('/').collect();
    if parts.len() != 2 {
        anyhow::bail!("--view expects AZ/EL (e.g. 0/0) or top/bottom/front/back, got {:?}", spec);
    }
    let az = parts[0].trim().parse::<f32>().ok().filter(|v| v.is_finite());
    let el = parts[1].trim().parse::<f32>().ok().filter(|v| v.is_finite());
    match (az, el) {
        (Some(a), Some(e)) if (-90.0..=90.0).contains(&e) => Ok((a.rem_euclid(360.0), e)),
        _ => anyhow::bail!("--view expects AZ/EL (e.g. 0/0) or top/bottom/front/back, got {:?}", spec),
    }
}

/// Canonical AZ/EL string recorded in run.json (no trailing `.0` on integers).
fn view_spec_string(az: f32, el: f32) -> String {
    fn num(v: f32) -> String {
        if v.fract() == 0.0 { format!("{}", v as i32) } else { format!("{v}") }
    }
    format!("{}/{}", num(az), num(el))
}

fn angle_list(n: usize, layout: &str, elev: f32) -> Vec<(f32, f32)> {
    match layout {
        "ring" => views::ring(elev),
        "top" => vec![(0.0f32, 89.9f32)],
        "front" => vec![(0.0f32, 10.0f32)],
        _ => if let Ok(v) = std::env::var("DUSTBAKE_ELEV") {
            let p: Vec<f32> = v.split(',').filter_map(|s| s.trim().parse().ok()).collect();
            if p.len() == 2 { views::golden(n, p[0], p[1]) } else { views::golden(n, -70.0, 70.0) }
        } else if std::env::var("DUSTBAKE_OLDELEV").ok().as_deref() == Some("1") {
            views::golden(n, 0.0, elev.max(1.0))
        } else { views::golden(n, -70.0, 70.0) },
    }
}

fn cams(glb: &PathBuf, n: usize, layout: &str, elev: f32) -> Result<(Vec<views::Camera>, f32, usize, Option<Vec<bake::Rect>>)> {
    let meshes = geom::load(glb)?;
    let (mn, mx) = geom::robust_bounds(&meshes);
    let size = (mx[0] - mn[0]).max(mx[1] - mn[1]).max(mx[2] - mn[2]);
    // `--layout <file.json>`: use a camera manifest produced by `select` (or hand-written)
    if layout.ends_with(".json") && Path::new(layout).exists() {
        let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(layout)?)?;
        let cs = parse_cams(&v);
        let rects = parse_rects(&v);
        return Ok((cs, size, meshes.len(), rects));
    }
    let list = angle_list(n, layout, elev);
    let bbox = fit::Bbox { min: mn, max: mx };
    let margin = std::env::var("DUSTBAKE_PAD").ok().and_then(|v| v.parse().ok()).unwrap_or(1.08f32);
    // Fit every camera to the object's own bbox (dustbake issue #1 / class A).
    // Sheet panels stay square (aspect 1.0) so the MOSS/contact-sheet grid and
    // the bake's panel mapping remain one shared contract; per-camera aspect is
    // carried when a manifest/caller supplies it.
    let cs = list
        .iter()
        .map(|(az, el)| fit::fit_camera(&meshes, *az, *el, &bbox, margin, 1.0).0)
        .collect();
    Ok((cs, size, meshes.len(), None))
}

fn parse_cams(v: &serde_json::Value) -> Vec<views::Camera> {
    let num = |o: &serde_json::Value| o.as_f64().unwrap_or(0.0) as f32;
    let v3 = |o: &serde_json::Value| {
        let a = o.as_array().unwrap();
        [num(&a[0]), num(&a[1]), num(&a[2])]
    };
    let pick = |e: &serde_json::Value, a: &str, b: &str| -> serde_json::Value {
        e.get(a).or_else(|| e.get(b)).cloned().unwrap_or(serde_json::Value::Null)
    };
    v.as_array().unwrap().iter().map(|e| {
        let c = e.get("cam").unwrap_or(e);
        views::Camera {
            pos: v3(&pick(c, "position", "pos")),
            right: v3(&pick(c, "right", "right")),
            up: v3(&pick(c, "up", "up")),
            fwd: v3(&pick(c, "forward", "fwd")),
            scale: num(&pick(c, "ortho_scale", "scale")),
            aspect: {
                let a = num(&pick(c, "aspect", "aspect_ratio"));
                if a.is_finite() && a > 0.0 { a } else { 1.0 }
            },
        }
    }).collect()
}

/// Per-panel pixel rects from a manifest (`"rect":[x,y,w,h]` on every entry).
/// Returns None when the manifest has no rects: callers then use their legacy
/// uniform grid, so old manifests keep their exact meaning.
fn parse_rects(v: &serde_json::Value) -> Option<Vec<bake::Rect>> {
    let arr = v.as_array()?;
    let mut out = Vec::with_capacity(arr.len());
    for e in arr {
        let c = e.get("cam").unwrap_or(e);
        let r = c.get("rect")?.as_array()?;
        if r.len() != 4 { return None; }
        let n = |i: usize| r.get(i).and_then(|x| x.as_u64()).map(|x| x as usize);
        out.push(bake::Rect { x: n(0)?, y: n(1)?, w: n(2)?, h: n(3)? });
    }
    Some(out)
}

fn cams_json_string(cs: &[views::Camera], rects: Option<&[bake::Rect]>) -> String {
    let rows: Vec<String> = cs.iter().enumerate().map(|(i, c)| {
        let rect = rects.and_then(|rs| rs.get(i)).map(|r| format!(",\"rect\":[{},{},{},{}]", r.x, r.y, r.w, r.h)).unwrap_or_default();
        format!(
            "{{\"pos\":[{:.6},{:.6},{:.6}],\"right\":[{:.6},{:.6},{:.6}],\"up\":[{:.6},{:.6},{:.6}],\"fwd\":[{:.6},{:.6},{:.6}],\"scale\":{:.6},\"aspect\":{:.4}{}}}",
            c.pos[0],c.pos[1],c.pos[2], c.right[0],c.right[1],c.right[2],
            c.up[0],c.up[1],c.up[2], c.fwd[0],c.fwd[1],c.fwd[2], c.scale, c.aspect, rect)
    }).collect();
    format!("[{}]", rows.join(","))
}

fn write_cams_json(path: &Path, cs: &[views::Camera], rects: Option<&[bake::Rect]>) -> Result<()> {
    std::fs::write(path, cams_json_string(cs, rects))?;
    Ok(())
}

fn save_gray(path: &PathBuf, px: &[u8], w: usize, h: usize) -> Result<()> {
    image::save_buffer(path, px, w as u32, h as u32, image::ColorType::L8).context("save png")
}

fn srgb_to_linear(v: f32) -> f32 {
    let v = v.clamp(0.0, 1.0);
    if v <= 0.04045 { v / 12.92 } else { ((v + 0.055) / 1.055).powf(2.4) }
}

fn linear_to_srgb(v: f32) -> f32 {
    let v = v.clamp(0.0, 1.0);
    if v <= 0.0031308 { v * 12.92 } else { 1.055 * v.powf(1.0 / 2.4) - 0.055 }
}

/// Downsample an RGB8 atlas from `src_n`^2 to `dst_n`^2 with an area (box) filter
/// in linear light (sRGB decoded, averaged, re-encoded). Exact area weights for
/// integer ratios (2048->1024, 2048->512); fractional overlap for the rest. A naive
/// sRGB-space average darkens: 50/50 black+white -> 188, not 128.
fn downsample_srgb_box(src: &[u8], src_n: usize, dst_n: usize) -> Vec<u8> {
    assert!(dst_n <= src_n && dst_n > 0 && src.len() >= src_n * src_n * 3);
    let mut lin = vec![[0.0f32; 3]; src_n * src_n];
    for i in 0..src_n * src_n {
        for k in 0..3 {
            lin[i][k] = srgb_to_linear(src[i * 3 + k] as f32 / 255.0);
        }
    }
    // 1-D footprint for one destination pixel: (source index, weight)
    let span = |d: usize| -> Vec<(usize, f32)> {
        let s0 = d as f32 * src_n as f32 / dst_n as f32;
        let s1 = (d + 1) as f32 * src_n as f32 / dst_n as f32;
        let mut v = Vec::new();
        for si in s0.floor() as usize..=((s1.ceil() as usize).saturating_sub(1)) {
            if si >= src_n { break; }
            let lo = s0.max(si as f32);
            let hi = s1.min((si + 1) as f32);
            if hi > lo { v.push((si, hi - lo)); }
        }
        v
    };
    let axis: Vec<Vec<(usize, f32)>> = (0..dst_n).map(span).collect();
    let mut out = vec![0u8; dst_n * dst_n * 3];
    for dy in 0..dst_n {
        let yw = &axis[dy];
        let wy: f32 = yw.iter().map(|(_, w)| *w).sum();
        for dx in 0..dst_n {
            let xw = &axis[dx];
            let wx: f32 = xw.iter().map(|(_, w)| *w).sum();
            let mut acc = [0.0f32; 3];
            for &(sy, ywt) in yw {
                for &(sx, xwt) in xw {
                    let w = ywt * xwt;
                    let c = lin[sy * src_n + sx];
                    acc[0] += c[0] * w; acc[1] += c[1] * w; acc[2] += c[2] * w;
                }
            }
            let o = (dy * dst_n + dx) * 3;
            for k in 0..3 {
                let v = acc[k] / (wx * wy);
                out[o + k] = (linear_to_srgb(v) * 255.0).round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    out
}

/// Write the master atlas (and its diagnostic maps) at `atlas`^2, plus a
/// downsampled `<stem>_<n>.png` for each requested export size below the master.
fn finish_atlas(atlas: usize, report: bake::BakeReport, covered: usize, out: &PathBuf,
                jitter: f32, mottle: f32, dither: u32, style: &str, exports: &[usize]) -> Result<()> {
    let mut at = report.atlas;
    {
        let a = atlas;
        let mut cov = vec![0u8; a * a * 3];
        let mut cnt = vec![0u8; a * a * 3];
        let mx = *report.counts.iter().max().unwrap_or(&1) as f32;
        for y in 0..a { for x in 0..a {
            let i = y * a + x;
            let o = (y * a + x) * 3;                        // same frame as the atlas
            let j = o;
            let direct = report.direct[i] == 1;
            cov[j] = if direct { 255 } else if at[i].iter().sum::<f32>() > 0.0 { 90 } else { 0 };
            cov[j + 1] = if direct { 255 } else { 0 };
            cnt[o] = (report.counts[i] as f32 / mx * 255.0) as u8;
            cnt[o + 1] = cnt[o]; cnt[o + 2] = cnt[o];
        }}
        let _ = image::save_buffer(out.with_file_name(format!("{}_coverage.png", out.file_stem().unwrap().to_string_lossy())), &cov, a as u32, a as u32, image::ColorType::Rgb8);
        let _ = image::save_buffer(out.with_file_name(format!("{}_counts.png", out.file_stem().unwrap().to_string_lossy())), &cnt, a as u32, a as u32, image::ColorType::Rgb8);
        {
            // observability is a first-class output: observed / propagated / fallback
            let stem = out.file_stem().unwrap().to_string_lossy().to_string();
            let mut fmap = vec![0u8; a * a * 3];
            for y in 0..a { for x in 0..a {
                let i = y * a + x; let o = (y * a + x) * 3;
                let v = if report.direct[i] == 1 { 255 }
                        else if report.filled[i] == 1 && report.fallback[i] == 0 { 128 }
                        else { 40 };
                fmap[o] = v; fmap[o + 1] = v; fmap[o + 2] = v;
            }}
            let _ = image::save_buffer(out.with_file_name(format!("{}_observability.png", stem)), &fmap, a as u32, a as u32, image::ColorType::Rgb8);
            let fb: Vec<u8> = report.fallback.iter().map(|v| if *v == 1 { 255 } else { 0 }).collect();
            let _ = image::save_buffer(out.with_file_name(format!("{}_fallback.png", stem)), &fb, a as u32, a as u32, image::ColorType::L8);
            let d = report.direct.iter().filter(|v| **v == 1).count();
            let fl = report.filled.iter().zip(report.fallback.iter()).filter(|(f, b)| **f == 1 && **b == 0).count();
            let fb2 = report.fallback.iter().filter(|v| **v == 1).count();
            println!("observability: direct {} ({:.1}%) propagated {} fallback {} of {} occupied",
                     d, 100.0 * d as f32 / (a * a) as f32, fl, fb2, d + fl + fb2);
        }
        let nd = report.direct.iter().filter(|v| **v == 1).count();
        let mut hist = [0usize; 17];
        for &c in &report.counts { if c > 0 { hist[(c.min(16)) as usize] += 1; } }
        println!("coverage: {} direct texels ({:.1}%), max {} votes; histogram {:?}",
                 nd, 100.0 * nd as f32 / (a * a) as f32, mx as u32, &hist[1..9]);
        {
            // Smear detection (Evans 2026-12-24, job 3cd45ca5d6b9): a fill texel far from
            // any observation on its own face is a smear. Write a distance map + JSON so
            // the reviewer sees where propagation painted instead of the camera.
            let stem = out.file_stem().unwrap().to_string_lossy().to_string();
            let s = &report.smear;
            let mut sm = vec![0u8; a * a];
            for i in 0..a * a {
                if report.direct[i] == 1 { sm[i] = 0; continue; }
                if report.fallback[i] == 1 { sm[i] = 255; continue; }
                let d = report.fill_dist[i];
                sm[i] = if d == u16::MAX { 255 } else { (d as u32 * 255 / 64).min(255) as u8 };
            }
            let _ = image::save_buffer(out.with_file_name(format!("{}_smear.png", stem)), &sm, a as u32, a as u32, image::ColorType::L8);
            let worst_json: Vec<serde_json::Value> = s.worst.iter()
                .map(|(g, f, d)| serde_json::json!({"group": g, "far_fraction": f, "max_dist": d}))
                .collect();
            let sj = serde_json::json!({
                "total": s.total, "direct": s.direct, "propagated": s.propagated, "fallback": s.fallback,
                "far_thresh_px": s.far_thresh, "far": s.far,
                "far_fraction": if s.total > 0 { s.far as f64 / s.total as f64 } else { 0.0 },
                "max_dist_px": s.max_dist, "worst": worst_json,
            });
            let _ = std::fs::write(out.with_file_name(format!("{}_smear.json", stem)),
                                   serde_json::to_string_pretty(&sj).unwrap_or_default());
            let worst_txt: Vec<String> = s.worst.iter()
                .map(|(g, f, d)| format!("g{} {:.1}% / {}px", g, 100.0 * f, d)).collect();
            let warn = if s.far as f64 > 0.005 * s.total.max(1) as f64 { " WARNING" } else { "" };
            println!("smear:{} {} of {} face texels ({:.2}%) sit >{} px from any observation on their face; max {} px; worst {}",
                     warn, s.far, s.total,
                     100.0 * s.far as f32 / s.total.max(1) as f32,
                     s.far_thresh, s.max_dist,
                     if worst_txt.is_empty() { "none".to_string() } else { worst_txt.join(", ") });
        }
    }
    // despill, matching the Blender oracle: knock green back to the max of r/b.
    // OFF by default: it rewrites legitimate greens (a pure (0,255,0) plane exports as
    // (0,12,0)) and it invalidated the face-colour reproduction test. Enable with
    // DUSTBAKE_DESPILL=1 when the sheet really does have a green fringe.
    if std::env::var("DUSTBAKE_DESPILL").ok().as_deref() == Some("1") {
        for c in at.iter_mut() {
            let rb = c[0].max(c[2]);
            if c[1] > rb + 0.05 { c[1] = rb + 0.05; }
        }
    }
    // look knobs: preset overrides, then explicit ones
    let (mut jit, mut mot, mut dit, mut fill) = (jitter, mottle, dither, 96usize);
    match style {
        "house"   => { jit = 2.0; mot = 0.05; dit = 5; }
        "clean"   => { jit = 0.0; mot = 0.0;  dit = 0; }
        "dirty"   => { jit = 4.0; mot = 0.10; dit = 4; }
        _ => {}
    }
    let _ = fill; fill = 96;
    if mot > 0.0 {
        // low-frequency value noise: makes the facet edges stop reading as edges
        let n = atlas as f32;
        for y in 0..atlas { for x in 0..atlas {
            let u = x as f32 / n * 7.0; let v = y as f32 / n * 7.0;
            let i0 = (u.floor() as i32, v.floor() as i32);
            let f = (u.fract(), v.fract());
            let h = |a: i32, b: i32| { let s = (a as f32 * 127.1 + b as f32 * 311.7).sin() * 43758.5453; s.fract() };
            let (fx, fy) = (f.0*f.0*(3.0-2.0*f.0), f.1*f.1*(3.0-2.0*f.1));
            let v00 = h(i0.0, i0.1); let v10 = h(i0.0+1, i0.1);
            let v01 = h(i0.0, i0.1+1); let v11 = h(i0.0+1, i0.1+1);
            let nv = (v00*(1.0-fx)+v10*fx)*(1.0-fy) + (v01*(1.0-fx)+v11*fx)*fy;
            let d = (nv - 0.5) * mot;
            let c = &mut at[y * atlas + x];
            c[0] = (c[0]+d).clamp(0.0,1.0); c[1] = (c[1]+d).clamp(0.0,1.0); c[2] = (c[2]+d).clamp(0.0,1.0);
        }}
    }
    if dit > 0 {
        let q = ((1u32 << dit) - 1) as f32;
        let bayer = [[0u32,8,2,10],[12,4,14,6],[3,11,1,9],[15,7,13,5]];
        for y in 0..atlas { for x in 0..atlas {
            let t = (bayer[y%4][x%4] as f32 + 0.5) / 16.0 - 0.5;
            let c = &mut at[y * atlas + x];
            for k in 0..3 { c[k] = ((c[k]*q + t).round() / q).clamp(0.0,1.0); }
        }}
    }
    let _ = (jit, );
    let mut buf = vec![0u8; atlas * atlas * 3];
    for y in 0..atlas {
        for x in 0..atlas {
            let c = if std::env::var("DUSTBAKE_FLIPEXPORT").ok().as_deref() == Some("1") {
                at[(atlas - 1 - y) * atlas + x]   // the original, wrong behaviour
            } else { at[y * atlas + x] };
            let o = (y * atlas + x) * 3;
            buf[o] = (c[0].clamp(0.0, 1.0) * 255.0) as u8;
            buf[o + 1] = (c[1].clamp(0.0, 1.0) * 255.0) as u8;
            buf[o + 2] = (c[2].clamp(0.0, 1.0) * 255.0) as u8;
        }
    }
    image::save_buffer(&out, &buf, atlas as u32, atlas as u32, image::ColorType::Rgb8)?;

    // Export sizes: downsampled copies of the finished master, never a second bake.
    let stem = out.file_stem().map(|s| s.to_string_lossy().to_string()).unwrap_or_else(|| "atlas".into());
    let mut seen_exports: Vec<usize> = Vec::new();
    for &n in exports {
        if n == atlas || seen_exports.contains(&n) { continue; }
        if n > atlas {
            eprintln!("export atlas {n} > master {atlas}: not upsampling; keeping the master size");
            continue;
        }
        let small = downsample_srgb_box(&buf, atlas, n);
        let p = out.with_file_name(format!("{stem}_{n}.png"));
        image::save_buffer(&p, &small, n as u32, n as u32, image::ColorType::Rgb8)?;
        println!("export: atlas {n}^2 (box, linear light) -> {}", p.display());
        seen_exports.push(n);
    }
    println!("bake: {} texels, atlas {atlas}^2 -> {}", covered, out.display());
    Ok(())
}

fn main() -> Result<()> {
    match Cli::parse().cmd {
        Cmd::Normals { glb, out, views: n, tile, cols } => {
            let meshes = geom::load(&glb)?;
            let bbox = fit::robust_bbox(&meshes);
            let centre = bbox.center();
            let list = views::golden(n, -70.0, 70.0);
            let rows = (n + cols - 1) / cols;
            let (w, h) = (cols * tile, rows * tile);
            let mut sheet = vec![0u8; w * h * 3];
            for (i, (az, el)) in list.iter().enumerate() {
                let cam = fit::fit_camera(&meshes, *az, *el, &bbox, 1.08, 1.0).0;
                let t = normals::render(&meshes, &cam, tile);
                let (ox, oy) = ((i % cols) * tile, (i / cols) * tile);
                for y in 0..tile {
                    let src = y * tile * 3;
                    let dst = ((oy + y) * w + ox) * 3;
                    sheet[dst..dst + tile * 3].copy_from_slice(&t[src..src + tile * 3]);
                }
            }
            image::save_buffer(&out, &sheet, w as u32, h as u32, image::ColorType::Rgb8)?;
            println!("normals: {n} views, {w}x{h} -> {}", out.display());
        }
        Cmd::Capture { glb, plan, out } => {
            capture::run(&glb, &plan, &out)?;
        }
        Cmd::Plan { glb, max_cams, min_sep, views_forced } => {
            let meshes = geom::load(&glb)?;
            let (mn, mx) = geom::bounds(&meshes);
            let centre = [(mn[0]+mx[0])/2.0, (mn[1]+mx[1])/2.0, (mn[2]+mx[2])/2.0];
            let size = (mx[0]-mn[0]).max(mx[1]-mn[1]).max(mx[2]-mn[2]);
            let forced: Vec<(f32, f32)> = views_forced.iter()
                .map(|v| parse_view_spec(v))
                .collect::<Result<Vec<_>>>()?;
            let (cams, unreachable) = plan::greedy(&meshes, centre, size, max_cams, min_sep, &forced);
            println!("plan: {} cameras, {} faces unreachable: {:?}", cams.len(), unreachable,
                     cams.iter().map(|(a,e)| format!("{a:.0}/{e:+.0}")).collect::<Vec<_>>());
        }
        Cmd::Views { glb, out, views: n, tile, cols, layout, elev, labels, no_labels } => {
            let labels = labels && !no_labels;
            let (cs, size, parts, rects) = cams(&glb, n, &layout, elev)?;
            if let Ok(p) = std::env::var("DUSTBAKE_CAMS") {
                let _ = std::fs::write(p, cams_json_string(&cs, rects.as_deref()));
            }
            let meshes = geom::load(&glb)?;
            // Variable-tile manifest: each panel has its own rect (and tile size).
            // Legacy manifest/CLI: a uniform cols x rows grid of square `tile`s.
            let uniform_rects: Option<Vec<bake::Rect>> = if rects.is_some() { None } else {
                let rows = (cs.len() + cols - 1) / cols;
                Some((0..cs.len()).map(|i| bake::Rect { x: (i % cols) * tile, y: (i / cols) * tile, w: tile, h: tile.min(tile) })
                    .map(|r| { let _ = rows; r }).collect())
            };
            let mut planes: Vec<(bake::Rect, Vec<f32>)> = Vec::new();
            for (i, c) in cs.iter().enumerate() {
                let r = rects.as_ref().and_then(|rs| rs.get(i).copied())
                    .unwrap_or_else(|| uniform_rects.as_ref().unwrap()[i]);
                let d = views::render_rect(&meshes, c, r.w, r.h);
                let (zlo, zhi) = views::z_range(&meshes, c);
                planes.push((r, d.normalised_range(zlo, zhi)));
            }
            // Per-view evidence at each camera's declared aspect (issue #1): the
            // contact sheet stays a uniform grid for MOSS/bake, while the evidence
            // files record the fitted frame and the aspect policy per camera.
            if let Ok(dir) = std::env::var("DUSTBAKE_EVIDENCE_DIR") {
                let bbox = fit::robust_bbox(&meshes);
                let margin = std::env::var("DUSTBAKE_PAD").ok().and_then(|v| v.parse().ok()).unwrap_or(1.2f32);
                let edir = PathBuf::from(&dir);
                std::fs::create_dir_all(&edir)?;
                let mut ev_meta = Vec::new();
                for (i, c) in cs.iter().enumerate() {
                    let aspect = if std::env::var("DUSTBAKE_ASPECT_POLICY").ok().as_deref() == Some("off") {
                        1.0
                    } else { fit::aspect_policy(c.fwd, &bbox) };
                    let (ec, ef) = fit::refit_camera(&meshes, c, &bbox, margin, aspect);
                    let (ew, eh) = if let Some(rs) = &rects {
                        (rs[i].w, rs[i].h)
                    } else {
                        (((tile as f32 * aspect).round() as usize).max(1), tile)
                    };
                    let d = views::render_rect(&meshes, &ec, ew, eh);
                    let (zlo, zhi) = views::z_range(&meshes, &ec);
                    let bytes: Vec<u8> = d.normalised_range(zlo, zhi).into_iter().map(|v| (v.clamp(0.0, 1.0) * 255.0) as u8).collect();
                    save_gray(&edir.join(format!("depth_{:02}.png", i)), &bytes, ew, eh)?;
                    ev_meta.push(serde_json::json!({
                        "index": i,
                        "pos": ec.pos, "right": ec.right, "up": ec.up, "fwd": ec.fwd,
                        "scale": ec.scale, "aspect": ec.aspect,
                        "width_m": ef.width_m, "height_m": ef.height_m,
                        "margin": ef.margin, "fill": ef.fill,
                        "file": format!("depth_{:02}.png", i),
                    }));
                }
                let meta = serde_json::json!({
                    "bbox": {"min": bbox.min, "max": bbox.max, "center": bbox.center(), "size": bbox.size()},
                    "margin": margin,
                    "policy": fit::ASPECT_POLICY,
                    "views": ev_meta,
                });
                std::fs::write(edir.join("fit.json"), serde_json::to_string_pretty(&meta)?)?;
            }
            let (mut px, w, h) = if let Some(rs) = &rects {
                // Arbitrary rect packs (th-kss) may not reach 2048 or a multiple of 64;
                // pad the sheet up to SHEET_ALIGN (the planner's viewcov::SHEET_ALIGN)
                // so depth.png, MOSS resolution and cams.json rects share one grid.
                const ALIGN: usize = 64;
                let raw_w = rs.iter().map(|r| r.x + r.w).max().unwrap_or(1).max(1);
                let raw_h = rs.iter().map(|r| r.y + r.h).max().unwrap_or(1).max(1);
                let w = ((raw_w + ALIGN - 1) / ALIGN) * ALIGN;
                let h = ((raw_h + ALIGN - 1) / ALIGN) * ALIGN;
                let mut px = vec![0u8; w * h];
                for (r, plane) in rs.iter().zip(planes.iter()) {
                    for y in 0..r.h {
                        for x in 0..r.w {
                            let v = plane.1[y * r.w + x];
                            if r.x + x < w && r.y + y < h {
                                px[(r.y + y) * w + r.x + x] = (v.clamp(0.0, 1.0) * 255.0) as u8;
                            }
                        }
                    }
                }
                (px, w, h)
            } else {
                let pv: Vec<Vec<f32>> = planes.iter().map(|(_, p)| p.clone()).collect();
                views::sheet(&pv, tile, cols)
            };
            if labels {
                for (i, c) in cs.iter().enumerate() {
                    let r = rects.as_ref().and_then(|rs| rs.get(i).copied())
                        .unwrap_or_else(|| uniform_rects.as_ref().unwrap()[i]);
                    let sc = (r.w.min(r.h) / 170).max(1);
                    let txt = views::camera_label(c.fwd);
                    let x = r.x + 8 * sc;
                    let y = r.y + 6 * sc;
                    label::draw_text(&mut px, w, h, x, y, sc, &txt);
                }
            }
            save_gray(&out, &px, w, h)?;
            println!("views: {n} cameras, {parts} parts, object {size:.3} m, sheet {w}x{h} -> {}", out.display());
        }
        Cmd::Bake { glb, sheet, out, views: n, atlas, export_atlas, cols, layout, elev, key, key_tol, vote, jitter, mottle, dither, style, region_best } => {
            let meshes = geom::load(&glb)?;
            let mut manifest_rects: Option<Vec<bake::Rect>> = None;
            let cs: Vec<views::Camera> = match std::env::var("DUSTBAKE_MANIFEST") {
                Ok(p) => {
                    let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&p)?)?;
                    manifest_rects = parse_rects(&v);
                    parse_cams(&v)
                }
                Err(_) => cams(&glb, n, &layout, elev)?.0,
            };
            if let Ok(p) = std::env::var("DUSTBAKE_CAMS") {
                let _ = std::fs::write(p, cams_json_string(&cs, manifest_rects.as_deref()));
            }
            let img = image::open(&sheet)?.to_rgb8();
            let (sw, sh) = (img.width() as usize, img.height() as usize);
            let rects: Vec<bake::Rect> = match manifest_rects {
                Some(rs) if rs.len() == cs.len() => rs,
                _ => {
                    let rows = (cs.len() + cols - 1) / cols;
                    let cw = sw / cols.max(1);
                    let ch = sh / rows.max(1);
                    (0..cs.len()).map(|i| bake::Rect { x: (i % cols) * cw, y: (i / cols) * ch, w: cw, h: ch }).collect()
                }
            };
            let depths: Vec<views::Depth> = cs.iter().zip(rects.iter())
                .map(|(c, r)| views::render_rect(&meshes, c, r.w, r.h)).collect();
            let kv: Vec<f32> = key.split(',').map(|s| s.trim().parse().unwrap_or(0.0)).collect();
            let mask_tol: f32 = std::env::var("DUSTBAKE_MASK_TOL").ok()
                .and_then(|v| v.parse().ok()).unwrap_or(0.07);
            let mask = bake::auto_mask(img.as_raw(), sw, sh, &rects, mask_tol, 2);
            println!("auto-key: {:.1}% of the sheet is background (flood-filled, eroded 2px)",
                     100.0 * mask.iter().filter(|v| **v == 0).count() as f32 / mask.len() as f32);
            // registration: depth frame bbox -> generated frame bbox, per view
            let mut reg = Vec::new();
            for i in 0..cs.len() {
                reg.push(bake::registration(&depths[i], img.as_raw(), sw, sh, rects[i], &mask, 0.125));
                if i == 0 && std::env::var("DUSTBAKE_DEBUG").is_ok() {
                    let r = reg[0];
                    eprintln!("reg[0]: depth u {:.3}..{:.3} v {:.3}..{:.3} | sheet u {:.3}..{:.3} v {:.3}..{:.3}",
                              r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]);
                }
            }
            if std::env::var("DUSTBAKE_MANIFEST").is_ok()
                && std::env::var("DUSTBAKE_MANIFEST_REG").ok().as_deref() != Some("1") {
                // Calibrated cameras: the sheet's own framing is the truth, so the
                // depth frame and the generated frame coincide. Measured (bbox)
                // registration is opt-in: it stretches every sample when the two
                // boxes differ for any reason at all, which misplaces detail.
                for r in reg.iter_mut() { *r = [0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0]; }
            }
            let region = region_best.as_ref().map(|s| {
                let v: Vec<f32> = s.split(',').filter_map(|x| x.trim().parse().ok()).collect();
                [v[0], v[1], v[2], v[3], v[4], v[5]]
            });
            let sheet_obj = bake::Sheet {
                rgb: img.as_raw().to_vec(), w: sw, h: sh, rects: rects.clone(),
                mask: Some(mask), key: [kv[0], kv[1], kv[2]],
                key_tol: std::env::var("DUSTBAKE_KEY_TOL").ok().and_then(|v| v.parse().ok()).unwrap_or(key_tol),
            };
            let views: Vec<bake::ViewRef> = (0..cs.len()).map(|i| bake::ViewRef {
                sheet: 0, panel: i, cam: cs[i], depth: depths[i].clone(), reg: reg[i],
            }).collect();
            let b = bake::Bake {
                region, vote: match vote.as_str() { "min" => bake::Vote::Min, "best" => bake::Vote::Best, "weighted" => bake::Vote::Weighted, "headon" => bake::Vote::HeadOn, "wmedian" => bake::Vote::WMedian, "coherent" => bake::Vote::Coherent, "blend" => bake::Vote::Blend, _ => bake::Vote::Median },
                jitter, sheets: vec![sheet_obj], views, atlas,
                depth_tol: std::env::var("DUSTBAKE_DEPTH_TOL").ok().and_then(|v| v.parse().ok()).unwrap_or(0.0),
            };
            let tx = bake::texels(&meshes, atlas);
            let report = b.run_report(&tx);
            finish_atlas(atlas, report, tx.iter().count(), &out, jitter, mottle, dither, &style, &export_atlas)?;
        }
        Cmd::BakeGroups { glb, groups, out, atlas, export_atlas, key, key_tol, vote, region_best, jitter, mottle, dither, style } => {
            let meshes = geom::load(&glb)?;
            let manifest: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&groups)
                .with_context(|| format!("read groups manifest {}", groups.display()))?)?;
            let base = groups.parent().unwrap_or(Path::new("."));
            let passes = manifest["passes"].as_array()
                .ok_or_else(|| anyhow::anyhow!("groups manifest has no passes[]"))?;
            let kv: Vec<f32> = key.split(',').map(|s| s.trim().parse().unwrap_or(0.0)).collect();
            let key3 = [kv[0], kv[1], kv[2]];
            let ktol = std::env::var("DUSTBAKE_KEY_TOL").ok().and_then(|v| v.parse().ok()).unwrap_or(key_tol);
            let dtol = std::env::var("DUSTBAKE_DEPTH_TOL").ok().and_then(|v| v.parse().ok()).unwrap_or(0.0);
            let mut sheets: Vec<bake::Sheet> = Vec::new();
            let mut views: Vec<bake::ViewRef> = Vec::new();
            let mut total_views = 0usize;

            for p in passes {
                let name = p["name"].as_str().unwrap_or("pass");
                let cols = p["cols"].as_u64().unwrap_or(1) as usize;
                let rows = p["rows"].as_u64().unwrap_or(1) as usize;
                let tile = p["tile"].as_u64().unwrap_or(512) as usize;
                let cams = parse_cams(&p["views"]);
                if cams.len() > cols * rows {
                    anyhow::bail!("pass {name}: {} cameras in a {cols}x{rows} grid", cams.len());
                }
                let paint_name = p.get("paint").and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| format!("{name}_paint.png"));
                let paint_path = base.join(&paint_name);
                let img = image::open(&paint_path)
                    .with_context(|| format!("open paint {} (did the generator run?)", paint_path.display()))?
                    .to_rgb8();
                let (sw, sh) = (img.width() as usize, img.height() as usize);
                if sw % cols != 0 || sh % rows != 0 {
                    anyhow::bail!("pass {name}: paint {sw}x{sh} does not divide into {cols}x{rows}");
                }
                let _ = tile;
                let cw = sw / cols;
                let ch = sh / rows;
                let rects: Vec<bake::Rect> = (0..cams.len())
                    .map(|i| bake::Rect { x: (i % cols) * cw, y: (i / cols) * ch, w: cw, h: ch })
                    .collect();
                let mask_tol: f32 = std::env::var("DUSTBAKE_MASK_TOL").ok()
                    .and_then(|v| v.parse().ok()).unwrap_or(0.07);
                let mask = bake::auto_mask(img.as_raw(), sw, sh, &rects, mask_tol, 2);
                let depths: Vec<views::Depth> = cams.iter().zip(rects.iter())
                    .map(|(c, r)| views::render_rect(&meshes, c, r.w, r.h)).collect();
                let mut reg = Vec::new();
                for i in 0..cams.len() {
                    reg.push(bake::registration(&depths[i], img.as_raw(), sw, sh, rects[i], &mask, 0.125));
                }
                let si = sheets.len();
                sheets.push(bake::Sheet {
                    rgb: img.as_raw().to_vec(), w: sw, h: sh, rects: rects.clone(),
                    mask: Some(mask), key: key3, key_tol: ktol,
                });
                for i in 0..cams.len() {
                    views.push(bake::ViewRef {
                        sheet: si, panel: i, cam: cams[i], depth: depths[i].clone(), reg: reg[i],
                    });
                }
                total_views += cams.len();
                println!("bake-groups: pass {name} {cols}x{rows} {sw}x{sh}, {} cameras", cams.len());
            }
            let region = region_best.as_ref().map(|s| {
                let v: Vec<f32> = s.split(',').filter_map(|x| x.trim().parse().ok()).collect();
                [v[0], v[1], v[2], v[3], v[4], v[5]]
            });
            println!("bake-groups: {} passes, {} views, {} sheets", sheets.len(), total_views, sheets.len());
            let b = bake::Bake {
                region,
                vote: match vote.as_str() { "min" => bake::Vote::Min, "best" => bake::Vote::Best, "weighted" => bake::Vote::Weighted, "headon" => bake::Vote::HeadOn, "wmedian" => bake::Vote::WMedian, "coherent" => bake::Vote::Coherent, "blend" => bake::Vote::Blend, _ => bake::Vote::Median },
                jitter, sheets, views, atlas, depth_tol: dtol,
            };
            let tx = bake::texels(&meshes, atlas);
            let report = b.run_report(&tx);
            finish_atlas(atlas, report, tx.iter().count(), &out, jitter, mottle, dither, &style, &export_atlas)?;
        }
        Cmd::Check { glb, atlas, sheet, out, views: n, cols, layout, elev, key, key_tol, tile } => {
            let (cs, _size, _, _rects) = cams(&glb, n, &layout, elev)?;
            if let Ok(p) = std::env::var("DUSTBAKE_CAMS") {
                let rows: Vec<String> = cs.iter().map(|c| format!(
                    "{{\"pos\":[{:.6},{:.6},{:.6}],\"right\":[{:.6},{:.6},{:.6}],\"up\":[{:.6},{:.6},{:.6}],\"fwd\":[{:.6},{:.6},{:.6}],\"scale\":{:.6},\"aspect\":{:.4}}}",
                    c.pos[0],c.pos[1],c.pos[2], c.right[0],c.right[1],c.right[2],
                    c.up[0],c.up[1],c.up[2], c.fwd[0],c.fwd[1],c.fwd[2], c.scale, c.aspect)).collect();
                let _ = std::fs::write(p, format!("[{}]", rows.join(",")));
            }
            let meshes = geom::load(&glb)?;
            let at = image::open(&atlas)?.to_rgb8();
            let an = at.width() as usize;
            let sh = image::open(&sheet)?.to_rgb8();
            let (sw, shh) = (sh.width() as usize, sh.height() as usize);
            let kv: Vec<f32> = key.split(',').map(|s| s.trim().parse().unwrap_or(0.0)).collect();
            let cw = sw / cols; let chh = shh / ((cs.len() + cols - 1) / cols);
            let mut reg = Vec::new();
            // Calibrated manifest mode: the sheet was rendered through exactly these
            // cameras (same ortho_scale, same frame), so panel -> render is the identity.
            // The bbox stretch below is for sheets whose framing differs (a MOSS redraw);
            // on a calibrated sheet it re-registers an already registered pair, and it
            // reads the sheet bbox from row chh/8 down (the label strip of a
            // `views --labels` sheet) — clipping any object that reaches the top eighth
            // (QR fixture views 1/3/14).
            let calibrated = layout.ends_with(".json") && Path::new(&layout).exists();
            for i in 0..cs.len() {
                if calibrated {
                    reg.push([0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0]);
                    continue;
                }
                let d = views::render(&meshes, &cs[i], tile);
                let (mut dx0, mut dx1, mut dy0, mut dy1) = (1f32, 0f32, 1f32, 0f32);
                for py in 0..d.h { for px in 0..d.w {
                    if d.mask[py * d.w + px] == 1 {
                        let u = px as f32 / d.w as f32; let v = 1.0 - py as f32 / d.h as f32;
                        dx0 = dx0.min(u); dx1 = dx1.max(u); dy0 = dy0.min(v); dy1 = dy1.max(v);
                    }
                }}
                let (mut gx0, mut gx1, mut gy0, mut gy1) = (1f32, 0f32, 1f32, 0f32);
                for y in (chh/8)..chh { for x in 0..cw {
                    let sx = (i % cols) * cw + x; let sy = (i / cols) * chh + y;
                    let o = (sy * sw + sx) * 3;
                    let c = [sh.as_raw()[o] as f32/255.0, sh.as_raw()[o+1] as f32/255.0, sh.as_raw()[o+2] as f32/255.0];
                    let kd = ((c[0]-kv[0]).powi(2)+(c[1]-kv[1]).powi(2)+(c[2]-kv[2]).powi(2)).sqrt();
                    if kd > key_tol {
                        let u = x as f32 / cw as f32; let v = 1.0 - y as f32 / chh as f32;
                        gx0 = gx0.min(u); gx1 = gx1.max(u); gy0 = gy0.min(v); gy1 = gy1.max(v);
                    }
                }}
                reg.push([dx0, dx1, dy0, dy1, gx0, gx1, gy0, gy1]);
            }
            let (rep, cmp) = check::run(&meshes, &cs, at.as_raw(), an, sh.as_raw(), sw, shh, cols,
                                        [kv[0], kv[1], kv[2]], key_tol, tile, &reg)?;
            std::fs::write(&out, serde_json::to_string_pretty(&rep)?)?;
            cmp.save(out.with_extension("compare.png"))?;
            println!("check: {} views, min iou {:.3}, min corr {:.3}, ok {} -> {}",
                     rep.views.len(), rep.min_iou, rep.min_corr, rep.ok, out.display());
            for v in &rep.views {
                println!("  view {}: iou {:.3} corr {:.3} diff {:.3} covered {:.3}",
                         v.view, v.iou, v.corr, v.mean_abs_diff, v.covered);
            }
            if !rep.ok { std::process::exit(2); }
        }
        Cmd::Select { glb, out, candidates, pick, atlas, probe, min_cos, min_sep, axial } => {
            let meshes = geom::load(&glb)?;
            let (mn, mx) = geom::robust_bounds(&meshes);
            let center = [(mn[0]+mx[0])/2.0, (mn[1]+mx[1])/2.0, (mn[2]+mx[2])/2.0];
            let size = (mx[0]-mn[0]).max(mx[1]-mn[1]).max(mx[2]-mn[2]);
            let tex = bake::texels(&meshes, atlas);
            {
                use std::collections::HashSet;
                let mut uniq: HashSet<(u32,u32)> = HashSet::new();
                for tx in &tex { uniq.insert((tx.x, tx.y)); }
                println!("select: {} texels at {}^2 covering {} distinct atlas pixels (overlap x{:.2})",
                         tex.len(), atlas, uniq.len(), tex.len() as f32 / uniq.len().max(1) as f32);
            }
            println!("select: {} texels at {}^2, {} candidate cameras, pick {}", tex.len(), atlas, candidates, pick);
            // candidate directions: golden spiral over the whole sphere (az sets), elevation from asin
            let mut sets: Vec<Vec<u32>> = Vec::with_capacity(candidates);
            let mut cams: Vec<views::Camera> = Vec::with_capacity(candidates);
            // axial candidates first (az 0/90/180/270, el 0): straight-on front/back/sides
            let mut cand_list: Vec<(f32, f32)> = Vec::new();
            if axial { for a in [0.0f32, 90.0, 180.0, 270.0] { cand_list.push((a, 0.0)); } }
            let n_extra = candidates.saturating_sub(cand_list.len());
            for i in 0..n_extra {
                let z = 1.0 - 2.0 * (i as f32 + 0.5) / n_extra.max(1) as f32;
                let el = z.clamp(-1.0, 1.0).asin().to_degrees();
                let az = (i as f32 * 137.507) % 360.0;
                cand_list.push((az, el));
            }
            let candidates = cand_list.len();
            for (i, &(az, el)) in cand_list.iter().enumerate() {
                let _ = i;
                // frame the bounding SPHERE: a box 0.6x0.6x0.7 seen diagonally is 1.1 wide,
                // so 1.08 x the longest edge crops the corners and they can never be seen
                let pad: f32 = std::env::var("DUSTBAKE_PAD").ok().and_then(|v| v.parse().ok()).unwrap_or(1.75);
                let cam = views::camera(az, el, center, size * 4.0, size * pad);
                let d = views::render(&meshes, &cam, probe);
                let tol = cam.scale / probe as f32 * 1.5;
                let mut vis: Vec<u32> = Vec::new();
                for (ti, t) in tex.iter().enumerate() {
                    let nd = t.n[0]*cam.fwd[0] + t.n[1]*cam.fwd[1] + t.n[2]*cam.fwd[2];
                    // some assets ship inconsistent winding (container top/bottom flipped):
                    // treat faces as double-sided when asked, since the depth test still
                    // rejects anything hidden behind the nearest surface
                    let facing = if std::env::var("DUSTBAKE_DOUBLE_SIDED").is_ok() { nd.abs() } else { -nd };
                    if facing < min_cos { continue; }
                    let (x, y, zz) = cam.project(t.p);
                    let (u, v) = cam.uv(x, y);
                    if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { continue; }
                    let px = ((u * probe as f32) as usize).min(probe - 1);
                    let py = (((1.0 - v) * probe as f32) as usize).min(probe - 1);
                    let idx = py * probe + px;
                    if d.mask[idx] == 0 { continue; }
                    if zz > d.z[idx] + tol { continue; }
                    vis.push(ti as u32);
                }
                sets.push(vis); cams.push(cam);
            }
            let mut covered = vec![false; tex.len()];
            let mut chosen: Vec<usize> = Vec::new();
            if axial {
                // straight-on level views first: engines/caps need an axial shot or the
                // texture is guessed (AZ 198 EL -6 left the thrusters cockeyed)
                for ci in 0..4usize.min(sets.len()) {
                    for &ti in &sets[ci] { covered[ti as usize] = true; }
                    chosen.push(ci);
                    println!("  axial: cand {:4} az {:5.1} el {:+5.1}  (union {}/{})",
                             ci, cand_list[ci].0, cand_list[ci].1,
                             covered.iter().filter(|c| **c).count(), tex.len());
                }
            }
            let cos_sep = (min_sep.to_radians()).cos();
            let far_enough = |ci: usize, chosen: &Vec<usize>| -> bool {
                chosen.iter().all(|&cj| {
                    let a = &cams[ci].fwd; let b = &cams[cj].fwd;
                    a[0]*b[0] + a[1]*b[1] + a[2]*b[2] < cos_sep
                })
            };
            for _ in 0..pick.saturating_sub(chosen.len()) {
                let mut best = (usize::MAX, 0usize);
                let mut best_any = (usize::MAX, 0usize);
                for (ci, s) in sets.iter().enumerate() {
                    if chosen.contains(&ci) { continue; }
                    let gain = s.iter().filter(|&&ti| !covered[ti as usize]).count();
                    if gain > best_any.1 { best_any = (ci, gain); }
                    if far_enough(ci, &chosen) && gain > best.1 { best = (ci, gain); }
                }
                if best.0 == usize::MAX { best = best_any; }   // no spread left: take best gain
                if best.0 == usize::MAX { break; }
                for &ti in &sets[best.0] { covered[ti as usize] = true; }
                chosen.push(best.0);
                let (az, el) = cand_list[best.0];
                println!("  pick {:2}: cand {:4} az {:5.1} el {:+5.1}  +{}  (union {}/{})",
                         chosen.len(), best.0, az, el, best.1,
                         covered.iter().filter(|c| **c).count(), tex.len());
            }
            let pad: f32 = std::env::var("DUSTBAKE_PAD").ok().and_then(|v| v.parse().ok()).unwrap_or(1.75);
            // Tighten each chosen camera's frame to the bbox of what it actually sees:
            // fixed square frames left the LastToll ship filling 25% of each panel (75% green).
            let rows: Vec<String> = chosen.iter().map(|&ci| {
                let c = &cams[ci];
                // percentile bounds (1%..99%): a stray far part inflated the plain bbox
                // (select said 60% of frame; the hull actually filled 26%)
                // bbox from the mesh VERTICES, not just covered texels: small parts (the
                // engines) can have no texel centre at this atlas size and fell outside.
                let mut us: Vec<f32> = Vec::new(); let mut vs: Vec<f32> = Vec::new();
                let m = (mx[0]-mn[0]).max(mx[1]-mn[1]).max(mx[2]-mn[2]) * 0.50;
                for mesh in &meshes {
                    for p in &mesh.positions {
                        if p[0] < mn[0]-m || p[0] > mx[0]+m || p[1] < mn[1]-m || p[1] > mx[1]+m
                           || p[2] < mn[2]-m || p[2] > mx[2]+m { continue; }
                        let (x, y, _) = c.project(*p);
                        let (u, v) = c.uv(x, y); us.push(u); vs.push(v);
                    }
                }
                us.sort_by(|a, b| a.total_cmp(b)); vs.sort_by(|a, b| a.total_cmp(b));
                // FULL extent of what this camera saw, not a percentile: trimming the 1%
                // outliers cut the protruding engines out of the frame.
                let (u0, u1) = if us.is_empty() { (0.0, 1.0) } else { (us[0], us[us.len()-1]) };
                let (v0, v1) = if vs.is_empty() { (0.0, 1.0) } else { (vs[0], vs[vs.len()-1]) };
                let ext = (u1 - u0).max(v1 - v0).max(0.05);
                let scale = c.scale * ext * 1.30;   // 10% margin
                format!("{{\"pos\":[{:.6},{:.6},{:.6}],\"right\":[{:.6},{:.6},{:.6}],\"up\":[{:.6},{:.6},{:.6}],\"fwd\":[{:.6},{:.6},{:.6}],\"scale\":{:.6},\"aspect\":{:.4}}}",
                    c.pos[0],c.pos[1],c.pos[2], c.right[0],c.right[1],c.right[2], c.up[0],c.up[1],c.up[2], c.fwd[0],c.fwd[1],c.fwd[2], scale, c.aspect)
            }).collect();
            std::fs::write(&out, format!("[{}]", rows.join(",")))?;
            // re-check: visibility with the TIGHTENED frames must not lose texels
            {
                let mut cov2 = vec![false; tex.len()];
                for &ci in &chosen {
                    let c = &cams[ci];
                    let (mut u0, mut u1, mut v0, mut v1) = (1f32, 0f32, 1f32, 0f32);
                    for (ti, tx) in tex.iter().enumerate() {
                        if !covered[ti] { continue; }
                        let (x, y, _) = c.project(tx.p);
                        let (uu, vv) = c.uv(x, y);
                        u0 = u0.min(uu); u1 = u1.max(uu);
                        v0 = v0.min(vv); v1 = v1.max(vv);
                    }
                    let ext = (u1-u0).max(v1-v0).max(0.05);
                    let sc = c.scale * ext * 1.10;
                    let d = views::render(&meshes, c, probe);
                    let _ = &d;
                    // use existing candidate set for this camera (same direction)
                    for tx_i in sets[ci].iter() {
                        let tx = &tex[*tx_i as usize];
                        let (x, y, _) = c.project(tx.p);
                        let u = 0.5 + x / sc; let v = 0.5 + y * c.aspect / sc;
                        if (0.0..1.0).contains(&u) && (0.0..1.0).contains(&v) { cov2[*tx_i as usize] = true; }
                    }
                }
                println!("select: with tightened frames union is {:.1}% of texels (was {:.1}%)",
                         100.0 * cov2.iter().filter(|x| **x).count() as f32 / tex.len() as f32,
                         100.0 * covered.iter().filter(|x| **x).count() as f32 / tex.len() as f32);
            }
            let mut allcov = vec![false; tex.len()];
            for s in &sets { for &ti in s { allcov[ti as usize] = true; } }
            let unw = allcov.iter().filter(|c| !**c).count();
            let mut inw_all = 0usize; let mut inw_unseen = 0usize;
            for (ti, tx) in tex.iter().enumerate() {
                let d = tx.p[0]-center[0] + 0.0;
                let _ = d;
                let inward = (tx.p[0]-center[0])*tx.n[0] + (tx.p[1]-center[1])*tx.n[1] + (tx.p[2]-center[2])*tx.n[2] < 0.0;
                if inward { inw_all += 1; if !allcov[ti] { inw_unseen += 1; } }
            }
            println!("select: upper bound — union over ALL {} candidates is {:.1}% of texels (unseen {} of {})",
                     candidates, 100.0 * (tex.len()-unw) as f32 / tex.len() as f32, unw, tex.len());
            println!("select: inward-facing normals: {} texels total, {} of them unseen", inw_all, inw_unseen);
            let mut bins = [0usize; 6]; // +x -x +y -y +z -z for UNSEEN outward texels
            let mut inn = 0usize;
            for (ti, tx) in tex.iter().enumerate() {
                if allcov[ti] { continue; }
                let inward = (tx.p[0]-center[0])*tx.n[0] + (tx.p[1]-center[1])*tx.n[1] + (tx.p[2]-center[2])*tx.n[2] < 0.0;
                if inward { inn += 1; continue; }
                let n = tx.n;
                let mut ax = 0usize; let mut mag = -1f32;
                for k in 0..3 { if n[k].abs() > mag { mag = n[k].abs(); ax = k; } }
                let b = ax*2 + if n[ax] > 0.0 { 0 } else { 1 };
                bins[b] += 1;
            }
            println!("select: unseen outward by normal: +x {} -x {} +y {} -y {} +z {} -z {} (plus {} inward)",
                     bins[0], bins[1], bins[2], bins[3], bins[4], bins[5], inn);
            {
                let mut r_facing = 0usize; let mut r_proj = 0usize; let mut r_ok = 0usize;
                let mut shown = 0usize;
                for (ti, tx) in tex.iter().enumerate() {
                    if allcov[ti] { continue; }
                    if shown >= 200 { break; }
                    shown += 1;
                    for cam in cams.iter() {
                        let nd = tx.n[0]*cam.fwd[0] + tx.n[1]*cam.fwd[1] + tx.n[2]*cam.fwd[2];
                        if -nd < 0.0 { r_facing += 1; continue; }
                        let (x, y, _z) = cam.project(tx.p);
                        let (u, v) = cam.uv(x, y);
                        if !(0.0..1.0).contains(&u) || !(0.0..1.0).contains(&v) { r_proj += 1; continue; }
                        r_ok += 1;
                    }
                }
                println!("select: unseen sample {} texels x {} cams: facing {} proj-out {} reached-depth-check {}",
                         shown, candidates, r_facing, r_proj, r_ok);
                if let Some((ti, tx)) = tex.iter().enumerate().find(|(i, _)| !allcov[*i]) {
                    // best-facing candidate for this texel: report each stage
                    let mut bi = 0; let mut bf = -2.0f32;
                    for (ci, cam) in cams.iter().enumerate() {
                        let nd = tx.n[0]*cam.fwd[0] + tx.n[1]*cam.fwd[1] + tx.n[2]*cam.fwd[2];
                        if -nd > bf { bf = -nd; bi = ci; }
                    }
                    let cam = &cams[bi];
                    let d = views::render(&meshes, cam, probe);
                    let (x, y, zz) = cam.project(tx.p);
                    let (u, v) = cam.uv(x, y);
                    let px = ((u * probe as f32) as usize).min(probe - 1);
                    let py = (((1.0 - v) * probe as f32) as usize).min(probe - 1);
                    let idx = py * probe + px;
                    let tol = cam.scale / probe as f32 * 1.5;
                    println!("select: debug texel {:6} at ({:.2},{:.2},{:.2}) n=({:.2},{:.2},{:.2})",
                             ti, tx.p[0], tx.p[1], tx.p[2], tx.n[0], tx.n[1], tx.n[2]);
                    println!("select: debug best cam {} facing {:.2} u {:.3} v {:.3} px {} py {} mask {} d.z {:.4} z {:.4} tol {:.4}",
                             bi, bf, u, v, px, py, d.mask[idx], d.z[idx], zz, tol);
                }
            }
            {
                // how much of each square panel the model actually uses, and what aspect
                // would fit it: this is the wasted-green problem
                let mut tot_area = 0f32;
                for (k, &ci) in chosen.iter().enumerate() {
                    let cam = &cams[ci];
                    let (mut u0, mut u1, mut v0, mut v1) = (1f32, 0f32, 1f32, 0f32);
                    for (ti, tx) in tex.iter().enumerate() {
                        if !allcov[ti] { continue; }
                        let _ = ti;
                        let (x, y, _) = cam.project(tx.p);
                        let (u, v) = cam.uv(x, y);
                        u0 = u0.min(u); u1 = u1.max(u); v0 = v0.min(v); v1 = v1.max(v);
                    }
                    let (du, dv) = (u1 - u0, v1 - v0);
                    tot_area += du * dv;
                    if k < 16 {
                        println!("  cam {:2} az {:5.1} el {:+5.1}: bbox {:.2} x {:.2} of frame (aspect {:.2}:1), fills {:.0}%",
                                 k, (ci as f32 * 137.507) % 360.0,
                                 (1.0 - 2.0*(ci as f32 + 0.5)/candidates as f32).clamp(-1.0,1.0).asin().to_degrees(),
                                 du, dv, du.max(dv)/du.min(dv).max(1e-3), 100.0*du*dv);
                    }
                }
                println!("select: mean panel fill {:.1}% -> a tight re-frame would cut sheet area by ~{:.1}x",
                         100.0*tot_area/chosen.len().max(1) as f32, chosen.len() as f32/tot_area.max(1e-3));
            }
            println!("select: wrote {} cameras -> {}; union coverage {:.1}% of texels",
                     chosen.len(), out.display(),
                     100.0 * covered.iter().filter(|c| **c).count() as f32 / tex.len() as f32);
        }
        Cmd::Selftest => {
            // one quad, UVs 0..1, four coloured quadrants in the sheet
            let quad = geom::Mesh {
                name: "quad".into(),
                low_priority: false,
                positions: vec![[-0.5,0.0,-0.5],[0.5,0.0,-0.5],[0.5,0.0,0.5],[-0.5,0.0,0.5]],
                uvs: vec![[0.0,0.0],[1.0,0.0],[1.0,1.0],[0.0,1.0]],
                normals: vec![[0.0,1.0,0.0];4],
                indices: vec![[0,2,1],[0,3,2]],  // wound so the face normal points at the camera
            };
            let cam = views::camera(0.0, 89.9, [0.0,0.0,0.0], 10.0, 1.0);
            let depth = views::render(std::slice::from_ref(&quad), &cam, 256);
            let a = 256usize;
            let mut sheet = vec![0u8; a*a*3];
            for y in 0..a { for x in 0..a {
                let c: [u8;3] = match (x < a/2, y < a/2) {
                    (true,true) => [255,0,0], (false,true) => [0,255,0],
                    (true,false) => [0,0,255], (false,false) => [255,255,0] };
                let o=(y*a+x)*3; sheet[o]=c[0]; sheet[o+1]=c[1]; sheet[o+2]=c[2];
            }}
            let tx = bake::texels(std::slice::from_ref(&quad), a);
            println!("selftest: {} texels for a 1-quad 256 atlas", tx.len());
            let b = bake::Bake {
                region: None, vote: bake::Vote::Best, jitter: 0.0,
                sheets: vec![bake::Sheet { rgb: sheet.clone(), w: a, h: a, rects: vec![bake::Rect { x: 0, y: 0, w: a, h: a }],
                    mask: None, key: [0.0,0.0,0.0], key_tol: 0.02 }],
                views: vec![bake::ViewRef { sheet: 0, panel: 0, cam, depth: depth.clone(),
                    reg: [0.0,1.0,0.0,1.0,0.0,1.0,0.0,1.0] }],
                atlas: a, depth_tol: 0.02 };
            let at = b.run(&tx);
            let get = |u: f32, v: f32| -> [f32;3] {
                let x = (u*(a as f32-1.0)) as usize; let y = (v*(a as f32-1.0)) as usize;
                at[y*a+x]
            };
            // Expectations derived from the projection, not from my reading of the axes:
            // the atlas texel at (u,v) must equal the sheet pixel that this camera
            // projects the corresponding surface point onto.
            let mut fails = 0;
            for (u, v) in [(0.25f32, 0.75f32), (0.75, 0.75), (0.25, 0.25), (0.75, 0.25)] {
                let p = [u - 0.5, 0.0, v - 0.5];
                let (x, y, _) = cam.project(p);
                let (su, sv) = cam.uv(x, y);
                let ex = ((su * (a as f32 - 1.0)) as usize).min(a - 1);
                let ey = (((1.0 - sv) * (a as f32 - 1.0)) as usize).min(a - 1);
                let o = (ey * a + ex) * 3;
                let want = [sheet[o] as f32 / 255.0, sheet[o + 1] as f32 / 255.0, sheet[o + 2] as f32 / 255.0];
                let got = get(u, v);
                let ok = (0..3).all(|k| (got[k] - want[k]).abs() < 0.2);
                println!("  uv({u},{v}) -> sheet({ex},{ey}) got {:?} want {:?} {}",
                         got.map(|c| (c * 255.0) as i32), want.map(|c| (c * 255.0) as i32),
                         if ok { "OK" } else { "FAIL" });
                if !ok { fails += 1; }
            }
            if fails > 0 { std::process::exit(2); }
        }
        Cmd::Run { sculta, desc, out, views: n, atlas, graph, comfy, views_forced, extra_boxes } => {
            std::fs::create_dir_all(&out)?;
            let exe = std::env::current_exe()?;
            let glb = out.join("model.glb");
            if sculta.extension().map(|e| e == "glb").unwrap_or(false) {
                std::fs::copy(&sculta, &glb)?;
            } else {
                let st = std::process::Command::new("npx")
                    .args(["-y", "@sculta/cli", "render"]).arg(&sculta)
                    .args(["--scene", "-o"]).arg(&glb)
                    .status().context("npx @sculta/cli render")?;
                if !st.success() { return Err(anyhow::anyhow!("sculta failed")); }
            }
            println!("run: model {}", glb.display());

            // normalise UVs into 0..1 — a world-scale layout (e.g. -51..52) puts
            // every texel outside the atlas and the bake collapses to one colour
            let stp = std::process::Command::new("bx")
                .arg("-c").arg(format!("import os; os.environ['DIR']='{}'; exec(open('pipeline/prep.py').read())", out.display()))
                .status();
            let model = match stp {
                Ok(s) if s.success() && out.join("model_uv.glb").exists() => out.join("model_uv.glb"),
                _ => glb.clone(),
            };
            println!("run: mesh {}", model.display());

            let depth = out.join("depth.png");
            let cams = out.join("cams.json");
            // Group-aware view planning (th-e48 Chair Line, #1233): choose camera
            // directions and a rect-packed sheet (uniform or variable tiles) that
            // maximize per-texel certainty including the coherent bake's
            // one-camera-per-face rule, at the lowest pixel cost within 2048x2048.
            let pad = std::env::var("DUSTBAKE_PAD").ok().and_then(|v| v.parse().ok()).unwrap_or(1.2f32);
            let (meshes, orient) = geom::load_report(&model)?;
            // The orientation record must name its object: prep.py already calls
            // recalc_face_normals on model_uv.glb, so the guard load of model_uv
            // reads flipped=0 even when the source model.glb had inward parts
            // (command_tower 14/60). Measure the source too; report both.
            let source_orient = if model == glb { orient } else {
                geom::load_report(&glb).map(|(_, o)| o).unwrap_or(orient)
            };
            println!("run: orientation source {}/{} welded components had inward winding; mesh load flipped {}/{} (th-orient)",
                     source_orient.flipped, source_orient.components,
                     orient.flipped, orient.components);
            let (mn, mx) = geom::robust_bounds(&meshes);
            let bbox = fit::Bbox { min: mn, max: mx };
            let forced: Vec<(f32, f32)> = views_forced.iter()
                .map(|v| parse_view_spec(v))
                .collect::<Result<Vec<_>>>()?;
            if !forced.is_empty() {
                println!("run: forced views {:?}", forced);
            }
            // Plan for the 2048 master bake, not the export size: the master is what
            // the bake actually fills and what the GLB embeds by default (th-bn4).
            let opt = viewcov::optimize(&meshes, &bbox, MASTER_ATLAS, pad, &forced);
            let plan = &opt.plan;
            let chosen: Vec<views::Camera> = plan.views.iter().map(|v| v.cam).collect();
            let rects: Vec<bake::Rect> = plan.views.iter().map(|v| v.rect).collect();
            let n_views = chosen.len();
            write_cams_json(&cams, &chosen, Some(&rects))?;
            println!("run: view plan {} {}x{} ({} px, {} views, objective {:.4}); baseline seen {} good {}, plan seen {} good {} owner_fallback {}",
                     plan.template, plan.sheet_w, plan.sheet_h, plan.sheet_px, n_views, plan.objective,
                     opt.baseline.seen, opt.baseline.good, plan.stats.seen, plan.stats.good, plan.stats.owner_fallback);
            for (i, v) in plan.views.iter().enumerate() {
                println!("run: view{} AZ {:.0} EL {:+.0} rect [{},{},{},{}]{}{}", i, v.az, v.el,
                         v.rect.x, v.rect.y, v.rect.w, v.rect.h,
                         if v.golden { " (golden)" } else { "" },
                         if v.forced { " (forced)" } else { "" });
            }
            let st = std::process::Command::new(&exe)
                .args(["views"]).arg(&model).arg(&depth)
                .args(["--views", &n_views.to_string(), "--tile", &RUN_TILE.to_string(),
                       "--cols", &RUN_COLS.to_string(), "--no-labels", "--layout"]).arg(&cams)
                .env("DUSTBAKE_EVIDENCE_DIR", out.join("depth_views"))
                .env("DUSTBAKE_PAD", std::env::var("DUSTBAKE_PAD").unwrap_or_else(|_| "1.2".into()))
                .status()?;
            if !st.success() { return Err(anyhow::anyhow!("views failed")); }

            let mut extra_box_json: Vec<serde_json::Value> = Vec::new();
            for spec in &extra_boxes {
                let parts: Vec<&str> = spec.splitn(5, ',').collect();
                if parts.len() != 5 {
                    anyhow::bail!("--box expects X,Y,W,H,LABEL, got {:?}", spec);
                }
                let n = |x: &str| x.trim().parse::<u32>().map_err(|_| anyhow::anyhow!("--box: bad number {:?}", x));
                extra_box_json.push(serde_json::json!({
                    "x": n(parts[0])?, "y": n(parts[1])?, "width": n(parts[2])?, "height": n(parts[3])?,
                    "desc": parts[4].trim(),
                }));
            }
            let extra_boxes_path = out.join("boxes.json");
            if !extra_box_json.is_empty() {
                std::fs::write(&extra_boxes_path, serde_json::to_string_pretty(&extra_box_json)?)?;
                println!("run: extra boxes {:?}", extra_box_json);
            }
            let moss = out.join("moss.png");
            let res = match &graph {
                Some(g) => std::fs::read_to_string(g)?.trim().to_string(),
                None => format!("{}x{}", plan.sheet_w, plan.sheet_h),
            };
            let desc_arg = if desc.trim().is_empty() || desc.trim() == "-" { "-".to_string() } else { desc.clone() };
            // A job is not over when the server answers; it is over when there is a
            // textured object. Keep asking until the generation succeeds.
            let retries: usize = std::env::var("DUSTBAKE_MOSS_RETRIES").ok()
                .and_then(|v| v.parse().ok()).unwrap_or(6);
            let mut ok = false;
            for attempt in 1..=retries {
                let st = std::process::Command::new("python3")
                    .args(["tools/moss_one.py"]).arg(&depth).arg(&moss).arg(&desc_arg).arg(&res)
                    .env("COMFY_HOST", &comfy)
                    .env("MOSS_CAMS", &cams)
                    .env("MOSS_EXTRA_BOXES", &extra_boxes_path)
                    .status().context("moss_one.py")?;
                if st.success() { ok = true; break; }
                if attempt < retries {
                    eprintln!("run: moss attempt {attempt}/{retries} failed; waiting 20s");
                    std::thread::sleep(std::time::Duration::from_secs(20));
                }
            }
            if !ok { return Err(anyhow::anyhow!("moss generation failed after {retries} attempts")); }

            let export_atlas = if atlas > MASTER_ATLAS {
                eprintln!("run: --atlas {atlas} exceeds the {MASTER_ATLAS} master; the bake never upsamples (export stays {MASTER_ATLAS})");
                MASTER_ATLAS
            } else { atlas };
            // Optional hard cap on the embedded GLB texture (th-bn4): the master is still
            // baked at 2048; only the texture packed into model_textured.glb is smaller.
            let embed_cap: usize = std::env::var("DUSTBAKE_TEXTURE_CAP").ok()
                .and_then(|v| v.parse().ok()).unwrap_or(0);
            let embed_atlas = embed_atlas_size(embed_cap);
            let mut export_sizes = vec![export_atlas];
            if embed_atlas < MASTER_ATLAS && embed_atlas != export_atlas { export_sizes.push(embed_atlas); }
            let atlasp = out.join("atlas.png");
            let mut bake_cmd = std::process::Command::new(&exe);
            bake_cmd.args(["bake"]).arg(&model).arg(&moss).arg(&atlasp)
                .args(["--views", &n_views.to_string(), "--layout", "golden",
                       "--cols", &RUN_COLS.to_string(),
                       "--atlas", &MASTER_ATLAS.to_string(),
                       "--vote", "blend"]);
            for n in &export_sizes { bake_cmd.args(["--export-atlas", &n.to_string()]); }
            let st = bake_cmd.env("DUSTBAKE_MANIFEST", &cams).status()?;
            if !st.success() { return Err(anyhow::anyhow!("bake failed")); }
            println!("run: atlas master {MASTER_ATLAS}^2 -> output {export_atlas}^2, GLB embeds {embed_atlas}^2");

            // layered document: consensus + one full atlas per camera, for hand repair
            if std::env::var("DUSTBAKE_LAYERS").ok().as_deref() != Some("0") {
                let st = std::process::Command::new("python3")
                    .args(["tools/build_layers.py"]).arg("--glb").arg(&model)
                    .arg("--sheet").arg(&moss).arg("--cams").arg(&cams)
                    .arg("--atlas").arg(&atlasp).arg("--out").arg(out.join("layers.ora"))
                    .arg("--bin").arg(&exe)
                    .status();
                match st { Ok(s) if s.success() => {}, _ => eprintln!("run: layer document failed (stills still produced)") }
            }

            // finish: textured GLB, four 3/4 stills, turntable
            let finish_atlas = if embed_atlas < MASTER_ATLAS { format!("atlas_{embed_atlas}.png") } else { "atlas.png".to_string() };
            let st = std::process::Command::new("bx")
                .arg("-c").arg(format!("import os; os.environ['DIR']='{}'; exec(open('pipeline/finish.py').read())", out.display()))
                .env("FINISH_ATLAS", &finish_atlas)
                .status().context("bx finish.py")?;
            if !st.success() { eprintln!("run: finish step failed (stills/gif missing)"); }
            let _ = std::process::Command::new("python3").args(["tools/make_gif.py"]).arg(&out).status();

            // Fit record (issue #1): bbox, declared margin, camera transforms.
            let fit_block = (|| -> Option<serde_json::Value> {
                let m = geom::load(&model).ok()?;
                let bbox = fit::robust_bbox(&m);
                let raw = fit::raw_bbox(&m);
                let br = geom::robust_bounds_report(&m);
                let camv: serde_json::Value = std::fs::read_to_string(&cams).ok()
                    .and_then(|t| serde_json::from_str(&t).ok())?;
                let margin: f32 = std::env::var("DUSTBAKE_PAD").ok()
                    .and_then(|v| v.parse().ok()).unwrap_or(1.2);
                Some(serde_json::json!({
                    "bbox": {"min": bbox.min, "max": bbox.max, "center": bbox.center(), "size": bbox.size()},
                    "raw_bbox": {"min": raw.min, "max": raw.max},
                    "bounds": {
                        "raw_size": raw.size(), "kept_size": bbox.size(),
                        "parts": br.parts, "clusters": br.clusters,
                        "kept_parts": br.kept_parts, "dropped_parts": br.dropped_parts,
                    },
                    "margin": margin,
                    "policy": fit::ASPECT_POLICY,
                    "cameras": camv,
                }))
            })();
            let finish_block = std::fs::read_to_string(out.join("finish.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok());
            let smear_block = std::fs::read_to_string(out.join("atlas_smear.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok());
            let evidence_block = std::fs::read_to_string(out.join("depth_views/fit.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok());
            let moss_meta = std::fs::read_to_string(out.join("moss.prompt.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok());
            let forced_specs: Vec<String> = forced.iter()
                .map(|&(az, el)| view_spec_string(az, el)).collect();
            let mut report = serde_json::json!({
                "model": model.display().to_string(), "depth": depth.display().to_string(),
                "cameras": cams.display().to_string(), "moss": moss.display().to_string(),
                "atlas": atlasp.display().to_string(), "prompt": desc,
                "bake_atlas": MASTER_ATLAS, "output_atlas": export_atlas,
                "embed_atlas": embed_atlas,
                "views": n_views, "views_requested": n,
                "views_forced": forced_specs,
            });
            let stat_json = |st: &viewcov::PlanStats| serde_json::json!({
                "seen": st.seen, "good": st.good, "single": st.single,
                "groups95": st.groups95, "groups": st.groups,
                "owner_fallback": st.owner_fallback,
                "protected": st.protected, "protected_ok": st.protected_ok,
                "group_targets": st.group_targets, "group_targets_ok": st.group_targets_ok,
                "certainty_mean": st.certainty_mean, "certainty_p05": st.certainty_p05,
                "certainty_p50": st.certainty_p50, "certainty_p95": st.certainty_p95,
            });
            let plan_views: Vec<serde_json::Value> = plan.views.iter().map(|v| serde_json::json!({
                "az": v.az, "el": v.el, "golden": v.golden, "forced": v.forced,
                "rect": [v.rect.x, v.rect.y, v.rect.w, v.rect.h],
            })).collect();
            let tried: Vec<serde_json::Value> = opt.tried.iter().map(|t| serde_json::json!({
                "template": t.name, "sheet": [t.sheet_w, t.sheet_h], "px": t.px,
                "views": t.views, "objective": t.objective, "feasible": t.feasible,
                "reason": t.reason, "stats": stat_json(&t.stats),
            })).collect();
            if !extra_box_json.is_empty() {
                report["extra_boxes"] = serde_json::Value::Array(extra_box_json.clone());
            }
            report["orientation"] = serde_json::json!({
                // top-level components/flipped = source repair (pre-prep);
                // source/mesh name the two loads explicitly.
                "components": source_orient.components, "flipped": source_orient.flipped,
                "source": {
                    "path": glb.display().to_string(),
                    "components": source_orient.components, "flipped": source_orient.flipped,
                },
                "mesh": {
                    "path": model.display().to_string(),
                    "components": orient.components, "flipped": orient.flipped,
                },
            });
            report["view_plan"] = serde_json::json!({
                "template": plan.template, "sheet": [plan.sheet_w, plan.sheet_h],
                "px": plan.sheet_px, "objective": plan.objective,
                "candidates": opt.candidates, "samples": opt.samples, "groups": opt.groups,
                "baseline": stat_json(&opt.baseline), "stats": stat_json(&plan.stats),
                "views": plan_views, "tried": tried,
            });
            if let Some(f) = fit_block { report["fit"] = f; }
            if let Some(f) = evidence_block { report["evidence"] = f; }
            if let Some(f) = finish_block { report["finish"] = f; }
            if let Some(sc) = smear_block { report["smear"] = sc; }
            if let Some(m) = moss_meta {
                report["moss_prompt"] = m.get("prompt").cloned().unwrap_or(serde_json::Value::Null);
                report["moss_neg"] = m.get("neg").cloned().unwrap_or(serde_json::Value::Null);
                report["seed"] = m.get("seed").cloned().unwrap_or(serde_json::Value::Null);
                report["seed_pinned"] = m.get("seed_pinned").cloned().unwrap_or(serde_json::Value::Null);
                report["moss_source"] = m.get("source").cloned().unwrap_or(serde_json::Value::Null);
                report["moss_generator"] = m.get("generator").cloned().unwrap_or(serde_json::Value::Null);
            }
            std::fs::write(out.join("run.json"), serde_json::to_string_pretty(&report)?)?;
            println!("run: done -> {}", out.join("run.json").display());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn view_spec_parses_az_el_and_shorthand() {
        assert_eq!(parse_view_spec("0/0").unwrap(), (0.0, 0.0));
        assert_eq!(parse_view_spec(" 270 / 30.5 ").unwrap(), (270.0, 30.5));
        assert_eq!(parse_view_spec("-90/0").unwrap(), (270.0, 0.0));
        assert_eq!(parse_view_spec("top").unwrap(), (0.0, 90.0));
        assert_eq!(parse_view_spec("TOP").unwrap(), (0.0, 90.0));
        assert_eq!(parse_view_spec("bottom").unwrap(), (0.0, -90.0));
        assert_eq!(parse_view_spec("front").unwrap(), (0.0, 0.0));
        assert_eq!(parse_view_spec("back").unwrap(), (180.0, 0.0));
        for bad in ["", "top/0", "0", "0/0/0", "a/b", "0/91", "0/-91", "nan/0"] {
            assert!(parse_view_spec(bad).is_err(), "{bad:?} should be rejected");
        }
        assert_eq!(view_spec_string(0.0, 90.0), "0/90");
        assert_eq!(view_spec_string(22.5, -30.0), "22.5/-30");
    }

    #[test]
    fn run_takes_out_as_a_positional_argument() {
        // Class D (#1175/#1218): the service and README once passed `--out`, which the CLI
        // rejects before doing any work. OUT is positional and `--out` must stay invalid.
        let cli = Cli::try_parse_from([
            "dustbake", "run", "model.glb", "out/", "--desc", "a worn office chair",
            "--views", "8", "--atlas", "512",
        ])
        .expect("the documented run command must parse");
        match cli.cmd {
            Cmd::Run { sculta, out, desc, views, atlas, .. } => {
                assert_eq!(sculta, PathBuf::from("model.glb"));
                assert_eq!(out, PathBuf::from("out/"));
                assert_eq!(desc, "a worn office chair");
                assert_eq!(views, 8);
                assert_eq!(atlas, 512);
            }
            _ => panic!("parsed the wrong subcommand"),
        }
        assert!(Cli::try_parse_from([
            "dustbake", "run", "model.glb", "--desc", "x", "--out", "out/",
        ])
        .is_err(), "--out is not a valid flag");
    }

    #[test]
    fn manifest_rects_round_trip_and_legacy_has_none() {
        let cs = vec![
            views::camera(0.0, 0.0, [0.0; 3], 10.0, 1.0),
            views::camera(90.0, 0.0, [0.0; 3], 10.0, 1.0),
        ];
        let rects = vec![
            bake::Rect { x: 0, y: 0, w: 1024, h: 1024 },
            bake::Rect { x: 1024, y: 0, w: 512, h: 512 },
        ];
        let txt = cams_json_string(&cs, Some(&rects));
        let v: serde_json::Value = serde_json::from_str(&txt).unwrap();
        assert_eq!(parse_cams(&v).len(), 2);
        assert_eq!(parse_rects(&v), Some(rects));
        let legacy = cams_json_string(&cs[..1], None);
        let lv: serde_json::Value = serde_json::from_str(&legacy).unwrap();
        assert_eq!(parse_rects(&lv), None, "legacy manifests have no rects");
    }

    #[test]
    fn run_atlas_is_the_export_size_and_defaults_to_the_master() {
        // th-bn4: the master bake is always 2048; --atlas on run is the export size.
        let cli = Cli::try_parse_from([
            "dustbake", "run", "model.glb", "out/", "--desc", "a chair",
        ]).expect("run with defaults parses");
        match cli.cmd {
            Cmd::Run { atlas, .. } => assert_eq!(atlas, MASTER_ATLAS),
            _ => panic!("wrong subcommand"),
        }
        assert_eq!(MASTER_ATLAS, 2048);
        // GLB embeds the master unless a smaller cap is set; caps never upsample.
        assert_eq!(embed_atlas_size(0), 2048);
        assert_eq!(embed_atlas_size(4096), 2048);
        assert_eq!(embed_atlas_size(512), 512);
        let cli = Cli::try_parse_from([
            "dustbake", "run", "model.glb", "out/", "--desc", "a chair", "--atlas", "512",
        ]).expect("explicit export atlas parses");
        match cli.cmd {
            Cmd::Run { atlas, .. } => assert_eq!(atlas, 512),
            _ => panic!("wrong subcommand"),
        }
        // Low-level bake takes repeatable export sizes beside the baked atlas.
        let cli = Cli::try_parse_from([
            "dustbake", "bake", "m.glb", "s.png", "out/atlas.png",
            "--atlas", "2048", "--export-atlas", "1024", "--export-atlas", "512",
        ]).expect("bake export atlases parse");
        match cli.cmd {
            Cmd::Bake { atlas, export_atlas, .. } => {
                assert_eq!(atlas, 2048);
                assert_eq!(export_atlas, vec![1024, 512]);
            }
            _ => panic!("wrong subcommand"),
        }
    }

    #[test]
    fn downsample_is_srgb_aware_box() {
        // Uniform colour stays put.
        let flat = vec![200u8; 8 * 8 * 3];
        let out = downsample_srgb_box(&flat, 8, 4);
        assert_eq!(out.len(), 4 * 4 * 3);
        assert!(out.iter().all(|&v| v == 200), "uniform stays 200");
        // A 2x2 checker of black/white in 4x4 -> 2x2: every destination pixel
        // averages 50% linear light -> sRGB 188 (a linear sRGB-space average would
        // give 128 and darken the asset).
        let mut src = vec![0u8; 4 * 4 * 3];
        for y in 0..4 { for x in 0..4 {
            let v = if (x + y) % 2 == 0 { 255 } else { 0 };
            let o = (y * 4 + x) * 3;
            src[o] = v; src[o + 1] = v; src[o + 2] = v;
        }}
        let out = downsample_srgb_box(&src, 4, 2);
        for &v in &out {
            assert!((v as i32 - 188).abs() <= 1, "50% linear -> sRGB 188, got {v}");
        }
        // Non-integer ratio still preserves a flat image and the destination size.
        let out = downsample_srgb_box(&flat, 8, 3);
        assert_eq!(out.len(), 3 * 3 * 3);
        assert!(out.iter().all(|&v| v == 200));
        // Pure black stays black (no lift from the linear encode).
        let black = downsample_srgb_box(&vec![0u8; 8 * 8 * 3], 8, 2);
        assert!(black.iter().all(|&v| v == 0));
    }

    #[test]
    fn sheet_resolution_follows_the_depth_grid() {
        // 16 views / 4 cols = 4 rows -> 2048x2048; 8 views -> 2048x1024; 4 -> 2048x512.
        assert_eq!(sheet_resolution(16, RUN_COLS, RUN_TILE), "2048x2048");
        assert_eq!(sheet_resolution(8, RUN_COLS, RUN_TILE), "2048x1024");
        assert_eq!(sheet_resolution(4, RUN_COLS, RUN_TILE), "2048x512");
        // A view count that does not divide evenly still fills its last row.
        assert_eq!(sheet_resolution(5, RUN_COLS, RUN_TILE), "2048x1024");
    }
}
