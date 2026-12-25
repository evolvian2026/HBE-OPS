import io
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import attendance, reports
from .models import Blueprint, Breach, College, MarkChange, Paper, Project, Rubric, Student, Viva, VivaResult
from .test_attendance import Base, minutes

MARCH = date(2027, 3, 1)


class ReportBase(Base):
    def take(self, day, late=0, early=0, trainer=None):
        """A class `day` days after the first one, already taken."""
        session = self.make_class(self.start + timedelta(days=day), trainer)
        session.started_at = session.starts_at + minutes(late)
        session.ended_at = session.ends_at - minutes(early)
        session.save()
        self.at(session.ends_at)
        return attendance.evaluate(session)

    def record(self, trainer=None, month=MARCH):
        return reports.trainer_records(month, trainer or self.trainer)[0]

    def uphold(self, breach):
        attendance.decide(breach.pk, self.central, True)


class RecordTests(ReportBase):
    def test_classes_hours_and_breaches(self):
        self.take(1)
        self.take(2, late=5)  # within the tolerance
        first = self.take(3, late=10)
        second = self.take(4, early=30)
        self.at(self.start + timedelta(days=5))
        attendance.run_checks()  # finds that the class made by setUp was missed
        r = self.record()
        self.assertEqual((r["due"], r["taken"], r["good"], r["percent"]), (5, 4, 2, 40))
        self.assertEqual((r["late"], r["early"], r["no_show"], r["undecided"]), (1, 1, 1, 3))
        self.assertEqual(r["hours"], 7.2)  # 2:00 + 1:55 + 1:50 + 1:30, rounded
        # The missed class came first, so it is the warning.
        self.assertEqual((r["deduction"], r["possible"]), (0, Decimal("1.5")))
        self.at(self.start + timedelta(days=16))
        for breach in (self.session.breaches.get(), first, second):
            self.uphold(breach)
        r = self.record()
        self.assertEqual((r["deduction"], r["possible"], r["warnings"]), (Decimal("1.5"), 0, 1))
        self.assertTrue(r["final"])

    def test_not_final_while_the_month_runs(self):
        self.at(timezone.make_aware(datetime(2027, 3, 31, 23, 59)))
        self.assertFalse(self.record()["final"])
        self.at(timezone.make_aware(datetime(2027, 4, 1, 0, 1)))
        self.assertTrue(self.record()["final"])

    def test_cancelled_breach_does_not_count_against_the_trainer(self):
        breach = self.take(1, late=20)
        attendance.decide(breach.pk, self.central, False, Breach.Cause.COLLEGE, "Gate closed")
        r = self.record()
        self.assertEqual((r["good"], r["late"], r["undecided"], r["possible"]), (1, 0, 0, 0))

    def test_extra_time_and_missing_checkout_add_no_hours(self):
        self.take(1, late=-20, early=-60)
        session = self.make_class(self.start + timedelta(days=2))
        session.started_at = session.starts_at
        session.save()
        self.at(session.ends_at + timedelta(hours=2))
        self.assertEqual(self.record()["hours"], 2.0)

    def test_replaced_trainer_keeps_the_breach_but_not_the_class(self):
        self.at(self.start + minutes(20))
        old = attendance.ClassSession.objects.get(pk=self.session.pk)
        self.session.trainer = self.other
        self.session.save()
        attendance.after_edit(self.session, old)
        self.start_class(late=25)
        self.finish_class()
        first, second = self.record(), self.record(self.other)
        self.assertEqual((first["due"], first["no_show"]), (0, 1))
        self.assertEqual((second["due"], second["good"], second["no_show"]), (1, 1, 0))
        row, = reports.project_rows(MARCH)
        self.assertEqual((row["due"], row["good"], row["not_taken"], row["breaches"]), (1, 0, 0, 1))

    def test_month_edges_use_local_time(self):
        for moment in (datetime(2027, 3, 31, 21, 0), datetime(2027, 4, 1, 0, 30)):
            self.make_class(timezone.make_aware(moment))
        self.session.delete()
        self.at(timezone.make_aware(datetime(2027, 4, 2)))
        self.assertEqual([self.record(month=m)["due"] for m in (MARCH, date(2027, 4, 1))], [1, 1])
        trend = {m: due for m, due, _, _ in reports.trend(date(2027, 4, 1))}
        self.assertEqual((len(trend), trend[MARCH], trend[date(2027, 4, 1)]), (6, 1, 1))

    def test_vivas_and_content(self):
        today = self.start.date()
        self.at(self.start)
        rubric = Rubric.objects.create(name="R")
        blueprint = Blueprint.objects.create(name="B", subject="S")

        def viva(title, days, submitted=None, **extra):
            return Viva.objects.create(
                batch=self.batch, title=title, date=today + timedelta(days=days), trainer=self.trainer,
                rubric=rubric, first_submitted_at=submitted, **extra)

        def paper(title, days, submitted=None, kind="exam", author=None, **extra):
            Paper.objects.create(
                kind=kind, title=title, project=self.project, blueprint=blueprint, needed_on=today + timedelta(days=days),
                author=author or self.trainer, first_submitted_at=submitted, **extra)

        changed = viva("on time", -2, self.start - timedelta(days=2), times_returned=2)
        viva("late", -3, self.start)
        viva("overdue", -1)
        viva("today, not in yet", 0)
        viva("last month", -20)
        paper("on time", 5, self.start - timedelta(days=2))
        paper("late", 6, self.start, times_returned=1)
        paper("overdue", 2, kind="practice")
        paper("due today", 7)
        paper("early", 10, self.start)
        paper("due next month", 16 + 7, self.start)  # 8 April less 7 days
        paper("reviewer's own", 5, author=self.central)
        student = Student.objects.create(college=self.college, roll_no="1", name="N")
        result = VivaResult.objects.create(viva=changed, student=student)
        for status in ("approved", "rejected"):
            MarkChange.objects.create(result=result, old={}, new={}, reason="r", requested_by=self.central, status=status)
        r = self.record()
        self.assertEqual((r["vivas"], r["vivas_late"], r["vivas_returned"], r["marks_changed"]), (3, 2, 2, 1))
        self.assertEqual((r["papers"], r["papers_late"], r["papers_returned"]), (4, 2, 1))
        row, = reports.project_rows(MARCH)
        self.assertEqual((row["vivas"], row["vivas_late"], row["papers"], row["papers_late"]), (3, 2, 5, 3))
        total = reports.totals([row])
        self.assertEqual((total["vivas_percent"], total["papers_on_time"]), (33, 2))


class DashboardTests(ReportBase):
    def test_projects_colleges_and_totals(self):
        second = College.objects.create(name="D")
        Project.objects.create(college=second, code="P2", name="Q", start_date="2027-01-01", end_date="2027-12-31")
        Project.objects.create(college=second, code="OLD", name="O", start_date="2026-01-01", end_date="2026-12-31")
        self.take(1)
        self.take(2, late=30)
        rows = reports.project_rows(MARCH)
        self.assertEqual([r["project"].code for r in rows], ["P1", "P2"])
        self.assertEqual((rows[0]["due"], rows[0]["good"], rows[0]["percent"], rows[1]["percent"]), (3, 1, 33, None))
        # Nobody took the first class. It shows even before a breach is recorded.
        self.assertEqual((rows[0]["not_taken"], rows[0]["breaches"]), (1, 1))
        self.assertEqual(reports.trend(MARCH)[-1], (MARCH, 3, 1, 33))
        self.assertEqual(reports.trend(MARCH, second)[-1], (MARCH, 0, 0, None))
        self.client.force_login(self.central)
        page = self.client.get(reverse("dashboard"), {"month": "2027-03", "college": second.pk})
        self.assertContains(page, "No classes")
        self.assertNotContains(page, "33%")
        self.assertContains(self.client.get(reverse("dashboard")), "33%")

    def test_percent_never_rounds_up_to_all(self):
        self.assertEqual((reports.percent(999, 1000), reports.percent(3, 3), reports.percent(0, 0)), (99, 100, None))

    def test_odd_addresses_fall_back(self):
        self.at(self.start)
        self.client.force_login(self.central)
        for query in ("month=9999-99", "month=2027-04", "month=x&college=x", "college=²", "college=999", "page=99&q=zz"):
            for name in ("dashboard", "records"):
                self.assertContains(self.client.get(f"{reverse(name)}?{query}"), "March 2027")

    def test_who_can_see_records(self):
        breach = self.take(1, late=30)
        own, everyone = reverse("my_record"), [reverse(n) for n in ("dashboard", "records", "records_excel")]
        everyone.append(reverse("record", args=[self.trainer.pk]))
        self.client.force_login(self.trainer)
        self.assertContains(self.client.get(own), breach.what)
        for url in everyone:
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(own), breach.what)
        self.client.force_login(self.central)
        for url in everyone:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(own).status_code, 403)
        self.assertEqual(self.client.get(reverse("record", args=[self.central.pk])).status_code, 404)

    def test_excel_matches_the_page(self):
        self.trainer.full_name = "=1+1"
        self.trainer.save()
        self.take(1, late=30)
        self.client.force_login(self.central)
        data = self.client.get(reverse("records_excel"), {"month": "2027-03"}).content
        sheet = load_workbook(io.BytesIO(data)).active
        head = [c.value for c in sheet[4]]
        rows = {row[0].value: dict(zip(head, row)) for row in sheet.iter_rows(min_row=5)}
        self.assertEqual(rows["T1"]["Trainer"].data_type, "s")
        self.assertEqual((rows["T1"]["Classes due"].value, rows["T1"]["Late starts"].value), (2, 1))
        self.assertEqual(rows["T2"]["Classes due"].value, 0)
        self.assertIn("Pilot", sheet["A2"].value)

    def test_former_trainers_stay_in_months_they_worked(self):
        self.take(1)
        for person in (self.trainer, self.other):
            person.is_active = False
            person.save()
        self.assertEqual([r["trainer"] for r in reports.trainer_records(MARCH)], [self.trainer])
