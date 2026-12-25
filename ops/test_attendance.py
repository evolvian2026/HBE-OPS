from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import attendance, importer
from .models import Alert, Batch, Breach, CheckAttempt, ClassSession, College, ImportRun, Project, User

CAMPUS = (30.5, 76.6)
HERE = (30.5, 76.6, 10.0)
AWAY = (30.6, 76.6, 10.0)  # about 11 km north


def minutes(n):
    return timedelta(minutes=n)


class Base(TestCase):
    def setUp(self):
        # A fixed, mid-month Tuesday, so day and month edges never matter by accident.
        self.start = timezone.make_aware(datetime(2027, 3, 16, 9, 0))
        clock = mock.patch("django.utils.timezone.now", side_effect=lambda: self.now)
        self.now = self.start - timedelta(days=5)
        clock.start()
        self.addCleanup(clock.stop)
        self.college = College.objects.create(
            name="C", latitude=CAMPUS[0], longitude=CAMPUS[1], radius_m=1000
        )
        self.project = Project.objects.create(
            college=self.college, code="P1", name="P", start_date="2027-01-01", end_date="2027-12-31"
        )
        self.batch = Batch.objects.create(project=self.project, name="A", rep_name="R", rep_phone="+919876543210")
        self.trainer = self.user("t1", "trainer", trainer_code="T1")
        self.other = self.user("t2", "trainer", trainer_code="T2")
        self.central = self.user("central", "central")
        self.session = self.make_class()

    def user(self, name, role, **extra):
        return User.objects.create(email=f"{name}@example.com", full_name=name, role=role, **extra)

    def make_class(self, start=None, trainer=None, hours=2):
        start = start or self.start
        return ClassSession.objects.create(
            batch=self.batch, trainer=trainer or self.trainer, subject="S", venue="V",
            starts_at=start, ends_at=start + timedelta(hours=hours), assigned_at=self.now,
        )

    def at(self, moment):
        self.now = moment

    def start_class(self, session=None, late=0):
        session = session or self.session
        self.at(session.starts_at + minutes(late))
        attendance.check(session.pk, session.trainer, "start", HERE, session.start_code)

    def finish_class(self, session=None, early=0):
        session = session or self.session
        self.at(session.ends_at - minutes(early))
        attendance.check(session.pk, session.trainer, "finish", HERE, session.end_code)

    def refused(self, *args):
        with self.assertRaises(attendance.Refused) as caught:
            attendance.check(*args)
        return str(caught.exception)


class CheckInTests(Base):
    def test_on_time_class_has_no_breach(self):
        self.start_class(late=5)
        self.finish_class(early=5)
        attendance.run_checks()
        self.assertFalse(Breach.objects.exists())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state[0], "Finished")

    def test_location_and_code_are_both_needed(self):
        self.at(self.start)
        pk, code = self.session.pk, self.session.start_code
        wrong = "000000" if code != "000000" else "111111"
        self.assertIn("km from", self.refused(pk, self.trainer, "start", AWAY, code))
        self.assertIn("location", self.refused(pk, self.trainer, "start", None, code))
        self.assertIn("wrong", self.refused(pk, self.trainer, "start", HERE, wrong))
        self.assertIn("wrong", self.refused(pk, self.trainer, "start", HERE, self.session.end_code + "x"))
        self.session.refresh_from_db()
        self.assertIsNone(self.session.started_at)
        self.assertEqual(CheckAttempt.objects.count(), 4)

    def test_claimed_gps_error_cannot_stretch_the_distance(self):
        self.at(self.start)
        self.refused(self.session.pk, self.trainer, "start", (30.6, 76.6, 1e9), self.session.start_code)

    def test_code_only_when_college_has_no_location(self):
        College.objects.update(latitude=None, longitude=None)
        self.at(self.start)
        attendance.check(self.session.pk, self.trainer, "start", None, self.session.start_code)

    def test_guessing_codes_is_stopped(self):
        self.at(self.start)
        for _ in range(attendance.MAX_WRONG_CODES):
            self.refused(self.session.pk, self.trainer, "start", HERE, "bad")
        message = self.refused(self.session.pk, self.trainer, "start", HERE, self.session.start_code)
        self.assertIn("Too many", message)

    def test_when_each_action_is_open(self):
        cases = [
            (timedelta(days=-2), set()),
            (timedelta(days=-1), {"confirm", "decline"}),
            (minutes(-120), {"confirm", "decline", "arrive"}),
            (minutes(-30), {"confirm", "decline", "arrive", "start"}),
            (minutes(0), {"start"}),
            (minutes(120), set()),
        ]
        for offset, expected in cases:
            with self.subTest(offset):
                self.at(self.start + offset)
                self.assertEqual(attendance.open_actions(self.session), expected)

    def test_other_trainers_class_is_out_of_reach(self):
        self.at(self.start)
        with self.assertRaises(ClassSession.DoesNotExist):
            attendance.check(self.session.pk, self.other, "start", HERE, self.session.start_code)


class AlertTests(Base):
    def open_kinds(self):
        attendance.run_checks()
        return set(Alert.objects.filter(closed_at=None).values_list("kind", flat=True))

    def test_alert_sequence(self):
        deadline = attendance.confirm_deadline(self.session)
        self.assertEqual(timezone.localtime(deadline).strftime("%d %H:%M"), "15 18:00")
        self.at(deadline - minutes(1))
        self.assertEqual(self.open_kinds(), set())
        self.at(deadline)
        self.assertEqual(self.open_kinds(), {"not_confirmed"})
        attendance.confirm(self.session.pk, self.trainer)
        self.assertEqual(self.open_kinds(), set())
        self.at(self.start - minutes(16))
        self.assertEqual(self.open_kinds(), set())
        self.at(self.start - minutes(15))
        self.assertEqual(self.open_kinds(), {"not_arrived"})
        attendance.check(self.session.pk, self.trainer, "arrive", HERE)
        self.assertEqual(self.open_kinds(), set())
        self.at(self.start)
        self.assertEqual(self.open_kinds(), {"not_started"})
        self.assertTrue(Alert.objects.get(kind="not_started").escalated)
        self.start_class(late=2)
        self.assertEqual(self.open_kinds(), set())
        self.at(self.session.ends_at + minutes(6))
        self.assertEqual(self.open_kinds(), {"not_finished"})
        attendance.check(self.session.pk, self.trainer, "finish", HERE, self.session.end_code)
        self.assertEqual(self.open_kinds(), set())

    def test_running_twice_adds_nothing(self):
        self.at(self.start)
        self.assertEqual(attendance.run_checks()[0], 1)
        self.assertEqual(attendance.run_checks(), (0, 0))

    def test_decline_raises_alert_at_once(self):
        self.at(self.start - timedelta(days=1))
        attendance.decline(self.session.pk, self.trainer, "Ill")
        self.assertEqual(self.open_kinds(), {"declined"})
        attendance.confirm(self.session.pk, self.trainer)
        self.assertEqual(self.open_kinds(), set())
        attendance.decline(self.session.pk, self.trainer, "Ill again")
        self.assertEqual(self.open_kinds(), {"declined"})


class BreachTests(Base):
    def only(self):
        return Breach.objects.get()

    def test_late_and_early_minutes(self):
        self.start_class(late=6)
        self.assertEqual(self.only().late_minutes, 6)
        self.finish_class(early=20)
        breach = self.only()
        self.assertEqual((breach.late_minutes, breach.early_minutes), (6, 20))

    def test_no_show_only_after_the_class(self):
        self.at(self.session.ends_at - minutes(1))
        attendance.run_checks()
        self.assertFalse(Breach.objects.exists())
        self.at(self.session.ends_at)
        attendance.run_checks()
        self.assertTrue(self.only().no_show)

    def test_no_checkout(self):
        self.start_class()
        self.at(self.session.ends_at + minutes(31))
        attendance.run_checks()
        self.assertTrue(self.only().no_checkout)

    def test_declining_in_time_is_not_a_breach_but_late_is(self):
        self.at(attendance.confirm_deadline(self.session))
        attendance.decline(self.session.pk, self.trainer, "Ill")
        second = self.make_class(self.start + timedelta(days=1))
        self.at(second.starts_at - minutes(30))
        attendance.decline(second.pk, self.trainer, "Ill")
        self.at(second.ends_at)
        attendance.run_checks()
        self.assertEqual(self.only().session, second)

    def test_short_notice_and_imported_past_classes(self):
        self.at(self.start - minutes(30))
        ClassSession.objects.update(assigned_at=self.now)
        self.start_class(late=30)
        self.finish_class()
        self.make_class(self.start - timedelta(days=2))
        attendance.run_checks()
        self.assertFalse(Breach.objects.exists())

    def days(self):
        return [str(b.deduction_days) for b in Breach.objects.order_by("class_starts_at")]

    def test_deduction_ladder(self):
        classes = [self.session] + [self.make_class(self.start + timedelta(days=n)) for n in range(1, 4)]
        for session, late in zip(classes, (40, 6, 15, 16)):
            self.start_class(session, late)
            self.finish_class(session)
        self.assertEqual(self.days(), ["0.0", "0.5", "0.5", "1.0"])

    def test_month_restarts_with_a_warning(self):
        for start in (self.start, self.start + timedelta(days=30)):
            session = self.session if start == self.start else self.make_class(start)
            self.start_class(session, 10)
            self.finish_class(session)
        self.assertEqual(self.days(), ["0.0", "0.0"])

    def test_never_more_than_a_day_per_date(self):
        next_day = self.start + timedelta(days=1)
        classes = [self.session, self.make_class(next_day), self.make_class(next_day + timedelta(hours=3))]
        self.at(classes[-1].ends_at)
        attendance.run_checks()
        self.assertEqual(self.days(), ["0.0", "1.0", "0.0"])

    def two_breaches(self):
        second = self.make_class(self.start + timedelta(days=1))
        for session in (self.session, second):
            self.start_class(session, 10)
            self.finish_class(session)
        return Breach.objects.order_by("class_starts_at")

    def test_cancelling_the_first_makes_the_second_a_warning(self):
        first, second = self.two_breaches()
        attendance.decide(first.pk, self.central, False, "college", "")
        second.refresh_from_db()
        self.assertEqual(second.deduction_days, Decimal(0))

    def test_upholding_waits_for_dispute_window_and_order(self):
        first, second = self.two_breaches()
        with self.assertRaisesMessage(attendance.Refused, "can dispute"):
            attendance.decide(first.pk, self.central, True)
        self.now += timedelta(hours=48)
        with self.assertRaisesMessage(attendance.Refused, "earlier breach"):
            attendance.decide(second.pk, self.central, True)
        attendance.decide(first.pk, self.central, True)
        attendance.decide(second.pk, self.central, True)
        second.refresh_from_db()
        self.assertEqual((second.status, second.deduction_days), ("upheld", Decimal("0.5")))
        with self.assertRaisesMessage(attendance.Refused, "already"):
            attendance.decide(second.pk, self.central, False, "college")

    def test_dispute_window(self):
        first, second = self.two_breaches()
        attendance.dispute(second.pk, self.trainer, "Gate was locked")
        second.refresh_from_db()
        self.assertEqual(second.status, "disputed")
        self.now += timedelta(hours=49)
        with self.assertRaises(attendance.Refused):
            attendance.dispute(first.pk, self.trainer, "Too late")

    def test_substitute_does_not_erase_a_no_show(self):
        self.client.force_login(self.central)
        self.at(self.start + minutes(10))
        attendance.run_checks()
        self.edit(trainer=self.other.pk)
        breach = self.only()
        self.assertEqual((breach.trainer, breach.no_show), (self.trainer, True))
        self.assertFalse(Alert.objects.filter(closed_at=None, trainer=self.trainer).exists())
        self.session.refresh_from_db()
        self.start_class(late=25)
        self.finish_class()
        self.assertEqual(Breach.objects.count(), 1)

    def test_reassigning_in_advance_clears_answers_only(self):
        self.client.force_login(self.central)
        self.at(self.start - timedelta(hours=20))
        attendance.confirm(self.session.pk, self.trainer)
        self.edit(trainer=self.other.pk)
        self.session.refresh_from_db()
        self.assertIsNone(self.session.confirmed_at)
        self.assertFalse(Breach.objects.exists())

    def test_cancelled_class_cancels_its_breach(self):
        self.client.force_login(self.central)
        self.at(self.session.ends_at)
        attendance.run_checks()
        self.edit(status="cancelled", note="College holiday")
        self.assertEqual(self.only().status, "cancelled")

    def edit(self, **changes):
        def text(moment):
            return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")

        data = {
            "subject": "S", "venue": "V", "trainer": self.session.trainer_id, "status": "scheduled", "note": "",
            "starts_at": text(self.session.starts_at), "ends_at": text(self.session.ends_at),
        } | changes
        response = self.client.post(reverse("session_edit", args=[self.session.pk]), data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors)

    def test_manual_attendance_corrects_the_breach(self):
        self.client.force_login(self.central)
        self.at(self.session.ends_at + timedelta(hours=1))
        attendance.run_checks()
        self.assertTrue(self.only().no_show)
        url = reverse("attendance_edit", args=[self.session.pk])
        data = {"started_at": "2027-03-16T09:02", "ended_at": "2027-03-16T11:00", "reason": "Rep confirmed"}
        self.assertContains(self.client.post(url, data | {"ended_at": "2027-03-16T13:00"}), "in the future")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.only().status, "cancelled")
        self.client.post(url, data | {"started_at": "2027-03-16T09:20"})
        breach = self.only()
        self.assertEqual((breach.status, breach.late_minutes, breach.no_show), ("open", 20, False))
        self.now += timedelta(hours=48)
        attendance.decide(breach.pk, self.central, True)
        self.client.post(url, data)
        self.assertEqual(self.only().status, "upheld")

    def test_import_changes_trainer_only_before_the_class(self):
        def load():
            row = ("P1", "A", self.start.date(), time(9), time(11), "S", "T2", "V")
            data = importer.build_workbook(ImportRun.Kind.TIMETABLE, [row])
            return importer.apply("timetable", importer.read_file("timetable", "t.xlsx", data))

        self.at(self.start + minutes(1))
        self.assertIn("already started", load().errors[0]["message"])
        self.at(self.start - timedelta(hours=20))
        attendance.confirm(self.session.pk, self.trainer)
        self.assertTrue(load().ok)
        self.session.refresh_from_db()
        self.assertEqual((self.session.trainer, self.session.confirmed_at), (self.other, None))


class PageTests(Base):
    def test_rep_page_shows_each_code_only_when_needed(self):
        url = reverse("rep_page", args=[self.batch.rep_token])
        start, end = self.session.start_code, self.session.end_code = "123456", "654321"
        self.session.save()

        def shown():
            text = self.client.get(url).content.decode()
            return start in text, end in text

        self.at(self.start - minutes(31))
        self.assertEqual(shown(), (False, False))
        self.at(self.start - minutes(30))
        self.assertEqual(shown(), (True, False))
        self.start_class()
        self.assertEqual(shown(), (False, True))
        self.finish_class()
        self.assertEqual(shown(), (False, False))
        self.assertEqual(self.client.get(reverse("rep_page", args=["x"])).status_code, 404)

    def test_new_rep_link_or_phone_stops_the_old_link(self):
        old = reverse("rep_page", args=[self.batch.rep_token])
        self.client.force_login(self.central)
        self.client.post(reverse("rep_link", args=[self.batch.pk]))
        self.assertEqual(self.client.get(old).status_code, 404)
        self.batch.refresh_from_db()
        old = self.batch.rep_token
        row = ("P1", "P", "C", "A", "New Rep", "9876500000", datetime(2027, 1, 1), datetime(2027, 12, 31))
        data = importer.build_workbook("projects", [row])
        self.assertTrue(importer.apply("projects", importer.read_file("projects", "p.xlsx", data)).ok)
        self.batch.refresh_from_db()
        self.assertNotEqual(self.batch.rep_token, old)

    def test_trainer_flow_and_codes_never_shown_to_trainer(self):
        ClassSession.objects.update(start_code="123456", end_code="654321")
        self.client.force_login(self.trainer)
        url = reverse("my_class", args=[self.session.pk])
        here = {"latitude": "30.5", "longitude": "76.6", "accuracy": "12.5"}
        self.at(self.start - timedelta(hours=20))
        self.client.post(url, {"action": "confirm"})
        self.at(self.start - minutes(20))
        self.client.post(url, {"action": "arrive", **here})
        self.assertNotContains(self.client.get(url), "123456")
        self.at(self.start)
        response = self.client.post(url, {"action": "start", "code": "123456", "latitude": "nan"}, follow=True)
        self.assertContains(response, "did not share its location")
        response = self.client.post(url, {"action": "start", "code": "123456", **here}, follow=True)
        self.assertNotContains(response, "654321")
        self.at(self.start + minutes(60))
        self.assertContains(self.client.get(url), "is a breach")
        self.client.post(url, {"action": "finish", "code": "654321", **here})
        self.assertEqual(Breach.objects.get().early_minutes, 60)
        response = self.client.get(reverse("my_breaches"))
        self.assertContains(response, "Finished 60 min early")
        self.client.post(reverse("my_dispute", args=[Breach.objects.get().pk]), {"reason": "College closed"})
        self.assertEqual(Breach.objects.get().status, "disputed")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("my_dispute", args=[Breach.objects.get().pk])).status_code, 404)

    def test_central_pages(self):
        self.at(self.start + minutes(1))
        self.client.force_login(self.central)
        self.assertContains(self.client.get("/"), "Class has not started")
        alert = Alert.objects.get()
        self.client.post(reverse("alert_close", args=[alert.pk]), {"reason": "Called, on the way"})
        alert.refresh_from_db()
        self.assertEqual(alert.closed_by, self.central)
        self.start_class(late=10)
        breach = Breach.objects.get()
        detail = reverse("breach_detail", args=[breach.pk])
        for url in (reverse("session_detail", args=[self.session.pk]), reverse("breaches"), detail,
                    reverse("colleges"), reverse("rep_link", args=[self.batch.pk])):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.post(detail, {"decision": "cancel"}), "Choose a reason")
        self.client.post(detail, {"decision": "cancel", "cause": "college"})
        breach.refresh_from_db()
        self.assertEqual(breach.status, "cancelled")
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(reverse("session_detail", args=[self.session.pk])).status_code, 403)

    def test_campus_location_form(self):
        self.client.force_login(self.central)
        url = reverse("college_edit", args=[self.college.pk])
        self.assertContains(self.client.post(url, {"coordinates": "maps link", "radius_m": 500}), "Enter two numbers")
        self.client.post(url, {"coordinates": "(31.25, 75.70)", "radius_m": 500})
        self.college.refresh_from_db()
        self.assertEqual((self.college.latitude, self.college.longitude, self.college.radius_m), (31.25, 75.7, 500))
        self.client.post(url, {"coordinates": "", "radius_m": 500})
        self.college.refresh_from_db()
        self.assertFalse(self.college.has_location)
