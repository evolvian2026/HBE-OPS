import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse

from . import server
from .models import User


class ServerTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        live = override_settings(STATE_DIR=self.folder)
        live.enable()
        self.addCleanup(live.disable)

    def health(self):
        response = self.client.get(reverse("health"))
        return response.status_code, response.content.decode()

    def test_health_follows_the_check(self):
        self.assertEqual(self.health(), (503, "class check stopped"))
        call_command("check_classes")
        self.assertEqual(self.health(), (200, "ok"))
        old = time.time() - server.CHECK_LIMIT_S - 1
        os.utime(self.folder / server.CHECK, (old, old))
        self.assertEqual(self.health()[0], 503)
        with override_settings(STATE_DIR=None):
            self.assertEqual(self.health(), (200, "ok"))

    def test_health_without_a_database(self):
        with mock.patch("ops.views.User.objects.exists", side_effect=OperationalError):
            self.assertEqual(self.health(), (503, "database not reachable"))

    def test_home_page_warns_about_the_backup(self):
        call_command("check_classes")
        self.client.force_login(User.objects.create(email="c@example.com", full_name="C", role="central"))
        self.assertContains(self.client.get("/"), "No backup in the last day")
        server.stamp(server.BACKUP)
        self.assertNotContains(self.client.get("/"), "No backup in the last day")
