from datetime import date, timedelta
from email.message import EmailMessage
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import call, patch
from zipfile import ZipFile

from django.conf import settings
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .mailbox import collect_mail_if_due, docx, encrypt_token, ingest, mail_token, sample_mail
from .models import Account, Assignment, Audit, Author, Campaign, Channel, Incoming, Manuscript, Reminder, Slot, System
from .workflow import advance_campaign, refresh_channel, round_end


class WorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        today = timezone.localdate()
        cls.editor = Account.objects.create_user("editor-test", password="TestPass!301", role="editor")
        cls.chief = Account.objects.create_user("chief-test", role="chief")
        cls.admin = Account.objects.create_user("admin-test", role="admin")
        cls.author = Author.objects.create(name="测试作者", pen="纸一", email="author@example.test")
        cls.channel = Channel.objects.create(name="论文解析", aliases="单篇精读", weekdays=list(range(7)))
        cls.policy = Channel.objects.create(name="政策法规追踪", weekdays=[1])
        cls.campaign = Campaign.objects.create(name="双周", channel=cls.channel, start=today - timedelta(days=3),
                                               cadence="fortnight", quota=2)
        cls.campaign.authors.add(cls.author)
        advance_campaign(cls.campaign, today)
        for channel in (cls.channel, cls.policy):
            refresh_channel(channel, System.current())

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        override = override_settings(MEDIA_ROOT=directory.name, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
        override.enable()
        self.addCleanup(override.disable)
        self.client.force_login(self.editor)

    def sample(self, name, minutes=0, subject=None):
        incoming, _ = sample_mail(self.author.email, subject or f"【单篇精读】{name}", name,
                                  timezone.now() + timedelta(minutes=minutes))
        return Manuscript.objects.filter(versions__attachment__incoming=incoming).first(), incoming

    def test_roles_have_distinct_homes_and_server_side_restrictions(self):
        self.assertContains(self.client.get("/"), "今日编务")
        self.assertNotContains(self.client.get("/"), "征稿周期")
        self.assertEqual(self.client.get("/campaigns/").status_code, 403)
        self.assertEqual(self.client.post("/settings/accounts/new/").status_code, 403)
        self.client.force_login(self.chief)
        home = self.client.get("/")
        self.assertContains(home, "供稿总览")
        upcoming = Slot.objects.filter(channel=self.policy, day__gte=timezone.localdate()).first()
        self.assertContains(home, f"?date={upcoming.day.isoformat()}")
        self.assertNotContains(home, "账号与角色")
        self.assertEqual(self.client.get("/mail/").status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/"), "系统管理")
        response = self.client.post("/settings/accounts/new/", {
            "username": "new-editor", "first_name": "新编辑", "role": "editor",
            "is_active": "on", "password": "Editorial!941-local",
        })
        self.assertRedirects(response, "/settings/accounts/")
        self.client.logout()
        self.assertTrue(self.client.login(username="new-editor", password="Editorial!941-local"))
        self.assertContains(self.client.get("/"), "今日编务")

    def test_manual_sort_download_and_revision_keeps_credit(self):
        _, pending = self.sample("未标注", subject="投稿 · 无栏目")
        self.assertEqual(pending.state, Incoming.State.PENDING)
        self.assertContains(self.client.get(reverse("triage", args=[pending.pk])), "未识别栏目")
        self.client.post(reverse("triage", args=[pending.pk]), {
            "attachment": pending.attachments.get().pk, "author": self.author.pk, "channel": self.channel.pk,
            "title": "分拣后的稿件", "action": "file",
        })
        first = Manuscript.objects.get(title="分拣后的稿件")
        self.assertEqual(first.state, Manuscript.State.REVIEW)
        self.client.post(reverse("manuscript", args=[first.pk]), {"action": "approve"})
        first.refresh_from_db()
        att = first.current.attachment
        response = self.client.get(reverse("download", args=[att.pk]))
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(b"".join(response.streaming_content))) as file:
            self.assertIn("word/document.xml", file.namelist())
        second, _ = self.sample("后续稿件", 1)
        original_day = first.slot.day
        self.client.post(reverse("manuscript", args=[first.pk]), {"action": "revise", "note": "请补充研究方法。"})
        first.refresh_from_db()
        self.assertEqual(first.state, "revision")
        self.assertIsNotNone(first.assignment)
        second.refresh_from_db()
        self.assertEqual(second.slot.day, original_day)
        _, revised = self.sample("rev-2", 2, "【论文解析】分拣后的稿件返修")
        self.client.post(reverse("triage", args=[revised.pk]), {
            "action": "file", "attachment": revised.attachments.get().pk, "author": self.author.pk,
            "channel": self.channel.pk, "revision": first.pk,
        })
        first.refresh_from_db()
        self.assertEqual(first.current.number, 2)
        self.assertEqual(first.assignment.manuscripts.count(), 2)
        self.assertGreater(first.slot.day, second.slot.day)
        self.assertTrue(Audit.objects.filter(manuscript=first, actor=self.editor, action="登记返修").exists())

    def test_schedule_preview_keeps_ready_editor_when_shifting(self):
        first, _ = self.sample("今日稿", 0)
        second, _ = self.sample("急稿", 1)
        path = reverse("manuscript", args=[first.pk])
        self.client.post(path, {"action": "claim"})
        self.client.post(path, {"action": "finish"})
        plan = {"version": System.current().calendar_version, "work": second.pk, "target": first.slot.pk}
        original_day = first.slot.day
        self.assertContains(self.client.get("/calendar/"), "今日稿")
        preview = self.client.post("/calendar/move/", plan)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(len(preview.json()["changes"]), 2)
        self.assertEqual(Slot.objects.get(manuscript=first).day, original_day)
        self.assertEqual(self.client.post("/calendar/move/", {**plan, "commit": "1"}).status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.state, "ready")
        self.assertEqual(first.editor, self.editor)
        self.assertGreater(first.slot.day, original_day)
        self.assertEqual(Slot.objects.get(manuscript=second).day, original_day)
        self.assertEqual(self.client.post("/calendar/move/", {**plan, "commit": "1"}).status_code, 409)

    def test_confirm_published_frees_slot_and_moves_manuscript_to_archive(self):
        work, _ = self.sample("已发表样稿")
        successor, _ = self.sample("后续排期样稿", 1)
        slot = work.slot
        date = slot.day.isoformat()
        page = self.client.get(reverse("manuscript", args=[work.pk]))
        self.assertContains(page, 'class="button publish"')
        self.assertContains(page, "确认已发表")
        self.assertRedirects(self.client.post(reverse("manuscript", args=[work.pk]), {
            "action": "publish", "published_day": date, "article_url": "https://example.com/article",
        }), reverse("published_manuscripts"))
        work.refresh_from_db()
        slot.refresh_from_db()
        self.assertEqual(work.state, Manuscript.State.PUBLISHED)
        self.assertEqual(work.published_version, work.current)
        self.assertEqual(slot.manuscript_id, successor.pk)
        self.assertFalse(Slot.objects.filter(manuscript=work).exists())
        self.assertNotContains(self.client.get(reverse("manuscripts")), work.title)
        archive = self.client.get(reverse("published_manuscripts"), {"date": date})
        self.assertContains(archive, work.title)
        self.assertContains(archive, "https://example.com/article")

    def test_reminder_draft_sends_only_on_confirmation_and_only_once(self):
        task = Assignment.objects.get(author=self.author)
        response = self.client.post("/reminders/", {"tasks": [task.pk]})
        self.assertEqual(response.status_code, 302)
        record = Reminder.objects.get()
        self.assertEqual(record.state, "draft")
        self.assertContains(self.client.get(response.url), "还需 2 篇")
        self.client.post(response.url, {"reminders": [record.pk]})
        self.client.post(response.url, {"reminders": [record.pk]})
        record.refresh_from_db()
        self.assertEqual(record.state, "sent")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.author.email])

    def test_identical_mail_does_not_duplicate_and_same_word_needs_triage(self):
        message = EmailMessage()
        message["From"] = self.author.email
        message["Subject"] = "【论文解析】重复文件"
        message.set_content("测试邮件")
        message.add_attachment(docx("稿件", "示例。"), maintype="application", subtype="octet-stream", filename="word.docx")
        raw = message.as_bytes()
        item, new = ingest(raw, timezone.now())
        self.assertTrue(new)
        self.assertEqual(ingest(raw, timezone.now()), (item, False))
        message["Message-ID"] = "<another@example.test>"
        copy, _ = ingest(message.as_bytes(), timezone.now())
        self.assertIn("Word 与既有稿件相同", copy.reason)
        self.assertEqual(copy.state, "pending")

    def test_multiword_mail_uses_attachment_channel_and_author_byline(self):
        contributor = Author.objects.create(
            name="另一作者", pen="Second", pen_aliases="SecondPen", email="other@example.test",
        )
        message = EmailMessage()
        message["From"] = self.author.email
        message["Subject"] = "【论文解析】两篇投稿"
        message.set_content("见附件")
        for filename, byline in [
            ("论文解析-第一份.docx", self.author.pen),
            ("政策法规追踪-第二份.docx", "SecondPen"),
            ("论文解析-第三份.docx", "Unregistered"),
        ]:
            message.add_attachment(docx(filename, f"作者：{byline}"), maintype="application",
                                   subtype="octet-stream", filename=filename)
        item, _ = ingest(message.as_bytes(), timezone.now(), historical=True)
        self.assertEqual(item.state, "pending")
        self.assertIn("Unregistered", item.reason)
        self.assertEqual(set(Manuscript.objects.values_list("author_id", "channel_id", "state")), {
            (self.author.pk, self.channel.pk, "review"), (contributor.pk, self.policy.pk, "review"),
        })
        from .classification import register_pending

        self.assertEqual(register_pending(), 0)
        self.assertEqual(Manuscript.objects.count(), 2)

    def test_shared_mail_channel_registers_each_word_with_its_own_title(self):
        message = EmailMessage()
        message["From"] = self.author.email
        message["Subject"] = "【论文解析】合集投稿"
        message.set_content("见附件")
        for title in ("第一篇解读", "第二篇解读"):
            message.add_attachment(docx(title, "测试内容"), maintype="application",
                                   subtype="octet-stream", filename=f"{title}.docx")
        message.add_attachment(b"other file", maintype="text", subtype="plain", filename="说明.txt")
        item, _ = ingest(message.as_bytes(), timezone.now())
        self.assertEqual(item.state, Incoming.State.FILED)
        self.assertCountEqual(Manuscript.objects.values_list("title", "channel_id"), [
            ("第一篇解读", self.channel.pk), ("第二篇解读", self.channel.pk),
        ])

    def test_manually_registering_one_word_keeps_siblings_and_recovers_legacy_mail(self):
        from .classification import register_pending

        message = EmailMessage()
        message["From"] = self.author.email
        message["Subject"] = "两个附件"
        message.set_content("见附件")
        for title in ("先登记", "稍后登记"):
            message.add_attachment(docx(title, "测试内容"), maintype="application",
                                   subtype="octet-stream", filename=f"{title}.docx")
        item, _ = ingest(message.as_bytes(), timezone.now())
        first, second = list(item.attachments.order_by("pk"))
        path = reverse("triage", args=[item.pk])
        page = self.client.get(path)
        self.assertContains(page, "2 份 Word 待登记")
        self.assertContains(page, f'name="attachment" value="{second.pk}"')
        self.client.post(path, {"action": "file", "attachment": first.pk, "author": self.author.pk,
                                "channel": self.channel.pk})
        item.refresh_from_db()
        self.assertEqual(item.state, Incoming.State.PENDING)
        self.assertContains(self.client.get(path), "1 份 Word 待登记")
        Incoming.objects.filter(pk=item.pk).update(state=Incoming.State.FILED)
        self.assertEqual(register_pending(), 0)
        item.refresh_from_db()
        self.assertEqual(item.state, Incoming.State.PENDING)
        self.client.post(path, {"action": "file", "attachment": second.pk, "author": self.author.pk,
                                "channel": self.policy.pk})
        item.refresh_from_db()
        self.assertEqual(item.state, Incoming.State.FILED)
        self.assertCountEqual(Manuscript.objects.values_list("title", "channel_id"), [
            ("先登记", self.channel.pk), ("稍后登记", self.policy.pk),
        ])

    def test_inventory_and_non_submission_actions(self):
        from .classification import inventory_pending

        first, _ = sample_mail(self.author.email, "【论文解析】明确定稿", "review-clear", timezone.now(), historical=True)
        ambiguous, _ = sample_mail(self.author.email, "缺少栏目", "review-unclear", timezone.now(), word=False)
        path = reverse("triage", args=[ambiguous.pk])
        page = self.client.get(path)
        self.assertContains(page, "登记稿件")
        self.assertContains(page, "标记为非稿件邮件")
        self.assertContains(page, "nav-count")
        self.client.post(path, {
            "action": "file", "author": self.author.pk, "channel": self.channel.pk,
            "word_upload": SimpleUploadedFile("人工取得.docx", docx("补稿", "正文")),
        })
        self.assertEqual(Manuscript.objects.filter(state="review").count(), 2)
        self.assertEqual(inventory_pending(), 1)
        self.assertEqual(Manuscript.objects.get(versions__attachment__incoming=first).state, "pending")
        self.assertEqual(Manuscript.objects.get(versions__attachment__incoming=ambiguous).state, "review")
        self.assertEqual(inventory_pending(), 0)

    def test_inventory_uses_each_words_channel_even_with_generic_or_conflicting_subject(self):
        from .classification import inventory_pending

        def receive(subject, files):
            message = EmailMessage()
            message["From"] = self.author.email
            message["Subject"] = subject
            message.set_content("见附件")
            for name, title in files:
                message.add_attachment(docx(title, "测试内容"), maintype="application",
                                       subtype="octet-stream", filename=name)
            return ingest(message.as_bytes(), timezone.now(), historical=True)[0]

        mixed = receive("合集投稿", [
            ("论文解析-第一篇.docx", "第一篇正文"),
            ("第二篇.docx", "【政策法规追踪】第二篇正文"),
        ])
        standalone = receive("论文解析", [("政策法规追踪-第三篇.docx", "第三篇正文")])
        corrected = Manuscript.objects.get(versions__attachment__incoming=standalone)
        Manuscript.objects.filter(pk=corrected.pk).update(channel=self.channel)

        conflicting = receive("论文解析", [("论文解析-待核对.docx", "政策法规追踪丨待核对")])
        self.assertIn("栏目冲突", conflicting.reason)
        self.assertEqual(inventory_pending(), 3)
        self.assertEqual(inventory_pending(), 0)
        self.assertCountEqual(Manuscript.objects.filter(versions__attachment__incoming=mixed)
                              .values_list("channel_id", "state"), [
            (self.channel.pk, "pending"), (self.policy.pk, "pending"),
        ])
        corrected.refresh_from_db()
        self.assertEqual(corrected.channel_id, self.policy.pk)
        self.assertEqual(corrected.state, "pending")

    def test_monthly_start_and_continuous_rollover_preserve_previous_tasks(self):
        self.assertEqual(round_end(date(2028, 1, 19), "month", 15), date(2028, 2, 15))
        self.assertEqual(round_end(date(2028, 2, 1), "month", 31), date(2028, 2, 29))
        first = self.campaign.rounds.get()
        task = first.assignments.get()
        task.quota = 3
        task.save()
        advance_campaign(self.campaign, first.end + timedelta(days=2))
        self.assertEqual(self.campaign.rounds.count(), 2)
        self.assertEqual(first.assignments.get().quota, 3)
        self.assertEqual(self.campaign.rounds.first().assignments.get().quota, 2)


class AdministrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = Account.objects.create_superuser("owner-test", password="OwnerOriginal29!")
        cls.operator = Account.objects.create_user("operator-test", password="OperatorOriginal29!", role="admin")
        cls.editor = Account.objects.create_user("editor-test", password="EditorOriginal29!")

    def account_url(self, account, action):
        return reverse(f"account_{action}", args=[account.pk])

    def test_editor_can_change_only_own_password_with_current_password(self):
        path = reverse("my_account")
        self.assertRedirects(self.client.get(path), f"/login/?next={path}")
        self.assertContains(self.client.get("/login/"), "请联系有权限的管理员重设密码")
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(path), "请联系管理员重设密码")
        new_password = "SelfChange102!Editorial"
        fields = {"new_password1": new_password, "new_password2": new_password, "account": self.owner.pk}
        self.assertEqual(self.client.post(path, {**fields, "old_password": "incorrect"}).status_code, 200)
        self.editor.refresh_from_db()
        self.assertTrue(self.editor.check_password("EditorOriginal29!"))
        self.assertRedirects(self.client.post(path, {**fields, "old_password": "EditorOriginal29!"}), path)
        self.editor.refresh_from_db()
        self.owner.refresh_from_db()
        self.assertTrue(self.editor.check_password(new_password))
        self.assertTrue(self.owner.check_password("OwnerOriginal29!"))
        self.client.logout()
        self.assertFalse(self.client.login(username=self.editor.username, password="EditorOriginal29!"))
        self.assertTrue(self.client.login(username=self.editor.username, password=new_password))

    def test_roles_cannot_bypass_account_management_boundaries(self):
        self.client.force_login(self.operator)
        for action in ("delete", "password"):
            path = self.account_url(self.owner, action)
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.post(path).status_code, 403)
        path = reverse("settings_edit", args=["accounts", self.owner.pk])
        self.assertEqual(self.client.post(path).status_code, 403)
        fields = {"username": "new-account-test", "first_name": "测试账号", "is_active": "on",
                  "password": "Editorial!955-created"}
        create_path = reverse("settings_new", args=["accounts"])
        self.assertEqual(self.client.post(create_path, {**fields, "role": "admin"}).status_code, 200)
        self.assertFalse(Account.objects.filter(username=fields["username"]).exists())
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(create_path, {**fields, "role": "owner"}).status_code, 200)
        self.assertRedirects(self.client.post(create_path, {**fields, "role": "admin"}), "/settings/accounts/")
        self.assertEqual(Account.objects.get(username=fields["username"]).role, Account.Role.ADMIN)
        self.assertEqual(Account.objects.filter(role=Account.Role.OWNER).count(), 1)
        self.assertEqual(self.client.post(self.account_url(self.owner, "delete")).status_code, 403)

    def test_password_reset_and_delete_preserve_audit_and_invalidate_login(self):
        Audit.objects.create(actor=self.operator, action="旧操作")
        self.client.force_login(self.owner)
        path = self.account_url(self.operator, "password")
        self.assertContains(self.client.get(path), "重设密码")
        new_password = "FreshEditorial1!102"
        self.assertRedirects(self.client.post(path, {
            "new_password1": new_password, "new_password2": new_password,
        }), "/settings/accounts/")
        self.operator.refresh_from_db()
        self.assertTrue(self.operator.check_password(new_password))
        self.assertTrue(self.client.login(username=self.operator.username, password=new_password))
        self.client.force_login(self.owner)
        path = self.account_url(self.operator, "delete")
        self.assertContains(self.client.get(path), "确认删除")
        self.assertRedirects(self.client.post(path), "/settings/accounts/")
        self.operator.refresh_from_db()
        self.assertIsNotNone(self.operator.deleted_at)
        self.assertFalse(self.client.login(username=self.operator.username, password=new_password))
        self.assertTrue(Audit.objects.filter(actor=self.operator, action="旧操作").exists())
        self.assertNotContains(self.client.get("/settings/accounts/"), self.operator.username)

    @patch("editorial.mailbox.imaplib.IMAP4_SSL")
    def test_saved_email_parameters_drive_connection_and_keep_authorization_private(self, mock_connect):
        self.client.force_login(self.operator)
        mock_imap = mock_connect.return_value.__enter__.return_value
        mock_imap.capabilities = ("IMAP4REV1", "ID")
        mock_imap.xatom.return_value = ("OK", [])
        mock_imap.select.return_value = ("OK", [])
        token = "only-for-fake-imap"
        fields = {"email": "test-editor@163.com", "imap_host": "imap.example.test", "imap_port": 1993,
                  "mail_interval_minutes": 12,
                  "history_start": "2026-12-01", "live_start": "2026-12-08", "enabled": "on"}
        self.assertRedirects(self.client.post("/mail/", {**fields, "authorization": token}), "/mail/")
        self.assertNotContains(self.client.get("/mail/"), token)
        self.assertRedirects(self.client.post("/mail/", fields), "/mail/")
        config = System.current()
        self.assertEqual(config.mail_interval_minutes, 12)
        self.assertNotIn(token, config.encrypted_mail_token)
        self.assertEqual(mail_token(config), token)
        self.assertFalse(Audit.objects.filter(detail__contains=token).exists())
        response = self.client.post("/mail/test/", follow=True)
        self.assertContains(response, "IMAP 连接成功")
        self.assertEqual(mock_connect.call_args.args, ("imap.example.test", 1993))
        mock_imap.assert_has_calls([
            call.login("test-editor@163.com", token),
            call.xatom("ID", '("name" "Weidu Editorial" "version" "1.0" "vendor" "Weidu Editorial")'),
            call.select("INBOX", readonly=True),
        ])
        response = self.client.post("/mail/", {**fields, "imap_host": "other.example.test"})
        self.assertContains(response, "更换邮箱或服务器地址时")
        self.assertEqual(System.current().imap_host, "imap.example.test")

    @override_settings(DEMO=False)
    @patch("editorial.mailbox.imap_inbox")
    def test_manual_collection_works_when_schedule_is_off_and_only_fetches_new_uid(self, inbox):
        config = System.current()
        config.email = "test-account@163.com"
        config.encrypted_mail_token = encrypt_token("test-only")
        config.history_start = config.live_start = timezone.localdate()
        config.last_uid, config.uid_validity = 40, "1"
        config.save()
        server = inbox.return_value.__enter__.return_value
        server.response.return_value = ("UIDVALIDITY", [b"1"])
        server.uid.side_effect = [
            ("OK", [b"40 41"]),
            ("OK", [b'41 (RFC822.SIZE 80 INTERNALDATE "08-Dec-2026 10:00:00 +0800")']),
            ("OK", [(b"41 BODY[]", b"From: author@example.test\r\nSubject: New mail\r\n\r\nBody")]),
        ]
        self.client.force_login(self.editor)
        self.assertContains(self.client.get("/manuscripts/"), "立即收件")
        request_url = "/manuscripts/collect/?state=pending"
        self.assertRedirects(self.client.post(request_url), "/manuscripts/?state=pending")
        requested_at = System.current().mail_requested_at
        self.assertIsNotNone(requested_at)
        self.client.post(request_url)
        self.assertEqual(System.current().mail_requested_at, requested_at)
        self.assertTrue(self.client.get("/manuscripts/collect/").json()["busy"])
        self.assertEqual(collect_mail_if_due(), 1)
        self.assertEqual(Incoming.objects.count(), 1)
        self.assertEqual(server.uid.call_args_list[1].args[:2], ("FETCH", "41"))
        self.assertEqual(System.current().last_uid, 41)
        self.assertEqual(System.current().mail_last_count, 1)
        self.assertFalse(self.client.get("/manuscripts/collect/").json()["busy"])

    @override_settings(DEMO=False)
    @patch("editorial.mailbox.poll_imap")
    def test_schedule_uses_saved_interval(self, poll):
        config = System.current()
        config.enabled = True
        config.mail_interval_minutes = 10
        config.mail_last_attempt = timezone.now() - timedelta(minutes=7)
        config.save()
        collect_mail_if_due()
        poll.assert_not_called()
        System.objects.filter(pk=config.pk).update(mail_interval_minutes=5)
        collect_mail_if_due()
        poll.assert_called_once()
        self.assertFalse(poll.call_args.kwargs["manual"])
        collect_mail_if_due()
        poll.assert_called_once()

