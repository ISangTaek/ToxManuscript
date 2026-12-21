import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from editorial.models import System
from editorial.scheduling import recover_due


class Command(BaseCommand):
    help = "Restore cooled manuscripts independently of mailbox polling."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            try:
                recover_due()
            except Exception as error:
                logging.exception("Withdrawal recovery failed")
                if options["once"]:
                    raise
                System.objects.filter(pk=1).update(recovery_error=str(error)[:300])
            if options["once"]:
                return
            time.sleep(5)
