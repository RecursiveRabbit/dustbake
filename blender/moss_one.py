"""moss_one.py <depth.png> <out.png> <prompt> <WxH> — one MOSS generation through Comfy."""
import sys, os, json, time, random, urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy
from moss_depth import graph, POS, NEG, UNET, LORA, CLIP, VAE

DEFAULT_PREFIX = "Preview of unlit textured game asset against a solid flat black background.\n\n"

def moss_prompt_text(description, environ=None):
    """The verbatim prompt actually sent to MOSS, plus its source.

    A description gets the system prefix (unless it already starts with it); no
    description falls back to moss_depth.POS, exactly as graph() resolves prompt or POS.
    """
    env = os.environ if environ is None else environ
    text = (description or "").strip()
    if text in ("", "-"):
        return POS, "moss_depth.POS"
    prefix = env.get("MOSS_PREFIX", DEFAULT_PREFIX)
    if not text.startswith("Preview of unlit textured game asset"):
        text = prefix + text
    return text, "moss_one.py"

def generator_pointers():
    return {"workflow": "blender/tools/moss_depth.py", "unet": UNET, "lora": LORA,
            "clip": CLIP, "vae": VAE, "steps": 30, "cfg": 4.0}

def write_prompt_record(out, prompt_sent, prompt_source, neg, seed, seed_pinned):
    """Write the verbatim MOSS prompt/NEG/seed/pointers beside moss.png (moss.prompt.json)."""
    path = os.path.splitext(out)[0] + ".prompt.json"
    payload = {"prompt": prompt_sent, "neg": neg, "seed": int(seed),
               "seed_pinned": bool(seed_pinned), "source": prompt_source,
               "generator": generator_pointers()}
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
    prompt_sent, prompt_source = moss_prompt_text(prompt)
    neg_env = os.environ.get("MOSS_NEG")
    neg_sent = neg_env if neg_env else NEG
    if prompt:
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

    def submit(w, h):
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
                    write_prompt_record(out, prompt_sent, prompt_source, neg_sent, seed, seed_pinned)
                except OSError as ex:
                    print('moss: seed record failed:', type(ex).__name__, ex)
                print('moss: got', out, round(time.time() - t0, 1), 's'); return 0
        time.sleep(2)
    print('moss: TIMEOUT'); return 3

if __name__ == "__main__":
    sys.exit(main())
