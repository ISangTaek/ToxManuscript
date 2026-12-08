from django import forms
from django.contrib.auth import password_validation

from .models import Account, Author, AuthorGroup, Campaign, Channel, DAY_NAMES, System
from .workflow import round_end


class AuthorForm(forms.ModelForm):
    class Meta:
        model = Author
        fields = ("name", "pen", "pen_aliases", "email", "active")
        widgets = {"pen_aliases": forms.Textarea(attrs={"rows": 2})}

    def clean_email(self):
        return self.cleaned_data["email"].lower()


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
        fields = ("name", "aliases", "weekdays", "alert_days", "order")
        widgets = {"aliases": forms.Textarea(attrs={"rows": 3})}
        help_texts = {"aliases": "每行填一个名称，用于匹配邮件主题。", "weekdays": "不选择日期即按需发布。"}


class CampaignForm(forms.ModelForm):
    monthly_day = forms.IntegerField(label="每月截止日", min_value=1, max_value=31, initial=15)
    quota = forms.IntegerField(label="每人篇数", min_value=1, max_value=30, initial=1)

    class Meta:
        model = Campaign
        fields = ("channel", "name", "start", "cadence", "monthly_day", "quota",
                  "group", "authors", "continuous", "active")
        widgets = {"start": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "authors": forms.CheckboxSelectMultiple}
        help_texts = {"group": "设定分组或勾选指定人员，二选一。成员调整在下一次生成轮次时生效。"}

    def clean(self):
        data = super().clean()
        if bool(data.get("group")) == bool(data.get("authors")):
            raise forms.ValidationError("请选择一个供稿分组，或勾选指定人员。")
        if end_inputs := [data.get("start"), data.get("cadence"), data.get("monthly_day")]:
            if all(end_inputs) and data["start"].year < 2020:
                self.add_error("start", "请输入 2020 年及之后的日期。")
        return data

    def summary(self):
        from datetime import timedelta

        data = self.cleaned_data
        end = round_end(data["start"], data["cadence"], data["monthly_day"])
        group = data["group"]
        members = (group.authors.all() if group else data["authors"]).filter(active=True).count()
        return {"start": data["start"], "end": end, "members": members,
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

