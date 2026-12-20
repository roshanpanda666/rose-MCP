"""OSINT tools, deliberately narrow: where a photo came from, where a photo of a place was taken, and checks on
the user's OWN domains, emails and usernames.

Out of scope, on purpose: face recognition, or anything that identifies a person or finds their accounts from a
photo. Reverse image search refuses photos that centre on a person's face (face DETECTION only, YuNet: it says
"there is a face", never whose), and the asset checks only run on values listed in the user's own asset file.

Open-source pieces (all outside ROSE's own environment, installed by scripts/install_osint.sh):
* ExifTool (Phil Harvey)                  photo metadata, GPS          ~/.local/share/rose-osint/exiftool
* OpenCV + YuNet face detector            the "is this a person?" guard  sidecar venv
* dnspython, dnstwist (elceef)            DNS records, look-alike domains sidecar venv
* Sherlock (sherlock-project)             where the user's handle exists sidecar venv
Public services (no key): OpenStreetMap Nominatim (geocoding), rdap.org (registration), crt.sh / Cert Spotter
(certificate transparency), XposedOrNot (breaches; Have I Been Pwned instead when HIBP_API_KEY is set).

Reverse image search engines (Google Lens, Bing, TinEye) block automated clients with CAPTCHAs, and ROSE does not
try to get around that. So the search itself is done by the user: ROSE checks the photo, builds the search links
for the model to open with open_url (so the guard's normal open_url rules apply). Nothing is uploaded by ROSE.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import random
import re
import socket
import string
import subprocess
import threading
import time
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse

from rose.common import ToolError
from rose.config import ROSE_HOME

SIDECAR = Path(os.environ.get("ROSE_OSINT_HOME", Path.home() / ".local" / "share" / "rose-osint"))
VENV_BIN = SIDECAR / "venv" / "bin"
EXIFTOOL = SIDECAR / "exiftool" / "exiftool"
HELPER = Path(__file__).resolve().parent.parent / "osint_helper.py"
CACHE = ROSE_HOME / "osint"
ASSETS_FILE = Path(os.environ.get("ROSE_OSINT_ASSETS", Path.home() / ".config" / "rose" / "osint_assets.toml"))
UA = "ROSE-local-assistant/0.3 (personal OSINT helper)"  # generic: no user details go to outside services

FACE_REFUSE_FRACTION = 0.08  # a face this big (share of the image's width/height) means the photo is of a person
MAX_DOWNLOAD = 20 * 1024 * 1024
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff", ".gif", ".bmp", ".avif"}

# Metadata worth returning. Serial numbers and camera-owner names are left out on purpose.
EXIF_TAGS = ["Make", "Model", "LensModel", "Software", "DateTimeOriginal", "CreateDate", "OffsetTimeOriginal",
             "GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSImgDirection", "GPSDateTime", "ImageWidth",
             "ImageHeight", "Artist", "Copyright", "Credit", "Source", "ImageDescription", "Headline", "City",
             "State", "Country", "Sub-location", "Location", "UserComment", "HistorySoftwareAgent"]

INSTALL_HINT = "Run ~/0x/projects/rose-MCP/scripts/install_osint.sh once to install the OSINT tools."


# ---------------------------------------------------------------- helpers

def _http():
    import httpx  # lazy: keeps ROSE's start-up light
    return httpx


def _get_json(url: str, timeout: float = 20, headers: dict | None = None):
    httpx = _http()
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True, headers={"User-Agent": UA, **(headers or {})})
    except httpx.TimeoutException:
        raise ToolError(f"{urlparse(url).netloc} did not answer within {int(timeout)} s.") from None
    except httpx.HTTPError as e:
        raise ToolError(f"{urlparse(url).netloc}: {type(e).__name__}") from None
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise ToolError(f"{urlparse(url).netloc} returned HTTP {r.status_code}.")
    try:
        return r.json()
    except ValueError:
        raise ToolError(f"{urlparse(url).netloc} returned something that isn't JSON.") from None


def _sidecar_python() -> str:
    py = VENV_BIN / "python"
    if not py.exists():
        raise ToolError("The OSINT sidecar isn't installed. " + INSTALL_HINT)
    return str(py)


def _helper(*args: str, timeout: float = 60) -> dict:
    try:
        p = subprocess.run([_sidecar_python(), "-I", str(HELPER), *args], capture_output=True, text=True,
                           timeout=timeout, cwd=str(SIDECAR))
    except subprocess.TimeoutExpired:
        raise ToolError(f"The OSINT helper ({args[0]}) took longer than {int(timeout)} s.") from None
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        raise ToolError(f"The OSINT helper ({args[0]}) failed: {(p.stderr or 'no output').strip()[-300:]}")
    return json.loads(lines[-1])


def _public_host(host: str) -> None:
    """Refuse URLs that point into this machine or the local network (no fetching from internal services)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ToolError(f"Can't resolve {host}.") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ToolError(f"{host} is a local/private address; only public image URLs are fetched.")


def _load_image(source: str) -> tuple[Path, str]:
    """(local path, public URL or ""). A URL is downloaded into ~/rose/osint (size-capped, public hosts only)."""
    source = source.strip()
    if source.startswith(("http://", "https://")):
        u = urlparse(source)
        if not u.hostname:
            raise ToolError("That URL has no host.")
        _public_host(u.hostname)
        CACHE.mkdir(parents=True, exist_ok=True)
        dest = CACHE / ("img-" + hashlib.sha256(source.encode()).hexdigest()[:16])
        if not dest.exists():
            httpx = _http()
            try:
                with httpx.stream("GET", source, timeout=30, follow_redirects=False,
                                  headers={"User-Agent": UA}) as r:
                    if r.status_code != 200:
                        raise ToolError(f"Downloading the image failed: HTTP {r.status_code}.")
                    if not r.headers.get("content-type", "").startswith("image/"):
                        raise ToolError("That URL isn't an image (content-type "
                                        f"{r.headers.get('content-type', '?')}).")
                    data = b""
                    for chunk in r.iter_bytes():
                        data += chunk
                        if len(data) > MAX_DOWNLOAD:
                            raise ToolError("The image is larger than 20 MB.")
            except httpx.HTTPError as e:
                raise ToolError(f"Downloading the image failed: {type(e).__name__}.") from None
            dest.write_bytes(data)
        return dest, source
    from rose.tools.files import _resolve  # same allowlist and credential rules as the file tools

    p = _resolve(source)
    if not p.is_file():
        raise ToolError(f"No such file: {p}")
    if p.suffix.lower() not in IMAGE_EXT:
        raise ToolError(f"{p.name} doesn't look like an image ({', '.join(sorted(IMAGE_EXT))}).")
    return p, ""


def _faces(path: Path) -> dict:
    if not (SIDECAR / "models" / "face_detection_yunet_2023mar.onnx").exists():
        raise ToolError("The face-detection guard isn't installed, so reverse image search stays off. " + INSTALL_HINT)
    out = _helper("faces", str(path), timeout=60)
    if "error" in out:
        raise ToolError(f"Couldn't check the image for people: {out['error']}")
    return out


def _person_photo(faces: dict) -> bool:
    return faces.get("largest_fraction", 0) >= FACE_REFUSE_FRACTION


# ---------------------------------------------------------------- EXIF

def _exif(path: Path) -> dict:
    if EXIFTOOL.exists():
        p = subprocess.run(["perl", str(EXIFTOOL), "-j", "-n", "-q", "-q", *[f"-{t}" for t in EXIF_TAGS], "--",
                            str(path)], capture_output=True, text=True, timeout=30)
        try:
            data = json.loads(p.stdout or "[{}]")[0]
        except (ValueError, IndexError):
            data = {}
        data.pop("SourceFile", None)
        return {k: v for k, v in data.items() if v not in ("", None)}
    # Fallback without ExifTool: Pillow's EXIF (fewer tags, GPS still read).
    from PIL import ExifTags, Image as PILImage

    with PILImage.open(path) as im:
        ex = im.getexif()
        out = {ExifTags.TAGS.get(k, str(k)): v for k, v in ex.items() if ExifTags.TAGS.get(k) in EXIF_TAGS}
        gps = ex.get_ifd(ExifTags.IFD.GPSInfo)
        out["ImageWidth"], out["ImageHeight"] = im.size

    def deg(v, ref):
        d = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
        return -d if ref in ("S", "W") else d

    if gps.get(2) and gps.get(4):
        out["GPSLatitude"], out["GPSLongitude"] = deg(gps[2], gps.get(1)), deg(gps[4], gps.get(3))
    return {k: (str(v) if not isinstance(v, (int, float)) else v) for k, v in out.items()}


# ---------------------------------------------------------------- geocoding (OpenStreetMap Nominatim)

_nominatim_lock = threading.Lock()
_nominatim_last = [0.0]


def _nominatim(path: str, params: dict) -> list | dict | None:
    """Nominatim's usage policy: at most 1 request per second, an identifying User-Agent."""
    with _nominatim_lock:
        wait = 1.1 - (time.monotonic() - _nominatim_last[0])
        if wait > 0:
            time.sleep(wait)
        q = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
        try:
            return _get_json(f"https://nominatim.openstreetmap.org/{path}?{q}&format=jsonv2", timeout=20,
                             headers={"Accept-Language": "en"})
        finally:
            _nominatim_last[0] = time.monotonic()


def _osm_link(lat: float, lon: float) -> str:
    return f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=17/{lat:.6f}/{lon:.6f}"


def _reverse_geocode(lat: float, lon: float) -> dict:
    r = _nominatim("reverse", {"lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "zoom": 17, "addressdetails": 1}) or {}
    if "error" in r:
        return {"lat": lat, "lon": lon, "place": None, "map": _osm_link(lat, lon)}
    addr = r.get("address") or {}
    keep = ("tourism", "amenity", "building", "road", "suburb", "city", "town", "village", "county", "state",
            "postcode", "country")
    return {"lat": round(lat, 6), "lon": round(lon, 6), "place": r.get("display_name"),
            "address": {k: addr[k] for k in keep if k in addr}, "map": _osm_link(lat, lon)}


def place_lookup(query: str = "", lat: float | None = None, lon: float | None = None, limit: int = 5) -> dict:
    """Geocode with OpenStreetMap: query='Eiffel Tower' -> coordinates (check a landmark you think a photo
    shows; add city/country), or lat+lon -> the address there."""
    if lat is not None and lon is not None:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ToolError("lat must be -90..90 and lon -180..180.")
        return _reverse_geocode(lat, lon)
    if not query.strip():
        raise ToolError("Give query='place name' or lat and lon.")
    limit = max(1, min(limit, 10))
    rows = _nominatim("search", {"q": query.strip()[:200], "limit": max(limit, 8)}) or []
    rows = sorted(rows, key=lambda r: -float(r.get("importance") or 0))[:limit]  # famous place first
    return {"query": query, "results": [
        {"name": r.get("display_name"), "type": f"{r.get('category')}/{r.get('type')}",
         "lat": float(r["lat"]), "lon": float(r["lon"]), "map": _osm_link(float(r["lat"]), float(r["lon"]))}
        for r in rows]}


# ---------------------------------------------------------------- image OSINT

def _search_links(image_url: str) -> dict:
    """Reverse-search links for a public image URL. Yandex is left out: its image search matches faces."""
    q = quote(image_url, safe="")
    return {"google_lens": f"https://lens.google.com/uploadbyurl?url={q}",
            "bing": f"https://www.bing.com/images/search?view=detailv2&iss=sbi&q=imgurl:{q}",
            "tineye": f"https://tineye.com/search?url={q}"}


UPLOAD_PAGES = {"google_lens": "https://lens.google.com/", "bing": "https://www.bing.com/visualsearch",
                "tineye": "https://tineye.com/"}


def _ocr_text(path: Path, max_chars: int = 600) -> str:
    """Signs, shop names, plates: only words tesseract is confident about (photos give lots of OCR noise)."""
    try:
        from io import BytesIO

        from PIL import Image as PILImage

        with PILImage.open(path) as im:
            im = im.convert("L")
            im.thumbnail((2400, 2400))
            from rose import ocr
            tsv = ocr.tsv(im)  # RapidOCR; None = tesseract
            buf = BytesIO()
            im.save(buf, format="PNG")
        if tsv is None:
            tsv = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "11", "tsv"], input=buf.getvalue(),
                                 capture_output=True, timeout=40).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    lines: dict[tuple, list[str]] = {}
    for row in tsv.splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12:
            continue
        word = f[11].strip()
        try:
            conf = float(f[10])
        except ValueError:
            continue
        alnum = sum(c.isalnum() for c in word)
        if conf >= 80 and alnum >= 3 and alnum >= 0.7 * len(word):
            lines.setdefault((f[2], f[3], f[4]), []).append(word)  # block, paragraph, line
    return "\n".join(" ".join(w) for w in lines.values())[:max_chars]


def _preview(path: Path):
    from io import BytesIO

    from mcp.server.mcpserver import Image
    from PIL import Image as PILImage

    with PILImage.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((768, 768))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=80)
    return Image(data=buf.getvalue(), format="jpeg")


def image_osint(source: str, action: Literal["geolocate", "exif", "reverse"] = "geolocate",
                include_image: bool = False) -> dict | list:
    """Photo of a place or thing (never identifies people). source=path or public URL. geolocate: EXIF GPS ->
    address, else text clues (include_image=true to look; verify with place_lookup). exif: metadata. reverse:
    search links for open_url."""
    path, url = _load_image(source)
    out: dict = {"image": url or str(path)}
    if action == "exif":
        out["exif"] = _exif(path) or "no metadata (often stripped by social sites and messengers)"
        return out
    if action == "reverse":
        faces = _faces(path)
        if _person_photo(faces):
            raise ToolError("This photo centres on a person's face. ROSE doesn't reverse-search photos of people "
                            "(that's how people get identified). It only searches photos of places and things.")
        if url:
            out["search_links"] = _search_links(url)
        else:
            out["upload_pages"] = UPLOAD_PAGES
            out["note"] = (f"Local file: the engines need an upload, which ROSE leaves to the user. Upload {path} "
                           "on one of these pages (drag the file in).")
        if faces.get("count"):
            out["people"] = "small faces in the background; the search is for the place/object only"
        return out
    # geolocate
    meta = _exif(path)
    lat, lon = meta.get("GPSLatitude"), meta.get("GPSLongitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
        out["gps"] = _reverse_geocode(float(lat), float(lon))
        if "GPSImgDirection" in meta:
            out["gps"]["camera_facing_deg"] = meta["GPSImgDirection"]
        out["source"] = "EXIF GPS (exact if the metadata is genuine; it can be edited)"
    else:
        out["gps"] = None
        out["source"] = "no GPS in the metadata: work from visual clues"
    when = meta.get("DateTimeOriginal") or meta.get("CreateDate")
    if when:
        out["taken"] = str(when) + (f" (UTC{meta['OffsetTimeOriginal']})" if meta.get("OffsetTimeOriginal") else "")
    for k in ("City", "State", "Country", "Sub-location", "Location", "ImageDescription", "Headline"):
        if meta.get(k):
            out.setdefault("metadata_place", {})[k] = meta[k]
    text = _ocr_text(path)
    if text:
        out["text_in_image"] = text
    if not out["gps"]:
        out["next"] = ("Look at the image (include_image=true) for landmarks, signs, script, road markings, "
                       "vegetation; confirm a guess with place_lookup(query=...). image_osint(action='reverse') "
                       "finds other copies of the photo, which often name the place.")
    if include_image:
        return [json.dumps(out, ensure_ascii=False), _preview(path)]
    return out


# ---------------------------------------------------------------- the user's own assets

ASSET_TEMPLATE = """# ROSE OSINT: your OWN assets. own_asset_check only runs on values listed here.
# Edit this file yourself (ROSE never writes to it after creating it).
emails = []      # e.g. ["me@example.com"]
domains = []     # e.g. ["example.com"]  (subdomains are covered)
usernames = []   # e.g. ["myhandle"]
"""


def _assets() -> dict[str, list[str]]:
    if not ASSETS_FILE.exists():
        ASSETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ASSETS_FILE.write_text(ASSET_TEMPLATE)
        ASSETS_FILE.chmod(0o600)
    try:
        data = tomllib.loads(ASSETS_FILE.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ToolError(f"Can't read {ASSETS_FILE}: {e}") from None
    return {k: [str(x).strip().lower() for x in data.get(k) or [] if str(x).strip()]
            for k in ("emails", "domains", "usernames")}


def _require_own(kind: str, value: str) -> str:
    v = value.strip().lower()
    if not v:
        raise ToolError(f"Give the {kind} to check.")
    a = _assets()
    if kind == "email":
        ok = v in a["emails"]
    elif kind == "domain":
        v = v.removeprefix("http://").removeprefix("https://").split("/")[0].rstrip(".")
        ok = any(v == d or v.endswith("." + d) for d in a["domains"])
    else:
        v = v.lstrip("@")
        ok = v in a["usernames"]
    if not ok:
        raise ToolError(f"{value!r} isn't in the user's own-asset list, and ROSE only checks the user's own "
                        f"{kind}s. If it's theirs, the user adds it to {ASSETS_FILE} (ROSE doesn't edit that file).")
    return v


DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")


def _rdap(domain: str) -> dict:
    d = _get_json(f"https://rdap.org/domain/{domain}", timeout=20)
    if not d:
        return {"registered": False}
    ev = {e.get("eventAction"): (e.get("eventDate") or "")[:10] for e in d.get("events", [])}
    registrar = next((e.get("vcardArray", [None, []])[1] for e in d.get("entities", [])
                      if "registrar" in e.get("roles", [])), [])
    name = next((x[3] for x in registrar or [] if x and x[0] == "fn"), "")
    return {"registered": True, "registrar": name, "created": ev.get("registration"),
            "expires": ev.get("expiration"), "updated": ev.get("last changed"), "status": d.get("status", [])}


def _subdomains(domain: str) -> dict:
    """Names from public certificate-transparency logs (crt.sh, then Cert Spotter if crt.sh is down)."""
    try:
        rows = _get_json(f"https://crt.sh/?q=%25.{domain}&output=json", timeout=35) or []
        names = {n.strip().lower().lstrip("*.") for r in rows for n in str(r.get("name_value", "")).split()}
        src = "crt.sh"
    except ToolError:
        rows = _get_json(f"https://api.certspotter.com/v1/issuances?domain={domain}&include_subdomains=true"
                         "&expand=dns_names", timeout=25) or []
        names = {n.lower().lstrip("*.") for r in rows for n in r.get("dns_names", [])}
        src = "certspotter"
    names = sorted(n for n in names if n == domain or n.endswith("." + domain))
    return {"source": src, "count": len(names), "names": names[:60]}


def _mail_security(rec: dict) -> dict:
    txt = rec.get("TXT") if isinstance(rec.get("TXT"), list) else []
    spf = [t for t in txt if t.lower().startswith("v=spf1")]
    dmarc = rec.get("DMARC") if isinstance(rec.get("DMARC"), list) else []
    pol = re.search(r"\bp=(\w+)", dmarc[0]).group(1) if dmarc and re.search(r"\bp=(\w+)", dmarc[0]) else None
    issues = []
    if not spf:
        issues.append("no SPF record: anyone can send mail claiming to be this domain")
    elif len(spf) > 1:
        issues.append("more than one SPF record (invalid)")
    elif spf[0].rstrip().endswith("+all"):
        issues.append("SPF ends in +all (allows every sender)")
    if not dmarc:
        issues.append("no DMARC record")
    elif pol == "none":
        issues.append("DMARC p=none only monitors; spoofed mail is still delivered")
    return {"spf": spf[0] if spf else None, "dmarc_policy": pol, "issues": issues}


def _lookalikes(domain: str) -> dict:
    exe = VENV_BIN / "dnstwist"
    if not exe.exists():
        raise ToolError("dnstwist isn't installed. " + INSTALL_HINT)
    try:
        p = subprocess.run([str(exe), "--registered", "--format", "json", "--threads", "32", "--", domain],
                           capture_output=True, text=True, timeout=150, cwd=str(SIDECAR))
        rows = json.loads(p.stdout or "[]")
    except subprocess.TimeoutExpired:
        return {"error": "dnstwist took longer than 150 s"}
    except ValueError:
        return {"error": "dnstwist output wasn't JSON"}
    hits = [{"domain": r["domain"], "how": r.get("fuzzer"), "a": (r.get("dns_a") or [])[:2],
             "mx": bool([m for m in r.get("dns_mx") or [] if m])}
            for r in rows if r.get("fuzzer") != "*original"]
    return {"registered_lookalikes": len(hits), "with_mail_server": sum(h["mx"] for h in hits),
            "list": hits[:40]}


def _domain_check(domain: str, lookalikes: bool) -> dict:
    if not DOMAIN_RE.match(domain):
        raise ToolError(f"{domain!r} isn't a domain name.")
    out: dict = {"domain": domain}
    try:
        out["registration"] = _rdap(domain)
    except ToolError as e:
        out["registration"] = {"error": str(e)}
    rec = _helper("dns", domain, timeout=60)
    out["dns"] = rec
    out["mail_security"] = _mail_security(rec)
    try:
        out["subdomains_in_ct_logs"] = _subdomains(domain)
    except ToolError as e:
        out["subdomains_in_ct_logs"] = {"error": str(e)}
    if lookalikes:
        out["lookalikes"] = _lookalikes(domain)
    else:
        out["lookalikes"] = "skipped (lookalikes=true runs dnstwist: ~1-2 min)"
    return out


def _hibp_key() -> str:
    key = os.environ.get("HIBP_API_KEY", "").strip()
    if key:
        return key
    try:
        return (Path.home() / ".config" / "rose" / "hibp.key").read_text().strip()
    except OSError:
        return ""


def _email_check(email: str) -> dict:
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ToolError(f"{email!r} isn't an email address.")
    key = _hibp_key()
    if key:
        rows = _get_json(f"https://haveibeenpwned.com/api/v3/breachedaccount/{quote(email)}?truncateResponse=false",
                         timeout=20, headers={"hibp-api-key": key}) or []
        breaches = [{"name": b.get("Name"), "date": b.get("BreachDate"), "data": b.get("DataClasses", [])[:8]}
                    for b in rows]
        source = "Have I Been Pwned"
    else:
        d = _get_json(f"https://api.xposedornot.com/v1/breach-analytics?email={quote(email)}", timeout=25) or {}
        details = ((d.get("ExposedBreaches") or {}).get("breaches_details")) or []
        breaches = [{"name": b.get("breach"), "date": b.get("xposed_date"),
                     "data": [x.strip() for x in str(b.get("xposed_data", "")).split(";") if x.strip()][:8],
                     "password": b.get("password_risk")} for b in details]
        if not breaches:  # breach-analytics can lag; check-email is the plain list
            c = _get_json(f"https://api.xposedornot.com/v1/check-email/{quote(email)}", timeout=20) or {}
            breaches = [{"name": n} for n in ((c.get("breaches") or [[]])[0])]
        source = "XposedOrNot"
    breaches.sort(key=lambda b: str(b.get("date") or ""), reverse=True)
    out = {"email": email, "source": source, "breach_count": len(breaches), "breaches": breaches[:40]}
    if breaches:
        out["advice"] = ("Change the password on every site where you reused one from these breaches, and turn on "
                         "2FA. Breaches with plaintext/easy-to-crack passwords matter most.")
    return out


SHERLOCK_LINE = re.compile(r"^\[\+\]\s*([^:]+):\s*(https?://\S+)")


def _sherlock(username: str, timeout_s: int = 6) -> dict[str, str]:
    exe = VENV_BIN / "sherlock"
    if not exe.exists():
        raise ToolError("Sherlock isn't installed. " + INSTALL_HINT)
    p = subprocess.run([str(exe), "--print-found", "--no-color", "--local", "--timeout", str(timeout_s), "--",
                        username], capture_output=True, text=True, timeout=240, cwd=str(SIDECAR))
    return {m.group(1).strip(): m.group(2) for m in map(SHERLOCK_LINE.match, p.stdout.splitlines()) if m}


def _username_check(username: str) -> dict:
    if not re.match(r"^[a-z0-9._-]{2,40}$", username):
        raise ToolError("Usernames are 2-40 letters, digits, '.', '_' or '-'.")
    # Some sites answer "found" for any name. A random control name, checked at the same time, shows which.
    control = "".join(random.choices(string.ascii_lowercase, k=8)) + "".join(random.choices(string.digits, k=4))
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(2) as pool:
        mine, ctrl = pool.map(_sherlock, (username, control))
    real = {k: v for k, v in mine.items() if k not in ctrl}
    return {"username": username, "found_on": len(real), "sites": dict(sorted(real.items())),
            "ignored_unreliable_sites": len(mine) - len(real),
            "note": "An account with your name isn't always yours: look for impersonation or old accounts to close."}


def own_asset_check(kind: Literal["list", "domain", "email", "username"] = "list", value: str = "",
                    lookalikes: bool = False) -> dict:
    """Check the user's OWN assets (others refused). domain: registration, DNS, SPF/DMARC, cert-log subdomains
    (lookalikes=true adds typo-squats, ~1 min). email: breaches. username: sites with that handle (~1 min)."""
    if kind == "list":
        return {"file": str(ASSETS_FILE), **_assets()}
    v = _require_own(kind, value)
    if kind == "domain":
        return _domain_check(v, lookalikes)
    if kind == "email":
        return _email_check(v)
    return _username_check(v)
