import json
import logging
import re
from email.message import Message
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from io import BytesIO
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .models import Attachment, Incoming
from .workflow import desk_lock

WORD_LIMIT = 40 * 1024 * 1024
PROVIDER_PATHS = {
    "wx.mail.qq.com": "/ftn/download",
    "dashi.163.com": "/html/cloud-attachment-download/",
}
logger = logging.getLogger(__name__)


def provider_links(text):
    results = []
    for url in re.findall(r"https://[^\s<>\"']+", text):
        try:
            parts = urlsplit(url)
            if (parts.hostname in PROVIDER_PATHS and parts.path == PROVIDER_PATHS[parts.hostname]
                    and parts.port in (None, 443) and parts.username is None
                    and parts.password is None and parts.query):
                results.append(url)
        except ValueError:
            continue
    return list(dict.fromkeys(results))


class CloudLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value:
                    self.links.extend(provider_links(value))


def preserve_cloud_links(message, plain):
    links = provider_links(plain)
    if html := message.get_body(preferencelist=("html",)):
        parser = CloudLinks()
        parser.feed(html.get_content())
        links.extend(parser.links)
    missing = [url for url in dict.fromkeys(links) if url not in plain]
    if missing:
        return plain + "\n\n" + "\n".join("原云附件地址：" + url for url in missing)
    return plain


from xml.etree import ElementTree


def validate_attachment(attachment):
    try:
        with attachment.file.open("rb") as handle:
            suffix = verify_word(handle.read(WORD_LIMIT + 1))
        if not attachment.name.lower().endswith(suffix):
            raise ValidationError("文件格式与扩展名不符，请重新上传。")
    except (OSError, ValueError) as exc:
        raise ValidationError("Word 文件缺失或无法读取。") from exc


def verify_word(data):
    if not data or len(data) > WORD_LIMIT:
        raise ValidationError("Word 文件为空或超过 40 MB。")
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        # Legacy Word files use the OLE container and a WordDocument stream.
        if "WordDocument".encode("utf-16-le") in data:
            return ".doc"
    else:
        try:
            with ZipFile(BytesIO(data)) as archive:
                info = archive.getinfo("word/document.xml")
                if info.file_size > WORD_LIMIT:
                    raise ValidationError("Word 正文过大，请人工核对。")
                root = ElementTree.fromstring(archive.read(info))
                if root.tag.endswith("}document") and root.find("{*}body") is not None:
                    return ".docx"
        except (KeyError, OSError, RuntimeError, ValueError, BadZipFile, ElementTree.ParseError):
            pass
    raise ValidationError("下载内容不是可用的 Word 文档。")


def store_word(incoming, filename, data, *, reuse=False):
    from .mailbox import digest

    suffix = verify_word(data)
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = re.sub(r"\.(?:docx?)$", "", name, flags=re.I)[:210] or incoming.subject[:210]
    fingerprint = digest(data)
    existing = incoming.attachments.filter(digest=fingerprint).first()
    if existing and reuse:
        return existing
    if existing:
        raise ValidationError("该 Word 已在邮件中，请直接选择已有附件。")
    attachment = Attachment(incoming=incoming, name=name + suffix, size=len(data), digest=fingerprint)
    attachment.file.save(f"{incoming.pk}-{fingerprint[:16]}.bin", ContentFile(data), save=False)
    attachment.save()
    return attachment


def allowed_download(url, domains):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname and parts.port in (None, 443)
            and parts.username is None and parts.password is None
            and any(parts.hostname == domain or parts.hostname.endswith("." + domain) for domain in domains))


class ProviderRedirect(HTTPRedirectHandler):
    def __init__(self, domains):
        self.domains = domains

    def redirect_request(self, request, file, code, message, headers, target):
        if not allowed_download(target, self.domains):
            raise ValidationError("云附件链接转到了无法确认的下载地址。")
        return super().redirect_request(request, file, code, message, headers, target)


def find_file_payload(document):
    if isinstance(document, dict):
        url = next((document[key] for key in ("downloadurl", "download_url", "downloadUrl")
                    if isinstance(document.get(key), str)), None)
        if url:
            name = next((document[key] for key in ("filename", "file_name", "fileName", "name")
                         if isinstance(document.get(key), str)), "")
            return url, name
        for value in document.values():
            if found := find_file_payload(value):
                return found
    if isinstance(document, list):
        for value in document:
            if found := find_file_payload(value):
                return found
    return None


def netease_url(opener, landing, headers):
    key = parse_qs(urlsplit(landing).query).get("key", [""])[0]
    endpoint = "https://dashi.163.com/filehub-master/file/"
    with opener.open(Request(endpoint + "link/info/get?" + urlencode({"key": key}),
                             headers=headers), timeout=7) as response:
        info = json.loads(response.read(262144))
    link = (info.get("result") or {}).get("linkInfo") or {}
    if not link.get("dlEnabled") or link.get("dlPwdEnabled") or link.get("limitCode") != 200:
        raise ValidationError("网易云附件需要提取码、验证，或链接已不可用。")
    file = link.get("fileInfo") or {}
    payload = json.dumps({"fid": file.get("fileId"), "linkKey": key}).encode()
    with opener.open(Request(endpoint + "dl/prepare2", data=payload,
                             headers={**headers, "Content-Type": "application/json",
                                      "Origin": "https://dashi.163.com"}), timeout=7) as response:
        result = json.loads(response.read(262144))
    if result.get("code") != 200 or not (found := find_file_payload(result)):
        raise ValidationError("网易云附件需要在原链接完成访问验证。")
    return found[0], file.get("filename") or found[1]


def qq_url(opener, landing, headers):
    params = parse_qs(urlsplit(landing).query)
    payload = {"f": "json"}
    if params.get("key", [""])[0] and params.get("code", [""])[0]:
        payload.update(func=3, key=params["key"][0], code=params["code"][0])
        endpoint = "https://wx.mail.qq.com/ftn/download"
    else:
        payload["k"] = params.get("k", [""])[0]
        endpoint = "https://wx.mail.qq.com/s"
    with opener.open(Request(endpoint, data=urlencode(payload).encode(),
                             headers={**headers, "Content-Type": "application/x-www-form-urlencoded",
                                      "Origin": "https://wx.mail.qq.com"}), timeout=7) as response:
        try:
            found = find_file_payload(json.loads(response.read(262144)))
        except (ValueError, RecursionError):
            found = None
    if not found:
        raise ValidationError("QQ 超大附件需要在原链接完成访问验证，或链接已不可用。")
    return found


def fetch_word(landing):
    host = urlsplit(landing).hostname
    if host == "dashi.163.com":
        domains = ("163.com", "126.net", "127.net", "126.com")
        resolve = netease_url
    else:
        domains = ("qq.com", "weixin.qq.com")
        resolve = qq_url
    opener = build_opener(ProviderRedirect(domains), HTTPCookieProcessor(CookieJar()))
    headers = {"User-Agent": "Mozilla/5.0", "Referer": landing, "Accept": "application/json, */*"}
    url, name = resolve(opener, landing, headers)
    if url.startswith("//"):
        url = "https:" + url
    if not allowed_download(url, domains):
        raise ValidationError("无法确认云附件的下载地址。")
    with opener.open(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=12) as response:
        if not name and response.headers.get("Content-Disposition"):
            disposition = Message()
            disposition["Content-Disposition"] = response.headers["Content-Disposition"]
            name = disposition.get_filename() or ""
        data = response.read(WORD_LIMIT + 1)
    return name, data


def download_pending_cloud():
    items = Incoming.objects.filter(cloud_checked_at__isnull=True, body__contains="https://").exclude(
        state=Incoming.State.IGNORED,
    )
    for item in items.iterator():
        links = provider_links(item.body)
        if not links:
            continue
        errors = []
        downloads = []
        for link in links:
            try:
                downloads.append(fetch_word(link))
            except ValidationError as exc:
                errors.append(exc.messages[0])
            except (URLError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                label = "网易云附件" if urlsplit(link).hostname == "dashi.163.com" else "QQ 超大附件"
                errors.append(f"{label}暂未取得 Word，请打开原链接下载。")
        with transaction.atomic():
            desk_lock()
            current = Incoming.objects.get(pk=item.pk)
            if current.state == Incoming.State.IGNORED:
                continue
            for name, data in downloads:
                try:
                    store_word(current, name or current.subject, data, reuse=True)
                    current.state = Incoming.State.PENDING
                except ValidationError as exc:
                    errors.append(exc.messages[0])
            current.cloud_checked_at = timezone.now()
            current.cloud_error = " ".join(dict.fromkeys(errors))[:200]
            current.save(update_fields=["state", "cloud_checked_at", "cloud_error"])
