import calendar
from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import stats_claims, stats_matching, stats_reporting, stats_service
from .forms import StatsUploadForm
from .models import Author, Channel, Manuscript, Publication, StatsImportBatch
from .publishing import date_value
from .views import access, screen
from .word_titles import search
from .workflow import audit


def page(request, items):
    return Paginator(items, 25).get_page(request.GET.get("page"))


def show(request, section, **values):
    return screen(request, f"stats_{section}.html", "推文数据统计", "stats", section=section, **values)


@access("stats")
def stats_dashboard(request):
    data = stats_reporting.report(request.GET)
    recent = StatsImportBatch.objects.select_related("actor").first()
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
def stats_upload(request):
    form = StatsUploadForm(initial={"stat_day": timezone.localdate()})
    stats_reporting.activation()
    if request.method == "POST":
        try:
            if request.POST.get("ticket"):
                batch, created = stats_service.commit(
                    request.user, request.POST["ticket"], request.POST.get("accept") == "1"
                )
                messages.success(
                    request,
                    ("导入完成" if created else "已导入，未重复写入")
                    + f" · 批次 #{batch.pk} · 有效 {batch.summary['valid']} 篇",
                )
                if created and batch.summary.get("matches"):
                    counts = batch.summary["matches"]
                    messages.success(request, match_message(counts))
                    if not counts["review"] and not counts["missing"]:
                        return redirect("stats")
                return redirect(reverse("stats_claim") + f"?batch={batch.pk}&state=pending")
            form = StatsUploadForm(request.POST, request.FILES)
            if form.is_valid():
                return show(request, "upload", **stats_service.preview(request.user, form.cleaned_data))
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
            if isinstance(exc, stats_service.Conflict):
                response = show(request, "upload", form=form)
                response.status_code = 409
                return response
    return show(request, "upload", form=form)


def match_message(counts):
    text = (
        "自动匹配 {auto} 篇 · 待核对 {review} 篇 · 未匹配 {missing} 篇 · 沿用原记录 {keep} 篇".format(
            **counts
        )
    )
    return text if counts["review"] or counts["missing"] else text + " · 无需人工核对"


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
            n = stats_claims.confirm_selected(
                request.user, [single] if single else request.POST.getlist("selected")
            )
            messages.success(request, f"已人工确认 {n} 篇。")
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        return redirect(request.get_full_path())
    state = request.GET.get("state", "pending")
    pubs = Publication.objects.select_related("author", "channel", "claimed_by")
    batch_id = request.GET.get("batch", "")
    batch = None
    if batch_id.isdecimal() and len(batch_id) <= 18:
        batch = get_object_or_404(StatsImportBatch, pk=batch_id)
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
    filters = {
        "pending": ("需处理", Q(claim_status="pending")),
        "review": ("待核对", Q(claim_status="pending", match_kind__in=["review", "blocked"])),
        "missing": ("未匹配", Q(claim_status="pending", match_kind__in=["", "missing"])),
        "auto": ("自动匹配", Q(claim_status="claimed", match_kind="auto")),
        "manual": ("人工确认", Q(claim_status="claimed") & ~Q(match_kind="auto")),
        "excluded": ("非投稿", Q(claim_status="excluded")),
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
        if p.match_kind == "review" and p.recommended and not p.match_info.get("conflicts"):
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
    today = timezone.localdate()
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
    month = (date_value(request.GET.get("month")) or today).replace(day=1)
    if not 2012 <= month.year <= today.year + 1:
        month = today.replace(day=1)
    batches = StatsImportBatch.objects.select_related("actor")
    dates = {b.day for b in batches.filter(day__year=month.year, day__month=month.month)}
    warn = {
        b.day
        for b in batches.filter(day__in=dates)
        if b.summary.get("errors") or b.summary.get("missing")
    }
    weeks = [
        [
            (
                d,
                "blank"
                if d.month != month.month
                else "warn"
                if d in warn
                else "done"
                if d in dates
                else "off"
                if d < config.stats_start or d > today
                else "today"
                if d == today
                else "late",
            )
            for d in week
        ]
        for week in calendar.Calendar().monthdatescalendar(month.year, month.month)
    ]
    if day := date_value(request.GET.get("day")):
        batches = batches.filter(day=day)
    return show(
        request,
        "history",
        weeks=weeks,
        month=month,
        config=config,
        prev=month - timedelta(days=1),
        next=month + timedelta(days=32),
        page=page(request, batches),
    )
