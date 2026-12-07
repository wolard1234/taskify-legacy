from contextlib import closing
from io import BytesIO

from PIL import Image, ImageOps

from database.db import get_connection
from services.file_validation import RASTER

MAX_PHOTO_BYTES = 5 * 1024 * 1024
FORMATS = tuple(dict.fromkeys(fmt for _, fmt in RASTER.values()))


def thumbnail(stream):
    data = stream.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise OverflowError("Photo is too large")
    try:
        with Image.open(BytesIO(data), formats=FORMATS) as image:
            if image.width * image.height > 16_000_000 or getattr(image, "is_animated", False):
                raise ValueError
            image.verify()
        with Image.open(BytesIO(data), formats=FORMATS) as image:
            cropped = ImageOps.fit(ImageOps.exif_transpose(image), (256, 256)).convert("RGBA")
        result = Image.new("RGB", cropped.size, "white")
        result.paste(cropped, mask=cropped.getchannel("A"))
        output = BytesIO()
        result.save(output, "JPEG", quality=87)
        return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Invalid photo") from None


def store_photo(user_id, source, content, remote_id=""):
    with closing(get_connection()) as conn, conn:
        if content is None:
            conn.execute("DELETE FROM profile_photos WHERE user_id=? AND source=?", (user_id, source))
        else:
            conn.execute("""INSERT INTO profile_photos (user_id, source, content, remote_id) VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, source) DO UPDATE SET content=excluded.content, remote_id=excluded.remote_id""",
                (user_id, source, content, remote_id))
