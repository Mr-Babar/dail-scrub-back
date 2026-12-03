"""
Safe image handling for the logo and favicon.

Every upload is OPENED, CHECKED and RE-DRAWN as a new PNG by Pillow. What we store is never the
uploaded bytes, so hidden content (scripts, metadata, "polyglot" files) is thrown away.

  * only PNG / JPEG / WebP (no SVG: an SVG can carry JavaScript)
  * max 1 MB upload, max 25 megapixels (blocks "decompression bomb" images)
  * logo: fit inside 512 x 512        favicon: 64 x 64 square
"""
import io

from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

MAX_UPLOAD_BYTES = 1024 * 1024
MAX_PIXELS = 25_000_000
MIN_SIDE = 16
ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}
LOGO_BOX = (512, 512)
FAVICON_SIZE = 64


def load(upload, field: str) -> Image.Image:
    if upload.size > MAX_UPLOAD_BYTES:
        raise ValidationError({field: ["The image must be 1 MB or smaller."]})
    try:
        image = Image.open(upload)
        if image.format not in ALLOWED_FORMATS:
            raise ValidationError({field: ["Use a PNG, JPG or WebP image."]})
        width, height = image.size
        if width * height > MAX_PIXELS:
            raise ValidationError({field: ["The image is too large (too many pixels)."]})
        if min(width, height) < MIN_SIDE:
            raise ValidationError({field: [f"The image must be at least {MIN_SIDE} x {MIN_SIDE} pixels."]})
        image.load()  # really decode it: a broken file fails here, not later
    except ValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise ValidationError({field: ["This file is not a valid image."]}) from None
    image = ImageOps.exif_transpose(image)  # respect phone-photo rotation, then drop EXIF
    return image.convert("RGBA")


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def logo_png(image: Image.Image) -> bytes:
    image = image.copy()
    image.thumbnail(LOGO_BOX, Image.Resampling.LANCZOS)
    return _png(image)


def favicon_png(image: Image.Image) -> bytes:
    """Square icon: the picture is centred on a transparent square, then scaled to 64 x 64."""
    side = max(image.size)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
    return _png(square.resize((FAVICON_SIZE, FAVICON_SIZE), Image.Resampling.LANCZOS))
