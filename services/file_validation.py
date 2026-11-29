import codecs
import re
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from PIL import Image


RASTER = {"png": ("image/png", "PNG"), "jpg": ("image/jpeg", "JPEG"), "jpeg": ("image/jpeg", "JPEG"),
          "webp": ("image/webp", "WEBP")}
OFFICE = {"docx": ("word/document.xml", "wordprocessingml.document"), "xlsx": ("xl/workbook.xml", "spreadsheetml.sheet"),
          "pptx": ("ppt/presentation.xml", "presentationml.presentation")}
MIME = {**{ext: data[0] for ext, data in RASTER.items()}, "pdf": "application/pdf", "txt": "text/plain", "csv": "text/csv",
        **{ext: "application/vnd.openxmlformats-officedocument." + kind for ext, (_, kind) in OFFICE.items()}}


def validate_file(path, filename, declared):
    extension = Path(filename).suffix.lower().lstrip(".")
    mime = MIME.get(extension)
    allowed = {"application/octet-stream", mime}
    if extension == "csv":
        allowed.update(("application/vnd.ms-excel", "text/plain"))
    if mime is None or declared not in allowed:
        raise ValueError("File type not allowed")
    try:
        if extension in RASTER:
            with Image.open(path, formats=[RASTER[extension][1]]) as image:
                if image.width * image.height > 16_000_000 or getattr(image, "is_animated", False):
                    raise ValueError
                image.verify()
            with Image.open(path, formats=[RASTER[extension][1]]) as image:
                image.load()
        elif extension == "pdf":
            with path.open("rb") as data:
                signature = data.read(12)
                data.seek(max(0, path.stat().st_size - 2048))
                if not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n]", signature) or not data.read().rstrip().endswith(b"%%EOF"):
                    raise ValueError
        elif extension in OFFICE:
            validate_office(path, extension)
        else:
            with path.open("rb") as raw:
                with codecs.getreader("utf-8-sig")(raw, errors="strict") as data:
                    if re.search(r"<\s*(?:!doctype\s+html\b|html\b|script\b|svg\b)", data.read(4096), re.I):
                        raise ValueError
                    data.seek(0)
                    for chunk in iter(lambda: data.read(65536), ""):
                        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", chunk):
                            raise ValueError
    except (BadZipFile, UnicodeError, ElementTree.ParseError, OSError, RuntimeError, ValueError, SyntaxError, KeyError, Image.DecompressionBombError):
        raise ValueError("File content does not match an allowed format") from None
    return mime


def validate_office(path, extension):
    main, kind = OFFICE[extension]
    ns = "{http://schemas.openxmlformats.org/package/2006/content-types}"
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    with ZipFile(path) as package:
        entries = package.infolist()
        names = {entry.filename.casefold() for entry in entries}
        if len(entries) > 2000 or len(entries) != len(names) or sum(entry.file_size for entry in entries) > 100 * 1024**2:
            raise ValueError
        for entry in entries:
            name = entry.filename.casefold()
            if (entry.flag_bits & 1 or entry.create_system == 3 and (entry.external_attr >> 28) == 0xA
                    or name.startswith("/") or "\\" in name or ".." in PurePosixPath(name).parts
                    or any(token in name for token in ("vbaproject", "/activex/", "/embeddings/"))
                    or entry.file_size > max(1024**2, entry.compress_size * 250)):
                raise ValueError
        roots = []
        for name in ("[Content_Types].xml", "_rels/.rels"):
            with package.open(name) as item:
                xml = item.read(512 * 1024 + 1).decode("utf-8-sig")
            if len(xml) > 512 * 1024 or "<!" in xml:
                raise ValueError
            roots.append(ElementTree.fromstring(xml))
        manifest, relations = roots
        if (manifest.tag != ns + "Types" or relations.tag != rel_ns + "Relationships"
                or any(any(token in entry.get("ContentType", "").casefold() for token in ("macroenabled", "vba", "activex")) for entry in manifest)
                or not any(entry.tag == ns + "Override" and entry.get("PartName") == f"/{main}"
                           and entry.get("ContentType") == f"application/vnd.openxmlformats-officedocument.{kind}.main+xml" for entry in manifest)
                or not any(entry.tag == rel_ns + "Relationship" and entry.get("Type", "").endswith("/officeDocument")
                           and entry.get("Target", "").lstrip("/") == main and entry.get("TargetMode", "Internal") == "Internal" for entry in relations)
                or main not in package.namelist() or package.testzip() is not None):
            raise ValueError
