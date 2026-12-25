from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", auth_views.LoginView.as_view(redirect_authenticated_user=True), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path(
        "set-password/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="registration/set_password.html", success_url="/login/"
        ),
        name="set_password",
    ),
    path("projects/", views.projects, name="projects"),
    path("projects/<int:pk>/", views.project_detail, name="project_detail"),
    path("students/<int:pk>/", views.student_edit, name="student_edit"),
    path("timetable/", views.timetable, name="timetable"),
    path("timetable/<int:pk>/", views.session_edit, name="session_edit"),
    path("trainers/", views.trainers, name="trainers"),
    path("staff/", views.staff, name="staff"),
    path("people/<int:pk>/login-link/", views.login_link, name="login_link"),
    path("people/<int:pk>/active/", views.toggle_active, name="toggle_active"),
    path("import/", views.imports, name="imports"),
    path("import/<int:pk>/", views.import_preview, name="import_preview"),
    path("import/file/<str:kind>/<str:variant>/", views.import_file, name="import_file"),
    path("activity/", views.activity, name="activity"),
    path("classes/<int:pk>/", views.session_detail, name="session_detail"),
    path("classes/<int:pk>/attendance/", views.attendance_edit, name="attendance_edit"),
    path("alerts/<int:pk>/close/", views.alert_close, name="alert_close"),
    path("colleges/", views.colleges, name="colleges"),
    path("colleges/<int:pk>/", views.college_edit, name="college_edit"),
    path("batches/<int:pk>/rep-link/", views.rep_link, name="rep_link"),
    path("breaches/", views.breaches, name="breaches"),
    path("breaches/<int:pk>/", views.breach_detail, name="breach_detail"),
    path("codes/<str:token>/", views.rep_page, name="rep_page"),
    path("my/classes/<int:pk>/", views.my_class, name="my_class"),
    path("my/breaches/", views.my_breaches, name="my_breaches"),
    path("my/breaches/<int:pk>/dispute/", views.my_dispute, name="my_dispute"),
    path("my/batches/<int:pk>/", views.my_batch, name="my_batch"),
]
