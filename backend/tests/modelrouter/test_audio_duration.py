"""A recording's stated duration from its container header (no decoder).

Each reader believes a header only when it holds together, and answers None
otherwise; the builders here make the smallest valid header of each format.
"""

from __future__ import annotations

import struct

import pytest

from oc8.modelrouter.audio_duration import stated_seconds

# ----------------------------------------------------------------- builders

_GUID_TAIL = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
PCM_GUID = b"\x01\x00" + _GUID_TAIL
FLOAT_GUID = b"\x03\x00" + _GUID_TAIL
#: KSDATAFORMAT_SUBTYPE_MPEG: a compressed codec in a WAV wrapper.
MPEG_GUID = b"\x50\x00" + _GUID_TAIL


def wav(
    seconds: float,
    *,
    sample_rate: int = 16_000,
    channels: int = 1,
    bits: int = 16,
    tag: int = 1,
    byte_rate: int | None = None,
    block_align: int | None = None,
    subformat: bytes = PCM_GUID,
    pad_to: int | None = None,
) -> bytes:
    align = block_align if block_align is not None else channels * bits // 8
    rate = byte_rate if byte_rate is not None else sample_rate * align
    data_size = int(seconds * sample_rate * align)
    fmt = struct.pack("<HHIIHH", tag, channels, sample_rate, rate, align, bits)
    if tag == 0xFFFE:
        fmt += struct.pack("<HHI", 22, bits, 0) + subformat
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", data_size) + b"\0" * data_size
    out = b"RIFF" + struct.pack("<I", len(body)) + body
    return out + b"\0" * max(0, (pad_to or 0) - len(out))


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def mp4(seconds: float, *, timescale: int = 1_000, pad: int = 0, version: int = 0) -> bytes:
    ftyp = _box(b"ftyp", b"M4A " + b"\0\0\0\0" + b"isomM4A ")
    if version == 1:
        mvhd = bytes([1, 0, 0, 0]) + struct.pack(">QQIQ", 0, 0, timescale, int(seconds * timescale))
    else:
        mvhd = bytes(4) + struct.pack(">IIII", 0, 0, timescale, int(seconds * timescale))
    mvhd += b"\0" * 80
    # The media first, the index last: a phone's usual layout.
    return ftyp + _box(b"mdat", b"\0" * pad) + _box(b"moov", _box(b"mvhd", mvhd))


def flac(seconds: float, *, sample_rate: int = 16_000, pad: int = 0) -> bytes:
    total = int(seconds * sample_rate)
    packed = (sample_rate << 44) | (0 << 41) | (15 << 36) | total
    info = struct.pack(">HH", 4096, 4096) + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    return b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info + b"\0" * pad


#: MPEG-1 Layer III, 128 kbit/s, 44.1 kHz, stereo.
MP3_FRAME = b"\xff\xfb\x90\x00"


def mp3_cbr(seconds: float, *, kbits: int = 128, id3: bool = True) -> bytes:
    index = {32: 1, 64: 5, 128: 9}[kbits]
    frame = bytes([0xFF, 0xFB, (index << 4), 0x00])
    tag = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + b"\0" * 10 if id3 else b""
    return tag + frame + b"\0" * (int(seconds * kbits * 1000 / 8) - 4)


def mp3_xing(frames: int, *, pad: int = 0) -> bytes:
    side = b"\0" * 32
    xing = b"Xing" + struct.pack(">II", 1, frames)
    return MP3_FRAME + side + xing + b"\0" * (pad + 100)


def _ogg_page(granule: int, payload: bytes, *, seq: int) -> bytes:
    header = b"OggS" + bytes([0, 0]) + struct.pack("<qIII", granule, 1, seq, 0)
    return header + bytes([1, len(payload)]) + payload


def ogg_opus(seconds: float, *, pre_skip: int = 312, pad: int = 0) -> bytes:
    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", pre_skip, 48_000, 0, 0)
    first = _ogg_page(0, head, seq=0)
    last = _ogg_page(int(seconds * 48_000) + pre_skip, b"\0" * 10, seq=2)
    return first + b"\0" * pad + last


def _ebml(ident: bytes, payload: bytes) -> bytes:
    size = len(payload) | (1 << 56)
    return ident + size.to_bytes(8, "big") + payload


def webm(seconds: float | None, *, pad: int = 0) -> bytes:
    header = _ebml(b"\x1a\x45\xdf\xa3", _ebml(b"\x42\x82", b"webm"))
    info = _ebml(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big"))
    if seconds is not None:
        info += _ebml(b"\x44\x89", struct.pack(">d", seconds * 1000))
    cluster = _ebml(b"\x1f\x43\xb6\x75", b"\0" * pad)
    return header + _ebml(b"\x18\x53\x80\x67", _ebml(b"\x15\x49\xa9\x66", info) + cluster)


# ----------------------------------------------------------------- readers


def test_wav_states_its_data_size_over_its_byte_rate() -> None:
    assert stated_seconds("audio/wav", wav(30)) == pytest.approx(30.0)
    assert stated_seconds("audio/x-wav", wav(2, sample_rate=48_000, channels=2)) == (
        pytest.approx(2.0)
    )
    # Float and extensible PCM are believed too.
    assert stated_seconds("audio/wav", wav(3, tag=3, bits=32)) == pytest.approx(3.0)
    assert stated_seconds("audio/wav", wav(3, tag=0xFFFE)) == pytest.approx(3.0)
    assert stated_seconds("audio/wav", wav(3, tag=0xFFFE, bits=32, subformat=FLOAT_GUID)) == (
        pytest.approx(3.0)
    )


def test_a_wav_whose_header_does_not_hold_together_states_nothing() -> None:
    # An MP3-in-WAV tag with a forged byte rate: not PCM, not believed.
    assert stated_seconds("audio/wav", wav(30, tag=0x55, byte_rate=1_000_000)) is None
    # PCM, but the byte rate is not sample rate x block align.
    assert stated_seconds("audio/wav", wav(30, byte_rate=10**9)) is None
    assert stated_seconds("audio/wav", wav(30, byte_rate=100)) is None
    # Extensible, but the SubFormat is not PCM or float.
    assert stated_seconds("audio/wav", wav(30, tag=0xFFFE, subformat=MPEG_GUID)) is None
    # A block align that is not channels x bits / 8, the byte rate made to match it.
    assert stated_seconds("audio/wav", wav(30, block_align=64)) is None
    assert stated_seconds("audio/wav", b"RIFF") is None
    assert stated_seconds("audio/wav", b"") is None


def test_mp4_states_its_mvhd_duration() -> None:
    assert stated_seconds("audio/mp4", mp4(180, pad=1000)) == pytest.approx(180.0)
    assert stated_seconds("audio/x-m4a", mp4(12.5, timescale=44_100)) == pytest.approx(12.5)
    assert stated_seconds("audio/m4a", mp4(61, version=1)) == pytest.approx(61.0)
    assert stated_seconds("audio/mp4", b"\0\0\0\x20ftypM4A " + b"\0" * 100) is None


def test_flac_states_its_streaminfo_samples() -> None:
    assert stated_seconds("audio/flac", flac(42)) == pytest.approx(42.0)
    assert stated_seconds("audio/x-flac", flac(1.5, sample_rate=44_100)) == pytest.approx(1.5)
    assert stated_seconds("audio/flac", b"fLaC" + b"\0" * 40) is None


def test_mp3_states_a_frame_count_or_its_constant_bitrate() -> None:
    # Xing: 1000 frames x 1152 samples / 44.1 kHz.
    assert stated_seconds("audio/mpeg", mp3_xing(1000)) == pytest.approx(1000 * 1152 / 44_100)
    assert stated_seconds("audio/mpeg", mp3_cbr(20)) == pytest.approx(20.0, rel=0.01)
    assert stated_seconds("audio/mp3", mp3_cbr(20, id3=False)) == pytest.approx(20.0, rel=0.01)


def test_a_low_mp3_bitrate_counts_at_32_kbit() -> None:
    """A frame header claiming 8 kbit/s cannot stretch the bytes into hours."""
    low = bytes([0xFF, 0xF3, 0x10, 0x00]) + b"\0" * 39_996  # MPEG-2, 8 kbit/s
    assert stated_seconds("audio/mpeg", low) == pytest.approx(40_000 * 8 / 32_000)


def test_ogg_opus_states_its_last_granule() -> None:
    assert stated_seconds("audio/ogg", ogg_opus(95, pad=5000)) == pytest.approx(95.0)
    # Not Opus (or no OpusHead): nothing stated.
    assert stated_seconds("audio/ogg", b"OggS" + b"\0" * 200) is None


def test_webm_states_its_segment_info_duration() -> None:
    assert stated_seconds("audio/webm", webm(33.5)) == pytest.approx(33.5)
    # A browser's MediaRecorder writes no Duration.
    assert stated_seconds("audio/webm", webm(None, pad=200)) is None


def test_a_declared_type_the_bytes_are_not_states_nothing() -> None:
    assert stated_seconds("audio/mpeg", wav(30)) is None
    assert stated_seconds("audio/mp4", flac(30)) is None
    assert stated_seconds("audio/flac", mp4(30)) is None
    assert stated_seconds("audio/x-unknown", wav(30)) is None
