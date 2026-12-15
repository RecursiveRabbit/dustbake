"""moss_one.py <depth.png> <out.png> <prompt> <WxH> — one MOSS generation through Comfy."""
import sys, os, json, time, random
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy
from moss_depth import graph

def main():
    src, out, prompt, res = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    if prompt.strip() in ("", "-"): prompt = None
    if prompt:
        PREFIX = os.environ.get("MOSS_PREFIX", "Preview of unlit textured game asset against a solid flat black background.\n\n")
        if not prompt.startswith("Preview of unlit textured game asset"):
            prompt = PREFIX + prompt  # let the graph use its own default; a long prompt steers the palette
    w, h = [int(v) for v in res.lower().split('x')]
    name = comfy.upload(src)
    # seed: was hard-coded 7 (every run identical). Random by default now so a retry
    # explores; MOSS_SEED=<n> pins it for reproducibility.
    seed = int(os.environ.get("MOSS_SEED", random.randrange(0, 2**31 - 1)))
    print('moss: seed', seed)

    def submit(w, h):
        g = graph(name, prompt=(prompt if prompt else None), res=w, res_h=h, seed=seed)
        pid = comfy._post('/prompt', {"prompt": g, "client_id": "dustbake-run"})['prompt_id']
        print('moss: submitted', pid[:8], f'{w}x{h}')
        return pid

    pid = submit(w, h)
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
            pid = submit(w, h); t0 = time.time(); continue
        if pid in hist:
            e = hist[pid]
            if e.get('status', {}).get('status_str') == 'error':
                blob = json.dumps(e.get('status'))
                if 'out of memory' in blob.lower() and w > 512:
                    # another job is holding VRAM; halve and try once
                    w, h = w // 2, h // 2
                    print('moss: out of memory at', f'{w*2}x{h*2}', '-> retrying at', f'{w}x{h}')
                    pid = submit(w, h); t0 = time.time(); continue
                print('moss: ERROR', blob[:400]); return 2
            imgs = [im for n in e.get('outputs', {}).values() for im in n.get('images', [])]
            if imgs:
                comfy.download(imgs[0], out)
                print('moss: got', out, round(time.time() - t0, 1), 's'); return 0
        time.sleep(2)
    print('moss: TIMEOUT'); return 3

sys.exit(main())
