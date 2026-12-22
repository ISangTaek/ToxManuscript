from datetime import datetime, timedelta
from functools import wraps
from pathlib import PurePath
from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.views import LoginView, LogoutView
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, F, Q, Value, When
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.debug import sensitive_post_parameters

from . import forms, reporting, scheduling, stats_import
from .publishing import can_claim_download, date_value, transition
from .classification import word_labels, REMAINDER_DISMISSED, SubmissionMatcher, inventory_pending
from .word_preview import PACKAGE_ERRORS, preview_body, preview_image
from .cloud_attachments import provider_links, store_word, WORD_LIMIT
from .mailbox import encrypt_token, environment_token, mail_token, mailbox_configured, sample_mail, test_imap
from .models import (
    Account, Announcement, AnnouncementDelivery, Assignment, Attachment, Audit, Author, AuthorEmail, AuthorGroup,
    Campaign, Channel, DAY_NAMES, Incoming, MailIssue, Manuscript, Reminder, Slot, System, Version,
    ArticleStat, Publication,
)
from .workflow import (
    AVAILABLE, advance_campaign, assignments, audit, desk_lock,
    file_manuscript, refresh_channel, stock_rows, target_limit,
)


class DeskLoginView(LoginView):
    template_name = "login.html"

    def form_valid(self, form):
        response = super().form_valid(form)
        audit(self.request.user, "账号登录")
        return response


class DeskLogoutView(LogoutView):
    def post(self, request, *args, **kwargs):
        actor = request.user if request.user.is_authenticated else None
        response = super().post(request, *args, **kwargs)
        if actor:
            audit(actor, "退出登录")
        return response


def access(level=None):
    def decorate(view):
        @login_required
        @wraps(view)
        def checked(request, *args, **kwargs):
            if ((level == "chief" and not request.user.can_manage)
                    or (level == "admin" and not request.user.is_admin)):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return checked
    return decorate


def screen(request, template, title, active, **values):
    return render(request, template, {
        "heading": title, "active": active, "today": timezone.localdate(),
        "demo": settings.DEMO,
        "server_time": timezone.now(),
        "cooling_count": Manuscript.objects.filter(state=Manuscript.State.COOLING).count(),
        "pending_mail_count": Incoming.objects.filter(state=Incoming.State.PENDING).count(),
        "pending_review_count": Manuscript.objects.filter(state=Manuscript.State.REVIEW).count(),
        **values,
    })


@sensitive_post_parameters("old_password", "new_password1", "new_password2")
@access()
def my_account(request):
    if request.method == "POST":
        with transaction.atomic():
            desk_lock()
            account = get_object_or_404(Account, pk=request.user.pk, is_active=True, deleted_at__isnull=True)
            form = PasswordChangeForm(account, request.POST)
            changed = form.is_valid()
            if changed:
                form.save()
                audit(account, "修改本人密码", account.username)
        if changed:
            update_session_auth_hash(request, account)
            messages.success(request, "密码已修改。下次登录请使用新密码。")
            return redirect("my_account")
    else:
        form = PasswordChangeForm(request.user)
    return screen(request, "my_account.html", "我的账户", "my_account", form=form)


def works():
    return Manuscript.objects.select_related("author", "channel", "editor", "slot")


def slot_items():
    return Slot.objects.select_related("channel", "manuscript__author", "manuscript__editor",
                                      "manuscript__channel")


def disk_capacity():
    path = settings.DATA_DIR / "backups" / ".capacity"
    try:
        with path.open(encoding="ascii") as stream:
            from os import fstat
            updated = datetime.fromtimestamp(fstat(stream.fileno()).st_mtime, tz=timezone.get_current_timezone())
            if timezone.now() - updated > timedelta(minutes=3):
                return {}
            return {mount: dict(used=int(used), free=int(free), updated=updated)
                    for mount, used, free in (line.split() for line in stream)}
    except (OSError, ValueError, OverflowError):
        return {}


def backup_status():
    inventory = settings.DATA_DIR / "backups" / ".inventory"
    capacity = disk_capacity()
    disks = []
    try:
        for line in inventory.read_text(encoding="utf8").splitlines():
            if line.startswith("/"):
                disk = dict(path=line, files=[], size=0, unavailable=False,
                            space=capacity.get("/" + line.split("/")[1]))
                disks.append(disk)
            elif not disks:
                return None
            elif line == "unavailable":
                disk["unavailable"] = True
            else:
                stamp, size, name = line.split(" ", 2)
                disk["files"].append(dict(name=name, size=int(size),
                    time=datetime.fromtimestamp(float(stamp), tz=timezone.get_current_timezone())))
                disk["size"] += int(size)
        return dict(disks=disks, total=sum(d["size"] for d in disks),
                    updated=datetime.fromtimestamp(inventory.stat().st_mtime, tz=timezone.get_current_timezone()))
    except (OSError, ValueError, OverflowError):
        return None


@access()
def home(request):
    today = timezone.localdate()
    config = System.current()
    slots = daily_slots(request.user, today)
    tasks = assignments().filter(round__campaign__active=True, round__start__lte=today, round__end__gte=today)
    pulse = config.last_worker
    values = dict(unread=announcement_deliveries(request.user).filter(read_at__isnull=True),
        slots=slots, todo=sum(not s.manuscript or s.manuscript.state in AVAILABLE[:2] for s in slots),
        mine=Manuscript.objects.filter(editor=request.user, state__in=AVAILABLE).count(),
        online=tasks.exists(), missing=tasks.filter(submitted__lt=F("quota")).count() if request.user.can_manage else 0,
        issues=MailIssue.objects.filter(state__in=["open","retry"]).count() +
               Incoming.objects.exclude(cloud_error="").exclude(state="ignored").count(),
        gaps=slot_items().filter(day__gte=today,day__lt=today+timedelta(days=7),manuscript__isnull=True, temporary=False, vacancy=""),
        delayed=bool(pulse and timezone.now()-pulse > timedelta(minutes=10)),
        stale=bool(config.enabled and config.last_sync and timezone.now()-config.last_sync >
                   timedelta(minutes=config.mail_interval_minutes+5)))
    if request.user.is_admin:
        values.update(
            config=config,
            accounts=Account.objects.filter(is_active=True).count(),
            history=Audit.objects.select_related("actor", "manuscript")[:7],
            backups=backup_status(),
        )
    return screen(request, "system.html", "系统管理", "home", **values)


def announcement_deliveries(user):
    return AnnouncementDelivery.objects.filter(
        recipient=user, announcement__withdrawn_at__isnull=True,
    ).select_related("announcement__author").order_by("-announcement__published_at", "-announcement_id")


@access()
def announcements(request):
    received = Paginator(announcement_deliveries(request.user), 15).get_page(request.GET.get("received"))
    sent = Announcement.objects.filter(author=request.user).annotate(
        recipient_count=Count("deliveries"), read_count=Count("deliveries",filter=Q(deliveries__read_at__isnull=False)),
    ).prefetch_related("deliveries__recipient").order_by("-published_at", "-pk")
    return screen(request, "announcements.html", "公告系统", "announcements",
                  received=received, sent=Paginator(sent, 15).get_page(request.GET.get("sent")))


@access("chief")
@require_http_methods(["GET", "POST"])
def announcement_publish(request):
    form = forms.AnnouncementForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            notice = form.save(commit=False)
            notice.author = request.user
            notice.save()
            recipients = list(form.cleaned_data["recipients"])
            AnnouncementDelivery.objects.bulk_create([
                AnnouncementDelivery(announcement=notice, recipient=recipient) for recipient in recipients
            ])
            audit(request.user, "发布公告", f"{notice.title} · {len(recipients)} 个账户")
        messages.success(request, f"已发布公告，通知 {len(recipients)} 个账户。")
        return redirect("announcements")
    return screen(request, "announcement_publish.html", "发布公告", "announcements", form=form)


@access()
@require_POST
def announcement_read(request, pk):
    with transaction.atomic():
        notice = get_object_or_404(Announcement, pk=pk, withdrawn_at__isnull=True, recipients=request.user)
        if notice.deliveries.filter(recipient=request.user, read_at__isnull=True).update(read_at=timezone.now()):
            audit(request.user, "标记公告已读", notice.title)
    return redirect("home" if request.POST.get("from_home") == "1" else "announcements")


@access()
@require_POST
def announcement_withdraw(request, pk):
    with transaction.atomic():
        notice = get_object_or_404(Announcement, pk=pk, author=request.user)
        if Announcement.objects.filter(pk=pk, withdrawn_at__isnull=True).update(withdrawn_at=timezone.now()):
            audit(request.user, "撤下公告", notice.title)
            messages.success(request, "公告已撤下。")
    return redirect("announcements")


@access("chief")
def supply_dashboard(request):
    today = timezone.localdate()
    rows = stock_rows(today)
    tasks = list(assignments().filter(round__campaign__active=True, round__start__lte=today, round__end__gte=today))
    for row in rows:
        selected = [task for task in tasks if task.round.campaign.channel_id == row["channel"].pk]
        row["people"] = len({task.author_id for task in selected})
        row["completed"] = len({task.author_id for task in selected if task.submitted >= task.quota})
    return screen(request, "chief.html", "供稿总览", "supply", stock=rows,
                  running=len({task.round_id for task in tasks}), supply=sum(row["total"] for row in rows),
                  warnings=[row for row in rows if row["warning"]],
                  missing=[task for task in tasks if task.submitted < task.quota][:10])


def daily_slots(user, today):
    slots = list(slot_items().filter(day=today).exclude(vacancy="skip")
                 .exclude(temporary=True, manuscript__isnull=True))
    for slot in slots:
        if slot.manuscript:
            slot.allow_claim = can_claim_download(user, slot.manuscript)
    return slots


@access()
def editor_dashboard(request):
    today = timezone.localdate()
    todays = daily_slots(request.user, today)
    mine = works().filter(editor=request.user, state__in=AVAILABLE)
    return screen(request, "editor.html", "今日编务", "today", slots=todays, overdue=works().filter(slot__day__lt=today, state__in=AVAILABLE).order_by("-slot__day"),
                  sort_count=Incoming.objects.filter(state=Incoming.State.PENDING).count(),
                  mine_count=mine.count(), my_works=mine[:8],
                  unready=sum(not slot.manuscript or slot.manuscript.state in AVAILABLE[:2] for slot in todays),
                  config=System.current())


@access()
def inbox(request):
    state = request.GET.get("state", Incoming.State.PENDING)
    return screen(request, "inbox.html", "收件与分拣", "inbox",
                  issues=MailIssue.objects.filter(state__in=["open", "retry"]).order_by("-pk"),
                  cloud_errors=Incoming.objects.exclude(cloud_error="").exclude(state="ignored"),
                  mail=Paginator(Incoming.objects.filter(state=state), 50).get_page(request.GET.get("page")), state=state, states=Incoming.State.choices,
                  config=System.current())


@access("admin")
@require_POST
def mail_issue(request):
    with transaction.atomic():
        config = desk_lock()
        retry = request.POST.get("action") == "retry"
        if request.POST.get("cloud"):
            item = get_object_or_404(Incoming, pk=request.POST["cloud"])
            item.cloud_error = ""
            if retry:
                item.cloud_checked_at = None
            item.save(update_fields=["cloud_error","cloud_checked_at"])
        else:
            item = get_object_or_404(MailIssue, pk=request.POST.get("issue"))
            if retry and (item.validity != config.uid_validity or
                          item.mailbox != f"{config.email}@{config.imap_host}:{config.imap_port}"):
                messages.error(request, "收件箱标识已变化，请核对原邮件。")
                return redirect("inbox")
            item.state = "retry" if retry else "resolved"
            item.save(update_fields=["state"])
        if retry:
            config.mail_requested_at = timezone.now()
            config.save(update_fields=["mail_requested_at"])
        audit(request.user, "重试异常邮件" if retry else "人工确认邮件已处理", item.subject)
    return redirect("inbox")


@access()
@require_POST
def receive_sample(request):
    if not settings.DEMO:
        raise Http404
    author = Author.objects.filter(emails__address="lin@example.test").first() or Author.objects.first()
    if not author:
        messages.error(request, "请先建立作者档案。")
        return redirect("inbox")
    stem = request.POST.get("sample", "ambiguous")
    subjects = {"ambiguous": "投稿｜细胞测量数据整理", "clear": "【论文解析】毒性表型的新观测",
                "revision": "【论文解析】返修稿"}
    subject = subjects.get(stem, subjects["ambiguous"])
    email = author.email
    if stem == "revision":
        original = Manuscript.objects.filter(state=Manuscript.State.REVISION).select_related("author", "channel").first()
        if original:
            subject = f"【{original.channel.name}】返修 · {original.title}"
            email = original.author.email
    item, _ = sample_mail(email, subject, uuid4().hex[:12], timezone.now())
    System.objects.filter(pk=System.current().pk).update(last_sync=timezone.now(), last_error="")
    audit(request.user, "拉取样例邮件", item.subject)
    messages.success(request, "样例邮件已拉取。")
    return redirect("triage", pk=item.pk)


def usable_sender(item):
    sender = item.sender.strip().lower()
    if len(sender) <= 254:
        try:
            validate_email(sender)
        except ValidationError:
            pass
        else:
            return sender
    return ""


@access()
@require_POST
def triage_author(request, pk):
    action = request.POST.get("action")
    try:
        with transaction.atomic():
            desk_lock()
            item = get_object_or_404(Incoming, pk=pk)
            sender = usable_sender(item)
            if item.state != Incoming.State.PENDING or not sender:
                raise ValidationError("只能为待分拣邮件的有效发件地址登记作者。")
            if AuthorEmail.objects.filter(address=sender).exists():
                raise ValidationError("此发件邮箱已关联作者。")
            if action == "link":
                author_id = request.POST.get("author", "")
                if not author_id.isascii() or not author_id.isdecimal() or len(author_id) > 18:
                    raise ValidationError("请选择已有作者。")
                author = get_object_or_404(Author, pk=author_id)
                AuthorEmail.objects.create(author=author, address=sender)
                audit(request.user, "关联作者邮箱", f"{author.name} · {sender}")
                notice = f"已将发件邮箱关联到「{author.name}」。"
            elif action == "create":
                form = forms.AuthorForm(request.POST, sender=sender)
                if not form.is_valid():
                    raise ValidationError([error for errors in form.errors.values() for error in errors])
                author = form.save()
                audit(request.user, "新增作者", f"{author.name} · {sender}")
                notice = f"已登记新作者「{author.name}」。"
            else:
                raise ValidationError("请选择关联已有作者或登记新作者。")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    except IntegrityError:
        messages.error(request, "邮箱或作者资料已被登记，请刷新后再试。")
    else:
        messages.success(request, notice)
    return redirect("triage", pk=pk)


@access()
def triage(request, pk):
    notice = "分拣结果已保存。"
    if request.method == "POST":
        try:
            with transaction.atomic():
                system = desk_lock()
                item = get_object_or_404(Incoming, pk=pk)
                if item.state == Incoming.State.IGNORED:
                    raise ValidationError("该邮件已标记为非投稿。")
                if request.POST.get("action") == "ignore":
                    if Version.objects.filter(attachment__incoming=item).exists():
                        item.state = Incoming.State.FILED
                        item.reason = REMAINDER_DISMISSED
                        notice = "剩余内容已标记为非稿件，已登记的稿件保留。"
                        audit(request.user, "标记未登记内容为非稿件", item.subject)
                    else:
                        item.state = Incoming.State.IGNORED
                        item.reason = "已标记为非稿件邮件"
                        audit(request.user, "标记非投稿", item.subject)
                else:
                    author = get_object_or_404(Author, pk=request.POST.get("author"))
                    channel = get_object_or_404(Channel, pk=request.POST.get("channel"))
                    revision = get_object_or_404(Manuscript, pk=request.POST["revision"]) if request.POST.get("revision") else None
                    if request.POST.get("attachment"):
                        attachment = get_object_or_404(Attachment, pk=request.POST["attachment"], incoming=item)
                    elif upload := request.FILES.get("word_upload"):
                        attachment = store_word(item, upload.name, upload.read(WORD_LIMIT + 1))
                    else:
                        raise ValidationError("请先选择现有 Word，或上传下载后的 Word 主稿。")
                    title = request.POST.get("title", "").strip() or PurePath(attachment.name).stem
                    file_manuscript(item, attachment, author, channel, title[:250], request.user, system, revision,
                                    review=True)
                    remaining = any(
                        att.is_word for att in item.attachments.filter(version__isnull=True)
                    )
                    if remaining:
                        item.state = Incoming.State.PENDING
                        item.reason = "还有 Word 附件待登记"
                        notice = "这份稿件已登记。还有 Word 附件待登记。"
                    else:
                        item.state = Incoming.State.FILED
                        item.reason = ""
                item.processed_by = request.user
                item.save(update_fields=["state", "processed_by", "reason"])
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, exc.messages[0] if isinstance(exc, ValidationError) else "该附件已经登记。")
        else:
            messages.success(request, notice)
        return redirect("triage", pk=pk)
    item = get_object_or_404(Incoming, pk=pk)
    authors = Author.objects.prefetch_related("emails")
    sender = usable_sender(item)
    sender_author = None
    entries = []
    if item.state == Incoming.State.PENDING:
        matcher = SubmissionMatcher()
        sender_author = matcher.authors_by_email.get(sender)
        _, decisions = matcher.decisions(item)
        selected_id = request.GET.get("attachment")
        for attachment, author, channel, title, reasons in decisions:
            entries.append({"attachment": attachment, "author": author, "channel": channel,
                            "title": title or PurePath(attachment.name).stem, "reasons": reasons,
                            "selected": str(attachment.pk) == selected_id})
        if not any(entry["selected"] for entry in entries) and entries:
            entries[0]["selected"] = True
    triage_reason = item.reason
    if sender_author and triage_reason.startswith("发件邮箱未登记"):
        triage_reason = "、".join(dict.fromkeys(reason for entry in entries for reason in entry["reasons"]))
    for entry in entries:
        entry["excerpt"] = word_labels(entry["attachment"])[0]
    filed = Version.objects.filter(attachment__incoming=item).select_related("manuscript")
    return screen(request, "triage.html", "邮件详情", "inbox", item=item, authors=authors,
                  channels=Channel.objects.all(), entries=entries,
                  upload_entry={"author": sender_author, "title": item.subject},
                  sender_author=sender_author,
                  triage_reason=triage_reason,
                  sender_author_form=forms.AuthorForm(sender=sender) if sender and not sender_author else None,
                  cloud_links=provider_links(item.body),
                  filed=filed,
                  revisions=works().filter(state=Manuscript.State.REVISION))


@access()
@require_http_methods(["GET"])
def download(request, pk):
    attachment = get_object_or_404(Attachment, pk=pk)
    if attachment.is_word:
        raise Http404
    try:
        response = attachment_download(attachment)
    except FileNotFoundError as exc:
        raise Http404 from exc
    audit(request.user, "下载邮件附件", f"{attachment.name} · {attachment.incoming.subject}")
    return response


def attachment_download(attachment):
    if not attachment.file:
        raise FileNotFoundError
    return FileResponse(attachment.file.open("rb"), as_attachment=True, filename=attachment.name,
                        content_type="application/octet-stream")


def displayed_version(work):
    if work.state == Manuscript.State.PUBLISHED and work.published_version_id:
        return work.published_version
    return work.current


@access()
@require_http_methods(["GET"])
def published_word(request, pk):
    work = get_object_or_404(Manuscript.objects.select_related("published_version__attachment"),
                             pk=pk, state=Manuscript.State.PUBLISHED)
    version = displayed_version(work)
    if not version or not version.attachment.is_word:
        raise Http404
    try:
        response = attachment_download(version.attachment)
    except FileNotFoundError as exc:
        raise Http404 from exc
    response["Cache-Control"] = "private, no-store"
    audit(request.user, "下载稿件 Word", f"已发表 · 第 {version.number} 版 · {version.attachment.name}", work)
    return response


@access()
@require_http_methods(["GET"])
def manuscript_image(request, pk, relation):
    work = get_object_or_404(Manuscript.objects.select_related("published_version__attachment"), pk=pk)
    version = displayed_version(work)
    if not version or not version.attachment.name.lower().endswith(".docx"):
        raise Http404
    try:
        data, content_type = preview_image(version.attachment, relation)
    except PACKAGE_ERRORS as exc:
        raise Http404 from exc
    response = HttpResponse(data, content_type=content_type)
    response["Cache-Control"] = "private, max-age=60"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@access()
def manuscripts(request):
    query = request.GET.get("q", "").strip()[:100]
    state = request.GET.get("state", "")
    category = request.GET.get("channel", "")
    if state == Manuscript.State.PUBLISHED:
        filters = request.GET.copy()
        filters.pop("state")
        query_string = filters.urlencode()
        return redirect(reverse("published_manuscripts") + (f"?{query_string}" if query_string else ""))
    items = works().exclude(state__in=(Manuscript.State.PUBLISHED, *scheduling.HELD))
    if request.GET.get("mine"):
        items = items.filter(editor=request.user)
    drafts = None
    cloud_pending = []
    if not request.GET.get("mine") and state in ("", "unfiled") and not category and not request.GET.get("date"):
        pending_word = Attachment.objects.filter(
            Q(name__iendswith=".docx") | Q(name__iendswith=".doc"),
            incoming__state=Incoming.State.PENDING, version__isnull=True,
        ).select_related("incoming").order_by("-incoming__received", "-pk")
        if query:
            pending_word = pending_word.filter(Q(name__icontains=query) | Q(incoming__subject__icontains=query))
        drafts = Paginator(pending_word, 100).get_page(request.GET.get("draft_page"))
        if not query:
            cloud_pending = Incoming.objects.filter(
                Q(body__contains="云附件") | Q(body__contains="超大附件"),
                state=Incoming.State.PENDING,
            ).exclude(
                Q(attachments__name__iendswith=".docx") | Q(attachments__name__iendswith=".doc")
            ).order_by("-received")
    if query:
        items = items.filter(Q(title__icontains=query) | Q(author__name__icontains=query))
    if state:
        items = items.filter(state=state)
    if category.isdigit():
        items = items.filter(channel_id=int(category))
    if day := date_value(request.GET.get("date")):
        items = items.filter(slot__day=day)
    items = items.order_by(
        Case(When(state=Manuscript.State.REVIEW, then=Value(0)), default=Value(1)),
        "-first_received", "-pk",
    )
    return screen(request, "manuscripts.html", "稿件库", "manuscripts",
                  items=Paginator(items, 50).get_page(request.GET.get("page")), query=query, state=state, category=category,
                  choices=[choice for choice in Manuscript.State.choices if choice[0] not in (Manuscript.State.PUBLISHED, *scheduling.HELD)],
                  channels=Channel.objects.all(),
                  selected_date=request.GET.get("date", ""), config=System.current(),
                  drafts=drafts, cloud_pending=cloud_pending,
                  show_collection=request.session.pop("show_mail_collection", False))


@access()
@require_POST
def manuscript_inventory(request):
    with transaction.atomic():
        passed = inventory_pending(actor=request.user)
        remaining = Manuscript.objects.filter(state=Manuscript.State.REVIEW).count()
        audit(request.user, "执行自动盘点", f"{passed} 篇通过，{remaining} 篇仍待盘点")
    messages.success(request, f"自动盘点完成，{passed} 篇通过，{remaining} 篇仍待盘点。")
    filters = request.GET.urlencode()
    return redirect(reverse("manuscripts") + (f"?{filters}" if filters else ""))


@access()
def published_manuscripts(request):
    query = request.GET.get("q", "").strip()[:100]
    category = request.GET.get("channel", "")
    items = works().filter(state=Manuscript.State.PUBLISHED).select_related("published_version")
    if query:
        items = items.filter(Q(title__icontains=query) | Q(author__name__icontains=query))
    if category.isdigit():
        items = items.filter(channel_id=int(category))
    if day := date_value(request.GET.get("date")):
        items = items.filter(published_at__date=day)
    items = items.order_by(F("published_at").desc(nulls_last=True), "-pk")
    page = Paginator(items, 50).get_page(request.GET.get("page"))
    return screen(request, "published.html", "已发表", "published",
                  page=page, query=query, category=category, channels=Channel.objects.all(),
                  selected_date=request.GET.get("date", ""))


@access()
@require_http_methods(["GET", "POST"])
def manuscript_collect(request):
    if request.method == "GET":
        config = System.current()
        response = JsonResponse({
            "busy": config.mail_busy,
            "phase": "inventory" if config.mail_inventory_running else "collect",
            "passed": config.mail_inventory_count,
            "error": bool(config.last_error),
        })
        response["Cache-Control"] = "no-store"
        return response
    if settings.DEMO:
        return redirect("inbox")
    with transaction.atomic():
        config = desk_lock()
        if not mailbox_configured(config):
            messages.error(request, "请管理员先在「163 邮箱配置」填写邮箱、授权码和收件日期。")
        else:
            request.session["show_mail_collection"] = True
            if not config.mail_requested_at:
                config.mail_requested_at = timezone.now()
                config.mail_auto_inventory = ("inventory_choice" not in request.POST
                                              or request.POST.get("auto_inventory") == "1")
                config.save(update_fields=["mail_requested_at", "mail_auto_inventory"])
                audit(request.user, "发起立即收件", "收件时自动盘点" if config.mail_auto_inventory else "仅收件")
    filters = request.GET.urlencode()
    return redirect(reverse("manuscripts") + (f"?{filters}" if filters else ""))


@access()
def history_review(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        ids = [int(pk) for pk in request.POST.getlist("works") if pk.isdigit()][:200]
        if not ids or action not in ("approve", "publish", "revise"):
            messages.error(request, "请勾选待盘点稿件并选择处理方式。")
        else:
            try:
                with transaction.atomic():
                    system = desk_lock()
                    pending = list(works().filter(pk__in=ids, state=Manuscript.State.REVIEW))
                    if not pending:
                        raise ValidationError("选中的稿件已被处理，请重新选择。")
                    for work in pending:
                        old_slot = Slot.objects.filter(manuscript=work).values_list("pk", flat=True).first()
                transition(request, work, action)
                if action != "credit":
                    Manuscript.objects.filter(pk=pk).update(schedule_revision=F("schedule_revision") + 1)
                    if old_slot:
                        Slot.objects.filter(pk=old_slot).update(revision=F("revision") + 1)
                if action != "credit":
                    Manuscript.objects.filter(pk=pk).update(schedule_revision=F("schedule_revision") + 1)
                    Slot.objects.filter(manuscript=work).update(revision=F("revision") + 1)
                    for channel in {work.channel for work in pending}:
                        refresh_channel(channel, system)
                    system.calendar_version += 1
                    system.save(update_fields=["calendar_version"])
                messages.success(request, f"已盘点 {len(pending)} 篇稿件。")
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
        return redirect("history_review")
    return screen(request, "history_review.html", "历史存稿盘点", "manuscripts",
                  items=Paginator(works().filter(state=Manuscript.State.REVIEW), 50).get_page(request.GET.get("page")))


def claim_download(request, pk):
    response = None
    error = None
    try:
        with transaction.atomic():
            system = desk_lock()
            work = get_object_or_404(Manuscript, pk=pk)
            if work.state not in AVAILABLE:
                raise ValidationError("当前稿件状态无法认领，请刷新页面后查看。")
            if not can_claim_download(request.user, work):
                raise PermissionDenied
            current = work.current
            if not current or not current.attachment.is_word:
                raise ValidationError("没有可下载的 Word 主稿。")
            response = attachment_download(current.attachment)
            if not work.claim_key:
                work.claim_key = uuid4()
                work.save(update_fields=["claim_key"])
            response["X-Claim"] = signing.dumps(
                [request.user.pk, work.pk, current.pk, str(work.claim_key)], salt="claim")
            response["Cache-Control"] = "private, no-store"
            audit(request.user, "发起下载", current.attachment.name, work)
    except FileNotFoundError:
        error = "Word 文件缺失，请核对收件附件后重试。"
    except ValidationError as exc:
        error = exc.messages[0]
    except Exception:
        if response is not None:
            response.close()
        raise
    if error:
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"error": error}, status=409)
        messages.error(request, error)
        return redirect("manuscript", pk=pk)
    return response


@transaction.atomic
def complete_download(request, pk):
    system = desk_lock()
    work = get_object_or_404(Manuscript, pk=pk)
    current = work.current
    try:
        receipt = signing.loads(request.POST.get("receipt", ""), salt="claim", max_age=1800)
    except signing.BadSignature:
        receipt = None
    if (not current or not work.claim_key or not can_claim_download(request.user, work)
            or receipt != [request.user.pk, work.pk, current.pk, str(work.claim_key)]):
        return JsonResponse({"error": "认领已失效或稿件已被处理，请刷新核对。"}, status=409)
    attachment = current.attachment
    if not attachment.digest or request.POST.get("digest") != attachment.digest:
        return JsonResponse({"error": "Word 校验失败，未登记发表。"}, status=409)
    work.state = Manuscript.State.PUBLISHED
    work.editor = request.user
    work.schedule_revision += 1
    work.published_at = timezone.now()
    work.published_version = current
    work.claim_key = uuid4()
    work.save()
    Slot.objects.filter(manuscript=work).update(revision=F("revision") + 1)
    Slot.objects.filter(manuscript=work, day__gt=timezone.localdate()).update(manuscript=None, manual=False)
    system.calendar_version += 1
    system.save(update_fields=["calendar_version"])
    refresh_channel(work.channel, system)
    audit(request.user, "下载稿件 Word", f"第 {current.number} 版 · {attachment.name}", work)
    audit(request.user, "认领排版", manuscript=work)
    audit(request.user, "确认本期已发表", "下载完成后自动登记", work)
    return JsonResponse({"ok": True})


@access()
def manuscript(request, pk):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "complete_download":
            return complete_download(request, pk)
        if action == "claim":
            return claim_download(request, pk)
        try:
            with transaction.atomic():
                system = desk_lock()
                work = get_object_or_404(Manuscript, pk=pk)
                transition(request, work, action)
                system.calendar_version += 1
                system.save(update_fields=["calendar_version"])
                refresh_channel(work.channel, system)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            if action in ("withdraw", "issue") and request.POST.get("origin") in ("/", "/today/"):
                return redirect(request.POST["origin"])
            if action == "issue" and request.POST.get("origin") == request.path:
                messages.success(request, "已补录发表信息。")
                return redirect("manuscript", pk=pk)
            if action in ("publish", "issue"):
                messages.success(request, "稿件已移入「已发表」。")
                return redirect("published_manuscripts")
            messages.success(request, "稿件状态已保存。")
        return redirect("manuscript", pk=pk)
    work = get_object_or_404(works().select_related("published_version__attachment")
                             .prefetch_related("versions__attachment__incoming"), pk=pk)
    active = "published" if work.state == Manuscript.State.PUBLISHED else "manuscripts"
    if work.held:
        active = "withdrawals"
    version = displayed_version(work)
    return screen(request, "manuscript.html", work.title, active, work=work,
        word_body=preview_body(version.attachment, work.pk) if version else "",
        published_attachment=version.attachment if version and version.attachment.is_word
                             and work.state == Manuscript.State.PUBLISHED else None,
        can_download=can_claim_download(request.user, work),
        editors=Account.objects.filter(is_active=True) if request.user.can_manage else [],
        history=work.audit_set.select_related("actor")[:40],
        credit=Assignment.objects.filter(author=work.author, round__campaign__channel=work.channel)
            .select_related("round__campaign")[:80])


@access()
def withdrawals(request):
    items = works().filter(state__in=scheduling.HELD).select_related("withdrawn_by")
    stats = items.aggregate(total=Count("pk"), cooling=Count("pk", filter=Q(state="cooling")),
                            permanent=Count("pk", filter=Q(state="withdrawn")))
    query = request.GET.get("q", "").strip()[:100]
    state = request.GET.get("state", "")
    channel = request.GET.get("channel", "")
    if query:
        items = items.filter(Q(title__icontains=query) | Q(author__name__icontains=query)
                             | Q(author__pen__icontains=query))
    if state in scheduling.HELD:
        items = items.filter(state=state)
    if channel.isdigit():
        items = items.filter(channel_id=channel)
    order = request.GET.get("order", "")
    items = items.order_by(F("resume_at").asc(nulls_last=True), "pk") if order == "time" else items.order_by("-withdrawn_at")
    config = System.current()
    return screen(request, "withdrawals.html", "撤稿管理", "withdrawals", stats=stats, config=config,
                  q=query, state=state, channel=channel, order=order, channels=Channel.objects.all(),
                  filtered=list(items.values_list("pk", flat=True)),
                  all_ids=list(Manuscript.objects.filter(state__in=scheduling.HELD).values_list("pk", flat=True)),
                  undo=scheduling.last_change(request.user), calendar_version=config.calendar_version,
                  items=Paginator(items, 40).get_page(request.GET.get("page")))


@access()
def calendar_view(request):
    today = timezone.localdate()
    focus = date_value(request.GET.get("date"), today)
    if abs((focus - today).days) > 730:
        focus = today
    start = focus - timedelta(days=focus.weekday())
    days = [start + timedelta(days=n) for n in range(7)]
    items = list(slot_items().filter(day__range=(start, days[-1])))
    manuscripts = works().filter(state__in=AVAILABLE).filter(Q(slot__isnull=True) | Q(slot__day__lt=today))
    return screen(request, "calendar.html", "发布日历", "calendar",
        columns=[(day, DAY_NAMES[day.weekday()], [slot for slot in items if slot.day == day]) for day in days],
        start=start, end=days[-1], prev=start - timedelta(days=7), next=start + timedelta(days=7),
        focus=focus, queue=manuscripts, channels=Channel.objects.all(),
        calendar_version=System.current().calendar_version, limit=target_limit(today),
        config=System.current(),
        undo=scheduling.last_change(request.user),
        targets=scheduling.movement_range(today).select_related("channel", "manuscript"),
        pickable=works().filter(state__in=(Manuscript.State.PENDING, *scheduling.HELD))
                         .order_by("queue_time", "pk"))


@access()
@require_POST
def calendar_action(request):
    data = request.POST.dict()
    ticket = data.pop("ticket", None)
    data.pop("csrfmiddlewaretoken", None)
    try:
        return JsonResponse(scheduling.run(request.user, data, ticket))
    except scheduling.Conflict as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages[0]}, status=400)
    except (KeyError, ValueError, OverflowError):
        return JsonResponse({"error": "请核对稿件、时间和发布位置，必要时刷新日历。"}, status=400)


@access()
def calendar_version(request):
    return JsonResponse({"version": System.current().calendar_version, "now": timezone.now(),
                         "day": timezone.localdate()})


@access()
@require_POST
@transaction.atomic
def move(request):
    # Compatibility for open calendars using the original move dialog.
    system = desk_lock()
    if request.POST.get("version") != str(system.calendar_version):
        return JsonResponse({"error": "日历已更新，请刷新后重新调整。"}, status=409)
    data = dict(op="move", work=request.POST.get("work"), target=request.POST.get("target"))
    try:
        result = scheduling.run(request.user, data)
        if request.POST.get("commit") == "1" and result.get("ticket"):
            result = scheduling.run(request.user, data, result["ticket"])
        result.setdefault("version", system.calendar_version)
        return JsonResponse(result)
    except (KeyError, TypeError, ValueError, scheduling.Conflict, ValidationError):
        return JsonResponse({"error": "请选择有效的同栏目发布位。"}, status=400)


@access("chief")
@require_POST
def add_slot(request):
    day = date_value(request.POST.get("day"))
    today = timezone.localdate()
    if day is None or not today <= day <= today + timedelta(days=730):
        messages.error(request, "请选择未来两年内的日期。")
        return redirect("calendar")
    with transaction.atomic():
        system = desk_lock()
        channel = get_object_or_404(Channel, pk=request.POST.get("channel"))
        slot, created = Slot.objects.get_or_create(channel=channel, day=day, temporary=False, defaults={"extra": True})
        if created or not slot.extra:
            if not created:
                slot.extra = True
                slot.revision += 1
                slot.save(update_fields=["extra", "revision"])
            audit(request.user, "追加发布位", f"{channel.name} · {day}")
            system.calendar_version += 1
            system.save(update_fields=["calendar_version"])
        refresh_channel(channel, system)
    return redirect(reverse("calendar") + f"?date={day}")


def task_filter(request):
    data = request.GET if request.method == "GET" else request.POST
    today = timezone.localdate()
    rows = assignments()
    if (channel := data.get("channel", "")).isdigit():
        rows = rows.filter(round__campaign__channel_id=int(channel))
    scope = data.get("scope", "current")
    if scope == "current":
        rows = rows.filter(round__campaign__active=True, round__start__lte=today, round__end__gte=today)
    if scope == "overdue":
        rows = rows.filter(due__lt=today)
    return rows, scope, channel


@access()
def progress(request):
    rows, scope, channel = task_filter(request)
    tasks = list(rows.prefetch_related("manuscripts"))
    if request.GET.get("missing") == "1":
        tasks = [task for task in tasks if task.submitted < task.quota]
    return screen(request, "progress.html", "交稿与催稿", "progress", tasks=Paginator(tasks, 60).get_page(request.GET.get("page")),
                  online=assignments().filter(round__campaign__active=True, round__start__lte=timezone.localdate(), round__end__gte=timezone.localdate()).exists(), scope=scope, channel=channel, channels=Channel.objects.all(),
                  missing_people=len({task.author_id for task in tasks if task.submitted < task.quota}),
                  missing=sum(task.submitted < task.quota for task in tasks),
                  complete=sum(task.submitted >= task.quota for task in tasks),
                  total=len(tasks), missing_only=request.GET.get("missing") == "1",
                  batches=(Reminder.objects.all() if request.user.can_manage else Reminder.objects.filter(actor=request.user))
                      .exclude(state="draft").select_related("author", "actor")[:12],
                  config=System.current())


def reminder_content(task_ids):
    rows = assignments().filter(pk__in=task_ids, round__start__lte=timezone.localdate(),
                                author__active=True, round__campaign__active=True)
    entries = {}
    for task in rows:
        left = task.quota - task.submitted
        if left > 0 and task.author.email:
            keys, lines = entries.setdefault(task.author, ([], []))
            keys.append(task.pk)
            lines.append(f"{task.round.campaign.channel.name}：还需 {left} 篇，截止 {task.due:%Y-%m-%d} 23:59")
    for author, (keys, lines) in entries.items():
        body = f"{author.name}，你好！\n\n" + "\n".join(lines) + "\n\n请将 Word 主稿发至投稿邮箱。\n\n未毒先知编辑部"
        yield author, keys, body


@access()
@require_POST
def reminders(request):
    ids = [int(pk) for pk in request.POST.getlist("tasks") if pk.isdigit()][:400]
    batch = uuid4()
    entries = [Reminder(batch=batch, actor=request.user, author=author, recipient=author.email,
                        subject="未毒先知｜交稿提醒", body=body, task_ids=keys)
               for author, keys, body in reminder_content(ids)]
    if not entries:
        messages.error(request, "请选择仍有未交稿件和有效邮箱的作者。")
        return redirect("progress")
    Reminder.objects.bulk_create(entries)
    return redirect("reminder_batch", batch=batch)


@access()
def reminder_batch(request, batch):
    entries = Reminder.objects.filter(batch=batch)
    if not request.user.can_manage:
        entries = entries.filter(actor=request.user)
    if not entries.exists():
        raise Http404
    if request.method == "POST":
        config = System.current()
        if not settings.DEMO and not config.email:
            messages.error(request, "请管理员先配置 163 发件邮箱。")
            return redirect("reminder_batch", batch=batch)
        ids = [int(pk) for pk in request.POST.getlist("reminders") if pk.isdigit()]
        for entry in entries.filter(pk__in=ids, state__in=("draft", "failed")):
            with transaction.atomic():
                config = desk_lock()
                if config.last_error or config.mail_busy:
                    messages.error(request, "请在收件成功后重新核对名单。")
                    break
                fresh = next(reminder_content(entry.task_ids), None)
                recent = Reminder.objects.filter(author=entry.author, state="sending").exists()
                duplicate = any(set(ids) & set(entry.task_ids) for ids in Reminder.objects.filter(
                    author=entry.author, state="sent", sent_at__gte=timezone.now()-timedelta(hours=1)
                ).values_list("task_ids", flat=True))
                if (not fresh or fresh[0].email != entry.recipient or fresh[2] != entry.body
                        or fresh[1] != entry.task_ids or recent or duplicate):
                    Reminder.objects.filter(pk=entry.pk, state__in=("draft", "failed")).update(
                        state="skipped", error="任务或邮箱变化、已交齐，或近期已催稿。请重新核对。")
                    continue
                if not Reminder.objects.filter(pk=entry.pk, state__in=("draft", "failed")).update(state="sending"):
                    continue
            try:
                if settings.DEMO:
                    email = EmailMessage(entry.subject, entry.body, "preview@example.test", [entry.recipient])
                else:
                    from django.core.mail import get_connection

                    token = mail_token(config)
                    if not token:
                        raise ValueError("服务器未配置邮箱授权码。")
                    conn = get_connection(username=config.email, password=token)
                    email = EmailMessage(entry.subject, entry.body, config.email, [entry.recipient], connection=conn)
                if not email.send():
                    raise ValueError("发件服务未确认发送。")
            except Exception as exc:
                entry.state = "failed"
                entry.error = (str(exc)[:300] if settings.DEMO or isinstance(exc, ValueError)
                               else "SMTP 发送失败，请核对发件设置后重试。")
            else:
                entry.state, entry.sent_at, entry.error = "sent", timezone.now(), ""
            entry.save(update_fields=["state", "sent_at", "error"])
            audit(request.user, "发送催稿" if entry.state == "sent" else "催稿发送失败", entry.recipient)
        return redirect("reminder_batch", batch=batch)
    return screen(request, "reminders.html", "催稿邮件", "progress", entries=entries.select_related("author"))


@access()
def matrix(request):
    return reporting.matrix(request, screen)


@access("chief")
def workload(request):
    return reporting.workload(request, screen)


@access()
def campaigns(request):
    return screen(request, "campaigns.html", "征稿周期", "campaigns",
                  campaigns=Campaign.objects.select_related("channel", "group").prefetch_related("rounds")
                    .order_by("-active", "channel__order", "-start"))


@access()
def campaign_form(request, pk=None):
    campaign = get_object_or_404(Campaign, pk=pk) if pk else None
    form = forms.CampaignForm(request.POST or None, instance=campaign,
                              initial={} if campaign else {"start": timezone.localdate(), "cadence": "fortnight"})
    if campaign:
        form.fields["start"].disabled = True
        form.fields["channel"].disabled = True
    summary = None
    if request.method == "POST" and form.is_valid():
        summary = form.summary()
        if not campaign and form.cleaned_data["active"] and not request.POST.get("confirmed"):
            return screen(request, "form.html", "开启征稿", "campaigns", form=form,
                          cancel=reverse("campaigns"), preview=True, summary=summary)
        if request.POST.get("action") == "save":
            try:
                with transaction.atomic():
                    desk_lock()
                    value = form.save()
                    if value.active:
                        advance_campaign(value)
                    audit(request.user, "更新征稿" if pk else "开启征稿", value.name)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, "征稿设置已保存。")
                return redirect("campaign_detail", pk=value.pk)
    return screen(request, "form.html", "调整征稿" if pk else "开启征稿", "campaigns", form=form,
                  cancel=reverse("campaigns"), preview=True, summary=summary)


@access()
def campaign_detail(request, pk):
    campaign = get_object_or_404(Campaign.objects.select_related("channel"), pk=pk)
    if request.method == "POST":
        due = date_value(request.POST.get("due"))
        quota = request.POST.get("quota", "")
        with transaction.atomic():
            desk_lock()
            task = get_object_or_404(Assignment, pk=request.POST.get("assignment"), round__campaign=campaign)
            if not due or due < task.round.start or not quota.isdigit() or not 1 <= int(quota) <= 30:
                messages.error(request, "请填写本轮开始日之后的截止日期及 1–30 篇指标。")
            else:
                task.due, task.quota = due, int(quota)
                task.save(update_fields=["due", "quota"])
                audit(request.user, "调整单期指标", f"{task.author.name} · {due} · {quota} 篇")
                messages.success(request, "个人例外已保存。")
        return redirect("campaign_detail", pk=pk)
    return screen(request, "campaign_detail.html", campaign.name, "campaigns", campaign=campaign,
                  rounds=campaign.rounds.all()[:25],
                  tasks=Paginator(assignments().filter(round__campaign=campaign).order_by("-round__start","author__name","pk"),60).get_page(request.GET.get("page")))


CONFIG = {
    "authors": (Author, forms.AuthorForm, "作者档案", "作者"),
    "groups": (AuthorGroup, forms.GroupForm, "供稿分组", "分组"),
    "channels": (Channel, forms.ChannelForm, "栏目与发布规则", "栏目"),
    "accounts": (Account, forms.AccountForm, "账号与角色", "账号"),
}


def config_kind(kind, user):
    if kind not in CONFIG:
        raise Http404
    if kind == "accounts" and not user.is_admin:
        raise PermissionDenied
    return CONFIG[kind]


@access()
def settings_list(request, kind):
    model, _, title, singular = config_kind(kind, request.user)
    if kind == "accounts":
        values = Account.objects.filter(deleted_at__isnull=True).order_by("pk")
        values = sorted(values, key=lambda account: (not account.is_owner, not account.is_admin, account.pk))
        return screen(request, "accounts.html", title, kind, rows=[
            (value, request.user.may_edit_account(value), request.user.may_delete_account(value))
            for value in values
        ])
    values = model.objects.all().order_by("pk")
    if kind == "authors":
        values = values.prefetch_related("emails")
    elif kind == "groups":
        values = values.prefetch_related("authors")
    return screen(request, "settings_list.html", title, kind, kind=kind, singular=singular, values=values)


@sensitive_post_parameters("password")
@access()
def settings_form(request, kind, pk=None):
    model, form_type, _, singular = config_kind(kind, request.user)
    if kind == "accounts":
        return account_form(request, pk)
    value = get_object_or_404(model, pk=pk) if pk else None
    form = form_type(request.POST or None, instance=value, initial={"is_active": True})
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                system = desk_lock()
                if pk and kind == "channels":
                    current = Channel.objects.get(pk=pk)
                    weekdays = sorted(form.cleaned_data["weekdays"])
                    if weekdays != sorted(current.weekdays):
                        protected = Slot.objects.filter(channel_id=pk, day__gte=timezone.localdate()).filter(
                            Q(temporary=True) | Q(manual=True) | Q(extra=True) |
                            Q(manuscript__state="published") | ~Q(vacancy=""))
                        exceptions = [slot for slot in protected.select_related("manuscript")
                                      if slot.day.weekday() not in weekdays]
                        signature = scheduling.fingerprint([pk, current.weekdays, weekdays, [
                            [s.pk, s.day, s.revision, s.manuscript_id, s.vacancy] for s in exceptions]])
                        if exceptions and signature != request.POST.get("preserve"):
                            return screen(request, "form.html", "编辑" + singular, kind, form=form,
                                          exceptions=exceptions, preserve=signature,
                                          cancel=reverse("settings_list", args=[kind]))
                result = form.save()
                if kind == "channels":
                    refresh_channel(result, system, request.user)
                    system.calendar_version += 1
                    system.save(update_fields=["calendar_version"])
                audit(request.user, ("修改" if pk else "新增") + singular, str(result))
        except (ValidationError, IntegrityError) as exc:
            form.add_error(None, exc.messages[0] if isinstance(exc, ValidationError) else "该记录已存在。")
        else:
            message = "设置已保存，发布日历已更新。" if kind == "channels" else "设置已保存。"
            messages.success(request, message)
            return redirect("settings_list", kind=kind)
    return screen(request, "form.html", ("编辑" if pk else "新增") + singular, kind, form=form,
                  cancel=reverse("settings_list", args=[kind]))


def account_target(actor, pk, deleting=False):
    target = get_object_or_404(Account, pk=pk, deleted_at__isnull=True)
    allowed = actor.may_delete_account(target) if deleting else actor.may_edit_account(target)
    if not allowed:
        raise PermissionDenied
    return target


def account_form(request, pk):
    if request.method == "POST":
        try:
            with transaction.atomic():
                desk_lock()
                actor = Account.objects.get(pk=request.user.pk)
                if not actor.is_active or not actor.is_admin:
                    raise PermissionDenied
                target = account_target(actor, pk) if pk else None
                form = forms.AccountForm(request.POST, instance=target, actor=actor, initial={"is_active": True})
                if form.is_valid():
                    result = form.save()
                    audit(actor, "编辑账号" if pk else "开设账号", f"{result.username} · {result.get_role_display()}")
                    messages.success(request, "账号已保存。")
                    return redirect("settings_list", kind="accounts")
        except IntegrityError:
            form.add_error("username", "该登录账号已存在。")
    else:
        target = account_target(request.user, pk) if pk else None
        form = forms.AccountForm(instance=target, actor=request.user, initial={"is_active": True} if not pk else None)
    return screen(request, "form.html", "编辑账号" if pk else "开设账号", "accounts", form=form,
                  cancel=reverse("settings_list", args=["accounts"]))


@sensitive_post_parameters("new_password1", "new_password2")
@access("admin")
def account_password(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            desk_lock()
            actor = Account.objects.get(pk=request.user.pk)
            target = account_target(actor, pk)
            form = SetPasswordForm(target, request.POST)
            if form.is_valid():
                form.save()
                if actor.pk == target.pk:
                    update_session_auth_hash(request, target)
                audit(actor, "重设账号密码", target.username)
                messages.success(request, f"已重设 {target.username} 的密码。")
                return redirect("settings_list", kind="accounts")
    else:
        target = account_target(request.user, pk)
        form = SetPasswordForm(target)
    return screen(request, "form.html", "重设密码", "accounts", form=form,
                  description=f"账号：{target.username}（{target.get_role_display()}）",
                  cancel=reverse("settings_list", args=["accounts"]))


@access("admin")
def account_delete(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            desk_lock()
            actor = Account.objects.get(pk=request.user.pk)
            target = account_target(actor, pk, deleting=True)
            target.deleted_at = timezone.now()
            target.is_active = False
            target.set_unusable_password()
            target.save(update_fields=["deleted_at", "is_active", "password"])
            audit(actor, "删除账号", f"{target.username} · {target.get_role_display()}")
        messages.success(request, f"已删除账号 {target.username}。")
        return redirect("settings_list", kind="accounts")
    target = account_target(request.user, pk, deleting=True)
    return screen(request, "account_delete.html", "删除账号", "accounts", target=target)


@sensitive_post_parameters("authorization")
@access("admin")
def mail_settings(request):
    if request.method == "POST":
        with transaction.atomic():
            config = desk_lock()
            form = forms.MailForm(request.POST, instance=config)
            if form.is_valid():
                value = form.save(commit=False)
                fields = ["email", "imap_host", "imap_port", "enabled", "mail_interval_minutes",
                          "history_start", "live_start"]
                if {"email", "imap_host", "imap_port", "history_start"}.intersection(form.changed_data):
                    value.last_uid, value.uid_validity = 0, ""
                    value.last_sync, value.last_error = None, ""
                    value.mail_last_attempt, value.mail_last_count = None, 0
                    fields += ["last_uid", "uid_validity", "last_sync", "last_error",
                               "mail_last_attempt", "mail_last_count"]
                if token := form.cleaned_data["authorization"]:
                    value.encrypted_mail_token = encrypt_token(token)
                    fields.append("encrypted_mail_token")
                elif form.cleaned_data["clear_authorization"]:
                    value.encrypted_mail_token = ""
                    fields.append("encrypted_mail_token")
                value.save(update_fields=fields)
                audit(request.user, "调整邮箱设置", f"{value.email} · {value.imap_host}:{value.imap_port}")
                messages.success(request, "邮箱设置已保存。")
                return redirect("mail")
    else:
        config = System.current()
        form = forms.MailForm(instance=config)
    return screen(request, "mail_settings.html", "163 邮箱配置", "mail", form=form, config=config,
                  has_token=bool(config.encrypted_mail_token or environment_token()))


@access("admin")
@require_POST
def mail_test(request):
    config = System.current()
    try:
        test_imap(config)
    except ValueError as exc:
        messages.error(request, str(exc))
    except Exception:
        messages.error(request, "连接中断，请核对网络后重试。")
    else:
        messages.success(request, f"IMAP 连接成功，已验证 {config.email} 的收件箱。")
        audit(request.user, "测试邮箱连接", "成功")
        return redirect("mail")
    audit(request.user, "测试邮箱连接", "失败")
    return redirect("mail")


@access("chief")
def audit_list(request):
    history = Audit.objects.select_related("actor", "manuscript")
    for param, key in (("actor","actor_id"), ("action","action"), ("q","manuscript__title__icontains")):
        value = request.GET.get(param,"").strip()
        if value and (param != "actor" or value.isdigit()):
            history = history.filter(**{key: value})
    for key, lookup in (("start","at__date__gte"), ("end","at__date__lte")):
        day = date_value(request.GET.get(key))
        if day:
            history = history.filter(**{lookup: day})
    page = Paginator(history, 250).get_page(request.GET.get("page"))
    groups = {}
    for entry in page:
        group = groups.setdefault(entry.actor_id, {"actor": entry.actor, "sessions": [], "count": 0})
        sessions = group["sessions"]
        if not sessions or sessions[-1][-1].at - entry.at > timedelta(minutes=30):
            sessions.append([])
        sessions[-1].append(entry)
        group["count"] += 1
    for group in groups.values():
        for session in group["sessions"]:
            batches = {}
            for item in session:
                if not item.detail.startswith("批次 #"):
                    continue
                batch = item.detail.split(" · ", 1)[0]
                head = batches.setdefault(batch, item)
                if head is item:
                    head.batch_items = []
                    head.batch = batch
                else:
                    item.folded = True
                if item.manuscript_id:
                    head.batch_items.append(item)
                else:
                    head.batch_summary = item.detail
    return screen(request, "audit.html", "操作记录", "audit", groups=groups.values(), page=page, actors=Account.objects.all(),
                  actions=Audit.objects.order_by("action").values_list("action",flat=True).distinct())


@access("chief")
def stats_dashboard(request):
    """数据统计总览：概览指标、阅读趋势、作者排行与最近列表；无数据时展示占位引导。

    只统计已认领作者的推文，避免非投稿推文拉高均值；柱状图高度 / 条形图宽度在
    服务端按比例算好，模板用纯 CSS 渲染，不依赖外部图表库。
    """
    rows = list(ArticleStat.objects.select_related("publication", "publication__author")
                .exclude(publication__author__isnull=True).order_by("stat_day", "pk"))
    pending_count = ArticleStat.objects.filter(publication__author__isnull=True).count()
    totals = {
        "count": len(rows),
        "read": sum(r.read_count for r in rows),
        "follow": sum(r.follow_count for r in rows),
        "completion": (sum(r.read_completion for r in rows) / len(rows) * 100) if rows else 0,
    }
    by_day = {}
    for r in rows:
        bucket = by_day.setdefault(r.stat_day, {"read": 0, "follow": 0, "count": 0})
        bucket["read"] += r.read_count
        bucket["follow"] += r.follow_count
        bucket["count"] += 1
    daily = [{"day": day, **by_day[day]} for day in sorted(by_day)][-12:]
    max_read = max((d["read"] for d in daily), default=0) or 1
    for d in daily:
        d["label"] = d["day"].strftime("%m-%d")
        d["height"] = round(d["read"] / max_read * 100, 1)
    by_author = {}
    for r in rows:
        name = r.publication.author.name
        bucket = by_author.setdefault(name, {"read": 0, "follow": 0, "count": 0})
        bucket["read"] += r.read_count
        bucket["follow"] += r.follow_count
        bucket["count"] += 1
    authors = sorted(({"name": n, **by_author[n]} for n in by_author), key=lambda x: -x["read"])
    max_author = max((a["read"] for a in authors), default=0) or 1
    for a in authors:
        a["width"] = round(a["read"] / max_author * 100, 1)
    recent = list(reversed(rows))[:10]
    for r in recent:
        r.completion_pct = r.read_completion * 100
    return screen(request, "stats_dashboard.html", "推文数据统计", "stats",
                  totals=totals, daily=daily, authors=authors, recent=recent,
                  pending_count=pending_count, has_data=bool(rows))


@access("chief")
def stats_upload(request):
    """上传微信统计表：解析 xls，按「统计日−7天」筛出目标文章并写入快照，再转去认领作者。

    - GET  显示上传表单（文件 + 统计日，默认今天）。
    - POST 解析表格 → 以 sn 为键 upsert Publication（同步正式标题/URL/发表时间）
          → 写入 ArticleStat（同统计日重复上传覆盖，不累加）→ 跳转认领页。
    统计日可由用户指定，补传漏传的那天时填对应日期即可。
    """
    if request.method == "POST":
        form = forms.StatsUploadForm(request.POST, request.FILES)
        if form.is_valid():
            stat_day = form.cleaned_data["stat_day"]
            try:
                rows = stats_import.parse_xls(form.cleaned_data["file"])
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
            else:
                target_day = stat_day - timedelta(days=7)
                targets = [row for row in rows if row["published_day"] == target_day]
                with transaction.atomic():
                    for row in targets:
                        pub, _ = Publication.objects.update_or_create(sn=row["sn"], defaults={
                            "title": row["title"], "url": row["url"], "mid": row["mid"],
                            "idx": row["idx"], "published_at": timezone.make_aware(row["published_at"]),
                        })
                        ArticleStat.objects.update_or_create(publication=pub, stat_day=stat_day, defaults={
                            "read_count": row["read_count"], "share_count": row["share_count"],
                            "follow_count": row["follow_count"], "deliver_count": row["deliver_count"],
                            "read_completion": row["read_completion"],
                        })
                if not targets:
                    messages.warning(request, f"表格中没有 {target_day:%Y-%m-%d} 发布的文章（统计日 {stat_day:%Y-%m-%d} 往前七天）。")
                else:
                    messages.success(request, f"已导入 {len(targets)} 篇 {target_day:%Y-%m-%d} 发布的文章，请认领作者。")
                return redirect(f"{reverse('stats_claim')}?day={stat_day.isoformat()}")
    else:
        form = forms.StatsUploadForm(initial={"stat_day": timezone.localdate()})
    return screen(request, "stats_upload.html", "数据统计 · 上传", "stats", form=form)


@access("chief")
def stats_claim(request):
    """为指定统计日的推文认领作者，把「正式推文 ↔ 作者」关系沉淀到 Publication。

    - GET  列出该统计日的推文，作者下拉按作者表生成，候选稿件按目标发表日推荐。
    - POST 批量写回 author / claimed_by / claimed_at 及关联稿件；作者留空即视为
           非投稿推文，不写入作者，统计时天然被过滤。认领一次后同 sn 自动带出。
    """
    day = date_value(request.GET.get("day")) or timezone.localdate()
    items = list(ArticleStat.objects.filter(stat_day=day).select_related("publication", "publication__author")
                 .prefetch_related("publication__manuscripts").order_by("-publication__published_at", "-pk"))
    if request.method == "POST":
        with transaction.atomic():
            for item in items:
                pub = item.publication
                author_pk = request.POST.get(f"author_{pub.pk}", "").strip()
                manuscripts = [int(pk) for pk in request.POST.getlist(f"manuscripts_{pub.pk}") if pk.isdigit()]
                if author_pk.isdigit() and Author.objects.filter(pk=int(author_pk)).exists():
                    pub.author_id = int(author_pk)
                    pub.claimed_by = request.user
                    pub.claimed_at = timezone.now()
                else:
                    pub.author_id = None
                    pub.claimed_by = None
                    pub.claimed_at = None
                pub.save(update_fields=["author", "claimed_by", "claimed_at"])
                pub.manuscripts.set(manuscripts)
            audit(request.user, "认领推文作者", f"统计日 {day:%Y-%m-%d} · {len(items)} 篇")
        messages.success(request, "作者认领已保存。")
        return redirect(f"{reverse('stats_claim')}?day={day.isoformat()}")
    authors = Author.objects.filter(active=True).order_by("name", "pk")
    target_day = day - timedelta(days=7)
    candidates = list(Manuscript.objects.filter(state=Manuscript.State.PUBLISHED,
                      published_at__date__range=(target_day - timedelta(days=2), target_day + timedelta(days=2)))
                      .select_related("author", "channel").order_by("published_at", "pk"))
    for item in items:
        item.completion_pct = item.read_completion * 100
        item.linked_ids = set(item.publication.manuscripts.values_list("pk", flat=True))
    return screen(request, "stats_claim.html", "数据统计 · 认领作者", "stats",
                  items=items, authors=authors, candidates=candidates, day=day, target_day=target_day)


@access("chief")
def stats_report(request):
    """展示统计结果：按统计日 / 作者筛选，汇总篇数、阅读、关注与平均完读率。

    仅统计已认领作者的推文（排除 author 为空的非投稿推文），避免运营类推文拉高均值。
    完读率以百分比展示；带 export 参数时导出 CSV。
    """
    items = ArticleStat.objects.select_related("publication", "publication__author").exclude(publication__author__isnull=True)
    day = date_value(request.GET.get("day"))
    author_pk = request.GET.get("author", "").strip()
    if day:
        items = items.filter(stat_day=day)
    if author_pk.isdigit():
        items = items.filter(publication__author_id=int(author_pk))
    items = items.order_by("-stat_day", "publication__author__name", "-pk")
    for item in items:
        item.completion_pct = item.read_completion * 100
    totals = {
        "count": items.count(),
        "read": sum(i.read_count for i in items),
        "follow": sum(i.follow_count for i in items),
        "completion": (sum(i.read_completion for i in items) / items.count() * 100) if items.count() else 0,
    }
    if request.GET.get("export"):
        rows = [(i.stat_day.isoformat(), i.publication.author.name, i.publication.title,
                 i.publication.published_at.astimezone().strftime("%Y-%m-%d %H:%M") if i.publication.published_at else "",
                 i.read_count, i.follow_count, f"{i.read_completion * 100:.1f}%") for i in items]
        return reporting.download(f"article-stats-{day or 'all'}",
                                  ["统计日", "作者", "推文标题", "发表时间", "阅读人数", "阅读后关注人数", "完读率"], rows)
    days = ArticleStat.objects.order_by("-stat_day").values_list("stat_day", flat=True).distinct()[:30]
    return screen(request, "stats_report.html", "数据统计 · 结果", "stats",
                  items=items, totals=totals, days=days,
                  authors=Author.objects.filter(pk__in=ArticleStat.objects.exclude(publication__author__isnull=True)
                                               .values_list("publication__author_id", flat=True)).order_by("name"),
                  day=day, author_pk=author_pk)
