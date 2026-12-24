"""Calendar operations run against an in-memory copy. Only validated diffs are persisted."""
import hashlib
import json
from datetime import date, datetime, timedelta
from uuid import uuid4

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from .models import Account, Audit, CalendarChange, Channel, Manuscript, Slot
from .workflow import AVAILABLE, desk_lock, schedule, target_limit

State = Manuscript.State
HELD = (State.COOLING, State.WITHDRAWN)
LABELS = {
    "move": "移动稿件", "swap": "替换稿件", "pull": "撤下稿件", "fill": "自动补位",
    "assign": "添加稿件", "skip": "本期停发", "open": "恢复本期", "unlock": "解除手动排期",
    "week": "按收件时间重排", "extra": "增设临时栏目", "delete": "删除临时发布位",
    "restore": "恢复稿件", "extend": "延长冷却", "reset": "重设冷却", "permanent": "转为撤稿",
    "cool": "转为临时撤稿", "undo": "撤销排期操作", "expiry": "冷却到期恢复",
    "settings": "修改撤稿设置", "midnight": "过期空缺结转",
}
SLOT_FIELDS = ("channel_id", "day", "manuscript_id", "manual", "temporary", "extra", "vacancy", "revision")
WORK_FIELDS = ("state", "channel_id", "editor_id", "published_at", "published_version_id", "article_url",
               "withdrawn_at", "withdrawn_by_id", "withdrawn_day", "withdraw_reason", "resume_at",
               "schedule_revision", "queue_time")


class Conflict(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def record(obj, fields):
    values = {}
    for key in fields:
        value = getattr(obj, key)
        values[key] = value.isoformat() if isinstance(value, date) else value
    return values


def restore_record(obj, data, version_field):
    for field, value in data.items():
        if field != version_field:
            setattr(obj, field, obj._meta.get_field(field).to_python(value))


def last_change(actor):
    return CalendarChange.objects.filter(actor=actor, reversible=True, undone=False).order_by("-pk").first()


def fmt(value):
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S")


def display_slot(slot):
    if not slot:
        return "候排"
    return str(slot.day) + (f" 临时 #{slot.pk}" if slot.temporary else " 常规")


def movement_range(today):
    return Slot.objects.filter(day__range=(today, target_limit(today)), temporary=False, vacancy="",
                               manual=False).exclude(manuscript__state=State.PUBLISHED)


class Board:
    def __init__(self, actor, system, now):
        self.actor = actor
        self.system = system
        self.now = now
        self.today = timezone.localdate(now)
        self.channels = Channel.objects.in_bulk()
        self.slots = {s.pk: s for s in Slot.objects.all()}
        self.works = {w.pk: w for w in Manuscript.objects.select_related("author", "editor")}
        self.before = self.snapshot()
        self.previous = {s.manuscript_id: display_slot(s) for s in self.slots.values() if s.manuscript_id}
        self.initial_stock = self.stock()
        self.undoing = None
        self.note = ""

    def snapshot(self):
        return {
            "slots": {str(k): record(s, SLOT_FIELDS) for k, s in self.slots.items()},
            "works": {str(k): record(w, WORK_FIELDS) for k, w in self.works.items()},
            "config": {"defaults": record(self.system, ("temporary_default", "cooldown_minutes"))},
        }

    def slot_for(self, work):
        return next((s for s in self.slots.values() if s.manuscript_id == work.pk), None)

    def stock(self):
        counts = {k: dict(usable=0, missing=0, held=0, stopped=0, filled=0, regular=0,
                          temporary=0, empty_temp=0, first=None) for k in self.channels}
        past = {s.manuscript_id for s in self.slots.values() if s.day < self.today}
        for work in self.works.values():
            if work.state in AVAILABLE and work.pk not in past:
                counts[work.channel_id]["usable"] += 1
        for s in sorted(self.slots.values(), key=lambda x: x.day):
            if s.day < self.today:
                continue
            row = counts[s.channel_id]
            if not s.temporary and not s.vacancy and not s.manuscript_id and not row["first"]:
                row["first"] = str(s.day)
            if s.day >= self.today + timedelta(days=28):
                continue
            if s.temporary:
                row["temporary" if s.manuscript_id else "empty_temp"] += 1
            elif s.vacancy == "skip":
                row["stopped"] += 1
            else:
                row["regular"] += 1
                if s.manuscript_id:
                    row["filled"] += 1
                else:
                    row["held" if s.vacancy else "missing"] += 1
        return counts

    def movable(self, slot):
        return (slot.day >= self.today and not slot.temporary and not slot.vacancy
                and (not slot.manuscript_id or self.works[slot.manuscript_id].state in AVAILABLE))

    def regular(self, channel):
        return sorted((s for s in self.slots.values() if s.channel_id == channel and self.movable(s)),
                      key=lambda s: s.day)

    def ordered(self, channel):
        excluded = {s.manuscript_id for s in self.slots.values() if s.temporary or s.day < self.today}
        return sorted((w for w in self.works.values() if w.channel_id == channel
                       and w.state in AVAILABLE and w.pk not in excluded), key=lambda w: (w.queue_time, w.pk))

    def refill(self, channel):
        slots = self.regular(channel)
        plan = schedule(slots, [w.pk for w in self.ordered(channel)])
        for slot in slots:
            slot.manuscript_id, slot.manual = plan[slot.pk]

    def take(self, work):
        source = self.slot_for(work)
        if source:
            source.manuscript_id, source.manual = None, False
            if source.day < self.today and not source.temporary:
                source.vacancy = "missed"
        return source

    def place(self, slot, work):
        slot.manuscript_id = work.pk
        slot.manual = not slot.temporary
        slot.vacancy = ""
        if work.held:
            self.release(work)

    def release(self, work):
        work.state = State.PENDING
        work.resume_at = None
        work.withdrawn_at = work.withdrawn_day = work.withdrawn_by_id = None
        work.withdraw_reason = ""

    def recover(self, works):
        for channel in {w.channel_id for w in works}:
            gaps = [s for s in self.regular(channel)
                    if s.day <= target_limit(self.today) and not s.manuscript_id]
            ordered = sorted((w for w in works if w.channel_id == channel), key=lambda w: (w.queue_time, w.pk))
            for work in ordered:
                self.release(work)
                if gaps:
                    self.place(gaps.pop(0), work)
            self.refill(channel)

    def pull(self, work, reason):
        require(work.state in AVAILABLE, "稿件状态已变，请重新选择。")
        slot = self.take(work)
        if slot and not slot.temporary and slot.day >= self.today:
            slot.vacancy = "held"
        work.editor_id = None
        work.withdrawn_at = self.now
        work.withdrawn_by_id = self.actor.pk
        work.withdrawn_day = slot.day if slot else None
        work.withdraw_reason = reason[:300]
        work.state = State.WITHDRAWN
        if self.system.temporary_default:
            work.state = State.COOLING
            work.resume_at = self.now + timedelta(minutes=self.system.cooldown_minutes)
        self.note = work.withdraw_reason

    def adjust_hold(self, op, data, works):
        require(works and all(w.held for w in works), "所选稿件已恢复或状态已变化，请重新选择。")
        if op in ("restore", "expiry"):
            self.recover(works)
            return
        if len(works) > 1 and op in ("reset", "extend", "cool") and not self.actor.can_manage:
            raise PermissionDenied
        if op == "permanent":
            for work in works:
                work.resume_at = None
                work.state = State.WITHDRAWN
            return
        minutes = int(data.get("minutes") or self.system.cooldown_minutes)
        require(0 < minutes <= 5256000, "请输入有效的冷却时长。")
        until = data.get("until")
        fixed = timezone.make_aware(datetime.strptime(until, "%Y-%m-%dT%H:%M")) if until else None
        for work in works:
            if op == "extend":
                require(work.resume_at and work.resume_at > self.now, "只有冷却中的稿件可以延长。")
                work.resume_at += timedelta(minutes=minutes)
            else:
                work.resume_at = fixed or self.now + timedelta(minutes=minutes)
            work.state = State.COOLING
        self.recover([w for w in works if w.resume_at <= self.now])

    def change_slot(self, op, slot, data):
        work = self.works.get(slot.manuscript_id)
        if op == "delete":
            require(slot.temporary, "只能删除临时发布位。")
            if work and work.state == State.PUBLISHED:
                if not (self.actor.can_manage or work.editor_id == self.actor.pk):
                    raise PermissionDenied
                self.note = "将清除该次发表记录、认领编辑及推文链接，稿件恢复为待排版。"
            if work:
                work.state = State.PENDING
                work.editor_id = work.published_version_id = work.published_at = None
                work.article_url = ""
            del self.slots[slot.pk]
            if work:
                self.refill(slot.channel_id)
            return
        require(slot.day >= self.today and (not work or work.state in AVAILABLE), "该发布位已过期或已发表。")
        if op == "unlock":
            require(work and slot.manual and not slot.temporary, "该稿件没有手动固定。")
            slot.manual = False
            self.refill(slot.channel_id)
        elif op == "skip":
            require(not work and not slot.temporary and slot.vacancy in ("", "held"), "请选择常规空位。")
            slot.vacancy = "skip"
        elif op == "open":
            require(slot.vacancy == "skip", "该位置没有停发。")
            slot.vacancy = "held"
        elif op == "fill":
            require(not work and slot.vacancy == "held", "请选择人工空缺。")
            slot.vacancy = ""
            self.refill(slot.channel_id)
            require(slot.manuscript_id, "暂无可补位稿件，空缺将继续保留。")
        else:
            require(op in ("assign", "swap") and slot.vacancy in ("", "held"), "请先恢复本期。")
            require(bool(work) == (op == "swap"), "发布位已变化，请重新选择。")
            chosen = self.works[int(data["chosen"])]
            require(chosen.pk != slot.manuscript_id and chosen.channel_id == slot.channel_id
                    and chosen.state in (State.PENDING, *HELD), "请选择同栏目的其他待排版或撤稿稿件。")
            source = self.take(chosen)
            if source and source.day < self.today:
                require(not work, "过期稿件请使用移动功能。")
                self.note = f"原位置 {display_slot(source)} 将标为未发。"
            self.place(slot, chosen)
            if work and source:
                self.place(source, work)
            else:
                self.refill(slot.channel_id)

    def verify_selection(self, data):
        for field, rows, version in (
            ("slot", self.slots, "revision"), ("target", self.slots, "revision"),
            ("work", self.works, "schedule_revision"), ("chosen", self.works, "schedule_revision"),
        ):
            if data.get(field) and data.get(field + "Revision"):
                obj = rows.get(int(data[field]))
                if not obj or str(getattr(obj, version)) != data[field + "Revision"]:
                    raise Conflict(conflict_message(data))
        if data.get("work") and data.get("slot"):
            if self.slots[int(data["slot"])].manuscript_id != int(data["work"]):
                raise Conflict("原稿件已换位，请刷新后选择。")

    def apply(self, data):
        op = data["op"]
        if op == "undo":
            self.undo(data)
        elif op == "settings":
            if not self.actor.can_manage:
                raise PermissionDenied
            self.system.cooldown_minutes = int(data["minutes"])
            require(0 < self.system.cooldown_minutes <= 5256000, "请填写有效的时长。")
            self.system.temporary_default = data.get("enabled") == "1"
            self.note = f"默认临时撤稿{'开启' if self.system.temporary_default else '关闭'}，冷却 {self.system.cooldown_minutes} 分钟。"
            if data.get("sync") == "1":
                for work in self.works.values():
                    if work.state == State.COOLING:
                        work.resume_at = self.now + timedelta(minutes=self.system.cooldown_minutes)
        elif op in ("restore", "expiry", "extend", "reset", "permanent", "cool"):
            self.adjust_hold(op, data, [self.works[int(i)] for i in set(data["ids"].split(","))])
        elif op == "pull":
            self.pull(self.works[int(data["work"])], data.get("reason", "").strip())
        elif op == "move":
            work = self.works[int(data["work"])]
            target = self.slots[int(data["target"])]
            require(work.state in AVAILABLE and work.channel_id == target.channel_id
                    and self.movable(target) and target.day <= target_limit(self.today)
                    and not target.manual and target.manuscript_id != work.pk,
                    "请选择今天至下周日之间、同栏目且未固定的常规发布位。")
            self.take(work)
            self.place(target, work)
            self.refill(work.channel_id)
        elif op == "week":
            start = date.fromisoformat(data["day"])
            require(start.weekday() == 0 and start + timedelta(days=6) >= self.today, "请选择本周或后续周。")
            for channel in self.channels:
                slots = [s for s in self.regular(channel) if start <= s.day < start + timedelta(days=7)
                         and s.manuscript_id]
                works = sorted((self.works[s.manuscript_id] for s in slots), key=lambda w: (w.queue_time, w.pk))
                for slot, work in zip(slots, works):
                    slot.manuscript_id, slot.manual = work.pk, False
        elif op == "extra":
            day = date.fromisoformat(data["day"])
            require(self.today <= day <= self.today + timedelta(days=730), "请选择有效的未来日期。")
            channel = self.channels[int(data["channel"])]
            self.slots[-1] = Slot(pk=-1, day=day, channel=channel, temporary=True)
        elif op == "midnight":
            for slot in self.slots.values():
                if slot.day < self.today and slot.vacancy == "held":
                    slot.vacancy = "missed"
        else:
            self.change_slot(op, self.slots[int(data["slot"])], data)


    def undo(self, data):
        change = last_change(self.actor)
        require(change and str(change.pk) == str(data["batch"]), "可撤销的操作已变化，请刷新。")
        if (change.action == "settings" or
                (change.action in ("extend", "reset", "cool") and len(change.after["works"]) > 1)
                ) and not self.actor.can_manage:
            raise PermissionDenied
        for group, entries in change.after.items():
            for key, expected in entries.items():
                if self.before[group].get(key) != expected:
                    raise Conflict("相关稿件或发布位已有后续调整，无法覆盖新记录。")
        restore = []
        for key, prior in change.before["slots"].items():
            sid = int(key)
            if prior is None:
                del self.slots[sid]
                continue
            slot = self.slots.setdefault(sid, Slot(pk=sid, revision=prior["revision"] + 1))
            restore_record(slot, prior, "revision")
            require(slot.day >= self.today or timezone.localdate(change.at) == self.today, "原目标日期已过，请从过期区重新安排。")
        for key, prior in change.before["works"].items():
            work = self.works[int(key)]
            if prior["state"] == State.PUBLISHED:
                if not self.actor.can_manage and prior["editor_id"] != self.actor.pk:
                    raise PermissionDenied
                self.note = "同时恢复已删除的临时位和原发表记录。"
            restore_record(work, prior, "schedule_revision")
            if work.resume_at and work.resume_at <= self.now:
                restore.append(work)
        if change.before["config"]:
            restore_record(self.system, change.before["config"]["defaults"], None)
        self.recover(restore)
        self.undoing = change
        self.note = f"撤销「{LABELS[change.action]}」 {self.note}"

    def difference(self):
        current = self.snapshot()
        self.old = {}
        self.new = {}
        for group, rows in current.items():
            old = self.before[group]
            keys = {k for k in old.keys() | rows.keys() if rows.get(k) != old.get(k)}
            if group == "slots":
                for key in keys:
                    if key in rows:
                        self.slots[int(key)].revision += 1
                        rows[key]["revision"] += 1
            if group == "works":
                for slots in (self.old["slots"], self.new["slots"]):
                    keys.update(str(s["manuscript_id"]) for s in slots.values() if s and s["manuscript_id"])
                for key in keys:
                    self.works[int(key)].schedule_revision += 1
                    rows[key]["schedule_revision"] += 1
            self.old[group] = {key: old.get(key) for key in keys}
            self.new[group] = {key: rows.get(key) for key in keys}
        return any(self.new.values())

    def summary(self, op):
        changes = []
        channels = set()
        for key, after in sorted(self.new["works"].items()):
            work = self.works[int(key)]
            channels.add(work.channel_id)
            old = self.old["works"][key]
            before = self.previous.get(work.pk, State(old["state"]).label)
            slot = self.slot_for(work)
            target = display_slot(slot) if slot else work.get_state_display()
            if old["resume_at"]:
                before += " 至 " + fmt(datetime.fromisoformat(old["resume_at"]))
            if work.resume_at:
                target += " 至 " + fmt(work.resume_at)
            editor_id = work.editor_id or old["editor_id"]
            editor = Account.objects.filter(pk=editor_id).first() if editor_id and not work.editor_id else work.editor
            changes.append(dict(id=work.pk, title=work.display_title, author=work.author.name,
                                channel=self.channels[work.channel_id].name, original=State(old["state"]).label,
                                state=work.get_state_display(),
                                editor=editor.label if editor else "未认领",
                                before=before, after=target))
        places = []
        for key in sorted(self.new["slots"]):
            before = self.old["slots"][key]
            after = self.new["slots"][key]
            item = before or after
            channel = self.channels[item["channel_id"]]
            channels.add(channel.pk)
            if after and after["vacancy"]:
                label = self.slots[int(key)].get_vacancy_display()
            elif before and after and before["manual"] and not after["manual"]:
                label = "解除固定"
            elif not after:
                label = "删除临时位"
            elif not before:
                label = "增设临时位"
            elif after["manual"]:
                label = "手动排期"
            elif not after["manuscript_id"]:
                label = "待添加稿件" if after["temporary"] else "空缺"
            else:
                continue
            places.append(f"{channel.name} · {item['day']} · {label}")
        stock = self.stock()
        rows = [dict(channel=self.channels[k].name, before=self.initial_stock[k], after=stock[k])
                for k in sorted(channels)]
        return dict(label=LABELS[op], note=self.note, changes=changes, places=places, stock=rows)

    def persist(self, request_id, op, result):
        slots = self.new["slots"]
        if slots:
            Slot.objects.filter(pk__in=list(slots)).update(manuscript=None)
            for key, values in list(slots.items()):
                if values is None:
                    Slot.objects.filter(pk=key).delete()
                    continue
                obj = self.slots[int(key)]
                if key == "-1":
                    obj.pk = None
                obj.save()
                if key == "-1":
                    for group in (self.old, self.new):
                        group["slots"][str(obj.pk)] = group["slots"].pop(key)
        works = []
        for key in self.new["works"]:
            work = self.works[int(key)]
            work.claim_key = uuid4() if work.state == State.PUBLISHED else None
            works.append(work)
        if works:
            Manuscript.objects.bulk_update(works, [*WORK_FIELDS, "claim_key"])
        self.system.calendar_version += 1
        self.system.save(update_fields=["calendar_version", "temporary_default", "cooldown_minutes"])
        result["version"] = self.system.calendar_version
        change = CalendarChange.objects.create(
            actor=self.actor, request_id=request_id, action=op, before=self.old, after=self.new,
            result=result, reversible=bool(self.actor) and not self.undoing)
        if self.undoing:
            self.undoing.undone = True
            self.undoing.save(update_fields=["undone"])
        notes = "、".join(result["places"])
        batch = f"批次 #{change.pk}"
        if result["note"]:
            batch += " · " + result["note"]
        Audit.objects.create(actor=self.actor, action=LABELS[op],
                             detail=f"{batch} · 影响 {len(works)} 篇" + (f" · {notes}" if notes else ""))
        Audit.objects.bulk_create([
            Audit(actor=self.actor, action=LABELS[op], manuscript_id=row["id"],
                  detail=(f"{batch} · {row['channel']} · {row['before']} → {row['after']} "
                          f"· {row['original']} → {row['state']}")) for row in result["changes"]
        ])


def fingerprint(data):
    serialized = json.dumps(data, sort_keys=True, ensure_ascii=False, cls=DjangoJSONEncoder)
    return hashlib.sha256(serialized.encode()).hexdigest()


def conflict_message(data):
    key = data.get("work") or data.get("chosen")
    records = CalendarChange.objects.select_related("actor").order_by("-id")[:100]
    for record_row in records:
        if ((key and str(key) in record_row.after["works"])
                or str(data.get("slot") or data.get("target")) in record_row.after["slots"]):
            actor = record_row.actor.label if record_row.actor else "系统"
            move = next((item for item in record_row.result.get("changes", [])
                         if str(item["id"]) == str(key)), None)
            detail = f"{move['title']} · {move['before']} → {move['after']}。" if move else ""
            return f"{actor} 于 {fmt(record_row.at)} 执行了「{LABELS[record_row.action]}」。{detail}请核对最新排期。"
    return "相关稿件、库存或发布位已发生变化，请重新预览。"


@transaction.atomic
def run(actor, data, ticket=None):
    system = desk_lock()
    actor = Account.objects.get(pk=actor.pk)
    if not actor.is_active:
        raise PermissionDenied
    op = data["op"]
    require(op in LABELS and op not in ("expiry", "midnight"), "未知操作。")
    if ticket:
        try:
            proof = signing.loads(ticket, salt="schedule", max_age=600)
        except signing.BadSignature:
            raise Conflict("预览已过期，请重新预览。")
        if proof["actor"] != actor.pk or proof["input"] != fingerprint(data):
            raise Conflict("操作内容已变更，请重新预览。")
        saved = CalendarChange.objects.filter(request_id=proof["id"], actor=actor).first()
        if saved:
            return saved.result
        if proof["today"] != str(timezone.localdate()):
            raise Conflict("日期已变化，请刷新日历。")
    else:
        proof = dict(id=str(uuid4()), actor=actor.pk, input=fingerprint(data),
                     now=timezone.now().isoformat(), today=str(timezone.localdate()))
    now = datetime.fromisoformat(proof["now"])
    board = Board(actor, system, now)
    try:
        board.verify_selection(data)
        board.apply(data)
        changed = board.difference()
    except (KeyError, ValidationError):
        if ticket:
            raise Conflict(conflict_message(data))
        raise
    result = board.summary(op)
    rule_ids = {item["channel_id"] for group in (board.old, board.new)
                for kind in ("slots", "works") for item in group[kind].values() if item}
    rules = {key: board.channels[key].weekdays for key in sorted(rule_ids)}
    current = fingerprint([board.old, board.new, result, rules])
    if ticket:
        if not changed or current != proof["checksum"]:
            raise Conflict(conflict_message(data))
        # Relative durations begin on confirmation, not while reading the preview.
        committed = timezone.now()
        if op == "pull" or (op in ("cool", "reset", "settings") and not data.get("until")):
            for key, values in board.new["works"].items():
                work = board.works[int(key)]
                if op == "pull":
                    work.withdrawn_at = committed
                if work.resume_at:
                    work.resume_at += committed - now
                values.update(record(work, WORK_FIELDS))
            result = board.summary(op)
        if op in ("reset", "cool", "undo") and any(
                values["resume_at"] and datetime.fromisoformat(values["resume_at"]) <= committed
                for values in board.new["works"].values()):
            raise Conflict("原定冷却已结束，请重新预览立即恢复后的排期。")
        if op == "extend" and any(datetime.fromisoformat(old["resume_at"]) <= committed
                                   for old in board.old["works"].values()):
            raise Conflict("冷却已到期，请核对最新排期。")
        board.persist(proof["id"], op, result)
    elif changed:
        result["ticket"] = signing.dumps(dict(proof, checksum=current), salt="schedule")
    else:
        result["note"] = "当前安排无需调整。"
    return result


@transaction.atomic
def recover_due():
    system = desk_lock()
    now = timezone.now()
    due = Manuscript.objects.filter(state=State.COOLING, resume_at__lte=now)
    past = Slot.objects.filter(vacancy="held", day__lt=timezone.localdate())
    if past.exists():
        board = Board(None, system, now)
        board.apply({"op": "midnight"})
        if board.difference():
            board.persist(uuid4(), "midnight", board.summary("midnight"))
    ids = list(due.values_list("pk", flat=True))
    if ids:
        board = Board(None, system, now)
        board.recover([board.works[i] for i in ids])
        if board.difference():
            board.persist(uuid4(), "expiry", board.summary("expiry"))
    system.last_recovery = now
    system.recovery_error = ""
    system.save(update_fields=["last_recovery", "recovery_error"])
    return len(ids)
