"""OSINT tools: scope guards (own assets only, no photos of people, no local-network fetches) and result shaping.
Offline: outside services and the sidecar are replaced with fakes."""

from __future__ import annotations

import pytest
from PIL import Image

from rose import guard, server
from rose.common import ToolError
from rose.tools import osint


@pytest.fixture
def assets(tmp_path, monkeypatch):
    f = tmp_path / "assets.toml"
    f.write_text('emails = ["Me@Example.com"]\ndomains = ["example.com"]\nusernames = ["myhandle"]\n')
    monkeypatch.setattr(osint, "ASSETS_FILE", f)
    return f


@pytest.fixture
def photo(tmp_path, monkeypatch):
    from rose.tools import files

    monkeypatch.setattr(files, "allowed_dirs", lambda: [tmp_path])
    p = tmp_path / "place.jpg"
    Image.new("RGB", (64, 48), "skyblue").save(p)
    return p


def test_tools_registered_last_and_marked():
    names = [fn.__name__ for fn, _ in server._tool_table(include_optional=False)]
    i = names.index("image_osint")  # appended after every older tool (later tools may follow)
    assert names[i:i + 3] == ["image_osint", "place_lookup", "own_asset_check"]
    for n in names[i:i + 3]:
        assert n in guard.UNTRUSTED_TOOLS and n in guard.OPEN_WORLD_READS


def test_asset_file_created_from_template(tmp_path, monkeypatch):
    f = tmp_path / "sub" / "osint_assets.toml"
    monkeypatch.setattr(osint, "ASSETS_FILE", f)
    assert osint.own_asset_check()["emails"] == []
    assert f.exists() and (f.stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("kind,value", [("email", "someone@else.com"), ("domain", "notmine.com"),
                                        ("domain", "example.com.evil.net"), ("username", "otherhandle")])
def test_refuses_assets_that_are_not_the_users(assets, kind, value):
    with pytest.raises(ToolError, match="own-asset list"):
        osint.own_asset_check(kind, value)


def test_accepts_own_assets_normalised(assets, monkeypatch):
    seen = []
    monkeypatch.setattr(osint, "_email_check", lambda v: seen.append(("email", v)) or {})
    monkeypatch.setattr(osint, "_domain_check", lambda v, la: seen.append(("domain", v)) or {})
    monkeypatch.setattr(osint, "_username_check", lambda v: seen.append(("username", v)) or {})
    osint.own_asset_check("email", " ME@example.COM ")
    osint.own_asset_check("domain", "https://mail.Example.com/login")
    osint.own_asset_check("username", "@MyHandle")
    assert seen == [("email", "me@example.com"), ("domain", "mail.example.com"), ("username", "myhandle")]


def test_reverse_refuses_photos_of_people(photo, monkeypatch):
    monkeypatch.setattr(osint, "_faces", lambda p: {"count": 1, "largest_fraction": 0.4})
    with pytest.raises(ToolError, match="person's face"):
        osint.image_osint(str(photo), "reverse")


def test_reverse_fails_closed_without_face_guard(photo, monkeypatch, tmp_path):
    monkeypatch.setattr(osint, "SIDECAR", tmp_path / "missing")
    with pytest.raises(ToolError, match="face-detection guard isn't installed"):
        osint.image_osint(str(photo), "reverse")


def test_reverse_local_file_uploads_nothing(photo, monkeypatch):
    monkeypatch.setattr(osint, "_faces", lambda p: {"count": 0, "largest_fraction": 0.0})
    out = osint.image_osint(str(photo), "reverse")
    assert set(out["upload_pages"]) == {"google_lens", "bing", "tineye"} and "search_links" not in out


def test_search_links_exclude_face_matching_engine():
    links = osint._search_links("https://img.example/a b.jpg")
    assert "yandex" not in str(links).lower()
    assert links["tineye"].endswith("url=https%3A%2F%2Fimg.example%2Fa%20b.jpg")


@pytest.mark.parametrize("url", ["http://127.0.0.1:9223/json", "http://192.168.1.1/x.jpg", "http://localhost/x.jpg"])
def test_image_urls_must_be_public(url):
    with pytest.raises(ToolError, match="local/private"):
        osint.image_osint(url, "exif")


def test_local_images_follow_the_file_allowlist(photo):
    with pytest.raises(ToolError, match="Access denied"):
        osint.image_osint("/etc/hostname", "exif")


def test_geolocate_uses_gps_then_reverse_geocodes(photo, monkeypatch):
    monkeypatch.setattr(osint, "_exif", lambda p: {"GPSLatitude": 48.8584, "GPSLongitude": 2.2945,
                                                   "DateTimeOriginal": "2026:06:01 10:00:00"})
    monkeypatch.setattr(osint, "_reverse_geocode", lambda la, lo: {"lat": la, "lon": lo, "place": "Paris"})
    monkeypatch.setattr(osint, "_ocr_text", lambda p: "")
    out = osint.image_osint(str(photo))
    assert out["gps"]["place"] == "Paris" and out["taken"].startswith("2026") and "next" not in out


def test_geolocate_without_gps_points_to_visual_clues(photo, monkeypatch):
    monkeypatch.setattr(osint, "_exif", lambda p: {})
    monkeypatch.setattr(osint, "_ocr_text", lambda p: "AVENUE GUSTAVE EIFFEL")
    out = osint.image_osint(str(photo), include_image=True)
    assert isinstance(out, list) and '"gps": null' in out[0] and "place_lookup" in out[0]


def test_mail_security_flags():
    weak = osint._mail_security({"TXT": ["v=spf1 +all"], "DMARC": ["v=DMARC1; p=none"]})
    assert any("+all" in i for i in weak["issues"]) and weak["dmarc_policy"] == "none"
    good = osint._mail_security({"TXT": ["v=spf1 -all"], "DMARC": ["v=DMARC1;p=reject"]})
    assert good["issues"] == []


def test_username_check_drops_sites_that_match_any_name(monkeypatch):
    def fake(name, timeout_s=6):
        hits = {"Noisy": f"https://noisy.example/{name}"}
        if name == "myhandle":
            hits["GitHub"] = "https://github.com/myhandle"
        return hits

    monkeypatch.setattr(osint, "_sherlock", fake)
    out = osint._username_check("myhandle")
    assert out["sites"] == {"GitHub": "https://github.com/myhandle"} and out["ignored_unreliable_sites"] == 1


def test_place_lookup_validates(monkeypatch):
    with pytest.raises(ToolError):
        osint.place_lookup()
    with pytest.raises(ToolError):
        osint.place_lookup(lat=120, lon=0)
