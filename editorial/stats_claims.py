from datetime import timedelta
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Author, Channel, Manuscript, Publication
from .stats_service import Conflict, authorize
from .workflow import audit

PUBLISHED = Manuscript.State.PUBLISHED


def candidates(pub, query):
    works = Manuscript.objects.select_related("author", "channel")
    if query:
        return (
            works.filter(state=PUBLISHED)
            .filter(
                Q(title__icontains=query)
                | Q(author__name__icontains=query)
                | Q(author__pen__icontains=query)
            )
            .order_by("-published_at", "-pk")[:50]
        )
    if not pub.published_at:
        return []
    day = timezone.localdate(pub.published_at)
    span = timedelta(days=2)
    near = works.filter(state=PUBLISHED).filter(
        Q(published_at__date__range=(day - span, day + span))
        | Q(slot__day__range=(day - span, day + span))
        | Q(article_url__contains=pub.sn)
    )

    def score(work):
        same = work.published_at and timezone.localdate(work.published_at) == day
        exact = pub.sn in parse_qs(urlsplit(work.article_url or "").query).get("sn", [])
        column = work.channel.name in pub.title
        similarity = SequenceMatcher(None, pub.title, work.title).ratio()
        work.hint = "、".join(
            s
            for ok, s in [
                (exact, "链接相同"),
                (same, "同日发表"),
                (column, "栏目相符"),
                (similarity >= 0.65, "标题相似，请核对"),
            ]
            if ok
        )
        return 10 * exact + 2 * bool(same) + column + similarity

    return sorted(near, key=score, reverse=True)[:12]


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
    pub = Publication.objects.select_for_update().get(pk=pk)
    authorize(actor)
    if str(pub.revision) != data.get("revision"):
        who = pub.claimed_by.label if pub.claimed_by else "其他操作人"
        raise Conflict(f"{who} 已更新这篇推文。未覆盖新记录，请核对当前归属与原选择。")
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
    pub.claimed_by, pub.claimed_at = actor, timezone.now()
    pub.revision += 1
    pub.save(
        update_fields=[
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
        "更新推文归属",
        f"#{pk} {pub.title} · 状态 / 作者编号 / 栏目编号 / 备注 / 原稿：{before} → {after}",
    )
    return True
