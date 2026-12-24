"""Pick one snapshot per publication before calculating any totals."""

from collections import defaultdict
from datetime import timedelta
from statistics import median

from django.db.models import DateField, OuterRef, Subquery
from django.db.models.functions import Cast, TruncDate
from django.utils import timezone

from .models import ArticleStat, Author, Channel, Publication, System
from .publishing import date_value
from .reporting import download

WEEK = timedelta(days=7)


def activation():
    config = System.current()
    if not config.stats_start:
        System.objects.filter(pk=config.pk, stats_start=None).update(stats_start=timezone.localdate())
        config.refresh_from_db()
    return config


def status(pub, today, start):
    if not pub.published_at:
        return "日期待核实"
    due = timezone.localdate(pub.published_at) + WEEK
    if due > today:
        return "未满七天"
    if due == today:
        return "今日待采集"
    return "历史未采集" if due < start else "缺失七日数据"


def summary(rows):
    reads = [r.read_count for r in rows]
    deliveries = {}
    for r in rows:
        p = r.publication
        key = p.biz, p.mid or p.sn
        if key not in deliveries or deliveries[key].stat_day < r.stat_day:
            deliveries[key] = r
    return dict(
        count=len(rows),
        read=sum(reads),
        share=sum(r.share_count for r in rows),
        follow=sum(r.follow_count for r in rows),
        deliveries=sum(r.deliver_count for r in deliveries.values()),
        mean=sum(reads) / len(rows) if rows else None,
        peak=max(reads, default=None),
        median=median(reads) if reads else None,
        completion=sum(r.read_completion for r in rows) * 100 / len(rows) if rows else None,
    )


def report(params):
    today = timezone.localdate()
    latest = params.get("mode") == "latest"
    cutoff = min(date_value(params.get("until")) or today, today)
    start = activation().stats_start
    pubs = Publication.objects.select_related("author", "channel", "claimed_by")
    pubs = pubs.exclude(published_at__date__gt=cutoff)
    for key, field in (("author", "author_id"), ("channel", "channel_id"), ("position", "idx")):
        value = params.get(key, "")
        if value.isdecimal() and len(value) < 10:
            pubs = pubs.filter(**{field: int(value)})
    for key, field in (("start", "gte"), ("end", "lte")):
        if day := date_value(params.get(key)):
            pubs = pubs.filter(**{"published_at__date__" + field: day})
    if params.get("q"):
        pubs = pubs.filter(title__icontains=params["q"].strip()[:250])
    pool = ArticleStat.objects.filter(
        publication=OuterRef("pk"), stat_day__lte=cutoff, batch__isnull=False
    )
    if not latest:
        pool = pool.filter(stat_day=Cast(TruncDate("publication__published_at") + WEEK, DateField()))
    pubs = pubs.annotate(chosen=Subquery(pool.order_by("-stat_day").values("pk")[:1]))
    pubs = list(pubs.order_by("-published_at", "idx"))
    selected = ArticleStat.objects.in_bulk([p.chosen for p in pubs if p.chosen])
    rows, gaps = [], []
    groups = defaultdict(list)
    by_day = defaultdict(list)
    authors = {}
    for p in pubs:
        if p.claim_status == "excluded" and params.get("hide_excluded") == "1":
            continue
        claimed = p.claim_status == "claimed" and p.author_id
        if claimed:
            authors.setdefault(p.author_id, dict(person=p.author, published=0, missing=0))
            authors[p.author_id]["published"] += 1
        if not p.chosen:
            p.issue = status(p, cutoff, start) if not latest else "无有效快照"
            if p.claim_status != "excluded":
                gaps.append(p)
                if claimed and p.issue in ("缺失七日数据", "历史未采集", "无有效快照"):
                    authors[p.author_id]["missing"] += 1
            continue
        if not latest and not claimed:
            continue
        row = selected[p.chosen]
        row.publication = p
        row.completion_pct = row.read_completion * 100
        row.delivery_pct = row.deliver_completion * 100 if row.deliver_completion is not None else None
        rows.append(row)
        if p.published_at:
            by_day[timezone.localdate(p.published_at)].append(row)
        if claimed:
            groups[p.author_id].append(row)
    for pk, a in authors.items():
        group = groups[pk]
        a.update(
            summary(group),
            name=a["person"].name,
            first=sum(i.publication.idx == 1 for i in group),
            second=sum(i.publication.idx == 2 for i in group),
        )
    ranks = sorted(authors.values(), key=lambda a: (-a["read"], a["person"].pk))
    daily = [dict(day=d, label=d.strftime("%m-%d"), **summary(by_day[d])) for d in sorted(by_day)[-12:]]
    for entries, key in ((daily, "height"), (ranks, "width")):
        top = max((x["read"] for x in entries), default=0) or 1
        for x in entries:
            x[key] = round(x["read"] * 100 / top, 1)
    return dict(
        latest=latest,
        mode_name="最新累计" if latest else "七日统计",
        cutoff=cutoff,
        rows=rows,
        totals=summary(rows),
        gaps=gaps,
        daily=daily,
        authors=ranks,
        pending=sum(p.claim_status == "pending" for p in pubs),
        excluded=sum(p.claim_status == "excluded" for p in pubs),
        missing=sum(p.issue == "缺失七日数据" for p in gaps),
        channels=Channel.objects.all(),
        people=Author.objects.filter(publications__stats_archived=False).distinct(),
        positions=Publication.objects.order_by("idx").values_list("idx", flat=True).distinct(),
    )


def export(data, authors=False):
    if authors:
        return download(
            "author-contributions",
            [
                "口径",
                "作者",
                "笔名",
                "已发表",
                "有效篇数",
                "缺失",
                "阅读合计",
                "篇均阅读",
                "中位数",
                "最高",
                "分享",
                "关注",
                "篇均完读率",
                "头条",
                "次条",
            ],
            [
                (
                    data["mode_name"],
                    a["name"],
                    a["person"].pen,
                    a["published"],
                    a["count"],
                    a["missing"],
                    a["read"] if a["count"] else None,
                    a["mean"],
                    a["median"],
                    a["peak"],
                    a["share"] if a["count"] else None,
                    a["follow"] if a["count"] else None,
                    f"{a['completion']:.1f}%" if a["count"] else "",
                    a["first"],
                    a["second"],
                )
                for a in data["authors"]
            ],
        )
    rows = []
    for r in data["rows"]:
        p = r.publication
        rows.append(
            (
                data["mode_name"],
                r.stat_day,
                p.author.name if p.author else p.get_claim_status_display(),
                p.channel.name if p.channel else "",
                p.title,
                timezone.localtime(p.published_at).strftime("%Y-%m-%d %H:%M") if p.published_at else "",
                p.mid,
                p.idx,
                r.read_count,
                r.share_count,
                r.follow_count,
                r.deliver_count,
                f"{r.delivery_pct:.1f}%" if r.delivery_pct is not None else "",
                f"{r.completion_pct:.1f}%",
            )
        )
    return download(
        "article-stats",
        [
            "口径",
            "采集日",
            "作者",
            "栏目",
            "标题",
            "发表时间（北京）",
            "群发批次",
            "位置",
            "阅读人数",
            "分享人数",
            "阅读后关注",
            "送达人数",
            "送达完成率",
            "阅读完成率",
        ],
        rows,
    )
