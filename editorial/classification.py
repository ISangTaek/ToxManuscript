import re
import unicodedata
from collections import Counter
from pathlib import PurePath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from .cloud_attachments import validate_attachment
from .models import Author, Channel, Incoming, Manuscript, Slot, Version
from .word_titles import author_line
from .workflow import audit, desk_lock, file_manuscript, match_assignment, refresh_channel

REVISION_MARKER = re.compile(r"返修|修改稿|修订|重投|^\s*(?:回复：)?re\s*[:：]|(?<![a-z0-9])v\d+(?![a-z0-9])", re.I)
REMAINDER_DISMISSED = "剩余内容已标记为非稿件"


def normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def mentions(text, aliases):
    text = normalized(text)
    for alias in aliases:
        if not alias:
            continue
        if alias.isascii():
            if re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", text):
                return True
        elif alias in text:
            return True
    return False


def word_labels(attachment):
    if not attachment.name.lower().endswith(".docx"):
        return [], []
    try:
        with attachment.file.open("rb") as file, ZipFile(file) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > 4 * 1024 * 1024:
                return [], []
            document = ElementTree.fromstring(archive.read(info))
    except (OSError, ValueError, KeyError, RuntimeError, BadZipFile, ElementTree.ParseError):
        return [], []
    paragraphs = []
    bylines = []
    for paragraph in document.findall(".//{*}p"):
        if paragraph.find(".//{*}txbxContent") is not None:
            continue
        text = "".join(node.text or "" for node in paragraph.findall(".//{*}t")).strip()
        if not text:
            continue
        if len(paragraphs) < 8:
            paragraphs.append(text)
        name=author_line(text)
        if name:bylines.append(name)
    return paragraphs, list(dict.fromkeys(bylines))


def bare_title(title):
    return re.sub(r"^\s*[【\[][^】\]]+[】\]]\s*", "", title).strip() or title


class SubmissionMatcher:
    def __init__(self):
        self.authors_by_email = {}
        self.author_names = {}
        for author in Author.objects.prefetch_related("emails"):
            for email in author.emails.all():
                self.authors_by_email[email.address] = author
            self.author_names[author] = {normalized(name) for name in (
                author.name, author.pen, *author.pen_aliases.splitlines()
            ) if name.strip()}
        self.channel_names = {
            channel: {normalized(name) for name in (channel.name, *channel.aliases.splitlines()) if name.strip()}
            for channel in Channel.objects.all()
        }

    def channels_in(self, title):
        return {channel for channel, names in self.channel_names.items() if mentions(title, names)}

    def resolve_author(self, incoming, stem, bylines):
        signed = {author for author, names in self.author_names.items()
                  if any(normalized(name) in names for name in bylines)}
        if len(set(map(normalized,bylines)))>1 and (len(signed)!=1 or
                any(normalized(n) not in self.author_names[next(iter(signed))] for n in bylines)):
            return None, "Word 存在多位或未识别署名，请核对"
        if len(signed) == 1:
            return signed.pop(), ""
        if signed:
            return None, "Word 署名对应多位已登记作者"
        if bylines:
            return None, f"Word 署名未匹配作者档案（{bylines[0][:24]}）"
        sender = self.authors_by_email.get(incoming.sender.strip().lower())
        for title in (stem,) if sender else (stem, incoming.subject):
            named = {author for author, names in self.author_names.items() if mentions(title, names)}
            if len(named) == 1:
                return named.pop(), ""
            if named:
                return None, "标题对应多位作者，请核对"
        return sender, "" if sender else "发件邮箱未登记且标题未识别作者"

    def attachment_channel(self, stem, headings):
        file_channels = self.channels_in(stem)
        explicit_headings = {}
        for heading in headings:
            bracket = re.match(r"^[【\[]([^】\]]+)[】\]]", heading)
            label = bracket[1] if bracket else re.split(r"[丨｜|：:—-]", heading, maxsplit=1)[0]
            key = normalized(label)
            for channel, names in self.channel_names.items():
                if key in names:
                    title = bare_title(stem) if normalized(heading) == key else bare_title(heading)
                    explicit_headings.setdefault(channel, title)
        if len(explicit_headings) > 1:
            return None, "", "Word 标题命中多个栏目，请核对"
        if explicit_headings:
            channel, title = next(iter(explicit_headings.items()))
            if file_channels and channel not in file_channels:
                return None, "", "Word 标题与文件名栏目冲突"
            return channel, title, ""
        if len(file_channels) == 1:
            return file_channels.pop(), bare_title(stem), ""
        if file_channels:
            return None, "", "附件名称命中多个栏目，请核对"
        return None, "", ""

    def resolve_channel(self, incoming, stem, headings, word_count):
        channel, title, error = self.attachment_channel(stem, headings)
        if channel or error:
            return channel, title, error
        subject_channels = self.channels_in(incoming.subject)
        if len(subject_channels) == 1:
            title = bare_title(incoming.subject) if word_count == 1 else stem
            return subject_channels.pop(), title, ""
        if len(subject_channels) > 1:
            return None, "", "命中多个栏目，请核对"
        return None, "", "未识别栏目"

    def decisions(self, incoming):
        words = [attachment for attachment in incoming.attachments.all() if attachment.is_word]
        filed_ids = set(Version.objects.filter(attachment__incoming=incoming).values_list("attachment_id", flat=True))
        duplicate_digests = set(Version.objects.filter(
            attachment__digest__in={attachment.digest for attachment in words},
        ).values_list("attachment__digest", flat=True))
        siblings = Counter(attachment.digest for attachment in words)
        duplicate_mail = incoming.message_id and Incoming.objects.filter(
            message_id=incoming.message_id, pk__lt=incoming.pk,
        ).exists()
        decisions = []
        for attachment in words:
            if attachment.pk in filed_ids:
                continue
            stem = PurePath(attachment.name).stem
            try:
                validate_attachment(attachment)
            except ValidationError as exc:
                decisions.append((attachment, None, None, stem, exc.messages))
                continue
            headings, bylines = word_labels(attachment)
            author, author_error = self.resolve_author(incoming, stem, bylines)
            sender=self.authors_by_email.get(incoming.sender.strip().lower())
            if bylines and sender and author and author!=sender and len(words)==1:
                author_error="正文署名与发件邮箱不一致，请核对代投"
            channel, title, channel_error = self.resolve_channel(incoming, stem, headings, len(words))
            reasons = [reason for reason in (author_error, channel_error) if reason]
            if duplicate_mail:
                reasons.append("邮件标识相同，请核对是否重投")
            if attachment.digest in duplicate_digests or siblings[attachment.digest] > 1:
                reasons.append("Word 与既有稿件相同，请核对重投")
            if REVISION_MARKER.search(incoming.subject) or REVISION_MARKER.search(stem):
                reasons.append("可能是修订，请关联原稿")
            elif author and channel and Manuscript.objects.filter(
                author=author, channel=channel, state=Manuscript.State.REVISION,
            ).exists():
                reasons.append("同一作者有待大修稿件，请核对版本")
            decisions.append((attachment, author, channel, title, reasons))
        return words, decisions


def register_submission(incoming, system, matcher, *, review=False):
    words, decisions = matcher.decisions(incoming)
    reasons = []
    count = 0
    for attachment, author, channel, title, errors in decisions:
        if errors:
            reasons.extend(errors)
        else:
            file_manuscript(incoming, attachment, author, channel, title[:250], None, system, review=review)
            count += 1
    if not words:
        reasons.append("云附件待下载" if re.search("云附件|超大附件", incoming.body) else "缺少 Word 主稿")
    state = Incoming.State.PENDING if reasons else Incoming.State.FILED
    reason = "、".join(dict.fromkeys(reasons))[:200]
    if incoming.reason != reason or incoming.state != state:
        incoming.state = state
        incoming.reason = reason
        incoming.save(update_fields=["state", "reason"])
    return count


def register_pending(*, review=False):
    matcher = SubmissionMatcher()
    total = 0
    pending = Incoming.objects.filter(state=Incoming.State.PENDING)
    unfinished = Incoming.objects.filter(
        Q(attachments__name__iendswith=".docx") | Q(attachments__name__iendswith=".doc"),
        state=Incoming.State.FILED, attachments__version__isnull=True,
    ).exclude(reason=REMAINDER_DISMISSED)
    candidates = list((pending | unfinished).order_by("received", "pk").distinct().values_list("pk", flat=True))
    for pk in candidates:
        with transaction.atomic():
            system = desk_lock()
            incoming = (pending | unfinished).filter(pk=pk).first()
            if incoming:
                total += register_submission(incoming, system, matcher, review=review)
    return total


@transaction.atomic
def inventory_pending(*, actor=None):
    system = desk_lock()
    matcher = SubmissionMatcher()
    count = 0
    channels = set()
    works = Manuscript.objects.filter(state=Manuscript.State.REVIEW).select_related(
        "channel", "author"
    ).prefetch_related("versions__attachment__incoming")
    for work in works:
        current = work.current
        if current is None or not current.attachment.is_word:
            continue
        attachment = current.attachment
        try:
            validate_attachment(attachment)
        except ValidationError:
            continue
        headings, _ = word_labels(attachment)
        channel, _, error = matcher.attachment_channel(PurePath(attachment.name).stem, headings)
        if error:
            continue
        if channel is None:
            if matcher.channels_in(attachment.incoming.subject) != {work.channel}:
                continue
            channel = work.channel
            detail = "邮件标题栏目明确，Word 附件可下载"
        else:
            detail = f"Word 附件明确标注栏目「{channel.name}」，文件可下载"
        fields = ["state"]
        if channel != work.channel:
            previous = work.channel
            channels.add(previous)
            Slot.objects.filter(manuscript=work).update(manuscript=None, manual=False)
            original = work.versions.all().last()
            work.channel = channel
            work.assignment = (None if work.credit_locked or original.attachment.incoming.historical
                               else match_assignment(work.author, channel, work.first_received))
            fields.extend(["channel", "assignment"])
            detail += f"，栏目由「{previous.name}」调整为「{channel.name}」"
        work.state = Manuscript.State.PENDING
        work.save(update_fields=fields)
        audit(actor, "自动盘点通过", detail, work)
        channels.add(channel)
        count += 1
    for channel in channels:
        refresh_channel(channel, system)
    return count
