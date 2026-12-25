from getpass import getpass

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from ops.models import User


class Command(BaseCommand):
    help = "Create the first admin login."

    def handle(self, **options):
        email = input("Email: ").strip().lower()
        name = input("Full name: ").strip()
        user = User(email=email, username=email, full_name=name, role=User.Role.ADMIN)
        password = getpass("Password: ")
        if password != getpass("Password again: "):
            raise CommandError("The passwords do not match.")
        user.set_password(password)
        try:
            validate_password(password, user)
            user.full_clean()
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        user.save()
        self.stdout.write("Admin created.")
