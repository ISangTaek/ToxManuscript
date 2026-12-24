from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone

from .models import Account, ArticleStat, Publication, StatsArchive, StatsImportBatch
from .stats_import import file_day
from .test_stats import article, upload, workbook


class ArchiveTests(TestCase):
    url = "/stats/upload/"

    def setUp(self):
        self.actor = Account.objects.create_user("editor", role="editor")
        self.client.force_login(self.actor)
        self.today = timezone.localdate()
        self.day = self.today - timedelta(days=1)
        self.old = self.day - timedelta(days=7)

    def test_short_dates(self):
        for name in ["1223.xls", "1223 (2).xls", "12.23.xls", "统计12月23日.xls"]:
            self.assertEqual(file_day(name, date(2026, 12, 24))[0], date(2026, 12, 23))
        for name in ["1223.xls", "0230.xls", "0000.xls"]:
            self.assertIsNone(file_day(name, date(2026, 1, 2))[0])

    def test_names(self):
        for name in [
            "total_1795247820_1797839820.xls",
            "total_1795247820000_1797839820000 (1).xls",
            "数据20261221.xls",
            "2026-11-21至2026-12-21.xls",
            "报表2026年12月21日.xls",
            "未毒先知_推文统计_2026-12-21_批次00001.xls",
        ]:
            self.assertEqual(file_day(name, date(2026, 12, 31))[0], date(2026, 12, 21), name)
        for name in [
            "无日期",
            "2026-02-30",
            "20261001-20260930",
            "20260930另20261002",
            "20270101",
            "total_1797839820_1795247820",
        ]:
            self.assertIsNone(file_day(name + ".xls", date(2026, 12, 31))[0])

    def batch(self, *files, **kw):
        result = self.client.post(self.url, {"file": list(files), "auto_match": "1", **kw})
        return result.context["previews"]

    def confirm(self, items):
        return self.client.post(self.url, {"ticket": [i["ticket"] for i in items], "accept": "1"})

    def sample(self, day, n):
        return upload([article(1, self.old, n)], day)["file"]

    def undo(self, b):
        return self.client.post(f"/stats/history/{b.pk}/undo/", {"confirm": str(b.pk)})

    def test_bulk_and_calendar(self):
        items = self.batch(self.sample(self.today, 20), self.sample(self.day, 10))
        self.assertEqual(self.confirm(items).status_code, 302)
        self.assertEqual(self.confirm(items).status_code, 302)
        self.assertEqual(Publication.objects.count(), 1)
        self.assertEqual(ArticleStat.objects.count(), 2)
        for url in ("/stats/", self.url, "/stats/history/"):
            response = self.client.get(url)
            self.assertContains(response, "上传日历")
            self.assertEqual(response.context["done_days"], 1 + int(self.day.month == self.today.month))
        first = StatsImportBatch.objects.get(day=self.day)
        self.assertEqual(first.summary["seven"], 1)
        self.undo(first)
        self.assertEqual(ArticleStat.objects.get().read_count, 20)
        self.assertEqual(self.confirm(items).status_code, 409)

    def test_errors_and_duplicates(self):
        bad = self.sample(self.day, 1)
        bad.name = "2026-02-30.xls"
        items = self.batch(
            bad,
            upload([article(2, self.today), article(1, self.old)], self.day)["file"],
            self.sample(self.day, 2),
            self.sample(self.day, 3),
        )
        self.assertIn("日期", items[0]["problem"])
        self.assertIn("晚于", items[1]["problem"])
        self.assertTrue(items[2]["duplicate"])
        self.assertEqual(self.confirm(items[2:]).status_code, 400)
        self.assertFalse(ArticleStat.objects.exists())
        items = self.batch(self.sample(self.day, 5), self.sample(self.today, 5))
        self.assertTrue(items[0]["identical"])
        self.assertEqual(self.confirm(items).status_code, 400)
        self.assertEqual(self.confirm(items[:1]).status_code, 302)

    def add(self, row):
        resp = self.client.post(self.url, {"file": upload([row], self.day)["file"]})
        self.assertEqual(self.confirm([resp.context]).status_code, 302)
        return StatsImportBatch.objects.latest("pk")

    def test_repair(self):
        row = article(1, self.old, 10)
        first = self.add(row)
        response = self.client.get(f"/stats/history/{first.pk}/download/")
        self.assertEqual(b"".join(response.streaming_content), workbook([row]))
        self.assertContains(self.client.get("/stats/history/"), first.archive_name)
        edited = article(1, self.old, 30)
        edited[0] = "修正标题"
        last = self.add(edited)
        self.undo(first)
        self.assertEqual(ArticleStat.objects.get().read_count, 30)
        self.assertEqual(Publication.objects.get().title, edited[0])
        self.assertContains(self.client.get(f"/stats/history/{last.pk}/undo/"), "撤销")
        self.client.force_login(Account.objects.create_user("other", role="editor"))
        self.assertEqual(self.undo(last).status_code, 403)
        self.client.force_login(Account.objects.create_user("chief", role="chief"))
        self.undo(last)
        self.assertEqual(ArticleStat.objects.get().read_count, 10)
        self.assertEqual(Publication.objects.get().title, row[0])
        Publication.objects.update(claim_status="excluded")
        self.undo(first)
        self.assertFalse(Publication.objects.exists())
        self.add(row)
        self.assertEqual(Publication.objects.get().claim_status, "excluded")
        self.assertEqual(ArticleStat.objects.count(), 1)

    def test_legacy(self):
        batch = self.add(article(1, self.old))
        StatsArchive.objects.filter(batch=batch).delete()
        self.assertContains(self.client.get("/stats/history/"), "旧版未保存原件")
        self.undo(batch)
        self.assertFalse(ArticleStat.objects.exists())
