"""comfy.py — minimal ComfyUI client for this pod. No hardcoded foreign paths."""
import json, os, time, uuid, urllib.request, urllib.parse, mimetypes

HOST = os.environ.get("COMFY_HOST", "http://10.0.0.72:8188")

def _post(path, payload, timeout=60):
    req = urllib.request.Request(HOST + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def _get(path, timeout=60):
    with urllib.request.urlopen(HOST + path, timeout=timeout) as r:
        return r.read()

def upload(path, overwrite=True):
    """POST an image to ComfyUI's input/ and return the name a graph can reference."""
    boundary = uuid.uuid4().hex
    name = os.path.basename(path)
    body = b""
    for k, v in (("overwrite", "true" if overwrite else "false"),):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\n"
             f"Content-Type: {ctype}\r\n\r\n").encode()
    body += open(path, "rb").read() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(HOST + "/upload/image", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())["name"]

def run(graph, timeout=600, poll=1.5):
    pid = _post("/prompt", {"prompt": graph, "client_id": uuid.uuid4().hex})["prompt_id"]
    t0 = time.time()
    while time.time() - t0 < timeout:
        h = json.loads(_get("/history/" + pid).decode())
        if pid in h:
            e = h[pid]
            if e.get("status", {}).get("status_str") == "error":
                raise RuntimeError(json.dumps(e.get("status"))[:2000])
            for node in e.get("outputs", {}).values():
                if node.get("images"):
                    return node["images"][0], round(time.time() - t0, 1)
        time.sleep(poll)
    raise RuntimeError(f"timeout after {timeout}s (pid {pid})")

def download(img, out_path):
    url = "%s/view?filename=%s&subfolder=%s&type=%s" % (
        HOST, urllib.parse.quote(img["filename"]),
        urllib.parse.quote(img.get("subfolder", "")), img["type"])
    with urllib.request.urlopen(url, timeout=180) as r:
        raw = r.read()
    open(out_path, "wb").write(raw)
    return out_path, len(raw)
