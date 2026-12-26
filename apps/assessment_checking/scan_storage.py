"""Private immutable PNG storage. The repair path uses the same page and digest."""
import hashlib
import io
import os
import struct
import tempfile
import zlib
from pathlib import Path

from django.conf import settings
from PIL import Image

MAX_BYTES = 12 * 1024 * 1024
WIDTH, HEIGHT = 2550, 3300


class InvalidScan(ValueError):
    pass


def validate_png(data):
    # Check signature and the original on-wire depth/type before any decoder conversion.
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 0, 0, 0, 0)
    if (len(data) < 45 or len(data) > MAX_BYTES
            or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" or data[16:29] != header
            or data[-12:] != b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        raise InvalidScan("Use a 2550 × 3300 Letter Gray8 PNG.")

    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            x, y = image.info.get("dpi", (0, 0))
            if (image.mode != "L" or image.size != (WIDTH, HEIGHT)
                    or image.n_frames != 1 or "transparency" in image.info
                    or not all(abs(axis - 300) <= 0.5 for axis in (x, y))):
                raise InvalidScan("Use opaque grayscale PNG at 300 DPI on both axes.")
            image.verify()
        # Check the entire PNG container and compressed raster. Pillow may accept
        # extra bytes after IEND or unconsumed bytes after the raster zlib stream.
        decoded_size = (WIDTH + 1) * HEIGHT
        raster = zlib.decompressobj()
        decoded = bytearray()
        position, chunks, saw_data, ended_data, saw_resolution = 8, 0, False, False, False
        while position < len(data):
            count, kind = struct.unpack_from(">I4s", data, position)
            end = position + 12 + count
            chunks += 1
            if end > len(data) or chunks > 2048:
                raise InvalidScan("Malformed PNG chunks.")
            payload = data[position + 8:end - 4]
            if kind == b"pHYs":
                if saw_resolution or saw_data or count != 9:
                    raise InvalidScan("Malformed PNG resolution.")
                saw_resolution = True
            if kind == b"IHDR" and position != 8 or kind in {b"acTL", b"fcTL", b"fdAT", b"tRNS"}:
                raise InvalidScan("Unsupported PNG chunks.")
            if kind == b"IDAT":
                if ended_data:
                    raise InvalidScan("Discontinuous PNG raster.")
                saw_data = True
                decoded.extend(raster.decompress(payload, decoded_size + 1 - len(decoded)))
                if len(decoded) > decoded_size or raster.unused_data or raster.unconsumed_tail:
                    raise InvalidScan("Malformed PNG raster.")
            elif saw_data:
                ended_data = True
            if kind == b"IEND":
                if count or end != len(data):
                    raise InvalidScan("Trailing PNG data.")
                break
            position = end
        if (not saw_resolution or not raster.eof or len(decoded) != decoded_size
                or any(value > 4 for value in decoded[::WIDTH + 1])):
            raise InvalidScan("Invalid PNG raster or resolution.")
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            image.load()
    except (OSError, SyntaxError, struct.error, zlib.error) as exc:
        raise InvalidScan("Malformed PNG.") from exc


def private_root():
    configured = getattr(settings, "ASSESSMENT_SCAN_PRIVATE_ROOT", "")
    if not configured or not Path(configured).is_absolute():
        raise OSError("Configure a dedicated absolute ScanDesk storage root.")
    root = Path(configured).resolve(strict=True)
    for public in (settings.BASE_DIR, settings.MEDIA_ROOT, settings.STATIC_ROOT):
        if public:
            path = Path(public).resolve()
            if root.is_relative_to(path) or path.is_relative_to(root):
                raise OSError("ScanDesk storage must be outside the project and public roots.")
    if not root.is_dir() or (os.name != "nt" and root.stat().st_mode & 0o077):
        raise OSError("ScanDesk storage must be private.")
    return root


def _sync_directory(root):
    if os.name != "nt":
        directory = os.open(root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def persist(root, receipt, data):
    final = root / f"{receipt.id.hex}.png"
    if final.is_symlink():
        raise OSError("Unexpected private storage entry.")
    if final.exists():
        with final.open("rb") as stream:
            existing = stream.read(receipt.byte_count + 1)
        if len(existing) != receipt.byte_count or hashlib.sha256(existing).hexdigest() != receipt.sha256:
            raise OSError("Private scan evidence requires administrative review.")
    else:
        fd, name = tempfile.mkstemp(prefix=f".{receipt.id.hex}-", suffix=".pending", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, final)
        finally:
            Path(name).unlink(missing_ok=True)
    _sync_directory(root)
