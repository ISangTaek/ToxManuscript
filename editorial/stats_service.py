from datetime import date, datetime, timedelta
from hashlib import sha256

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import stats_matching as matching
from .models import Account, ArticleStat, Publication, StatsArchive, StatsImportBatch
from .stats_import import HEADERS, METRICS, parse_xls
from .stats_reporting import WEEK
from .workflow import audit, desk_lock

SALT = "daily-stats-v2"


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
    other = (
        StatsImportBatch.objects.filter(revoked_at=None, digest=data["digest"])
        .exclude(day=day)
        .exists()
    )
    existing = Publication.all_objects.in_bulk([r["sn"] for r in rows], field_name="sn")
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
        .exclude(claim_status="excluded")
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
    if data.get("date_notice"):
        summary["date_notice"] = data["date_notice"]
    if decisions:
        summary["matches"] = matching.summary(decisions)
    return summary, writes, sha256(repr([before, summary, decisions]).encode()).hexdigest(), decisions


def preview(actor, cleaned):
    file = cleaned["file"]
    day = cleaned["stat_day"]
    raw = file.read()
    digest = sha256(raw).hexdigest()
    if StatsImportBatch.objects.filter(revoked_at=None, day=day, digest=digest).exists():
        raise ValidationError("该文件在这一天已成功导入，无需重复操作。")
    late = []
    rows, errors = parse_xls(raw, day, late_rows=late)
    if late and cleaned.get("bulk"):
        raise ValidationError(
            f"表内最晚发表日期 {max(t.date() for _, t in late)} 晚于所选统计日期 {day}，请选择正确日期。"
        )
    data = dict(
        date_notice=cleaned.get("date_notice", ""),
        late_count=len(late),
        auto_match=cleaned.get("auto_match", True),
        actor=actor.pk,
        day=day.isoformat(),
        filename=file.name,
        digest=digest,
        rows=rows,
        errors=errors,
    )
    summary, _, checksum, decisions = plan(data)
    data["checksum"] = checksum
    StatsArchive.objects.filter(batch=None, created__lt=timezone.now() - timedelta(minutes=20)).delete()
    draft = StatsArchive.objects.create(payload=raw)
    data["draft"] = draft.pk
    draft.journal = data
    draft.save(update_fields=["journal"])
    ticket = signing.dumps(
        {"draft": draft.pk, "actor": actor.pk, "day": data["day"], "digest": digest}, salt=SALT
    )

    return dict(
        summary=summary,
        predictions=[d for d in decisions.values() if d["kind"] == "auto"],
        ticket=ticket,
        digest=digest,
        day=day,
        due=day - WEEK,
        filename=file.name,
        first=min(r["published_at"][:10] for r in rows),
        last=max(r["published_at"][:10] for r in rows),
    )


@transaction.atomic
def commit(actor, ticket, accepted, *, check_only=False, grouped=False):
    try:
        data = signing.loads(ticket, salt=SALT, max_age=900)
    except signing.BadSignature:
        raise Conflict("预览无效或已超过 15 分钟，请重新上传。")
    if data["actor"] != actor.pk:
        raise PermissionDenied
    desk_lock()
    authorize(actor)
    day = date.fromisoformat(data["day"])
    saved = StatsImportBatch.objects.filter(revoked_at=None, day=day, digest=data["digest"]).first()
    if saved:
        return saved, False
    draft = StatsArchive.objects.select_for_update().filter(pk=data["draft"], batch=None).first()
    if not draft or sha256(bytes(draft.payload)).hexdigest() != data["digest"]:
        raise Conflict("预览已使用或失效，请重新上传。")
    data = draft.journal
    summary, writes, checksum, decisions = plan(data)
    if not grouped and checksum != data["checksum"]:
        raise Conflict("预览后数据已发生变化，请重新上传并核对差异。")
    if (
        summary.get("date_notice")
        or any(summary[k] for k in ("reused", "changes", "errors", "missing"))
    ) and not accepted:
        raise ValidationError("请先确认差异、异常行和日期。")
    if check_only:
        return data, True
    batch = StatsImportBatch.objects.create(
        day=day,
        actor=actor,
        filename=data["filename"],
        digest=data["digest"],
        summary=summary,
    )
    previous = {p.pk: p for p in Publication.all_objects.filter(sn__in=summary["articles"])}
    prior = {
        r.publication_id: r
        for r in ArticleStat.objects.filter(stat_day=day, publication_id__in=previous)
    }
    journal = {}
    snapshots = []
    for pub, attrs, update_meta, metrics in writes:
        old = prior.get(pub.pk)
        journal[pub.sn] = dict(
            previous=(
                {**{k: getattr(old, k) for k in METRICS}, "batch_id": old.batch_id} if old else None
            ),
            before=metadata(previous.get(pub.pk)),
            after={
                "title": attrs["title"],
                "url": attrs["url"],
                "published_at": attrs["published_at"].isoformat(),
            },
        )
        if pub.stats_archived:
            pub.stats_archived = False
            pub.save(update_fields=["stats_archived"])
        if not pub.pk:
            pub.save()
        elif update_meta and any(getattr(previous[pub.pk], k) != v for k, v in attrs.items()):
            pub.save(update_fields=list(attrs))
        elif not pub.biz:
            pub.biz = attrs["biz"]
            pub.save(update_fields=["biz"])
        if decisions and not grouped:
            matching.apply(pub, decisions[pub.sn], actor)
        snapshots.append(ArticleStat(publication=pub, stat_day=day, batch=batch, **metrics))
    ArticleStat.objects.bulk_create(
        snapshots,
        update_conflicts=True,
        unique_fields=["publication", "stat_day"],
        update_fields=[*METRICS, "batch"],
        batch_size=500,
    )
    draft.batch = batch
    draft.journal = journal
    draft.save(update_fields=["batch", "journal"])
    audit(
        actor,
        "导入推文统计",
        f"统计批次 #{batch.pk} · {day} · {batch.filename} · 有效 {summary['valid']} 篇 · 修正 {summary['corrected']} 篇",
    )
    return batch, True


def metadata(pub):
    if not pub:
        return None
    return {
        "title": pub.title,
        "url": pub.url,
        "published_at": pub.published_at.isoformat() if pub.published_at else None,
    }


def can_revoke(actor, batch):
    return actor.can_manage or actor.pk == batch.actor_id


def impact(batch):
    if batch.revoked_at:
        raise Conflict("这个批次已经撤销。")
    if StatsImportBatch.objects.filter(day=batch.day, revoked_at=None, pk__gt=batch.pk).exists():
        raise Conflict("同日还有后续批次，请先从该日最后一批开始撤销。")
    journal = StatsArchive.objects.filter(batch=batch).values_list("journal", flat=True).first()
    if not batch.summary.get("valid") or (
        journal is None and batch.summary.get("added") != batch.summary.get("valid")
    ):
        raise Conflict("旧批次缺少覆盖前记录，请直接上传正确报表修正。")
    rows = list(batch.snapshots.select_related("publication"))
    if len(rows) != batch.summary["valid"] or (
        journal is not None and {r.publication.sn for r in rows} != set(journal)
    ):
        raise Conflict("当前数据与批次不符，已阻止撤销。")
    return rows, journal or {}


@transaction.atomic
def revoke(actor, pk):
    desk_lock()
    authorize(actor)
    batch = StatsImportBatch.objects.select_for_update().get(pk=pk)
    if not can_revoke(Account.objects.get(pk=actor.pk), batch):
        raise PermissionDenied
    rows, journal = impact(batch)
    sources = {}
    for row in rows:
        p = row.publication
        entry = journal.get(p.sn, {})
        if old := entry.get("previous"):
            ArticleStat.objects.filter(pk=row.pk).update(**old)
        else:
            row.delete()
        latest = p.stats.order_by("-stat_day").first()
        if latest is None:
            p.stats_archived = True
            p.save(update_fields=["stats_archived"])
        elif latest.stat_day <= batch.day:
            restored = None
            if latest.batch_id:
                if latest.batch_id not in sources:
                    sources[latest.batch_id] = (
                        StatsArchive.objects.filter(batch_id=latest.batch_id)
                        .values_list("journal", flat=True)
                        .first()
                    )
                source = sources[latest.batch_id]
                if source:
                    restored = source.get(p.sn, {}).get("after")
            restored = restored or entry.get("before")
            if restored:
                Publication.objects.filter(pk=p.pk).update(**restored)
    batch.revoked_at = timezone.now()
    batch.revoked_by = actor
    batch.save(update_fields=["revoked_at", "revoked_by"])
    audit(actor, "撤销推文统计", f"批次 #{pk} · {batch.day} · {len(rows)} 篇 · {batch.filename}")
    return batch


@transaction.atomic
def commit_many(actor, tickets, accepted):
    if not 1 <= len(tickets) <= 31:
        raise ValidationError("每批可选 1 至 31 份文件。")
    if len(tickets) == 1:
        return [commit(actor, tickets[0], accepted)]
    staged = []
    saved = []
    desk_lock()
    for ticket in tickets:
        data, new = commit(actor, ticket, accepted, check_only=True)
        if new:
            staged.append((data, ticket))
        else:
            saved.append((data, False))
    if len({d["day"] for d, _ in staged}) != len(staged):
        raise ValidationError("每个统计日只可勾选一份文件。")
    if len({d["digest"] for d, _ in staged}) != len(staged):
        raise ValidationError("所选文件中存在内容完全相同的文件，请分别核实。")
    if len({d["rows"][0]["biz"] for d, _ in staged}) > 1:
        raise ValidationError("所选文件来自不同公众号。")
    selected = {}
    for data, ticket in sorted(staged, key=lambda item: item[0]["day"]):
        batch, new = commit(actor, ticket, accepted, grouped=True)
        saved.append((batch, new))
        if data["auto_match"]:
            for sn in batch.summary["articles"]:
                selected.setdefault(sn, batch)
    if selected:
        pubs = Publication.objects.in_bulk(list(selected), field_name="sn")
        decisions = matching.decide_many(list(pubs.values()))
        for sn, info in decisions.items():
            matching.apply(pubs[sn], info, actor)
        for batch, new in saved:
            if new and batch.summary.get("matches"):
                batch.summary["matches"] = matching.summary(
                    {
                        sn: decisions[sn] if selected[sn] == batch else {"kind": "keep"}
                        for sn in batch.summary["articles"]
                    }
                )
                batch.save(update_fields=["summary"])
    return saved
