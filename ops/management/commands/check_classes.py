from django.core.management.base import BaseCommand

from ops import attendance, notices, server, whatsapp


class Command(BaseCommand):
    help = "Raise alerts and breaches that are due and send WhatsApp messages. Run this every minute."

    def handle(self, **options):
        try:
            alerts, breaches = attendance.run_checks()
            notices.queue_reminders()
        finally:
            sent = whatsapp.send_due()  # a fault above must not hold back what is already queued
        server.stamp(server.CHECK)
        if alerts or breaches or sent:
            self.stdout.write(f"{alerts} alerts, {breaches} breaches, {sent} messages")
