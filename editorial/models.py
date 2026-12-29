from uuid import uuid4

from django.contrib.auth.models import AbstractUser, UserManager
from django.core.validators import DomainNameValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone


class AccountManager(UserManager):
    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields["role"] = "owner"
        return super().create_superuser(username, email, password, **extra_fields)


class Account(AbstractUser):
    class Role(models.TextChoices):
        EDITOR = "editor", "编辑"
        CHIEF = "chief", "主编"
        ADMIN = "admin", "普通管理员"
        OWNER = "owner", "最高管理员"

    role = models.CharField(max_length=10, choices=Role.choices, default=Role.EDITOR)
    deleted_at = models.DateTimeField(null=True, blank=True)
    objects = AccountManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["role"], condition=models.Q(role="owner"),
                                    name="account_single_owner"),
            models.CheckConstraint(condition=~models.Q(role="owner") |
                                    models.Q(is_active=True, deleted_at__isnull=True),
                                    name="account_owner_remains_active"),
            models.CheckConstraint(condition=models.Q(deleted_at__isnull=True) | models.Q(is_active=False),
                                    name="account_deleted_stays_inactive"),
        ]

    @property
    def label(self):
        return self.get_full_name() or self.username

    @property
    def can_upload_stats(self):
        return self.is_active and self.role in self.Role.values

    @property
    def can_manage(self):
        return self.role == self.Role.CHIEF or self.is_admin

    @property
    def is_admin(self):
        return self.role in {self.Role.ADMIN, self.Role.OWNER}

    @property
    def is_owner(self):
        return self.role == self.Role.OWNER

    def may_edit_account(self, target):
        return (self.is_admin and self.is_active and target.deleted_at is None
                and (self.pk == target.pk or (not target.is_owner and (self.is_owner or not target.is_admin))))

    def may_delete_account(self, target):
        return self.pk != target.pk and self.may_edit_account(target)


class Author(models.Model):
    name = models.CharField("真实姓名", max_length=50)
    pen = models.CharField("笔名", max_length=80, unique=True)
    pen_aliases = models.TextField("其他署名", blank=True, help_text="每行填写一个曾用于稿件的署名。")
    active = models.BooleanField("参与供稿", default=True)
    article_award_banned_year = models.PositiveIntegerField(
        "文章鬼手禁赛年度", null=True, blank=True, db_index=True,
    )

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return f"{self.name} · {self.email}"

    @property
    def email(self):
        return next((entry.address for entry in self.emails.all() if entry.primary), "")


class AuthorEmail(models.Model):
    author = models.ForeignKey(Author, on_delete=models.CASCADE, related_name="emails")
    address = models.EmailField("投稿邮箱")
    primary = models.BooleanField(default=False)

    class Meta:
        ordering = ["-primary", "address"]
        constraints = [
            models.UniqueConstraint(Lower("address"), name="author_email_address_unique"),
            models.UniqueConstraint(fields=["author"], condition=models.Q(primary=True),
                                    name="author_email_one_primary"),
        ]

    def save(self, *args, **kwargs):
        self.address = self.address.strip().lower()
        super().save(*args, **kwargs)


class AuthorGroup(models.Model):
    name = models.CharField("分组名称", max_length=80, unique=True)
    authors = models.ManyToManyField(Author, verbose_name="成员", blank=True)

    def __str__(self):
        return self.name


DAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


class Channel(models.Model):
    class AwardGroup(models.TextChoices):
        ANALYSIS = "analysis", "论文解析"
        COLUMN = "column", "专栏"
        BRIEF = "brief", "论文速读"
        NONE = "none", "不参与"

    name = models.CharField("栏目名", max_length=70, unique=True)
    aliases = models.TextField("主题别名", blank=True)
    weekdays = models.JSONField("每周发布日", default=list, blank=True)
    alert_days = models.PositiveSmallIntegerField("提前预警天数", default=7)
    order = models.PositiveSmallIntegerField("显示顺序", default=50)
    tone = models.CharField(max_length=12, default="navy")
    award_group = models.CharField(
        "月度评奖类别", max_length=12, blank=True,
        choices=AwardGroup.choices, default=AwardGroup.NONE,
        help_text="6 个专栏栏目合并为「专栏」一组参与月度评奖。",
    )

    class Meta:
        ordering = ["order", "pk"]

    def __str__(self):
        return self.name

    @property
    def cadence(self):
        return "每日" if len(self.weekdays) == 7 else "、".join(DAY_NAMES[i] for i in self.weekdays) or "按需"


class Campaign(models.Model):
    class Cadence(models.TextChoices):
        WEEK = "week", "每周"
        FORTNIGHT = "fortnight", "每两周"
        MONTH = "month", "每月"

    channel = models.ForeignKey(Channel, verbose_name="栏目", on_delete=models.PROTECT)
    name = models.CharField("征稿名称", max_length=90)
    start = models.DateField("开始日期")
    cadence = models.CharField("周期", max_length=12, choices=Cadence.choices)
    rotation_size = models.PositiveSmallIntegerField("每月轮转人数", default=0, blank=True, help_text="仅连续月度征稿可用。留空或填 0 表示全员；按作者档案创建顺序依次轮换。")
    monthly_day = models.PositiveSmallIntegerField("每月截止日", default=15)
    quota = models.PositiveSmallIntegerField("每人篇数", default=1)
    continuous = models.BooleanField("连续征稿", default=True)
    active = models.BooleanField("启用", default=True)
    authors = models.ManyToManyField(Author, verbose_name="指定人员", blank=True)
    group = models.ForeignKey(AuthorGroup, verbose_name="供稿分组", null=True, blank=True, on_delete=models.PROTECT)


class Round(models.Model):
    campaign = models.ForeignKey(Campaign, related_name="rounds", on_delete=models.PROTECT)
    start = models.DateField()
    end = models.DateField()

    class Meta:
        ordering = ["-start", "campaign__channel__order", "pk"]
        constraints = [models.UniqueConstraint(fields=["campaign", "start"], name="one_campaign_round")]


class Assignment(models.Model):
    round = models.ForeignKey(Round, related_name="assignments", on_delete=models.PROTECT)
    author = models.ForeignKey(Author, on_delete=models.PROTECT)
    quota = models.PositiveSmallIntegerField()
    due = models.DateField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["round", "author"], name="one_task_per_round_author")]


class Incoming(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "待分拣"
        FILED = "filed", "已入库"
        IGNORED = "ignored", "非投稿"

    key = models.CharField(max_length=64, unique=True)
    message_id = models.CharField(max_length=500, blank=True, db_index=True)
    sender = models.CharField(max_length=320, blank=True)
    subject = models.CharField(max_length=350)
    body = models.TextField(blank=True)
    received = models.DateTimeField()
    state = models.CharField(max_length=12, choices=State.choices, default=State.PENDING)
    reason = models.CharField(max_length=200, blank=True)
    cloud_checked_at = models.DateTimeField(null=True, blank=True)
    cloud_error = models.CharField(max_length=200, blank=True)
    historical = models.BooleanField(default=False)
    processed_by = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-received", "-pk"]


class Attachment(models.Model):
    incoming = models.ForeignKey(Incoming, related_name="attachments", on_delete=models.PROTECT)
    name = models.CharField(max_length=220)
    file = models.FileField(upload_to="mail/")
    size = models.PositiveIntegerField()
    digest = models.CharField(max_length=64, db_index=True)

    @property
    def is_word(self):
        return self.name.lower().endswith((".docx", ".doc"))


class Manuscript(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "待排版"
        WORKING = "working", "排版中"
        REVISION = "revision", "待大修"
        PUBLISHED = "published", "已发表"
        COOLING = "cooling", "临时撤稿"
        WITHDRAWN = "withdrawn", "撤稿"
        REVIEW = "review", "待盘点"

    title = models.CharField(max_length=250)
    author = models.ForeignKey(Author, on_delete=models.PROTECT)
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT)
    state = models.CharField(max_length=12, choices=State.choices, default=State.PENDING)
    editor = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT)
    credit_locked = models.BooleanField(default=False)
    assignment = models.ForeignKey(Assignment, related_name="manuscripts", null=True, blank=True, on_delete=models.PROTECT)
    first_received = models.DateTimeField()
    queue_time = models.DateTimeField()
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawn_by = models.ForeignKey(Account, related_name="+", null=True, on_delete=models.SET_NULL)
    withdrawn_day = models.DateField(null=True, blank=True)
    withdraw_reason = models.CharField(max_length=300, blank=True)
    resume_at = models.DateTimeField(null=True, blank=True, db_index=True)
    schedule_revision = models.PositiveBigIntegerField(default=0)

    @property
    def held(self):
        return self.state in (self.State.COOLING, self.State.WITHDRAWN)

    revision_note = models.TextField(blank=True)
    claim_key = models.UUIDField(null=True, editable=False)
    published_at = models.DateTimeField(null=True, blank=True)
    article_url = models.URLField(blank=True)
    published_version = models.ForeignKey("Version", null=True, blank=True, related_name="+", on_delete=models.PROTECT)

    class Meta:
        ordering = ["-first_received", "-pk"]

    @property
    def state_tone(self):
        return {"cooling": "purple", "withdrawn": "grey", "published": "blue", "revision": "red", "working": "amber",
                "pending": "amber", "review": "ink"}[self.state]

    @property
    def title_version(self):
        if self.state == self.State.PUBLISHED and self.published_version_id:
            return self.published_version
        return self.current

    @property
    def display_title(self):
        version = self.title_version
        if version and version.title_state in ("auto", "manual") and version.body_title:
            return version.body_title
        return self.title

    @property
    def formal_title(self):
        return next((p.title for p in self.publications.all() if p.claim_status == "claimed"), "")

    @property
    def current(self):
        versions = list(self.versions.all())
        return versions[0] if versions else None


class Version(models.Model):
    body_title = models.CharField("正文标题", max_length=400, blank=True)
    byline = models.CharField("正文署名", max_length=200, blank=True)
    title_note = models.CharField(max_length=300, blank=True)
    title_revision = models.PositiveIntegerField(default=0)
    title_state = models.CharField(max_length=10, default="new", choices=[
        ("new", "未提取"), ("auto", "自动提取"), ("manual", "人工确认"),
        ("review", "待核对"), ("failed", "提取失败"),
    ])
    manuscript = models.ForeignKey(Manuscript, related_name="versions", on_delete=models.PROTECT)
    attachment = models.OneToOneField(Attachment, on_delete=models.PROTECT)
    number = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["-number"]
        constraints = [models.UniqueConstraint(fields=["manuscript", "number"], name="unique_version")]


class Slot(models.Model):
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT)
    day = models.DateField()
    manuscript = models.OneToOneField(Manuscript, related_name="slot", null=True, blank=True, on_delete=models.PROTECT)
    manual = models.BooleanField(default=False)
    extra = models.BooleanField(default=False)
    temporary = models.BooleanField(default=False)
    vacancy = models.CharField(max_length=10, blank=True, choices=[
        ("", "正常"), ("held", "本期空缺"), ("skip", "本期停发"), ("missed", "当日未发"),
    ])
    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ["day", "temporary", "channel__order", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["channel", "day"], condition=models.Q(temporary=False),
                                    name="one_regular_channel_day"),
            models.CheckConstraint(condition=models.Q(vacancy="") | models.Q(manuscript=None, temporary=False),
                                   name="protected_gap_is_empty"),
        ]


class CalendarChange(models.Model):
    request_id = models.UUIDField(unique=True, default=uuid4)
    actor = models.ForeignKey(Account, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=32)
    at = models.DateTimeField(default=timezone.now)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    reversible = models.BooleanField(default=True)
    undone = models.BooleanField(default=False)


class Audit(models.Model):
    actor = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT)
    manuscript = models.ForeignKey(Manuscript, null=True, blank=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=100)
    detail = models.TextField(blank=True)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-at", "-pk"]


class Announcement(models.Model):
    title = models.CharField("标题", max_length=120)
    body = models.TextField("公告内容", max_length=4000)
    author = models.ForeignKey(Account, related_name="posted_announcements", on_delete=models.PROTECT)
    recipients = models.ManyToManyField(Account, through="AnnouncementDelivery", related_name="announcements")
    published_at = models.DateTimeField(default=timezone.now)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-published_at", "-pk"]


class AnnouncementDelivery(models.Model):
    announcement = models.ForeignKey(Announcement, related_name="deliveries", on_delete=models.CASCADE)
    recipient = models.ForeignKey(Account, related_name="announcement_deliveries", on_delete=models.PROTECT)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["announcement", "recipient"], name="unique_announcement_recipient"),
        ]


class MailIssue(models.Model):
    mailbox = models.CharField(max_length=320)
    validity = models.CharField(max_length=60)
    uid = models.PositiveBigIntegerField()
    subject = models.CharField(max_length=350)
    reason = models.CharField(max_length=300)
    received = models.DateTimeField()
    state = models.CharField(max_length=16, default="open")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["mailbox","validity","uid"], name="one_mail_issue")]


class Reminder(models.Model):
    task_ids = models.JSONField(default=list)
    batch = models.UUIDField(default=uuid4, db_index=True)
    actor = models.ForeignKey(Account, on_delete=models.PROTECT)
    author = models.ForeignKey(Author, on_delete=models.PROTECT)
    recipient = models.EmailField()
    subject = models.CharField(max_length=150)
    body = models.TextField()
    state = models.CharField(max_length=12, default="draft")
    error = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [models.UniqueConstraint(fields=["batch", "author"], name="one_recipient_per_batch")]


class System(models.Model):
    email = models.EmailField("163 投稿邮箱", blank=True)
    imap_host = models.CharField("IMAP 服务器地址", max_length=253, default="imap.163.com",
                                 validators=[DomainNameValidator(accept_idna=False)])
    imap_port = models.PositiveIntegerField("IMAP 端口（SSL/TLS）", default=993)
    encrypted_mail_token = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField("启用定时收件", default=False)
    mail_interval_minutes = models.PositiveSmallIntegerField(
        "定时收件间隔（分钟）", default=5, validators=[MinValueValidator(1), MaxValueValidator(1440)],
        help_text="填写 1 至 1440 分钟。保存后后台按新间隔收件。",
    )
    mail_requested_at = models.DateTimeField(null=True, blank=True)
    mail_started_at = models.DateTimeField(null=True, blank=True)
    mail_last_attempt = models.DateTimeField(null=True, blank=True)
    mail_last_count = models.PositiveIntegerField(default=0)
    auto_titles = models.BooleanField(default=True)
    mail_auto_inventory = models.BooleanField(default=True)
    mail_inventory_running = models.BooleanField(default=False)
    mail_inventory_count = models.PositiveIntegerField(default=0)
    history_start = models.DateField("历史回溯起点", null=True, blank=True)
    live_start = models.DateField("正式计稿起点", null=True, blank=True)
    last_sync = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    last_worker = models.DateTimeField(null=True, blank=True)
    worker_error = models.TextField(blank=True)
    uid_validity = models.CharField(max_length=40, blank=True)
    last_uid = models.PositiveBigIntegerField(default=0)
    calendar_version = models.PositiveBigIntegerField(default=0)
    stats_start = models.DateField(null=True, blank=True)
    stats_reminder = models.BooleanField(default=True)
    stats_hour = models.PositiveSmallIntegerField(default=10)
    temporary_default = models.BooleanField(default=True)
    cooldown_minutes = models.PositiveIntegerField(default=1440)
    last_recovery = models.DateTimeField(null=True, blank=True)
    recovery_error = models.TextField(blank=True)

    @property
    def mail_busy(self):
        return bool(self.mail_requested_at or self.mail_started_at)

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]


class VisiblePublications(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(stats_archived=False)


class Publication(models.Model):
    """公众号推文档案：以微信文章 sn 为唯一身份，承接系统外产生的正式标题。"""
    class Status(models.TextChoices):
        PENDING = "pending", "待认领"
        CLAIMED = "claimed", "已认领"
        EXCLUDED = "excluded", "非投稿"

    stats_archived = models.BooleanField(default=False)
    objects = VisiblePublications()
    all_objects = models.Manager()
    match_kind = models.CharField(max_length=12, blank=True, db_index=True)
    match_info = models.JSONField(default=dict, blank=True)
    biz = models.CharField(max_length=100, blank=True)
    channel = models.ForeignKey(Channel, null=True, blank=True, on_delete=models.PROTECT)
    claim_status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    exclude_reason = models.CharField(max_length=250, blank=True)
    revision = models.PositiveBigIntegerField(default=0)
    sn = models.CharField(max_length=32, unique=True)
    mid = models.CharField(max_length=32, blank=True)
    idx = models.PositiveSmallIntegerField(default=1)
    title = models.CharField(max_length=250)
    url = models.TextField(blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    author = models.ForeignKey(Author, null=True, blank=True, on_delete=models.PROTECT,
                               related_name="publications")
    manuscripts = models.ManyToManyField(Manuscript, blank=True, related_name="publications")
    claimed_by = models.ForeignKey(Account, null=True, blank=True, on_delete=models.SET_NULL)
    claimed_at = models.DateTimeField(null=True, blank=True)
    award_disqualified = models.BooleanField("评奖剔除", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-published_at", "-pk"]

    def __str__(self):
        return self.title


class ArticleStat(models.Model):
    """推文在某个统计日的指标快照。"""
    publication = models.ForeignKey(Publication, on_delete=models.CASCADE, related_name="stats")
    stat_day = models.DateField(db_index=True)
    deliver_completion = models.FloatField(null=True)
    batch = models.ForeignKey("StatsImportBatch", null=True, on_delete=models.PROTECT, related_name="snapshots")
    read_count = models.PositiveIntegerField(default=0)
    share_count = models.PositiveIntegerField(default=0)
    follow_count = models.PositiveIntegerField(default=0)
    deliver_count = models.PositiveIntegerField(default=0)
    read_completion = models.FloatField(default=0)

    class Meta:
        ordering = ["-stat_day", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["publication", "stat_day"], name="unique_publication_stat_day"),
        ]


class StatsImportBatch(models.Model):
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.ForeignKey(Account, null=True, on_delete=models.PROTECT,related_name="+")
    @property
    def archive_name(self):
        return f"未毒先知_推文统计_{self.day:%Y-%m-%d}_批次{self.pk:05d}.xls"

    filename = models.CharField(max_length=255)
    digest = models.CharField(max_length=64, db_index=True)
    actor = models.ForeignKey(Account, on_delete=models.PROTECT)
    imported_at = models.DateTimeField(default=timezone.now)
    day = models.DateField(db_index=True)
    collected_time = models.TimeField(null=True)
    summary = models.JSONField(default=dict)

    class Meta:
        ordering = ["-imported_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["day", "digest"], condition=models.Q(revoked_at__isnull=True), name="unique_active_daily_file")]


class StatsArchive(models.Model):
    batch = models.OneToOneField(StatsImportBatch,null=True,on_delete=models.PROTECT,related_name="archive")
    created = models.DateTimeField(default=timezone.now)
    payload = models.BinaryField()
    journal = models.JSONField(default=dict)


class MatchEvent(models.Model):
    publication = models.ForeignKey(Publication, related_name="match_events", on_delete=models.CASCADE)
    actor = models.ForeignKey(Account, null=True, on_delete=models.SET_NULL)
    at = models.DateTimeField(default=timezone.now)
    action = models.CharField(max_length=60)
    evidence = models.JSONField(default=dict)

    class Meta:
        ordering = ["-at", "-pk"]
