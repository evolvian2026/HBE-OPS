from datetime import timedelta
from functools import wraps

from django.contrib.auth.backends import ModelBackend
from django.core.exceptions import PermissionDenied
from django.db.models import F
from django.utils import timezone

from .models import User

MAX_FAILURES = 10
LOCK_FOR = timedelta(minutes=15)


class LockingBackend(ModelBackend):
    """Email login that pauses an account after repeated wrong passwords."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        username = (username or "").strip().lower()
        account = User.objects.filter(username=username)
        existing = account.first()
        if existing and existing.locked_until and existing.locked_until > timezone.now():
            User().set_password(password)  # keep the response time the same
            return None
        user = super().authenticate(request, username=username, password=password, **kwargs)
        if user:
            if user.failed_logins or user.locked_until:
                account.update(failed_logins=0, locked_until=None)
        elif existing:
            account.update(failed_logins=F("failed_logins") + 1)
            account.filter(failed_logins__gte=MAX_FAILURES).update(
                failed_logins=0, locked_until=timezone.now() + LOCK_FOR
            )
        return user


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.user.role not in roles:
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


operations_only = roles_required(User.Role.ADMIN, User.Role.CENTRAL)
admin_only = roles_required(User.Role.ADMIN)
trainer_only = roles_required(User.Role.TRAINER)
