"""How long a recording says it is, read from its own container header.

No decoder: each reader looks only at the few header fields that state a
duration (or the counts it follows from), and answers None when the bytes are
not that format, the fields are missing or they contradict each other. A
caller must treat the answer as a claim, not a measurement -- a forged header
can state anything -- so `oc8.modelrouter.speech` uses it for the reservation
only and never lets it lower a charge below the conservative size estimate.

Readers by media type (parameters already stripped):

- WAV: PCM or float `fmt ` (tags 1, 3, or 0xFFFE with a PCM/float
  SubFormat) whose block align is `channels * bits / 8` and byte rate
  `sample_rate * block_align`; the `data` chunk's size / byte rate.
- MP4 / M4A: the `moov/mvhd` box's duration / timescale.
- FLAC: STREAMINFO total samples / sample rate.
- MP3 (Layer III): a Xing/Info or VBRI frame count; else the first frame's
  constant bitrate, counted at no less than 32 kbit/s.
- Ogg: Opus only -- the last page's granule position (minus pre-skip) / 48 kHz.
- WebM: the Segment Info's Duration x TimecodeScale.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Callable
from typing import Final

Data = bytes | memoryview

#: How far into a file the readers look for a header, and how much of the
#: end an Ogg reader searches for the last page.
_HEAD: Final = 64 * 1024
_TAIL: Final = 64 * 1024
#: Top-level MP4 boxes / EBML elements walked before giving up.
_MAX_STEPS: Final = 64
#: The lowest bitrate a constant-bitrate MP3 is counted at.
_MP3_MIN_BITS_PER_SECOND: Final = 32_000


class _Malformed(ValueError):
    pass


def _u16le(data: Data, at: int) -> int:
    return int(struct.unpack_from("<H", data, at)[0])


def _u32le(data: Data, at: int) -> int:
    return int(struct.unpack_from("<I", data, at)[0])


def _u32be(data: Data, at: int) -> int:
    return int(struct.unpack_from(">I", data, at)[0])


def _u64be(data: Data, at: int) -> int:
    return int(struct.unpack_from(">Q", data, at)[0])


# ------------------------------------------------------------------ WAV

_WAVE_FORMAT_EXTENSIBLE: Final = 0xFFFE
_WAV_TAGS: Final = frozenset({1, 3, _WAVE_FORMAT_EXTENSIBLE})
#: The KSDATAFORMAT_SUBTYPE GUIDs (as stored) an extensible WAV may carry:
#: PCM and IEEE float. Anything else is a compressed codec in a WAV wrapper.
#: Data1's high half, Data2 and Data3 (little-endian), then Data4.
_GUID_TAIL: Final = b"\x00\x00" + b"\x00\x00" + b"\x10\x00" + b"\x80\x00\x00\xaa\x00\x38\x9b\x71"
_WAV_SUBFORMATS: Final = frozenset({b"\x01\x00" + _GUID_TAIL, b"\x03\x00" + _GUID_TAIL})


def _wav(data: Data) -> float | None:
    found = _wav_parts(data)
    if found is None:
        return None
    byte_rate, data_size = found
    return data_size / byte_rate


def _wav_parts(data: Data) -> tuple[int, int] | None:
    """(validated byte rate, audio bytes) of a PCM/float WAV, or None."""
    if bytes(data[:4]) != b"RIFF" or bytes(data[8:12]) != b"WAVE":
        return None
    at, steps = 12, 0
    byte_rate: int | None = None
    while at + 8 <= len(data) and steps < _MAX_STEPS:
        steps += 1
        chunk, size = bytes(data[at : at + 4]), _u32le(data, at + 4)
        body = at + 8
        if chunk == b"fmt ":
            if size < 16 or body + 16 > len(data):
                return None
            tag = _u16le(data, body)
            channels = _u16le(data, body + 2)
            sample_rate = _u32le(data, body + 4)
            rate = _u32le(data, body + 8)
            block_align = _u16le(data, body + 12)
            bits = _u16le(data, body + 14)
            if tag not in _WAV_TAGS or rate == 0 or rate != sample_rate * block_align:
                return None
            if bits % 8 or block_align != channels * bits // 8:
                return None
            if tag == _WAVE_FORMAT_EXTENSIBLE and (
                size < 40
                or body + 40 > len(data)
                or bytes(data[body + 24 : body + 40]) not in _WAV_SUBFORMATS
            ):
                return None
            byte_rate = rate
        elif chunk == b"data":
            if byte_rate is None:
                return None
            # A streamed WAV states 0 or 0xFFFFFFFF; never more than is there.
            available = len(data) - body
            stated = size if 0 < size < 0xFFFFFFFF else available
            return byte_rate, min(stated, available)
        at = body + size + (size & 1)
    return None


# ------------------------------------------------------------------ MP4


def _boxes(data: Data, start: int, end: int) -> list[tuple[bytes, int, int]]:
    """(type, body start, box end) of the boxes between `start` and `end`."""
    out: list[tuple[bytes, int, int]] = []
    at = start
    while at + 8 <= end and len(out) < _MAX_STEPS:
        size, kind = _u32be(data, at), bytes(data[at + 4 : at + 8])
        header = 8
        if size == 1:
            if at + 16 > end:
                break
            size, header = _u64be(data, at + 8), 16
        elif size == 0:
            size = end - at
        if size < header:
            raise _Malformed("box smaller than its header")
        out.append((kind, at + header, min(at + size, end)))
        at += size
    return out


def _mp4(data: Data) -> float | None:
    if bytes(data[4:8]) != b"ftyp":
        return None
    for kind, body, end in _boxes(data, 0, len(data)):
        if kind != b"moov":
            continue
        for inner, ibody, _iend in _boxes(data, body, end):
            if inner != b"mvhd":
                continue
            version = data[ibody]
            if version == 1:
                timescale = _u32be(data, ibody + 20)
                duration = _u64be(data, ibody + 24)
            else:
                timescale = _u32be(data, ibody + 12)
                duration = _u32be(data, ibody + 16)
            if timescale == 0 or duration in (0, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
                return None
            return duration / timescale
    return None


# ------------------------------------------------------------------ FLAC


def _flac(data: Data) -> float | None:
    # "fLaC", then STREAMINFO (type 0) as the first metadata block.
    if bytes(data[:4]) != b"fLaC" or len(data) < 26 or data[4] & 0x7F != 0:
        return None
    packed = int.from_bytes(bytes(data[18:26]), "big")
    sample_rate = packed >> 44
    total = packed & ((1 << 36) - 1)
    if sample_rate == 0 or total == 0:
        return None
    return total / sample_rate


# ------------------------------------------------------------------ MP3

_MP3_BITRATES: Final = {
    3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_RATES: Final = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3(data: Data) -> float | None:
    head = bytes(data[:_HEAD])
    at = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
        at = 10 + size + (10 if head[5] & 0x10 else 0)
        if at + 4 > len(head):
            return None
    b = head[at : at + 4]
    if len(b) < 4 or b[0] != 0xFF or b[1] & 0xE0 != 0xE0:
        return None
    version, layer = (b[1] >> 3) & 3, (b[1] >> 1) & 3
    bitrate_index, rate_index = b[2] >> 4, (b[2] >> 2) & 3
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    mpeg1 = version == 3
    sample_rate = _MP3_RATES[version][rate_index]
    samples_per_frame = 1152 if mpeg1 else 576
    mono = (b[3] >> 6) == 3
    side = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    xing = at + 4 + side
    if head[xing : xing + 4] in (b"Xing", b"Info") and xing + 12 <= len(head):
        flags = _u32be(head, xing + 4)
        if flags & 1:
            frames = _u32be(head, xing + 8)
            return frames * samples_per_frame / sample_rate if frames else None
    vbri = at + 4 + 32
    if head[vbri : vbri + 4] == b"VBRI" and vbri + 18 <= len(head):
        frames = _u32be(head, vbri + 14)
        return frames * samples_per_frame / sample_rate if frames else None
    table = _MP3_BITRATES[3 if mpeg1 else 2]
    bits = max(table[bitrate_index] * 1000, _MP3_MIN_BITS_PER_SECOND)
    return (len(data) - at) * 8 / bits


# ------------------------------------------------------------------ Ogg


def _ogg(data: Data) -> float | None:
    head = bytes(data[:_HEAD])
    if head[:4] != b"OggS" or len(head) < 27:
        return None
    payload = 27 + head[26]
    if head[payload : payload + 8] != b"OpusHead" or payload + 12 > len(head):
        return None
    pre_skip = _u16le(head, payload + 10)
    tail_start = max(0, len(data) - _TAIL)
    tail = bytes(data[tail_start:])
    last = tail.rfind(b"OggS")
    if last < 0 or last + 14 > len(tail) or tail[last + 4] != 0:
        return None
    granule = int(struct.unpack_from("<q", tail, last + 6)[0])
    if granule <= pre_skip:
        return None
    return (granule - pre_skip) / 48_000


# ------------------------------------------------------------------ WebM

_EBML: Final = 0x1A45DFA3
_SEGMENT: Final = 0x18538067
_INFO: Final = 0x1549A966
_CLUSTER: Final = 0x1F43B675
_TIMECODE_SCALE: Final = 0x2AD7B1
_DURATION: Final = 0x4489


def _vint(head: bytes, at: int, *, keep_marker: bool) -> tuple[int, int, bool]:
    """(value, length, unknown-size) of the EBML variable-length integer at `at`."""
    first = head[at]
    length = 1
    while length <= 8 and not first & (0x80 >> (length - 1)):
        length += 1
    if length > 8 or at + length > len(head):
        raise _Malformed("bad EBML integer")
    raw = int.from_bytes(head[at : at + length], "big")
    value = raw if keep_marker else raw & ((1 << (7 * length)) - 1)
    unknown = not keep_marker and value == (1 << (7 * length)) - 1
    return value, length, unknown


def _element(head: bytes, at: int) -> tuple[int, int, int, bool]:
    """(id, body start, body size, unknown size) of the element at `at`."""
    ident, id_len, _ = _vint(head, at, keep_marker=True)
    size, size_len, unknown = _vint(head, at + id_len, keep_marker=False)
    return ident, at + id_len + size_len, size, unknown


def _webm(data: Data) -> float | None:
    head = bytes(data[:_HEAD])
    ident, body, size, _ = _element(head, 0)
    if ident != _EBML:
        return None
    ident, at, size, unknown = _element(head, body + size)
    if ident != _SEGMENT:
        return None
    end = len(head) if unknown else min(len(head), at + size)
    for _ in range(_MAX_STEPS):
        if at >= end:
            return None
        ident, body, size, unknown = _element(head, at)
        if ident == _CLUSTER or unknown:
            return None
        if ident == _INFO:
            return _webm_info(head, body, min(end, body + size))
        at = body + size
    return None


def _webm_info(head: bytes, at: int, end: int) -> float | None:
    scale, duration = 1_000_000, None
    for _ in range(_MAX_STEPS):
        if at >= end:
            break
        ident, body, size, _ = _element(head, at)
        if body + size > len(head):
            break
        value = head[body : body + size]
        if ident == _TIMECODE_SCALE and 0 < size <= 8:
            scale = int.from_bytes(value, "big")
        elif ident == _DURATION and size in (4, 8):
            duration = struct.unpack(">f" if size == 4 else ">d", value)[0]
        at = body + size
    if duration is None or scale == 0:
        return None
    return float(duration) * scale / 1e9


# ------------------------------------------------------------------ entry

_READERS: Final[dict[str, Callable[[Data], float | None]]] = {
    "audio/wav": _wav,
    "audio/x-wav": _wav,
    "audio/wave": _wav,
    "audio/mp4": _mp4,
    "audio/x-m4a": _mp4,
    "audio/m4a": _mp4,
    "audio/flac": _flac,
    "audio/x-flac": _flac,
    "audio/mpeg": _mp3,
    "audio/mp3": _mp3,
    "audio/ogg": _ogg,
    "audio/webm": _webm,
}


#: The most bytes per second a real recording of each format holds: Opus
#: 256 kbit/s, MP3/AAC 320 kbit/s, FLAC 1.6 Mbit/s, WAV 768 000 B/s (48 kHz
#: 32-bit 4 channels; fixed, never the file's own byte rate). A stated
#: duration is never believed below `size / this` (`plausible_floor_seconds`).
_MAX_BYTES_PER_SECOND: Final = {
    "audio/ogg": 32_000,
    "audio/webm": 32_000,
    "audio/mpeg": 40_000,
    "audio/mp3": 40_000,
    "audio/mp4": 40_000,
    "audio/x-m4a": 40_000,
    "audio/m4a": 40_000,
    "audio/flac": 200_000,
    "audio/x-flac": 200_000,
    "audio/wav": 768_000,
    "audio/x-wav": 768_000,
    "audio/wave": 768_000,
}


def plausible_floor_seconds(kind: str, size: int, data: Data) -> float | None:
    """The shortest `size` bytes of `kind` can really play: the size at the
    format's highest plausible bitrate. None for a format without a ceiling.
    `data` is unused: the ceiling is the format's, never the file's claim."""
    del data
    rate = _MAX_BYTES_PER_SECOND.get(kind)
    return size / rate if rate else None


def stated_seconds(kind: str, data: Data) -> float | None:
    """The duration the recording's header states, or None when `data` is not
    `kind`, states none, or states one that does not hold together."""
    reader = _READERS.get(kind)
    if reader is None or not data:
        return None
    try:
        seconds = reader(data)
    except (struct.error, IndexError, ValueError, OverflowError):
        return None
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return None
    return float(seconds)
