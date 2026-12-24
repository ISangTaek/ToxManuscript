from calendar import monthrange
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q, Min
from django.utils import timezone

from .models import Assignment, Audit, Campaign, Channel, Manuscript, Round, Slot, System, Version

AVAILABLE = (Manuscript.State.PENDING, Manuscript.State.WORKING)


def audit(actor, action, detail="", manuscript=None):
    Audit.objects.create(actor=actor, action=action, detail=detail, manuscript=manuscript)


def desk_lock():
    System.current()
    return System.objects.select_for_update().get(pk=1)


def round_end(start, cadence, monthly_day):
    if cadence != Campaign.Cadence.MONTH:
        return start + timedelta(days=6 if cadence == Campaign.Cadence.WEEK else 13)
    end = start.replace(day=min(monthly_day, monthrange(start.year, start.month)[1]))
    if end < start:
        next_month = start.replace(day=28) + timedelta(days=4)
        end = next_month.replace(day=min(monthly_day, monthrange(next_month.year, next_month.month)[1]))
    return end


def campaign_authors(campaign):
    members = campaign.authors.all()
    if campaign.group_id:
        members = campaign.group.authors.all()
    return members.filter(active=True)


def rotation(members, size, index):
    people = list(members.order_by("pk"))
    if not size or len(people) <= size:
        return people
    return [people[(index * size + i) % len(people)] for i in range(size)]


def advance_campaign(campaign, today=None):
    today = today or timezone.localdate()
    latest = campaign.rounds.order_by("-start").first()
    if latest and not campaign.continuous:
        return
    start = latest.end + timedelta(days=1) if latest else campaign.start
    while latest is None or start <= today:
        end = round_end(start, campaign.cadence, campaign.monthly_day)
        people = rotation(campaign_authors(campaign), campaign.rotation_size, campaign.rounds.count())
        overlap = Assignment.objects.filter(
            author__in=people, round__campaign__channel=campaign.channel,
            round__start__lte=end, round__end__gte=start,
        ).exists()
        if overlap:
            raise ValidationError("该栏目已有同一作者在重叠日期内的征稿任务。")
        latest = Round.objects.create(campaign=campaign, start=start, end=end)
        Assignment.objects.bulk_create([
            Assignment(round=latest, author=person, due=end, quota=campaign.quota) for person in people
        ])
        for work in candidates(campaign.channel, people, start, end):
            work.assignment = latest.assignments.get(author_id=work.author_id)
            work.save(update_fields=["assignment"])
            audit(None, "匹配征稿轮次", f"{start} 至 {end}", work)
        if not campaign.continuous:
            break
        start = end + timedelta(days=1)


def candidates(channel, people, start, end):
    return Manuscript.objects.filter(
        assignment__isnull=True, credit_locked=False, author__in=people, channel=channel,
        first_received__date__range=(start,end), versions__number=1,
        versions__attachment__incoming__historical=False,
    ).exclude(state=Manuscript.State.PUBLISHED).exclude(audit__action="调整交稿归期")


def match_assignment(author, channel, received):
    day = timezone.localtime(received).date()
    return Assignment.objects.filter(author=author, round__campaign__channel=channel, round__campaign__active=True,
                                     round__start__lte=day, round__end__gte=day).first()


def assignments():
    return Assignment.objects.select_related("round__campaign__channel", "author").annotate(
        submitted=Count("manuscripts", filter=~Q(manuscripts__state="review")),
        on_time=Count("manuscripts", filter=~Q(manuscripts__state="review") & Q(manuscripts__first_received__date__lte=F("due"))),
    ).order_by("due", "round__campaign__channel__order", "author__name")


def marked_past_slots(channel, today):
    # Keep a missed occupied slot visible for review and publication, but do not
    # count it as upcoming inventory. A chief can move it out of the past.
    return Slot.objects.filter(channel=channel, day__lt=today, manuscript__isnull=False)


def target_limit(today):
    return today + timedelta(days=13 - today.weekday())


def ensure_slots(channel, today, days):
    existing = set(Slot.objects.filter(channel=channel, day__gte=today, temporary=False).values_list("day", flat=True))
    Slot.objects.bulk_create([
        Slot(channel=channel, day=day) for n in range(days)
        if (day := today + timedelta(days=n)).weekday() in channel.weekdays and day not in existing
    ], ignore_conflicts=True)


def future_slots(channel, today, queue_size=0, target=None):
    horizon = max(56, channel.alert_days + 8, 7 * ((queue_size // max(1, len(channel.weekdays))) + 3))
    if target:
        horizon = max(horizon, (target - today).days + 56)
    ensure_slots(channel, today, horizon)
    return list(Slot.objects.filter(channel=channel, day__gte=today, temporary=False, vacancy="").exclude(
        manuscript__state=Manuscript.State.PUBLISHED
    ).select_related("manuscript__editor").order_by("day"))


def apply_slots(slots, planned):
    changed = [slot for slot in slots if (slot.manuscript_id, slot.manual) != planned[slot.pk]]
    if changed:
        touched = set()
        for slot in changed:
            for wid in (slot.manuscript_id, planned[slot.pk][0]):
                if wid:
                    touched.add(wid)
            slot.revision += 1
        Manuscript.objects.filter(pk__in=touched, state__in=AVAILABLE).update(
            claim_key=None, schedule_revision=F("schedule_revision") + 1)
        Slot.objects.filter(pk__in=[slot.pk for slot in changed]).update(manuscript=None, manual=False)
        for slot in changed:
            slot.manuscript_id, slot.manual = planned[slot.pk]
        Slot.objects.bulk_update(changed, ["manuscript", "manual", "revision"])
    return bool(changed)


def refresh_channel(channel, system, actor=None):
    today = timezone.localdate()
    # Explicit placements, held gaps and exceptional dates survive frequency edits.
    valid_days = set(channel.weekdays)
    regular = Slot.objects.filter(channel=channel, day__gte=today, extra=False, temporary=False, vacancy="", manual=False).exclude(
        manuscript__state=Manuscript.State.PUBLISHED
    )
    obsolete = [pk for pk, day in regular.values_list("pk", "day") if day.weekday() not in valid_days]
    if obsolete:
        Slot.objects.filter(pk__in=obsolete).delete()
    manuscripts = list(Manuscript.objects.filter(channel=channel, state__in=AVAILABLE)
                       .exclude(slot__in=marked_past_slots(channel, today)).exclude(slot__temporary=True).order_by("queue_time", "pk"))
    slots = future_slots(channel, today, len(manuscripts))
    plan = schedule(slots, [work.pk for work in manuscripts])
    changes = describe_plan(slots, plan) if any(s.manuscript_id != plan[s.pk][0] for s in slots) else []
    if apply_slots(slots, plan) or obsolete:
        for change in changes:
            Audit.objects.create(actor=actor, action="自动排期", manuscript_id=change["id"],
                                 detail=f"{change['before'] or '候排'} → {change['after'] or '候排'}")
        system.calendar_version += 1
        system.save(update_fields=["calendar_version"])


def schedule(slots, ordered_ids):
    """Manual positions are anchors. Refill all other dates in receipt order."""
    dates = [slot.pk for slot in slots]
    valid = set(ordered_ids)
    anchors = {s.pk: s.manuscript_id for s in slots if s.manual and s.manuscript_id in valid}
    fixed = set(anchors.values())
    queue = iter(pk for pk in ordered_ids if pk not in fixed)
    return {pk: (anchors[pk], True) if pk in anchors else (next(queue, None), False)
            for pk in dates}


def describe_plan(slots, plan):
    before = {slot.manuscript_id: slot.day for slot in slots if slot.manuscript_id}
    after = {wid: slot.day for slot in slots if (wid := plan[slot.pk][0])}
    works = Manuscript.objects.filter(pk__in=set(before) | set(after)).select_related("editor")
    return [{"id": work.pk, "title": work.display_title, "editor": work.editor.label if work.editor else "未认领",
             "before": before.get(work.pk), "after": after.get(work.pk)}
            for work in works if before.get(work.pk) != after.get(work.pk)]


def file_manuscript(incoming, attachment, author, channel, title, actor, system, revision=None, *, review=False):
    if not attachment.is_word or attachment.incoming_id != incoming.pk:
        raise ValidationError("请选择此邮件内的 Word 附件。")
    from .cloud_attachments import validate_attachment
    validate_attachment(attachment)
    if Version.objects.filter(attachment=attachment).exists():
        raise ValidationError("该附件已经登记。")
    if revision:
        if ((revision.author_id, revision.channel_id) != (author.pk, channel.pk)
                or revision.state != Manuscript.State.REVISION):
            raise ValidationError("只有同一作者、同一栏目待大修的稿件可以接收这一修订。")
        work = revision
        work.state = Manuscript.State.PENDING
        work.queue_time = incoming.received
        work.editor = None
        work.save(update_fields=["state", "queue_time", "editor"])
        number = (work.versions.first().number if work.versions.exists() else 0) + 1
    else:
        work = Manuscript.objects.create(title=title, author=author, channel=channel,
            first_received=incoming.received, queue_time=incoming.received,
            assignment=None if incoming.historical else match_assignment(author, channel, incoming.received),
            state=Manuscript.State.REVIEW if incoming.historical or review else Manuscript.State.PENDING)
        number = 1
    version = Version.objects.create(manuscript=work, attachment=attachment, number=number)
    if system.auto_titles:
        from .word_titles import Directory, populate
        populate(version, Directory())
    audit(actor, "登记返修" if revision else "登记投稿", f"{incoming.subject} · 第 {number} 版", work)
    if work.state == Manuscript.State.PENDING:
        refresh_channel(channel, system)
    return work


def stock_rows(today):
    active = Manuscript.objects.filter(state__in=AVAILABLE)
    unavailable = {r["channel_id"]: r for r in Manuscript.objects.filter(
        state__in=("cooling", "withdrawn")).values("channel_id").annotate(
        cooling=Count("pk", filter=Q(state="cooling")),
        withdrawn=Count("pk", filter=Q(state="withdrawn"))).order_by()}
    grouped = active.values("channel_id").annotate(
        scheduled=Count("id", filter=Q(slot__day__gte=today)),
        free=Count("id", filter=Q(slot__isnull=True)),
        expired=Count("id", filter=Q(slot__day__lt=today)),
        unready=Count("id", filter=Q(slot__day=today, state__in=AVAILABLE[:2])),
    ).order_by()
    counts = {r["channel_id"]: r for r in grouped}
    regular = Slot.objects.filter(day__gte=today, temporary=False).exclude(vacancy="skip")
    vacancies = dict(regular.filter(manuscript__isnull=True, vacancy="")
                     .values("channel_id").annotate(first=Min("day")).order_by().values_list("channel_id","first"))
    coverage = {row["channel_id"]: row for row in regular.filter(
        day__lt=today+timedelta(days=28)
    ).values("channel_id").annotate(n=Count("id"), filled=Count("manuscript")).order_by()}
    extras = {row["channel_id"]: row for row in Slot.objects.filter(
        day__gte=today, day__lt=today+timedelta(days=28)
    ).values("channel_id").annotate(
        natural=Count("id", filter=Q(vacancy="", temporary=False, manuscript__isnull=True)),
        held=Count("id", filter=Q(vacancy="held")),
        skipped=Count("id", filter=Q(vacancy="skip")),
        temp_used=Count("id", filter=Q(temporary=True, manuscript__isnull=False)),
        empty_temp=Count("id", filter=Q(temporary=True, manuscript__isnull=True)),
    ).order_by()}
    result = []
    for channel in Channel.objects.all():
        values = counts.get(channel.pk, dict(scheduled=0, free=0, expired=0, unready=0))
        day = vacancies.get(channel.pk)
        result.append(dict(values, unavailable=unavailable.get(channel.pk), extras=extras.get(channel.pk), coverage=coverage.get(channel.pk), channel=channel, total=values["scheduled"] + values["free"],
                           opening={"day": day} if day else None,
                           warning=day is not None and (day - today).days < channel.alert_days))
    return result
