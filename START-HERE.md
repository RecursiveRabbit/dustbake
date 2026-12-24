# Start here — making a textured game asset

This is the whole job, from nothing to a game-ready asset. Follow it in order. Everything
below has been run on this machine; the numbers are what you should see, so you can tell
whether it worked.

## 0. What this does, in one paragraph

You give it a 3D model and a short description. It renders the model from sixteen angles as
labelled depth maps, sends that sheet to a generative image model (MOSS, on ComfyUI), and
projects the generated picture back onto the model's UV atlas. Out comes a textured GLB, four
¾ stills, a turntable GIF, and maps showing which parts of the texture were actually observed
and which were inferred.

## 1. Check the machine (30 seconds)

    dustbake/target/release/dustbake selftest          # must print 4/4 OK and corr 1.0000
    curl -s -o /dev/null -w '%{http_code}\n' http://10.0.0.72:8188/   # must print 200

If `selftest` fails, stop — the build is wrong, not your asset. If the curl isn't 200, the
MOSS host is down and nothing will generate.

## 2. Build, if the binary is missing

    cd dustbake && cargo build --release && cd ..

## 3. Run one asset (about four minutes)

    DUSTBAKE_ELEV=-90,90 dustbake/target/release/dustbake run \
        assets/kenney_space/space-station/container-wide.glb \
        out/mycontainer \
        --desc "A dented cargo container, corrugated steel, faded orange paint, rust at the door hinges, grime in the grooves." \
        --views 16 --atlas 1024 --comfy http://10.0.0.72:8188

Three things matter in that command:

- **`--desc`** is two or three sentences of *materials, colours and wear*. Name the object,
  its materials, two or three structural features, and one mood. A bare object ("a worn
  office chair") gets a plain material default from `moss_one.py`; naming the materials
  yourself remains the most controlled path. Do not ask for lettering, numbers or dials —
  the generator cannot place them. Never describe something *behind* glass.
- **`--views N`** is the requested camera count; `run`'s view planner chooses a full-budget
  rectangular sheet (up to 2048x2048 px; mixed tile sizes allowed) and records it in
  `run.json.view_plan` / `cams.json`.
- **`--comfy`** must point at the MOSS host. The built-in default is sanitised to localhost and
  will fail on this pod.
- **Low-priority parts** (e.g. an underside that keeps winning the hero panel): tag the
  geometry in the input GLB with a material named `dustbake_lowprio` (or prefixed with it),
  or a node/mesh name prefixed `lowprio` or `dustbake_lowprio` (case-insensitive). Tagged
  faces keep colour coverage and a small tile but are weighted 0.1 in the view planner and
  carry no coverage floor. To pin a specific hero instead, use `views_forced` (API) /
  `--view AZ/EL` (`run`).

## 4. What you should get

    out/mycontainer/
        depth.png           depth sheet panels per the chosen camera manifest (near = white)
        cams.json           the exact camera for every panel
        moss.png            what the generator made from it
        atlas.png           the texture on the model's UVs
        atlas_observability.png   white = seen, grey = inferred from neighbours, dark = unknown
        atlas_counts.png    how many cameras voted per texel
        model_textured.glb  the deliverable, texture embedded
        view_045.png etc    four ¾ stills
        spin.gif            48-frame turntable
        layers.ora          layered document for hand repair (Krita)
        run.json            what was run

Healthy numbers in the log: MOSS ~100 s; `coverage: ... (35-45%)`; `conserved true` on the
attempts line; `atlas.png` painted ≈ 1.00.

**Written but not observed is normal.** `atlas_observability.png` will show a lot of grey:
on the switch it was 40 % observed, 46 % inferred, 14 % unknown. Grey means "inferred from a
nearby seen texel"; dark means "no camera sees it" and is painted as shadow on purpose.

## 5. Judge it (this is the part people skip)

1. Open `view_045.png`. Look at it. Do not describe it from the numbers.
2. Open `atlas_observability.png` beside it. Anywhere dark on the model is a guess.
3. A feature must appear on the same *physical* panel in all four stills — not the same
   screen position. If it moves, the mapping is wrong; check that `prep` unwrapped the mesh
   and that `cams.json` was generated from that same mesh.
4. If the texture looks plausible but wrong, run the face-colour test in `SWITCH.md`; it
   separates boundary blur, occlusion and fill artefacts.

## 6. When it goes wrong

| symptom | usual cause |
|---|---|
| bake fails with "No such file" | `cams.json` missing: run `views` first, or let `run` do it |
| texture unrelated to the model | the renderer loaded a different mesh than the baker (`model.glb` vs `model_uv.glb`) |
| object drifts out of frame on the turntable | geometry moved after `cams.json` was written |
| everything is one flat colour | UVs outside 0..1 or overlapping: `prep` must unwrap, and multi-part models must be joined first |
| all black or all grey | colour management: use `view_transform='Standard'`, not AgX |
| detail missing in one spot | look at `moss.png` first: if it isn't in the sheet, no vote can recover it |
| MOSS says "out of memory" at 2048, 1024, even 512 | the GPU is busy with another job (check `curl -s http://10.0.0.72:8188/system_stats`; if free VRAM is under ~2 GB, wait or ask whose job it is). `moss_one.py` now retries at half resolution and survives a server restart, but it cannot conjure memory |
| `Connection reset by peer` from MOSS | ComfyUI restarted itself after an OOM; the helper waits 20 s and resubmits once |

## 7. Reusing an asset's texture on a variant

The mesh is the expensive part; textures are cheap. To make a second look for the same model:

    # keep the mesh and cameras, generate a new sheet, rebake
    python3 tools/moss_one.py out/mycontainer/depth.png out/mycontainer/moss_v2.png "<new description>" 2048x2048
    DUSTBAKE_MANIFEST=out/mycontainer/cams.json dustbake/target/release/dustbake bake \
        out/mycontainer/model_uv.glb out/mycontainer/moss_v2.png out/mycontainer/atlas_v2.png \
        --views 16 --layout golden --cols 4 --atlas 1024 --vote wmedian

## 8. Where the details live

- `dustbake/PIPELINE.md` — the formal process, the six invariants, vote modes, diagnostics.
- `SWITCH.md` — the face-colour test, and the bugs it found (occlusion, fill, despill).
- `REVIEW-BRIEF.md` — handover notes and the open questions.
