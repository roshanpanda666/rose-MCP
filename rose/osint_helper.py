"""OSINT sidecar helper: runs under the OSINT venv's Python (~/.local/share/rose-osint/venv), never inside ROSE.

ROSE's own environment stays untouched: the third-party OSINT packages (PicImageSearch, dnspython, OpenCV) live
only in the sidecar venv, and rose/tools/osint.py calls this file with `python -I osint_helper.py <cmd> ...`.
It imports nothing from ROSE and prints one JSON object on stdout.

Commands:
  faces <image>                       face DETECTION only (YuNet): how big the largest face is. Used to refuse
                                      reverse image searches of photos of people. No recognition, no embeddings.
  reverse <file|url> <engines>        reverse image search (engines: tineye,bing,lens). People/social-profile
                                      cards that engines return (Bing "entities") are dropped, never returned.
  dns <domain>                        public DNS records for a domain (A/AAAA/MX/NS/TXT/CAA + _dmarc).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

MODEL = os.path.join(os.path.dirname(sys.executable), "..", "..", "models", "face_detection_yunet_2023mar.onnx")
MAX_ITEMS = 8


def faces(path: str) -> dict:
    import cv2

    img = cv2.imread(path)
    if img is None:
        return {"error": "could not read the image"}
    h, w = img.shape[:2]
    scale = min(1.0, 1280 / max(h, w))  # YuNet is fast on ~1 MP; tiny faces in a crowd don't matter here
    if scale < 1.0:
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
        h, w = img.shape[:2]
    det = cv2.FaceDetectorYN.create(os.path.abspath(MODEL), "", (w, h), 0.7, 0.3, 50)
    _, found = det.detect(img)
    boxes = [] if found is None else [(float(f[2]), float(f[3])) for f in found]
    biggest = max((max(bw / w, bh / h) for bw, bh in boxes), default=0.0)
    return {"count": len(boxes), "largest_fraction": round(biggest, 3)}


def _short(s: str | None, n: int = 160) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def _tineye(client, kw) -> dict:
    from PicImageSearch import Tineye

    r = await Tineye(client=client).search(**kw)
    return {"matches": [{"url": i.url, "domain": i.domain, "image": i.image_url, "size": i.size,
                         "crawled": i.crawl_date} for i in r.raw[:MAX_ITEMS]]}


async def _bing(client, kw) -> dict:
    from PicImageSearch import Bing

    r = await Bing(client=client).search(**kw)
    out: dict = {}
    if r.best_guess:
        out["best_guess"] = r.best_guess
    if r.pages_including:
        out["pages_including"] = [{"title": _short(p.name), "url": p.url} for p in r.pages_including[:MAX_ITEMS]]
    if r.visual_search:
        out["similar"] = [{"title": _short(v.name), "url": v.url} for v in r.visual_search[:5]]
    t = r.travel
    if t and (t.destination_name or t.attractions):
        out["place"] = {"destination": t.destination_name,
                        "attractions": [a.title for a in t.attractions[:5] if a.title]}
    if r.related_searches:
        out["related"] = [_short(x.text, 80) for x in r.related_searches[:5] if getattr(x, "text", "")]
    # r.entities is deliberately not returned: Bing's entity cards can name people and list their social profiles.
    return out


async def _lens(client, kw) -> dict:
    from PicImageSearch import GoogleLens

    r = await GoogleLens(client=client, search_type="all").search(**kw)
    out = {"matches": [{"title": _short(i.title), "url": i.url, "site": getattr(i, "site_name", "")}
                       for i in r.raw[:MAX_ITEMS]]}
    rel = [_short(x.title, 80) for x in getattr(r, "related_searches", [])[:5] if x.title]
    if rel:
        out["related"] = rel
    return out


ENGINES = {"tineye": _tineye, "bing": _bing, "lens": _lens}


async def reverse(target: str, engines: list[str]) -> dict:
    from PicImageSearch import Network

    kw = {"url": target} if target.startswith(("http://", "https://")) else {"file": target}
    async with Network(timeout=40) as client:
        async def one(name):
            try:
                return name, await ENGINES[name](client, kw)
            except Exception as e:  # one engine failing (blocked, layout change) must not sink the others
                return name, {"error": f"{type(e).__name__}: {_short(str(e), 200)}"}

        done = await asyncio.gather(*(one(n) for n in engines if n in ENGINES))
    return dict(done)


def dns(domain: str) -> dict:
    import dns.resolver

    res = dns.resolver.Resolver()
    res.lifetime = 8
    out: dict = {}
    for rtype, name in (("A", domain), ("AAAA", domain), ("MX", domain), ("NS", domain), ("TXT", domain),
                        ("CAA", domain), ("TXT", "_dmarc." + domain)):
        key = rtype if name == domain else "DMARC"
        try:
            out[key] = sorted(r.to_text().strip('"') if rtype == "TXT" else r.to_text() for r in res.resolve(name, rtype))
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            out[key] = []
        except Exception as e:
            out[key] = {"error": type(e).__name__}
    return out


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    try:
        if cmd == "faces":
            result = faces(argv[2])
        elif cmd == "reverse":
            result = asyncio.run(reverse(argv[2], argv[3].split(",")))
        elif cmd == "dns":
            result = dns(argv[2])
        else:
            result = {"error": f"unknown command {cmd!r}"}
    except Exception as e:
        result = {"error": f"{type(e).__name__}: {_short(str(e), 300)}"}
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
