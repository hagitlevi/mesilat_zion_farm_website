import re

from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from .models import SiteSettings
from .services.shabbat_zmanim import get_closure_status

# נתיבים שתמיד עוברים, גם כשהאתר "סגור" לשבת/חג:
# - /mzf-admin/ - כדי שאפשר יהיה לכבות את המתג/לטפל אם משהו לא כשורה.
# - pay/webhook/ - קריאות חוזרות (retries) מ-PayPlus חייבות להתקבל תמיד.
# - shabbat-preview/ - כדי שאפשר יהיה לבדוק את מראה עמוד הסגירה בכל שעה.
_ALWAYS_ALLOWED_PREFIXES = ("/mzf-admin/",)
_ALWAYS_ALLOWED_PATHS = {"/pay/webhook/", "/shabbat-preview/"}


class ShabbatClosureMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if self._is_allowed_path(request.path):
            return self.get_response(request)

        if not SiteSettings.load().shabbat_closure_enabled:
            return self.get_response(request)

        blocked, reopen_at = get_closure_status()
        if not blocked:
            return self.get_response(request)

        # 200 ולא 503: פרוקסי האירוח מחליף תגובות 5xx בעמוד "ERROR" משלו ומסתיר את העמוד שלנו.
        # noindex בתבנית מונע אינדוקס של עמוד הסגירה.
        response = render(request, "homePage/shabbat_closed.html", status=200)
        if reopen_at is not None:
            seconds_left = int((reopen_at - timezone.now()).total_seconds())
            response["Retry-After"] = str(max(seconds_left, 0))
        return response

    @staticmethod
    def _is_allowed_path(path):
        if path in _ALWAYS_ALLOWED_PATHS:
            return True
        return any(path.startswith(prefix) for prefix in _ALWAYS_ALLOWED_PREFIXES)


# ─── גישת מנהלת חשבונות: צפייה בקבלות בלבד ───

ACCOUNTANT_GROUP = "מנהלת חשבונות"

# חסום זמנית: יצירת PDF כבדה מדי לשרת (ראו services/receipts.py). להחזרה — לשנות ל-True.
ACCOUNTANT_CAN_DOWNLOAD_PDF = False


def is_read_only_accountant(user):
    """משתמש בקבוצת "מנהלת חשבונות" (ולא superuser) — מורשה רק לצפות בקבלות."""
    return bool(
        user
        and user.is_authenticated
        and not user.is_superuser
        and user.groups.filter(name=ACCOUNTANT_GROUP).exists()
    )


class AccountantReadOnlyMiddleware:
    """
    רשימה לבנה בתוך האדמין למשתמשי "מנהלת חשבונות".
    לא סומכים רק על הרשאות Django, כי חלק מהמסכים המותאמים באדמין (אשף הזמנה,
    סימון כשולם, הנפקת קבלה וכו') בודקים רק is_staff. כל כתובת אדמין שלא ברשימה → 403.
    מותר: דף הבית של האדמין, רשימת הקבלות (כולל פילטרים וחיפוש), צפייה בקבלה,
    שמירת קבלות כ-PDF דרך הדפדפן (פעולת "print_receipts"), דוח הכנסות וייצוא שלו ל-Excel,
    התנתקות ושינוי סיסמה.
    """

    _OPEN_PATHS = {"", "login/", "logout/", "password_change/", "password_change/done/", "jsi18n/"}
    _RECEIPT_READ = re.compile(r"^homePage/receipt/(?:\d+/change/|print/|report/|report/excel/)?$")
    _RECEIPT_DOWNLOAD = re.compile(r"^homePage/receipt/\d+/download/$")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        admin_prefix = reverse("admin:index")
        if request.path.startswith(admin_prefix) and is_read_only_accountant(getattr(request, "user", None)):
            if not self._allowed(request, request.path[len(admin_prefix):]):
                return HttpResponseForbidden("אין הרשאה. החשבון הזה מורשה רק לצפייה בקבלות.")
        return self.get_response(request)

    def _allowed(self, request, rest):
        if rest in self._OPEN_PATHS:
            return True
        if self._RECEIPT_DOWNLOAD.match(rest):
            return ACCOUNTANT_CAN_DOWNLOAD_PDF and request.method in ("GET", "HEAD")
        if not self._RECEIPT_READ.match(rest):
            return False
        if request.method in ("GET", "HEAD"):
            return True
        # POST מותר רק לפעולת השמירה כ-PDF דרך הדפדפן מתוך רשימת הקבלות
        return (
            request.method == "POST"
            and rest == "homePage/receipt/"
            and request.POST.get("action") == "print_receipts"
        )

