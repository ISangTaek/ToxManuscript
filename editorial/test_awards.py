"""Unit and view tests for monthly and annual awards."""

from datetime import date, datetime, timedelta

from django.test import TestCase
from django.utils import timezone

from . import awards, stats_claims
from .models import (
    Account,
    ArticleStat,
    Audit,
    Author,
    Channel,
    Manuscript,
    Publication,
    StatsImportBatch,
)


def aware(day, hour=12):
    return timezone.make_aware(datetime(day.year, day.month, day.day, hour))


class AwardFixture(TestCase):
    YEAR = 2026
    MONTH = 6
    DAY = date(2026, 6, 10)

    def setUp(self):
        self.chief = Account.objects.create_user("chief", role="chief")
        self.editor = Account.objects.create_user("editor", role="editor")
        self.client.force_login(self.chief)
        self.due = self.DAY + awards.WEEK
        self.batch = StatsImportBatch.objects.create(
            filename="award.xls", digest="award-fixture", actor=self.chief, day=self.due,
        )
        self.channels = {
            key: Channel.objects.create(name=label, award_group=key)
            for key, label in awards.MONTH_GROUPS
        }
        self.channels["none"] = Channel.objects.create(name="不参与栏目", award_group="none")
        self.authors = {
            name: Author.objects.create(name=name, pen=name)
            for name in ("甲", "乙", "丙", "丁")
        }

    def add_pub(self, key, author, group="analysis", day=None, read=100, follow=10,
                completion=0.5, share=1, snapshot=True, batch=None, published=True,
                claim_status="claimed", link_work=True, disqualified=False):
        day = day or self.DAY
        channel = self.channels[group]
        pub = Publication.objects.create(
            sn=f"{key:032x}",
            title=f"推文 {key}",
            published_at=aware(day) if published else None,
            author=self.authors[author] if claim_status == "claimed" else None,
            channel=channel if claim_status == "claimed" else None,
            claim_status=claim_status,
            award_disqualified=disqualified,
        )
        if link_work and claim_status == "claimed":
            work = Manuscript.objects.create(
                title=f"原稿 {key}",
                author=self.authors[author],
                channel=channel,
                state=Manuscript.State.PUBLISHED,
                first_received=aware(day - timedelta(days=3)),
                queue_time=aware(day - timedelta(days=2)),
                published_at=aware(day) if published else None,
            )
            pub.manuscripts.set([work])
        if snapshot:
            ArticleStat.objects.create(
                publication=pub,
                stat_day=day + awards.WEEK,
                batch=self.batch if batch is None else batch,
                read_count=read,
                share_count=share,
                follow_count=follow,
                read_completion=completion,
            )
        return pub


class PeriodAndSnapshotTests(AwardFixture):
    def test_month_and_year_ranges(self):
        self.assertEqual(awards.month_range(2026, 12), (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(awards.month_range(2024, 2), (date(2024, 2, 1), date(2024, 2, 29)))
        self.assertEqual(awards.year_range(2026), (date(2026, 1, 1), date(2026, 12, 31)))

    def test_period_follows_published_date_not_stat_day(self):
        pub = self.add_pub(1, "甲", day=date(2026, 12, 31), read=200)
        data = awards.evaluate("year", 2026)
        self.assertEqual([r["pub"].pk for r in data["rows"]], [pub.pk])
        self.assertEqual(data["rows"][0]["stat_day"], date(2027, 1, 7))
        self.assertEqual(awards.evaluate("year", 2027)["rows"], [])
        self.assertEqual(awards.evaluate("month", 2026, 12)["rows"][0]["pub"].pk, pub.pk)

    def test_missing_or_legacy_snapshot_goes_to_gaps_not_zero(self):
        missing = self.add_pub(1, "甲", snapshot=False)
        legacy = self.add_pub(2, "乙")
        ArticleStat.objects.filter(publication=legacy).update(batch=None)
        data = awards.evaluate("month", 2026, 6)
        self.assertEqual(data["rows"], [])
        self.assertEqual({p.pk for p in data["gaps"]}, {missing.pk, legacy.pk})
        self.assertIsNone(awards.chosen_snapshot(legacy))


class ScoringTests(AwardFixture):
    def test_monthly_normalization_and_weights(self):
        # 组内 Rmax=200, Fmax=20, Cmax=0.8
        self.add_pub(1, "甲", read=200, follow=20, completion=0.8, share=99)
        self.add_pub(2, "乙", read=100, follow=10, completion=0.4, share=1)
        group = awards.evaluate("month", 2026, 6)["groups"][0]
        by_name = {r["author"].name: r for r in group["rows"]}
        self.assertEqual(by_name["甲"]["score_display"], 100.0)
        self.assertEqual(by_name["乙"]["score_read"], 50.0)
        self.assertEqual(by_name["乙"]["score_follow"], 50.0)
        self.assertEqual(by_name["乙"]["score_article"], 50.0)
        self.assertAlmostEqual(by_name["乙"]["score"], 50.0)
        self.assertEqual(by_name["乙"]["share_count"], 1)
        self.assertEqual(group["winner"]["author"].name, "甲")

    def test_zero_max_no_division_error(self):
        self.add_pub(1, "甲", read=0, follow=0, completion=0)
        self.add_pub(2, "乙", read=0, follow=0, completion=0)
        group = awards.evaluate("month", 2026, 6)["groups"][0]
        self.assertTrue(all(r["score"] == 0 for r in group["rows"]))

    def test_author_mean_and_tie_break_by_total_reads(self):
        # 甲（2 篇 × 50 分）与乙（1 篇 × 50 分）同分，甲累计阅读 200 > 乙 100
        self.add_pub(1, "甲", read=100, follow=10, completion=0.5)
        self.add_pub(2, "甲", read=100, follow=10, completion=0.5)
        self.add_pub(3, "乙", read=100, follow=10, completion=0.5)
        self.add_pub(4, "丙", read=90, follow=10, completion=0.5)
        group = awards.evaluate("month", 2026, 6)["groups"][0]
        self.assertEqual(group["rankings"][0]["author"].name, "甲")
        self.assertEqual(group["rankings"][0]["count"], 2)
        self.assertEqual(group["rankings"][0]["read_total"], 200)
        self.assertEqual(group["rankings"][1]["author"].name, "乙")

    def test_column_channels_merge_into_one_group(self):
        names = ["政策法规追踪", "行业动态解读", "科普文化传播", "模型上新新闻", "模型方法精读", "行业思想洞察"]
        for idx, name in enumerate(names, 1):
            channel = Channel.objects.create(name=name, award_group="column")
            pub = Publication.objects.create(sn=f"{idx + 100:032x}", title=name, published_at=aware(self.DAY),
                                             author=self.authors["甲"], channel=channel, claim_status="claimed")
            work = Manuscript.objects.create(title=name, author=self.authors["甲"], channel=channel,
                                             state=Manuscript.State.PUBLISHED,
                                             first_received=aware(self.DAY), queue_time=aware(self.DAY))
            pub.manuscripts.set([work])
            ArticleStat.objects.create(publication=pub, stat_day=self.due, batch=self.batch,
                                       read_count=idx * 10, follow_count=idx, read_completion=0.1 * idx)
        group = next(g for g in awards.evaluate("month", 2026, 6)["groups"] if g["key"] == "column")
        self.assertEqual(len(group["rows"]), 6)
        self.assertEqual(group["winner"]["author"].name, "甲")

    def test_annual_three_awards_use_distinct_aggregations(self):
        # 甲：平均阅读高；乙：累计关注高；丙：平均完读率高
        self.add_pub(1, "甲", read=300, follow=1, completion=0.3)
        self.add_pub(2, "甲", read=200, follow=1, completion=0.2)
        self.add_pub(3, "乙", read=100, follow=100, completion=0.4)
        self.add_pub(4, "乙", read=100, follow=100, completion=0.4)
        self.add_pub(5, "丙", read=50, follow=2, completion=0.9)
        result = awards.evaluate("year", 2026)
        winners = {a["key"]: a["winner"]["author"].name for a in result["awards"]}
        self.assertEqual(winners, {"traffic": "甲", "follow": "乙", "article": "丙"})
        traffic = next(a for a in result["awards"] if a["key"] == "traffic")
        self.assertEqual(traffic["rankings"][0]["value"], 250)


class EligibilityTests(AwardFixture):
    def test_excluded_filters_and_disqualified(self):
        ok = self.add_pub(1, "甲", read=100)
        self.add_pub(2, "乙", read=999, claim_status="excluded")
        self.add_pub(3, "丙", read=999, claim_status="pending")
        self.add_pub(4, "丁", group="none", read=999)
        self.add_pub(5, "乙", link_work=False, read=999)
        self.add_pub(6, "丙", disqualified=True, read=999)
        archived = self.add_pub(7, "丁", read=999)
        Publication.objects.filter(pk=archived.pk).update(stats_archived=True)
        data = awards.evaluate("month", 2026, 6)
        self.assertEqual([r["pub"].pk for r in data["rows"]], [ok.pk])
        c = data["excluded_counts"]
        self.assertEqual(c["excluded"], 1)
        self.assertEqual(c["pending"], 1)
        self.assertEqual(c["unlinked"], 1)
        self.assertEqual(c["no_group"], 1)
        self.assertEqual(c["disqualified"], 1)
        self.assertEqual(c["archived"], 1)

    def test_annual_ban_only_affects_article_award(self):
        self.add_pub(1, "甲", read=500, follow=500, completion=0.99)
        self.add_pub(2, "乙", read=100, follow=10, completion=0.5)
        self.authors["甲"].article_award_banned_year = 2026
        self.authors["甲"].save(update_fields=["article_award_banned_year"])
        data = awards.evaluate("year", 2026)
        winners = {a["key"]: a["winner"]["author"].name for a in data["awards"]}
        self.assertEqual(winners, {"traffic": "甲", "follow": "甲", "article": "乙"})
        self.assertEqual(data["excluded_counts"]["banned_authors"], 1)
        self.assertEqual(data["excluded_counts"]["banned_pubs"], 1)


class AwardsViewTests(AwardFixture):
    def test_month_and_year_pages_and_csv_export(self):
        self.add_pub(1, "甲", read=100, follow=10, completion=0.5, share=1)
        month = self.client.get("/stats/awards/?mode=month&year=2026&month=6")
        self.assertEqual(month.status_code, 200)
        self.assertContains(month, "评奖统计")
        self.assertContains(month, "冠军")
        self.assertContains(month, "综合分")
        self.assertNotContains(month, "七日统计")
        year = self.client.get("/stats/awards/?mode=year&year=2026")
        self.assertEqual(year.status_code, 200)
        self.assertContains(year, "流量王者")
        self.assertContains(year, "吸粉大师")
        self.assertContains(year, "文章鬼手")
        export = self.client.get("/stats/awards/?mode=month&year=2026&month=6&export=1")
        self.assertEqual(export.status_code, 200)
        content = export.content.decode("utf-8-sig")
        self.assertTrue(export.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("【推文明细】", content)
        self.assertIn("推文 1", content)

    def test_csv_formula_injection_escaped(self):
        pub = self.add_pub(1, "甲")
        pub.title = "=CMD|calc"
        pub.save(update_fields=["title"])
        export = self.client.get("/stats/awards/?mode=month&year=2026&month=6&export=1")
        self.assertIn("'=CMD|calc", export.content.decode("utf-8-sig"))

    def test_empty_period_placeholder(self):
        res = self.client.get("/stats/awards/?mode=month&year=2020&month=1")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "暂无合格且有 T+7 快照的参评推文")

    def test_qualification_management_all_roles_and_audit(self):
        """editor（非 can_manage）也可执行资格管理，且写审计留痕。"""
        self.client.force_login(self.editor)
        pub = self.add_pub(1, "甲")
        res = self.client.post("/stats/awards/?mode=month&year=2026&month=6", {
            "action": "author_ban", "author": self.authors["甲"].pk, "year": "2026",
        })
        self.assertEqual(res.status_code, 302)
        self.authors["甲"].refresh_from_db()
        self.assertEqual(self.authors["甲"].article_award_banned_year, 2026)
        res = self.client.post("/stats/awards/?mode=month&year=2026&month=6", {
            "action": "pub_disqualify", "pub": pub.pk, "disqualified": "1",
        })
        self.assertEqual(res.status_code, 302)
        pub.refresh_from_db()
        self.assertTrue(pub.award_disqualified)
        self.assertTrue(Audit.objects.filter(actor=self.editor, action="设置文章鬼手禁赛").exists())
        self.assertTrue(Audit.objects.filter(actor=self.editor, action="设置推文评奖剔除").exists())
        self.assertEqual(awards.evaluate("month", 2026, 6)["rows"], [])
        # 留空年度解除禁赛
        self.client.post("/stats/awards/?mode=month&year=2026&month=6", {
            "action": "author_ban", "author": self.authors["甲"].pk, "year": "",
        })
        self.authors["甲"].refresh_from_db()
        self.assertIsNone(self.authors["甲"].article_award_banned_year)

    def test_claim_ui_tightened_and_backend_compatible(self):
        pub = self.add_pub(1, "甲", snapshot=False)
        work = Manuscript.objects.get(publications=pub)
        Manuscript.objects.filter(pk=work.pk).update(title="推文 1")
        pub.manuscripts.clear()
        pub.claim_status = "pending"
        pub.author = None
        pub.channel = None
        pub.save(update_fields=["claim_status", "author", "channel"])
        detail = self.client.get(f"/stats/claim/{pub.pk}/")
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'name="author"')
        self.assertNotContains(detail, 'name="channel"')
        self.assertContains(detail, "收稿 ")
        changed = stats_claims.claim(self.chief, pub.pk, {
            "revision": str(pub.revision), "status": "claimed", "work": work.pk,
        })
        self.assertTrue(changed)
        pub.refresh_from_db()
        self.assertEqual(pub.author_id, work.author_id)
        self.assertEqual(pub.channel_id, work.channel_id)
        # 后端兼容分支仍可用
        stats_claims.claim(self.chief, pub.pk, {
            "revision": str(pub.revision), "status": "claimed",
            "unlink": "1", "author": self.authors["乙"].pk,
        })
        pub.refresh_from_db()
        self.assertEqual(pub.author_id, self.authors["乙"].pk)
