"""PNG/JPEG/GIF/BMP/WebP dimension parsing, WAV/MP4 duration, text metrics."""
import datetime
import os
import re
import struct
from pathlib import Path

from .manifest import _hash_full


def _parse_check_spec(check):
    s = (check or "").strip()
    if not s:
        raise ValueError("empty check")
    if s == "exists":
        return {"metric": "exists", "spec": None, "op": "==", "value": True}
    if s.startswith("contains:"):
        head, _, rest = s.partition(":")
        rest = rest.strip()
        m = re.match(r"^(.+?)(>=|<=|!=|==|>|<)(.+)$", rest)
        if m:
            return {"metric": "contains", "spec": m.group(1).strip(), "op": m.group(2), "value": m.group(3).strip()}
        return {"metric": "contains", "spec": rest, "op": ">=", "value": "1"}
    m = re.match(r"^([a-z_]+)\s*(>=|<=|!=|==|>|<|=)\s*(.+)$", s)
    if m:
        return {"metric": m.group(1), "spec": None, "op": m.group(2), "value": m.group(3).strip()}
    return {"metric": s, "spec": None, "op": "==", "value": "true"}


def _parse_metric_value(value):
    if value is None:
        return None
    v = value.strip() if isinstance(value, str) else value
    low = str(v).lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        if any(c in v for c in ".eE") or "-" in str(v):
            return float(v)
        return int(v)
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    return v


def _measure_value(metric, spec, path):
    if metric == "exists":
        return Path(path).exists(), None
    if metric == "size":
        return os.path.getsize(path), None
    if metric == "wordcount":
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return len(text.split()), None
    if metric == "charcount":
        return len(Path(path).read_text(encoding="utf-8", errors="replace")), None
    if metric == "linecount":
        return len(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()), None
    if metric == "contains":
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return len(re.findall(spec or "", text)), None
    if metric == "width":
        return _image_size(Path(path))[0], None
    if metric == "min_width":
        return _image_size(Path(path))[0], None
    if metric == "height":
        return _image_size(Path(path))[1], None
    if metric == "min_height":
        return _image_size(Path(path))[1], None
    if metric == "duration":
        return _duration(Path(path)), None
    if metric == "hash_equals":
        return _hash_full(path), None
    if metric == "newer_than":
        return os.stat(path).st_mtime, None
    raise ValueError("unsupported metric: %s" % metric)


def _duration(path):
    data = Path(path).read_bytes()
    if data[:4] == b"RIFF":
        return _wav_duration(data)
    if data[:4] == b"ftyp" or data[:4] == b"moov" or data[:4] == b"free":
        return _mp4_duration_from_data(data)
    raise ValueError("unsupported duration format at %s" % path)


def _wav_duration(data):
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    rate = None
    data_size = None
    pos = 12
    size = len(data)
    while pos + 8 <= size:
        cid, s = struct.unpack_from("<4sI", data, pos)
        chunk_start = pos + 8
        chunk_end = chunk_start + s
        if chunk_end > size:
            break
        if cid == b"fmt " and s >= 8:
            rate = struct.unpack_from("<I", data, chunk_start + 4)[0]
        elif cid == b"data":
            data_size = s
        pos = chunk_end
    if rate is None:
        raise ValueError("WAV missing fmt chunk")
    if data_size is None:
        raise ValueError("WAV missing data chunk")
    if rate <= 0:
        raise ValueError("WAV has zero byte rate")
    return data_size / rate


def _mp4_duration_from_data(data):
    moov_body = None
    for size, tag, body in _iter_boxes(data, 0, len(data)):
        if tag == b"moov":
            moov_body = body
            break
    if moov_body is None:
        raise ValueError("MP4/MOV missing moov box")
    for _size, tag, body in _iter_boxes(moov_body, 0, len(moov_body)):
        if tag == b"mvhd":
            return _mvhd_duration(body)
    raise ValueError("MP4/MOV missing mvhd box")


def _iter_boxes(data, start, end=None):
    pos = start
    limit = end if end is not None else len(data)
    while pos + 8 <= limit:
        size, tag = struct.unpack_from(">I4s", data, pos)
        tag = tag.rstrip(b"\x00")
        if size == 1:
            if pos + 16 > limit:
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            body_start = pos + 16
        elif size == 0:
            size = limit - pos
            body_start = pos + 8
        else:
            body_start = pos + 8
        body_end = pos + size
        if body_end > limit:
            break
        yield (size, tag, data[body_start:body_end])
        pos = body_end


def _mvhd_duration(body):
    if not body or len(body) < 8:
        raise ValueError("mvhd box empty")
    version = body[0]
    if version == 0:
        if len(body) < 20:
            raise ValueError("mvhd v0 too short")
        timescale = struct.unpack_from(">I", body, 12)[0]
        duration = struct.unpack_from(">I", body, 16)[0]
    elif version == 1:
        if len(body) < 28:
            raise ValueError("mvhd v1 too short")
        timescale = struct.unpack_from(">I", body, 24)[0]
        duration = struct.unpack_from(">I", body, 28)[0]
    else:
        raise ValueError("mvhd unsupported version %d" % version)
    if timescale <= 0:
        raise ValueError("mvhd zero timescale")
    return duration / timescale


def _image_size(path):
    data = Path(path).read_bytes()
    if len(data) < 12:
        raise ValueError("file too small")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24:
            raise ValueError("PNG truncated")
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if len(data) < 14:
            raise ValueError("GIF truncated")
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data[:2] == b"BM":
        if len(data) < 26:
            raise ValueError("BMP truncated")
        width = struct.unpack_from("<i", data, 18)[0]
        height = struct.unpack_from("<i", data, 22)[0]
        return abs(width), abs(height)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_size(data)
    if data[:2] == b"\xff\xd8":
        return _jpeg_size(data)
    raise ValueError("unrecognized image format at %s" % path)


def _webp_size(data):
    if len(data) < 20:
        raise ValueError("WebP truncated")
    tag = data[12:16]
    if tag == b"VP8X":
        if len(data) < 30:
            raise ValueError("VP8X truncated")
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    if tag == b"VP8L":
        if len(data) < 21:
            raise ValueError("VP8L truncated")
        v = int.from_bytes(data[17:21], "little")
        return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
    if tag == b"VP8 ":
        if len(data) < 22:
            raise ValueError("VP8 truncated")
        if data[16:19] != b"\x9d\x01\x2a":
            raise ValueError("VP8 signature not 0x9d 0x01 0x2a")
        width = int.from_bytes(data[18:20], "little") & 0x3FFF
        height = int.from_bytes(data[20:22], "little") & 0x3FFF
        return width, height
    raise ValueError("unsupported WebP variant: %r" % tag)


def _jpeg_size(data):
    pos = 2
    n = len(data)
    while pos + 1 < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        m = data[pos + 1]
        if m in (0x01, 0xD8, 0xD9, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7):
            pos += 2
            continue
        if pos + 2 > n:
            raise ValueError("marker truncated")
        length = struct.unpack_from(">H", data, pos + 2)[0]
        if length < 2:
            raise ValueError("bad length")
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if pos + 9 > n:
                raise ValueError("SOF marker truncated")
            height = struct.unpack_from(">H", data, pos + 5)[0]
            width = struct.unpack_from(">H", data, pos + 7)[0]
            return width, height
        pos = pos + 2 + length
    raise ValueError("no SOF marker found")


__all__ = [
    "_parse_check_spec", "_parse_metric_value", "_measure_value",
    "_duration", "_wav_duration", "_mp4_duration_from_data", "_iter_boxes",
    "_mvhd_duration", "_image_size", "_webp_size", "_jpeg_size",
]
