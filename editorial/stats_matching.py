"""Deterministic suggestions. Only approved matches change statistics, never editorial state."""

import re
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.utils import timezone

from .models import Author, Channel, Manuscript, MatchEvent, Publication
from .workflow import audit, desk_lock

EDGE = r"[\s|:【】\[\]（）()_—–\-·/]+"
META = r"(?:终稿|修改版|返修稿|修订稿|投稿编号\d+|v\d+(?:\.\d+)*|20\d{2}[-./年]?(?:0[1-9]|1[0-2])[-./月]?(?:0[1-9]|[12]\d|3[01])日?)"
PROMO = re.compile(r"征稿启事|征稿通知|会议通知|招募公告|招聘启事|实验室通知|活动预告")


def fold(value):
    return unicodedata.normalize("NFKC", value).casefold().strip()


class Index:
    def __init__(self, *, metadata_only=False):
        self.names = defaultdict(set)
        for a in Author.objects.all():
            for name in [a.name, a.pen, *a.pen_aliases.splitlines()]:
                if name.strip():
                    self.names[fold(name)].add(("author", a.pk))
        for c in Channel.objects.all():
            for name in [c.name, *c.aliases.splitlines()]:
                if name.strip():
                    self.names[fold(name)].add(("channel", c.pk))
        meta = "|".join(map(re.escape, sorted(self.names, key=len, reverse=True))) or "(?!)"
        self.left = re.compile(r"^(" + meta + "|" + META + ")" + EDGE)
        self.right = re.compile(EDGE + "(" + meta + "|" + META + ")$")
        if metadata_only:
            return
        self.used = defaultdict(set)
        self.linked = set()
        for work, pub in Publication.manuscripts.through.objects.filter(publication__stats_archived=False).values_list(
            "manuscript_id", "publication_id"
        ):
            self.used[work].add(pub)
            self.linked.add(pub)
        self.works = list(
            Manuscript.objects.select_related(
                "author", "channel", "slot", "published_version__attachment"
            )
            .prefetch_related("versions__attachment")
            .order_by("pk")
        )
        for w in self.works:
            v = w.title_version
            w.word_version = v
            w.sources = []
            if v and v.body_title:
                w.sources.append(("Word 正文标题", v.body_title, v))
            w.sources.append(("登记标题", w.title, None))
            if v:
                w.sources.append(("附件名称", v.attachment.name, v))
            for old in w.versions.all():
                if v and old.pk != v.pk and old.body_title:
                    w.sources.append(("历史版本标题", old.body_title, old))
            w.sources = [
                (source, text, version, *self.parse(text)) for source, text, version in w.sources
            ]
            w.date = (
                timezone.localdate(w.published_at)
                if w.published_at
                else getattr(getattr(w, "slot", None), "day", None)
            )
            w.sn = w.biz = ""
            try:
                url = urlsplit(w.article_url or "")
                if url.hostname == "mp.weixin.qq.com":
                    query = parse_qs(url.query)
                    w.sn = query.get("sn", [""])[0]
                    w.biz = query.get("__biz", [""])[0]
            except ValueError:
                pass

    def parse(self, title):
        value = re.sub(r"\.docx?$", "", fold(title).replace("丨", "|")).strip("【】[]() ")
        tags = defaultdict(set)
        while True:
            left = self.left.search(value)
            edge = left or self.right.search(value)
            if not edge:
                break
            for k, v in self.names.get(edge[1], ()):
                tags[k].add(v)
            value = (value[edge.end() :] if left else value[: edge.start()]).strip("【】[]() ")
        core = re.sub(r"(?<![a-z0-9])[-–—]|[-–—](?![a-z0-9])", "", value)
        return re.sub(r"[\s|_，,。:;、!?‘’“”\"【】\[\]（）()]", "", core), tags

    def ranked(self, p):
        core, tags = self.parse(p.title)
        date = timezone.localdate(p.published_at) if p.published_at else None
        results = []
        for w in self.works:
            link = bool(w.sn and w.sn == p.sn)
            # Rank the best title per manuscript, not one candidate per revision.
            scores = []
            for source, text, version, other, other_tags in w.sources:
                contained = min(len(core), len(other)) >= 8 and (core in other or other in core)
                ratio = SequenceMatcher(None, core, other, autojunk=False)
                sim = (
                    ratio.ratio()
                    if core and other and (contained or link or ratio.quick_ratio() >= 0.58)
                    else 0
                )
                scores.append((sim, source, text, version, other, other_tags, contained))
            sim, source, original, matched_version, other, other_tags, contained = max(
                scores, key=lambda row: row[0]
            )
            if not link and sim < 0.58 and not contained:
                continue
            v = w.word_version
            evidence = []
            conflicts = []
            if source == "历史版本标题":
                conflicts.append("仅历史版本命中")
            if v and v.title_state == "review":
                conflicts.append(v.title_note or "正文标题待核对")
            if v and v.byline:
                signers = {pk for kind, pk in self.names.get(fold(v.byline), ()) if kind == "author"}
                if signers == {w.author_id}:
                    evidence.append("正文署名与档案一致")
                else:
                    conflicts.append("正文署名待核实")
            if link:
                evidence.append("微信标识一致")
            if (w.sn and not link) or (w.biz and p.biz and w.biz != p.biz):
                conflicts.append("链接冲突")
            if sim == 1:
                evidence.append("核心标题一致")
            if w.state != "published":
                conflicts.append("原稿" + w.get_state_display())
            if self.used[w.pk] - {p.pk}:
                conflicts.append("原稿已关联，可能重发")
            if w.date and date:
                if date == w.date:
                    evidence.append("同日发表或排期")
                elif abs((date - w.date).days) > 2:
                    conflicts.append("日期偏差超过两天")
            for key, label in [("author", "署名"), ("channel", "栏目")]:
                target = getattr(w, key + "_id")
                if tags[key] == {target}:
                    evidence.append(label + "一致")
                if (tags[key] | other_tags[key]) - {target} or getattr(p, key + "_id") not in (
                    None,
                    target,
                ):
                    conflicts.append(label + "冲突")
            if PROMO.search(p.title):
                conflicts.append("疑似非投稿")
            if (
                not link
                and sim < 1
                and (
                    re.findall(r"不|无|未|增加|降低|下降|升高|抑制|促进|上调|下调", core)
                    != re.findall(r"不|无|未|增加|降低|下降|升高|抑制|促进|上调|下调", other)
                )
            ):
                conflicts.append("关键表述不同")
            if not link and contained and sim < 0.58:
                conflicts.append("仅部分标题相同")
            if not link and len(core) < 8:
                conflicts.append("短标题")
            if (
                sim < 1
                and not link
                and re.findall(r"[a-z0-9.+%-]+", core) != re.findall(r"[a-z0-9.+%-]+", other)
            ):
                conflicts.append("数字或专业术语不同")
            info = dict(
                work=w.pk,
                author=w.author_id,
                channel=w.channel_id,
                title=p.title,
                core=core,
                original=original,
                registered=w.title,
                source=source,
                version=matched_version.number if matched_version else None,
                title_revision=v.title_revision if v else None,
                byline=v.byline if v else "",
                original_core=other,
                author_name=w.author.name,
                channel_name=w.channel.name,
                date=str(w.date or ""),
                state=w.state,
                similarity=round(sim * 100, 2),
                evidence=evidence,
                conflicts=conflicts,
            )
            results.append((link, sim, w, info))
        return sorted(
            results,
            key=lambda r: (r[0], r[1], r[2].state == "published", len(r[3]["evidence"])),
            reverse=True,
        )

    def decide(self, p):
        if p.claim_status != "pending":
            return {"kind": "keep"}
        if p.match_kind == "blocked" or p.author_id or p.pk in self.linked:
            return {"kind": "blocked", "reason": "人工保护，需手动核对"}
        ranked = self.ranked(p)
        if not ranked:
            return {
                "kind": "missing",
                "reason": "疑似非投稿" if PROMO.search(p.title) else "未找到相近原稿",
                "title": p.title,
                "core": self.parse(p.title)[0],
            }
        link, sim, w, info = ranked[0]
        runner = ranked[1][1] if len(ranked) > 1 else 0
        issues = info["conflicts"]
        if link and len(ranked) > 1 and ranked[1][0]:
            issues.append("多份原稿链接相同")
        if not link and sim - runner < 0.1 - 1e-9:
            issues.append("多个相近候选")
        level = (
            "S"
            if link
            else "A"
            if sim == 1
            else "B"
            if sim >= 0.95
            and any(e != "正文署名与档案一致" for e in info["evidence"])
            and len(info["core"]) >= 12
            else "C"
        )
        info.update(level=level, kind="auto" if not issues and level != "C" else "review")
        return info


def decide_many(pubs):
    index = Index()
    decisions = {p.sn: index.decide(p) for p in pubs}
    counts = Counter(i["work"] for i in decisions.values() if i["kind"] == "auto")
    # A partial re-upload must not resolve a duplicate that is absent from this batch.
    if counts:
        for other in Publication.objects.filter(claim_status="pending").exclude(sn__in=list(decisions)):
            candidate = index.decide(other)
            if candidate["kind"] == "auto":
                counts[candidate["work"]] += 1
    for info in decisions.values():
        if info["kind"] == "auto" and counts[info["work"]] > 1:
            info["kind"] = "review"
            info["conflicts"].append("多篇推文竞争同一原稿")
    return decisions


def record(pub, actor, action, info):
    MatchEvent.objects.create(publication=pub, actor=actor, action=action, evidence=info)


def apply(p, info, actor):
    kind = info["kind"]
    if kind == "blocked" and p.match_kind != "blocked":
        p.match_kind = "blocked"
        p.save(update_fields=["match_kind"])
    if kind in ("keep", "blocked") or (p.match_kind == kind and p.match_info == info):
        return
    p.match_info = info
    p.match_kind = kind
    fields = ["match_kind", "match_info"]
    if kind == "auto":
        from .stats_service import Conflict

        work = Manuscript.objects.select_for_update().get(pk=info["work"])
        if (
            work.state != "published"
            or work.title != info["registered"]
            or work.author_id != info["author"]
            or work.channel_id != info["channel"]
            or work.publications.exists()
        ):
            raise Conflict("原稿发生变化，请刷新后重新匹配。")
        p.author_id = info["author"]
        p.channel_id = info["channel"]
        p.claim_status = "claimed"
        p.claimed_by = actor
        p.claimed_at = timezone.now()
        p.revision += 1
        fields += ["author", "channel", "claim_status", "claimed_by", "claimed_at", "revision"]
        p.manuscripts.set([info["work"]])
        audit(
            actor,
            "自动匹配推文",
            f"推文 #{p.pk} → 原稿 #{info['work']} · {info['level']} · {info['similarity']}%",
        )
    p.save(update_fields=fields)
    record(p, actor, {"auto": "自动匹配", "review": "待核对", "missing": "未匹配"}[kind], info)


def summary(decisions):
    counts = Counter(i["kind"] for i in decisions.values())
    return dict(
        auto=counts["auto"],
        review=counts["review"] + counts["blocked"],
        missing=counts["missing"],
        keep=counts["keep"],
    )


@transaction.atomic
def rematch(actor, *, dry=False):
    from .stats_service import authorize

    if not dry:
        desk_lock()
        if actor is not None:
            authorize(actor)
    pubs = Publication.objects.filter(claim_status="pending").order_by("pk")
    pubs = list(pubs if dry else pubs.select_for_update())
    decisions = decide_many(pubs)
    if not dry:
        for p in pubs:
            apply(p, decisions[p.sn], actor)
        audit(actor, "一键自动匹配", str(summary(decisions)))
    return decisions
