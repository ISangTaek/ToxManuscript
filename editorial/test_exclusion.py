from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from .models import Account, ArticleStat, Audit, Author, Publication
from .stats_reporting import report
from .test_stats import article, upload


class ExclusionTests(TestCase):
    def setUp(self):
        self.editor = Account.objects.create_user("editor", role="editor")
        self.client.force_login(self.editor)
        self.day = timezone.localdate()
        self.origin = self.day - timedelta(days=7)
        self.import_row(10)
        self.pub = Publication.objects.get()
        self.detail = f"/stats/claim/{self.pub.pk}/"
        self.url = self.detail + "exclusion/"

    def import_row(self, n):
        r = self.client.post(
            "/stats/upload/", dict(upload([article(1, self.origin, n)], self.day), auto_match="1")
        )
        self.assertEqual(
            self.client.post(
                "/stats/upload/", dict(ticket=r.context["ticket"], accept="1")
            ).status_code,
            302,
        )

    def test_exclude_restore_and_audit(self):
        self.assertContains(self.client.get("/stats/claim/"), "一键排除")
        self.client.post(self.url, dict(action="exclude", reason="转载", revision=0))
        self.import_row(20)
        self.pub.refresh_from_db()
        self.assertEqual(self.pub.claim_status, "excluded")
        self.assertEqual(self.pub.exclude_reason, "转载")
        self.assertEqual(self.pub.claimed_by, self.editor)
        self.assertEqual(report({})["pending"], 0)
        self.assertEqual(report({"mode": "latest"})["totals"]["read"], 20)
        self.assertEqual(report({"mode": "latest", "hide_excluded": "1"})["totals"]["count"], 0)
        self.assertContains(self.client.get("/stats/claim/?state=excluded&reason=转载"), "放回待处理区")
        self.assertNotContains(
            self.client.get("/stats/claim/?state=excluded&reason=其他"), "放回待处理区"
        )
        self.client.post(self.url, dict(action="restore", revision=1))
        self.client.post("/stats/claim/", dict(action="rematch"))
        self.pub.refresh_from_db()
        self.assertEqual(
            (self.pub.claim_status, self.pub.match_kind, self.pub.exclude_reason),
            ("pending", "blocked", ""),
        )
        self.assertEqual(ArticleStat.objects.count(), 1)
        for action in ["移入排除区", "放回待处理区"]:
            self.assertTrue(Audit.objects.filter(actor=self.editor, action=action).exists())
            self.assertTrue(self.pub.match_events.filter(actor=self.editor, action=action).exists())
            self.assertContains(self.client.get(self.detail), action)

    def test_claimed_and_stale(self):
        author = Author.objects.create(name="作者", pen="笔名")
        self.client.post(self.detail, dict(status="claimed", author=author.pk, revision=0))
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.post(self.url, dict(action="exclude", revision=0))
        self.assertEqual(report({})["totals"]["count"], 1)
        for url in ["/stats/", "/stats/report/", self.detail]:
            self.assertContains(self.client.get(url), "一键排除")
        self.client.post(self.url, dict(action="exclude", revision=1, reason="多人合作供稿"))
        self.assertFalse(report({})["authors"])
        self.assertEqual(report({})["totals"]["count"], 0)
        self.assertEqual(Publication.objects.get().exclude_reason, "多人合作供稿")
        self.client.post(self.url, dict(action="restore", revision=1))
        self.assertEqual(report({})["excluded"], 1)

    def test_default_reason_and_access(self):
        self.client.logout()
        self.client.post(self.url, dict(action="exclude", revision=0))
        self.assertEqual(report({})["pending"], 1)
        self.client.force_login(self.editor)
        r = self.client.post(
            self.url + "?state=pending", dict(action="exclude", revision=0, source="claim")
        )
        self.assertRedirects(r, "/stats/claim/?state=pending")
        self.assertEqual(Publication.objects.get().exclude_reason, "其他")
