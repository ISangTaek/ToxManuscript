import sys

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from editorial.models import Account, Channel
from editorial.workflow import desk_lock, refresh_channel

CHANNELS = [
    ("论文解析", "单篇精读", list(range(7)), "navy"),
    ("文献速读", "论文速读\n前沿论文速读", list(range(7)), "violet"),
    ("政策法规追踪", "监管追踪", [1], "clay"),
    ("行业动态解读", "行业动态观察\n行业动态追踪", [3], "ochre"),
    ("科普文化传播", "科学故事漫谈\n科普解读\n读毒故事\n生活中的毒物", [5], "violet"),
    ("毒理工具箱", "工具箱", [], "navy"),
    ("一毒一读", "", [], "clay"),
]


class Command(BaseCommand):
    help = "Initialize production channels and the first administrator."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="site-owner")

    def handle(self, *args, **options):
        if settings.DEMO:
            raise CommandError("请在正式运行模式下初始化。")
        with transaction.atomic():
            system = desk_lock()
            if not Account.objects.filter(role=Account.Role.OWNER).exists():
                if sys.stdin.isatty():
                    from getpass import getpass

                    password = getpass("Initial administrator password: ")
                else:
                    password = sys.stdin.readline().rstrip("\r\n")
                account = Account(username=options["username"], first_name="最高管理员")
                try:
                    validate_password(password, account)
                except ValidationError as exc:
                    raise CommandError("；".join(exc.messages)) from exc
                Account.objects.create_superuser(account.username, password=password, first_name=account.first_name)
            for order, (name, aliases, weekdays, tone) in enumerate(CHANNELS, start=1):
                channel, _ = Channel.objects.get_or_create(
                    name=name, defaults={"aliases": aliases, "weekdays": weekdays, "tone": tone, "order": order}
                )
                refresh_channel(channel, system)
        self.stdout.write(self.style.SUCCESS("正式栏目及最高管理员已就绪。"))

