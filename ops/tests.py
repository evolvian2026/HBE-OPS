from datetime import timedelta
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from . import importer, samples
from .models import AuditLog, Batch, ClassSession, College, ImportRun, Project, Student, User

Kind = ImportRun.Kind
PASSWORD = "a-Long-pass-91"


def workbook(headings, *rows):
    book = Workbook()
    book.active.append(headings)
    for row in rows:
        book.active.append(row)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def load(kind, rows):
    data = importer.build_workbook(kind, rows)
    return importer.apply(kind, importer.read_file(kind, "f.xlsx", data))


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        for kind in Kind.values:
            report = load(kind, samples.sample_rows(kind, cls.today))
            assert report.ok, report.errors
        for name in ("admin", "central", "reviewer"):
            user = User(email=f"{name}@example.com", full_name=name, role=name)
            user.set_password(PASSWORD)
            user.save()
            setattr(cls, name, user)
        cls.trainer = User.objects.get(trainer_code="T001")

    def messages_for(self, kind, rows):
        report = load(kind, rows)
        return [e["message"] for e in report.errors]


class ImportTests(Base):
    def test_sample_counts_and_reimport_changes_nothing(self):
        self.assertEqual(Student.objects.count(), 80)
        self.assertEqual(Batch.objects.count(), 4)
        for kind in Kind.values:
            report = load(kind, samples.sample_rows(kind, self.today))
            self.assertEqual((report.new, report.updated, report.errors), (0, 0, []), kind)
        self.assertEqual(Student.objects.count(), 80)

    def test_broken_students_are_all_reported_and_nothing_is_saved(self):
        Student.batches.through.objects.all().delete()
        Student.objects.all().delete()
        report = load(Kind.STUDENTS, samples.broken_student_rows(self.today))
        self.assertEqual([e["row"] for e in report.errors], [4, 6, 8, 10, 12])
        self.assertEqual(Student.objects.count(), 0)

    def test_numeric_roll_and_phone_cells(self):
        report = load(Kind.STUDENTS, [("NU-APT-01", "batch a", 12345.0, "A B", "", 9876543210)])
        self.assertTrue(report.ok, report.errors)
        student = Student.objects.get(roll_no="12345")
        self.assertEqual(student.phone, "+919876543210")

    def test_alternative_headings_and_csv(self):
        data = "Roll Number,Student Name,Project Code,Section\nx 1,A B,nu-apt-01,Batch A\n".encode("utf-8-sig")
        rows = importer.read_file(Kind.STUDENTS, "s.csv", data)
        self.assertTrue(importer.apply(Kind.STUDENTS, rows).ok)
        self.assertTrue(Student.objects.filter(roll_no="X1").exists())

    def test_unreadable_files(self):
        cases = [
            ("a.xlsx", b"not a zip"), ("a.pdf", b"x"), ("a.csv", b""),
            ("a.xlsx", workbook(["Name"], ["A"])),
        ]
        for name, data in cases:
            with self.subTest(name), self.assertRaises(importer.FileProblem):
                importer.read_file(Kind.STUDENTS, name, data)

    def test_empty_optional_cell_keeps_stored_contact(self):
        student = Student.objects.get(roll_no="NU27001")
        report = load(Kind.STUDENTS, [("NU-APT-01", "Batch A", "NU27001", "New Name", "", "")])
        self.assertEqual(report.updated, 1)
        updated = Student.objects.get(pk=student.pk)
        self.assertEqual((updated.name, updated.email), ("New Name", student.email))

    def test_same_student_in_two_batches(self):
        rows = [("NU-APT-01", b, "Z9", "A B", "", "") for b in samples.BATCHES]
        self.assertEqual(load(Kind.STUDENTS, rows).new, 1)
        self.assertEqual(Student.objects.get(roll_no="Z9").batches.count(), 2)
        rows[1] = ("NU-APT-01", "Batch B", "Z8", "A B", "", "")
        rows.append(("NU-APT-01", "Batch A", "Z8", "Someone Else", "", ""))
        self.assertIn("different details", self.messages_for(Kind.STUDENTS, rows)[0])

    def test_same_roll_number_in_two_colleges(self):
        rows = [(code, "Batch A", "SAME1", "A B", "", "") for code in ("NU-APT-01", "SU-TECH-01")]
        self.assertEqual(load(Kind.STUDENTS, rows).new, 2)

    def test_trainer_cannot_take_a_staff_email(self):
        rows = [("T050", "X Y", "admin@example.com", "9876543210", "")]
        self.assertIn("already used", self.messages_for(Kind.TRAINERS, rows)[0])

    def test_trainer_update_keeps_password(self):
        self.trainer.set_password(PASSWORD)
        self.trainer.save()
        load(Kind.TRAINERS, [("T001", "Renamed", "new@example.com", "9876543210", "Python")])
        self.assertTrue(self.client.login(username="NEW@example.com", password=PASSWORD))

    def test_project_rules(self):
        d = self.today
        row = ["P1", "One", "New College", "B1", "Rep", "9876543210", d, d]
        other = ["P1", "Two", "New College", "B2", "Rep", "9876543210", d, d]
        self.assertIn("different name", self.messages_for(Kind.PROJECTS, [row, other])[0])
        self.assertFalse(College.objects.filter(name="New College").exists())
        moved = ["NU-APT-01", "Aptitude Training", "South Sample University", "Batch A", "Rep", "9876543210", d, d]
        self.assertIn("already belongs", self.messages_for(Kind.PROJECTS, [moved])[0])
        report = load(Kind.PROJECTS, [row])
        self.assertTrue(report.ok)
        self.assertIn("New college", report.warnings[0]["message"])

    def test_timetable_clashes(self):
        day = self.today + timedelta(days=60)
        base = ["NU-APT-01", "Batch A", day, "9:00 AM", "11:00 AM", "S", "T001", "R1"]
        same_trainer = ["SU-TECH-01", "Batch A", day, "10:00", "12:00", "S", "T001", "R2"]
        same_batch = ["NU-APT-01", "Batch A", day, "10:30", "12:00", "S", "T002", "R1"]
        next_class = ["NU-APT-01", "Batch A", day, "11:00", "12:00", "S", "T001", "R1"]
        self.assertEqual(len(self.messages_for(Kind.TIMETABLE, [base, same_trainer])), 1)
        self.assertEqual(len(self.messages_for(Kind.TIMETABLE, [base, same_batch])), 1)
        self.assertEqual(self.messages_for(Kind.TIMETABLE, [base, next_class]), [])
        self.assertIn("already in the timetable", self.messages_for(Kind.TIMETABLE, [same_trainer])[0])

    def test_timetable_reassigns_trainer(self):
        day = self.today + timedelta(days=60)
        row = ["NU-APT-01", "Batch A", day, "09:00", "11:00", "S", "T001", "R1"]
        load(Kind.TIMETABLE, [row])
        row[6] = "T002"
        self.assertEqual(load(Kind.TIMETABLE, [row]).updated, 1)
        self.assertEqual(ClassSession.objects.get(starts_at__date=day).trainer.trainer_code, "T002")

    def test_timetable_outside_project_or_backwards(self):
        far = self.today + timedelta(days=400)
        rows = [
            ["NU-APT-01", "Batch A", far, "09:00", "11:00", "S", "T001", "R1"],
            ["NU-APT-01", "Batch A", self.today, "11:00", "09:00", "S", "T001", "R1"],
        ]
        self.assertEqual(len(self.messages_for(Kind.TIMETABLE, rows)), 2)

    def test_phone_and_time_formats(self):
        for text in ("9876543210", "+91 98765 43210", "09876543210", "919876543210"):
            self.assertEqual(importer.clean_phone(text), "+919876543210")
        for text in ("12345", "9.87654E+09", "1234567890", "+9112345"):
            with self.assertRaises(ValueError):
                importer.clean_phone(text)
        for text in ("14:30", "2:30 PM", "2.30pm", "14:30:00"):
            self.assertEqual(importer.clean_time(text).strftime("%H:%M"), "14:30")


class WebTests(Base):
    def upload(self, kind, data, name="f.xlsx"):
        return self.client.post(reverse("imports"), {"kind": kind, "file": SimpleUploadedFile(name, data)})

    def test_import_through_the_pages(self):
        self.client.force_login(self.central)
        data = importer.build_workbook(Kind.STUDENTS, [("NU-APT-01", "Batch A", "W1", "Web One", "", "")])
        response = self.upload(Kind.STUDENTS, data)
        run = ImportRun.objects.get()
        self.assertContains(self.client.get(response.url), "1 new")
        self.assertFalse(Student.objects.filter(roll_no="W1").exists())
        for _ in range(2):  # a second click does nothing
            self.client.post(response.url, {"action": "apply"})
        run.refresh_from_db()
        self.assertEqual((run.status, run.rows), ("applied", []))
        self.assertEqual(AuditLog.objects.filter(action="Import").count(), 1)

    def test_file_with_errors_cannot_be_forced(self):
        self.client.force_login(self.central)
        data = importer.build_workbook(Kind.STUDENTS, samples.broken_student_rows(self.today))
        url = self.upload(Kind.STUDENTS, data).url
        self.assertNotContains(self.client.get(url), 'value="apply"')
        self.client.post(url, {"action": "apply"})
        self.assertEqual(ImportRun.objects.get().status, "preview")

    def test_every_page_by_role(self):
        student, session = Student.objects.first(), ClassSession.objects.first()
        operations = [
            reverse(n) for n in ("projects", "timetable", "trainers", "imports")
        ] + [
            reverse("project_detail", args=[Project.objects.first().pk]),
            reverse("student_edit", args=[student.pk]),
            reverse("session_edit", args=[session.pk]),
            reverse("import_file", args=["students", "sample"]),
        ]
        admin = [reverse("staff"), reverse("activity")]
        allowed = {
            self.admin: operations + admin, self.central: operations, self.reviewer: [], self.trainer: [],
        }
        for user, pages in allowed.items():
            self.client.force_login(user)
            self.assertEqual(self.client.get("/").status_code, 200)
            for url in operations + admin:
                with self.subTest(user=user.role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 200 if url in pages else 403)
        self.client.logout()
        for url in ["/"] + operations + admin:
            self.assertRedirects(self.client.get(url), f"/login/?next={url}", fetch_redirect_response=False)

    def test_trainer_sees_only_own_batches_without_contacts(self):
        self.client.force_login(self.trainer)
        own = Batch.objects.get(project__code="NU-APT-01", name="Batch A")
        other = Batch.objects.get(project__code="SU-TECH-01", name="Batch A")
        response = self.client.get(reverse("my_batch", args=[own.pk]))
        self.assertContains(response, "NU27001")
        self.assertNotContains(response, "nu27001@example.com")
        self.assertEqual(self.client.get(reverse("my_batch", args=[other.pk])).status_code, 404)

    def test_login_link_sets_password_once(self):
        self.client.force_login(self.central)
        response = self.client.post(reverse("login_link", args=[self.trainer.pk]))
        link = response.context["link"]
        self.client.logout()
        form_url = self.client.get(link).url
        self.client.post(form_url, {"new_password1": PASSWORD, "new_password2": PASSWORD})
        self.assertTrue(self.client.login(username=self.trainer.email, password=PASSWORD))
        self.client.logout()
        self.assertContains(self.client.get(link), "no longer works")

    def test_central_team_cannot_manage_staff_accounts(self):
        self.client.force_login(self.central)
        for name in ("login_link", "toggle_active"):
            self.assertEqual(self.client.post(reverse(name, args=[self.admin.pk])).status_code, 403)

    def test_deactivated_trainer_is_logged_out(self):
        self.trainer.set_password(PASSWORD)
        self.trainer.save()
        self.client.login(username=self.trainer.email, password=PASSWORD)
        User.objects.filter(pk=self.trainer.pk).update(is_active=False)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_lock_after_repeated_wrong_passwords(self):
        for _ in range(10):
            self.client.login(username="admin@example.com", password="wrong")
        self.assertFalse(self.client.login(username="admin@example.com", password=PASSWORD))
        User.objects.update(locked_until=timezone.now() - timedelta(seconds=1))
        self.assertTrue(self.client.login(username="admin@example.com", password=PASSWORD))

    def session_data(self, session, **changes):
        data = {
            "subject": session.subject, "venue": session.venue, "trainer": session.trainer_id,
            "starts_at": timezone.localtime(session.starts_at).strftime("%Y-%m-%dT%H:%M"),
            "ends_at": timezone.localtime(session.ends_at).strftime("%Y-%m-%dT%H:%M"),
            "status": "scheduled", "note": "",
        }
        return data | changes

    def test_edit_and_cancel_class(self):
        self.client.force_login(self.central)
        session = ClassSession.objects.filter(trainer=self.trainer).last()
        url = reverse("session_edit", args=[session.pk])
        busy = User.objects.get(trainer_code="T002")
        response = self.client.post(url, self.session_data(session, trainer=busy.pk))
        self.assertContains(response, "trainer already has another class")
        response = self.client.post(url, self.session_data(session, status="cancelled"))
        self.assertContains(response, "Give a reason")
        self.client.post(url, self.session_data(session, status="cancelled", note="Holiday"))
        session.refresh_from_db()
        self.assertEqual(session.status, "cancelled")
        self.assertIn("Holiday", AuditLog.objects.first().detail)

    def test_edit_student(self):
        self.client.force_login(self.central)
        student = Student.objects.get(roll_no="NU27001")
        url = reverse("student_edit", args=[student.pk])
        data = {"roll_no": "NU27002", "name": "Fixed", "batches": [student.batches.first().pk]}
        self.assertContains(self.client.post(url, data), "Another student")
        self.client.post(url, data | {"roll_no": "nu27999"})
        student.refresh_from_db()
        self.assertEqual((student.roll_no, student.name), ("NU27999", "Fixed"))

    def test_add_staff(self):
        self.client.force_login(self.admin)
        data = {"full_name": "New Person", "email": "New@Example.com", "phone": "", "role": "reviewer"}
        self.client.post(reverse("staff"), data)
        self.assertEqual(User.objects.get(username="new@example.com").role, "reviewer")
        self.assertContains(self.client.post(reverse("staff"), data), "already in use")
