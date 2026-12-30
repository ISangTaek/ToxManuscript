"""Monthly and annual award evaluation (pure calculation, request-independent)."""

from collections import defaultdict
from datetime import date, timedelta
from statistics import mean

from django.utils import timezone

from .models import ArticleStat, Publication

WEEK = timedelta(days=7)

MONTH_GROUPS = (
    ("analysis", "论文解析"),
    ("column", "专栏"),
    ("brief", "论文速读"),
)

ANNUAL_AWARDS = (
    ("traffic", "流量王者", "全年参评推文平均阅读人数"),
    ("follow", "吸粉大师", "全年参评推文累计阅读后关注"),
    ("article", "文章鬼手", "全年参评推文平均阅读完成率"),
)

GROUP_LABELS = dict(MONTH_GROUPS)
AWARD_LABELS = {key: label for key, label, _ in ANNUAL_AWARDS}


def month_range(year, month):
    start = date(year, month, 1)
    end = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)) - timedelta(days=1)
    return start, end


def year_range(year):
    return date(year, 1, 1), date(year, 12, 31)


def chosen_snapshot(pub):
    """按发表日 +7 天取已确认批次的有效快照；缺失返回 None，绝不补零。"""
    if not pub.published_at:
        return None
    due = timezone.localdate(pub.published_at) + WEEK
    return ArticleStat.objects.filter(
        publication=pub, stat_day=due, batch__isnull=False
    ).first()


def _published_date(pub):
    return timezone.localdate(pub.published_at) if pub.published_at else None


def _period_pubs(start, end):
    """取按北京时间发表日期落在周期内的可见推文（已归档由默认管理器排除）。"""
    return list(
        Publication.objects.select_related("author", "channel")
        .prefetch_related("manuscripts")
        .filter(published_at__date__gte=start - timedelta(days=1),
                published_at__date__lte=end + timedelta(days=1))
    )


def _in_period(pub, start, end):
    day = _published_date(pub)
    return day is not None and start <= day <= end


def _eligible(pub, year=None, article_award=False):
    """通用资格链；年度「文章鬼手」另行排除年度禁令作者。"""
    if pub.claim_status != Publication.Status.CLAIMED or not pub.author_id:
        return False
    if not pub.manuscripts.all():
        return False
    if not pub.channel_id or pub.channel.award_group not in GROUP_LABELS:
        return False
    if pub.award_disqualified:
        return False
    if article_award and year is not None and pub.author.article_award_banned_year == year:
        return False
    return True


def _snapshot_map(pubs):
    due = {}
    for pub in pubs:
        day = _published_date(pub)
        if day:
            due[pub.pk] = day + WEEK
    snapshots = ArticleStat.objects.filter(
        publication_id__in=list(due), stat_day__in=set(due.values()), batch__isnull=False
    )
    return {
        (stat.publication_id, stat.stat_day): stat
        for stat in snapshots
        if due.get(stat.publication_id) == stat.stat_day
    }


def _article_row(pub, stat):
    completion = stat.read_completion or 0
    return dict(
        pub=pub,
        author=pub.author,
        author_id=pub.author_id,
        channel=pub.channel,
        group=pub.channel.award_group,
        group_label=GROUP_LABELS.get(pub.channel.award_group, ""),
        published_day=_published_date(pub),
        stat_day=stat.stat_day,
        read_count=stat.read_count,
        share_count=stat.share_count,
        follow_count=stat.follow_count,
        read_completion=completion,
        completion_pct=completion * 100,
    )


def _normalize(rows):
    """组内三项最大值归一化与 40/20/40 综合分；最大值均为 0 时记 0。"""
    rmax = max((r["read_count"] for r in rows), default=0)
    fmax = max((r["follow_count"] for r in rows), default=0)
    cmax = max((r["read_completion"] for r in rows), default=0)
    for row in rows:
        s_read = 100 * row["read_count"] / rmax if rmax else 0
        s_follow = 100 * row["follow_count"] / fmax if fmax else 0
        s_article = 100 * row["read_completion"] / cmax if cmax else 0
        row["score_read"] = round(s_read, 2)
        row["score_follow"] = round(s_follow, 2)
        row["score_article"] = round(s_article, 2)
        row["score"] = 0.4 * s_read + 0.2 * s_follow + 0.4 * s_article
        row["score_display"] = round(row["score"], 2)
    return rows


def _monthly_groups(rows):
    groups = []
    for key, label in MONTH_GROUPS:
        entries = _normalize([r for r in rows if r["group"] == key])
        by_author = defaultdict(list)
        for row in entries:
            by_author[row["author_id"]].append(row)
        rankings = []
        for items in by_author.values():
            score = mean(r["score"] for r in items)
            rankings.append(dict(
                author=items[0]["author"],
                score=score,
                score_display=round(score, 2),
                read_total=sum(r["read_count"] for r in items),
                count=len(items),
            ))
        # 同分按该作者该类累计阅读人数高者靠前，仍相同按作者档案顺序。
        rankings.sort(key=lambda a: (-a["score"], -a["read_total"], a["author"].pk))
        groups.append(dict(key=key, label=label, rows=entries, rankings=rankings,
                           winner=rankings[0] if rankings else None))
    return groups


def _annual_ranking(rows, field, aggregate, year=None, article_award=False):
    by_author = defaultdict(list)
    for row in rows:
        if article_award and row["author"].article_award_banned_year == year:
            continue
        by_author[row["author_id"]].append(row)
    rankings = []
    for items in by_author.values():
        value = aggregate(r[field] for r in items)
        rankings.append(dict(
            author=items[0]["author"],
            value=value,
            value_display=round(value, 4),
            count=len(items),
        ))
    rankings.sort(key=lambda a: (-a["value"], a["author"].pk))
    return rankings


def _annual_awards(rows, year):
    awards = []
    for key, label, rule in ANNUAL_AWARDS:
        if key == "traffic":
            rankings = _annual_ranking(rows, "read_count", lambda values: mean(list(values)))
        elif key == "follow":
            rankings = _annual_ranking(rows, "follow_count", sum)
        else:
            rankings = _annual_ranking(rows, "read_completion",
                                       lambda values: mean(list(values)), year=year,
                                       article_award=True)
        for entry in rankings:
            if key == "article":
                entry["display"] = f"{entry['value'] * 100:.2f}%"
            elif key == "follow":
                entry["display"] = f"{int(entry['value'])} 人次"
            else:
                entry["display"] = f"{entry['value']:.1f} 人"
        awards.append(dict(key=key, label=label, rule=rule, rankings=rankings,
                           winner=rankings[0] if rankings else None))
    return awards


def evaluate(mode="month", year=None, month=None):
    """计算月度三类奖榜或年度三奖，返回页面与 CSV 共用的数据结构。"""
    today = timezone.localdate()
    try:
        year = int(year) if year else today.year
    except (TypeError, ValueError):
        year = today.year
    try:
        month = int(month) if month else today.month
    except (TypeError, ValueError):
        month = today.month
    month = min(max(month, 1), 12)
    mode = "year" if mode == "year" else "month"
    start, end = year_range(year) if mode == "year" else month_range(year, month)
    label = f"{year} 年度" if mode == "year" else f"{year} 年 {month:02d} 月"

    period = [p for p in _period_pubs(start, end) if _in_period(p, start, end)]
    eligible = [p for p in period if _eligible(p)]
    snapshots = _snapshot_map(eligible)
    rows, gaps = [], []
    for pub in eligible:
        stat = snapshots.get((pub.pk, _published_date(pub) + WEEK))
        if stat:
            rows.append(_article_row(pub, stat))
        else:
            gaps.append(pub)

    banned_ids = {
        r["author_id"] for r in rows
        if r["author"].article_award_banned_year == year
    }
    excluded_counts = dict(
        excluded=sum(p.claim_status == "excluded" for p in period),
        pending=sum(p.claim_status == "pending" for p in period),
        unlinked=sum(p.claim_status == "claimed" and not p.manuscripts.all() for p in period),
        no_group=sum(p.claim_status == "claimed" and bool(p.manuscripts.all())
                     and (not p.channel_id or p.channel.award_group not in GROUP_LABELS)
                     for p in period),
        disqualified=sum(p.award_disqualified for p in period),
        archived=Publication.all_objects.filter(
            stats_archived=True,
            published_at__date__gte=start,
            published_at__date__lte=end,
        ).count(),
        banned_authors=len(banned_ids),
        banned_pubs=sum(r["author_id"] in banned_ids for r in rows),
    )
    return dict(
        mode=mode,
        year=year,
        month=month if mode == "month" else None,
        label=label,
        start=start,
        end=end,
        mode_name="年度评奖" if mode == "year" else "月度评奖",
        groups=[] if mode == "year" else _monthly_groups(rows),
        awards=_annual_awards(rows, year) if mode == "year" else [],
        rows=sorted(rows, key=lambda r: (r["group"], -(r.get("score") or 0), -r["read_count"], r["pub"].pk)),
        gaps=gaps,
        eligible_count=len(eligible),
        snapshot_count=len(rows),
        excluded_counts=excluded_counts,
        years=list(range(today.year, min(2012, today.year) - 1, -1)),
    )


def csv_table(data):
    """生成「榜单汇总 + 推文明细」两部分 CSV。"""
    header = [
        "口径", "周期", "奖项/类别", "名次", "作者", "笔名", "栏目", "标题",
        "发表日期", "七日快照日", "阅读人数", "分享人数", "阅读后关注",
        "阅读完成率", "流量分", "吸粉分", "文章分", "综合分/年度值",
    ]
    rows = []
    if data["mode"] == "month":
        for group in data["groups"]:
            for rank, entry in enumerate(group["rankings"], 1):
                rows.append((
                    data["mode_name"], data["label"], group["label"], rank,
                    entry["author"].name, entry["author"].pen, "", "", "", "",
                    "", "", "", "", "", "", "", entry["score_display"],
                ))
    else:
        for award in data["awards"]:
            unit = "次" if award["key"] == "follow" else "%"
            for rank, entry in enumerate(award["rankings"], 1):
                value = (f"{entry['value_display'] * 100:.2f}%"
                         if award["key"] == "article" else entry["value_display"])
                rows.append((
                    data["mode_name"], data["label"], award["label"], rank,
                    entry["author"].name, entry["author"].pen, "", "", "", "",
                    "", "", "", "", "", "", "", f"{value}（{unit}口径）",
                ))
    rows.append(("【推文明细】",) + ("",) * (len(header) - 1))
    for row in data["rows"]:
        rows.append((
            data["mode_name"], data["label"], GROUP_LABELS.get(row["group"], ""), "",
            row["author"].name, row["author"].pen, row["channel"].name, row["pub"].title,
            row["published_day"].isoformat() if row["published_day"] else "",
            row["stat_day"].isoformat(),
            row["read_count"], row["share_count"], row["follow_count"],
            f"{row['completion_pct']:.1f}%",
            row.get("score_read", ""), row.get("score_follow", ""),
            row.get("score_article", ""), row.get("score_display", ""),
        ))
    return header, rows
