"""moss_one.py <depth.png> <out.png> <prompt> <WxH> — one MOSS generation through Comfy."""
import sys, os, json, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy
from moss_depth import graph

def main():
    src, out, prompt, res = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    if prompt.strip() in ("", "-"): prompt = None
    if prompt:
        PREFIX = "Preview of unlit textured game asset against a solid flat #00B140 background.\n\n"
        if not prompt.startswith("Preview of unlit textured game asset"):
            prompt = PREFIX + prompt  # let the graph use its own default; a long prompt steers the palette
    w, h = [int(v) for v in res.lower().split('x')]
    name = comfy.upload(src)
    g = graph(name, prompt=(prompt if prompt else None), res=w, res_h=h, seed=7)
    pid = comfy._post('/prompt', {"prompt": g, "client_id": "dustbake-run"})['prompt_id']
    print('moss: submitted', pid[:8], res)
    t0 = time.time()
    while time.time() - t0 < 900:
        hist = json.loads(comfy._get('/history/' + pid).decode())
        if pid in hist:
            e = hist[pid]
            if e.get('status', {}).get('status_str') == 'error':
                print('moss: ERROR', json.dumps(e.get('status'))[:400]); return 2
            imgs = [im for n in e.get('outputs', {}).values() for im in n.get('images', [])]
            if imgs:
                comfy.download(imgs[0], out)
                print('moss: got', out, round(time.time() - t0, 1), 's'); return 0
        time.sleep(2)
    print('moss: TIMEOUT'); return 3

sys.exit(main())
