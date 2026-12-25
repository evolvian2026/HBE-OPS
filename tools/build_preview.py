"""Build docs/, a click-through preview of the app for GitHub Pages.

It saves the real pages, filled with made-up data, as fixed files. Nothing in the
preview can log in, save or send anything. Run: DEBUG=1 python tools/build_preview.py
"""
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
work = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{work}/preview.sqlite3"  # never a real database
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.test import Client  # noqa: E402

from ops import content, viva  # noqa: E402
from ops.models import Batch, Paper, Rubric, User, Viva  # noqa: E402

OUT = ROOT / "docs"
HOST = "localhost"
SKIP = re.compile(r"^/(logout|login|import/file|static)/|/excel/$")
ROLES = [
    ("admin", "admin@example.com", "Admin", "Sees everything, including staff and the activity log"),
    ("central", "central@example.com", "Central team", "Alerts, timetable, breaches, viva checking, content release"),
    ("reviewer", "reviewer1@example.com", "Content reviewer", "Reviews exam papers and practice sets"),
    ("trainer", "demo-trainer@example.com", "Trainer", "Check-in, viva marks and content writing. Best seen on a phone"),
]


def add_activity():
    """Take some records further, so that every screen has something to show."""
    trainer = User.objects.get(email="demo-trainer@example.com")
    central = User.objects.get(email="central@example.com")
    batch = Batch.objects.get(name="Demo Batch")
    rubric = Rubric.objects.get()
    parts = list(rubric.criteria.all())
    today = Viva.objects.get().date
    for title in ("Midterm Viva", "First Viva"):
        item = Viva.objects.create(batch=batch, title=title, date=today, trainer=trainer, rubric=rubric)
        viva.sync_students(item)
        for n, result in enumerate(item.results.all()):
            scores = {str(c.pk): str(c.max_marks if n == 4 else c.max_marks - 2 - (n + i) % 4) for i, c in enumerate(parts)}
            viva.save_result(item.pk, trainer, result.pk, 0, n == 7, scores, "")
        viva.submit(item.pk, trainer)
    for result in item.results.all():
        if result.needs_check:
            viva.record_check(item.pk, result.pk, central, True, "")
    viva.lock(item.pk, central, "Sample data")
    content.claim(Paper.objects.get(kind="exam").pk, User.objects.get(email="reviewer1@example.com"))
    practice = Paper.objects.get(kind="practice")
    call_command("check_classes", stdout=open(os.devnull, "w"))
    content.save_question(practice.pk, trainer, 1, "What is 25% of 80?", ["15", "20", "40"], "B", "")
    content.save_question(practice.pk, trainer, 2, "Express 1/5 as a percentage.", ["20%", "5%"], "", "")


def app_path(link, here):
    """The app page a link leads to, or None when it is not a page of the preview."""
    parts = urlsplit(link)
    if parts.scheme or parts.netloc or link.startswith("#"):
        return None
    path = parts.path or here
    return None if SKIP.search(path) or not path.startswith("/") else path


def save(role, path, html, saved):
    folder = OUT / role / path.strip("/")
    folder.mkdir(parents=True, exist_ok=True)
    up = "../" * len(folder.relative_to(OUT).parts)

    def link(match):
        url = match[1]
        if url.startswith("/static/"):
            return f'href="{up}{url[1:]}"'
        target = app_path(url, path)
        if target in saved:
            anchor = f"#{urlsplit(url).fragment}" if urlsplit(url).fragment else ""
            return f'href="{up}{role}/{target.strip("/")}{"/" if target != "/" else ""}index.html{anchor}"'
        if url.startswith(("#", "http", "tel:")):
            return match[0]
        return 'href="#" data-preview-off'

    html = re.sub(r'href="([^"]*)"', link, html)
    html = re.sub(r'src="/static/', f'src="{up}static/', html)
    html = re.sub(r'<meta http-equiv="refresh"[^>]*>', "", html)
    html = re.sub(r'(name="csrfmiddlewaretoken" value=")[^"]*', r"\1", html)
    html = re.sub(rf"http://{HOST}/codes/[^\"/<\s]+/", "https://your-address/codes/private-link/", html)
    html = re.sub(r' action="[^"]*"', "", html)
    # Sample numbers could belong to someone, so show ones that cannot exist.
    html = re.sub(r"(?:\+|%2B|&#x2B;|\\u002B)?91[6-9]\d{6}(\d{3})\b", r"+910000000\1", html)
    html = html.replace("<head>", f'<head>\n<meta name="robots" content="noindex">\n<script src="{up}static/preview.js"></script>', 1)
    bar = (f'<p class="preview-bar">Preview with made-up data. Nothing is saved. '
           f'<a href="{up}index.html">Change role</a></p>')
    html = html.replace("<body>", f'<body>\n<link rel="stylesheet" href="{up}static/preview.css">\n{bar}', 1)
    (folder / "index.html").write_text(html)


def page(client, path):
    """The page's HTML, or None for a redirect or a file. Any error stops the build."""
    response = client.get(path)
    if response.status_code == 302:
        return None
    if response.status_code != 200:
        raise SystemExit(f"{path} gave {response.status_code}")
    return response.content.decode() if "text/html" in response["Content-Type"] else None


def crawl(client):
    pages, queue = {}, ["/"]
    while queue:
        path = queue.pop(0)
        if path in pages:
            continue
        html = page(client, path)
        if html is None:
            continue
        pages[path] = html
        for url in re.findall(r'href="([^"]*)"', html):
            target = app_path(url.replace("&amp;", "&"), path)
            if target and target not in pages:
                queue.append(target)
    return pages


call_command("migrate", verbosity=0)
call_command("seed_demo", verbosity=0, stdout=open(os.devnull, "w"))
add_activity()
shutil.rmtree(OUT, ignore_errors=True)
shutil.copytree(ROOT / "ops/static/ops", OUT / "static/ops")
for name in ("preview.js", "preview.css"):
    shutil.copy(ROOT / "tools" / name, OUT / "static" / name)
(OUT / ".nojekyll").touch()

for role, email, _, _ in ROLES:
    client = Client(HTTP_HOST=HOST)
    client.force_login(User.objects.get(email=email))
    pages = crawl(client)
    for path, html in pages.items():
        save(role, path, html, pages)
    print(f"{role}: {len(pages)} pages")

rep_path = f"/codes/{Batch.objects.get(name='Demo Batch').rep_token}/"
save("class-rep", "/", page(Client(HTTP_HOST=HOST), rep_path), {})
cards = [(r, t, d) for r, _, t, d in ROLES]
cards.append(("class-rep", "Class representative", "The private page that shows class codes. No login"))
items = "".join(
    f'<a class="card role" href="{r}/index.html"><h2>{t}</h2><p>{d}</p></a>' for r, t, d in cards
)
(OUT / "index.html").write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>HBE Ops preview</title>
<link rel="stylesheet" href="static/ops/app.css"><link rel="stylesheet" href="static/preview.css"></head>
<body><header><span class="brand">HBE Ops</span></header><main><h1>Preview: choose a role</h1>
<p>These are the app's screens with made-up people and marks. You can look around and try the marks page,
but nothing is saved, and login, check-in and uploads do not work here.</p>{items}</main></body></html>
""")
shutil.rmtree(work)
