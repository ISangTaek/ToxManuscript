import csv
from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Count, F, Q
from django.http import HttpResponse
from django.utils import timezone

from .models import Account, Author, Channel, Manuscript, Round
from .workflow import assignments


def period(request):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET.get("month", "") + "-01")
        if not 2000 <= start.year <= 2100:
            raise ValueError
    except ValueError:
        start = today.replace(day=1)
    return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def download(name, header, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(header)
    for row in rows:
        writer.writerow(["'" + str(s) if str(s).lstrip().startswith(("=", "+", "-", "@")) else s for s in row])
    return response


def matrix(request, screen):
    start, end = period(request)
    rounds = list(Round.objects.filter(start__lt=end, end__gte=start, campaign__active=True)
                  .select_related("campaign__channel").order_by("start","campaign__channel__order","pk"))
    columns = rounds or list(Channel.objects.all())
    labels = ([f"{r.campaign.channel.name} · {r.start:%m/%d}–{r.end:%m/%d}" for r in rounds]
              if rounds else [ch.name for ch in columns])
    cells = defaultdict(dict)
    if rounds:
        for task in assignments().filter(round__in=rounds).prefetch_related("manuscripts"):
            cells[task.author_id][task.round_id] = dict(
                text=f"{task.submitted} / {task.quota}", works=list(task.manuscripts.all()),
                met=task.submitted >= task.quota, task=task)
    else:
        for work in Manuscript.objects.filter(first_received__date__gte=start, first_received__date__lt=end):
            data = cells[work.author_id].setdefault(work.channel_id, dict(works=[]))
            data["works"].append(work)
            data["text"] = f"{len(data['works'])} 篇"
    people = Author.objects.filter(Q(active=True) | Q(pk__in=list(cells)))
    rows = []
    for p in people:
        values = [cells[p.pk].get(col.pk) for col in columns]
        count = len(cells[p.pk])
        summary = (f"{sum(c['met'] for c in cells[p.pk].values())}/{count} 项" if count else "—") if rounds else (
            f"{sum(len(c['works']) for c in cells[p.pk].values())} 篇")
        rows.append((p.name, values, summary))
    if request.GET.get("export"):
        return download(f"submissions-{start}", ["作者", *labels, "完成任务" if rounds else "收稿量"],
                        ([p,*[cell["text"] if cell else "—" for cell in values],s] for p,values,s in rows))
    return screen(request, "matrix.html", "作者交稿矩阵", "matrix", rows=rows, labels=labels,
                  month=start, online=bool(rounds), today=timezone.localdate())


def workload(request, screen):
    start, end = period(request)
    data = Account.objects.filter(Q(is_active=True) | Q(audit__at__date__gte=start,
                                  audit__at__date__lt=end)).distinct().order_by("pk")
    from .models import Audit
    result = {p.pk: [p.label,0,0,0,0] for p in data}
    categories = [("认领排版", "认领排版并标记已排版"), ("退回大修",), ("确认本期已发表",), ("确认已发表",)]
    events = Audit.objects.filter(at__date__gte=start, at__date__lt=end, actor__isnull=False)
    for event in events.values("actor_id").annotate(**{
            f"n{i}": Count("manuscript_id", distinct=True, filter=Q(action__in=actions) & (
                Q(manuscript__state="published", manuscript__editor_id=F("actor_id")) if i in (2, 3) else Q()))
            for i, actions in enumerate(categories)}).order_by():
        if event["actor_id"] in result:
            result[event["actor_id"]][1:] = [event[f"n{i}"] for i in range(len(categories))]
    labels = ["操作人","认领排版","退回大修","本期发表","旧文归档"]
    if request.GET.get("export"):
        return download(f"editors-{start}", labels, result.values())
    return screen(request, "matrix.html", "编辑工作量", "workload", rows=result.values(), labels=labels,
                  month=start, workload=True)
