import hashlib
import hmac
import json
import re
import threading
from datetime import time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import attendance, content, notices, whatsapp
from .models import AuditLog, Blueprint, Breach, ClassSession, Message, Paper, Rubric, User, Viva
from .test_attendance import Base, minutes

SECRET = "app-secret"


class FakeMeta(BaseHTTPRequestHandler):
    """Answers like the WhatsApp Cloud API. `replies` holds (status, body), oldest first."""

    replies, seen = [], []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.seen.append((self.path, self.headers["Authorization"], json.loads(body)))
        status, reply = self.replies.pop(0) if self.replies else (200, {"messages": [{"id": f"wamid.{len(self.seen)}"}]})
        self.send_response(status)
        if status == 302:
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
        self.end_headers()
        self.wfile.write(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

    def log_message(self, *args):
        pass


class MessageBase(Base):
    def setUp(self):
        super().setUp()
        self.admin = self.user("admin", "admin")
        for n, person in enumerate((self.trainer, self.other, self.central, self.admin)):
            person.phone = person.whatsapp_number = f"+91000000000{n}"
            person.save()

    def sent(self, person=None):
        items = Message.objects.order_by("id")
        return [m.template for m in (items.filter(user=person) if person else items)]

    def text(self, message):
        return whatsapp.render(message.template, message.params)

    def run_minute(self):
        call_command("check_classes", stdout=open("/dev/null", "w"))


class WhoIsToldTests(MessageBase):
    def test_day_before(self):
        self.make_class(self.start + timedelta(hours=5))
        self.make_class(self.start + timedelta(hours=9), self.other)
        before = self.start - timedelta(days=1)  # 9:00 on the day before
        self.at(before)
        self.run_minute()
        self.assertEqual(self.sent(), [])
        self.at(before + timedelta(hours=1))
        self.run_minute()
        self.run_minute()
        self.assertEqual(self.sent(), ["class_reminder"] * 2)
        text = self.text(Message.objects.get(user=self.trainer))
        self.assertIn("2 class(es) on Tuesday, 16 March: 9:00 AM at C; 2:00 PM at C", text)
        attendance.confirm(self.session.pk, self.trainer)
        self.at(before + timedelta(hours=9, minutes=1))
        self.run_minute()
        self.run_minute()
        self.assertEqual(self.sent(self.central), ["unconfirmed_classes"])
        self.assertIn("2 class(es) on 16 March are not confirmed. Trainers: t1, t2.",
                      self.text(Message.objects.get(user=self.central)))
        self.assertEqual(self.sent(self.admin), [])

    def test_class_not_started_waits_five_minutes(self):
        self.at(self.start + minutes(1))
        self.run_minute()
        waiting = Message.objects.filter(status="queued")
        self.assertEqual(sorted(m.template for m in waiting), ["class_not_started", "class_problem", "class_problem"])
        self.assertEqual({m.user for m in waiting}, {self.trainer, self.central, self.admin})
        self.start_class(late=3)
        self.at(self.start + minutes(6))
        self.run_minute()
        self.assertEqual({m.problem for m in Message.objects.all()}, {"The problem was solved first"})

    def test_not_arrived_and_cannot_come_go_to_the_central_team(self):
        self.at(self.start - minutes(14))
        self.run_minute()
        self.assertEqual((self.sent(self.central), self.sent(self.admin)), (["class_problem"], []))
        self.assertIn("Trainer has not arrived", self.text(Message.objects.get()))
        late = self.make_class(self.start + timedelta(hours=6), self.other)
        attendance.decline(late.pk, self.other, "Ill")
        self.at(self.now + minutes(1))
        attendance.confirm(late.pk, self.other)
        self.at(self.now + minutes(1))
        attendance.decline(late.pk, self.other, "Ill again")
        self.assertEqual(self.sent(self.central), ["class_problem"] * 3)

    def test_checkout_reminder_and_breach(self):
        self.start_class()
        self.at(self.session.ends_at + minutes(6))
        self.run_minute()
        self.assertEqual(self.sent(self.trainer), ["checkout_reminder"])
        self.assertIn("before 11:30 AM", self.text(Message.objects.get()))
        self.at(self.session.ends_at + minutes(31))
        self.run_minute()
        text = self.text(Message.objects.get(template="breach_recorded"))
        self.assertIn("Did not check out. Result: Warning.", text)
        self.assertIn("before 18 March, 11:31 AM", text)
        attendance.decide(Breach.objects.get().pk, self.central, False, "college", "")
        self.assertIn("has been cancelled. Result: None.", self.text(Message.objects.get(template="breach_decided")))

    def test_replaced_trainer_hears_about_the_breach(self):
        self.at(self.start + minutes(20))
        old = ClassSession.objects.get(pk=self.session.pk)
        self.session.trainer = self.other
        self.session.save()
        attendance.after_edit(self.session, old)
        self.assertEqual((self.sent(self.trainer), self.sent(self.other)), (["breach_recorded"], []))

    def test_deduction_is_worded_clearly(self):
        breach = Breach(deduction_days=1)
        self.assertEqual(notices._result(breach), "One day's pay deducted (pilot, not applied to pay)")
        with override_settings(DEDUCTIONS_ACTIVE=True):
            self.assertEqual(notices._result(breach), "One day's pay deducted")

    def test_messages_that_can_wait_do_not_come_at_night(self):
        for hour, expected in ((3, (16, 8)), (12, (16, 12)), (20, (17, 8)), (23, (17, 8))):
            moment = notices.at(self.start.date(), time(hour))
            local = timezone.localtime(notices.in_daytime(moment))
            self.assertEqual((local.day, local.hour), expected)

    def test_work_due_and_returned(self):
        day = self.start.date()
        blueprint = Blueprint.objects.create(name="B", subject="S")
        for title, days in (("soon", 8), ("later", 9)):
            Paper.objects.create(kind="exam", title=title, project=self.project, blueprint=blueprint,
                                 needed_on=day + timedelta(days=days), author=self.other)
        Viva.objects.create(batch=self.batch, title="V", date=day, trainer=self.other, rubric=Rubric.objects.create(name="R"))
        self.at(notices.at(day, time(10, 1)))
        self.run_minute()
        self.assertIn("due tomorrow: exam paper soon", self.text(Message.objects.get(user=self.other)))
        self.at(notices.at(day, time(17, 1)))
        self.run_minute()
        self.assertIn("due today: viva marks for V", self.text(Message.objects.filter(user=self.other).first()))
        paper = Paper.objects.get(title="soon")
        Paper.objects.filter(pk=paper.pk).update(status="approved")
        content.reopen(paper.pk, "Question 1 is wrong")
        self.assertEqual(self.sent(self.other).count("work_returned"), 1)

    def test_no_codes_in_messages(self):
        self.at(self.start + minutes(6))
        self.run_minute()
        everything = " ".join(self.text(m) for m in Message.objects.all())
        self.assertNotIn(self.session.start_code, everything)
        self.assertNotIn(self.session.end_code, everything)


class ConsentTests(MessageBase):
    def queue(self, person=None, key="k", **extra):
        whatsapp.queue(person or self.trainer, "work_due", ["a", "b", "c"], key, self.now + timedelta(hours=1), **extra)
        return Message.objects.get(key=key)

    def test_only_people_who_agreed_get_messages(self):
        for n, (change, reason) in enumerate((
            ({"whatsapp_number": ""}, "not agreed"), ({"phone": "+910000000009"}, "not agreed"),
            ({"phone": ""}, "No phone"), ({"is_active": False}, "switched off"),
        )):
            User.objects.filter(pk=self.trainer.pk).update(
                **{"phone": "+910000000000", "whatsapp_number": "+910000000000", "is_active": True, **change})
            message = self.queue(User.objects.get(pk=self.trainer.pk), str(n))
            self.assertEqual(message.status, "skipped")
            self.assertIn(reason, message.problem)

    def test_stopping_also_stops_messages_already_queued(self):
        message = self.queue()
        self.client.force_login(self.trainer)
        self.client.post(reverse("my_whatsapp"), {"agree": "no"})
        whatsapp.send_due()
        message.refresh_from_db()
        self.assertEqual(message.status, "skipped")

    def test_agreeing_covers_only_the_number_shown(self):
        User.objects.update(whatsapp_number="")
        self.client.force_login(self.trainer)
        self.assertContains(self.client.get("/"), "Get class messages on WhatsApp")
        url = reverse("my_whatsapp")
        self.client.post(url, {"agree": "yes", "number": "+919999999999"})
        self.trainer.refresh_from_db()
        self.assertEqual(self.trainer.whatsapp_number, "")
        self.client.post(url, {"agree": "yes", "number": self.trainer.phone})
        self.trainer.refresh_from_db()
        self.assertEqual(self.trainer.whatsapp_number, self.trainer.phone)
        self.assertNotContains(self.client.get("/"), "Get class messages on WhatsApp")

    def test_test_mode_sends_nothing(self):
        message = self.queue()
        self.assertEqual(whatsapp.send_due(), 1)
        message.refresh_from_db()
        self.assertEqual((message.status, message.provider_id), ("test", ""))

    def test_pages(self):
        self.queue()
        for person, codes in ((self.trainer, (403, 403)), (self.central, (200, 403)), (self.admin, (200, 200))):
            self.client.force_login(person)
            self.assertEqual(tuple(
                self.client.get(reverse(n)).status_code for n in ("messages", "message_templates")), codes)
        User.objects.filter(pk=self.other.pk).update(whatsapp_number="")
        self.assertContains(self.client.get(reverse("messages")), "Test mode")
        page = self.client.get(reverse("messages"), {"show": "people"})
        self.assertContains(page, "<td>t2</td>")
        self.assertNotContains(page, "<td>t1</td>")

    def test_texts_follow_metas_rules(self):
        for name, (body, sample) in whatsapp.TEMPLATES.items():
            with self.subTest(name):
                numbers = [int(n) for n in re.findall(r"\{\{(\d+)\}\}", body)]
                self.assertEqual(numbers, list(range(1, len(sample) + 1)))
                self.assertFalse(body.startswith("{{") or body.rstrip(".").endswith("}}"))
                self.assertLess(len(body) + whatsapp.MAX_PARAM * len(sample), 1700)
                self.assertNotRegex(body, r"\n|\t| {2}")


class SendTests(ConsentTests):
    """Runs the consent tests again in live mode, and tests sending against a fake Meta."""

    def setUp(self):
        super().setUp()
        FakeMeta.replies, FakeMeta.seen = [], []
        server = HTTPServer(("127.0.0.1", 0), FakeMeta)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        live = override_settings(
            WHATSAPP_TOKEN="tok", WHATSAPP_PHONE_ID="555", WHATSAPP_APP_SECRET=SECRET,
            WHATSAPP_VERIFY_TOKEN="verify", WHATSAPP_API=f"http://127.0.0.1:{server.server_port}/v1",
        )
        live.enable()
        self.addCleanup(live.disable)

    test_test_mode_sends_nothing = test_pages = None

    def send(self, message, *replies):
        FakeMeta.replies[:] = replies
        whatsapp.send_due()
        message.refresh_from_db()
        return message.status

    def test_request_and_success(self):
        message = self.queue()
        whatsapp.send_due()
        whatsapp.send_due()
        message.refresh_from_db()
        self.assertEqual((message.status, message.provider_id, len(FakeMeta.seen)), ("sent", "wamid.1", 1))
        path, token, body = FakeMeta.seen[0]
        self.assertEqual((path, token), ("/v1/555/messages", "Bearer tok"))
        self.assertEqual((body["to"], body["type"], body["template"]["name"]), ("910000000000", "template", "work_due"))
        self.assertEqual([p["text"] for p in body["template"]["components"][0]["parameters"]], ["a", "b", "c"])

    def test_refusals_fail_and_busy_answers_are_retried(self):
        error = {"error": {"code": 132001, "message": "Template does not exist"}}
        message = self.queue()
        self.assertEqual(self.send(message, (404, error)), "failed")
        self.assertIn("Template does not exist", message.problem)
        for n, reply in enumerate(((429, {}), (503, b"<html>"), (400, {"error": {"code": 130429, "message": "busy"}}))):
            message = self.queue(key=str(n))
            self.assertEqual(self.send(message, reply), "queued")
            self.assertEqual(whatsapp.send_due(), 0)  # not before the wait is over
            self.at(self.now + minutes(1))
            self.assertEqual(self.send(message), "sent")
        self.assertEqual(self.send(self.queue(key="odd"), (200, {"hello": 1})), "failed")

    def test_gives_up_after_five_tries(self):
        message = self.queue()
        for _ in range(whatsapp.MAX_ATTEMPTS):
            self.assertIn(message.status, ("queued",))
            self.send(message, (500, {}))
            self.at(self.now + minutes(8))
        self.assertEqual((message.status, len(FakeMeta.seen)), ("failed", 5))

    def test_expired_token_stops_the_run_and_is_reported(self):
        first, second = self.queue(), self.queue(self.other, "k2")
        self.send(first, (401, {"error": {"code": 190, "message": "Token expired"}}))
        second.refresh_from_db()
        self.assertEqual((first.status, second.attempts, len(FakeMeta.seen)), ("queued", 0, 1))
        self.client.force_login(self.central)
        self.assertContains(self.client.get("/"), "Token expired")

    def test_no_connection_is_retried(self):
        message = self.queue()
        with override_settings(WHATSAPP_API="http://127.0.0.1:9/v1"):
            self.assertEqual(self.send(message), "queued")
        self.assertIn("could not be reached", message.problem)

    def test_token_does_not_follow_a_redirect(self):
        self.send(self.queue(), (302, {}))
        self.assertEqual([path for path, _, _ in FakeMeta.seen], ["/v1/555/messages"])

    def test_late_messages_are_dropped(self):
        message = self.queue()
        self.at(self.now + timedelta(hours=2))
        self.assertEqual((self.send(message), message.problem), ("skipped", "Too late to be useful"))

    def test_interrupted_run_is_picked_up_later(self):
        message = self.queue()
        Message.objects.update(status="sending", claimed_at=self.now)
        self.assertEqual(self.send(message), "sending")
        self.at(self.now + minutes(11))
        self.assertEqual(self.send(message), "sent")

    def test_stopped_minute_check_is_reported(self):
        self.queue()
        self.assertEqual(whatsapp.health(), [])
        self.at(self.now + minutes(6))
        self.assertIn("not going out", whatsapp.health()[0][0])

    def report(self, value, secret=SECRET):
        body = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post(
            reverse("whatsapp_reports"), body, content_type="application/json", headers={"X-Hub-Signature-256": signature}
        ).status_code

    def test_delivery_reports(self):
        message = self.queue()
        self.send(message)
        for status, expected in (("read", "read"), ("delivered", "read"), ("failed", "read")):
            self.assertEqual(self.report({"statuses": [{"id": "wamid.1", "status": status}]}), 200)
            message.refresh_from_db()
            self.assertEqual(message.status, expected)
        other = self.queue(key="2")
        self.send(other)
        self.report({"statuses": [{"id": "wamid.2", "status": "failed", "errors": [{"title": "Undeliverable"}]}]})
        other.refresh_from_db()
        self.assertEqual((other.status, other.problem), ("failed", "Undeliverable"))

    def test_stop_reply(self):
        self.report({"messages": [{"from": "910000000000", "text": {"body": " Stop. "}}, {"from": "910000000001"}]})
        self.trainer.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.trainer.whatsapp_number, bool(self.other.whatsapp_number)), ("", True))
        self.assertTrue(AuditLog.objects.filter(actor=self.trainer, detail="Replied STOP").exists())

    def test_strangers_cannot_send_reports(self):
        stop = {"messages": [{"from": "910000000000", "text": {"body": "stop"}}]}
        self.assertEqual(self.report(stop, "guess"), 403)
        with override_settings(WHATSAPP_APP_SECRET=""):
            self.assertEqual(self.report(stop, ""), 403)
        self.trainer.refresh_from_db()
        self.assertTrue(self.trainer.whatsapp_number)
        self.assertEqual(self.report("nonsense"), 400)
        url = reverse("whatsapp_reports")
        good = {"hub.mode": "subscribe", "hub.verify_token": "verify", "hub.challenge": "42"}
        self.assertEqual(self.client.get(url, good).content, b"42")
        self.assertEqual(self.client.get(url, good | {"hub.verify_token": "x"}).status_code, 403)
        with override_settings(WHATSAPP_VERIFY_TOKEN=""):
            self.assertEqual(self.client.get(url, good | {"hub.verify_token": ""}).status_code, 403)
