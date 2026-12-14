from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from editorial.mailbox import sample_mail
from editorial.models import Account, Assignment, Author, AuthorGroup, Campaign, Channel, Manuscript, System
from editorial.workflow import advance_campaign, desk_lock, refresh_channel


class Command(BaseCommand):
    help = "Create the fictional, persistent localhost preview dataset once."

    def handle(self, *args, **options):
        if not settings.DEMO:
            raise CommandError("本机样例数据仅用于预览。")
        with transaction.atomic():
            system = desk_lock()
            if Account.objects.filter(username="preview-admin").exists():
                self.ensure_preview_admin()
                self.stdout.write("预览数据已存在。")
                return
            today = timezone.localdate()
            people = []
            for name, pen, address in [
                ("林知远", "一叶", "lin"), ("陈书宁", "慢读", "chen"), ("许盈", "白鹭", "xu"),
                ("周言", "言之", "zhou"), ("沈清禾", "清禾", "shen"), ("苏闻", "纸声", "su"),
                ("唐越", "偶记", "tang"), ("梁予安", "南窗", "liang"),
            ]:
                author = Author.objects.create(name=name, pen=pen)
                author.emails.create(address=f"{address}@example.test", primary=True)
                people.append(author)
            group = AuthorGroup.objects.create(name="前沿研究供稿组")
            group.authors.set(people)
            channels = []
            for name, aliases, days, tone in [
                ("论文解析", "单篇精读", list(range(7)), "navy"),
                ("文献速读", "论文速读\n前沿论文速读", list(range(7)), "violet"),
                ("政策法规追踪", "监管追踪", [1], "clay"),
                ("行业动态解读", "行业动态观察\n行业动态追踪", [3], "ochre"),
                ("科普文化传播", "科学故事漫谈\n科普解读\n读毒故事\n生活中的毒物", [5], "violet"),
                ("毒理工具箱", "工具箱", [], "navy"),
                ("一毒一读", "", [], "clay"),
            ]:
                channels.append(Channel.objects.create(name=name, aliases=aliases, weekdays=days,
                                                        order=len(channels) + 1, tone=tone))
            for username, label, role in [
                ("preview-editor", "陈编辑", "editor"),
                ("preview-chief", "周主编", "chief"),
                ("preview-admin", "系统管理员", "owner"),
            ]:
                account = Account.objects.create_user(username, password="WeiduPreview!2026", first_name=label, role=role)
                if role == "editor":
                    editor = account
            self.ensure_preview_admin()

            start = today - timedelta(days=6)
            for index, channel in enumerate(channels[:5]):
                monthly = index >= 2
                first = today.replace(day=16)
                if today.day < 16:
                    first = (today.replace(day=1) - timedelta(days=1)).replace(day=16)
                campaign = Campaign.objects.create(
                    name=channel.name + (" · 月度征稿" if monthly else " · 双周征稿"),
                    channel=channel, start=first if monthly else start,
                    cadence="month" if monthly else "fortnight", group=group if not monthly else None,
                )
                if monthly:
                    campaign.authors.set((people[index - 2], people[index + 1], people[index + 2]))
                advance_campaign(campaign, today)
                if index == 0:
                    task = Assignment.objects.get(round__campaign=campaign, author=people[1])
                    task.quota = 4
                    task.save(update_fields=["quota"])

            titles = [
                ["从单细胞图谱看药物性肝损伤", "用多模态数据识别肝毒性风险", "类器官能预测药物的心脏毒性吗",
                 "用转录组追踪早期细胞应激", "药物扰动中的线粒体反应", "AI 如何识别潜在肾毒性",
                 "暴露剂量与器官反应", "急性毒性中细胞群的响应", "由影像读出药物毒性",
                 "细胞间信号与肝损伤"],
                ["本期速读｜细胞应激、毒性预测与药物筛选", "本期速读｜剂量反应与肾脏模型",
                 "本期速读｜器官芯片、免疫反应与心肌", "本期速读｜成像与化学暴露",
                 "本期速读｜分子筛选与类器官", "本期速读｜药物反应与细胞图谱",
                 "本期速读｜神经毒性与筛选模型", "本期速读｜单细胞与毒性终点",
                 "本期速读｜药物安全与虚拟细胞", "本期速读｜暴露与应激"],
                ["从一份新草案看替代动物试验的监管趋势"] if today.weekday() == 1 else [],
                ["预测毒性工具如何走向实际应用", "器官芯片平台的产业进展"],
                ["为什么同一种化学品会有不同风险", "读毒故事｜剂量如何改变结局"],
                ["毒理数据库的选用与比较"], [],
            ]
            for ci, channel in enumerate(channels):
                for ix, title in enumerate(titles[ci]):
                    received = timezone.make_aware(datetime.combine(today - timedelta(days=2), time(9))) + timedelta(
                        minutes=ix + ci * 20
                    )
                    sample_mail(people[(ix % 4) if ci < 2 else min(ci - 2, 3)].email,
                                f"【{channel.name}】{title}", f"sample-{ci}-{ix}", received)
            first_works = Manuscript.objects.filter(channel=channels[0]).order_by("first_received", "pk")
            first_works.filter(pk__in=[w.pk for w in first_works[:1]]).update(state="working", editor=editor)
            first_read = Manuscript.objects.filter(channel=channels[1]).order_by("first_received", "pk").first()
            first_read.state, first_read.editor = "working", editor
            first_read.save(update_fields=["state", "editor"])
            original, _ = sample_mail(people[4].email, "【论文解析】评价细胞损伤的时间窗口", "revision-original",
                                     timezone.now() - timedelta(hours=2))
            work = Manuscript.objects.get(versions__attachment__incoming=original)
            work.state, work.revision_note = "revision", "请补充对照组说明，并在结论中注明采样时间。"
            work.save(update_fields=["state", "revision_note"])
            sample_mail(people[4].email, "【论文解析】返修 · 细胞损伤的时间窗口", "revision-followup",
                        timezone.now() - timedelta(minutes=25))
            sample_mail(people[2].email, "投稿｜细胞测量数据整理", "pending-sort",
                        timezone.now() - timedelta(minutes=17))
            sample_mail(people[0].email, "【政策法规追踪】历史存稿｜监管要点备查", "historical-pending",
                        timezone.now() - timedelta(days=35), historical=True)
            for channel in channels:
                refresh_channel(channel, system)
            System.objects.filter(pk=1).update(last_sync=timezone.now(), last_worker=timezone.now())
        self.stdout.write(self.style.SUCCESS("预览样例已准备好。"))

    @staticmethod
    def ensure_preview_admin():
        if not Account.objects.filter(username="preview-operator").exists():
            Account.objects.create_user("preview-operator", password="WeiduPreview!2026",
                                        first_name="值班管理员", role=Account.Role.ADMIN)
