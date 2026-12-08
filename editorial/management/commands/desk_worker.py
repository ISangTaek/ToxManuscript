import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.utils import timezone

from editorial.mailbox import collect_mail_if_due
from editorial.models import Campaign, Channel, System
from editorial.workflow import advance_campaign, desk_lock, refresh_channel

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run mail collection and editorial background jobs."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        next_maintenance = 0
        while True:
            if time.monotonic() >= next_maintenance:
                close_old_connections()
                self.update_editorial_work()
                next_maintenance = time.monotonic() + 300
            try:
                collect_mail_if_due(force_due=options["once"])
            except Exception:
                logger.exception("Mail worker")
                close_old_connections()
                if options["once"]:
                    raise
            if options["once"]:
                break
            time.sleep(2)

    def update_editorial_work(self):
        System.current()
        problems = []
        for pk in Campaign.objects.filter(active=True).values_list("pk", flat=True):
            try:
                with transaction.atomic():
                    desk_lock()
                    advance_campaign(Campaign.objects.get(pk=pk))
            except Exception as exc:
                logger.exception("Campaign %s", pk)
                problems.append(f"征稿 {pk}：{exc}"[:300])
        try:
            with transaction.atomic():
                system = desk_lock()
                for channel in Channel.objects.all():
                    refresh_channel(channel, system)
        except Exception as exc:
            logger.exception("Calendar upkeep")
            problems.append(f"日历更新：{exc}"[:300])
        System.objects.filter(pk=1).update(last_worker=timezone.now(), worker_error="\n".join(problems))

