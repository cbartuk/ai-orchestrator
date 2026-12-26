"""Runs inside the sandbox: downloads one free asset after its licence page was checked.

Stand-alone script: python -I -S _asset.py URL SOURCE LICENCE OUT. The gateway only lets it reach the approved
asset sites. SOURCE is the page that describes the asset; the claimed licence must be stated there. Sites in MIXED host
works under different licences: there only the licence field of the asset itself counts, and the page must link to the
file. A ZIP file is
unpacked into the directory OUT, and only harmless media types are kept. Provenance is written next to the asset.
"""
import datetime
import hashlib
import io
import json
import os
import re
import sys
import urllib.request
import zipfile
from urllib.parse import urlsplit

LICENCES = {"CC0-1.0": r"\bCC0\b|Creative Commons Zero|public domain dedication",
            "CC-BY-4.0": r"CC[ -]BY(?: |-)4\.0|Creative Commons Attribution 4\.0|Attribution 4\.0 International",
            "CC-BY-3.0": r"CC[ -]BY(?: |-)3\.0|Creative Commons Attribution 3\.0|Attribution 3\.0 (?:Unported|International)",
            "OFL-1.1": r"SIL Open Font Licen[sc]e|\bOFL\b"}
# Host of the file -> host of its page, and the part of that page which names the licence of this very asset. Elsewhere such
# pages mention other licences, e.g. in the names of collections, in comments and for suggested assets.
MIXED = {"opengameart.org": ("opengameart.org", r'field-name-field-art-licenses[^>]*>(.*?)<div class="field field-name-'),
         "static.poly.pizza": ("poly.pizza", r'"Licence":"([^"]*)"'),
         "game-icons.net": ("game-icons.net", r'rel="license">([^<]*)<')}
RESTRICTED = r"CC[ -]BY[ -](?:NC|ND)|Non-?Commercial|NoDeriv|Editorial use only|Personal use only"
TYPES = (".glb", ".gltf", ".bin", ".obj", ".mtl", ".fbx", ".png", ".jpg", ".jpeg", ".webp", ".hdr", ".exr", ".ktx2",
         ".ogg", ".wav", ".mp3", ".m4a", ".ttf", ".otf", ".txt")
MAX_BYTES, MAX_FILES = 100 * 1024 * 1024, 400


def stop(text: str) -> None:
    print(f"REFUSED: {text}")
    sys.exit(1)


def fetch(url: str, limit: int) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (asset-download)"})
    with urllib.request.urlopen(request, timeout=60) as answer:
        data = answer.read(limit + 1)
        if len(data) > limit:
            stop(f"{url} is larger than {limit // 1024 // 1024} MB")
        return data, answer.geturl()


def main() -> None:
    url, source, licence, out = sys.argv[1:5]
    html = fetch(source, 8 * 1024 * 1024)[0].decode("utf-8", "replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    if (host := urlsplit(url).hostname) in MIXED or urlsplit(source).hostname in {page for page, _ in MIXED.values()}:
        home, field = MIXED.get(host, ("", ""))
        found = re.findall(field, html, re.S) if home and home == urlsplit(source).hostname else []
        if len(found) != 1 or urlsplit(url).path not in html:
            stop(f"{source} is not the page of this file, or it does not state one licence for it")
        html = found[0]
    page = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    stated = re.search(LICENCES[licence], page, re.I)
    if not stated:
        stop(f"{source} does not state {licence}")
    if limit := re.search(RESTRICTED, page, re.I):
        stop(f"{source} mentions a restriction: {limit[0]!r}. Choose an asset with an unambiguous licence")
    data, final = fetch(url, MAX_BYTES)
    files: dict[str, bytes] = {}
    if data[:4] == b"PK\x03\x04":
        archive, total = zipfile.ZipFile(io.BytesIO(data)), 0
        for item in archive.infolist():
            name = item.filename.replace("\\", "/")
            if item.is_dir() or not name.lower().endswith(TYPES):
                continue
            if name.startswith("/") or ".." in name.split("/") or ":" in name:
                stop(f"unsafe name in the archive: {name!r}")
            total += item.file_size
            if total > 2 * MAX_BYTES or len(files) >= MAX_FILES:
                stop("the archive is too large")
            files[os.path.join(out, name)] = archive.read(item)
        record = os.path.join(out, "asset.license.json")
    else:
        if not out.lower().endswith(TYPES):
            stop(f"file type of {out!r} is not allowed; allowed: {' '.join(TYPES)}")
        if data[:2] in (b"MZ", b"#!") or data[:4] == b"\x7fELF" or data.lstrip()[:1] == b"<":
            stop("the download is a program or a web page, not an asset")
        files[out], record = data, out + ".license.json"
    if not files:
        stop("the archive contains no usable asset")
    for name in [*files, record]:
        if os.path.lexists(name):
            stop(f"{name} exists already")
    for name, content in files.items():
        os.makedirs(os.path.dirname(name) or ".", exist_ok=True)
        with open(name, "xb") as handle:
            handle.write(content)
    evidence = page[max(0, stated.start() - 120):stated.end() + 120].strip()
    with open(record, "x", encoding="utf-8") as handle:
        json.dump({"title": re.sub(r"\s+", " ", title[1]).strip()[:200] if title else "", "source": source, "url": url, "final_url": final, "licence": licence, "licence_evidence": evidence,
                   "retrieved": datetime.date.today().isoformat(), "sha256": hashlib.sha256(data).hexdigest(),
                   "files": sorted(os.path.relpath(n, os.path.dirname(record) or ".") for n in files)},
                  handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    print(f"{licence} confirmed on {source}: {evidence}")
    for name, content in sorted(files.items()):
        print(f"{len(content):>10} {name}")
    print(f"provenance: {record}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"FAILED: {exc}")
        sys.exit(1)
