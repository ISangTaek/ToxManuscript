from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, local
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from .models import Account, Attachment, Author, CalendarChange, Channel, Incoming, Manuscript, Slot, System, Version
from .scheduling import recover_due
from .workflow import refresh_channel, stock_rows, target_limit


class CalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.editor = Account.objects.create_user("editor", role="editor")
        cls.peer = Account.objects.create_user("peer", role="editor")
        cls.chief = Account.objects.create_user("chief", role="chief")
        cls.channel = Channel.objects.create(name="稿件栏", weekdays=list(range(7)))
        cls.author = Author.objects.create(name="作者", pen="笔名")
        cls.works = []
        for index in range(7):
            stamp = timezone.now() - timedelta(days=10-index)
            cls.works.append(Manuscript.objects.create(title=f"测试 {index}", author=cls.author,
                              channel=cls.channel, first_received=stamp, queue_time=stamp))
        refresh_channel(cls.channel, System.current())

    def setUp(self):
        self.client.force_login(self.editor)

    def post(self, data, status=200):
        response = self.client.post("/calendar/action/", data)
        self.assertEqual(response.status_code, status, response.content[:300])
        return response.json() if status == 200 else response

    def change(self, op, **kwargs):
        params = dict(op=op, **kwargs)
        preview = self.post(params)
        self.assertIn("ticket", preview)
        saved = self.post(dict(params, ticket=preview["ticket"]))
        self.assertEqual(saved["stock"], preview["stock"])
        self.assertEqual(saved["places"], preview["places"])
        self.assertEqual([i["id"] for i in saved["changes"]], [i["id"] for i in preview["changes"]])
        return saved

    def undo(self):
        self.change("undo", batch=CalendarChange.objects.latest("pk").pk)

    def test_pull_protect_recover_skip_and_expire(self):
        first, second = self.works[:2]
        slot = first.slot
        self.change("pull", work=first.pk, reason="暂停")
        first.refresh_from_db()
        self.assertEqual(first.state, "cooling")
        self.assertEqual(first.resume_at-first.withdrawn_at, timedelta(days=1))
        self.assertContains(self.client.get("/withdrawals/"), first.title)
        self.assertNotContains(self.client.get("/manuscripts/"), first.title)
        refresh_channel(self.channel, System.current())
        slot.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(slot.manuscript_id)
        self.assertEqual(slot.vacancy, "held")
        self.assertEqual(second.slot.day, self.today + timedelta(days=1))
        self.change("skip", slot=slot.pk)
        self.assertEqual(stock_rows(self.today)[0]["extras"]["skipped"], 1)
        self.change("open", slot=slot.pk)
        self.change("extend", ids=first.pk, minutes=720)
        due = first.resume_at + timedelta(hours=12)
        first.refresh_from_db()
        self.assertEqual(due, first.resume_at)
        Manuscript.objects.filter(pk=first.pk).update(resume_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(recover_due(), 1)
        self.assertEqual(recover_due(), 0)
        first.refresh_from_db()
        self.assertEqual(first.state, "pending")
        self.assertEqual(first.slot.day, self.today + timedelta(days=7))
        self.change("fill", slot=slot.pk)
        slot.refresh_from_db()
        self.assertEqual(slot.manuscript_id, second.pk)
        self.undo()
        slot.refresh_from_db()
        self.assertEqual(slot.vacancy, "held")

    def test_swap_overdue_move_and_idempotency(self):
        a, b = self.works[:2]
        first, second = a.slot, b.slot
        self.change("swap", slot=first.pk, chosen=b.pk)
        self.assertEqual(Slot.objects.get(pk=second.pk).manuscript_id, a.pk)
        self.undo()
        Slot.objects.filter(pk=first.pk).update(day=self.today-timedelta(days=1))
        target = Slot.objects.get(channel=self.channel, day=target_limit(self.today))
        data = dict(op="move", work=a.pk, target=target.pk)
        data["ticket"] = self.post(data)["ticket"]
        self.assertEqual(self.post(data), self.post(data))
        self.assertEqual(Slot.objects.get(pk=first.pk).vacancy, "missed")
        self.assertEqual(Slot.objects.get(pk=target.pk).manuscript_id, a.pk)
        self.post(dict(op="move", work=b.pk, target=Slot.objects.get(
            channel=self.channel, day=target.day+timedelta(days=1)).pk), 400)

    def test_temporary_slot_and_published_delete(self):
        for _ in range(2):
            self.change("extra", channel=self.channel.pk, day=self.today)
        slot = Slot.objects.filter(temporary=True).first()
        refresh_channel(self.channel, System.current())
        self.assertEqual(Slot.objects.filter(day=self.today, manuscript=None, temporary=True).count(), 2)
        work = self.works[2]
        old = work.slot
        self.change("assign", slot=slot.pk, chosen=work.pk)
        old.refresh_from_db()
        self.assertEqual(old.manuscript_id, self.works[3].pk)
        self.client.post(f"/manuscripts/{work.pk}/", {"action":"issue", "slot_id":slot.pk})
        work.refresh_from_db()
        self.assertEqual(work.state, "published")
        self.client.force_login(self.peer)
        self.post(dict(op="delete", slot=slot.pk), 403)
        self.client.force_login(self.editor)
        self.change("delete", slot=slot.pk)
        work.refresh_from_db()
        self.assertEqual(work.state, "pending")
        self.assertIsNone(work.published_at)
        self.undo()
        work.refresh_from_db()
        self.assertEqual(work.state, "published")
        self.assertTrue(work.slot.temporary)
        self.assertEqual(work.slot.pk, slot.pk)

    def test_conflict_and_disjoint_edits(self):
        a, b = self.works[:2]
        second = b.slot
        data = dict(op="pull", work=a.pk)
        data["ticket"] = self.post(data)["ticket"]
        self.client.force_login(self.peer)
        self.change("swap", slot=second.pk, chosen=a.pk)
        self.client.force_login(self.editor)
        self.post(data, 409)
        other = Channel.objects.create(name="其它栏目")
        extra = dict(op="extra", channel=other.pk, day=self.today)
        extra["ticket"] = self.post(extra)["ticket"]
        self.change("pull", work=b.pk)
        self.post(extra)
        self.assertEqual(Slot.objects.filter(channel=other).count(), 1)

    def test_settings_and_batch(self):
        settings = dict(op="settings", minutes=60)
        self.post(settings, 403)
        self.client.force_login(self.chief)
        self.change(**settings)
        self.client.force_login(self.editor)
        for work in self.works[:2]:
            self.change("pull", work=work.pk)
        self.assertEqual(Manuscript.objects.filter(state="withdrawn", resume_at=None).count(), 2)
        ids = ",".join(str(w.pk) for w in self.works[:2])
        self.post(dict(op="reset", ids=ids, minutes=1), 403)
        self.change("restore", ids=ids)
        self.assertEqual(Manuscript.objects.filter(state="pending").count(), 7)

    def test_temporary_removal_from_cooling_and_manual_exclusion(self):
        self.change("pull", work=self.works[0].pk)
        self.change("extra", channel=self.channel.pk, day=self.today)
        slot = Slot.objects.get(temporary=True)
        self.change("assign", slot=slot.pk, chosen=self.works[0].pk)
        refresh_channel(self.channel, System.current())
        slot.refresh_from_db()
        self.assertEqual(slot.manuscript_id, self.works[0].pk)
        self.assertIsNone(slot.manuscript.resume_at)
        self.assertEqual(stock_rows(self.today)[0]["extras"]["temp_used"], 1)


    def test_natural_gap_and_fixed_week(self):
        slot = self.works[1].slot
        self.change("swap", slot=slot.pk, chosen=self.works[2].pk)
        self.change("week", day=slot.day-timedelta(days=slot.day.weekday()))
        slot.refresh_from_db()
        self.assertFalse(slot.manual)
        self.undo()
        slot.refresh_from_db()
        self.assertTrue(slot.manual)
        self.change("unlock", slot=slot.pk)
        self.assertFalse(Slot.objects.get(pk=slot.pk).manual)

    def test_midnight_and_record_limits(self):
        work = self.works[1]
        slot_id = work.slot.pk
        self.change("pull", work=work.pk)
        Slot.objects.filter(pk=slot_id).update(day=self.today-timedelta(days=1))
        recover_due()
        self.assertEqual(Slot.objects.get(pk=work.slot.pk).vacancy, "missed")
        self.assertContains(self.client.get("/calendar/"), "撤稿区")

    def test_two_different_users_and_old_preview(self):
        work = self.works[0]
        body = dict(op="pull", work=work.pk)
        preview = self.post(body)
        self.client.force_login(self.peer)
        self.change("pull", work=work.pk)
        self.client.force_login(self.editor)
        self.post(dict(body, ticket=preview["ticket"]), 409)
        self.post(dict(op="settings", enabled=1, minutes=5), 403)

    def test_failure_mid_save_rolls_back_both_sides(self):
        first, second = self.works[:2]
        data = dict(op="swap", slot=first.slot.pk, chosen=second.pk)
        token = self.post(data)["ticket"]
        with patch("editorial.scheduling.CalendarChange.objects.create", side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                self.post(dict(data, ticket=token))
        self.assertEqual(Slot.objects.get(pk=first.slot.pk).manuscript_id, first.pk)
        self.assertEqual(Slot.objects.get(pk=second.slot.pk).manuscript_id, second.pk)

    def test_batch_is_folded_in_audit(self):
        self.change("swap", slot=self.works[0].slot.pk, chosen=self.works[2].pk)
        self.client.force_login(self.chief)
        page = self.client.get("/audit/")
        self.assertContains(page, "展开 2 篇变动")
        self.assertContains(page, self.works[0].title)
        self.assertContains(page, self.works[2].title)

    def test_publication_after_preview_prevents_undo(self):
        first, second = self.works[:2]
        slot = first.slot
        self.change("swap", slot=slot.pk, chosen=second.pk)
        data = dict(op="undo", batch=CalendarChange.objects.latest("pk").pk)
        data["ticket"] = self.post(data)["ticket"]
        self.client.post(f"/manuscripts/{second.pk}/", {"action": "issue", "slot_id":slot.pk})
        self.post(data, 409)
        second.refresh_from_db()
        self.assertEqual(second.state, "published")

    def test_end_of_day_roles_and_actor_binding(self):
        body = dict(op="extra", day=self.today, channel=self.channel.pk)
        body["ticket"] = self.post(body)["ticket"]
        self.client.force_login(self.peer)
        self.post(body, 409)
        self.client.force_login(self.editor)
        with patch("editorial.scheduling.timezone.localdate", return_value=self.today+timedelta(days=1)):
            self.post(body, 409)
        self.client.force_login(self.chief)
        body = dict(op="settings", minutes=39)
        body["ticket"] = self.post(body)["ticket"]
        Account.objects.filter(pk=self.chief.pk).update(role="editor")
        self.post(body, 403)
        self.assertFalse(Slot.objects.filter(temporary=True).exists())

    def test_expiry_loses_to_confirmed_extension_and_invalidates_late_extension(self):
        first = self.works[0]
        self.change("pull", work=first.pk)
        first.refresh_from_db()
        deadline = first.resume_at
        self.change("extend", ids=first.pk, minutes=10)
        with patch("editorial.scheduling.timezone.now", return_value=deadline):
            self.assertEqual(recover_due(), 0)
        data = dict(op="extend", ids=first.pk, minutes=3)
        data["ticket"] = self.post(data)["ticket"]
        with patch("editorial.scheduling.timezone.now", return_value=deadline + timedelta(minutes=11)):
            self.assertEqual(recover_due(), 1)
        self.post(data, 409)

    def test_join_queue_when_no_nearby_gaps_and_same_timestamp(self):
        first, second = self.works[:2]
        Manuscript.objects.filter(pk=second.pk).update(queue_time=first.queue_time)
        for i in range(14):
            stamp = timezone.now()
            Manuscript.objects.create(channel=self.channel, author=self.author, title=f"后续 {i}",
                                      first_received=stamp, queue_time=stamp)
        refresh_channel(self.channel, System.current())
        original = first.slot
        self.change("pull", work=first.pk)
        self.change("restore", ids=first.pk)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.slot.day, self.today + timedelta(days=1))
        self.assertEqual(second.slot.day, self.today + timedelta(days=2))
        self.assertEqual(Slot.objects.get(pk=original.pk).vacancy, "held")

    def test_all_roles_and_disjoint_previews(self):
        for role in ("editor", "chief", "admin", "owner"):
            actor = Account.objects.create_user(f"role-{role}", role=role)
            self.client.force_login(actor)
            self.assertContains(self.client.get("/calendar/"), "增设临时栏目")
            self.assertEqual(self.client.get("/withdrawals/").status_code, 200)
            self.post(dict(op="settings", enabled=1, minutes=5), 403 if role == "editor" else 200)
            response = self.client.get("/audit/")
            self.assertEqual(response.status_code, 403 if role == "editor" else 200)


@skipUnless(connection.vendor == "postgresql", "Two independent PostgreSQL transactions")
class CalendarConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.clients = [Client(), Client()]
        for number, client in enumerate(self.clients):
            client.force_login(Account.objects.create_user(f"user-{number}", role="editor"))
        self.works = []
        self.channels = []
        author = Author.objects.create(name="作者", pen="笔名")
        for index in range(2):
            channel = Channel.objects.create(name=f"栏目 {index}", weekdays=list(range(7)))
            self.channels.append(channel)
            for n in range(2):
                stamp = timezone.now()
                self.works.append(Manuscript.objects.create(title=f"{index}-{n}", author=author,
                                  channel=channel, first_received=stamp, queue_time=stamp))
            refresh_channel(channel, System.current())

    def race(self, operations):
        barrier = Barrier(2, timeout=10)
        def save(client, data):
            try:
                response = client.post("/calendar/action/", data)
                self.assertEqual(response.status_code, 200)
                ticket = response.json()["ticket"]
                barrier.wait()
                return client.post("/calendar/action/", dict(data, ticket=ticket)).status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            return sorted(pool.map(save, self.clients, operations))

    def test_competing_for_one_slot(self):
        target = Slot.objects.filter(channel=self.channels[0], manuscript=None).first()
        self.assertEqual(self.race([dict(op="move", work=w.pk, target=target.pk)
                                    for w in self.works[:2]]), [200, 409])

    def test_competing_for_one_work(self):
        targets = Slot.objects.filter(channel=self.channels[0], manuscript=None)[:2]
        self.assertEqual(self.race([dict(op="move", work=self.works[0].pk, target=t.pk)
                                    for t in targets]), [200, 409])

    def test_independent_commits_succeed(self):
        self.assertEqual(self.race([dict(op="pull", work=w.pk) for w in self.works[::2]]), [200, 200])

    def concurrently(self, left, right):
        barrier = Barrier(2, timeout=10)

        def job(fn):
            try:
                barrier.wait()
                return fn()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(job, (left, right)))

    def test_downloading_and_pulling_cannot_both_win(self):
        work = self.works[0]
        path = f"/manuscripts/{work.pk}/"
        incoming = Incoming.objects.create(subject="竞态", key="word", received=timezone.now())
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            item = Attachment.objects.create(incoming=incoming, name="sample.docx", size=4, digest="test",
                                            file=SimpleUploadedFile("sample.docx", b"test"))
            Version.objects.create(manuscript=work, number=1, attachment=item)
            response = self.clients[0].post(path, {"action": "claim"})
            self.assertEqual(b"".join(response.streaming_content), b"test")
            claim = dict(action="complete_download", receipt=response["X-Claim"], digest=item.digest)
            pull = dict(op="pull", work=work.pk)
            pull["ticket"] = self.clients[1].post("/calendar/action/", pull).json()["ticket"]
            claim_code, pull_code = self.concurrently(
                lambda: self.clients[0].post(path, claim).status_code,
                lambda: self.clients[1].post("/calendar/action/", pull).status_code)
        self.assertEqual(sorted([claim_code, pull_code]), [200, 409])
        work.refresh_from_db()
        self.assertEqual(work.state, "published" if claim_code == 200 else "cooling")

    def test_expiry_worker_and_extension_race(self):
        work = self.works[0]
        client = self.clients[0]
        pull = dict(op="pull", work=work.pk)
        pull["ticket"] = client.post("/calendar/action/", pull).json()["ticket"]
        self.assertEqual(client.post("/calendar/action/", pull).status_code, 200)
        work.refresh_from_db()
        due = work.resume_at
        body = dict(op="extend", ids=work.pk, minutes=3)
        body["ticket"] = client.post("/calendar/action/", body).json()["ticket"]
        clock = local()
        actual_now = timezone.now

        def scan():
            clock.at = due
            return recover_due()

        with patch("editorial.scheduling.timezone.now", side_effect=lambda: getattr(clock, "at", actual_now())):
            count, status = self.concurrently(scan, lambda: client.post("/calendar/action/", body).status_code)
        work.refresh_from_db()
        self.assertIn((count, status), [(1, 409), (0, 200)])
        self.assertEqual(work.resume_at, None if count else due+timedelta(minutes=3))
        self.assertEqual(work.state, "pending" if count else "cooling")
