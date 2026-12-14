#!/usr/bin/env python3
"""clip_score.py — text-vs-image cosines for the `alignment` block (ticket #1161).

Runs under the joycaption venv (torch + transformers + PIL), never under the
service's /usr/bin/python3, which has none of the three:

    /home/sexton/joycaption/venv/bin/python clip_score.py <image> <texts.json>

texts.json is an object of name -> text.  Prints ONE JSON object on stdout:

    {"model": ..., "image_px": [w, h], "cosines": {name: float},
     "tokens": {name: int}, "token_limit": 77}

No threshold, no verdict, no band: these are cosines in ONE metric space
(CLIP's image and text embeddings live in the same one), printed side by side
so a reader can take the margin themselves.  CLIP truncates at 77 tokens and
`tokens` says which texts ran past it, because a text that was cut is not a
text that was measured whole.
"""
import json
import sys

import torch
from PIL import Image
from transformers import CLIPModel, CLIPProcessor

MODEL = "openai/clip-vit-base-patch32"
TOKEN_LIMIT = 77


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"error": "usage: clip_score.py <image> <texts.json>"}))
        return 2
    image_path, texts_path = argv[0], argv[1]
    with open(texts_path, encoding="utf-8") as handle:
        texts = json.load(handle)
    if not isinstance(texts, dict) or not texts:
        print(json.dumps({"error": "texts.json must be a non-empty object of name -> text"}))
        return 2
    names = list(texts)

    model = CLIPModel.from_pretrained(MODEL)
    proc = CLIPProcessor.from_pretrained(MODEL)
    model.eval()

    image = Image.open(image_path).convert("RGB")
    with torch.no_grad():
        inputs = proc(text=[str(texts[n]) for n in names], images=image,
                      return_tensors="pt", padding=True, truncation=True,
                      max_length=TOKEN_LIMIT)
        out = model(**inputs)
        logits = out.logits_per_image[0]
        cosines = (logits / model.logit_scale.exp()).tolist()

    tokens = {n: len(proc.tokenizer(str(texts[n]))["input_ids"]) for n in names}
    print(json.dumps({
        "model": MODEL,
        "image_px": [image.width, image.height],
        "cosines": {n: round(float(c), 6) for n, c in zip(names, cosines)},
        "tokens": tokens,
        "token_limit": TOKEN_LIMIT,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
