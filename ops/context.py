from django.conf import settings


def rules(request):
    return {"deductions_active": settings.DEDUCTIONS_ACTIVE, "support_phone": settings.SUPPORT_PHONE}
