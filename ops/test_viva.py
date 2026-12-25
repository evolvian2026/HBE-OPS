import io
import json
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from openpyxl import load_workbook

from . import viva as marks
from .errors import Refused
from .models import AuditLog, Criterion, MarkChange, Rubric, Student, Viva, VivaResult
from .test_attendance import Base


class VivaBase(Base):
    def setUp(self):
        super().setUp()
        self.at(self.start)
        self.rubric = Rubric.objects.create(name="R")
        self.c1 = Criterion.objects.create(rubric=self.rubric, name="Work", max_marks=30, position=0)
        self.c2 = Criterion.objects.create(rubric=self.rubric, name="Talk", max_marks=20, position=1)
        self.students = [self.student(n) for n in range(20)]
        self.viva = Viva.objects.create(
            batch=self.batch, title="Final", date=self.start.date(), trainer=self.trainer, rubric=self.rubric
        )
        marks.sync_students(self.viva)

    def student(self, n):
        student = Student.objects.create(college=self.college, roll_no=f"R{n:02}", name=f"Name {n}")
        student.batches.add(self.batch)
        return student

    def save(self, n, work=20, talk=10, absent=False, version=None, remarks=""):
        result = self.viva.results.get(student=self.students[n])
        return marks.save_result(
            self.viva.pk, self.trainer, result.pk, result.version if version is None else version,
            absent, {str(self.c1.pk): str(work), str(self.c2.pk): str(talk)}, remarks,
        )

    def fill(self):
        """Varied, ordinary marks: totals from 25 to 34."""
        for n in range(20):
            self.save(n, work=15 + n % 10)

    def submit(self):
        marks.submit(self.viva.pk, self.trainer)
        self.viva.refresh_from_db()

    def check_all(self):
        for result in self.viva.results.all():
            if result.needs_check:
                marks.record_check(self.viva.pk, result.pk, self.central, True, "")

    def lock(self):
        self.fill()
        self.submit()
        self.check_all()
        marks.lock(self.viva.pk, self.central, "")
        self.viva.refresh_from_db()


class RuleTests(VivaBase):
    def test_total_is_calculated(self):
        self.assertEqual(self.save(0, "17.5", "9").total, Decimal("26.5"))

    def test_impossible_marks_are_refused(self):
        for work in ("31", "-1", "", "abc", "NaN", "Infinity", "10.25", "1e5"):
            with self.subTest(work), self.assertRaises(Refused):
                self.save(0, work)
        self.assertFalse(self.viva.results.exclude(status="pending").exists())

    def test_same_save_twice_is_harmless_but_a_stale_change_is_not(self):
        self.save(0, 20, version=0)
        self.assertEqual(self.save(0, 20, version=0).version, 1)
        with self.assertRaises(marks.Conflict):
            self.save(0, 25, version=0)

    def test_not_before_the_day(self):
        self.at(self.start - timedelta(days=1))
        with self.assertRaisesMessage(Refused, "from the day"):
            self.save(0)

    def test_every_student_must_be_done(self):
        for n in range(19):
            self.save(n, work=10 + n)
        with self.assertRaisesMessage(Refused, "1 students"):
            self.submit()
        self.save(19, absent=True)
        self.submit()
        self.assertEqual(self.viva.status, "submitted")
        with self.assertRaises(Refused):
            self.save(0, 1)

    def test_student_list_follows_the_batch_until_marked(self):
        self.save(0)
        for n in (0, 1):
            self.students[n].batches.clear()
        self.student(50)
        marks.sync_students(self.viva)
        rolls = set(self.viva.results.values_list("student__roll_no", flat=True))
        self.assertEqual(("R00" in rolls, "R01" in rolls, "R50" in rolls), (True, False, True))

    def test_ordinary_marks_get_a_ten_percent_sample(self):
        self.fill()
        self.submit()
        self.assertEqual((self.viva.warnings, self.viva.results.filter(in_sample=True).count()), ([], 2))
        self.assertFalse(self.viva.results.exclude(flags=[]).exists())

    def test_flags(self):
        self.fill()
        self.save(0, 30, 20)
        self.save(1, 0, 0)
        self.submit()
        flags = {r.student.roll_no: r.flags for r in self.viva.results.exclude(flags=[])}
        self.assertEqual(set(flags), {"R00", "R01"})
        self.assertIn("Full marks", flags["R00"])
        self.assertIn("Zero marks", flags["R01"])

    def test_same_total_for_everyone_needs_an_explanation(self):
        for n in range(20):
            self.save(n)
        self.submit()
        self.assertIn("20 of 20", self.viva.warnings[0])
        self.check_all()
        with self.assertRaisesMessage(Refused, "Explain"):
            marks.lock(self.viva.pk, self.central, "")
        marks.lock(self.viva.pk, self.central, "Group project")

    def test_many_absent(self):
        for n in range(20):
            self.save(n, work=n, absent=n < 7)
        self.submit()
        self.assertIn("7 of 20", self.viva.warnings[0])

    def test_problem_goes_back_and_is_checked_again(self):
        self.fill()
        self.save(0, 30, 20)
        self.submit()
        result = self.viva.results.get(student=self.students[0])
        with self.assertRaises(Refused):
            marks.record_check(self.viva.pk, result.pk, self.central, False, "")
        self.check_all()
        marks.record_check(self.viva.pk, result.pk, self.central, False, "Student says 25")
        with self.assertRaisesMessage(Refused, "problem"):
            marks.lock(self.viva.pk, self.central, "")
        marks.return_to_trainer(self.viva.pk, "Fix R00")
        self.viva.refresh_from_db()
        self.assertEqual(self.viva.times_returned, 1)
        checked = set(self.viva.results.filter(in_sample=True).values_list("pk", flat=True))
        self.save(0, 17, 10)
        self.submit()
        result.refresh_from_db()
        self.assertTrue(result.needs_check and not result.check_state)
        self.assertLessEqual(checked, set(self.viva.results.filter(in_sample=True).values_list("pk", flat=True)))
        with self.assertRaisesMessage(Refused, "1 still"):
            marks.lock(self.viva.pk, self.central, "")

    def test_change_after_locking_needs_a_second_person(self):
        self.lock()
        result = self.viva.results.get(student=self.students[0])
        new = {str(self.c1.pk): "20", str(self.c2.pk): "10"}
        change = marks.request_change(result.pk, self.central, False, new, "Typing mistake")
        with self.assertRaisesMessage(Refused, "already waiting"):
            marks.request_change(result.pk, self.trainer, True, {}, "x")
        with self.assertRaisesMessage(Refused, "Someone other"):
            marks.decide_change(change.pk, self.central, True, "")
        result.refresh_from_db()
        self.assertEqual(result.total, Decimal(25))
        marks.decide_change(change.pk, self.user("admin", "admin"), True, "")
        result.refresh_from_db()
        self.assertEqual((result.total, change.old["total"]), (Decimal(30), "25.0"))
        change = marks.request_change(result.pk, self.trainer, True, {}, "Was absent")
        marks.decide_change(change.pk, self.central, True, "")
        result.refresh_from_db()
        self.assertEqual((result.status, result.total, result.scores), ("absent", None, {}))


class PageTests(VivaBase):
    def post(self, body, viva=None):
        return self.client.post(
            reverse("my_viva_save", args=[(viva or self.viva).pk]), json.dumps(body), content_type="application/json"
        )

    def test_save_endpoint(self):
        result = self.viva.results.first()
        body = {"id": result.pk, "version": 0, "absent": False, "remarks": "Good",
                "scores": {str(self.c1.pk): "20", str(self.c2.pk): "10.5"}}
        self.client.force_login(self.trainer)
        response = self.post(body)
        self.assertEqual((response.status_code, response.json()["saved"]["total"]), (200, "30.5"))
        body["scores"][str(self.c1.pk)] = "21"
        self.assertEqual(self.post(body).status_code, 409)
        self.assertEqual(self.post(body | {"version": 1}).status_code, 200)
        for bad in ([], {}, "x", body | {"scores": 5}, body | {"id": "x"}, body | {"id": 10**30}):
            with self.subTest(str(bad)[:40]):
                self.assertEqual(self.post(bad).status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.post(body).status_code, 404)
        self.assertEqual(self.client.get(reverse("my_viva", args=[self.viva.pk])).status_code, 404)

    def test_full_flow_through_the_pages(self):
        self.fill()
        mine = reverse("my_viva", args=[self.viva.pk])
        detail = reverse("viva_detail", args=[self.viva.pk])
        self.client.force_login(self.trainer)
        self.assertContains(self.client.get(mine), "viva-data")
        self.assertContains(self.client.get("/"), "Final")
        self.client.post(mine)
        self.assertContains(self.client.get(mine), "Waiting for checking")
        self.client.force_login(self.central)
        self.assertContains(self.client.get("/"), "Vivas waiting for checking")
        self.assertContains(self.client.get(detail), "2 still to check")
        for result in self.viva.results.filter(in_sample=True):
            self.client.post(detail, {"action": "correct", "result": result.pk})
        for name in ("viva_print", "viva_excel"):
            self.assertEqual(self.client.get(reverse(name, args=[self.viva.pk])).status_code, 404)
        self.client.post(detail, {"action": "lock"})
        self.viva.refresh_from_db()
        self.assertEqual((self.viva.status, self.viva.locked_by), ("locked", self.central))
        self.assertTrue(AuditLog.objects.filter(action="Viva marks locked").exists())
        self.assertContains(self.client.get(detail), "Request change")
        self.assertContains(self.client.get(reverse("viva_print", args=[self.viva.pk])), "College representative")

        result = self.viva.results.first()
        change_url = reverse("mark_change_new", args=[result.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(change_url).status_code, 404)
        self.client.force_login(self.trainer)
        self.assertContains(self.client.get(mine), "Request change")
        self.assertContains(self.client.get(change_url), 'value="15"')
        data = {f"c{self.c1.pk}": "29", f"c{self.c2.pk}": "10"}
        self.assertContains(self.client.post(change_url, data), "Give a reason")
        self.client.post(change_url, data | {"reason": "Wrong sheet"})
        change = MarkChange.objects.get()
        decide = reverse("mark_change_decide", args=[change.pk])
        self.assertEqual(self.client.post(decide, {"action": "approve"}).status_code, 403)
        self.client.force_login(self.central)
        self.assertContains(self.client.get(reverse("mark_changes")), "Work: 15 → 29")
        self.client.post(decide, {"action": "approve"})
        result.refresh_from_db()
        self.assertEqual(result.total, Decimal(39))

    def test_excel_keeps_names_as_text(self):
        Student.objects.filter(pk=self.students[0].pk).update(name='=HYPERLINK("http://x")')
        self.lock()
        self.client.force_login(self.central)
        content = self.client.get(reverse("viva_excel", args=[self.viva.pk])).content
        sheet = load_workbook(io.BytesIO(content)).active
        self.assertEqual([c.value for c in sheet[8]], ["Roll No", "Name", "Work (30)", "Talk (20)", "Total (50)", "Status"])
        row = sheet[9]
        self.assertEqual((row[1].data_type, row[2].value, row[4].value, row[5].value), ("s", 15, 25, "Marked"))

    def test_overdue_is_shown(self):
        self.client.force_login(self.central)
        self.assertNotContains(self.client.get("/"), "Viva marks overdue")
        self.at(self.start + timedelta(days=1))
        self.assertContains(self.client.get("/"), "Viva marks overdue")
        self.fill()
        self.submit()
        self.assertTrue(self.viva.submitted_late)

    def test_rubric_and_viva_forms(self):
        self.client.force_login(self.central)
        url = reverse("rubric_new")
        self.assertContains(self.client.get(url), "Presentation = 10")
        self.assertContains(self.client.post(url, {"name": "New", "criteria": "Presentation 10"}), "should look like")
        self.client.post(url, {"name": "New", "criteria": "Code = 25\n\nTalk = 5"})
        rubric = Rubric.objects.get(name="New")
        self.assertEqual(rubric.total, 30)
        self.client.post(reverse("rubric_edit", args=[self.rubric.pk]), {"name": "R", "criteria": "A = 1"})
        self.assertEqual(self.rubric.total, 50)  # already in use
        data = {"batch": self.batch.pk, "title": "Mid", "date": "2028-01-01", "trainer": self.trainer.pk,
                "rubric": rubric.pk}
        self.assertContains(self.client.post(reverse("viva_new"), data), "outside the project")
        self.client.post(reverse("viva_new"), data | {"date": "2027-03-20"})
        viva = Viva.objects.get(title="Mid")
        self.assertEqual(viva.results.count(), 20)
        self.client.post(reverse("viva_delete", args=[viva.pk]))
        self.assertFalse(Viva.objects.filter(title="Mid").exists())
        self.save(0)
        self.client.post(reverse("viva_delete", args=[self.viva.pk]))
        self.assertTrue(Viva.objects.filter(pk=self.viva.pk).exists())
        for name in ("vivas", "rubrics", "mark_changes"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_trainers_cannot_open_central_pages(self):
        self.client.force_login(self.trainer)
        for name in ("viva_detail", "viva_edit", "viva_print", "viva_excel"):
            self.assertEqual(self.client.get(reverse(name, args=[self.viva.pk])).status_code, 403, name)
