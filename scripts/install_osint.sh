#!/usr/bin/env bash
# Install the OSINT sidecar used by rose/tools/osint.py (image_osint, place_lookup, own_asset_check).
# Everything goes under ~/.local/share/rose-osint (override with ROSE_OSINT_HOME). ROSE's own environment is not
# touched: the packages live in their own venv, and ROSE runs them as separate processes.
#   venv/      dnspython, dnstwist, sherlock-project, opencv-python-headless (face DETECTION guard only)
#   exiftool/  Phil Harvey's ExifTool (Perl), checked against exiftool.org's published SHA-256
#   models/    OpenCV Zoo YuNet face detector, checked against its Git LFS SHA-256
# Safe to run again: it upgrades the packages and skips downloads that are already in place.
set -euo pipefail
HOME_DIR="${ROSE_OSINT_HOME:-$HOME/.local/share/rose-osint}"
YUNET_SHA=8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4
mkdir -p "$HOME_DIR"/{dl,models}
cd "$HOME_DIR"

command -v uv >/dev/null || { echo "uv is required (https://docs.astral.sh/uv/)"; exit 1; }
command -v perl >/dev/null || { echo "perl is required for ExifTool"; exit 1; }
[ -x venv/bin/python ] || uv venv -q --python 3.12 venv
uv pip install -q --upgrade --python venv/bin/python dnspython dnstwist sherlock-project opencv-python-headless

V=$(curl -fsSL https://exiftool.org/ver.txt)
if [ ! -x "Image-ExifTool-$V/exiftool" ]; then
  TGZ="dl/Image-ExifTool-$V.tar.gz"
  curl -fsSL -o "$TGZ" "https://sourceforge.net/projects/exiftool/files/Image-ExifTool-$V.tar.gz/download"
  WANT=$(curl -fsSL https://exiftool.org/checksums.txt | sed -n "s/^SHA2-256(Image-ExifTool-$V.tar.gz)= *//p")
  GOT=$(sha256sum "$TGZ" | cut -d' ' -f1)
  [ -n "$WANT" ] && [ "$WANT" = "$GOT" ] || { echo "ExifTool checksum mismatch ($GOT vs $WANT)"; rm -f "$TGZ"; exit 1; }
  tar xzf "$TGZ"
fi
ln -sfn "Image-ExifTool-$V" exiftool

M=models/face_detection_yunet_2023mar.onnx
if [ ! -f "$M" ] || [ "$(sha256sum "$M" | cut -d' ' -f1)" != "$YUNET_SHA" ]; then
  curl -fsSL -o "$M.tmp" https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
  [ "$(sha256sum "$M.tmp" | cut -d' ' -f1)" = "$YUNET_SHA" ] || { echo "YuNet checksum mismatch"; rm -f "$M.tmp"; exit 1; }
  mv "$M.tmp" "$M"
fi

echo "OSINT sidecar ready in $HOME_DIR"
echo "  exiftool $(perl exiftool/exiftool -ver) | $(venv/bin/sherlock --version 2>/dev/null | head -1) | dnstwist $(venv/bin/python -c 'import dnstwist;print(dnstwist.__version__)')"
echo "List your own emails/domains/usernames in ~/.config/rose/osint_assets.toml (own_asset_check refuses others)."
