from django.core.management.base import BaseCommand

from ops import attendance


class Command(BaseCommand):
    help = "Raise alerts and breaches that are due. Run this every minute."

    def handle(self, **options):
        alerts, breaches = attendance.run_checks()
        if alerts or breaches:
            self.stdout.write(f"{alerts} alerts, {breaches} breaches")
