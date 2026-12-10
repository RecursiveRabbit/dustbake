//! GLB texturing. TODO: write a GLB whose material points at the baked atlas.
use anyhow::Result;
use std::path::Path;

/// Copies the source GLB next to the atlas and reports what still has to be wired.
pub fn write_textured_glb(src_glb: &Path, atlas: &Path, out: &Path) -> Result<()> {
    let copy = out.with_extension("untextured.glb");
    std::fs::copy(src_glb, &copy)?;
    eprintln!(
        "export: geometry copied to {} — atlas at {} still has to be embedded (see gltf glue TODO)",
        copy.display(),
        atlas.display()
    );
    Ok(())
}
