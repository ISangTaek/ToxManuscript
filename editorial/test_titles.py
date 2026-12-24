from tempfile import TemporaryDirectory
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from .models import (
    Account,
    Author,
    Channel,
    Version,
    Incoming,
    Attachment,
    Manuscript,
    Publication,
    System,
)
from .mailbox import docx
from .word_titles import backfill, Directory, populate
from .stats_matching import Index, rematch, decide_many
from .workflow import file_manuscript

TITLE = "毒理学中 PM2.5 与 IL-6 的环境影响"


class TitleTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=folder.name))
        self.editor = Account.objects.create_user("title-editor", role="editor")
        self.client.force_login(self.editor)
        self.a = Author.objects.create(name="测试作者", pen="示例", pen_aliases="Former")
        self.c = Channel.objects.create(name="文献速读")
        now = timezone.now()
        self.mail = Incoming.objects.create(key="e", subject="附件", received=now)
        self.w = Manuscript.objects.create(
            title="登记名称",
            author=self.a,
            channel=self.c,
            first_received=now,
            queue_time=now,
            state="published",
        )
        self.v = self.version(1, TITLE)

    def version(self, n, title, sign="Former"):
        raw = docx(
            "————————", "文献速读\n" + title + "\n作者：" + sign + "    编辑：编辑甲\n正文段落。"
        )
        att = Attachment.objects.create(
            incoming=self.mail,
            name=f"投稿文件附件名称{n}.docx",
            file=ContentFile(raw, name="file.docx"),
            size=len(raw),
            digest=str(n),
        )
        return Version.objects.create(manuscript=self.w, attachment=att, number=n)

    def test_extract_and_search(self):
        self.assertEqual(backfill(self.editor)["auto"], 1)
        self.v.refresh_from_db()
        self.assertEqual(
            (self.v.body_title, self.v.byline, self.v.title_note), (TITLE, "Former", "第 3 段")
        )
        pub = Publication.objects.create(
            sn="a", title="正式发表标题", claim_status="claimed", author=self.a
        )
        pub.manuscripts.add(self.w)
        for q in ("PM2.5", "登记名称", "投稿文件", "Former", "正式发表", "测试作者", "示例"):
            r = self.client.get("/manuscripts/published/", {"q": q})
            self.assertContains(r, pub.title)
        self.assertContains(self.client.get(f"/manuscripts/{self.w.pk}/"), TITLE)

    def test_published_version_historical_candidate(self):
        newer = self.version(2, "后来另一篇调整过的完全不同的文章")
        self.w.published_version = self.v
        self.w.save()
        backfill(None)
        self.w.refresh_from_db()
        self.assertEqual(self.w.display_title, TITLE)
        p = Publication.objects.create(title=TITLE, sn="one")
        d = Index().decide(p)
        self.assertEqual((d["kind"], d["source"], d["version"]), ("auto", "Word 正文标题", 1))
        newer.refresh_from_db()
        p.title = newer.body_title
        self.assertEqual(Index().decide(p)["kind"], "review")
        self.assertEqual(len(Index().ranked(p)), 1)

    def test_manual_protection_and_stale(self):
        url = f"/versions/{self.v.pk}/title/"
        self.client.post(url, dict(action="edit", title="人工修正的有效标题", revision=0))
        self.client.post(url, dict(action="edit", title="过期", revision=0))
        self.client.post(url, dict(action="extract", revision=1))
        self.assertFalse(backfill(self.editor))
        self.v.refresh_from_db()
        self.assertEqual(self.v.body_title, "人工修正的有效标题")
        self.assertEqual(self.w.display_title, self.v.body_title)
        self.assertEqual(self.w.title, "登记名称")

    def test_byline_conflict(self):
        self.version(2, TITLE, "不明作者")
        backfill(None)
        self.assertContains(self.client.get("/manuscripts/published/?titles=1"), "署名待核实")
        self.assertEqual(Index().decide(Publication(sn="sn", title=TITLE))["kind"], "review")

    def test_split_repost_protection(self):
        backfill(None)
        p = Publication.objects.create(sn="a", title=TITLE)
        Publication.objects.create(sn="b", title=TITLE)
        self.assertEqual(decide_many([p])["a"]["kind"], "review")
        rematch(self.editor)
        self.assertFalse(Publication.objects.filter(claim_status="claimed").exists())

    def test_new_and_revised(self):
        system = System.current()

        def register(n, revision=None):
            v = self.version(n, TITLE + str(n))
            a = v.attachment
            v.delete()
            return file_manuscript(self.mail, a, self.a, self.c, "稿件", self.editor, system, revision)

        work = register(2)
        self.assertEqual(work.display_title, TITLE + "2")
        work.state = "revision"
        work.save()
        work = register(3, work)
        self.assertEqual(work.display_title, TITLE + "3")
        self.assertEqual(work.versions.get(number=1).body_title, TITLE + "2")
        system.auto_titles = False
        self.assertEqual(register(4).current.title_state, "new")

    def test_failed_document(self):
        self.v.attachment.file.save("broken.docx", ContentFile(b"bad"))
        populate(self.v, Directory())
        self.assertEqual(self.v.title_state, "failed")
        self.assertEqual(self.w.display_title, self.w.title)

    def test_textbox_and_footer(self):
        from io import BytesIO
        from zipfile import ZipFile

        stream = BytesIO()
        with ZipFile(stream, "w") as z:
            body = "<p><drawing><txbxContent><p><r><t>顶刊视角 三文连读</t></r></p><p><r><t>三文连读专题的完整总标题</t></r></p></txbxContent></drawing></p>"
            body += "<p><r><t>正文内容部分</t></r></p>" * 15
            body += "<p><r><t>作者：Former    编辑：样例</t></r></p>"
            z.writestr("word/document.xml", f"<document><body>{body}</body></document>")
        self.v.attachment.file.save("boxes.docx", ContentFile(stream.getvalue()))
        populate(self.v, Directory())
        self.assertEqual(self.v.body_title, "三文连读专题的完整总标题")
        self.assertEqual(self.v.byline, "Former")

    def test_byline_does_not_replace_known_sender(self):
        from .classification import SubmissionMatcher

        self.a.emails.create(address="one@example.org", primary=True)
        other = Author.objects.create(name="其他作者", pen="other")
        other.emails.create(address="two@example.org", primary=True)
        self.mail.sender = "two@example.org"
        self.mail.subject = "文献速读"
        self.v.delete()  # Simulate an attachment before registration.
        _, decisions = SubmissionMatcher().decisions(self.mail)
        self.assertIn("正文署名与发件邮箱不一致，请核对代投", decisions[0][-1])
