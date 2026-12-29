# Generated for V2.4.0 awards statistics

from django.db import migrations, models

INITIAL_AWARD_GROUPS = {
    "analysis": ["论文解析"],
    "brief": ["文献速读"],
    "column": [
        "政策法规追踪",
        "行业动态解读",
        "科普文化传播",
        "模型上新新闻",
        "模型方法精读",
        "行业思想洞察",
    ],
}


def seed_award_groups(apps, schema_editor):
    Channel = apps.get_model("editorial", "Channel")
    for group, names in INITIAL_AWARD_GROUPS.items():
        Channel.objects.filter(name__in=names).update(award_group=group)


def reset_award_groups(apps, schema_editor):
    Channel = apps.get_model("editorial", "Channel")
    names = [name for group in INITIAL_AWARD_GROUPS.values() for name in group]
    Channel.objects.filter(name__in=names).update(award_group="none")


class Migration(migrations.Migration):

    dependencies = [
        ("editorial", "0018_stats_archive"),
    ]

    operations = [
        migrations.AddField(
            model_name="channel",
            name="award_group",
            field=models.CharField(
                blank=True,
                choices=[
                    ("analysis", "论文解析"),
                    ("column", "专栏"),
                    ("brief", "论文速读"),
                    ("none", "不参与"),
                ],
                default="none",
                help_text="6 个专栏栏目合并为「专栏」一组参与月度评奖。",
                max_length=12,
                verbose_name="月度评奖类别",
            ),
        ),
        migrations.AddField(
            model_name="author",
            name="article_award_banned_year",
            field=models.PositiveIntegerField(
                blank=True, db_index=True, null=True, verbose_name="文章鬼手禁赛年度"
            ),
        ),
        migrations.AddField(
            model_name="publication",
            name="award_disqualified",
            field=models.BooleanField(default=False, verbose_name="评奖剔除"),
        ),
        migrations.RunPython(seed_award_groups, reset_award_groups),
    ]
