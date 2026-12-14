import hashlib
import imaplib
import logging
import os
import re
import ssl
import unicodedata
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from io import BytesIO
from zipfile import ZipFile

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .classification import SubmissionMatcher, inventory_pending, register_pending, register_submission
from .cloud_attachments import download_pending_cloud, preserve_cloud_links
from .models import Attachment, Incoming, MailIssue, System
from .workflow import desk_lock

MAIL_LIMIT = 40 * 1024 * 1024
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
IMAP_CLIENT_ID = '("name" "Weidu Editorial" "version" "1.0" "vendor" "Weidu Editorial")'
MAIL_SYNC_LOCK = 1639938443
SECURITY_NOTICES = frozenset({
    "新设备登录提醒", "异地登录提醒", "异常登录提醒", "登录已被拦截", "登录安全提醒",
    "账户安全提醒", "账号安全提醒",
})
logger = logging.getLogger(__name__)


def environment_token():
    return os.environ.get("WEIDU_163_TOKEN", "").strip()


def mail_cipher():
    key = salted_hmac("editorial.mail.authorization", "fernet-key", algorithm="sha256").digest()
    return Fernet(urlsafe_b64encode(key))


def encrypt_token(token):
    return mail_cipher().encrypt(token.encode("utf-8")).decode("ascii")


def mail_token(config):
    if not config.encrypted_mail_token:
        return environment_token()
    try:
        return mail_cipher().decrypt(config.encrypted_mail_token).decode("utf-8")
    except InvalidToken:
        raise ValueError("保存的授权码无法读取，请重新填写。") from None


class MailConnectionError(ValueError):
    pass


@contextmanager
def imap_inbox(config):
    if not config.email or not (token := mail_token(config)):
        raise MailConnectionError("请先保存邮箱地址和授权码。")
    try:
        connection = imaplib.IMAP4_SSL(config.imap_host, config.imap_port, timeout=12,
                                     ssl_context=ssl.create_default_context())
    except (OSError, imaplib.IMAP4.error):
        raise MailConnectionError("无法连接 IMAP 服务器，请检查地址、端口和网络。") from None
    with connection as imap:
        try:
            imap.login(config.email, token)
        except imaplib.IMAP4.error:
            raise MailConnectionError("163 拒绝登录，请核对邮箱、授权码及 IMAP 服务开关。") from None
        # NetEase requires the advertised IMAP ID extension before opening INBOX.
        if "ID" in imap.capabilities:
            try:
                id_status, _ = imap.xatom("ID", IMAP_CLIENT_ID)
            except imaplib.IMAP4.error:
                raise MailConnectionError("IMAP 服务器拒绝了客户端标识。") from None
            if id_status != "OK":
                raise MailConnectionError("IMAP 服务器拒绝了客户端标识。")
        status, reply = imap.select("INBOX", readonly=True)
        if status != "OK":
            if any(b"unsafe login" in line.lower() for line in (reply or []) if line):
                raise MailConnectionError("163 将本次连接判为不安全登录，请在网页邮箱核对安全提醒。")
            raise MailConnectionError("无法读取 IMAP 收件箱。")
        yield imap


def test_imap(config):
    with imap_inbox(config):
        pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def ignored_subject(subject):
    title = unicodedata.normalize("NFKC", subject).strip()
    title = re.sub(r"^\[(?:网易邮箱|163邮箱|账号安全|网易邮箱账号安全)\]\s*", "", title)
    return title in SECURITY_NOTICES


@transaction.atomic
def ingest(data, received, historical=False, *, review=False):
    message = BytesParser(policy=policy.default).parsebytes(data)
    message_id = str(message.get("Message-ID", "")).strip()[:500]
    key = digest(data)
    system = desk_lock()
    already = Incoming.objects.filter(key=key).first()
    if already:
        return already, False

    sender = parseaddr(str(message.get("From", "")))[1].lower()[:320]
    subject = (str(message.get("Subject", "")).strip() or "无主题")[:350]
    body = message.get_body(preferencelist=("plain",))
    plain = preserve_cloud_links(message, body.get_content() if body else "")
    item = Incoming.objects.create(key=key, message_id=message_id, sender=sender, subject=subject,
                                   body=plain[:30000], received=received, historical=historical)
    for part in message.walk():
        if part.is_multipart() or not (name := part.get_filename()):
            continue
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not name or name in {".", ".."}:
            continue
        name = name[:200] + name[-20:] if len(name) > 220 else name
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        fingerprint = digest(payload)
        attachment = Attachment(incoming=item, name=name, size=len(payload), digest=fingerprint)
        attachment.file.save(f"{item.pk}-{fingerprint[:16]}.bin", ContentFile(payload), save=False)
        attachment.save()
    register_submission(item, system, SubmissionMatcher(), review=review)
    return item, True


def docx(title, body):
    from xml.sax.saxutils import escape

    buffer = BytesIO()
    with ZipFile(buffer, "w") as compressed:
        compressed.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>""")
        compressed.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>""")
        paragraphs = "".join(f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>" for line in [title, *body.splitlines()])
        compressed.writestr("word/document.xml", f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{paragraphs}</w:body></w:document>')
    return buffer.getvalue()


def sample_mail(sender, subject, index, received, text=None, word=True, historical=False):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "preview@example.test"
    message["Subject"] = subject
    message["Message-ID"] = f"<{digest(index.encode('utf-8'))}@weidu.preview>"
    content = text or "编辑老师好，附件是本次投稿的 Word 文档。\n这是一份本机演示稿件。"
    message.set_content(content)
    if word:
        message.add_attachment(docx(subject, f"{content}\n样稿编号 {index}"), maintype="application",
                               subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
                               filename=f"{subject[:65]}.docx")
    return ingest(message.as_bytes(), received, historical)


def mailbox_configured(config):
    return bool(config.email and (config.encrypted_mail_token or environment_token())
                and config.history_start and config.live_start)


def poll_imap(config, *, manual=False):
    if settings.DEMO or (not config.enabled and not manual):
        return 0
    if not config.history_start or not config.live_start:
        raise ValueError("请配置回溯日期及计稿起点。")
    imported = 0
    current_settings = System.objects.filter(
        pk=1, email=config.email, imap_host=config.imap_host, imap_port=config.imap_port,
        history_start=config.history_start, live_start=config.live_start,
        enabled=config.enabled, encrypted_mail_token=config.encrypted_mail_token,
    )
    with imap_inbox(config) as imap:
        _, value = imap.response("UIDVALIDITY")
        if not value or not value[0]:
            raise ValueError("163 未返回有效的收件箱标识。")
        validity = value[0].decode("ascii")
        cursor = config.last_uid if validity == config.uid_validity else 0
        since = config.history_start
        date = f"{since.day:02d}-{IMAP_MONTHS[since.month - 1]}-{since.year}"
        status, data = imap.uid("SEARCH", None, "SINCE", date, "UID", f"{cursor + 1}:*")
        if status != "OK":
            raise ValueError("163 邮件检索失败。")
        matches = data[0].split() if data and data[0] else []
        mailbox = f"{config.email}@{config.imap_host}:{config.imap_port}"
        issues = MailIssue.objects.filter(mailbox=mailbox, validity=validity)
        retries = set(issues.filter(state="retry").values_list("uid", flat=True))
        fresh = {int(value) for value in matches if int(value) > cursor}
        for uid in sorted(fresh | retries):
            subject = f"邮件 {uid}"
            def advance():
                if uid in fresh:
                    current_settings.update(uid_validity=validity, last_uid=uid)

            @transaction.atomic
            def quarantine(reason):
                desk_lock()
                if current_settings.exists():
                    issues.update_or_create(mailbox=mailbox, validity=validity, uid=uid,
                        defaults=dict(reason=reason, subject=subject[:350], received=timezone.now(), state="open"))
                    advance()

            status, parts = imap.uid(
                "FETCH", str(uid), "(RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT)])"
            )
            if status != "OK" or not parts or not parts[0]:
                if uid in retries and uid not in fresh:
                    quarantine("未能重新取得邮件，请检查原邮件是否仍在收件箱。")
                    continue
                raise ValueError(f"无法读取邮件 {uid} 的大小及收件时间。")
            meta = b" ".join(part[0] if isinstance(part, tuple) else part for part in parts if part)
            headers = next((part[1] for part in parts if isinstance(part, tuple)), b"")
            subject = str(BytesParser(policy=policy.default).parsebytes(headers).get("Subject", ""))
            if ignored_subject(subject):
                with transaction.atomic():
                    desk_lock()
                    if not current_settings.exists():
                        return imported
                    advance()
                    issues.filter(uid=uid).update(state="resolved")
                continue
            size = re.search(rb"RFC822.SIZE (\d+)", meta)
            when = re.search(rb'INTERNALDATE "([^"]+)"', meta)
            if not size or not when:
                quarantine("收件信息不完整")
                continue
            if int(size[1]) > MAIL_LIMIT:
                quarantine("整封邮件超过 40 MB，请通知作者拆分后重发。")
                continue
            try:
                date_parts = when[1].decode("ascii").strip()
                month = date_parts.split("-")[1]
                date_parts = date_parts.replace(f"-{month}-", f"-{IMAP_MONTHS.index(month) + 1:02d}-")
                received = datetime.strptime(date_parts, "%d-%m-%Y %H:%M:%S %z")
            except (IndexError, ValueError):
                quarantine("无法解析收件时间")
                continue
            status, parts = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((value[1] for value in parts if isinstance(value, tuple)), None)
            if status != "OK" or raw is None:
                raise ValueError(f"邮件 {uid} 拉取失败。")
            with transaction.atomic():
                desk_lock()
                if not current_settings.exists():
                    return imported
                try:
                    _, created = ingest(raw, received, timezone.localtime(received).date() < config.live_start,
                                        review=True)
                except (ValueError, LookupError, TypeError, RecursionError):
                    quarantine("邮件内容解析异常，请核对原件。")
                    continue
                imported += created
                issues.filter(uid=uid).update(state="resolved")
                advance()
    download_pending_cloud()
    register_pending(review=True)
    auto_inventory = config.mail_auto_inventory if manual else True
    count = 0
    if auto_inventory:
        current_settings.update(mail_inventory_running=True)
        count = inventory_pending()
    current_settings.update(mail_inventory_count=count)
    current_settings.update(last_sync=timezone.now(), last_error="", mail_last_count=imported)
    return imported


def mail_due(config, now, force_due=False):
    last_attempt = config.mail_last_attempt or config.last_sync
    return bool(config.mail_requested_at or (config.enabled and (
        force_due or config.mail_started_at or not last_attempt
        or last_attempt + timedelta(minutes=config.mail_interval_minutes) <= now
    )))


@contextmanager
def mail_sync_lock():
    if connection.vendor != "postgresql":
        yield True
        return
    # A session lock spans IMAP I/O without holding a database transaction open.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [MAIL_SYNC_LOCK])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [MAIL_SYNC_LOCK])


def collect_mail_if_due(*, force_due=False):
    if settings.DEMO:
        return
    config = System.current()
    if not config.mail_started_at and not mail_due(config, timezone.now(), force_due):
        return
    with mail_sync_lock() as acquired:
        if not acquired:
            return
        with transaction.atomic():
            config = desk_lock()
            now = timezone.now()
            if not mail_due(config, now, force_due):
                if config.mail_started_at:
                    config.mail_started_at = None
                    config.mail_inventory_running = False
                    config.save(update_fields=["mail_started_at", "mail_inventory_running"])
                return
            config.mail_started_at = config.mail_last_attempt = now
            config.save(update_fields=["mail_started_at", "mail_last_attempt"])

        try:
            return poll_imap(config, manual=bool(config.mail_requested_at))
        except Exception as exc:
            logger.exception("IMAP import")
            error = str(exc) if isinstance(exc, ValueError) else "收件中断，请稍后重试或查看后台日志。"
            System.objects.filter(pk=config.pk).update(last_error=error[:500])
        finally:
            with transaction.atomic():
                current = desk_lock()
                current.mail_started_at = None
                current.mail_inventory_running = False
                if current.mail_requested_at and current.mail_requested_at <= now:
                    current.mail_requested_at = None
                current.save(update_fields=["mail_started_at", "mail_inventory_running", "mail_requested_at"])
