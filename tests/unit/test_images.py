from pytest import mark, param

from src.core.images import is_animated, pixel_size

_PNG_START = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_WEBP_START = b"RIFF\x00\x00\x00\x00WEBP"
_SIZE = (640, 480)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# chunks are length, type, body and checksum; the checksum is not read
_IHDR = (13).to_bytes(4) + b"IHDR" + bytes(17)
_ACTL = (8).to_bytes(4) + b"acTL" + bytes(12)
_IDAT = (4).to_bytes(4) + b"IDAT" + bytes(8)


@mark.parametrize(
    ("extension", "data"),
    [
        param("png", _PNG_START + (640).to_bytes(4) + (480).to_bytes(4), id="png"),
        param(
            "webp",
            _WEBP_START
            + b"VP8X\x0a\x00\x00\x00"
            + bytes(4)
            + (639).to_bytes(3, "little")
            + (479).to_bytes(3, "little"),
            id="webp_extended",
        ),
        param(
            "webp",
            _WEBP_START
            + b"VP8 \x0a\x00\x00\x00"
            + bytes(3)
            + b"\x9d\x01\x2a"
            # the two high bits of each side are a scaling hint, not part of the size
            + (640 | 0x4000).to_bytes(2, "little")
            + (480 | 0x8000).to_bytes(2, "little"),
            id="webp_lossy",
        ),
        param(
            "webp",
            _WEBP_START
            + b"VP8L\x0a\x00\x00\x00\x2f"
            + (639 | 479 << 14).to_bytes(4, "little")
            + bytes(5),
            id="webp_lossless",
        ),
    ],
)
def test__pixel_size__reads_the_header(extension: str, data: bytes) -> None:
    assert pixel_size(data, extension) == _SIZE


@mark.parametrize(
    ("extension", "data"),
    [
        param("png", _PNG_START + (640).to_bytes(4), id="png_truncated"),
        param("png", _PNG_START + bytes(8), id="png_zero_sides"),
        param("png", b"\x89PNG\r\n\x1a\n" + b"0" * 30, id="png_without_ihdr"),
        param("webp", _WEBP_START + b"VP8X" + bytes(10), id="webp_truncated"),
        param("webp", _WEBP_START + b"VP8 " + bytes(20), id="webp_lossy_without_start_code"),
        param("webp", _WEBP_START + b"VP8L" + bytes(20), id="webp_lossless_without_signature"),
        param("webp", _WEBP_START + b"JUNK" + bytes(20), id="webp_unknown_chunk"),
        param("jpg", b"\xff\xd8\xff" + bytes(30), id="unsupported_type"),
    ],
)
def test__pixel_size__is_none_for_an_unreadable_header(extension: str, data: bytes) -> None:
    assert pixel_size(data, extension) is None


@mark.parametrize(
    "data",
    [
        # byte 20 has the animation bit set in both, but it is not a VP8X flags byte here
        param(
            _WEBP_START + b"VP8L\x0a\x00\x00\x00\x2f" + bytes(9),
            id="lossless",
        ),
        param(
            _WEBP_START + b"VP8 \x0a\x00\x00\x00\x02\x00\x00\x9d\x01\x2a" + bytes(4),
            id="lossy",
        ),
    ],
)
def test__is_animated__is_false_for_a_simple_webp(data: bytes) -> None:
    assert is_animated(data, "webp") is False


@mark.parametrize(
    ("chunks", "expected"),
    [
        param(_IHDR + _ACTL + _IDAT, True, id="before_idat"),
        param(_IHDR + _IDAT + _ACTL, False, id="after_idat"),
    ],
)
def test__is_animated__counts_actl_only_before_the_image_data(
    chunks: bytes, expected: bool
) -> None:
    assert is_animated(_PNG_SIGNATURE + chunks, "png") is expected


@mark.parametrize(
    ("extension", "data"),
    [
        param("png", b"", id="png_empty"),
        param("png", _PNG_SIGNATURE, id="png_signature_only"),
        param("png", _PNG_SIGNATURE + _IHDR + _ACTL[:7], id="png_cut_inside_chunk_type"),
        param("png", _PNG_SIGNATURE + _IHDR[:12], id="png_cut_inside_chunk_body"),
        param(
            "png",
            _PNG_SIGNATURE + b"\xff\xff\xff\xffIHDR" + _ACTL,
            id="png_length_past_the_end",
        ),
        param("webp", b"", id="webp_empty"),
        param("webp", _WEBP_START, id="webp_without_chunk"),
        param("webp", _WEBP_START + b"VP8X\x0a\x00\x00\x00", id="webp_cut_before_flags"),
    ],
)
def test__is_animated__is_false_for_truncated_data(extension: str, data: bytes) -> None:
    assert is_animated(data, extension) is False
