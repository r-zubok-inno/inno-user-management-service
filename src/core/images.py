"""Header checks of the raster types this service accepts."""


def matches_magic(head: bytes, extension: str) -> bool:
    match extension:
        case "jpg":
            return head.startswith(b"\xff\xd8\xff")
        case "png":
            return head.startswith(b"\x89PNG\r\n\x1a\n")
        case "webp":
            return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        case _:
            return False


def pixel_size(data: bytes, extension: str) -> tuple[int, int] | None:
    """Width and height declared by a PNG or WebP header; None if they cannot be read."""
    match extension:
        case "png":
            size = _png_size(data)
        case "webp":
            size = _webp_size(data)
        case _:
            return None
    return size if size is not None and min(size) > 0 else None


def is_animated(data: bytes, extension: str) -> bool:
    """Whether a PNG or WebP declares animation; a PNG with one frame declared counts too."""
    match extension:
        case "png":
            return _has_animation_control(data)
        case "webp":  # only the extended header can switch animation on
            return data[12:16] == b"VP8X" and len(data) > 20 and bool(data[20] & 0x02)
        case _:
            return False


def _has_animation_control(data: bytes) -> bool:
    """An APNG announces itself with an `acTL` chunk ahead of the first image data."""
    offset = 8  # past the signature; a chunk is length, type, body and checksum
    while offset + 8 <= len(data):
        match data[offset + 4 : offset + 8]:
            case b"acTL":
                return True
            case b"IDAT":
                return False
        offset += 12 + int.from_bytes(data[offset : offset + 4])
    return False


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[12:16] != b"IHDR":  # IHDR has to be the first chunk
        return None
    return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])


def _webp_size(data: bytes) -> tuple[int, int] | None:
    """The first chunk is the extended (VP8X), lossy (VP8) or lossless (VP8L) header."""
    if len(data) < 30:
        return None
    match data[12:16]:
        case b"VP8X":  # 24-bit canvas sides, each stored minus one
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
        case b"VP8 " if data[23:26] == b"\x9d\x01\x2a":  # 14 bits per side, 2 bits of scaling
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
        case b"VP8L" if data[20] == 0x2F:  # two packed 14-bit sides, each stored minus one
            packed = int.from_bytes(data[21:25], "little")
            width = (packed & 0x3FFF) + 1
            height = (packed >> 14 & 0x3FFF) + 1
        case _:
            return None
    return width, height
