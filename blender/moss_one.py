"""moss_one.py <depth.png> <out.png> <prompt> <WxH> — one MOSS generation through Comfy."""
import sys, os, re, json, time, random, urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy
from moss_depth import (graph, graph_bbox, POS, NEG, UNET, LORA, CLIP, VAE,
                        BBOX_UNET, BBOX_LORA, BBOX_STEPS, BBOX_CFG)

DEFAULT_PREFIX = "Preview of unlit textured game asset against a solid flat black background.\n\n"

# Evans settled prompt (2026-12-20): the multi-angle sheet is described as one asset
# with distinct parts textured from a fixed Materials Available list, and the request
# goes verbatim after "Asset Description:". Tested on knob.sculta depth sheets: both
# seeds that produced a fabric/wood Dial Block under the old prefix+enrich prompt yield
# four consistent brass panels; the baked body-side block blends (atlas block strip
# [161,127,51] vs [61,57,53]).
PROMPT_TEMPLATE = (
    "Materials Available:\n"
    "Wood\n"
    "Metal\n"
    "Ceramic\n"
    "Tile\n"
    "Painted Surfaces\n"
    "Polymer\n"
    "Glass\n"
    "Fabric\n\n"
    "Multiple angles of a detailed textured game asset against a flat black background. "
    "The asset has distinct parts defined by the geometry and each part of the asset has "
    "been textured with an available material to convincingly portray a real world object. \n\n"
    "Asset Description: %s"
)

# A/B variant (Evans 2026-12-23, "low poly" not "detailed"): describe the sheet as
# orthographic camera projections from the per-panel camera poses Moss actually receives
# in the bbox metadata, instead of the vague "multiple angles". Selected only by
# MOSS_ENRICH=camera (per-job moss_enrich); the settled default stays PROMPT_TEMPLATE.
PROMPT_TEMPLATE_CAMERA = (
    "Materials Available:\n"
    "Wood\n"
    "Metal\n"
    "Ceramic\n"
    "Tile\n"
    "Painted Surfaces\n"
    "Polymer\n"
    "Glass\n"
    "Fabric\n\n"
    "Orthographic camera projections of one low poly game asset from specified camera poses, "
    "laid out on a flat black background, one panel per camera view. Each panel's camera pose "
    "is given by its bounding-box metadata (azimuth_deg, elevation_deg, view_direction in the "
    "asset's Y-up coordinate frame). The asset has distinct parts defined by the geometry and "
    "each part of the asset has been textured with an available material to convincingly "
    "portray a real world object. All panels show the same geometry, materials and colours "
    "from that camera's viewpoint at the same scale.\n\n"
    "Asset Description: %s"
)

# A bare object description ("a worn office chair") has no material for MOSS to draw:
# on 2026-12-20 the same depth sheet and seed produced flat grey stone for the bare
# description, wood/fabric/metal for a concrete material clause, and little change for
# generic instructions like "use plausible materials".  When the description names no
# material, append a concrete, ordinary material clause (th-824, review reject).  Any
# material word the requester supplied is left untouched.
_MATERIAL_CUE = re.compile(r"\b(?:"
    r"wood|wooden|oak|pine|birch|walnut|mahogany|plywood|bamboo|"
    r"metal|metallic|steel|iron|brass|bronze|copper|alumin(?:i)?um|chrome|tin|zinc|pewter|"
    r"titanium|gunmetal|cast[- ]iron|"
    r"fabric|cloth|textile|canvas|denim|linen|cotton|wool|felt|velvet|tweed|leather|suede|"
    r"plastic|rubber|vinyl|nylon|polyester|resin|acrylic|foam|mesh|wicker|rattan|"
    r"glass|ceramic|porcelain|clay|terracotta|stone|marble|granite|slate|concrete|cement|"
    r"plaster|brick|cardboard|paper|cork|straw|bone|"
    r"paint(?:ed)?|enamel(?:led)?|varnish(?:ed)?|lacquer(?:ed)?|rust(?:y|ed)?|corroded|"
    r"tarnished|patina"
    r")\b", re.I)

# Concrete material defaults by ordinary object noun, checked in order.  These are
# deliberately plain, lived-in materials rather than a single grey surface.
OBJECT_MATERIAL_DEFAULTS = (
    (re.compile(r"\b(?:chair|armchair|stool|seat|bench|sofa|couch)\b", re.I),
     "worn wood frame, padded fabric upholstery, scuffed metal base"),
    (re.compile(r"\b(?:scissors?|shears?|clippers?)\b", re.I),
     "brushed steel blades, worn painted or rubber handles"),
    (re.compile(r"\b(?:knife|knives|blade|sword|machete|axe|hatchet|saw|chisel)\b", re.I),
     "brushed steel with a worn wooden or rubber grip"),
    (re.compile(r"\b(?:hammer|wrench|spanner|pliers|screwdriver|drill|tool|tools)\b", re.I),
     "brushed steel with a worn painted or rubber grip"),
    (re.compile(r"\b(?:knob|dial|button|switch|lever|handle)\b", re.I),
     "brushed metal and worn painted or plastic housing"),
    (re.compile(r"\b(?:table|desk|shelf|bookcase|cupboard|wardrobe|dresser|drawer|cabinet)\b", re.I),
     "worn wood with scuffed metal fittings"),
    (re.compile(r"\b(?:box|crate|chest|trunk|container|barrel|drum|bucket)\b", re.I),
     "weathered wood and scuffed metal bands"),
    (re.compile(r"\b(?:lamp|lantern|torch)\b", re.I),
     "aged metal and dusty glass"),
    (re.compile(r"\b(?:mug|cup|teapot|kettle|pot|pan|bowl|plate|dish)\b", re.I),
     "worn ceramic or brushed metal with subtle stains"),
    (re.compile(r"\b(?:bottle|jar|vase|flask|can)\b", re.I),
     "scuffed glass or painted metal with worn surfaces"),
    (re.compile(r"\b(?:robot|droid|machine|mech|engine|motor|gear|gearbox)\b", re.I),
     "painted steel plates, scuffed edges, dark oil grime"),
    (re.compile(r"\b(?:vehicle|car|truck|van|cart|wagon|bike|bicycle|motorcycle|"
                r"ship|boat|plane|aircraft|train|hauler|freighter|corvette|shuttle|"
                r"spacecraft|spaceship)\b", re.I),
     "painted metal panels, worn rubber, subtle grime"),
    (re.compile(r"\b(?:door|gate|fence)\b", re.I),
     "weathered wood and wrought iron"),
    (re.compile(r"\b(?:window|window frame)\b", re.I),
     "worn painted wood and dusty glass"),
)
FALLBACK_MATERIAL_DEFAULT = (
    "ordinary real-world materials such as worn wood, painted metal, and fabric, "
    "with natural colours and light wear"
)

# 2026-12-20 Bomu/Evans: the base MOSS prompt should add material/structure/wear
# richness even when the user names little.  Deterministic, neutral: no colour, no
# object nouns, no hull words; appended after the description so any material or
# colour the requester named stays leading and is not contradicted.
ENRICH_CLAUSE = (
    "made of clearly separate parts with distinct materials fitting the object — such as "
    "bare metal, wood, rubber, plastic, ceramic or padded fabric surfaces as appropriate — "
    "with visible wear along edges and seams, scratches, grime in the crevices, stitching "
    "on sewn surfaces where present, surface grain, subtle shading, hand-painted "
    "game-texture finish"
)
ENRICH_MARKER = "hand-painted game-texture finish"
# Clause 3: neutral, object-agnostic fallback for a description-less generation
# (replaces the hull-plating-specific POS for this mode; A/B before any default switch).
NEUTRAL_POS = (
    "hand-painted game texture of an object with clearly separate parts and distinct materials, "
    "natural colour variation, visible wear along edges and seams, subtle shading and surface grain, "
    "flat even lighting, plain neutral background"
)
MOSS_ENRICH_MODES = ("off", "clause", "parts", "neutral_pos", "camera")


def expand_object_description(description, environ=None):
    """Add a concrete material default when the description names no material.

    Returns (text, added_clause).  A description that already names a material, or
    a full prompt starting with the system prefix, is returned untouched.  Set
    MOSS_MATERIAL_DEFAULTS=0 to restore the bare verbatim behaviour for an A/B run.
    """
    env = os.environ if environ is None else environ
    text = (description or "").strip()
    if not text or str(env.get("MOSS_MATERIAL_DEFAULTS", "1")).strip().lower() in ("0", "false", "no", "off"):
        return text, None
    if text.startswith("Preview of unlit textured game asset"):
        return text, None
    if _MATERIAL_CUE.search(text):
        return text, None
    clause = FALLBACK_MATERIAL_DEFAULT
    for pattern, hinted in OBJECT_MATERIAL_DEFAULTS:
        if pattern.search(text):
            clause = hinted
            break
    base = text.rstrip(" .!;,?")
    return f"{base}, {clause}", clause


def _object_clause_for(text):
    for pattern, hinted in OBJECT_MATERIAL_DEFAULTS:
        if pattern.search(text):
            return hinted
    return None


# Material categories/synonyms (oak≈wood, leather≈fabric, brass/steel≈metal) so a
# parts default never contradicts a material the requester named.
_MATERIAL_CATEGORIES = {
    "wood": ("wood", "wooden", "oak", "pine", "birch", "walnut", "mahogany", "plywood",
             "bamboo", "wicker", "rattan", "cork", "paper", "cardboard", "straw"),
    "metal": ("metal", "metallic", "steel", "iron", "brass", "bronze", "copper", "aluminium",
              "aluminum", "chrome", "tin", "zinc", "pewter", "titanium", "gunmetal",
              "cast-iron", "cast iron"),
    "fabric": ("fabric", "cloth", "textile", "canvas", "denim", "linen", "cotton", "wool",
               "felt", "velvet", "tweed", "leather", "suede"),
    "plastic": ("plastic", "rubber", "vinyl", "nylon", "polyester", "resin", "acrylic",
                "foam", "mesh"),
    "glass": ("glass",),
    "ceramic": ("ceramic", "porcelain", "clay", "terracotta"),
    "stone": ("stone", "marble", "granite", "slate", "concrete", "cement", "plaster", "brick"),
    "bone": ("bone",),
}
_FINISH_WORDS = {"paint", "painted", "enamel", "enamelled", "varnish", "varnished",
                 "lacquer", "lacquered", "rust", "rusty", "rusted", "corroded",
                 "tarnished", "patina"}
_CATEGORY_OF = {word: cat for cat, words in _MATERIAL_CATEGORIES.items() for word in words}


def _material_words(text):
    return {m.group(0).lower() for m in _MATERIAL_CUE.finditer(text or "")}


def _material_categories(text):
    cats = set()
    for word in _material_words(text):
        cat = _CATEGORY_OF.get(word)
        if cat:
            cats.add(cat)
    return cats


def missing_material_parts(text):
    """For a known object noun, the clause parts whose materials the description lacks.

    Only adds when every material the description names belongs to the object's own
    default material set (categories/synonyms: oak≈wood, leather≈fabric, brass≈metal);
    a stone chair, leather+brass+oak armchair or brass knob gets no contradictory parts.
    "a worn grey fabric office chair" names fabric but not frame/base, so this returns
    "worn wood frame, scuffed metal base" (the legs stop being grey)."""
    hinted = _object_clause_for(text)
    if not hinted:
        return None
    default_cats = _material_categories(hinted)
    named_categories = _material_categories(text)
    for word in _material_words(text):
        cat = _CATEGORY_OF.get(word)
        if cat is None:
            if word in _FINISH_WORDS:
                continue
            return None   # an uncategorised material word: be conservative
        if cat not in default_cats:
            return None
    missing = []
    for part in [p.strip() for p in hinted.split(",") if p.strip()]:
        part_cats = _material_categories(part)
        if part_cats & named_categories:
            continue
        missing.append(part)
    return ", ".join(missing) if missing else None


def moss_prompt_text(description, environ=None, mode=None):
    """The verbatim prompt actually sent to MOSS, plus its source.

    Default (mode off) is the Evans settled multi-angle template: the description goes
    verbatim after "Asset Description:" (source "moss_one.py:template"); no description
    falls back to moss_depth.POS. The legacy prefix+enrich/single-material experiment
    modes remain only when explicitly selected for A/B:
      clause      + ENRICH_CLAUSE appended to every description (v5)
      parts       + clause 1 and the object's missing-part material defaults (v6)
      neutral_pos no-description fallback uses NEUTRAL_POS instead of hull POS (v7)
    """
    env = os.environ if environ is None else environ
    mode = (mode if mode is not None else env.get("MOSS_ENRICH", "off")).strip().lower()
    if mode not in MOSS_ENRICH_MODES:
        mode = "off"
    text = (description or "").strip()
    if text in ("", "-"):
        if mode == "neutral_pos":
            return NEUTRAL_POS, "moss_one.py:neutral_pos"
        return POS, "moss_depth.POS"
    if mode == "off":
        if text.startswith("Preview of unlit textured game asset") or text.startswith("Materials Available:"):
            return text, "moss_one.py"
        return PROMPT_TEMPLATE % text, "moss_one.py:template"
    if mode == "camera":
        if text.startswith("Preview of unlit textured game asset") or text.startswith("Materials Available:"):
            return text, "moss_one.py"
        return PROMPT_TEMPLATE_CAMERA % text, "moss_one.py:camera_template"
    prefix = env.get("MOSS_PREFIX", DEFAULT_PREFIX)
    if text.startswith("Preview of unlit textured game asset"):
        return text, "moss_one.py"
    # clause/parts modes keep the current bare-object material expansion as their base
    base_env = dict(env)
    base_env["MOSS_MATERIAL_DEFAULTS"] = "1"
    expanded, added = expand_object_description(text, base_env)
    tags = ["materials"] if added else []
    base = expanded
    if mode == "parts":
        missing = missing_material_parts(base)
        if missing:
            base = base.rstrip(" .!;,") + ", " + missing
            tags.append("parts")
    if ENRICH_MARKER not in base:
        base = base.rstrip(" .!;,") + ", " + ENRICH_CLAUSE
        tags.append("enrich")
    source = "moss_one.py" + ((":" + "+".join(tags)) if tags else "")
    return prefix + base, source

def camera_label(fwd):
    """Same AZ/EL label views.rs prints for a camera (camera_label)."""
    import math
    l = math.sqrt(sum(float(v) * float(v) for v in fwd)) or 1e-9
    d = [-float(v) / l for v in fwd]
    el = math.degrees(math.asin(max(-1.0, min(1.0, d[1]))))
    az = math.degrees(math.atan2(d[2], d[0]))
    if az < 0.0:
        az += 360.0
    if el >= 89.0:
        return "TOP-DOWN"
    el_r = 0.0 if abs(el) < 0.5 else el
    az_r = 0.0 if az < 0.5 or az >= 359.5 else az
    return "AZ %.0f EL %+.0f" % (az_r, el_r)


def camera_spec(fwd):
    """Structured technical description of one camera, as JSON (Evans 2026-12-21: describe
    the camera position as a camera position; Qwen reads JSON). Captions travel in the
    layout-prompt bounding boxes; the direction is the orthographic viewing direction
    (from the camera toward the object)."""
    import math
    l = math.sqrt(sum(float(v) * float(v) for v in fwd)) or 1e-9
    vd = [float(v) / l for v in fwd]          # viewing direction: camera -> object
    d = [-v for v in vd]                      # camera position direction from the object
    el = math.degrees(math.asin(max(-1.0, min(1.0, d[1]))))
    az = math.degrees(math.atan2(d[2], d[0]))
    if az < 0.0:
        az += 360.0
    el_r = 0.0 if abs(el) < 0.5 else el
    az_r = 0.0 if az < 0.5 or az >= 359.5 else az
    return json.dumps({
        "type": "camera_view", "projection": "orthographic",
        "azimuth_deg": round(az_r, 1), "elevation_deg": round(el_r, 1),
        "view_direction": [round(vd[0], 3), round(vd[1], 3), round(vd[2], 3)],
    }, separators=(",", ":"))


def build_camera_boxes(cams, width, height):
    """One bbox per sheet panel; metadata desc is the camera location label only."""
    if not isinstance(cams, list) or not cams:
        return None
    boxes = []
    for c in cams:
        if not isinstance(c, dict):
            return None
        rect = c.get("rect")
        fwd = c.get("fwd")
        if not (isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, int) for v in rect)):
            return None
        if not (isinstance(fwd, list) and len(fwd) == 3):
            return None
        x, y, rw, rh = rect
        if rw <= 0 or rh <= 0 or x < 0 or y < 0 or x + rw > width or y + rh > height:
            return None
        boxes.append({
            "x": x, "y": y, "width": rw, "height": rh,
            "metadata": {"type": "obj", "text": "", "desc": camera_spec(fwd), "palette": []},
        })
    return boxes


def load_extra_boxes(path, width, height):
    """Extra content boxes (e.g. {"label":"engine"}) appended after the camera boxes."""
    import json as _json
    try:
        with open(path, encoding="utf-8") as fh:
            raw = _json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    out = []
    for b in raw:
        if not isinstance(b, dict):
            continue
        try:
            x, y, w, h = int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"])
        except (KeyError, TypeError, ValueError):
            continue
        label = str(b.get("desc") or b.get("label") or "").strip()
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height or not label:
            continue
        out.append({"x": x, "y": y, "width": w, "height": h,
                    "metadata": {"type": str(b.get("type") or "obj"), "text": str(b.get("text") or ""),
                                 "desc": label, "palette": []}})
    return out


def generator_pointers(bbox_boxes=None):
    if bbox_boxes is not None:
        return {"workflow": "blender/tools/moss_depth.py:graph_bbox", "unet": BBOX_UNET,
                "lora": BBOX_LORA, "clip": CLIP, "vae": VAE, "steps": BBOX_STEPS,
                "cfg": BBOX_CFG, "boxes": len(bbox_boxes), "layout_prompt": True}
    return {"workflow": "blender/tools/moss_depth.py", "unet": UNET, "lora": LORA,
            "clip": CLIP, "vae": VAE, "steps": 30, "cfg": 4.0}

def write_prompt_record(out, prompt_sent, prompt_source, neg, seed, seed_pinned, generator=None):
    """Write the verbatim MOSS prompt/NEG/seed/pointers beside moss.png (moss.prompt.json)."""
    path = os.path.splitext(out)[0] + ".prompt.json"
    payload = {"prompt": prompt_sent, "neg": neg, "seed": int(seed),
               "seed_pinned": bool(seed_pinned), "source": prompt_source,
               "generator": generator if generator is not None else generator_pointers()}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1)
    os.replace(tmp, path)
    return path

def choose_seed(environ=None):
    """MOSS_SEED pins the seed for an A/B pair; otherwise random (was hard-coded 7)."""
    env = os.environ if environ is None else environ
    raw = env.get("MOSS_SEED")
    if raw is not None and str(raw).strip() != "":
        return int(raw), True
    return random.randrange(0, 2**31 - 1), False

def write_seed_record(out, seed, seed_pinned):
    """Write the seed beside the MOSS sheet (moss.seed.json) so status.json can carry it."""
    path = os.path.splitext(out)[0] + ".seed.json"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"seed": int(seed), "seed_pinned": bool(seed_pinned)}, fh)
    os.replace(tmp, path)
    return path

def main():
    src, out, prompt, res = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    if prompt.strip() in ("", "-"): prompt = None
    enrich_mode = os.environ.get("MOSS_ENRICH", "off")
    prompt_sent, prompt_source = moss_prompt_text(prompt, mode=enrich_mode)
    neg_env = os.environ.get("MOSS_NEG")
    neg_sent = neg_env if neg_env else NEG
    if prompt or prompt_source == "moss_one.py:neutral_pos":
        prompt = prompt_sent  # let the graph use its own default; a long prompt steers the palette
    w, h = [int(v) for v in res.lower().split('x')]
    # ComfyUI can reset the connection while restarting after an OOM or while another
    # job holds the GPU. A reset during upload/submit/download used to abort this
    # process at once (job 21e61dd36545, class F): retry the call a few times before
    # handing the failure back to the run loop.
    connect_tries = max(1, int(os.environ.get("MOSS_CONNECT_TRIES", "3")))
    connect_wait = float(os.environ.get("MOSS_CONNECT_WAIT", "20"))

    def conn_retry(label, fn):
        for i in range(1, connect_tries + 1):
            try:
                return fn()
            except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
                if i >= connect_tries:
                    raise
                print('moss: %s connection lost (%s: %s); retrying in %gs (%d/%d)'
                      % (label, type(ex).__name__, ex, connect_wait, i, connect_tries))
                time.sleep(connect_wait)

    try:
        name = conn_retry('upload', lambda: comfy.upload(src))
    except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
        print('moss: upload failed after %d tries: %s: %s'
              % (connect_tries, type(ex).__name__, ex))
        return 3
    # seed: was hard-coded 7 (every run identical). Random by default now so a retry
    # explores; MOSS_SEED=<n> pins it for reproducibility.
    seed, seed_pinned = choose_seed()
    print('moss: seed', seed)

    # Depth + camera-box layout workflow (th-e48): when run passes cams.json, each
    # panel gets a bbox whose caption is the camera location label printed on the
    # sheet, and the whole description stays the layout prompt's base text. The
    # depth image itself should be unlabeled. Falls back to the legacy graph when
    # there is no cams manifest.
    boxes = None
    cams_path = os.environ.get("MOSS_CAMS")
    if cams_path:
        try:
            with open(cams_path, encoding="utf-8") as fh:
                boxes = build_camera_boxes(json.load(fh), w, h)
            if boxes:
                extra_path = os.environ.get("MOSS_EXTRA_BOXES")
                extra = load_extra_boxes(extra_path, w, h) if extra_path else []
                if extra:
                    boxes.extend(extra)
                    print('moss: extra boxes', len(extra), 'from', extra_path)
                print('moss: camera boxes', len(boxes), 'from', cams_path)
            else:
                print('moss: cams manifest has no usable rects; legacy graph')
        except (OSError, ValueError) as ex:
            print('moss: cams manifest unreadable (%s); legacy graph' % type(ex).__name__)
    bbox_generator = generator_pointers(boxes) if boxes else None
    bbox_neg = (os.environ.get("MOSS_NEG") or "")

    def submit(w, h):
        if boxes:
            g = graph_bbox(name, boxes, w, h, prompt_sent, seed=seed, neg=bbox_neg)
        else:
            g = graph(name, prompt=(prompt if prompt else None), res=w, res_h=h, seed=seed, neg=neg_sent)
        try:
            pid = comfy._post('/prompt', {"prompt": g, "client_id": "dustbake-run"})['prompt_id']
        except urllib.error.HTTPError as ex:
            # A 5xx is the server restarting/overloaded — let conn_retry try again.
            if ex.code >= 500:
                raise
            # A graph/input refusal happens before execution and comes back as HTTP 400
            # with the reason in the body. Keep that sentence; a bare traceback says nothing.
            body = ex.read().decode(errors='replace')
            print('moss: REJECTED', ex.code, body[:2000].replace('\n', ' '))
            raise SystemExit(4)
        print('moss: submitted', pid[:8], f'{w}x{h}')
        return pid

    def submit_retry(w, h):
        return conn_retry('submit', lambda: submit(w, h))

    def error_detail(status):
        """The useful part of a ComfyUI error status (messages, not the 400-char blob).

        ComfyUI puts execution_error last in `messages`; its exception_type /
        exception_message / node_type explain WHY generation failed. A truncated
        json.dumps() of the whole status loses them because execution_cached precedes it.
        """
        parts = []
        for msg in status.get('messages') or []:
            if not (isinstance(msg, (list, tuple)) and len(msg) >= 2):
                continue
            kind, info = msg[0], msg[1]
            if not isinstance(info, dict):
                continue
            if kind in ('execution_error', 'execution_interrupted'):
                node = '%s(%s)' % (info.get('node_id', '?'), info.get('node_type', '?'))
                etype = info.get('exception_type') or ''
                emsg = (info.get('exception_message') or '').strip()
                parts.append('%s node=%s %s: %s' % (kind, node, etype, emsg))
                tb = info.get('traceback') or []
                if isinstance(tb, list) and tb:
                    tail = ''.join(str(x) for x in tb[-3:]).strip()
                    if tail:
                        parts.append('traceback: ' + tail.replace('\n', ' | '))
            elif kind in ('prompt_outputs_failed_validation', 'node_errors'):
                parts.append('%s: %s' % (kind, json.dumps(info, sort_keys=True)))
        if not parts:
            parts.append(json.dumps(status, sort_keys=True))
        detail = ' ; '.join(parts)
        return detail[:3000]

    try:
        pid = submit_retry(w, h)
    except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
        print('moss: submit failed after %d tries: %s: %s'
              % (connect_tries, type(ex).__name__, ex))
        return 3
    t0 = time.time()
    resets = 0
    while time.time() - t0 < 900:
        try:
            hist = json.loads(comfy._get('/history/' + pid).decode())
        except Exception as ex:
            # ComfyUI restarts itself after a CUDA OOM; give it a moment and resubmit once
            resets += 1
            if resets > 2:
                print('moss: server connection failed twice:', ex); return 3
            print('moss: connection lost, waiting 20s and resubmitting (attempt', resets, ')')
            time.sleep(20)
            try:
                pid = submit_retry(w, h)
            except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
                print('moss: resubmit failed:', type(ex).__name__, ex); return 3
            t0 = time.time(); continue
        if pid in hist:
            e = hist[pid]
            if e.get('status', {}).get('status_str') == 'error':
                detail = error_detail(e.get('status'))
                low = detail.lower()
                oom = any(k in low for k in ('out of memory', 'oom_exception',
                                             'exceed allowed memory', 'allocation on device'))
                if oom and w > 512:
                    # another job is holding VRAM; halve and try once
                    w, h = w // 2, h // 2
                    print('moss: out of memory at', f'{w*2}x{h*2}', '-> retrying at', f'{w}x{h}')
                    print('moss: cause', detail[:1000])
                    try:
                        pid = submit_retry(w, h)
                    except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
                        print('moss: resubmit failed:', type(ex).__name__, ex); return 3
                    t0 = time.time(); continue
                print('moss: ERROR', pid[:8], detail); return 2
            imgs = [im for n in e.get('outputs', {}).values() for im in n.get('images', [])]
            if imgs:
                try:
                    conn_retry('download', lambda: comfy.download(imgs[0], out))
                except (ConnectionError, TimeoutError, urllib.error.URLError) as ex:
                    print('moss: download failed after %d tries: %s: %s'
                          % (connect_tries, type(ex).__name__, ex))
                    return 3
                try:
                    write_seed_record(out, seed, seed_pinned)
                    write_prompt_record(out, prompt_sent, prompt_source,
                                        (bbox_neg if boxes else neg_sent), seed, seed_pinned,
                                        generator=bbox_generator)
                except OSError as ex:
                    print('moss: seed record failed:', type(ex).__name__, ex)
                print('moss: got', out, round(time.time() - t0, 1), 's'); return 0
        time.sleep(2)
    print('moss: TIMEOUT'); return 3

if __name__ == "__main__":
    sys.exit(main())
