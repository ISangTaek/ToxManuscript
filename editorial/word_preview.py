"""Render the body of a DOCX without running Office or resolving external links."""

from pathlib import PurePosixPath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from django.urls import reverse
from django.utils.html import format_html, format_html_join

PACKAGE_ERRORS = (OSError, ValueError, KeyError, RuntimeError, BadZipFile, ElementTree.ParseError)
IMAGE_TYPES = {
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


def read_part(archive, name, limit=8 * 1024 * 1024):
    entry = archive.getinfo(name)
    if entry.file_size > limit:
        raise ValueError("DOCX part exceeds preview size limit")
    return archive.read(entry)


def image_targets(archive):
    try:
        root = ElementTree.fromstring(read_part(archive, "word/_rels/document.xml.rels"))
    except KeyError:
        return {}
    images = {}
    for relation in root:
        if (relation.get("TargetMode") == "External"
                or not relation.get("Type", "").endswith("/image")):
            continue
        path = PurePosixPath(relation.get("Target", ""))
        path = PurePosixPath(str(path).lstrip("/")) if path.is_absolute() else PurePosixPath("word") / path
        if path.parts[:2] == ("word", "media") and ".." not in path.parts:
            images[relation.get("Id")] = path
    return images


def preview_image(attachment, relation):
    with attachment.file.open("rb") as source, ZipFile(source) as archive:
        path = image_targets(archive)[relation]
        content_type, signatures = IMAGE_TYPES[path.suffix.lower()]
        data = read_part(archive, str(path), limit=40 * 1024 * 1024)
        if not data.startswith(signatures):
            raise ValueError("File does not match its raster image format")
        return data, content_type


def join_html(parts):
    return format_html_join("", "{}", ((part,) for part in parts))


def render_node(node, work_id, images):
    tag = node.tag.rsplit("}", 1)[-1]
    if tag == "t":
        return node.text or ""
    if tag == "tab":
        return "\t"
    if tag in {"br", "cr"}:
        return "\n"
    if tag in {"del", "moveFrom"} or tag.endswith("Pr"):
        return ""
    if tag in {"blip", "imagedata"}:
        relation = next((value for key, value in node.attrib.items()
                         if key.rsplit("}", 1)[-1] in {"embed", "id"}), "")
        path = images.get(relation)
        if path and path.suffix.lower() in IMAGE_TYPES:
            url = reverse("manuscript_image", args=[work_id, relation])
            return format_html('<img src="{}" loading="lazy" alt="稿件插图">', url)
        return "［插图请查看 Word 原件］"
    if tag == "AlternateContent":
        # Choice and Fallback represent the same object in different formats.
        choice = node.find("{*}Choice")
        return render_node(choice, work_id, images) if choice is not None else join_html(
            render_node(child, work_id, images) for child in node.find("{*}Fallback") or ())
    content = join_html(render_node(child, work_id, images) for child in node)
    if tag == "p":
        return format_html("<p>{}</p>", content or "\u00a0")
    if tag == "tbl":
        return format_html('<div class="table-wrap"><table><tbody>{}</tbody></table></div>', content)
    if tag == "tr":
        return format_html("<tr>{}</tr>", content)
    if tag == "tc":
        span = node.find("./{*}tcPr/{*}gridSpan")
        columns = next(iter(span.attrib.values()), "1") if span is not None else "1"
        return format_html('<td colspan="{}">{}</td>', content, columns)
    return content


def preview_body(attachment, work_id):
    if not attachment.name.lower().endswith(".docx"):
        return ""
    try:
        with attachment.file.open("rb") as source, ZipFile(source) as archive:
            document = ElementTree.fromstring(read_part(archive, "word/document.xml"))
            images = image_targets(archive)
        body = document.find("{*}body")
        return render_node(body, work_id, images) if body is not None else ""
    except (*PACKAGE_ERRORS, RecursionError):
        return ""
