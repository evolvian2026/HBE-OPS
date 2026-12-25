from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ops import importer, samples
from ops.models import ImportRun, User

PASSWORD = "demo-pass-2027"
STAFF = [
    ("admin@example.com", "Demo Admin", User.Role.ADMIN),
    ("central@example.com", "Demo Central Team", User.Role.CENTRAL),
    ("reviewer1@example.com", "Anoop Dobhal", User.Role.REVIEWER),
    ("reviewer2@example.com", "Rajendra Kumar", User.Role.REVIEWER),
]


class Command(BaseCommand):
    help = "Load made-up data and demo logins. Works only with DEBUG=1 on an empty database."

    @transaction.atomic
    def handle(self, **options):
        if not settings.DEBUG:
            raise CommandError("Demo logins use a known password, so this needs DEBUG=1.")
        if User.objects.exists():
            raise CommandError("The database already has users. Use an empty database.")
        for email, name, role in STAFF:
            user = User(email=email, full_name=name, role=role)
            user.set_password(PASSWORD)
            user.save()
        for kind in ImportRun.Kind.values:
            data = importer.build_workbook(kind, samples.sample_rows(kind, timezone.localdate()))
            report = importer.apply(kind, importer.read_file(kind, "sample.xlsx", data))
            if not report.ok:
                raise CommandError(f"{kind}: {report.errors}")
            self.stdout.write(f"{kind}: {report.summary}")
        trainer = User.objects.get(trainer_code="T001")
        trainer.set_password(PASSWORD)
        trainer.save()
        logins = [email for email, _, _ in STAFF] + [trainer.email]
        self.stdout.write(f"Logins: {', '.join(logins)}\nPassword: {PASSWORD}")
