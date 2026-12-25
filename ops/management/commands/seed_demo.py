from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ops import attendance, content, importer, samples
from ops.models import (
    Batch, Blueprint, BlueprintRow, Breach, ClassSession, College, Criterion, ImportRun, Message, Paper, Project,
    Rubric, Student, User, Viva,
)

PASSWORD = "demo-pass-2027"
STAFF = [
    ("admin@example.com", "Demo Admin", User.Role.ADMIN),
    ("central@example.com", "Demo Central Team", User.Role.CENTRAL),
    ("reviewer1@example.com", "Reviewer One Sample", User.Role.REVIEWER),
    ("reviewer2@example.com", "Reviewer Two Sample", User.Role.REVIEWER),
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
        self.add_history()
        Message.objects.all().delete()  # nobody should be told about made-up history
        User.objects.filter(email="central@example.com").update(phone="+919000000198")
        User.objects.exclude(phone="").update(whatsapp_number=F("phone"))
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
        self.add_content(project, trainer, today)
        return trainer

    def add_history(self):
        """About three months of past classes, some of them with breaches, for the reports."""
        today = timezone.localdate()
        central = User.objects.get(email="central@example.com")
        Project.objects.update(start_date=today - timedelta(days=90))
        teaching = list(zip(
            Batch.objects.order_by("project__code", "name"),
            User.objects.filter(role=User.Role.TRAINER).order_by("trainer_code"),
        ))
        faulty = []
        for back in range(85, 1, -1):
            day = today - timedelta(days=back)
            if day.weekday() == 6:
                continue
            for n, (batch, trainer) in enumerate(teaching):
                start = timezone.make_aware(datetime.combine(day, time(9)))
                end = start + timedelta(hours=2)
                late = early = 0
                fault = (back * 7 + n * 5) % (11 + 6 * n)
                if fault == 1:
                    late = 12 + n * 4
                elif fault == 2:
                    early = 10 + n * 5
                missed = fault == 3 and back % 2
                session = ClassSession.objects.create(
                    batch=batch, trainer=trainer, subject=trainer.subjects or "Demo Class", venue="Room 1",
                    starts_at=start, ends_at=end, assigned_at=start - timedelta(days=7),
                    started_at=None if missed else start + timedelta(minutes=late),
                    ended_at=None if missed else end - timedelta(minutes=early),
                )
                if late or early or missed:
                    faulty.append(session)
        for n, session in enumerate(faulty):
            breach = attendance.evaluate(session)
            Breach.objects.filter(pk=breach.pk).update(recorded_at=session.ends_at)
            if session.ends_at < timezone.now() - timedelta(days=6):
                excused = n % 6 == 5
                attendance.decide(
                    breach.pk, central, not excused, Breach.Cause.COLLEGE if excused else "", "Sample decision"
                )

    def add_content(self, project, trainer, today):
        blueprint = Blueprint.objects.create(name="Sample aptitude test", subject="Quantitative Aptitude")
        for topic, difficulty, kind, count, marks in (
            ("Percentages", "easy", "mcq", 2, 1), ("Averages", "medium", "mcq", 1, 2),
            ("Profit and loss", "hard", "descriptive", 1, 6),
        ):
            BlueprintRow.objects.create(
                blueprint=blueprint, topic=topic, difficulty=difficulty, kind=kind, count=count, marks=marks
            )
        exam, _ = (
            Paper.objects.create(
                kind=kind, title=title, project=project, blueprint=blueprint, minutes=30,
                needed_on=today + timedelta(days=days), author=trainer,
            )
            for kind, title, days in (("exam", "Demo Exam", 14), ("practice", "Demo Practice Set", 10))
        )
        for paper in project.papers.all():
            content.build_questions(paper)
        questions = [
            ("What is 25% of 80?", ["15", "20", "25", "40"], "B", ""),
            ("A price rises from 200 to 250. What is the percentage increase?", ["20%", "25%", "50%", "5%"], "B", ""),
            ("The average of 4, 8 and 12 is:", ["6", "8", "10", "12"], "B", ""),
            ("An item bought for 500 is sold at a 20% profit. Find the selling price and show your working.",
             [], "", "Profit is 100 (3 marks). Selling price is 600 (3 marks)."),
        ]
        for number, question in enumerate(questions, start=1):
            content.save_question(exam.pk, trainer, number, *question)
        content.submit(exam.pk, trainer)
