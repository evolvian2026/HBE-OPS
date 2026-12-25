from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ops import importer, samples
from ops.models import (
    Batch, ClassSession, College, Criterion, ImportRun, Project, Rubric, Student, User, Viva,
)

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
        demo = self.add_live_class()
        logins = [email for email, _, _ in STAFF] + [trainer.email, demo.email]
        self.stdout.write(f"Logins: {', '.join(logins)}\nPassword: {PASSWORD}")

    def add_live_class(self):
        """A class starting in 10 minutes with no campus location, to try check-in anywhere."""
        now = timezone.now().replace(second=0, microsecond=0)
        today = timezone.localdate()
        college = College.objects.create(name="Demo College")
        project = Project.objects.create(
            college=college, code="DEMO-01", name="Check-in Demo",
            start_date=today - timedelta(days=7), end_date=today + timedelta(days=90),
        )
        batch = Batch.objects.create(
            project=project, name="Demo Batch", rep_name="Demo Rep", rep_phone="+919000000199"
        )
        trainer = User(
            email="demo-trainer@example.com", full_name="Demo Trainer", role=User.Role.TRAINER,
            trainer_code="DEMO", phone="+919000000299",
        )
        trainer.set_password(PASSWORD)
        trainer.save()
        for start in (now - timedelta(days=1), now + timedelta(minutes=10)):
            ClassSession.objects.create(
                batch=batch, trainer=trainer, subject="Demo Class", venue="Room 1", starts_at=start,
                ends_at=start + timedelta(hours=1), assigned_at=now - timedelta(days=2),
            )
        for n in range(1, 13):
            student = Student.objects.create(college=college, roll_no=f"DEMO{n:02}", name=f"Student {n} Demo")
            student.batches.add(batch)
        rubric = Rubric.objects.create(name="Sample project viva")
        parts = [("Project understanding", 10), ("Implementation", 15), ("Presentation", 10),
                 ("Answers to questions", 15)]
        for n, (name, marks) in enumerate(parts):
            Criterion.objects.create(rubric=rubric, name=name, max_marks=marks, position=n)
        Viva.objects.create(batch=batch, title="Demo Viva", date=today, trainer=trainer, rubric=rubric)
        return trainer
