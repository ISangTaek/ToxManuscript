import calendar
from collections import Counter, defaultdict
from datetime import timedelta
from io import BytesIO

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import awards, stats_claims, stats_matching, stats_reporting, stats_service
from .forms import StatsUploadForm
from .models import (
    Author,
    Channel,
    Manuscript,
    Publication,
    StatsArchive,
    StatsImportBatch,
)
from .publishing import date_value
from .reporting import download
from .stats_import import file_day
from .views import access, screen
from .word_titles import search
from .workflow import audit


def page(request, items):
    return Paginator(items, 25).get_page(request.GET.get("page"))


def show(request, section, **values):
    if section in {"dashboard", "upload", "history"}:
        values.update(matrix(request))
    values["excluded_total"] = Publication.objects.filter(claim_status="excluded").count()
    return screen(request, f"stats_{section}.html", "推文数据统计", "stats", section=section, **values)


@access("stats")
def stats_dashboard(request):
    data = stats_reporting.report(request.GET)
    recent = StatsImportBatch.objects.filter(revoked_at=None).select_related("actor").first()
    data["authors"] = [a for a in data["authors"] if a["count"]]
    return show(request, "dashboard", **data, recent=data["rows"][:10], last_batch=recent)


def results(request, authors=False):
    data = stats_reporting.report(request.GET)
    if request.GET.get("export"):
        audit(
            request.user,
            "导出推文统计",
            data["mode_name"] + (" · 作者 " if authors else " · 明细 ") + request.GET.urlencode()[:400],
        )
        return stats_reporting.export(data, authors)
    listing = data["authors"] if authors else data["rows"]
    return show(request, "report", **data, author_view=authors, page=page(request, listing))


@access("stats")
def stats_report(request):
    return results(request)


@access("stats")
def stats_authors(request):
    return results(request, True)


@access("stats")
@require_http_methods(["GET", "POST"])
def stats_awards(request):
    """月度三类评奖与年度三奖；资格管理沿用 stats 全角色口径并写审计留痕。"""
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "author_ban":
                author = get_object_or_404(Author, pk=request.POST.get("author"))
                raw = request.POST.get("year", "").strip()
                if raw:
                    if not raw.isdecimal() or not 2012 <= int(raw) <= 2100:
                        raise ValidationError("请输入有效年度（2012–2100），或留空解除禁赛。")
                    year_value = int(raw)
                else:
                    year_value = None
                author.article_award_banned_year = year_value
                author.save(update_fields=["article_award_banned_year"])
                audit(request.user, "设置文章鬼手禁赛", f"{author.name} · {year_value or '解除禁赛'}")
                messages.success(request, f"已更新 {author.name} 的文章鬼手禁赛年度。")
            elif action == "pub_disqualify":
                pub = get_object_or_404(Publication, pk=request.POST.get("pub"))
                flag = request.POST.get("disqualified") == "1"
                pub.award_disqualified = flag
                pub.save(update_fields=["award_disqualified"])
                audit(request.user, "设置推文评奖剔除",
                      f"#{pub.pk} {pub.title} · {'剔除' if flag else '恢复'}")
                messages.success(request, f"《{pub.title}》已" + ("剔除评奖" if flag else "恢复参评") + "。")
            else:
                raise ValidationError("不支持的资格管理操作。")
        except (ValidationError, ValueError) as exc:
            messages.error(
                request, exc.messages[0] if isinstance(exc, ValidationError) else "所选记录无效。"
            )
        return redirect(request.get_full_path())

    data = awards.evaluate(
        request.GET.get("mode", "month"),
        request.GET.get("year"),
        request.GET.get("month"),
    )
    if request.GET.get("export"):
        header, rows = awards.csv_table(data)
        audit(request.user, "导出评奖统计", data["label"] + " · " + request.GET.urlencode()[:300])
        return download("award-ranks", header, rows)
    payload = {k: v for k, v in data.items() if k != "mode_name"}
    return show(
        request, "awards",
        **payload,
        authors=Author.objects.filter(publications__stats_archived=False).distinct().order_by("name", "pk"),
        channels=Channel.objects.all(),
        months=range(1, 13),
    )


@access("stats")
@require_http_methods(["GET", "POST"])
def stats_upload(request):
    today = timezone.localdate()
    picked = date_value(request.GET.get("day"))
    if not picked or not 2012 <= picked.year or picked > today:
        picked = today
    form = StatsUploadForm(
        initial={"period": "past" if picked < today else "today", "stat_day": picked}
    )
    if request.method == "POST":
        if request.POST.get("inspect"):
            return JsonResponse(
                {"files": [file_day(name[:255], today) for name in request.POST.getlist("names")[:31]]}
            )
        tickets = request.POST.getlist("ticket")
        if tickets:
            try:
                results = stats_service.commit_many(
                    request.user, tickets, request.POST.get("accept") == "1"
                )
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
                response = show(request, "upload", form=form)
                response.status_code = 409 if isinstance(exc, stats_service.Conflict) else 400
                return response
            if len(results) > 1:
                messages.success(
                    request, f"已导入 {sum(int(n) for _, n in results)} 份报表，所选批次全部核验完成。"
                )
                return redirect("stats_history")
            batch, created = results[0]
            messages.success(
                request, ("导入完成" if created else "已导入，未重复写入") + " · " + batch.archive_name
            )
            if created and batch.summary.get("matches"):
                counts = batch.summary["matches"]
                messages.success(request, match_message(counts))
                if not counts["review"] and not counts["missing"]:
                    return redirect("stats")
            return redirect(reverse("stats_claim") + f"?batch={batch.pk}&state=pending")
        files = request.FILES.getlist("file")
        if not 1 <= len(files) <= 31 or sum(f.size for f in files) > 60 * 1024 * 1024:
            messages.error(request, "每次请选择 1 至 31 份 XLS，合计不超过 60 MB。")
        else:
            results = []
            bulk = len(files) > 1
            for index, file in enumerate(files):
                guess, label = file_day(file.name, today)
                try:
                    post = request.POST.copy()
                    if bulk or not (post.get("period") or post.get("stat_day")):
                        chosen = post.get(f"date_{index}", guess.isoformat() if guess else "")
                        if not chosen:
                            raise ValidationError(label + "，请补选日期后再预览。")
                        post["stat_day"] = chosen
                        post["period"] = "today" if chosen == today.isoformat() else "past"
                    current = StatsUploadForm(post, {"file": file})
                    if not current.is_valid():
                        raise ValidationError(
                            [str(e) for errors in current.errors.values() for e in errors]
                        )
                    cleaned = current.cleaned_data
                    if guess != cleaned["stat_day"]:
                        cleaned["date_notice"] = (
                            f"{label} {guess or ''}，请核实所选日期。"
                            if guess
                            else label + "，请核实所选日期。"
                        )
                    cleaned["bulk"] = bulk
                    item = stats_service.preview(request.user, cleaned)
                except ValidationError as exc:
                    item = {"filename": file.name, "problem": " · ".join(exc.messages)}
                results.append(item)
            if not bulk:
                if results[0].get("problem"):
                    messages.error(request, results[0]["problem"])
                else:
                    return show(request, "upload", form=form, **results[0])
            else:
                days = Counter(i["day"] for i in results if i.get("ticket"))
                hashes = Counter(i["digest"] for i in results if i.get("ticket"))
                for item in results:
                    if "ticket" in item:
                        item["duplicate"] = days[item["day"]] > 1
                        item["identical"] = hashes[item["digest"]] > 1
                return show(request, "upload", form=form, previews=results, valid=sum(days.values()))
    return show(request, "upload", form=form)


def match_message(counts):
    text = (
        "自动匹配 {auto} 篇 · 待核对 {review} 篇 · 未匹配 {missing} 篇 · 沿用原记录 {keep} 篇".format(
            **counts
        )
    )
    return text if counts["review"] or counts["missing"] else text + " · 无需人工核对"


@access("stats")
@require_http_methods(["POST"])
def exclusion(request, pk):
    action = request.POST.get("action")
    target = {"claim": "stats_claim", "report": "stats_report", "dashboard": "stats"}.get(
        request.POST.get("source"), "stats_claim"
    )
    back = reverse(target)
    if request.POST.get("source") == "detail":
        back = reverse("stats_detail", args=[pk])
    if request.GET:
        back += "?" + request.GET.urlencode()
    try:
        pub = get_object_or_404(Publication, pk=pk)
        if action not in ("exclude", "restore") or (action == "restore") != (
            pub.claim_status == "excluded"
        ):
            raise stats_service.Conflict("当前状态与操作不符，请刷新后重试。")
        restore = action == "restore"
        stats_claims.claim(
            request.user,
            pk,
            {
                "revision": request.POST.get("revision"),
                "status": "pending" if restore else "excluded",
                "reason": request.POST.get("reason", "").strip() or "其他",
                "clear": True,
                "unlink": True,
            },
        )
        messages.success(
            request,
            f"《{pub.title}》"
            + ("已放回待处理区，请人工核对归属。" if restore else "已移入排除区，可随时放回待处理区。"),
        )
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(back)


@access("stats")
@require_http_methods(["GET", "POST"])
def stats_claim(request):
    if request.method == "POST":
        try:
            if request.POST.get("action") == "rematch":
                decisions = stats_matching.rematch(request.user)
                messages.success(request, match_message(stats_matching.summary(decisions)))
                return redirect("stats_claim")
            single = request.POST.get("single")
            tokens = (
                request.POST.getlist("page_selected")
                if request.POST.get("action") == "confirm_page"
                else [single] if single else request.POST.getlist("selected")
            )
            n = stats_claims.confirm_selected(request.user, tokens)
            messages.success(request, f"已人工确认 {n} 篇。")
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        return redirect(request.get_full_path())
    state = request.GET.get("state", "pending")
    pubs = Publication.objects.select_related("author", "channel", "claimed_by")
    batch_id = request.GET.get("batch", "")
    batch = None
    if batch_id.isdecimal() and len(batch_id) <= 18:
        batch = get_object_or_404(StatsImportBatch, pk=batch_id, revoked_at=None)
        if "articles" in batch.summary:
            pubs = pubs.filter(sn__in=batch.summary["articles"])
        else:
            pubs = pubs.filter(stats__batch=batch)
    if day := date_value(request.GET.get("day")):
        pubs = pubs.filter(stats__stat_day=day)
    if q := request.GET.get("q", "").strip():
        pubs = pubs.filter(
            Q(title__icontains=q)
            | Q(author__name__icontains=q)
            | Q(author__pen__icontains=q)
            | Q(author__pen_aliases__icontains=q)
            | Q(manuscripts__in=Manuscript.objects.filter(search(q)))
        ).distinct()
    if state == "excluded":
        if reason := request.GET.get("reason"):
            pubs = pubs.filter(exclude_reason=reason)
        pubs = pubs.filter(claim_status="excluded").order_by("-claimed_at", "-pk")
        return show(request, "claim", page=page(request, pubs), state=state, batch=batch)
    filters = {
        "pending": ("待处理区", Q(claim_status="pending")),
        "review": ("待核对", Q(claim_status="pending", match_kind__in=["review", "blocked"])),
        "missing": ("未匹配", Q(claim_status="pending", match_kind__in=["", "missing"])),
        "auto": ("自动匹配", Q(claim_status="claimed", match_kind="auto")),
        "manual": ("人工确认", Q(claim_status="claimed") & ~Q(match_kind="auto")),
        "all": ("全部推文", Q()),
    }
    tabs = [(k, label, pubs.filter(condition).count()) for k, (label, condition) in filters.items()]
    if state in filters:
        pubs = pubs.filter(filters[state][1])
    elif state == "claimed":
        pubs = pubs.filter(claim_status="claimed")
    listing = page(request, pubs)
    works = (
        Manuscript.objects.select_related("author", "channel", "published_version")
        .prefetch_related("versions")
        .in_bulk([p.match_info["work"] for p in listing if p.match_info.get("work")])
    )
    for p in listing:
        p.recommended = works.get(p.match_info.get("work"))
        if p.match_kind == "review" and p.recommended:
            p.token = stats_claims.sign_candidate(p)
    return show(
        request,
        "claim",
        tabs=tabs,
        can_confirm=any(hasattr(p, "token") for p in listing),
        page=listing,
        state=state,
        batch=batch,
    )


@access("stats")
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    pub = get_object_or_404(Publication, pk=pk)
    conflict = False
    if request.method == "POST":
        try:
            changed = stats_claims.claim(request.user, pk, request.POST)
            messages.success(request, "已保存推文归属。" if changed else "归属没有变化。")
            return redirect("stats_claim" if changed else request.path)
        except (ValidationError, ValueError, OverflowError) as exc:
            conflict = isinstance(exc, stats_service.Conflict)
            messages.error(
                request, exc.messages[0] if isinstance(exc, ValidationError) else "所选记录无效。"
            )
            pub.refresh_from_db()
    snapshots = page(request, pub.stats.select_related("batch"))
    for row in snapshots:
        row.completion_pct = row.read_completion * 100
    response = show(
        request,
        "detail",
        pub=pub,
        submitted={k: request.POST.get(k) for k in ("work", "author", "channel", "status")},
        due=timezone.localdate(pub.published_at) + timedelta(days=7) if pub.published_at else None,
        people=Author.objects.all().order_by("name", "pk"),
        channels=Channel.objects.all(),
        events=pub.match_events.select_related("actor"),
        linked=pub.manuscripts.select_related("author"),
        candidates=stats_claims.candidates(pub, request.GET.get("q", "").strip()),
        snapshots=snapshots,
        conflict=conflict,
    )
    if conflict:
        response.status_code = 409
    return response


@access("stats")
@require_http_methods(["GET", "POST"])
def history(request):
    config = stats_reporting.activation()
    if request.method == "POST":
        if not request.user.can_manage:
            raise PermissionDenied
        hour = request.POST.get("hour", "")
        if hour.isdecimal() and len(hour) <= 2 and int(hour) < 24:
            config.stats_hour = int(hour)
            config.stats_reminder = bool(request.POST.get("enabled"))
            config.save(update_fields=["stats_hour", "stats_reminder"])
            audit(request.user, "修改统计提醒", f"{config.stats_hour} 时 · {config.stats_reminder}")
            return redirect("stats_history")
        messages.error(request, "请选择有效小时。")
    batches = StatsImportBatch.objects.select_related("actor", "revoked_by")
    if day := date_value(request.GET.get("day")):
        batches = batches.filter(day=day)
    listing = page(request, batches)
    archived = set(
        StatsArchive.objects.filter(batch__in=list(listing)).values_list("batch_id", flat=True)
    )
    for b in listing:
        b.has_file = b.pk in archived
        b.allowed = not b.revoked_at and stats_service.can_revoke(request.user, b)
    return show(request, "history", page=listing, config=config, selected=day)


def matrix(request):
    today = timezone.localdate()
    month = (
        date_value(request.GET.get("month")) or date_value(request.GET.get("day")) or today
    ).replace(day=1)
    if not 2012 <= month.year <= today.year + 1:
        month = today.replace(day=1)
    start = min(
        stats_reporting.activation().stats_start,
        StatsImportBatch.objects.order_by("day").values_list("day", flat=True).first() or today,
    )
    dates = defaultdict(list)
    for b in StatsImportBatch.objects.filter(
        day__year=month.year, day__month=month.month, revoked_at=None
    ).only("summary", "day"):
        dates[b.day].append(b)
    counts = Counter()
    weeks = []
    for week in calendar.Calendar().monthdatescalendar(month.year, month.month):
        row = []
        for day in week:
            if day.month != month.month:
                kind = "blank"
            elif dates[day]:
                kind = (
                    "warn"
                    if any(b.summary.get("errors") or b.summary.get("missing") for b in dates[day])
                    else "done"
                )
            elif day > today:
                kind = "future"
            elif day == today:
                kind = "today"
            elif day < start:
                kind = "off"
            else:
                kind = "late"
            counts[kind] += 1
            row.append((day, kind, len(dates[day])))
        weeks.append(row)
    return dict(
        weeks=weeks,
        month=month,
        prev=month - timedelta(days=1),
        next=(month + timedelta(days=32)).replace(day=1),
        done_days=counts["done"] + counts["warn"],
        late_days=counts["late"],
        yesterday=today - timedelta(days=1),
    )


@access("stats")
@require_http_methods(["GET"])
def archive_download(request, pk):
    item = get_object_or_404(StatsArchive.objects.select_related("batch"), batch_id=pk)
    audit(request.user, "下载统计原表", item.batch.archive_name)
    response = FileResponse(
        BytesIO(bytes(item.payload)),
        as_attachment=True,
        filename=item.batch.archive_name,
        content_type="application/vnd.ms-excel",
    )
    response["Cache-Control"] = "private, no-store"
    return response


@access("stats")
@require_http_methods(["GET", "POST"])
def undo_import(request, pk):
    batch = get_object_or_404(StatsImportBatch, pk=pk)
    if not stats_service.can_revoke(request.user, batch):
        raise PermissionDenied
    try:
        rows, journal = stats_service.impact(batch)
        if request.method == "POST":
            if request.POST.get("confirm") != str(pk):
                raise ValidationError("请确认撤销批次。")
            stats_service.revoke(request.user, pk)
            messages.success(request, f"批次 #{pk} 已撤销，日历和报表已更新，可重新上传。")
            return redirect(reverse("stats_history") + f"?day={batch.day}")
        restored = sum(bool(i["previous"]) for i in journal.values())
        return show(request, "undo", batch=batch, restored=restored, removed=len(rows) - restored)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(reverse("stats_history") + f"?day={batch.day}")
