from datetime import date, datetime, time, timedelta
from hashlib import sha256

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import stats_matching as matching
from .models import Account, ArticleStat, Publication, StatsImportBatch
from .stats_import import HEADERS, METRICS, parse_xls
from .stats_reporting import WEEK
from .workflow import audit, desk_lock

SALT = "daily-stats-v1"


class Conflict(ValidationError):
    pass


def authorize(actor):
    current = Account.objects.get(pk=actor.pk)
    if not current.can_upload_stats:
        raise PermissionDenied


def plan(data):
    day = date.fromisoformat(data["day"])
    due = day - WEEK
    rows = data["rows"]
    biz = rows[0]["biz"]
    if Publication.objects.exclude(biz="").exclude(biz=biz).exists():
        raise ValidationError("文件与系统已登记的公众号不一致。")
    other = StatsImportBatch.objects.filter(digest=data["digest"]).exclude(day=day).exists()
    existing = Publication.objects.in_bulk([r["sn"] for r in rows], field_name="sn")
    snapshots = {
        s.publication_id: s
        for s in ArticleStat.objects.filter(stat_day=day, publication__in=existing.values())
    }
    newest = dict(
        ArticleStat.objects.filter(publication__in=existing.values())
        .order_by()
        .values("publication_id")
        .annotate(last=Max("stat_day"))
        .values_list("publication_id", "last")
    )
    new = corrected = unchanged = seven = 0
    before, changes, writes = [], [], []
    for row in rows:
        pub = existing.get(row["sn"])
        stamp = timezone.make_aware(datetime.fromisoformat(row["published_at"]))
        attrs = {k: row[k] for k in ("sn", "mid", "idx", "title", "url", "biz")}
        attrs["published_at"] = stamp
        seven += stamp.date() == due
        metrics = {k: row[k] for k in METRICS}
        if pub and (
            (pub.published_at and timezone.localdate(pub.published_at) != stamp.date())
            or (pub.mid and (pub.mid != row["mid"] or pub.idx != row["idx"]))
        ):
            raise ValidationError(f"文章标识与原发表日期或批次冲突，请核实《{pub.title}》。")
        if not pub:
            new += 1
            pub = Publication(**attrs)
        old = snapshots.get(pub.pk)
        update_meta = newest.get(pub.pk, day) <= day
        before.append(
            [
                pub.pk,
                pub.title,
                pub.url,
                str(pub.published_at),
                update_meta,
                old.batch_id if old else None,
                [getattr(old, k) for k in METRICS] if old else None,
            ]
        )
        diff = []
        if old:
            diff = [
                f"{HEADERS[k]} {getattr(old, k)} → {val}"
                for k, val in metrics.items()
                if getattr(old, k) != val
            ]
            if not old.batch_id:
                diff.append("复核旧版数据来源")
        if update_meta and pub.pk:
            for k, label in (("title", "标题"), ("published_at", "发表时间"), ("url", "链接")):
                if getattr(pub, k) != attrs[k]:
                    diff.append(f"{label} {getattr(pub, k)} → {attrs[k]}")
        if diff:
            changes.append(dict(title=row["title"], diff=diff))
        if old:
            corrected += bool(diff)
            unchanged += not diff
        writes.append((pub, attrs, update_meta, metrics))
    missing = list(
        Publication.objects.filter(published_at__date=due)
        .exclude(sn__in=[r["sn"] for r in rows])
        .order_by("pk")
        .values_list("title", flat=True)
    )
    summary = dict(
        articles=[r["sn"] for r in rows],
        total=len(rows) + len(data["errors"]),
        valid=len(rows),
        new=new,
        seven=seven,
        corrected=corrected,
        unchanged=unchanged,
        added=len(rows) - corrected - unchanged,
        changes=changes,
        errors=data["errors"],
        missing=missing,
        reused=other,
    )
    for pub, attrs, update_meta, _ in writes:
        if update_meta:
            for key, value in attrs.items():
                setattr(pub, key, value)
    decisions = matching.decide_many([w[0] for w in writes]) if data.get("auto_match") else {}
    if late_count := data.get("late_count"):
        summary["late_count"] = late_count
    if data.get("report_end"):
        summary["report_end"] = data["report_end"]
    if decisions:
        summary["matches"] = matching.summary(decisions)
    return summary, writes, sha256(repr([before, summary, decisions]).encode()).hexdigest(), decisions


def preview(actor, cleaned):
    file = cleaned["file"]
    day, clock = cleaned["stat_day"], cleaned["collected_time"]
    raw = file.read()
    digest = sha256(raw).hexdigest()
    if StatsImportBatch.objects.filter(day=day, digest=digest).exists():
        raise ValidationError("该文件在这一天已成功导入，无需重复操作。")
    late = []
    rows, errors = parse_xls(raw, day, clock, late_rows=late)
    data = dict(
        late_count=len(late),
        report_end=(day - timedelta(days=1)).isoformat()
        if cleaned.get("day_basis") == "next"
        else None,
        auto_match=cleaned.get("auto_match", True),
        actor=actor.pk,
        day=day.isoformat(),
        clock=clock.isoformat() if clock else None,
        filename=file.name,
        digest=digest,
        rows=rows,
        errors=errors,
    )
    summary, _, checksum, decisions = plan(data)
    data["checksum"] = checksum
    ticket = signing.dumps(data, salt=SALT, compress=True)
    if len(ticket) > 2400000:
        raise ValidationError("预览过大，请分段导出后再上传。")
    return dict(
        summary=summary,
        predictions=[d for d in decisions.values() if d["kind"] == "auto"],
        ticket=ticket,
        day=day,
        due=day - WEEK,
        filename=file.name,
        first=min(r["published_at"][:10] for r in rows),
        last=max(r["published_at"][:10] for r in rows),
    )


@transaction.atomic
def commit(actor, ticket, accepted):
    try:
        data = signing.loads(ticket, salt=SALT, max_age=900)
    except signing.BadSignature:
        raise Conflict("预览无效或已超过 15 分钟，请重新上传。")
    if data["actor"] != actor.pk:
        raise PermissionDenied
    desk_lock()
    authorize(actor)
    day = date.fromisoformat(data["day"])
    saved = StatsImportBatch.objects.filter(day=day, digest=data["digest"]).first()
    if saved:
        return saved, False
    summary, writes, checksum, decisions = plan(data)
    if checksum != data["checksum"]:
        raise Conflict("预览后数据已发生变化，请重新上传并核对差异。")
    if any(summary[k] for k in ("reused", "changes", "errors", "missing")) and not accepted:
        raise ValidationError("请先确认差异、异常行和日期。")
    batch = StatsImportBatch.objects.create(
        day=day,
        actor=actor,
        filename=data["filename"],
        digest=data["digest"],
        collected_time=time.fromisoformat(data["clock"]) if data["clock"] else None,
        summary=summary,
    )
    for pub, attrs, update_meta, metrics in writes:
        if not pub.pk:
            pub.save()
        elif update_meta:
            for key, val in attrs.items():
                setattr(pub, key, val)
            pub.save(update_fields=list(attrs))
        elif not pub.biz:
            pub.biz = attrs["biz"]
            pub.save(update_fields=["biz"])
        if decisions:
            matching.apply(pub, decisions[pub.sn], actor)
        ArticleStat.objects.update_or_create(
            publication=pub, stat_day=day, defaults=dict(metrics, batch=batch)
        )
    audit(
        actor,
        "导入推文统计",
        f"统计批次 #{batch.pk} · {day} · {batch.filename} · 有效 {summary['valid']} 篇 · 修正 {summary['corrected']} 篇",
    )
    return batch, True
