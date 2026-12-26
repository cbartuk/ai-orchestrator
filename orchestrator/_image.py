"""Runs inside the sandbox: brings one picture that the architect generated into the project.

Stand-alone script: python -I _image.py IMAGE OUT [MAX_SIDE]. IMAGE is a file name in IMAGES, which only holds pictures
that the controller accepted with png() below. OUT ends in .png or .webp. Provenance is written next to the picture.
"""
import datetime
import hashlib
import io
import json
import os
import struct
import sys
import zlib

IMAGES = "/run/orchestrator-images"
MAX_BYTES, MAX_SIDE = 25 * 1024 * 1024, 4096


def png(data: bytes) -> str:
    """Decode a PNG completely and describe it. ValueError unless it is one undamaged 8-bit RGB or RGBA picture."""
    if len(data) > MAX_BYTES:
        raise ValueError(f"larger than {MAX_BYTES // 1024 // 1024} MB")
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG file")
    at, width, height, channels, packed, kind = 8, 0, 0, 0, [], b""
    while at < len(data):
        if kind == b"IEND" or len(data) < at + 12:
            raise ValueError("data after the end of the picture" if kind == b"IEND" else "truncated")
        size, kind = struct.unpack_from(">I4s", data, at)
        body, check = data[at + 8:at + 8 + size], data[at + 8 + size:at + 12 + size]
        if len(check) != 4 or struct.unpack(">I", check)[0] != zlib.crc32(kind + body):
            raise ValueError("damaged")
        if (kind == b"IHDR") != (at == 8):
            raise ValueError("damaged header")
        if kind == b"IHDR":
            if size != 13:
                raise ValueError("damaged header")
            width, height, depth, colour, *rest = struct.unpack(">IIBBBBB", body)
            if depth != 8 or colour not in (2, 6) or rest != [0, 0, 0]:
                raise ValueError("only 8-bit RGB or RGBA without interlacing is accepted")
            if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
                raise ValueError(f"{width}x{height} is outside 1..{MAX_SIDE}")
            channels = 3 if colour == 2 else 4
        elif kind == b"IDAT":
            packed.append(body)
        elif kind[:1].isupper() and kind != b"IEND":
            raise ValueError(f"unexpected part {kind!r}")
        at += 12 + size
    if kind != b"IEND":
        raise ValueError("truncated")
    line, unpack = 1 + width * channels, zlib.decompressobj()
    try:
        raw = unpack.decompress(b"".join(packed), height * line + 1)
    except zlib.error as exc:
        raise ValueError("damaged picture data") from exc
    if len(raw) != height * line or not unpack.eof or unpack.unused_data or max(raw[::line]) > 4:
        raise ValueError("the picture data does not match its size")
    return f"{width}x{height} {'RGB' if channels == 3 else 'RGBA'}"


def stop(text: str) -> None:
    print(f"REFUSED: {text}")
    sys.exit(1)


def main() -> None:
    name, out, *limit = sys.argv[1:]
    if os.path.basename(name) != name:
        stop("image is a file name without a directory")
    if not out.lower().endswith((".png", ".webp")):
        stop("out must end in .png or .webp")
    record = out + ".provenance.json"
    for path in (out, record):
        if os.path.lexists(path):
            stop(f"{path} exists already")
    with open(os.path.join(IMAGES, name), "rb") as handle:
        data = original = handle.read(MAX_BYTES + 1)
    about = png(data)
    if limit or out.lower().endswith(".webp"):
        try:
            from PIL import Image
        except ImportError:
            stop("this machine has no python3-pil: only a .png without max_side is possible")
        picture = Image.open(io.BytesIO(data))
        if limit:
            picture.thumbnail((max(int(limit[0]), 1),) * 2, Image.Resampling.LANCZOS)
        packed = io.BytesIO()
        picture.save(packed, **({"format": "PNG", "optimize": True} if out.lower().endswith(".png") else
                                {"format": "WEBP", "quality": 88, "method": 6}))
        data, about = packed.getvalue(), f"{about} -> {picture.width}x{picture.height}"
        if picture.mode == "RGBA":
            about += f", alpha {picture.getchannel('A').getextrema()}"
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "xb") as handle:
        handle.write(data)
    with open(record, "x", encoding="utf-8") as handle:
        json.dump({"source": "generated for this project with the native image tool of the Codex CLI", "image": name,
                   "original_sha256": hashlib.sha256(original).hexdigest(), "sha256": hashlib.sha256(data).hexdigest(),
                   "picture": about, "imported": datetime.date.today().isoformat()}, handle, indent=2)
        handle.write("\n")
    print(f"{out}: {about}, {len(data)} bytes\nprovenance: {record}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"FAILED: {exc}")
        sys.exit(1)
