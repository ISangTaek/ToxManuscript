from uuid import uuid4
from datetime import date, datetime, time

from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .models import Account, Assignment, Manuscript, Slot
from .workflow import AVAILABLE, audit


def date_value(value, fallback=None):
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return fallback


def transition(request, work, action):
    state = Manuscript.State
    if action == "credit":
        if work.state == state.REVIEW:
            raise ValidationError("请先完成历史稿盘点。")
        pk = request.POST.get("assignment")
        previous = work.assignment_id
        work.assignment = get_object_or_404(Assignment, pk=pk, author=work.author,
            round__campaign__channel=work.channel) if pk else None
        reason = request.POST.get("credit_reason", "").strip()
        if not reason:
            raise ValidationError("请填写改记原因。")
        work.credit_locked = True
        work.save(update_fields=["assignment", "credit_locked"])
        audit(request.user, "调整交稿归期", f"{previous} → {work.assignment_id} · {reason}", work)
        return

    if action == "handover":
        if not request.user.can_manage:
            raise PermissionDenied
        if work.state not in (state.WORKING,):
            raise ValidationError("稿件当前不可交接。")
        editor = get_object_or_404(Account, is_active=True, pk=request.POST.get("editor"))
        audit(request.user, "交接排版", f"{work.editor} → {editor}", work)
        work.editor = editor
        work.claim_key = None
        work.save(update_fields=["editor", "claim_key"])
        return
    if action == "withdraw":
        if work.state != state.PUBLISHED or not work.claim_key or str(work.claim_key) != request.POST.get("key"):
            raise ValidationError("发表记录已变化，请刷新。")
        if not (request.user.can_manage or work.editor_id == request.user.pk):
            raise PermissionDenied
        audit(request.user, "撤回已发表", f"{work.published_at} · {work.editor} · {work.article_url}", work)
        work.state, work.editor, work.published_at = state.PENDING, None, None
        work.article_url, work.published_version, work.claim_key = "", None, None
        work.save()
        Slot.objects.filter(manuscript=work).update(manual=True)
        return
    if action == "restore":
        if not request.user.can_manage:
            raise PermissionDenied
        reason = request.POST.get("reason", "").strip()
        if work.state != state.PUBLISHED or not reason:
            raise ValidationError("请确认已发表状态并填写恢复原因。")
        audit(request.user, "撤销发表", f"{work.published_at or '旧文'} {work.article_url} · {reason}", work)
        Slot.objects.filter(manuscript=work).update(manuscript=None, manual=False)
        work.state, work.editor, work.published_at = state.PENDING, None, None
        work.article_url, work.published_version, work.claim_key = "", None, None
        work.save()
        return
    permitted = {
        "issue": AVAILABLE,
        "metadata": (state.PUBLISHED,),
        "release": (state.WORKING,),
        "revise": AVAILABLE + (state.REVIEW,), "publish": AVAILABLE + (state.REVIEW, state.REVISION),
        "approve": (state.REVIEW,),
    }
    if work.state not in permitted.get(action, ()):
        raise ValidationError("稿件状态已变化，请刷新后再操作。")
    if action == "release" and not (request.user.can_manage or work.editor_id == request.user.pk):
        raise PermissionDenied
    if action == "release":
        work.state, work.editor = state.PENDING, None
    elif action == "revise":
        work.revision_note = request.POST.get("note", "").strip()[:4000]
        if not work.revision_note:
            raise ValidationError("请填写修改意见。")
        work.state = state.REVISION
        Slot.objects.filter(manuscript=work).update(manuscript=None, manual=False)
    elif action == "approve":
        work.state = state.PENDING
    elif action in ("publish", "issue", "metadata"):
        from django.core.validators import URLValidator

        url = request.POST.get("article_url", "").strip()
        if url:
            URLValidator(schemes=["https", "http"])(url)
            if len(url) > 200:
                raise ValidationError("文章链接过长。")
        supplied_date = request.POST.get("published_day", "").strip()
        day = date_value(supplied_date)
        if supplied_date and day is None:
            raise ValidationError("请输入有效的实际发表日期。")
        if day and day > timezone.localdate():
            raise ValidationError("实际发表日期不能晚于今天。")
        slot = Slot.objects.filter(manuscript=work).first()
        if action == "issue":
            if not slot or slot.day > timezone.localdate() or request.POST.get("slot_id") != str(slot.pk):
                raise ValidationError("发布位已变化或尚未到期，请刷新日历。")
            day = slot.day
            work.claim_key = uuid4()
            work.editor = request.user
        if action == "metadata":
            if not request.user.can_manage:
                raise PermissionDenied
            if slot and slot.day != day and (not work.published_at or timezone.localdate(work.published_at) != day):
                raise ValidationError("本期发表日期由发布位决定，请保留原日期。")
            audit(request.user, "修改发表信息", f"{work.published_at} → {day} · {work.article_url} → {url}", work)
        work.article_url = url
        work.published_at = timezone.make_aware(datetime.combine(day, time(12))) if day else None
        work.published_version = work.current
        work.editor = work.editor or request.user
        work.state = state.PUBLISHED
        if action == "publish":
            Slot.objects.filter(manuscript=work).update(manuscript=None, manual=False)
        elif action == "metadata":
            work.save()
            return
    if action != "issue":
        work.claim_key = None
    work.save()
    audit(request.user, {"release": "退回待排版", "approve": "确认存稿",
                        "revise": "退回大修", "publish": "确认已发表", "issue": "确认本期已发表"}[action],
          work.revision_note if action == "revise" else "", work)


def can_claim_download(user, work):
    return work.state == Manuscript.State.PENDING or (
        work.state in (Manuscript.State.WORKING,)
        and (work.editor_id == user.pk or user.can_manage)
    )
