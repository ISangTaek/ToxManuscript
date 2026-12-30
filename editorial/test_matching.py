from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from . import stats_claims, stats_service
from . import stats_matching as matching
from .models import Account, Author, Channel, Manuscript, MatchEvent, Publication
from .test_stats import article, upload

TITLE = "环境污染物暴露对肝脏代谢功能的长期影响"


class MatchTests(TestCase):
    def setUp(self):
        self.editor = Account.objects.create_user("matching", role="editor")
        self.client.force_login(self.editor)
        self.a = Author.objects.create(name="测试作者", pen="测试笔名", pen_aliases="Former")
        self.c = Channel.objects.create(name="论文解析", aliases="论文精读")
        self.now = timezone.now()
        self.w = self.work("论文解析-Former-" + TITLE + "-终稿.docx")

    def work(self, title):
        return Manuscript.objects.create(
            title=title,
            state="published",
            author=self.a,
            channel=self.c,
            queue_time=self.now,
            first_received=self.now,
        )

    def pub(self, n=1, title=TITLE):
        return Publication.objects.create(sn=str(n), title=title, published_at=self.now)

    def preview(self, enabled=True):
        today = timezone.localdate()
        row = article(1, today - timedelta(days=7))
        row[0] = "论文精读｜" + TITLE
        data = upload([row], today)
        if enabled:
            data.update(auto_match="on")
        return self.client.post("/stats/upload/", data)

    def test_preview_commit_and_undo(self):
        r = self.preview()
        self.assertContains(r, "预计自动匹配 1")
        self.assertFalse(Publication.objects.exists())
        self.client.post("/stats/upload/", {"ticket": r.context["ticket"]})
        p = Publication.objects.get()
        self.assertEqual(
            (p.match_kind, p.author, p.channel, p.manuscripts.get()), ("auto", self.a, self.c, self.w)
        )
        url = f"/stats/claim/{p.pk}/"
        self.assertContains(self.client.get(url), "撤销匹配")
        self.client.post(url, dict(status="pending", revision=p.revision, clear="1", unlink="1"))
        self.client.post("/stats/claim/", {"action": "rematch"})
        p.refresh_from_db()
        self.assertEqual((p.author, p.match_kind, p.manuscripts.count()), (None, "blocked", 0))
        self.assertEqual(p.match_events.count(), 2)
        self.assertContains(self.client.get("/stats/claim/?state=review"), "人工保护")

    def test_changed_preview(self):
        ticket = self.preview().context["ticket"]
        self.work(TITLE)
        self.assertEqual(self.client.post("/stats/upload/", {"ticket": ticket}).status_code, 409)
        self.assertFalse(Publication.objects.exists())

    def test_off_then_rematch(self):
        ticket = self.preview(False).context["ticket"]
        self.client.post("/stats/upload/", {"ticket": ticket})
        self.assertIsNone(Publication.objects.get().author)
        matching.rematch(self.editor, dry=True)
        self.assertFalse(MatchEvent.objects.exists())
        matching.rematch(self.editor)
        matching.rematch(self.editor)
        self.assertEqual(MatchEvent.objects.count(), 1)

    def test_conflicts(self):
        p = self.pub()
        for state in ["withdrawn", "pending", "working", "cooling", "review", "revision"]:
            self.w.state = state
            self.w.save()
            self.assertEqual(matching.Index().decide(p)["kind"], "review")
        self.w.state = "published"
        self.w.save()
        Author.objects.create(name="另一作者", pen="其他署名")
        p.title = "其他署名｜" + TITLE
        self.assertEqual(matching.Index().decide(p)["kind"], "review")
        p.title = TITLE
        self.work(TITLE)
        self.assertEqual(matching.Index().decide(p)["kind"], "review")

    def test_collision_and_repost(self):
        first, second = self.pub(), self.pub(2)
        self.assertEqual(matching.summary(matching.rematch(self.editor))["review"], 2)
        stats_claims.claim(self.editor, first.pk, dict(status="claimed", work=self.w.pk, revision="0"))
        self.assertEqual(matching.Index().decide(second)["kind"], "review")
        self.assertEqual(matching.rematch(self.editor)["2"]["kind"], "review")
        first.refresh_from_db()
        self.assertEqual(first.match_kind, "manual")

    def test_link_priority_and_science(self):
        p = self.pub(title="完全改写的标题")
        self.w.article_url = "https://mp.weixin.qq.com/s?sn=1"
        self.w.save()
        self.assertEqual(matching.Index().decide(p)["level"], "S")
        self.w.article_url = ""
        self.w.title = "PM2.5与IL-6和HepG2的相关性" + TITLE
        self.w.save()
        p.title = "论文解析｜" + self.w.title.replace("IL-6", "IL-8")
        info = matching.Index().decide(p)
        self.assertIn("pm2.5与il-8和hepg2", info["core"])
        self.assertEqual(info["kind"], "review")

    def test_strong_evidence(self):
        p = self.pub(title="论文解析｜" + TITLE + "性")
        self.assertEqual(matching.Index().decide(p)["level"], "B")
        p.title = TITLE + "性"
        self.assertEqual(matching.Index().decide(p)["kind"], "review")

    def test_bulk_rechecks_and_rollback(self):
        work2 = self.work("另一种完全不同的稿件标题与研究方向")
        self.pub(title=TITLE + "的")
        self.pub(2, title=work2.title + "的")
        matching.rematch(self.editor)
        result = self.client.get("/stats/claim/?state=review")
        tokens = [x.token for x in result.context["page"]]
        self.assertEqual(len(tokens), 2)
        work2.state = "pending"
        work2.save()
        with self.assertRaises(stats_service.Conflict):
            stats_claims.confirm_selected(self.editor, tokens)
        self.assertFalse(Publication.objects.filter(claim_status="claimed").exists())
        work2.state = "published"
        work2.save()
        self.client.post("/stats/claim/", dict(action="confirm", selected=tokens))
        self.assertEqual(Publication.objects.filter(match_kind="manual").count(), 2)

    def test_list_inline_confirm_accepts_conflicted_recommendation(self):
        other = Author.objects.create(name="另一位作者", pen="别的署名")
        twin = self.work("论文解析-别的署名-" + TITLE + "-修订.docx")
        twin.author = other
        twin.save(update_fields=["author"])
        self.pub()
        matching.rematch(self.editor)
        p = Publication.objects.get()
        self.assertEqual(p.match_kind, "review")
        self.assertIn("多个相近候选", p.match_info["conflicts"])

        listing = self.client.get("/stats/claim/?state=review")
        self.assertContains(listing, "一键确认本页推荐")
        tokens = [x.token for x in listing.context["page"]]
        self.assertEqual(len(tokens), 1)
        self.client.post("/stats/claim/", dict(action="confirm_page", page_selected=tokens))
        p.refresh_from_db()
        self.assertEqual(p.match_kind, "manual")
        self.assertEqual(p.author, self.a)
        self.assertEqual(p.manuscripts.get().pk, p.match_info["work"])

    def test_inline_confirm_rejects_already_linked_work(self):
        self.pub(1)
        self.pub(2)
        matching.rematch(self.editor)
        listing = self.client.get("/stats/claim/?state=review")
        tokens = [x.token for x in listing.context["page"]]
        self.assertEqual(len(tokens), 2)
        with self.assertRaises(stats_service.Conflict):
            stats_claims.confirm_selected(self.editor, tokens)
        self.assertEqual(Publication.objects.filter(match_kind="manual").count(), 0)
