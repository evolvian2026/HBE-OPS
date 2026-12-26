"""Whether the server's background jobs are still running. Does nothing without STATE_DIR."""
import time

from django.conf import settings

CHECK, BACKUP = "last-check", "last-backup"
CHECK_LIMIT_S = 5 * 60
BACKUP_LIMIT_S = 36 * 60 * 60


def stamp(name):
    if settings.STATE_DIR:
        (settings.STATE_DIR / name).touch()


def _too_old(name, limit):
    try:
        return time.time() - (settings.STATE_DIR / name).stat().st_mtime > limit
    except OSError:
        return True


def checks_stopped():
    return bool(settings.STATE_DIR) and _too_old(CHECK, CHECK_LIMIT_S)


def problems():
    """[(label, detail)] for the operations home page."""
    found = []
    if checks_stopped():
        found.append(("The class check has stopped", "No new alerts, breaches or messages. Tell whoever runs the server."))
    if settings.STATE_DIR and _too_old(BACKUP, BACKUP_LIMIT_S):
        found.append(("No backup in the last day", "Tell whoever runs the server."))
    return found
