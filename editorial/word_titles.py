"""Version-specific title extraction. Word files are only ever read."""

import re
import shutil
import subprocess
import unicodedata
from collections import Counter, defaultdict
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, F, OuterRef, Q, Subquery, When

from .models import Author, AuthorEmail, Channel, Version
from .word_preview import read_part

SIGN = re.compile(r"^(?:作者署名|作者|撰稿人?|供稿|文案|署名)\s*[:：]\s*(.+)$")
LABEL = re.compile(
    r"^(?:编辑|校对|审校|日期|投稿时间|投稿日期|栏目|排版|审核|责任编辑|指导老师|投稿人)\s*[:：]"
)
DATE = re.compile(
    r"^(?:20\d\d[./年-]\d{1,2}[./月-]\d{1,2}日?|20\d{6}|第[一二三四五六七八九十\d]+次投稿|投稿编号[:：]?\s*\d+)$"
)


def norm(s):
    return unicodedata.normalize("NFKC", s).strip().casefold()


def author_line(text):
    if len(text) > 180:
        return ""
    match = SIGN.match(text)
    if not match:
        return ""
    name = re.split(r"\s*[|丨｜]?\s*(?:编辑|校对|审核|排版)\s*[:：]", match[1], maxsplit=1)[0].strip()
    if len(name) > 40 or SIGN.search(name):
        return ""
    return (
        "" if norm(name) in {"x", "xx", "xxx", "xxxx", "待填", "待补", "姓名", "笔名"} else name[:100]
    )


class Directory:
    def __init__(self):
        self.channels = {
            norm(n)
            for c in Channel.objects.all()
            for n in [c.name, *c.aliases.splitlines()]
            if n.strip()
        }
        self.names = defaultdict(set)
        for a in Author.objects.all():
            for n in [a.name, a.pen, *a.pen_aliases.splitlines()]:
                if n.strip():
                    self.names[norm(n)].add(a.pk)
        self.senders = {
            address.lower(): pk
            for address, pk in AuthorEmail.objects.values_list("address", "author_id")
        }

    def check(self, byline, work, sender):
        if not byline:
            return ""
        matches = self.names.get(norm(byline), set())
        if not matches:
            return "署名待核实"
        if matches != {work.author_id}:
            return "署名与系统作者不一致或重名"
        if self.senders.get(sender.lower(), work.author_id) != work.author_id:
            return "署名与发件邮箱不同，请核对代投"
        return ""


def paragraphs(att):
    with att.file.open("rb") as fh:
        if att.name.lower().endswith(".doc") and fh.read(2) != b"PK":
            exe = shutil.which("antiword")
            if not exe:
                raise ValueError("legacy reader unavailable")
            fh.seek(0)
            data = fh.read(20 * 1024 * 1024 + 1)
            if len(data) > 20 * 1024 * 1024:
                raise ValueError
            result = subprocess.run(
                [exe, "-m", "UTF-8.txt", "-w", "0", "-"],
                input=data,
                capture_output=True,
                timeout=6,
                check=True,
            )
            for n, text in enumerate(result.stdout.decode("utf8", "replace").splitlines(), 1):
                yield n, text.strip(), 0
            return
        fh.seek(0)
        with ZipFile(fh) as archive:
            xml = read_part(archive, "word/document.xml")
    if b"<!DOCTYPE" in xml:
        raise ValueError
    doc = ET.fromstring(xml)

    def attr(node):
        return (
            next((v for k, v in node.attrib.items() if k.endswith("}val") or k == "val"), "")
            if node is not None
            else ""
        )

    def content(node):
        tag = node.tag.split("}")[-1]
        if tag in ("del", "moveFrom", "drawing", "pict", "object", "instrText", "txbxContent"):
            return ""
        if tag == "t":
            return node.text or ""
        if tag in ("br", "cr"):
            return "\n"
        return "".join(content(child) for child in node)

    # Text boxes are separate paragraphs. Never flatten their parent into a single byline.
    for n, p in enumerate(doc.findall("./{*}body//{*}p"), 1):
        style = attr(p.find("./{*}pPr/{*}pStyle")).lower()
        score = 4 if style in {"title", "标题", "标题1", "heading1", "heading 1"} else 0
        score += int(attr(p.find("./{*}pPr/{*}jc")) == "center")
        score += int(p.find(".//{*}rPr/{*}b") is not None)
        size = attr(p.find(".//{*}rPr/{*}sz"))
        score += int(size.isdigit() and len(size) < 5 and int(size) >= 32)
        for line in content(p).splitlines():
            yield n, line.strip(), score


def extract(v, directory):
    att = v.attachment
    rows = []
    names = []
    try:
        for no, line, style in paragraphs(att):
            line = " ".join(line.replace("\x00", "").split())
            if not re.search(r"[^\W_]", line):
                continue
            signed = author_line(line)
            if signed and signed not in names:
                names.append(signed)
            if len(rows) < 12 and (not rows or rows[-1][1] != line):
                rows.append((no, line, style))
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        ET.ParseError,
        subprocess.SubprocessError,
        EOFError,
        OverflowError,
        RecursionError,
    ):
        return dict(
            title_state="failed",
            title_note="无法读取 Word，请检查原件或手动填写",
            body_title="",
            byline="",
        )
    byline = "、".join(names)[:200]
    warning = directory.check(byline, v.manuscript, att.incoming.sender)
    choices = []
    for i, (no, line, style) in enumerate(rows[:7]):
        if (
            SIGN.match(line)
            or LABEL.match(line)
            or DATE.fullmatch(line)
            or norm(line.strip("【】[] ")) in directory.channels
        ):
            continue
        line = re.sub(r"^(?:题目|标题|文章标题)\s*[:：]\s*", "", line).strip()
        if not line:
            continue
        following = rows[i + 1] if i + 1 < len(rows) else None
        if following and SIGN.match(following[1]):
            style += 3
        choices.append((i, no, line, style))
        if following and SIGN.match(following[1]):
            break
    if not choices:
        return dict(
            title_state="failed", title_note="未检出有效标题，请手动填写", body_title="", byline=byline
        )
    # A short series label can precede the actual roundup headline.
    if len(choices) > 1 and re.fullmatch(r"(?:顶刊视角\s*)?[三四五六七八九十\d]文连读", choices[0][2]):
        choices.pop(0)
    i, no, title, style = choices[0]
    origin = f"第 {no} 段"
    if len(choices) > 1:
        j, n2, other, style2 = choices[1]
        if (
            j == i + 1
            and (
                title.endswith(("：", ":", "——", "｜", "丨"))
                or (
                    style >= 2
                    and style2 >= 2
                    and len(title) < 24
                    and not title.endswith(("。", "！", "？"))
                )
            )
            and len(title + other) < 120
        ):
            title += other
            origin = f"第 {no}–{n2} 段"
        elif style == 0 and style2 >= 4 and len(title) < 12:
            title, origin = other, f"第 {n2} 段"
    if len(title) > 120 or len(title) < 6 or title.count("。") >= 2 or "\ufffd" in title:
        warning = warning or "疑似正文或标题不完整"
    return dict(
        body_title=title[:400],
        byline=byline,
        title_state="review" if warning else "auto",
        title_note=origin + (" · " + warning if warning else ""),
    )


def populate(v, directory):
    if v.title_state == "manual":
        return
    try:
        fields = extract(v, directory)
    except Exception:
        # Parsing arbitrary mail attachments must never abort registration.
        fields = dict(title_state="failed", title_note="解析失败，请手动填写", body_title="", byline="")
    for k, val in fields.items():
        setattr(v, k, val)
    v.title_revision += 1
    v.save(update_fields=[*fields, "title_revision"])


@transaction.atomic
def backfill(actor, *, dry=False):
    from .workflow import audit, desk_lock

    system = desk_lock()
    result = Counter()
    directory = Directory()
    for v in (
        Version.objects.filter(title_state__in=["new", "failed"])
        .select_related("attachment__incoming", "manuscript")
        .order_by("pk")
    ):
        populate(v, directory)
        result[v.title_state] += 1
    if dry:
        transaction.set_rollback(True)
    else:
        if result:
            system.calendar_version += 1
            system.save(update_fields=["calendar_version"])
        audit(actor, "批量提取正文标题", str(dict(result)))
    return result


def search(query):
    return (
        Q(title__icontains=query)
        | Q(versions__body_title__icontains=query)
        | Q(versions__attachment__name__icontains=query)
        | Q(versions__byline__icontains=query)
        | Q(publications__title__icontains=query, publications__stats_archived=False)
        | Q(author__name__icontains=query)
        | Q(author__pen__icontains=query)
        | Q(author__pen_aliases__icontains=query)
    )


def needs_review(items):
    current = (
        Version.objects.filter(manuscript=OuterRef("pk")).order_by("-number").values("title_state")[:1]
    )
    return items.annotate(
        title_status=Case(
            When(
                state="published",
                published_version_id__isnull=False,
                then=F("published_version__title_state"),
            ),
            default=Subquery(current),
        )
    ).filter(title_status__in=["new", "review", "failed"])


@transaction.atomic
def edit(pk, actor, form):
    from .workflow import audit, desk_lock

    system = desk_lock()
    v = (
        Version.objects.select_for_update()
        .select_related("manuscript", "attachment__incoming")
        .get(pk=pk)
    )
    if str(v.title_revision) != form.get("revision"):
        raise ValidationError("此版本标题已更新，请刷新后核对。")
    before = v.body_title
    action = form.get("action")
    if action == "extract":
        if v.title_state == "manual":
            raise ValidationError("人工确认的标题受保护，可直接修改。")
        populate(v, Directory())
    elif action in ("edit", "confirm"):
        title = (v.body_title if action == "confirm" else form.get("title", "")).strip()
        if not title or len(title) > 400 or "\x00" in title:
            raise ValidationError("请填写 1 至 400 字的有效标题。")
        v.body_title = title
        v.title_state = "manual"
        v.title_revision += 1
        v.title_note = "人工修正" if title != before else "人工确认"
        v.save(update_fields=["body_title", "title_state", "title_note", "title_revision"])
    else:
        raise ValidationError("未知操作")
    system.calendar_version += 1
    system.save(update_fields=["calendar_version"])
    audit(
        actor,
        "维护正文标题",
        f"第 {v.number} 版 · {v.get_title_state_display()} · {before} → {v.body_title}",
        v.manuscript,
    )
    return v
