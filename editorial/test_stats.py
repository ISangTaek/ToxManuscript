"""Synthetic BIFF workbooks only. No account exports are committed."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from . import stats_claims, stats_service
from .models import (
    Account,
    ArticleStat,
    Author,
    Channel,
    Manuscript,
    Publication,
    StatsImportBatch,
    System,
)
from .stats_import import HEADERS, parse_xls
from .stats_reporting import report


def article(n, day, read=80):
    return [
        f"测试推文 {n}",
        day.strftime("%Y%m%d"),
        day.isoformat() + " 12:00",
        read,
        1,
        0,
        35,
        0.05,
        0.375,
        f"http://mp.weixin.qq.com/s?__biz=example&mid=123&idx={n}&sn={n:032x}",
    ]


def workbook(rows, columns=None):
    import xlwt

    book = xlwt.Workbook()
    sheet = book.add_sheet("Test")
    for i, values in enumerate([list(HEADERS.values()), *rows], 2):
        for j, col in enumerate(columns or range(10), 1):
            sheet.write(i, j, values[col])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def upload(rows, day):
    return dict(file=SimpleUploadedFile("sample.xls", workbook(rows)), stat_day=day)


class StatisticsTests(TestCase):
    def setUp(self):
        self.chief = Account.objects.create_user("chief", role="chief")
        self.client.force_login(self.chief)
        self.today = timezone.localdate()
        self.origin = self.today - timedelta(days=7)
        self.a = Author.objects.create(name="同名", pen="甲")
        self.b = Author.objects.create(name="同名", pen="乙")
        self.one = article(1, self.origin)

    def ingest(self, rows, day=None, accept=True):
        res = self.client.post("/stats/upload/", upload(rows, day or self.today))
        self.assertIn("ticket", res.context)
        data = {"ticket": res.context["ticket"], "accept": "1" if accept else ""}
        return self.client.post("/stats/upload/", data)

    def test_columns_formats_and_rejected_values(self):
        self.one[1] = int(self.one[1])
        self.one[7] = "38%"
        rows, errors = parse_xls(workbook([self.one], list(reversed(range(10)))), self.today)
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["deliver_completion"], 0.38)
        self.assertEqual(rows[0]["read_completion"], 0.375)
        self.assertGreater(rows[0]["read_count"], rows[0]["deliver_count"])
        with self.assertRaises(ValidationError):
            parse_xls(workbook([self.one], range(9)), self.today)
        for i, bad in [(9, "https://example.test"), (3, -1), (3, "--"), (8, 1.5), (1, "missing")]:
            row = self.one.copy()
            row[i] = bad
            with self.assertRaises(ValidationError):
                parse_xls(workbook([row]), self.today)

    def test_batch_membership_survives_corrections(self):
        self.ingest([self.one])
        batch = StatsImportBatch.objects.get()
        self.ingest([article(1, self.origin, 90), article(2, self.origin)])
        result = self.client.get("/stats/claim/", {"batch": batch.pk, "state": "all"})
        self.assertEqual([p.idx for p in result.context["page"]], [1])
        self.assertEqual(ArticleStat.objects.count(), 2)

    def test_next_day_download_and_delayed_upload(self):
        cutoff = self.today - timedelta(days=3)
        downloaded = cutoff + timedelta(days=1)
        rows = [article(1, cutoff), article(2, downloaded - timedelta(days=7))]
        rows[0][2] = f"{cutoff} 23:59"
        data = upload(rows, cutoff)
        data.update(day_basis="next", collected_time="00:01")
        r = self.client.post("/stats/upload/", data)
        self.assertEqual(r.context["day"], downloaded)
        self.assertEqual(r.context["summary"]["valid"], 2)
        self.assertEqual(r.context["summary"]["seven"], 1)
        self.assertEqual(r.context["summary"]["errors"], [])
        self.client.post("/stats/upload/", {"ticket": r.context["ticket"]})
        batch = StatsImportBatch.objects.get()
        self.assertEqual(batch.day, downloaded)
        self.assertEqual(batch.summary["report_end"], cutoff.isoformat())
        self.assertEqual(ArticleStat.objects.filter(stat_day=downloaded).count(), 2)
        self.assertContains(self.client.post("/stats/upload/", upload(rows, downloaded)), "无需重复")

    def test_date_mismatch_and_future_download(self):
        data = upload([self.one], self.today)
        data["day_basis"] = "next"
        self.assertContains(self.client.post("/stats/upload/", data), "次日尚未到")
        data = upload([self.one, article(2, self.today)], self.today)
        data["collected_time"] = "06:00"
        r = self.client.post("/stats/upload/", data)
        self.assertContains(r, "继续导入将跳过")
        self.assertContains(r, f"{self.today} 12:00")
        self.assertEqual(r.context["summary"]["valid"], 1)
        self.assertFalse(ArticleStat.objects.exists())

    def test_date_and_cutoff(self):
        self.assertContains(self.client.get("/stats/upload/"), f'value="{self.today.isoformat()}"')
        self.ingest([article(1, self.today)])
        self.assertEqual(report({"mode": "latest", "until": self.origin.isoformat()})["pending"], 0)
        self.assertEqual(report({})["gaps"][0].issue, "未满七天")

    def test_upload_preview_exception_and_duplicate(self):
        other = article(2, self.origin)
        other[3] = "--"
        r = self.client.post("/stats/upload/", upload([self.one, other], self.today))
        self.assertContains(r, "第 5 行")
        self.assertFalse(Publication.objects.exists())
        data = {"ticket": r.context["ticket"]}
        self.client.post("/stats/upload/", data)
        self.assertFalse(Publication.objects.exists())
        for _ in range(2):
            self.assertEqual(
                self.client.post("/stats/upload/", dict(data, accept="1")).status_code, 302
            )
        self.assertEqual(StatsImportBatch.objects.count(), 1)
        self.assertEqual(ArticleStat.objects.count(), 1)
        self.assertContains(
            self.client.post("/stats/upload/", upload([self.one, other], self.today)), "无需重复"
        )

    def test_daily_dedup_and_csv(self):
        for offset, reads in [(-1, 10), (0, 20), (-2, 5)]:
            self.ingest(
                [article(1, self.origin, reads), article(2, self.origin, 40)],
                self.today + timedelta(days=offset),
            )
        self.assertEqual(ArticleStat.objects.count(), 6)
        self.assertEqual(report({})["totals"]["count"], 0)
        for p, person in zip(Publication.objects.all(), [self.a, self.b]):
            stats_claims.claim(self.chief, p.pk, dict(status="claimed", author=person.pk, revision="0"))
        seven = report({})
        self.assertEqual(seven["totals"]["count"], 2)
        self.assertEqual(seven["totals"]["read"], 60)
        self.assertEqual(seven["totals"]["deliveries"], 35)
        self.assertEqual(len(seven["authors"]), 2)
        earlier = report({"mode": "latest", "until": (self.today - timedelta(days=1)).isoformat()})
        self.assertEqual(earlier["totals"]["read"], 50)
        for path in ("report", "authors"):
            r = self.client.get(f"/stats/{path}/?export=1")
            self.assertEqual(len(r.content.decode().splitlines()), 3)

    def test_missing_is_not_zero_and_excluded_is_operational(self):
        System.objects.update_or_create(pk=1, defaults={"stats_start": self.origin})
        self.ingest([article(1, self.origin - timedelta(days=1)), article(2, self.origin, 0)])
        self.assertEqual(report({})["missing"], 1)
        p = Publication.objects.get(idx=2)
        stats_claims.claim(self.chief, p.pk, dict(status="excluded", reason="通知", revision="0"))
        self.assertEqual(report({"mode": "latest"})["totals"]["count"], 2)
        self.assertEqual(report({})["excluded"], 1)

    def test_history_protection_and_late_edits(self):
        self.ingest([self.one])
        p = Publication.objects.get()
        stamp = timezone.now() - timedelta(days=20)
        work = Manuscript.objects.create(
            title="四文连读",
            author=self.a,
            first_received=stamp,
            queue_time=stamp,
            published_at=stamp,
            channel=Channel.objects.create(name="速读"),
            state="published",
        )
        url = f"/stats/claim/{p.pk}/"
        data = dict(work=work.pk, status="claimed", revision=0)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.a.active = False
        self.a.save()
        self.assertContains(self.client.get(url), work.title)
        p.refresh_from_db()
        old = p.claimed_at
        self.client.post(
            url, dict(status="claimed", author=self.a.pk, channel=work.channel_id, revision=1)
        )
        self.client.post(url, dict(status="excluded", revision=1))
        p.refresh_from_db()
        self.assertEqual(p.claimed_at, old)
        self.assertEqual(p.author, self.a)
        self.assertEqual(p.manuscripts.get(), work)

    def test_same_day_revision_and_stale_preview(self):
        self.ingest([self.one])
        p = Publication.objects.get()
        stats_claims.claim(self.chief, p.pk, dict(status="claimed", author=self.a.pk, revision="0"))
        r = self.client.post("/stats/upload/", upload([article(1, self.origin, 150)], self.today))
        self.ingest([article(1, self.origin, 100)])
        stale = self.client.post("/stats/upload/", dict(ticket=r.context["ticket"], accept=1))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(ArticleStat.objects.get().read_count, 100)
        self.assertEqual(Publication.objects.get().author, self.a)

    def test_actor_and_rollback(self):
        r = self.client.post("/stats/upload/", upload([self.one], self.today))
        token = r.context["ticket"]
        other = Account.objects.create_user("admin", role="admin")
        with self.assertRaises(PermissionDenied):
            stats_service.commit(other, token, True)
        with patch("editorial.stats_service.audit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                stats_service.commit(self.chief, token, True)
        self.assertFalse(Publication.objects.exists())
        self.assertFalse(StatsImportBatch.objects.exists())

    def test_editor_import_and_claim(self):
        editor = Account.objects.create_user("editor-upload", role="editor")
        self.client.force_login(editor)
        self.assertContains(self.client.get("/"), "/stats/upload/")
        self.assertNotContains(self.client.get("/stats/history/"), "保存提醒")
        self.assertEqual(self.client.post("/stats/history/", {"hour": 1}).status_code, 403)
        self.ingest([self.one], self.today - timedelta(days=1))
        self.ingest([article(1, self.origin, 85)])
        self.ingest([article(1, self.origin, 90)])
        pub = Publication.objects.get()
        self.assertEqual(pub.stats.count(), 2)
        self.assertEqual(pub.stats.get(stat_day=self.today).read_count, 90)
        self.assertEqual(StatsImportBatch.objects.filter(actor=editor).count(), 3)
        self.assertEqual(
            self.client.post(
                f"/stats/claim/{pub.pk}/", dict(status="claimed", author=self.a.pk, revision=0)
            ).status_code,
            302,
        )
        pub.refresh_from_db()
        self.assertEqual(pub.claimed_by, editor)
        editor.is_active = False
        editor.save()
        with self.assertRaises(PermissionDenied):
            stats_service.authorize(editor)

    def test_roles(self):
        self.ingest([self.one])
        for role in ("owner", "admin", "editor", "chief"):
            self.client.force_login(Account.objects.create_user("user" + role, role=role))
            for url in (
                "",
                "history/",
                "claim/",
                "upload/",
                "report/",
                "authors/",
                "report/?export=1",
                "authors/?export=1",
                f"claim/{Publication.objects.get().pk}/",
            ):
                response = self.client.get("/stats/" + url)
                self.assertEqual(response.status_code, 200)
                if "export=" in url:
                    self.assertTrue(response["Content-Type"].startswith("text/csv"))
                    self.assertIn("attachment", response["Content-Disposition"])
                elif not url:
                    self.assertContains(response, "/stats/report/")
                    self.assertContains(response, "/stats/authors/")


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL transactions")
class ConcurrentClaimTests(TransactionTestCase):
    def test_independent_and_same_article(self):
        users = [Account.objects.create_user(f"u{i}", role="chief") for i in range(2)]
        authors = [Author.objects.create(name="同名", pen=f"p{i}") for i in range(2)]
        pubs = [Publication.objects.create(sn=str(i), title=str(i)) for i in range(3)]

        def race(ids):
            barrier = Barrier(2, timeout=10)

            def run(i):
                try:
                    barrier.wait()
                    return stats_claims.claim(
                        users[i], ids[i], dict(status="claimed", author=authors[i].pk, revision="0")
                    )
                except stats_service.Conflict:
                    return False
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(2) as pool:
                return sum(pool.map(run, range(2)))

        self.assertEqual(race([pubs[0].pk] * 2), 1)
        self.assertEqual(race([pubs[1].pk, pubs[2].pk]), 2)
