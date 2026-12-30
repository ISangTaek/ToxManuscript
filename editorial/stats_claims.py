from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import stats_matching as matching
from .models import Author, Channel, Manuscript, Publication
from .stats_service import Conflict, authorize
from .word_titles import search
from .workflow import audit, desk_lock

PUBLISHED = Manuscript.State.PUBLISHED


def candidates(pub, query):
    if query:
        return (
            Manuscript.objects.select_related("author", "channel")
            .filter(search(query))
            .distinct()
            .prefetch_related("versions__attachment")
            .order_by("-published_at", "-pk")[:50]
        )
    target = timezone.localdate(pub.published_at) if pub.published_at else None
    entries = list(matching.Index().ranked(pub)[:12])
    if target:
        def near_date(row):
            published = row[2].published_at
            if not published:
                return True
            return abs((timezone.localdate(published) - target).days) <= 2
        # 目标发表日前后 2 天的候选置顶，其余保持相似度排序。
        entries.sort(key=lambda row: not near_date(row))
    options = []
    for _, _, work, info in entries:
        work.hint = " · ".join(
            [info["source"], f"{info['similarity']}%", *info["evidence"], *info["conflicts"]]
        )
        work.channel_name = work.channel.name if work.channel_id else "未归栏"
        work.received_label = timezone.localtime(work.first_received).strftime("%Y-%m-%d") if work.first_received else "—"
        options.append(work)
    return options


def description(pub):
    return " · ".join(
        [
            pub.get_claim_status_display(),
            str(pub.author_id or "—"),
            str(pub.channel_id or "—"),
            pub.exclude_reason,
            "原稿 " + ",".join(map(str, pub.manuscripts.order_by("pk").values_list("pk", flat=True))),
        ]
    )


@transaction.atomic
def claim(actor, pk, data):
    desk_lock()
    pub = Publication.objects.select_for_update().filter(pk=pk).first()
    if not pub:
        raise Conflict("推文已撤销或不存在，请刷新列表。")
    authorize(actor)
    if str(pub.revision) != data.get("revision"):
        who = pub.claimed_by.label if pub.claimed_by else "其他操作人"
        raise Conflict(f"{who} 已更新这篇推文。未覆盖新记录，请核对当前归属与原选择。")
    was_excluded = pub.claim_status == "excluded"
    before = description(pub)
    status = data.get("status")
    if status not in Publication.Status.values:
        raise ValidationError("请选择认领状态。")
    original_ids = set(pub.manuscripts.values_list("pk", flat=True))
    ids = set(original_ids)
    if status == "claimed":
        if data.get("unlink"):
            ids.clear()
        selected = data.get("work")
        if selected:
            work = Manuscript.objects.select_for_update().filter(pk=selected, state=PUBLISHED).first()
            if not work:
                raise ValidationError("原稿已变化，请重新选择。")
            ids = {work.pk}
            pub.author_id, pub.channel_id = work.author_id, work.channel_id
        else:
            # 兼容分支：仅供历史数据更正与既有接口调用，认领 UI 不再暴露作者/栏目直选。
            author = data.get("author")
            if not author or not Author.objects.filter(pk=author).exists():
                raise ValidationError("请选择原稿，或直接选择作者。")
            pub.author_id = int(author)
            channel = data.get("channel", pub.channel_id)
            if channel and not Channel.objects.filter(pk=channel).exists():
                raise ValidationError("栏目无效。")
            pub.channel_id = int(channel) if channel else None
            if ids and pub.manuscripts.exclude(author_id=pub.author_id).exists():
                raise ValidationError("原稿与所选作者不一致，请先明确解除原稿关联。")
        pub.exclude_reason = ""
    else:
        pub.author_id = None
        pub.exclude_reason = (
            data.get("reason", pub.exclude_reason).strip()[:250] if status == "excluded" else ""
        )
        if data.get("unlink"):
            ids.clear()
            pub.channel_id = None
    if original_ids - ids and not data.get("unlink"):
        raise ValidationError("替换关联稿件前请勾选解除原关联。")
    if pub.claim_status == "claimed" and status != "claimed" and not data.get("clear"):
        raise ValidationError("请明确勾选取消原认领。")
    pub.claim_status = status
    if original_ids != ids:
        pub.manuscripts.set(ids)
    after = description(pub)
    if before == after:
        return False
    pub.match_kind = {"claimed": "manual", "pending": "blocked", "excluded": "excluded"}[status]
    pub.match_info = {
        "title": pub.title,
        "core": matching.Index(metadata_only=True).parse(pub.title)[0],
        "before": before,
        "after": after,
        "author": pub.author_id,
        "channel": pub.channel_id,
        "works": sorted(ids),
        "work": next(iter(ids)) if len(ids) == 1 and status == "claimed" else None,
    }
    action = {
        "claimed": "人工确认",
        "pending": "放回待处理区" if was_excluded else "撤销匹配",
        "excluded": "修改排除原因" if was_excluded else "移入排除区",
    }[status]
    matching.record(pub, actor, action, pub.match_info)
    pub.claimed_by, pub.claimed_at = actor, timezone.now()
    pub.revision += 1
    pub.save(
        update_fields=[
            "match_kind",
            "match_info",
            "author",
            "channel",
            "claim_status",
            "exclude_reason",
            "claimed_by",
            "claimed_at",
            "revision",
        ]
    )
    audit(
        actor,
        action if status == "excluded" or was_excluded else "更新推文归属",
        f"#{pk} {pub.title} · 状态 / 作者编号 / 栏目编号 / 备注 / 原稿：{before} → {after}",
    )
    return True


def sign_candidate(p):
    return signing.dumps([p.pk, p.revision, p.match_info], salt="review-v1", compress=True)


@transaction.atomic
def confirm_selected(actor, tokens):
    if not 1 <= len(tokens) <= 25:
        raise ValidationError("请勾选本页待确认的推文。")
    try:
        selected = [signing.loads(t, salt="review-v1", max_age=1800) for t in tokens]
    except signing.BadSignature:
        raise Conflict("页面已过期，请刷新后重试。")
    desk_lock()
    authorize(actor)
    index = matching.Index()
    seen = set()
    for pk, revision, info in sorted(selected, key=lambda x: x[0]):
        pub = Publication.objects.select_for_update().get(pk=pk)
        # 带冲突提示的推荐也可由人工在列表页核验后直接确认；仍拦截数据变化与重复关联同一原稿。
        if (
            pub.match_kind != "review"
            or pub.revision != revision
            or pub.match_info != info
            or index.decide(pub) != info
            or info["work"] in seen
            or Publication.manuscripts.through.objects.filter(manuscript_id=info["work"])
            .exclude(publication_id=pk)
            .exists()
        ):
            raise Conflict("候选已变化或重复关联同一原稿，未保存本批次，请刷新并核对。")
        seen.add(info["work"])
        claim(actor, pk, dict(status="claimed", work=info["work"], revision=str(revision)))
    return len(seen)
