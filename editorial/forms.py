from django import forms
from django.utils import timezone
from django.contrib.auth import password_validation
from django.db import transaction

from .models import Account, Announcement, Author, AuthorEmail, AuthorGroup, Campaign, Channel, DAY_NAMES, System
from .workflow import round_end


class StatsUploadForm(forms.Form):
    auto_match = forms.BooleanField(label="上传时自动匹配", required=False, initial=True)
    file = forms.FileField(label="数据统计表（.xls）")
    period = forms.ChoiceField(choices=[("past","上传往日统计结果"),("today","上传当日统计结果")], required=False)
    stat_day = forms.DateField(label="统计日期",required=False,
        widget=forms.DateInput(attrs={"type":"date"},format="%Y-%m-%d"))

    def clean_stat_day(self):
        today=timezone.localdate()
        if self.cleaned_data.get("period")=="today":
            return today
        day=self.cleaned_data.get("stat_day")
        if not day or not 2012<=day.year or day>today:
            raise forms.ValidationError("请选择有效统计日期，不能晚于今天。")
        if self.cleaned_data.get("period")=="past" and day>=today:
            raise forms.ValidationError("往日统计请选择今天之前的日期。")
        return day

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if not uploaded.name.lower().endswith(".xls") or uploaded.size > 5*1024*1024:
            raise forms.ValidationError("请上传 5 MB 以内的 .xls 文件。")
        return uploaded


class AnnouncementForm(forms.ModelForm):
    class RecipientsField(forms.ModelMultipleChoiceField):
        def label_from_instance(self, account):
            name = f"{account.label}（{account.username}）" if account.label != account.username else account.username
            return f"{name} · {account.get_role_display()}"

    recipients = RecipientsField(
        label="接收账户",
        queryset=Account.objects.filter(is_active=True, deleted_at__isnull=True).order_by("first_name", "username"),
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Announcement
        fields = ("title", "body")
        widgets = {"body": forms.Textarea(attrs={"rows": 5})}


class AuthorForm(forms.ModelForm):
    email = forms.EmailField(label="主邮箱", max_length=254, help_text="用于发送催稿提醒。")
    additional_emails = forms.CharField(
        label="其他投稿邮箱", required=False, widget=forms.Textarea(attrs={"rows": 3}),
        help_text="每行填写一个邮箱。通过这些地址投稿也会识别为同一作者。",
    )

    class Meta:
        model = Author
        fields = ("name", "pen", "pen_aliases", "email", "additional_emails", "active",
                  "article_award_banned_year")
        widgets = {"pen_aliases": forms.Textarea(attrs={"rows": 2})}
        help_texts = {"article_award_banned_year": "填入年度（如 2026）后取消该作者当年「文章鬼手」评奖资格。"}

    def __init__(self, *args, sender=None, **kwargs):
        super().__init__(*args, **kwargs)
        if sender is not None:
            self.initial["email"] = sender
            self.fields["email"].disabled = True
            for field in ("pen_aliases", "additional_emails", "active", "article_award_banned_year"):
                del self.fields[field]
        elif self.instance.pk:
            emails = list(self.instance.emails.all())
            self.initial["email"] = next((entry.address for entry in emails if entry.primary), "")
            self.initial["additional_emails"] = "\n".join(entry.address for entry in emails if not entry.primary)

    def clean(self):
        data = super().clean()
        email = data.get("email", "").lower()
        data["email"] = email
        lines = data.get("additional_emails", "").splitlines()
        validator = forms.EmailField(max_length=254)
        addresses = set()
        for line in lines:
            value = line.strip().lower()
            if value and value != email:
                try:
                    addresses.add(validator.clean(value))
                except forms.ValidationError:
                    self.add_error("additional_emails", f"“{value}”不是有效的邮箱地址。")
        data["additional_emails"] = addresses
        if AuthorEmail.objects.filter(address=email).exclude(author_id=self.instance.pk).exists():
            self.add_error("email", "此邮箱已关联到其他作者。")
        if AuthorEmail.objects.filter(address__in=addresses).exclude(author_id=self.instance.pk).exists():
            self.add_error("additional_emails", "其他投稿邮箱中有地址已关联到其他作者。")
        return data

    @transaction.atomic
    def save(self, commit=True):
        if not commit:
            raise ValueError("AuthorForm saves the profile and its addresses together.")
        author = super().save()
        primary = self.cleaned_data["email"]
        wanted = {primary, *self.cleaned_data["additional_emails"]}
        author.emails.exclude(address__in=wanted).delete()
        author.emails.filter(primary=True).exclude(address=primary).update(primary=False)
        entry, _ = author.emails.get_or_create(address=primary, defaults={"primary": True})
        if not entry.primary:
            entry.primary = True
            entry.save(update_fields=["primary"])
        existing = set(author.emails.values_list("address", flat=True))
        AuthorEmail.objects.bulk_create(AuthorEmail(author=author, address=address) for address in wanted - existing)
        return author


class GroupForm(forms.ModelForm):
    class Meta:
        model = AuthorGroup
        fields = ("name", "authors")
        widgets = {"authors": forms.CheckboxSelectMultiple}


class ChannelForm(forms.ModelForm):
    weekdays = forms.TypedMultipleChoiceField(
        label="每周发布日", required=False, choices=enumerate(DAY_NAMES), coerce=int,
        widget=forms.CheckboxSelectMultiple,
    )
    alert_days = forms.IntegerField(label="提前预警天数", min_value=1, max_value=90)

    class Meta:
        model = Channel
        fields = ("name", "aliases", "weekdays", "alert_days", "order", "award_group")
        widgets = {"aliases": forms.Textarea(attrs={"rows": 3})}
        help_texts = {
            "aliases": "每行填一个名称，用于匹配邮件主题。",
            "weekdays": "不选择日期即按需发布。",
            "award_group": "6 个专栏栏目合并为一组参与月度评奖；设为「不参与」则不进入评奖范围。",
        }

    def clean(self):
        data = super().clean()
        if not data.get("award_group"):
            data["award_group"] = Channel.AwardGroup.NONE
        return data


class CampaignForm(forms.ModelForm):
    monthly_day = forms.IntegerField(label="每月截止日", min_value=1, max_value=31, initial=15)
    quota = forms.IntegerField(label="每人篇数", min_value=1, max_value=30, initial=1)

    class Meta:
        model = Campaign
        fields = ("channel", "name", "start", "cadence", "monthly_day", "quota",
                  "group", "authors", "continuous", "rotation_size", "active")
        widgets = {"start": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "authors": forms.CheckboxSelectMultiple}
        help_texts = {"group": "设定分组或勾选指定人员，二选一。成员调整在下一次生成轮次时生效。"}

    def clean(self):
        data = super().clean()
        if bool(data.get("group")) == bool(data.get("authors")):
            raise forms.ValidationError("请选择一个供稿分组，或勾选指定人员。")
        data["rotation_size"] = data.get("rotation_size") or 0
        if data["rotation_size"] and (data.get("cadence") != "month" or not data.get("continuous")):
            self.add_error("rotation_size", "请选择每月且连续征稿，或将轮转人数设为 0。")
        if end_inputs := [data.get("start"), data.get("cadence"), data.get("monthly_day")]:
            if all(end_inputs) and data["start"].year < 2020:
                self.add_error("start", "请输入 2020 年及之后的日期。")
        return data

    def summary(self):
        from datetime import timedelta

        data = self.cleaned_data
        from .workflow import candidates
        latest = self.instance.rounds.first() if self.instance.pk else None
        start = latest.end + timedelta(days=1) if latest else data["start"]
        end = round_end(start, data["cadence"], data["monthly_day"])
        group = data["group"]
        from .workflow import rotation
        pool = (group.authors.all() if group else data["authors"]).filter(active=True)
        index = self.instance.rounds.count() if latest else 0
        people = rotation(pool, data["rotation_size"], index)
        members = len(people)
        matched = candidates(data["channel"], people, start, end).select_related("author")
        return {"start": start, "end": end, "members": members, "matched": matched, "latest": latest,
                "names": "、".join(p.name for p in people),
                "following": "、".join(p.name for p in rotation(pool, data["rotation_size"], index+1))
                if data["rotation_size"] else "",
                "total": members * data["quota"],
                "next": end + timedelta(days=1) if data["continuous"] else None}


class AccountForm(forms.ModelForm):
    password = forms.CharField(label="初始密码", strip=False, max_length=128,
                               widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))

    class Meta:
        model = Account
        fields = ("username", "first_name", "role", "is_active")
        labels = {"username": "登录账号", "first_name": "显示姓名", "role": "角色", "is_active": "启用账号"}
        help_texts = {"username": "", "is_active": "停用后账号不能登录。"}

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        roles = [Account.Role.EDITOR, Account.Role.CHIEF]
        if actor.is_owner:
            roles.append(Account.Role.ADMIN)
        if self.instance.pk:
            self.fields.pop("password")
            if self.instance.pk == actor.pk:
                roles = [actor.role]
                self.fields["role"].disabled = True
                self.fields["is_active"].disabled = True
        self.fields["role"].choices = [(role, Account.Role(role).label) for role in roles]

    def _post_clean(self):
        super()._post_clean()
        if password := self.cleaned_data.get("password"):
            try:
                password_validation.validate_password(password, self.instance)
            except forms.ValidationError as exc:
                self.add_error("password", exc)

    def save(self, commit=True):
        account = super().save(commit=False)
        if self.cleaned_data.get("password"):
            account.set_password(self.cleaned_data["password"])
        if commit:
            account.save()
        return account


class MailForm(forms.ModelForm):
    imap_port = forms.IntegerField(label="IMAP 端口（SSL/TLS）", min_value=1, max_value=65535)
    authorization = forms.CharField(
        label="邮箱授权码", max_length=256, required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="在 163 网页邮箱开启 IMAP/SMTP 后生成。留空保留当前授权码。",
    )
    clear_authorization = forms.BooleanField(label="清除已保存的授权码", required=False)

    class Meta:
        model = System
        fields = ("email", "imap_host", "imap_port", "authorization", "clear_authorization",
                  "enabled", "mail_interval_minutes", "history_start", "live_start")
        help_texts = {"imap_host": "普通 163 邮箱使用 imap.163.com。"}
        widgets = {key: forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
                   for key in ("history_start", "live_start")}

    def clean(self):
        from .mailbox import environment_token

        data = super().clean()
        saved = bool(self.instance.encrypted_mail_token)
        clear = data.get("clear_authorization")
        provided = bool(data.get("authorization"))
        if clear and provided:
            self.add_error("clear_authorization", "请选择更换授权码或清除授权码。")
        if saved and not clear and not provided and {"email", "imap_host"} & set(self.changed_data):
            self.add_error("authorization", "更换邮箱或服务器地址时，请重新填写授权码或清除旧授权码。")
        if data.get("enabled") and not (provided or (saved and not clear) or environment_token()):
            self.add_error("authorization", "启用收件前请配置 163 邮箱授权码。")
        a, b = data.get("history_start"), data.get("live_start")
        if a and b and a > b:
            raise forms.ValidationError("历史回溯起点应在正式计稿起点当天或之前。")
        if data.get("enabled") and not all((a, b, data.get("email"))):
            raise forms.ValidationError("启用前请填写投稿邮箱及两个起点。")
        return data

    def clean_imap_host(self):
        return self.cleaned_data["imap_host"].lower().rstrip(".")
