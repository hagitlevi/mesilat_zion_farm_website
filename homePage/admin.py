from django.contrib import admin
import json
import logging
from .models import (
    Activity, Appointment, CustomSchedule, Booking, SiteReview, GoogleReview,
    CancellationRequest, TermsConsent, ScheduleBoard, Weekday,
    BusinessHours, ActivityRule, Instructor, TreatmentSession,
    MonthlySummary, Payment, Receipt, PhoneOnlyDate,
)
from homePage.services.receipts import render_receipt_pdf, create_manual_receipt, send_manual_receipt_email
from homePage.services.ntfy_gateway import (
    format_session_sms, format_booking_sms, send_treatment_email,
    send_booking_email, get_treatment_amount_nis, ltr_text,
    gen_unique_ref_any, notify_time_change, notify_time_change_booking
)
from django.contrib import messages
from django.shortcuts import redirect
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from django.contrib.admin.helpers import ActionForm
from urllib.parse import urlencode
from datetime import datetime, date as ddate, time as dtime, timedelta
from django.template.response import TemplateResponse
from django.urls import path,reverse
from django.contrib.admin.actions import delete_selected
from decimal import Decimal , ROUND_HALF_UP, InvalidOperation
from django.http import JsonResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError
from django import forms
from django.shortcuts import render
from homePage.services.ntfy_gateway import send_sms_via_ntfy, normalize_phone_il, send_booking_deleted_email
from django.conf import settings
import re
from django.utils.safestring import mark_safe
from datetime import date
from django.db.models.functions import Coalesce
from django.db.models import Count, Sum, Value, DecimalField
from django.contrib.admin.widgets import AdminDateWidget, AdminTimeWidget, FilteredSelectMultiple
from django.http import HttpResponse
from django.utils.html import format_html, format_html_join
from .models import MarketingConsent
from .models import SiteSettings
import csv
from django.views.decorators.http import require_POST
from django.utils.crypto import get_random_string
from homePage.services.slot_hold import try_hold_chain, release_hold
from django.db import transaction
from django.utils import timezone
import uuid
from django.db.models import Q
from homePage.views.payment import _create_payplus_payment_link

delete_selected.short_description = "מחיקה"

DETAILS_ONLY_PERM = "homePage.change_details_only"
FULL_CHANGE_PERM  = "homePage.change_treatmentsession"

MINUTES_PER_SLOT = 15

NIGHT_RE    = r"(night|לילה)"
SUNRISE_RE  = r"(sunrise|זריחה|שקיעה|sunset)"
NON_DAY_RE  = r"(night|לילה|sunrise|זריחה|שקיעה|sunset)"


def has_consent_by_phone(phone: str) -> bool:
    sid = normalize_phone_il(phone)
    if not sid:
        return False
    tv = getattr(settings, "TERMS_VERSION", "1.0")
    pv = getattr(settings, "PRIVACY_VERSION", "1.0")
    return (
        TermsConsent.objects.filter(policy="terms",   version=tv, subject_id=sid).exists() and
        TermsConsent.objects.filter(policy="privacy", version=pv, subject_id=sid).exists()
    )

def _base_id_map_for_names():
    out = {}
    for n in distinct_activity_names():
        base_id = (Activity.objects
                   .filter(name=n)
                   .order_by('duration_minutes', 'id')
                   .values_list('id', flat=True)
                   .first())
        if base_id:
            out[n] = base_id
    return out

def _day_range(base: ddate):
    """7 ימים החל מ-base (כולל)."""
    return [base + timedelta(days=i) for i in range(7)]

def _fmt_ils(amount: Decimal) -> str:
        q = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        s = f"{q:,.2f}".replace(",", "")
        if s.endswith(".00"):
            s = s[:-3]
        return f"₪ {s}"

def _timeslots(start_h=7, end_h=22, step_min=15):
    """
    רשימת שעות 'HH:MM' כל 15 דק' בין start_h ל-end_h.
    אם end_h הוא 24, הוא מייצג חצות (כולל את 23:xx).
    """

    # אם שעת הסיום היא 24, השתמש ב-23 לצורך הלולאה
    if end_h == 24:
        end_h_loop = 23
    else:
        end_h_loop = end_h

    # יצירת אובייקטי הזמן
    t = dtime(hour=start_h, minute=0)
    end = dtime(hour=end_h_loop, minute=0)
    out = []

    # הלולאה ליצירת זמנים
    while t < end:
        out.append(t.strftime("%H:%M"))
        dt = datetime.combine(timezone.localdate(), t) + timedelta(minutes=step_min)
        t = dt.time()

    # הוספת שעת הסיום הסופית אם היא 24
    if end_h == 24:
        out.append("23:00")  # הוספת השעה 23
        out.append("23:15")  # והדקות הבאות שלה
        out.append("23:30")
        out.append("23:45")

    return out

def _fetch_appointments(d0: ddate, d1: ddate):
    """כל הסלוטים (תפוסים/הפסקות) בטווח התאריכים, ממופים למילון לפי (date,time)."""
    qs = Appointment.objects.filter(
        date__gte=d0, date__lte=d1,
    ).select_related("booking", "activity").order_by("date", "time")

    by_key = {}   # (date, "HH:MM") -> Appointment
    for a in qs:
        by_key[(a.date, a.time.strftime("%H:%M"))] = a
    return by_key

def calc_hours(duration):
    if duration == 60:
        return "שעה"
    if duration == 90:
        return "שעה חצי"
    if duration == 120:
        return "שעתיים"
    if duration == 150:
        return "שעתיים וחצי"
    if duration == 180:
        return "שלוש שעות"

def _build_grid(days, timeslots, appt_map):
    """
    יוצר גריד לתצוגה:
    - rows: [{'time': '07:00', 'cells': [cell0.cell6]}, ...]
    - cell = {
        type:'free'|'event'|'skip',
        rowspan:int,
        title:str,
        meta:str,
        status:'paid'|'pending'|'break',
        url:str      # ← קישור להזמנה/סלוט
      }
    """
    # הכנה ריקה
    rows = []
    for ts in timeslots:
        rows.append({'time': ts, 'cells': [{'type': 'free'} for _ in range(len(days))]})

    # עזר למציאת אינדקס שורה לפי שעה (כרגע לא בשימוש, נשאיר למקרה הצורך)
    row_index = {ts: idx for idx, ts in enumerate(timeslots)}

    # נרוץ על כל יום וכל שעה, ובכל פעם שנמצא סלוט תפוס/הפסקה נבלע את הרצף למטה
    for c, day in enumerate(days):
        r = 0
        while r < len(timeslots):
            key = (day, timeslots[r])
            appt = appt_map.get(key)

            if not appt:
                # חופשי
                r += 1
                continue

            # קובעים אם זה הפסקה / שולם / ממתין בצורה חסינה
            is_break = bool(getattr(appt, "is_break", False))

            paid = False
            # 1) אם לשורה עצמה יש is_paid=True
            if getattr(appt, "is_paid", None) is True:
                paid = True
            else:
                # 2) בדיקה דרך ה-Booking המקושר
                b = getattr(appt, "booking", None)
                if b:
                    # אם יש שדה is_paid על ההזמנה
                    if getattr(b, "is_paid", None) is True:
                        paid = True
                    else:
                        # או לפי סטטוס טקסטואלי (גם בעברית)
                        status_val = str(getattr(b, "status", "")).strip().lower()
                        if status_val in {"paid", "שולם"}:
                            paid = True

            has_booking = bool(getattr(appt, "booking_id", None))
            if is_break:
                status = "break"
            elif paid:
                status = "paid"
            elif has_booking:
                status = "pending"   # יש הזמנה אך טרם שולם
            else:
                status = "available" # סלוט פנוי ללא הזמנה

            # אם זה לא סלוט ראשון ברצף—נשאיר כ'free' כי התא מעליו יקבל rowspan ויכסה
            # בודקים האם יש סלוט קודם שנראה אותו booking/הפסקה
            if r > 0:
                prev_key = (day, timeslots[r-1])
                prev = appt_map.get(prev_key)
                if prev and (prev.is_break == appt.is_break) and (prev.booking_id == appt.booking_id):
                    # לא מתחילים אירוע חדש; נסומן כ-skip (לא נצייר תא)
                    rows[r]['cells'][c] = {'type': 'skip'}
                    r += 1
                    continue

            # מודדים את האורך מטה (כמה 15-דק רצופים לאותו booking/הפסקה)
            span = 1
            while r + span < len(timeslots):
                nxt_key = (day, timeslots[r + span])
                nxt = appt_map.get(nxt_key)
                if not nxt:
                    break
                if not (nxt.is_break == appt.is_break and nxt.booking_id == appt.booking_id):
                    break
                span += 1

            SLOT_MIN = 15
            duration_min = span * SLOT_MIN

            # כותרת/מידע להצגה
            title = "הפסקה" if is_break else (appt.activity.name if appt.activity else "")
            # --- תיוג לרכיבה זוגית לפי activity_type כדי להבדיל ביומן ---
            if (not is_break) and appt.activity and (appt.activity.name == "רכיבה זוגית"):
                t = (appt.activity.activity_type or "").strip().lower()

                if ("picnic" in t) or ("פיקניק" in t):
                    tag = "פיקניק"
                elif ("night" in t) or ("לילה" in t):
                    tag = "לילה"
                elif ("sunrise" in t) or ("זריחה" in t):
                    tag = "זריחה"
                else:
                    tag = "יום"

                title = f"רכיבה זוגית — {tag}"
            meta = ""
            if not is_break and appt.booking_id:
                b = appt.booking
                if b:
                    if duration_min <= 45:
                        meta = f"{b.customer_name or ''} • {b.participants or 1} משתתפים • {duration_min} דק׳ "
                    else:
                        hours = calc_hours(duration_min)
                        meta = f"{b.customer_name or ''} • {b.participants or 1} משתתפים • {hours}"

                else:
                    meta = appt.payment_reference or ""

            # === חישוב כתובת היעד ללחיצה ===
            if is_break:
                url = None
            elif appt.booking_id:
                url = reverse("admin:homePage_booking_change", args=[appt.booking_id])
            else:
                url = reverse("admin:homePage_appointment_change", args=[appt.id])

            rows[r]['cells'][c] = {
                'type': 'event',
                'rowspan': span,
                'title': title,
                'meta': meta,
                'status': status,
                'url': url,
                'has_booking': bool(appt.booking_id),
            }

            # את הסלוטים שמתחת לאותו אירוע נסמן כ-skip
            for k in range(1, span):
                rows[r + k]['cells'][c] = {'type': 'skip'}

            r += span

    return rows

def distinct_activity_names():
    return sorted(set(Activity.objects.values_list("name", flat=True)))

def durations_for_name(name: str):
    return sorted(set(
        Activity.objects.filter(name=name).values_list("duration_minutes", flat=True)
    ))

def find_free_start_times(chosen_date, minutes, activity_name, variant=None):
    """
    זמינות שעות התחלה ('HH:MM') ליום/אורך נתון.
    תוספת: כשactivity='רכיבה זוגית' משתמשים ב-variant:
      - day     → סלוטים ללא שיוך פעילות
      - night   → סלוטים של 'רכיבת לילה'
      - sunrise → סלוטים של 'רכיבה בזריחה'
    יתר הפעילויות כמו קודם: סלוטים ריקים או משויכים לפעילות עצמה,
    או במקרה של 'רכיבה בזריחה'/'רכיבת לילה' – רק סלוטים משויכים.
    אין חסימת "שעתיים קדימה" ואין כלל 16:00.
    """
    now_aw = timezone.now().astimezone(ZoneInfo("Asia/Jerusalem"))
    today = now_aw.date()
    now_naive = datetime.combine(today, now_aw.time())

    act_qs = Activity.objects.filter(name__iexact=activity_name)
    activity = act_qs.first()

    base_qs = (
        Appointment.objects
        .filter(is_break=False, date=chosen_date)
        .filter(
            Q(is_booked=False) &
            (Q(hold_until__isnull=True) | Q(hold_until__lte=now_aw))
        )
        .order_by("time")
        .distinct()
    )
    base_free_set = {a.time for a in base_qs}

    apply_window, apply_cutoff = True, False
    appts_qs = base_qs
    rules_activity = activity

    if activity and activity.name == "רכיבה זוגית":
        v = (variant or "day").lower()
        if v == "day":
            appts_qs = base_qs.filter(activities__isnull=True)
            rules_activity = activity
            apply_cutoff = False
        elif v == "night":
            target_acts = Activity.objects.filter(name="רכיבת לילה")
            appts_qs = base_qs.filter(activities__in=list(target_acts))
            rules_activity = target_acts.first()
            apply_cutoff = True   # כמו בטאב night אצלך
        elif v == "sunrise":
            target_acts = Activity.objects.filter(name="רכיבה בזריחה")
            appts_qs = base_qs.filter(activities__in=list(target_acts))
            rules_activity = target_acts.first()
            apply_cutoff = True   # כמו בטאב sunrise אצלך
        else:
            # לא הועבר variant חוקי → נניח day
            appts_qs = base_qs.filter(activities__isnull=True)
            rules_activity = activity
            apply_cutoff = False
    else:
        if activity and activity.name in {"רכיבה בזריחה", "רכיבת לילה"}:
            appts_qs = base_qs.filter(activities=activity)
        else:
            # כללי: ריקים או משויכים לאותה פעילות
            appts_qs = base_qs.filter(Q(activities__isnull=True) | Q(activities=activity))
        rules_activity = activity
        apply_cutoff = False

    appts_list = list(appts_qs)
    free_set = {a.time for a in appts_list}
    allowed_set = free_set

    is_night_or_sunrise_target = bool(rules_activity and rules_activity.name in {"רכיבה בזריחה", "רכיבת לילה"})

    if rules_activity:
        # get_rules_for אמור להחזיר: (_, cutoff_min, win_start_dt, win_end_dt)
        from .views import get_rules_for
        _, cutoff_min, win_start_dt, win_end_dt = get_rules_for(rules_activity, chosen_date)
        cutoff_min = cutoff_min or 0
    else:
        cutoff_min, win_start_dt, win_end_dt = 0, None, None

    # אדמין בלבד, ורק בהזמנת "יום": לאפשר לסלוטי ההמשך לגלוש לתוך שעות
    # רכיבת הלילה, ולהרחיב את שעת הסגירה בהתאם.
    if not is_night_or_sunrise_target:
        night_target = Activity.objects.filter(name="רכיבת לילה").first()
        if night_target:
            night_free = set(base_qs.filter(activities=night_target).values_list("time", flat=True))
            allowed_set = free_set | night_free
        if win_end_dt:
            from homePage.utils import _windows_for_date
            night_end = next((e for lbl, s, e, _ in _windows_for_date(chosen_date) if lbl == "night"), None)
            if night_end:
                night_end_dt = datetime.combine(chosen_date, night_end)
                if night_end_dt > win_end_dt:
                    win_end_dt = night_end_dt

    slots_needed = max(1, (int(minutes) + 14)//15)
    needs_buffer = int(minutes) > 30 and SiteSettings.load().booking_break_enabled

    start_times = []

    for appt in appts_list:
        start_dt = datetime.combine(appt.date, appt.time)

        if appt.date == today and start_dt < now_naive:
            continue

        # חלון התחלה
        if apply_window and win_start_dt and start_dt < win_start_dt:
            continue

        # cutoff (למשל "חייבים להזמין X דקות מראש") – רלוונטי להיום בלבד וכשapply_cutoff=True
        if apply_cutoff and appt.date == today and cutoff_min > 0:
            if start_dt < now_naive + timedelta(minutes=cutoff_min):
                continue

        # -------- בדיקת רצף סלוטים --------
        # הסלוט הראשון חייב להיות מתוך appts_qs (כלומר free_set),
        # סלוטי המשך יכולים להיות מכלל הסלוטים הפנויים של אותו יום (base_free_set).
        ok = True
        for i in range(slots_needed):
            t = (start_dt + timedelta(minutes=15 * i)).time()
            if i == 0:
                # תחילת המפגש — חייבת להיות בסט המסונן לפי הווריאנט
                if t not in free_set:
                    ok = False
                    break
            else:
                # סלוטי ההמשך — מספיק שיהיו פנויים ביום
                if t not in allowed_set:
                    ok = False
                    break
        if not ok:
            continue

        # חלון סוף — סיום המפגש (בלי ההפסקה)
        end_dt = start_dt + timedelta(minutes=int(minutes))
        if apply_window and win_end_dt and end_dt > win_end_dt:
            continue

        # הפסקה 15 ד׳ אם צריך — גם היא מותרת להיות מכל סלוט פנוי ביום,
        # אבל רק אם יום הפעילות ממשיך אחרי סיום המפגש (בסוף היום אין צורך בהפסקה)
        if needs_buffer:
            buffer_start_dt = start_dt + timedelta(minutes=15 * slots_needed)
            day_ends_here = apply_window and win_end_dt and buffer_start_dt >= win_end_dt
            if not day_ends_here:
                buffer_end_dt = buffer_start_dt + timedelta(minutes=15)
                if apply_window and win_end_dt and buffer_end_dt > win_end_dt:
                    continue
                if buffer_start_dt.time() not in allowed_set:
                    continue

        start_times.append(appt.time.strftime("%H:%M"))

    return sorted(set(start_times))

def _parse_time_flex(tstr: str):
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(tstr, fmt).time().replace(second=0, microsecond=0)
            except ValueError:
                pass
        raise ValueError("bad time")

# ---- עזר לבחירת שעות מדריכים (09:00–20:00 כל 15 דק') ----
def time_choices(start_h=9, end_h=20, step_min=15):
    base = datetime(2000, 1, 1, start_h, 0)
    end = datetime(2000, 1, 1, end_h, 0)
    out = []
    while base <= end:
        out.append((base.time().replace(second=0, microsecond=0), base.strftime("%H:%M")))
        base += timedelta(minutes=step_min)
    return out

def _format_session_time_range(date_obj, start_time, end_time) -> str:
    def hhmm(t): return t.strftime("%H:%M") if t else ""
    if date_obj and start_time and end_time:
        rng = f"{hhmm(start_time)}–{hhmm(end_time)}"
        return f"{date_obj:%d.%m.%Y} בשעה {ltr_text(rng)}"
    if date_obj and start_time:
        return f"{date_obj:%d.%m.%Y} בשעה {ltr_text(hhmm(start_time))}"
    if date_obj:
        return f"{date_obj:%d.%m.%Y}"
    return ""

def _defer_capture_for_activity(act) -> bool:
    """
    החזר True אם לא רוצים לתפוס סלוטים עד תשלום.
    כאן לפי שם פעילות, אפשר להפוך בעתיד לשדה ייעודי במודל.
    """
    nm = (getattr(act, "name", "") or "").strip()
    return nm in {"רכיבה טיפולית", "שיעורי רכיבה", "שיעורי רכיבה/ טיפולית"}

def admin_pay_stub(request):
    """
    דף תשלום אחיד:
    - GET: מציג תמיד אותו דף עם כפתור "בצע תשלום".
    - POST: לפי מצב מזוהה (mode) מבצע את התשלום/יצירה/תפיסת סלוטים ושולח אישורים.

    סדר זיהוי מצב (mode):
      1) יש טיוטת הזמנה ב-session  → 'booking_draft'
      2) יש טיוטת מפגש ב-session   → 'session_draft'
      3) יש id ב-GET/POST → קודם ננסה Booking, אם לא – TreatmentSession
      4) אם אין שום הקשר → נחזיר הודעה ו־redirect אחורה (אין מסך chooser).
    """
    title = "תשלום"
    break_enabled = SiteSettings.load().booking_break_enabled
    booking_draft = request.session.get("booking_draft") or {}
    session_draft  = request.session.get("session_draft") or {}
    raw_id = (request.GET.get("id") or request.POST.get("id") or "").strip()

    mode = None
    obj  = None

    if booking_draft:
        mode = "booking_draft"
    elif session_draft:
        mode = "session_draft"
    elif raw_id.isdigit():
        obj = Booking.objects.filter(pk=int(raw_id)).first()
        if obj:
            mode = "booking"
        else:
            obj = TreatmentSession.objects.filter(pk=int(raw_id)).first()
            if obj:
                mode = "session"

    if not mode:
        messages.error(request, "אין תשלום פעיל. חזרי למסך ההוספה/הלוח והמשיכי לתשלום משם.")
        return redirect(reverse("admin:index"))

    # ===== POST: ביצוע התשלום =====
    if request.method == "POST":
        action = (request.POST.get("action") or "mark_paid").strip()

        # ---------- תשלום אמיתי דרך PayPlus: שליחת קישור ללקוח, או פתיחת דף הסליקה ----------
        # (אותו דף PayPlus מתארח בדיוק כמו שלקוחות רואים באתר - רק שכאן המנהלת פותחת
        # אותו בעצמה, למשל כדי להקליד פרטי כרטיס שהלקוח הקריא לה בטלפון)
        if action in {"send_link", "charge_here"} and mode in {"booking_draft", "booking"}:
            link_phone = (request.POST.get("link_phone") or "").strip()

            if not getattr(settings, "PAYPLUS_API_KEY", "") or not getattr(settings, "PAYPLUS_PAYMENT_PAGE_UID", ""):
                messages.error(request, "שירות הסליקה (PayPlus) עדיין לא מוגדר עם מפתחות אמיתיים.")
                return redirect(reverse("admin:index"))

            fail_redirect = reverse("admin:homePage_appointment_book")
            if mode == "booking" and obj:
                fail_redirect = reverse("admin:homePage_booking_change", args=[obj.id])

            hold_token = None
            try:
                if mode == "booking_draft":
                    activity = Activity.objects.get(pk=int(booking_draft["activity_id"]))
                    d = datetime.fromisoformat(booking_draft["date"]).date()
                    start_time = datetime.strptime(booking_draft["start"], "%H:%M:%S").time()
                    minutes = int(booking_draft["minutes"])
                    participants = int(booking_draft["participants"])
                    customer = booking_draft.get("customer") or {}
                    phone_raw = link_phone or (customer.get("phone") or "").strip()
                    full_name = f'{customer.get("first_name","")} {customer.get("last_name","")}'.strip()

                    total_price = Decimal(booking_draft["total_price"]) if booking_draft.get("total_price") else None
                    manual_total = Decimal(booking_draft["manual_total"]) if booking_draft.get("manual_total") else None
                    if manual_total is not None:
                        total_price = manual_total

                    if action == "send_link" and not phone_raw:
                        messages.error(request, "אין מספר טלפון לשליחת קישור תשלום.")
                        return redirect(fail_redirect)
                    if total_price is None:
                        messages.error(request, "אין סכום לחיוב.")
                        return redirect(fail_redirect)

                    start_dt = datetime.combine(d, start_time)
                    base_appt = Appointment.objects.filter(date=d, time=start_time).first()
                    if not base_appt:
                        messages.error(request, "לא נמצא סלוט מתאים לשליחת קישור.")
                        return redirect(fail_redirect)

                    amount = total_price
                    # ממשיכים על אותו hold_token שנוצר כבר בשלב ה-ajax=hold באשף (ולא
                    # יוצרים טוקן חדש) - אחרת try_hold_chain רואה את הסלוטים כתפוסים
                    # ע"י טוקן אחר ("held_by_other") למרות שהם בעצם מוחזקים ע"י אותה טיוטה.
                    hold_token = (booking_draft.get("hold_token") or "").strip() or str(uuid.uuid4())
                    hold_minutes = minutes + (15 if minutes > 30 and break_enabled else 0)
                    hold = try_hold_chain(
                        token=hold_token, user=request.user, date=d, start_dt=start_dt,
                        minutes_total_for_hold=hold_minutes, ttl_minutes=60,
                    )
                    if not hold.ok:
                        messages.error(request, "הסלוטים תפוסים/מוחזקים כרגע; לא ניתן לשלוח קישור תשלום.")
                        return redirect(fail_redirect)

                    amount_agorot = int((total_price * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                    payment = Payment.objects.create(
                        provider="payplus",
                        amount_agorot=amount_agorot,
                        currency="ILS",
                        status="pending",
                        appointment_id=base_appt.id,
                        activity_id=activity.id,
                        duration_minutes=minutes,
                        participants=participants,
                        customer_name=full_name,
                        phone=phone_raw,
                        email=(customer.get("email") or "").strip().lower(),
                        raw_metadata={
                            "activity_type": booking_draft.get("couple_variant") or booking_draft.get("horse_color") or "",
                            "wine": booking_draft.get("wine") or "",
                            "admin_hold_token": hold_token,
                            "source": "admin_pay_stub_draft",
                        },
                    )

                    try:
                        link = _create_payplus_payment_link(request, payment)
                    except Exception:
                        release_hold(hold_token)
                        payment.status = "failed"
                        payment.save(update_fields=["status"])
                        messages.error(request, "שגיאה ביצירת קישור התשלום מול PayPlus.")
                        return redirect(fail_redirect)

                    request.session.pop("booking_draft", None)

                else:  # mode == "booking" — הזמנה קיימת (למשל נוצרה קודם ללא תשלום)
                    if not obj:
                        messages.error(request, "לא נמצאה הזמנה.")
                        return redirect(reverse("admin:index"))

                    phone_raw = link_phone or (obj.customer_phone or "").strip()
                    full_name = (obj.customer_name or "").strip()
                    if action == "send_link" and not phone_raw:
                        messages.error(request, "אין מספר טלפון לשליחת קישור תשלום.")
                        return redirect(fail_redirect)
                    if obj.total_price is None:
                        messages.error(request, "אין סכום לחיוב בהזמנה זו.")
                        return redirect(fail_redirect)
                    if not (obj.start_dt and obj.end_dt):
                        messages.error(request, "חסרות שעות התחלה/סיום בהזמנה.")
                        return redirect(fail_redirect)

                    base_appt = Appointment.objects.filter(booking=obj).order_by("time").first()
                    if not base_appt:
                        messages.error(request, "לא נמצאו סלוטים משויכים להזמנה זו.")
                        return redirect(fail_redirect)

                    existing_payment = Payment.objects.filter(booking=obj).first()
                    if existing_payment and existing_payment.status == "succeeded":
                        messages.info(request, "ההזמנה כבר שולמה.")
                        return redirect(fail_redirect)

                    amount = Decimal(obj.total_price)
                    minutes = int((obj.end_dt - obj.start_dt).total_seconds() // 60)
                    amount_agorot = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

                    if existing_payment:
                        payment = existing_payment
                        payment.amount_agorot = amount_agorot
                        payment.phone = phone_raw
                        payment.customer_name = full_name
                        payment.email = (obj.customer_email or "").strip().lower()
                        payment.duration_minutes = minutes
                        payment.participants = obj.participants
                        payment.appointment_id = base_appt.id
                        payment.activity_id = obj.activity_id
                        payment.status = "pending"
                        payment.save()
                    else:
                        payment = Payment.objects.create(
                            provider="payplus",
                            amount_agorot=amount_agorot,
                            currency="ILS",
                            status="pending",
                            appointment_id=base_appt.id,
                            activity_id=obj.activity_id,
                            duration_minutes=minutes,
                            participants=obj.participants,
                            customer_name=full_name,
                            phone=phone_raw,
                            email=(obj.customer_email or "").strip().lower(),
                            booking=obj,
                            raw_metadata={"source": "admin_pay_stub_booking"},
                        )

                    try:
                        link = _create_payplus_payment_link(request, payment)
                    except Exception:
                        payment.status = "failed"
                        payment.save(update_fields=["status"])
                        messages.error(request, "שגיאה ביצירת קישור התשלום מול PayPlus.")
                        return redirect(fail_redirect)

            except (KeyError, ValueError, TypeError, Activity.DoesNotExist):
                messages.error(request, "שגיאה בנתוני ההזמנה/הטיוטה.")
                return redirect(fail_redirect)

            base_ctx = {
                "title": title,
                "opts": Booking._meta,
                "mode": mode,
                "obj": obj,
                "draft": None,
                "has_draft": False,
                "show_send_link": False,
                "waiting_payment_id": payment.id,
                "waiting_amount": _fmt_ils(amount),
                "waiting_link": link,
            }

            if action == "charge_here":
                # המנהלת מקלידה בעצמה את פרטי הכרטיס - עוברים ישר לדף הסליקה המתארח
                # של PayPlus (בדיוק כמו שלקוח רואה באתר), באותה כרטיסייה, בלי דף
                # ביניים/כרטיסייה נוספת. אחרי התשלום, pay_return כבר יודעת (לפי
                # raw_metadata.source) להחזיר אותה ישירות לעמוד ההזמנה באדמין.
                return redirect(link)

            sms_text = f"שלום {full_name}, לתשלום עבור ההזמנה במסילת ציון:\n{link}\nסכום לתשלום: {_fmt_ils(amount)}"
            sent = False
            try:
                sent = send_sms_via_ntfy(phone_raw, sms_text)
            except Exception:
                sent = False

            # הקישור/ה-Payment תקפים בכל מקרה (גם אם ה-SMS נכשל — הלינק עצמו עדיין
            # עובד אם שולחים אותו ידנית), אז לא מנתקים ולא מבטלים כלום: נשארים על
            # אותו מסך וממתינים בפולינג לאישור התשלום בפועל מ-PayPlus.
            ctx = {
                **base_ctx,
                "waiting_phone": phone_raw,
                "waiting_sms_sent": sent,
            }
            return render(request, "admin/homePage/pay_stub.html", ctx)

        # ---------- הזמנה מטיוטה ----------
        # אין יותר אפשרות "לסמן כשולם" ידנית על טיוטה חדשה: אם לא סומן "ללא תשלום"
        # בטופס היצירה, ההזמנה יכולה להיסגר רק אחרי תשלום אמיתי ומאומת מול PayPlus
        # (ראו הענף "שליחת קישור תשלום ללקוח" למעלה, שמטפל ב-action == "send_link").
        if mode == "booking_draft":
            messages.error(
                request,
                "לא ניתן ליצור הזמנה בלי תשלום מאומת. השתמשי ב'שלח קישור תשלום ללקוח', "
                "או סמני 'ללא תשלום – צור הזמנה ישירות' בטופס היצירה.",
            )
            return redirect(reverse("admin:homePage_appointment_book"))

        # ---------- תשלום להזמנה קיימת ----------
        if mode == "booking" and obj:
            start_dt = obj.start_dt
            end_dt = obj.end_dt
            if not (start_dt and end_dt):
                messages.error(request, "חסרות שעות התחלה/סיום בהזמנה.")
                return redirect(reverse("admin:homePage_booking_change", args=[obj.id]))

            # obj נשלף מה-DB, אז start_dt/end_dt הם ב-UTC (aware) - יש להמיר לשעון ישראל
            # לפני חילוץ יום/שעה, אחרת מחפשים סלוטים ביום/שעה הלא נכונים.
            if timezone.is_aware(start_dt):
                start_dt = timezone.localtime(start_dt)
            if timezone.is_aware(end_dt):
                end_dt = timezone.localtime(end_dt)

            minutes = int((end_dt - start_dt).total_seconds() // 60)
            slot_count = max(1, (minutes + 14) // 15)
            times_needed = [(start_dt + timedelta(minutes=15 * i)).time() for i in range(slot_count)]
            day = start_dt.date()

            try:
                with transaction.atomic():
                    if not (obj.payment_ref or "").strip():
                        obj.payment_ref = gen_unique_ref_any()

                    appts = list(
                        Appointment.objects.select_for_update().filter(
                            date=day, time__in=times_needed, is_booked=False, is_break=False
                        ).order_by("time")
                    )
                    if len(appts) != slot_count:
                        messages.error(request, "הסלוטים כבר נתפסו. התשלום בוטל.")
                        return redirect(reverse("admin:homePage_booking_change", args=[obj.id]))

                    for a in appts:
                        a.booking = obj
                        a.is_booked = True
                        a.is_paid = True
                        a.is_break = False
                        a.payment_reference = obj.payment_ref
                        if a.activity_id != obj.activity_id:
                            a.activity = obj.activity
                        a.save(update_fields=["booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"])
                        if hasattr(a, "activities"):
                            a.activities.add(obj.activity)

                    if minutes > 30 and break_enabled:
                        extra_start = start_dt + timedelta(minutes=15 * slot_count)
                        extra = Appointment.objects.select_for_update().filter(
                            date=day, time=extra_start.time(), is_booked=False, is_break=False
                        ).first()
                        if extra:
                            extra.booking = obj
                            extra.is_booked = True
                            extra.is_break = True
                            extra.is_paid = False
                            extra.payment_reference = obj.payment_ref
                            if extra.activity_id != obj.activity_id:
                                extra.activity = obj.activity
                            extra.save(update_fields=["booking", "is_booked", "is_break", "is_paid", "payment_reference", "activity"])

                    obj.status = "paid"
                    if not (obj.payment_method or "").strip():
                        obj.payment_method = "admin"
                    obj.save()
            except Exception:
                messages.error(request, "שגיאה במהלך התשלום/תפיסת סלוטים.")
                return redirect(reverse("admin:homePage_booking_change", args=[obj.id]))

            try:
                agorot = int(Decimal(obj.total_price or 0) * 100)
                payment_like = SimpleNamespace(
                    email=obj.customer_email,
                    customer_name=obj.customer_name,
                    amount_agorot=agorot,
                    charge_id=obj.payment_ref,
                )
                send_booking_email(payment_like, obj)
                if getattr(settings, "SEND_SMS", False) and (obj.customer_phone or "").strip():
                    sms_text = format_booking_sms(payment_like, obj)
                    try:
                        send_sms_via_ntfy(obj.customer_phone, sms_text)
                    except Exception:
                        pass
            except Exception:
                pass

            messages.success(request, f"התשלום בוצע להזמנה #{obj.id}.")
            return redirect(reverse("admin:homePage_booking_change", args=[obj.id]))

        # ---------- יצירת מפגש מטיוטה ----------
        if mode == "session_draft":
            try:
                with transaction.atomic():
                    d  = datetime.fromisoformat(session_draft["date"]).date()
                    st = datetime.strptime(session_draft["start_time"], "%H:%M:%S").time() if session_draft.get("start_time") else None
                    et = datetime.strptime(session_draft["end_time"],   "%H:%M:%S").time() if session_draft.get("end_time")   else None
                    instr = None
                    if session_draft.get("instructor_id"):
                        instr = Instructor.objects.select_for_update().filter(pk=int(session_draft["instructor_id"])).first()

                    obj = TreatmentSession.objects.create(
                        date=d,
                        start_time=st, end_time=et,
                        instructor=instr,
                        customer_full_name=session_draft.get("customer_full_name") or "",
                        customer_phone=session_draft.get("customer_phone") or "",
                        customer_email=session_draft.get("customer_email") or "",
                        lesson_type=session_draft.get("lesson_type") or "",
                        details=session_draft.get("details") or "",
                        payment_ref=gen_unique_ref_any(),
                    )
                    sid = normalize_phone_il((obj.customer_phone or "").strip())
                    if session_draft.get("accept_terms") and sid:
                        # IP מאחורי פרוקסי (אם יש)
                        xff = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
                        ip = xff or request.META.get("HTTP_CF_CONNECTING_IP") \
                             or request.META.get("HTTP_X_REAL_IP") \
                             or request.META.get("REMOTE_ADDR") or ""

                        ua = (request.META.get("HTTP_USER_AGENT") or "")[:400]
                        full_name = (obj.customer_full_name or "").strip()

                        tv = getattr(settings, "TERMS_VERSION", "1.0")
                        pv = getattr(settings, "PRIVACY_VERSION", "1.0")

                        TermsConsent.objects.update_or_create(
                            policy="terms", version=tv, subject_id=sid,
                            defaults={"accepted_at": timezone.now(), "full_name": full_name, "ip": ip,
                                      "user_agent": ua},
                        )
                        TermsConsent.objects.update_or_create(
                            policy="privacy", version=pv, subject_id=sid,
                            defaults={"accepted_at": timezone.now(), "full_name": full_name, "ip": ip,
                                      "user_agent": ua},
                        )

            except Exception:
                messages.error(request, "שגיאה במהלך יצירת המפגש/התשלום.")
                return redirect(reverse("admin:homePage_treatmentsession_add"))

            # אישורים (אופציונלי סכום override בטופס)
            amount = None
            override = session_draft.get("override_amount_nis")
            if override:
                try:
                    amount = Decimal(override)
                except Exception:
                    amount = None
            try:
                send_treatment_email(obj, amount=amount)
            except Exception:
                pass
            try:
                if getattr(settings, "SEND_SMS", False) and (obj.customer_phone or "").strip():
                    phone = normalize_phone_il(obj.customer_phone)
                    sms_text = format_session_sms(obj, amount=amount)
                    try:
                        send_sms_via_ntfy(phone, sms_text)
                    except Exception:
                        pass
            except Exception:
                pass

            request.session.pop("session_draft", None)
            messages.success(request, f"התשלום בוצע ונשלחו אישורים למפגש #{obj.id}.")
            return redirect(reverse("admin:homePage_treatmentsession_change", args=[obj.id]))

        # ---------- "תשלום" למפגש קיים ----------
        if mode == "session" and obj:
            if not (obj.payment_ref or "").strip():
                obj.payment_ref = gen_unique_ref_any()
                obj.save(update_fields=["payment_ref"])

            try:
                send_treatment_email(obj)
            except Exception:
                pass
            try:
                if getattr(settings, "SEND_SMS", False) and (obj.customer_phone or "").strip():
                    phone = normalize_phone_il(obj.customer_phone)
                    sms_text = format_session_sms(obj)
                    try:
                        send_sms_via_ntfy(phone, sms_text)
                    except Exception:
                        pass
            except Exception:
                pass

            messages.success(request, f"התשלום בוצע ונשלחו אישורים למפגש #{obj.id}.")
            return redirect(reverse("admin:homePage_treatmentsession_change", args=[obj.id]))

        # אם התגלגלנו לפה – אין מצב נתמך
        messages.error(request, "מצב תשלום לא מזוהה.")
        return redirect(reverse("admin:index"))

    # ===== GET: מציגים תמיד אותו דף תשלום (בלי chooser) =====
    if mode == "booking_draft":
        draft_phone = ((booking_draft.get("customer") or {}).get("phone") or "").strip()
    else:
        draft_phone = ""
    obj_phone = (getattr(obj, "customer_phone", "") or "").strip() if mode == "booking" and obj else ""

    ctx = {
        "title": title,
        "opts": (Booking._meta if mode.startswith("booking") else TreatmentSession._meta),
        "mode": mode,
        "obj": obj,
        "draft": booking_draft if mode == "booking_draft" else (session_draft if mode == "session_draft" else None),
        "has_draft": mode in {"booking_draft", "session_draft"},
        "show_send_link": mode in {"booking_draft", "booking"},
        "send_link_phone": draft_phone or obj_phone,
    }
    return render(request, "admin/homePage/pay_stub.html", ctx)

# === עזרי חישוב מחיר לפי Activity "שיעורי רכיבה/ טיפולית" ===
def _minutes_between(date_obj, start_time, end_time):
    if not (date_obj and start_time and end_time):
        return None
    dt0 = datetime.combine(date_obj, start_time)
    dt1 = datetime.combine(date_obj, end_time)
    if dt1 <= dt0:  # אם חוצה חצות
        dt1 += timedelta(days=1)
    return int((dt1 - dt0).total_seconds() // 60)

def _price_from_treatment_activity_by_minutes(minutes) -> Decimal | None:
    try:
        qs = Activity.objects.filter(name="שיעורי רכיבה/ טיפולית").exclude(price__isnull=True)
        if minutes is not None:
            act = qs.filter(duration_minutes=minutes).order_by("id").first()
            if act and act.price is not None:
                return Decimal(act.price)
        act = qs.order_by("duration_minutes", "id").first()
        if act and act.price is not None:
            return Decimal(act.price)
    except Exception:
        pass
    return None

def _suggest_amount_for_session(session) -> Decimal | None:
    minutes = _minutes_between(getattr(session, "date", None),
                               getattr(session, "start_time", None),
                               getattr(session, "end_time", None))
    return _price_from_treatment_activity_by_minutes(minutes)



class TreatmentSessionAdminForm(forms.ModelForm):
    calc_amount_nis = forms.DecimalField(
        label="סכום לתשלום (מחושב) ₪",
        required=False, disabled=True, decimal_places=2, max_digits=8,
        help_text="נלקח אוטומטית מה'שיעורי רכיבה/ טיפולית' לפי משך המפגש."
    )
    override_amount_nis = forms.DecimalField(
        label="שינוי מחיר להזמנה זו (₪)",
        required=False, decimal_places=2, max_digits=8,
        help_text="אם תוזן כאן–זה יהיה המחיר הסופי להזמנה זו (למייל/‏SMS)."
    )
    accept_terms = forms.BooleanField(
        label="אני מאשר/ת את תנאי השימוש ומדיניות הפרטיות",
        required=False
    )

    class Meta:
        model = TreatmentSession
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop("request", None)
        super().__init__(*args, **kwargs)

        # ווידג'טים לשעות (כמו אצלך)
        if "start_time" in self.fields:
            self.fields["start_time"].widget = forms.Select(choices=time_choices())
        if "end_time" in self.fields:
            self.fields["end_time"].widget = forms.Select(choices=time_choices())

        # מחיר מחושב להצגה
        sug = _suggest_amount_for_session(self.instance)
        if sug is None:
            date_i  = self.initial.get("date") or getattr(self.instance, "date", None)
            st_i    = self.initial.get("start_time") or getattr(self.instance, "start_time", None)
            et_i    = self.initial.get("end_time") or getattr(self.instance, "end_time", None)
            minutes = _minutes_between(date_i, st_i, et_i)
            sug     = _price_from_treatment_activity_by_minutes(minutes)
        if sug is not None:
            self.fields["calc_amount_nis"].initial = sug

        # הרשאות מדריכים (נשאר כמו שהיה)
        user = getattr(self.request, "user", None)
        is_instructor = bool(user and user.groups.filter(name="Instructors").exists())
        inst = getattr(self.instance, "instructor", None)
        owns = bool(is_instructor and inst and getattr(inst, "user_id", None) == getattr(user, "id", None))

        if is_instructor:
            if owns:
                for name, field in self.fields.items():
                    field.disabled = (name != "details")
                self.fields["details"].required = False
            else:
                for field in self.fields.values():
                    field.disabled = True

        self.fields["accept_terms"].help_text = mark_safe(r"""
        <script>
        (function(){
          function ready(fn){ if(document.readyState!=="loading") fn(); else document.addEventListener("DOMContentLoaded", fn); }
          ready(function(){
            var phone = document.getElementById("id_customer_phone");
            var row   = document.querySelector(".field-accept_terms");
            var box   = document.getElementById("id_accept_terms");
            if(!phone || !row || !box) return;

            async function refresh(){
              var val = (phone.value || "").trim();
              if(!val){
                // אין טלפון → נשאיר את הצ'קבוקס גלוי
                row.style.display = "";
                box.checked = false;
                return;
              }
              try{
                const url = "/admin/homePage/treatmentsession/check-consent/?phone=" + encodeURIComponent(val);
                const r = await fetch(url, {headers: {"X-Requested-With":"XMLHttpRequest"}});
                const data = await r.json();
                const has = !!(data.has || data.has_consent);
                if(has){
                  row.style.display = "none";
                  box.checked = true;
                  box.required = false;   // ← חדש
                }else{
                  row.style.display = "";
                  box.checked = false;
                  box.required = true;    // ← חדש
                }

              }catch(e){
                row.style.display = "";         // במקרה כשל, לא להסתיר
              }
            }

            // אירועים רלוונטיים
            ["change","blur","keyup","input"].forEach(function(ev){
              phone.addEventListener(ev, function(){ refresh(); });
            });

            // בדיקה ראשונית בטעינה
            refresh();
          });
        })();
        </script>
                """)

    def clean(self):
        cleaned = super().clean()
        phone = normalize_phone_il((cleaned.get("customer_phone") or "").strip())
        need_accept = bool(phone) and (not has_consent_by_phone(phone))
        if need_accept and not cleaned.get("accept_terms"):
            self.add_error("accept_terms", "יש לאשר את תנאי השימוש ומדיניות הפרטיות.")
        return cleaned

    def clean_override_amount_nis(self):
        v = self.cleaned_data.get("override_amount_nis")
        if v is not None and v < 0:
            raise forms.ValidationError("מחיר לא יכול להיות שלילי.")
        return v

@admin.register(Instructor)
class InstructorAdmin(admin.ModelAdmin):
    list_display = ("full_name", "phone", "user", "active")
    list_filter = ("active",)
    search_fields = ("full_name", "phone", "user__username")

@admin.register(TreatmentSession)
class TreatmentSessionAdmin(admin.ModelAdmin):
    form = TreatmentSessionAdminForm
    change_list_template = "admin/homePage/treatmentsession_changelist.html"

    list_display = (
        "date", "start_time", "end_time","payment_ref", "get_instructor_name",
        "customer_full_name", "customer_phone", "_details_short"
    )

    list_filter = ("date",)
    search_fields = ("customer_full_name", "customer_phone", "instructor__full_name", "details", "payment_ref")
    ordering = ("-date", "start_time")

    fieldsets = (
        ("פרטי מפגש", {"fields": ("date", "start_time", "end_time", "instructor", "payment_ref")}),
        ("פרטי לקוח", {"fields": ("customer_full_name", "customer_phone", "customer_email", "accept_terms")}),
        ("סוג ומחיר", {"fields": ("lesson_type", "calc_amount_nis", "override_amount_nis")}),
        ("פרטים/הערות", {"fields": ("details",)}),
    )

    @admin.display(description="מדריך/ה")
    def instructor_plain(self, obj):
        return obj.instructor.full_name if obj and obj.instructor else "-"


    def add_view(self, request, form_url='', extra_context=None):
        if request.method == "POST":
            FormClass = self.get_form(request)
            form = FormClass(request.POST, request.FILES)
            if form.is_valid():
                cd = form.cleaned_data
                draft = {
                    "date": (cd.get("date") or timezone.localdate()).isoformat(),
                    "start_time": cd.get("start_time").strftime("%H:%M:%S") if cd.get("start_time") else None,
                    "end_time":   cd.get("end_time").strftime("%H:%M:%S")   if cd.get("end_time")   else None,
                    "instructor_id": cd["instructor"].pk if cd.get("instructor") else None,
                    "customer_full_name": cd.get("customer_full_name") or "",
                    "customer_phone":     cd.get("customer_phone") or "",
                    "customer_email":     cd.get("customer_email") or "",
                    "lesson_type":        cd.get("lesson_type") or "",
                    "details":            cd.get("details") or "",
                    "accept_terms": bool(cd.get("accept_terms")),
                    # אם יש לך שדה בטופס לשינוי מחיר:
                    "override_amount_nis": str(cd.get("override_amount_nis") or ""),
                }
                request.session["session_draft"] = draft
                request.session.modified = True
                messages.success(request, "הפרטים נשמרו כטיוטה. המשיכי לתשלום.")
                return redirect(f"{reverse('admin:homePage_admin_pay_stub')}?kind=session_draft")
            # אם הטופס לא תקין – נציג שגיאות כרגיל
        return super().add_view(request, form_url, extra_context)

    def response_add(self, request, obj, post_url_continue=None):
        # לא נשתמש בזה במסלול הטיוטה
        return super().response_add(request, obj, post_url_continue)

    def get_fieldsets(self, request, obj=None):
        fs = list(super().get_fieldsets(request, obj))
        if request.user.has_perm(DETAILS_ONLY_PERM) and not request.user.has_perm(FULL_CHANGE_PERM):
            new = []
            for title, opts in fs:
                fields = opts.get("fields")
                if fields:
                    def repl(x):
                        if isinstance(x, (list, tuple)):
                            return tuple("instructor_plain" if f == "instructor" else f for f in x)
                        return "instructor_plain" if x == "instructor" else x

                    fields = tuple(repl(f) for f in fields)
                    opts = {**opts, "fields": fields}
                new.append((title, opts))
            fs = new
        return fs

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "instructor":
            w = formfield.widget
            for attr in ("can_add_related", "can_change_related", "can_view_related", "can_delete_related"):
                if hasattr(w, attr):
                    setattr(w, attr, False)
        return formfield

    def changelist_view(self, request, extra_context=None):
        # אם זה /list/ - מציגים את הרשימה ולא עושים redirect ללוח
        if getattr(request, "resolver_match", None) and request.resolver_match.url_name == "treatmentsession_list":
            return super().changelist_view(request, extra_context=extra_context)

        # תמיכה לאחור אם בכל זאת יבוא ?list=1
        if (request.GET.get("list", "").lower() in {"1", "true", "yes"}):
            return super().changelist_view(request, extra_context=extra_context)

        # ברירת מחדל: ללוח
        return redirect(reverse("admin:treatmentsession_calendar"))

    def force_list_view(self, request):
        """
        מציג את צ'יינג־ליסט תמיד, בלי תלות בפרמטרים.
        """
        return super().changelist_view(request)

    def get_instructor_name(self, obj):
        return obj.instructor.full_name if obj.instructor else ""

    get_instructor_name.short_description = "מדריך/ה"

    def get_form(self, request, obj=None, **kwargs):
        Form = super().get_form(request, obj, **kwargs)

        class BoundForm(Form):
            def __init__(self2, *a, **k):
                k["request"] = request
                super().__init__(*a, **k)

        return BoundForm

    def get_changeform_initial_data(self, request):
        """
        גורם ל-Add Form לקבל את השעות שנשלחו מהלוח (HH:MM) ולהפוך ל-HH:MM:00
        כדי שיתאימו ל-choices שהם אובייקטי זמן (str(value) -> 'HH:MM:SS').
        """
        data = super().get_changeform_initial_data(request).copy()

        def normalize_time(val: str | None) -> str | None:
            if not val:
                return None
            # אם התקבל 'HH:MM' נוסיף ':00'
            if len(val) == 5 and val.count(':') == 1:
                return f"{val}:00"
            return val

        for key in ("start_time", "end_time"):
            v = request.GET.get(key)
            nv = normalize_time(v)
            if nv:
                data[key] = nv

        # נעביר גם date ו-instructor אם הגיעו ב-GET
        if "date" in request.GET:
            data["date"] = request.GET["date"]
        if "instructor" in request.GET:
            data["instructor"] = request.GET["instructor"]

        return data

    def has_add_permission(self, request):
        return request.user.has_perm("homePage.can_create_sessions")

    def has_delete_permission(self, request, obj=None):
        if request.user.groups.filter(name="Instructors").exists():
            return False
        return super().has_delete_permission(request, obj)

    def has_view_permission(self, request, obj=None):
        # מדריכים רשאים לראות כל הזמנה (גם אם לא שלהם)
        if request.user.groups.filter(name="Instructors").exists():
            return True
        return super().has_view_permission(request, obj)


    def has_change_permission(self, request, obj=None):
        if request.user.has_perm(DETAILS_ONLY_PERM):
            return True                          # יוכל להיכנס לעמוד שינוי
        return super().has_change_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if request.user.has_perm(DETAILS_ONLY_PERM) and not request.user.has_perm(FULL_CHANGE_PERM):
            fields = [f.name for f in self.model._meta.fields] + \
                     [m.name for m in self.model._meta.many_to_many]
            if "details" in fields:
                fields.remove("details")
            fields.append("instructor_plain")
            if "payment_ref" not in fields:
                fields.append("payment_ref")
            return fields
        base = super().get_readonly_fields(request, obj)
        return tuple(base) + ("payment_ref",)

    def save_model(self, request, obj, form, change):
        # מסלול הרשאה מצומצם – נשאר כמו שהיה
        if request.user.has_perm(DETAILS_ONLY_PERM) and not request.user.has_perm(FULL_CHANGE_PERM):
            original = self.model.objects.get(pk=obj.pk)
            original.details = form.cleaned_data.get("details", original.details)
            original.save(update_fields=["details"])
            return

        # נשמור ערכים ישנים להשוואה (כדי לדעת אם השעה/תאריך השתנו)
        old_date = old_start = old_end = None
        if change:
            try:
                prev = self.model.objects.get(pk=obj.pk)
                old_date, old_start, old_end = prev.date, prev.start_time, prev.end_time
            except self.model.DoesNotExist:
                pass

        # יצירת מזהה אם חסר
        if not obj.payment_ref:
            obj.payment_ref = gen_unique_ref_any()

        # מחיר: override גובר על המחושב (לוגיקה כפי שהייתה)
        override = form.cleaned_data.get("override_amount_nis")
        try:
            calc = get_treatment_amount_nis(obj)
        except NameError:
            calc = _suggest_amount_for_session(obj)
        effective_amount = override if override is not None else calc

        if override is not None:
            from decimal import Decimal
            old = obj.details or ""
            note = f"\nמחיר הוגדר ידנית להזמנה זו: ₪{Decimal(override):}"
            if calc is not None:
                note += f" (במקום המחושב: ₪{Decimal(calc):.2f})"
            obj.details = (old + note).strip()

        # שמירה בפועל
        super().save_model(request, obj, form, change)
        # === שמירת הסכמה: טלפון + IP + User-Agent ===
        try:
            if form.cleaned_data.get("accept_terms"):
                # טלפון מנורמל
                phone = normalize_phone_il((getattr(obj, "customer_phone", "") or "").strip())
                if phone:
                    # שליפת IP מאחורי פרוקסי אם יש
                    xff = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
                    ip = xff or request.META.get("HTTP_CF_CONNECTING_IP") \
                         or request.META.get("HTTP_X_REAL_IP") \
                         or request.META.get("REMOTE_ADDR") \
                         or ""

                    # קיצור ה-UA למניעת גלישה בשדה
                    ua = (request.META.get("HTTP_USER_AGENT") or "")[:400]

                    full_name = (obj.customer_full_name or "").strip()
                    tv = getattr(settings, "TERMS_VERSION", "1.0")
                    pv = getattr(settings, "PRIVACY_VERSION", "1.0")

                    # תנאי שימוש
                    TermsConsent.objects.update_or_create(
                        policy="terms", version=tv, subject_id=phone,
                        defaults={
                            "accepted_at": timezone.now(),
                            "full_name": full_name,
                            "ip": ip,
                            "user_agent": ua,
                        },
                    )
                    # פרטיות
                    TermsConsent.objects.update_or_create(
                        policy="privacy", version=pv, subject_id=phone,
                        defaults={
                            "accepted_at": timezone.now(),
                            "full_name": full_name,
                            "ip": ip,
                            "user_agent": ua,
                        },
                    )
        except Exception:
            pass

        # אם השעה/תאריך השתנו – שולחים עדכון (מייל + SMS) בלי שום פופאפ מיוחד
        if change and (old_date is not None):
            if (old_date != obj.date) or (old_start != obj.start_time) or (old_end != obj.end_time):
                try:
                    notify_time_change(request, obj, old_date, old_start, old_end)
                except Exception:
                    pass

    def _details_short(self, obj):
        if not obj.details:
            return ""
        txt = obj.details.strip().replace("\n", " ")
        return (txt[:60] + "…") if len(txt) > 60 else txt
    _details_short.short_description = "פרטים"

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        extra_context = dict(extra_context or {})
        extra_context["title"] = "פרטי ההזמנה"
        return super().changeform_view(request, object_id, form_url, extra_context)

    def check_consent(self, request):
        phone_raw = (request.GET.get("phone") or "").strip()
        sid = normalize_phone_il(phone_raw) if phone_raw else ""
        has = bool(has_consent_by_phone(sid)) if sid else False
        return JsonResponse({"has": has})

    # ---- לוח מדריכים באדמין ----
    def get_urls(self):
        urls = super().get_urls()
        extra = [
            path("calendar/", self.admin_site.admin_view(self.calendar_view), name="treatmentsession_calendar"),
            path("list/",     self.admin_site.admin_view(self.force_list_view), name="treatmentsession_list"),
            path("events/",   self.admin_site.admin_view(self.events_api), name="treatmentsession_events"),
            path("events/update/", self.admin_site.admin_view(self.events_update), name="treatmentsession_events_update"),
            path("check-consent/", self.admin_site.admin_view(self.check_consent), name="treatmentsession_check_consent"),

        ]
        return extra + urls

    def calendar_view(self, request):
        instructors = Instructor.objects.filter(active=True).order_by("full_name")
        is_instr = request.user.groups.filter(name="Instructors").exists()
        ctx = dict(
            title="לוח שנה – רכיבה טיפולית",
            opts=TreatmentSession._meta,
            instructors=instructors,
            add_perm=self.has_add_permission(request),
            can_drag=request.user.has_perm("homePage.can_drag_sessions"),
            can_create=request.user.has_perm("homePage.can_create_sessions"),
        )
        return render(request, "admin/homePage/treatmentsession_calendar.html", ctx)

    def events_api(self, request):
        from django.http import JsonResponse

        start = request.GET.get("start")
        end = request.GET.get("end")
        instr_id = request.GET.get("instructor")

        qs = TreatmentSession.objects.all()
        if start and end:
            qs = qs.filter(date__gte=start[:10], date__lte=end[:10])
        if instr_id and instr_id.isdigit():
            qs = qs.filter(instructor_id=int(instr_id))

        # ✅ מיפוי קוד → תווית בעברית
        def lesson_type_label(code: str) -> str:
            return dict(TreatmentSession.LESSON_TYPE_CHOICES).get(code, "")

        def color_for(instructor):
            if instructor:
                c = (instructor.color or "").strip()
                if c and not c.startswith("#"):
                    c = "#" + c
                if len(c) in (4, 7):
                    return c
            return "#607D8B"

        events = []
        for s in qs.select_related("instructor"):
            events.append({
                "id": s.id,
                "title": "",
                "start": f"{s.date}T{s.start_time.strftime('%H:%M:%S')}",
                "end": f"{s.date}T{s.end_time.strftime('%H:%M:%S')}",
                "url": reverse("admin:homePage_treatmentsession_change", args=[s.id]),
                "color": color_for(s.instructor),
                "extendedProps": {
                    "instructorName": s.instructor.full_name if s.instructor else "",
                    "customerName": s.customer_full_name,
                    "customerPhone": s.customer_phone,
                    "timeText": f"{s.start_time.strftime('%H:%M')} – {s.end_time.strftime('%H:%M')}",
                    # ✅ הוספות חשובות:
                    "lessonType": getattr(s, "lesson_type", "") or "",
                    "lessonTypeLabel": lesson_type_label(getattr(s, "lesson_type", "")),
                },
            })
        return JsonResponse(events, safe=False)

    def events_update(self, request):
        if not request.user.has_perm("homePage.can_drag_sessions"):
            return JsonResponse({"ok": False, "error": "אין הרשאה להזיז אירועים"}, status=403)
        if request.method != "POST":
            return HttpResponseBadRequest("invalid method")

        # חסימה מוחלטת למדריכים – אי אפשר להזיז/למתוח אירועים
        if request.user.groups.filter(name="Instructors").exists():
            return JsonResponse({"ok": False, "error": "אין הרשאה להזיז אירועים"}, status=403)

        obj = get_object_or_404(TreatmentSession, pk=request.POST.get("id"))

        # שמירת ישן להשוואה
        old_date, old_start, old_end = obj.date, obj.start_time, obj.end_time

        date_str = request.POST.get("date")
        start_str = request.POST.get("start")
        end_str = request.POST.get("end")

        try:
            new_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            new_start = _parse_time_flex(start_str)
            new_end = _parse_time_flex(end_str)
        except Exception:
            return JsonResponse({"ok": False, "error": "פורמט תאריך/שעה שגוי"}, status=400)

        obj.date = new_date
        obj.start_time = new_start
        obj.end_time = new_end

        try:
            obj.full_clean()
            obj.save()
        except ValidationError as e:
            return JsonResponse({"ok": False, "error": e.message_dict}, status=400)

        changed = (old_date != new_date or old_start != new_start or old_end != new_end)
        notified = False
        if changed and request.POST.get("notify") == "1":
            try:
                notified = notify_time_change(request, obj, old_date, old_start, old_end) or False
            except Exception:
                notified = False

        return JsonResponse({"ok": True, "notified": notified})


class CreateBookingActionForm(ActionForm):
    duration_minutes = forms.ChoiceField(
        label="משך (דקות)",
        choices=[(30,'30'), (45,'45'), (60,'60'), (90,'90'), (120,'120')],
        initial=60
    )
    participants = forms.IntegerField(label="משתתפים", min_value=1, initial=1)
    activity = forms.ModelChoiceField(label="פעילות (אופציונלי)", queryset=Activity.objects.all(), required=False)
    mark_paid = forms.BooleanField(label="לסמן כשולם", required=False, initial=True)
    capture_buffer = forms.BooleanField(label="לתפוס 15 ד׳ הפסקה בסוף (>30)", required=False, initial=True)
    skip_payment = forms.BooleanField(label="ללא תשלום – צור ישירות (ללא דף סליקה)", required=False)

@admin.register(ScheduleBoard)
class ScheduleBoardAdmin(admin.ModelAdmin):

    def has_add_permission(self, request):
        return False


    def changelist_view(self, request, extra_context=None):
        # מצב תצוגה: week / day
        view_mode = request.GET.get("view", "week")

        # תאריך פתיחה (אם לא נשלח – היום)
        try:
            start_str = request.GET.get("start")
            start_day = datetime.fromisoformat(start_str).date() if start_str else timezone.localdate()
        except Exception:
            start_day = timezone.localdate()

        # ימים לתצוגה
        if view_mode == "day":
            days = [start_day]
        else:  # week
            days = _day_range(start_day)

        # סלוטים, פגישות וגריד
        timeslots = _timeslots(5, 24, 15)
        appt_map = _fetch_appointments(days[0], days[-1])
        rows = _build_grid(days, timeslots, appt_map)

        # ניווט קדימה/אחורה לפי מצב
        if view_mode == "day":
            prev_start = (start_day - timedelta(days=1)).isoformat()
            next_start = (start_day + timedelta(days=1)).isoformat()
        else:
            prev_start = (days[0] - timedelta(days=7)).isoformat()
            next_start = (days[0] + timedelta(days=7)).isoformat()

        # פונקציה לשמירה/עדכון פרמטרים ב־URL
        def keep(**kw):
            params = request.GET.copy()
            for k, v in kw.items():
                params[k] = v
            return urlencode(params, doseq=True)

        # תוויות לימים
        week_days = [(d, d.strftime("%d/%m")) for d in days]

        # today (לטאב יום)
        today_iso = timezone.localdate().isoformat()

        ctx = {
            "title": "לוח שנה",
            "rows": rows,
            "week_days": week_days,

            "view_mode": view_mode,
            "qs_day_prev": keep(view="day", start=prev_start),
            "qs_day_next": keep(view="day", start=next_start),
            "qs_day_today": keep(view="day", start=today_iso),
            "qs_week_prev": keep(view="week", start=prev_start),
            "qs_week_next": keep(view="week", start=next_start),

            "start_day": days[0],
            "opts": self.model._meta,
        }
        return render(request, "admin/homePage/schedule/change_list.html", ctx)

@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    """שורה יחידה (singleton) — קליק ברשימה קופץ ישר לעריכה, בלי מסך רשימה מיותר."""

    def has_add_permission(self, request):
        return not SiteSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = SiteSettings.load()
        return redirect(reverse("admin:homePage_sitesettings_change", args=[obj.pk]))

@admin.register(Activity)
class ActivityAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "activity_type", "duration_minutes", "is_active")
    list_editable = ("is_active",)
    search_fields = ("name", "description")
    list_filter = ("is_active", "activity_type", "duration_minutes")
    ordering = ("name",)
    list_display_links = ("id", "name")

class CustomScheduleForm(forms.ModelForm):
    class Meta:
        from .models import CustomSchedule
        model = CustomSchedule
        fields = "__all__"

    # מציגים את h_day כשדה טקסט כדי שאפשר יהיה להקליד אותיות
    h_day = forms.CharField(
        label="יום בחודש",
        required=False,
        help_text='אפשר לכתוב מספר (1–30) או אותיות (למשל: כ״ה, ט״ו).',
        widget=forms.TextInput(attrs={"placeholder": 'כ״ה / 25', "dir": "rtl"})
    )

    def clean_h_day(self):
        if self.cleaned_data.get("kind") != "HEBREW":
            return None
        val = self.cleaned_data.get("h_day")
        if val in (None, ""):
            return None  # מותר להשאיר ריק כשלא משתמשים בסוג=עברי

        s = str(val).strip()
        if s.isdigit():
            n = int(s)
        else:
            # הסרת גרש/גרשיים ורווחים
            s = s.replace('״','').replace('"','').replace("'", "").replace("׳","").replace(" ", "")
            map_ = {"א":1,"ב":2,"ג":3,"ד":4,"ה":5,"ו":6,"ז":7,"ח":8,"ט":9,"י":10,"כ":20,"ך":20,"ל":30}
            total = 0
            for ch in s:
                if ch not in map_:
                    raise forms.ValidationError("יום עברי לא חוקי. כתבי למשל כ״ה או מספר 25.")
                total += map_[ch]
            n = total

        if not (1 <= n <= 30):
            raise forms.ValidationError("היום חייב להיות בין 1 ל־30.")
        return n

@admin.register(CustomSchedule)
class CustomScheduleAdmin(admin.ModelAdmin):
    form = CustomScheduleForm

    list_display = (
        "kind", "label", "is_active",
        "date", "repeat_every_year",        # ← הוסף כאן אם תרצי לראות בעמוד הרשימה
        "h_month", "h_day", "adar_policy",
        "preview_this_year",
        "start_time", "end_time",
        "allow_sunrise", "allow_night",
    )
    list_filter = ("kind", "is_active", "repeat_every_year", "h_month", "adar_policy")
    ordering = ("-id",)

    fieldsets = (
        ("כללי", {"fields": ("kind", "name", "is_active")}),
        ("הגדרה לועזית", {"fields": ("date", "repeat_every_year")}),  # ← הוסף כאן
        ("הגדרה עברית", {"fields": ("h_month", "h_day", "adar_policy")}),
        ("טווחי שעות", {"fields": ("start_time", "end_time")}),
        ("זריחה/לילה", {"fields": (
            "allow_sunrise", "sunrise_start_time", "sunrise_end_time",
            "allow_night", "night_start_time", "night_end_time",
        )}),
    )
    search_fields = ("name",)
    date_hierarchy = "date"

    @admin.display(description="תאריך השנה (תצוגה)")
    def preview_this_year(self, obj: CustomSchedule):
        g = obj.to_gregorian_for_year(date.today().year)
        return g.strftime("%d.%m.%Y") if g else "—"

class PhoneOnlyDateForm(forms.ModelForm):
    class Meta:
        model = PhoneOnlyDate
        fields = "__all__"

    # מציגים את h_day/h_end_day כשדה טקסט כדי שאפשר יהיה להקליד גם אותיות (כמו ב-CustomScheduleForm)
    h_day = forms.CharField(
        label="יום בחודש עברי", required=False,
        help_text='אפשר לכתוב מספר (1–30) או אותיות (למשל: כ״ה, ט״ו).',
        widget=forms.TextInput(attrs={"placeholder": 'כ״ה / 25', "dir": "rtl"})
    )
    h_end_day = forms.CharField(
        label="יום בחודש עברי - עד (לא חובה)", required=False,
        help_text='אותו פורמט. השאירו ריק אם זה יום עברי בודד.',
        widget=forms.TextInput(attrs={"placeholder": 'כ״ה / 25', "dir": "rtl"})
    )

    @staticmethod
    def _parse_hebrew_day(val):
        if val in (None, ""):
            return None
        s = str(val).strip()
        if s.isdigit():
            n = int(s)
        else:
            s = s.replace('״', '').replace('"', '').replace("'", "").replace("׳", "").replace(" ", "")
            map_ = {"א": 1, "ב": 2, "ג": 3, "ד": 4, "ה": 5, "ו": 6, "ז": 7, "ח": 8, "ט": 9, "י": 10, "כ": 20, "ך": 20, "ל": 30}
            total = 0
            for ch in s:
                if ch not in map_:
                    raise forms.ValidationError("יום עברי לא חוקי. כתבי למשל כ״ה או מספר 25.")
                total += map_[ch]
            n = total
        if not (1 <= n <= 30):
            raise forms.ValidationError("היום חייב להיות בין 1 ל-30.")
        return n

    def clean_h_day(self):
        if self.cleaned_data.get("kind") != "HEBREW":
            return None
        return self._parse_hebrew_day(self.cleaned_data.get("h_day"))

    def clean_h_end_day(self):
        if self.cleaned_data.get("kind") != "HEBREW":
            return None
        return self._parse_hebrew_day(self.cleaned_data.get("h_end_day"))

@admin.register(PhoneOnlyDate)
class PhoneOnlyDateAdmin(admin.ModelAdmin):
    form = PhoneOnlyDateForm

    list_display = ("kind", "date", "end_date", "h_month", "h_day", "repeat_every_year", "is_active", "note")
    list_filter = ("kind", "repeat_every_year", "is_active")
    ordering = ("-repeat_every_year", "date")
    date_hierarchy = "date"
    search_fields = ("note",)

    fieldsets = (
        ("כללי", {"fields": ("kind", "is_active", "note")}),
        ("הגדרה לועזית", {"fields": ("date", "end_date", "repeat_every_year")}),
        ("הגדרה עברית (חוזרת כל שנה)", {"fields": ("h_month", "h_day", "h_end_month", "h_end_day", "adar_policy")}),
    )

@admin.register(Weekday)
class WeekdayAdmin(admin.ModelAdmin):
    list_display = ("code", "name")

@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("date", "time", "duration_minutes", "is_booked", "is_break", "activities_list")
    list_filter  = ("is_booked", "is_break", "date", "activities")  # ← סינון לפי ה-M2M
    date_hierarchy = "date"
    ordering = ("-date", "time")
    search_fields = ("customer_name", "customer_phone")
    filter_horizontal = ("activities",)  # ← נשאר (זה ה-M2M על Appointment)

    @admin.display(description="פעילויות")
    def activities_list(self, obj):
        return ", ".join(obj.activities.values_list("name", flat=True)) or "—"

    # ברירת מחדל: "הוסף תור" פותח את מחולל התורים (השאירי כמו שהיה לך)
    def add_view(self, request, form_url="", extra_context=None):
        if request.GET.get("single") == "1":
            return super().add_view(request, form_url, extra_context)

        if request.method == "POST" and request.POST.get("_generate") == "1":
            form = SlotGeneratorForm(request.POST)
            if form.is_valid():
                totals, err = _generate_slots_from_form(form.cleaned_data)
                if err:
                    messages.error(request, err)
                else:
                    messages.success(
                        request,
                        f"נוצרו {totals['created']} תורים (15 דק׳), "
                        f"דילוג על {totals['skipped']} קיימים."
                    )
                list_url = reverse("admin:homePage_appointment_changelist")
                return redirect(f"{list_url}?date__exact={form.cleaned_data['date'].isoformat()}")
        else:
            form = SlotGeneratorForm()

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "form": form,
            "original_add_url": request.path + "?single=1",
            "title": "יצירת תורים",
        }
        return TemplateResponse(request, "admin/homePage/appointment_generate.html", context)

@admin.register(BusinessHours)
class BusinessHoursAdmin(admin.ModelAdmin):
    list_display = ("season", "start_time", "end_time")
    filter_horizontal = ("days",)   # מציג צ׳קבוקסים / widget מרובה

@admin.register(ActivityRule)
class ActivityRuleAdmin(admin.ModelAdmin):
    list_display = ("activity","season","start_time","end_time","assigned_only","booking_cutoff_minutes")
    filter_horizontal = ("days",)

class AppointmentInline(admin.TabularInline):
    model = Appointment
    extra = 0
    can_delete = False
    fields = ("date", "time", "duration_minutes", "is_break", "is_booked", "is_paid", "payment_reference", "activity")
    readonly_fields = fields

class BookingAdminForm(forms.ModelForm):
    class Meta:
        from .models import Booking  # או הייבוא המתאים אצלך
        model = Booking
        fields = "__all__"
        labels = {
            "activity": "פעילות", "customer_name": "שם לקוח", "customer_phone": "טלפון",
            "customer_email": "אימייל", "participants": "מספר משתתפים",
            "total_price": "סה\"כ לתשלום", "payment_method": "אמצעי תשלום",
            "payment_ref": "אסמכתא/מזהה תשלום", "status": "סטטוס",
            "notes": "פרטים/הערות", "start_dt": "תאריך ושעת התחלה", "end_dt": "תאריך ושעת סיום",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        inst = getattr(self, "instance", None)
        if not (inst and inst.pk and inst.start_dt and inst.end_dt and inst.activity_id):
            return

        f_start = self.fields.get("start_dt")
        f_end = self.fields.get("end_dt")
        if not (f_start and f_end):
            return

        # משך הפעילות בפועל (בלי ההפסקה)
        minutes_real = int((inst.end_dt - inst.start_dt).total_seconds() // 60)
        break_enabled = SiteSettings.load().booking_break_enabled
        # start_dt נשמר ב-UTC; יש להמיר לשעון ישראל לפני חילוץ תאריך/שעה לתצוגה -
        # אחרת הזמנה מוקדמת (למשל 00:30) עלולה "לזלוג" ליום הקודם, ושעת ה"נוכחי"
        # המוצגת ברשימת הבחירה תהיה שגויה בכמה שעות.
        local_start = timezone.localtime(inst.start_dt)
        day = local_start.date()
        name = inst.activity.name

        # וריאנט לזוגית
        variant = None
        if name == "רכיבה זוגית":
            t = (inst.activity.activity_type or "").lower()
            if ("night" in t) or ("לילה" in t):
                variant = "night"
            elif any(x in t for x in ("sunrise", "זריחה", "שקיעה", "sunset")):
                variant = "sunrise"
            else:
                variant = "day"

        # שימי לב: find_free_start_times כבר מוסיפה בעצמה 15 ד' הפסקה כשמשך>30 (ר' needs_buffer
        # בתוך הפונקציה) - אסור להעביר לה משך שכבר מנופח בהפסקה, אחרת ההפסקה נספרת פעמיים
        # (המערכת מחפשת 90 ד' פנויות במקום 75). minutes_for_query (המנופח) עדיין דרוש בהמשך
        # לחישוב slot_cnt_q בלוגיקת "פנויות עבורך" למטה.
        minutes_for_query = minutes_real + (15 if minutes_real > 30 and break_enabled else 0)

        # השעות הפנויות הרגילות (ללא הסלוטים שלך) - מעבירים את המשך האמיתי, לא המנופח
        times = find_free_start_times(day, minutes_real, name, variant=variant)

        # === הוספת "פנויות עבורך": זמני התחלה שמותרים אם מתייחסים לסלוטים של ההזמנה שלך כאל פנויים ===
        # לא משחרר כלום – רק מוסיף לרשימה של ה-selector.
        try:
            from datetime import datetime, timedelta
            from .views import get_rules_for

            slot_cnt_q = max(1, (minutes_for_query + 14) // 15)
            slot_cnt_real = max(1, (minutes_real + 14) // 15)

            # שעות סגירה של הפעילות (אותו rules_activity שמשמש את find_free_start_times)
            rules_activity = inst.activity
            if name == "רכיבה זוגית":
                if variant == "night":
                    rules_activity = Activity.objects.filter(name="רכיבת לילה").first() or inst.activity
                elif variant == "sunrise":
                    rules_activity = Activity.objects.filter(name="רכיבה בזריחה").first() or inst.activity
            _, _cutoff_min, _win_start_dt, win_end_dt = get_rules_for(rules_activity, day)

            # כל הסלוטים של אותו יום
            day_rows = list(
                Appointment.objects.filter(date=day)
                .values("time", "is_booked", "is_break", "booking_id")
            )
            slot_map = {r["time"]: r for r in day_rows}
            own_set = {r["time"] for r in day_rows if r["booking_id"] == inst.id}
            all_starts = sorted(slot_map.keys())

            def t_add(t, k=1):
                return (datetime.combine(day, t) + timedelta(minutes=15 * k)).time()

            def chain_ok(start_t):
                """אפשר להתחיל ב-start_t אם כל השרשרת זמינה או שייכת להזמנה הזו,
                   וחייבת להיות חפיפה כלשהי עם סלוטים של ההזמנה הנוכחית.
                   מכבד גם את שעת הסגירה של הפעילות (כמו find_free_start_times)."""
                meeting_end_dt = datetime.combine(day, start_t) + timedelta(minutes=minutes_real)
                if win_end_dt and meeting_end_dt > win_end_dt:
                    return False  # המפגש עצמו חורג משעת הסגירה

                # אם המפגש מסתיים בדיוק עם סגירת הפעילות - אין צורך בהפסקה אחריו
                day_ends_here = bool(win_end_dt) and meeting_end_dt >= win_end_dt
                need_buffer = (minutes_real > 30) and break_enabled and not day_ends_here
                if need_buffer and win_end_dt and (meeting_end_dt + timedelta(minutes=15)) > win_end_dt:
                    return False  # אין מקום להפסקה לפני הסגירה

                slot_cnt_needed = slot_cnt_q if need_buffer else slot_cnt_real

                overlap = False
                for i in range(slot_cnt_needed):
                    tt = t_add(start_t, i)
                    row = slot_map.get(tt)
                    if not row:
                        return False
                    # סלוט תפוס ע״י מישהו אחר? נפסל.
                    if row["is_booked"] and row["booking_id"] != inst.id:
                        return False
                    # הפסקה של מישהו אחר? נפסל.
                    if row["is_break"] and row["booking_id"] != inst.id:
                        return False
                    if tt in own_set:
                        overlap = True
                return overlap

            extra_times = [t.strftime("%H:%M") for t in all_starts if chain_ok(t)]
            # מאחדים ומסירים כפילויות
            times = sorted(set(times) | set(extra_times))
        except Exception:
            # לא מפיל את הטופס אם יש תקלה – פשוט נסתמך על times המקורי
            pass

        # תמיד להציג גם את שעת ההזמנה הנוכחית
        cur = local_start.strftime("%H:%M")
        if cur not in times:
            times = [cur] + times

        # --- נעילה ויזואלית של start_dt/end_dt + צריבת ה-data ל-selector ---
        w = f_start.widget
        if hasattr(w, "widgets"):  # AdminSplitDateTime
            w.widgets[0].attrs.update({
                "readonly": "readonly",
                "style": "pointer-events:none;background:#f6f6f6;",
            })
            w.widgets[1].attrs.update({
                "readonly": "readonly",
                "style": "pointer-events:none;background:#f6f6f6;",
                "data-times": json.dumps(times, ensure_ascii=False),
                "data-day": day.isoformat(),
                "data-duration": str(minutes_real),  # משך אמיתי (בלי ההפסקה)
                # לשימוש כשבוחרים תאריך אחר מזה שההזמנה נמצאת בו: מרעננים את רשימת
                # השעות דרך אותה נקודת קצה קיימת ששרת האשף (?ajax=times) כבר חושף.
                "data-activity-name": name,
                "data-variant": variant or "",
                "data-ajax-times-url": reverse("admin:homePage_appointment_book"),
            })
        else:  # שדה יחיד
            w.attrs.update({
                "readonly": "readonly",
                "style": "pointer-events:none;background:#f6f6f6;",
                "data-times": json.dumps(times, ensure_ascii=False),
                "data-day": day.isoformat(),
                "data-duration": str(minutes_real),
            })

        w2 = f_end.widget
        if hasattr(w2, "widgets"):
            for sub in w2.widgets:
                sub.attrs.update({"readonly": "readonly", "style": "pointer-events:none;background:#f6f6f6;"})
        else:
            w2.attrs.update({"readonly": "readonly", "style": "pointer-events:none;background:#f6f6f6;"})


        # מוסיפים selector קטן (ללא טמפלטים), שמעדכן start_dt+end_dt
        self.fields["end_dt"].help_text = mark_safe(r"""
<style>
/* מסתיר את קיצורי "היום/כעת" של שדות השעה */
#id_start_dt_1 + .datetimeshortcuts,
#id_end_dt_1   + .datetimeshortcuts { display: none !important; }
</style>
<script>
(function(){
  function onReady(fn){ if(document.readyState!=='loading') fn(); else document.addEventListener('DOMContentLoaded', fn); }
  onReady(function(){
    var dateStart = document.getElementById("id_start_dt_0");
    var timeStart = document.getElementById("id_start_dt_1") || document.getElementById("id_start_dt");
    var dateEnd   = document.getElementById("id_end_dt_0");
    var timeEnd   = document.getElementById("id_end_dt_1") || document.getElementById("id_end_dt");
    if(!timeStart || !dateStart || !dateEnd || !timeEnd) return;

    var submitRow = document.querySelector(".submit-row");
    var host = submitRow ? submitRow.parentNode : (document.querySelector("form") || document.body);

    var wrap = document.createElement("div");
    wrap.style.margin = "8px 0";
    var label = document.createElement("label");
    label.style.marginInlineStart = "8px";
    label.textContent = "שינוי שעה:";
    var sel = document.createElement("select");
    sel.style.minWidth = "140px";

    wrap.appendChild(label);
    wrap.appendChild(sel);
    if(submitRow) host.insertBefore(wrap, submitRow); else host.appendChild(wrap);

    function needsSeconds(inp){ return /^\d{2}:\d{2}:\d{2}$/.test((inp.value||"").trim()); }
    function pad(n){ return (n<10?'0':'')+n; }
    function toHM(d){ return pad(d.getHours())+":"+pad(d.getMinutes()); }
    function addMinutes(d, m){ return new Date(d.getTime()+m*60000); }
    function roundUp15(d){ var step=15*60000,t=d.getTime(); return new Date(Math.ceil(t/step)*step); }

    var origDay      = timeStart.dataset.day || "";
    var origTimes    = [];
    try { origTimes = JSON.parse(timeStart.dataset.times || "[]"); } catch(e){}
    var durMin       = parseInt(timeStart.dataset.duration || "0") || 0;
    var activityName = timeStart.dataset.activityName || "";
    var variant      = timeStart.dataset.variant || "";
    var ajaxTimesUrl = timeStart.dataset.ajaxTimesUrl || "";

    function filterPastIfToday(dayStr, times){
      try{
        var today = new Date(); today.setHours(0,0,0,0);
        var formDay = new Date(dayStr+"T00:00:00");
        if (today.getTime() === formDay.getTime()){
          var nowHM = toHM(roundUp15(new Date()));
          return times.filter(function(t){ return t >= nowHM; });
        }
      }catch(e){}
      return times;
    }

    // בונה מחדש את רשימת ה-select לפי (times, dayStr) נתונים, וקושר את מאזין השינוי
    // מחדש בכל קריאה (במקום addEventListener מצטבר) כדי ש-dayStr בסגירה תמיד יהיה עדכני.
    function populate(times, dayStr){
      var wantSeconds = needsSeconds(timeStart);
      sel.innerHTML = "";

      var optPlaceholder = document.createElement("option");
      optPlaceholder.value = "";
      optPlaceholder.textContent = times.length ? "------" : "אין שעות פנויות בתאריך זה";
      sel.appendChild(optPlaceholder);

      times.forEach(function(t){
        var opt = document.createElement("option");
        opt.value = t;
        opt.textContent = t;
        sel.appendChild(opt);
      });

      sel.value = "";

      // שינוי שעה → עדכון start/end (אם בחרו זמן אמיתי)
      sel.onchange = function(){
        var t = sel.value || "";
        if (!t) return; // אם נבחר "------" לא עושים כלום

        var tWith = wantSeconds ? (t + ":00") : t;

        var hh = parseInt(t.split(":")[0]||"0"), mm = parseInt(t.split(":")[1]||"0");
        var startDate = new Date(dayStr+"T00:00:00"); startDate.setHours(hh, mm, 0, 0);
        var endDate = addMinutes(startDate, durMin);

        dateStart.value = dayStr;
        timeStart.value = tWith;
        dateEnd.value = dayStr;
        timeEnd.value = toHM(endDate) + (wantSeconds ? ":00" : "");
      };
    }

    populate(filterPastIfToday(origDay, origTimes), origDay);

    function onDateChanged(newDay){
      if (newDay === origDay){
        populate(filterPastIfToday(origDay, origTimes), origDay);
        return;
      }
      if (!ajaxTimesUrl || !activityName){
        populate([], newDay);
        return;
      }

      // find_free_start_times (ששרת ?ajax=times קורא לה) כבר מוסיפה בעצמה הפסקת 15 ד' -
      // אסור לנפח כאן, אחרת ההפסקה נספרת פעמיים.
      var minutesForQuery = durMin;
      var url = ajaxTimesUrl + "?ajax=times"
        + "&name=" + encodeURIComponent(activityName)
        + "&minutes=" + encodeURIComponent(minutesForQuery)
        + "&date=" + encodeURIComponent(newDay)
        + "&variant=" + encodeURIComponent(variant);

      sel.disabled = true;
      fetch(url, {credentials: "same-origin"})
        .then(function(r){ return r.json(); })
        .then(function(data){
          sel.disabled = false;
          populate(filterPastIfToday(newDay, Array.isArray(data.times) ? data.times : []), newDay);
        })
        .catch(function(){
          sel.disabled = false;
          populate([], newDay);
        });
    }

    // שינוי תאריך → אם זה עדיין אותו יום מקורי של ההזמנה, חוזרים לרשימה המקורית
    // (שכוללת גם "פנויות עבורך" — הסלוטים של ההזמנה עצמה). אחרת שולפים שעות פנויות
    // לתאריך החדש מאותה נקודת קצה ששרת אשף ההזמנות (book_wizard) כבר חושף ל-?ajax=times,
    // עם אותו minutes "מנופח" בהפסקה שחושב פה בטופס (משך+15 אם משך>30) — בדיוק כמו
    // שה-server חישב עבור הרשימה של היום המקורי.
    //
    // בכוונה polling ולא addEventListener("change", ...): ה-datepicker המובנה של
    // האדמין (הלינק "בחירת תאריך" ליד השדה) קובע את value של השדה ישירות ב-JS בלי
    // לירות אירוע change/input — אז מאזין רגיל פשוט לא היה נקרא כשמשנים תאריך דרכו.
    var lastSeenDay = origDay;
    setInterval(function(){
      var newDay = (dateStart.value || "").trim();
      if (!newDay || newDay === lastSeenDay) return;
      lastSeenDay = newDay;
      onDateChanged(newDay);
    }, 400);
  });
})();
</script>

""")

@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    exclude = ("feedback_sms_sent_at", "feedback_token")
    actions = [delete_selected]
    form = BookingAdminForm
    list_display  = ("id", "activity", "start_dt", "end_dt",
                     "customer_name", "customer_phone", "status", "payment_ref", "total_price", "participants", "created_at",
                     "mark_paid_action")
    list_filter   = ("activity", "status","created_at", "start_dt")
    search_fields = ("customer_name", "customer_phone", "customer_email", "payment_ref")
    readonly_fields = ("total_price", "payment_method", "payment_ref", "status", "receipts_link")
    inlines = []

    @admin.display(description="קבלה")
    def receipts_link(self, obj):
        if not obj or not obj.pk:
            return "—"
        receipts = Receipt.objects.filter(Q(booking=obj) | Q(payment__booking=obj)).distinct().order_by("pk")
        if not receipts:
            return "אין קבלה משויכת להזמנה (הזמנות ישנות ששולמו ידנית אינן מקושרות)"
        return format_html_join(
            mark_safe("<br>"),
            '<a href="{}">קבלה {}</a> · ₪{}{} · <a href="{}">הורדת PDF</a>',
            (
                (reverse("admin:homePage_receipt_change", args=[r.pk]), r.receipt_number, r.amount,
                 " (מבוטלת)" if r.is_void else "", reverse("admin:homePage_receipt_download", args=[r.pk]))
                for r in receipts
            ),
        )

    def has_delete_permission(self, request, obj=None):
        return False

    @require_POST
    def hold_api(self, request):
        # מקבלים date,start_time,minutes (+variant/name אם תרצי)
        date_s = (request.POST.get("date") or "").strip()
        start_s = (request.POST.get("start_time") or "").strip()
        minutes_s = (request.POST.get("minutes") or "").strip()

        try:
            d = datetime.fromisoformat(date_s).date()
            t = datetime.strptime(start_s, "%H:%M").time()
            minutes_real = int(minutes_s)
        except Exception:
            return JsonResponse({"ok": False, "reason": "bad_params"}, status=400)

        start_dt = datetime.combine(d, t)

        # שימי לב: אנחנו תופסים גם buffer אם minutes>30 כמו במערכת שלך,
        # אבל רק אם יש בכלל סלוט אחרי המפגש (לא סוף היום - אז אין צורך בהפסקה)
        minutes_total = minutes_real
        if minutes_real > 30 and SiteSettings.load().booking_break_enabled:
            buffer_start_dt = start_dt + timedelta(minutes=minutes_real)
            if Appointment.objects.filter(date=d, time=buffer_start_dt.time()).exists():
                minutes_total = minutes_real + 15

        token = request.session.get("admin_hold_token")
        if not token:
            token = get_random_string(40)
            request.session["admin_hold_token"] = token
            request.session.modified = True

        res = try_hold_chain(
            token=token,
            user=request.user,
            date=d,
            start_dt=start_dt,
            minutes_total_for_hold=minutes_total,
            include_buffer_if_gt30=True,
            ttl_minutes=15,
        )
        if not res.ok:
            return JsonResponse({"ok": False, "reason": res.reason}, status=409)

        return JsonResponse({"ok": True, "token": token, "ttl": 15})

    @require_POST
    def release_hold_api(self, request):
        # מעדיפים טוקן מפורש מה-POST (למשל מהוויזארד) על פני זה שבסשן,
        # כדי לא לשחרר בטעות HOLD אחר לגמרי שרץ באותו סשן.
        token = (request.POST.get("token") or "").strip() or request.session.get("admin_hold_token")
        if token:
            release_hold(token)
        # לא חייבים למחוק מה-session, אבל עדיף:
        request.session.pop("admin_hold_token", None)
        return JsonResponse({"ok": True})

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            old = Booking.objects.get(pk=obj.pk)

            # ⬅️ כאן "שומרים את הישן" לזיכרון (משתנים מקומיים)
            old_start_dt = old.start_dt
            old_end_dt = old.end_dt

            new_start = form.cleaned_data.get("start_dt") or old.start_dt
            if new_start != old.start_dt:
                delta = old.end_dt - old.start_dt
                ok, err = self._move_booking(old, new_start)
                if not ok:
                    messages.error(request, err or "שגיאה בשינוי שעה.")
                    obj.start_dt, obj.end_dt = old.start_dt, old.end_dt
                else:
                    obj.start_dt = new_start
                    obj.end_dt = new_start + delta

                    # ⬅️ משתמשים בערכים הישנים כדי לשלוח “ישן/חדש”
                    try:
                        notify_time_change_booking(request, obj, old_start_dt, old_end_dt)
                    except Exception:
                        pass

        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        send_booking_deleted_email(obj)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            send_booking_deleted_email(obj)
        super().delete_queryset(request, queryset)

    def _move_booking(self, booking, new_start_dt):
        """
        מזיז את ההזמנה לזמן התחלה חדש:
        - בודק רצף סלוטים פנוי למשך הפעילות
        - אם משך>30 ד' מוסיף סלוט הפסקה של 15 ד' אחרי הפעילות (אם פנוי)
        - משחרר סלוטים ישנים ותופס חדשים
        """
        from django.db import transaction
        from datetime import timedelta

        minutes = int((booking.end_dt - booking.start_dt).total_seconds() // 60)
        day = new_start_dt.date()

        # כמה סלוטים (15 דק') נדרשים לפעילות
        slot_cnt = max(1, (minutes + 14) // 15)
        need_times = [(new_start_dt + timedelta(minutes=15 * i)).time() for i in range(slot_cnt)]
        paid = str(booking.status).strip().lower() in {"paid", "שולם"}

        try:
            with transaction.atomic():
                # מוודאים רצף פנוי
                appts = list(
                    Appointment.objects.select_for_update()
                    .filter(date=day, time__in=need_times).order_by("time")
                )
                if len(appts) != slot_cnt:
                    return False, "אין רצף סלוטים פנוי."

                for a in appts:
                    # מותר להשתמש בכל סלוט ששייך לאותה הזמנה (גם אם הוא הפסקה),
                    # אסור רק אם הוא שייך להזמנה אחרת.
                    if (a.is_booked or a.is_break) and a.booking_id != booking.id:
                        return False, "סלוט תפוס."

                # משחררים את הסלוטים הישנים של ההזמנה (כולל הפסקות)
                for a in Appointment.objects.select_for_update().filter(booking=booking):
                    a.booking = None
                    a.is_booked = False
                    a.is_paid = False
                    a.is_break = False
                    a.payment_reference = ""
                    # אם אצלך FK activity הוא nullable – אפשר גם לנקות:
                    try:
                        a.activity = None
                        upd = ["booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"]
                    except Exception:
                        upd = ["booking", "is_booked", "is_paid", "is_break", "payment_reference"]
                    # ואם יש M2M activities – לנקות:
                    if hasattr(a, "activities"):
                        a.save(update_fields=upd)  # לשמור לפני clear על ה-M2M
                        a.activities.clear()
                        continue

                    a.save(update_fields=upd)

                # תופסים את הסלוטים החדשים
                for a in appts:
                    a.booking = booking
                    a.is_booked = True
                    a.is_paid = paid
                    a.is_break = False
                    a.payment_reference = booking.payment_ref or ""
                    if a.activity_id != booking.activity_id:
                        a.activity = booking.activity
                    a.save(
                        update_fields=["booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"])
                    if hasattr(a, "activities"):
                        a.activities.add(booking.activity)

                # הפסקה של 15 ד' אחרי פעילות אם משך>30 (רק אם פנוי, ורק אם ההפסקה מופעלת בהגדרות האתר)
                if minutes > 30 and SiteSettings.load().booking_break_enabled:
                    buf_time = (new_start_dt + timedelta(minutes=15 * slot_cnt)).time()
                    extra = Appointment.objects.select_for_update().filter(date=day, time=buf_time).first()
                    if extra and not (extra.is_booked and extra.booking_id != booking.id):
                        extra.booking = booking
                        extra.is_booked = True
                        extra.is_break = True
                        extra.is_paid = False
                        extra.payment_reference = booking.payment_ref or ""
                        if extra.activity_id != booking.activity_id:
                            extra.activity = booking.activity
                        extra.save(update_fields=["booking", "is_booked", "is_break", "is_paid", "payment_reference",
                                                  "activity"])

                # עדכון זמני ההזמנה עצמם
                booking.start_dt = new_start_dt
                booking.end_dt = new_start_dt + timedelta(minutes=minutes)
                booking.save(update_fields=["start_dt", "end_dt"])

            return True, None
        except Exception as e:
            return False, f"שגיאה: {e}"

    def has_add_permission(self, request):
        from .middleware import is_read_only_accountant
        return not is_read_only_accountant(request.user)

    def add_view(self, request, form_url="", extra_context=None):
        return redirect(reverse("admin:homePage_appointment_book"))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        booking = self.get_object(request, object_id)
        if booking and str(booking.status).strip().lower() not in {"paid", "שולם"}:
            extra_context["mark_paid_url"] = reverse("admin:homePage_booking_mark_paid", args=[booking.id])
        return super().change_view(request, object_id, form_url, extra_context=extra_context)

    def get_urls(self):
        urls = super().get_urls()
        extra = [
            # טופס הוויזארד + AJAX לזמני התחלה (אותו URL, עם ?ajax=times)
            path("book/", self.admin_site.admin_view(self.book_wizard), name="homePage_appointment_book"),
            path("pay/", self.admin_site.admin_view(admin_pay_stub), name="homePage_admin_pay_stub"),
            path("hold/", self.admin_site.admin_view(self.hold_api), name="homePage_appointment_hold"),
            path("hold/release/", self.admin_site.admin_view(self.release_hold_api), name="homePage_appointment_hold_release"),
            path("<int:booking_id>/mark-paid/", self.admin_site.admin_view(self.mark_paid_view), name="homePage_booking_mark_paid"),
        ]
        return extra + urls

    def mark_paid_action(self, obj):
        if str(obj.status).strip().lower() in {"paid", "שולם"}:
            return "—"
        url = reverse("admin:homePage_booking_mark_paid", args=[obj.id])
        return format_html('<a class="button" href="{}">סמן כשולם</a>', url)
    mark_paid_action.short_description = "תשלום ידני"

    def mark_paid_view(self, request, booking_id):
        """
        הזמנה שנוצרה כ"ללא תשלום" ושולם עליה בפועל בדיעבד (מזומן/ביט/פייבוקס/העברה):
        מסמנים כשולם, מנפיקים קבלה אמיתית, ושולחים ללקוח רק את הקבלה במייל - בלי לחזור
        ולשלוח שוב את מייל/SMS פרטי ההזמנה שכבר נשלחו כשההזמנה נוצרה.
        """
        booking = get_object_or_404(Booking, pk=booking_id)
        if str(booking.status).strip().lower() in {"paid", "שולם"}:
            messages.info(request, "ההזמנה כבר מסומנת כשולם.")
            return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

        if request.method == "POST":
            payment_method = (request.POST.get("payment_method") or "").strip().lower()
            if payment_method not in {"cash", "bit", "paybox", "bank_transfer"}:
                messages.error(request, "יש לבחור איך שולם.")
                return redirect(reverse("admin:homePage_booking_mark_paid", args=[booking.id]))

            # "כבר קיבל/ה קבלה" - מעדכנים רק את סטטוס ההזמנה, בלי להנפיק/לשלוח קבלה חדשה
            no_receipt = str(request.POST.get("no_receipt", "")).lower() in {"1", "true", "on", "yes"}

            receipt = None
            try:
                with transaction.atomic():
                    if not no_receipt:
                        receipt = create_manual_receipt(
                            customer_name=booking.customer_name,
                            customer_email=booking.customer_email,
                            items=[{"description": booking.activity.name, "amount": str(booking.total_price or 0)}],
                            payment_method=payment_method,
                            created_by=request.user,
                            booking=booking,
                        )
                    booking.status = "paid"
                    booking.payment_method = payment_method
                    booking.save(update_fields=["status", "payment_method"])
                    Appointment.objects.filter(booking=booking).update(is_paid=True)
            except ValueError as e:
                messages.error(request, str(e))
                return redirect(reverse("admin:homePage_booking_mark_paid", args=[booking.id]))
            except Exception as e:
                messages.error(request, f"שגיאה בסימון ההזמנה כשולם: {e}")
                return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

            if no_receipt:
                messages.success(request, f"הזמנה #{booking.id} סומנה כשולם (בלי הנפקת קבלה - הלקוח כבר קיבל קבלה).")
                return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

            sent = send_manual_receipt_email(receipt)
            download_url = reverse("admin:homePage_receipt_download", args=[receipt.pk])
            if sent:
                msg = (f'הזמנה #{booking.id} סומנה כשולם. קבלה {receipt.receipt_number} נשלחה במייל ל-{booking.customer_email}. '
                       f'<a href="{download_url}">הורדת PDF</a>')
                messages.success(request, mark_safe(msg))
            else:
                msg = (f'הזמנה #{booking.id} סומנה כשולם, אך שליחת מייל הקבלה נכשלה. '
                       f'<a href="{download_url}">הורדת PDF</a> כדי לשלוח ידנית.')
                messages.warning(request, mark_safe(msg))
            return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

        ctx = {
            "opts": self.model._meta,
            "booking": booking,
            "payment_methods": [("cash", "מזומן"), ("bit", "ביט"), ("paybox", "פייבוקס"), ("bank_transfer", "העברה בנקאית")],
            "show_no_receipt_checkbox": SiteSettings.load().show_no_receipt_checkbox,
        }
        return TemplateResponse(request, "admin/homePage/booking_mark_paid.html", ctx)

    def book_wizard(self, request):
        """
        GET (ללא ajax): מציג את טופס יצירת ההזמנה הידנית.
        GET (?ajax=times): מחזיר JSON של שעות התחלה פנויות לתאריך/אורך/פעילות.
        GET (?ajax=quote): מחזיר הצעת מחיר לפי variant מתאים.
        POST: יוצר הזמנה, תופס סלוטים, נותן payment_ref ייחודי, מחשב מחיר ושולח מייל.
        """
        HIDE_RE = re.compile(r'^\s*שיעורי\s*רכיבה\s*/\s*טיפולית\s*$', re.U)
        # ---- AJAX: האם הלקוח כבר אישר פרסום ושיווק ----
        if request.method == "GET" and request.GET.get("ajax") == "marketing_exists":
            sid = normalize_phone_il(request.GET.get("phone") or "")
            exists = bool(sid) and MarketingConsent.objects.filter(subject_id=sid).exists()
            return JsonResponse({"exists": exists})

        # ---- AJAX: זמני התחלה פנויות ----
        if request.method == "GET" and request.GET.get("ajax") == "times":
            name = (request.GET.get("name") or "").strip()
            minutes_s = (request.GET.get("minutes") or "").strip()
            date_s = (request.GET.get("date") or "").strip()
            variant = (request.GET.get("variant") or "").strip().lower()  # 'day'|'night'|'sunrise'|''

            try:
                minutes = int(minutes_s)
            except ValueError:
                return JsonResponse({"times": []})
            try:
                picked_date = datetime.fromisoformat(date_s).date()
            except Exception:
                return JsonResponse({"times": []})

            if not (name and minutes and picked_date):
                return JsonResponse({"times": []})

            v = variant if (name == "רכיבה זוגית" and variant in ("day", "night", "sunrise")) else None
            times = find_free_start_times(picked_date, minutes, name, variant=v)
            return JsonResponse({"times": times})

        # ---- AJAX: הצעת מחיר ----
        elif request.method == "GET" and request.GET.get("ajax") == "quote":

            name = (request.GET.get("name") or "").strip()
            minutes = int((request.GET.get("minutes") or "0").strip() or 0)
            variant = (request.GET.get("variant") or "").strip().lower()
            participants = int((request.GET.get("participants") or "1").strip() or 1)

            if not (name and minutes > 0 and participants > 0):
                return JsonResponse({"ok": False, "reason": "bad_params"})

            # בחירת Activity מדויקת לפי variant ו-activity_type
            def _qs_for_couple_day():
                # "יום" = activity_type ריק/None/לא מכיל לילה/זריחה/שקיעה
                return Q(activity_type__isnull=True) | Q(activity_type__exact="") | (
                    ~Q(activity_type__icontains="night")
                    & ~Q(activity_type__icontains="לילה")
                    & ~Q(activity_type__icontains="sunrise")
                    & ~Q(activity_type__icontains="זריחה")
                    & ~Q(activity_type__icontains="שקיעה")
                    & ~Q(activity_type__icontains="sunset")
                    & ~Q(activity_type__icontains="picnic")
                    & ~Q(activity_type__icontains="פיקניק")
                )

            if name == "רכיבה זוגית":
                qs = Activity.objects.filter(name="רכיבה זוגית", duration_minutes=minutes)
                if variant == "night":
                    qs = qs.filter(Q(activity_type__icontains="night") | Q(activity_type__icontains="לילה"))
                elif variant in ("sunrise", "sunset"):
                    qs = qs.filter(
                        Q(activity_type__icontains="sunrise")
                        | Q(activity_type__icontains="זריחה")
                        | Q(activity_type__icontains="שקיעה")
                        | Q(activity_type__icontains="sunset")
                    )
                else:  # day
                    qs = qs.filter(_qs_for_couple_day())
                act = qs.first() or Activity.objects.filter(name=name, duration_minutes=minutes).first()
            else:
                act = Activity.objects.filter(name=name, duration_minutes=minutes).first()

            if not act or act.price is None:
                return JsonResponse({"ok": False, "reason": "no_price"})

            unit = Decimal(act.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            # כמו ב-POST: בזוגית/כרכרה המחיר הוא פר-הזמנה (לא כפול משתתפים)
            if act.name == "טיול כרכרה":
                total = unit
                breakdown = ""
            else:
                total = (unit * Decimal(participants)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                breakdown = f"{participants}×{_fmt_ils(unit)}"

            t = (act.activity_type or "").strip().lower() if act else ""
            allow_wine = ("picnic" in t)
            return JsonResponse({
                "ok": True,
                "unit": str(unit),
                "participants": participants,
                "total": str(total),
                "total_display": _fmt_ils(total),
                "breakdown_display": breakdown,
                "allow_wine": allow_wine,
            })

        # ---- AJAX: HOLD זמני של תור ----
        elif request.method == "GET" and request.GET.get("ajax") == "hold":


            name = (request.GET.get("name") or "").strip()
            minutes = int((request.GET.get("minutes") or "0").strip() or 0)
            date_s = (request.GET.get("date") or "").strip()
            start_s = (request.GET.get("start_time") or "").strip()

            if not (name and minutes and date_s and start_s):
                return JsonResponse({"ok": False, "msg": "חסרים נתונים."})

            try:
                d = datetime.fromisoformat(date_s).date()
                t = datetime.strptime(start_s, "%H:%M").time()
            except Exception:
                return JsonResponse({"ok": False, "msg": "תאריך/שעה לא תקינים."})

            start_dt = datetime.combine(d, t)
            slot_count = max(1, (minutes + 14) // 15)
            times_needed = [
                (start_dt + timedelta(minutes=15 * i)).time()
                for i in range(slot_count)
            ]

            now = timezone.now()
            hold_token = str(uuid.uuid4())
            hold_until = now + timedelta(minutes=10)  # נעילה ל־10 דקות

            with transaction.atomic():

                qs = Appointment.objects.select_for_update().filter(
                    date=d,
                    time__in=times_needed
                )

                # בדיקה אם אחד הסלוטים כבר תפוס או מוחזק
                conflict = qs.filter(
                    Q(is_booked=True) |
                    (Q(hold_until__isnull=False) & Q(hold_until__gt=now))
                ).exists()

                if conflict:
                    return JsonResponse({
                        "ok": False,
                        "msg": "התור נתפס הרגע. בחרי שעה אחרת."
                    })

                # נעילה זמנית
                qs.update(
                    hold_until=hold_until,
                    hold_token=hold_token,
                    hold_created_at=now
                )

            return JsonResponse({
                "ok": True,
                "token": hold_token
            })

        # ---- GET רגיל: תצוגת הוויזארד ----
        elif request.method == "GET":
            all_names = distinct_activity_names()
            names = [n for n in all_names if not HIDE_RE.match((n or "").strip())]

            durations_map = {n: durations_for_name(n) for n in names}

            # בנייה חסינה של אורכי "רכיבה זוגית" לפי activity_type בפועל
            couple_qs = Activity.objects.filter(name="רכיבה זוגית").values("duration_minutes", "activity_type")
            couple_day, couple_night, couple_sunrise, couple_picnic = set(), set(), set(), set()

            for row in couple_qs:
                m = int(row["duration_minutes"] or 0)
                t = (row["activity_type"] or "").strip().lower()

                if not m:
                    continue

                if ("night" in t) or ("לילה" in t):
                    couple_night.add(m)

                elif ("sunrise" in t) or ("זריחה" in t) or ("שקיעה" in t) or ("sunset" in t):
                    couple_sunrise.add(m)

                elif ("picnic" in t) or ("פיקניק" in t):
                    couple_picnic.add(m)

                else:
                    couple_day.add(m)

            fallback_all = set(durations_map.get("רכיבה זוגית", []))
            if not couple_day:
                couple_day = set(fallback_all)

            durations_couple = {
                "day": sorted(couple_day),
                "night": sorted(couple_night),
                "sunrise": sorted(couple_sunrise),
                "picnic": sorted(couple_picnic),
            }

            ctx = {
                "opts": self.model._meta,
                "media": self.media,
                "app_label": self.model._meta.app_label,
                "activity_names": names,
                "durations_map_json": json.dumps(durations_map, ensure_ascii=False),
                "durations_couple_json": json.dumps(durations_couple, ensure_ascii=False),
                "today": timezone.localdate().isoformat(),
                "ajax_times_url": reverse("admin:homePage_appointment_book"),
                "hold_release_url": reverse("admin:homePage_appointment_hold_release"),
                "show_no_notify_checkbox": SiteSettings.load().show_no_notify_checkbox,
            }
            return TemplateResponse(
                request,
                "admin/homePage/appointment_book_wizard.html",
                ctx,
            )

        # ---- POST: יצירה אמיתית של הזמנה ----

        name = (request.POST.get("activity_name") or "").strip()
        activity_id = (request.POST.get("activity_id") or "").strip()
        minutes = int(request.POST.get("duration_minutes") or 0)
        date_str = (request.POST.get("date") or "").strip()
        start_str = (request.POST.get("start_time") or "").strip()
        participants = max(1, int(request.POST.get("participants") or 1))
        payment_mode = (request.POST.get("payment_mode") or "checkout").strip().lower()
        if payment_mode not in {"checkout", "paid", "none"}:
            payment_mode = "checkout"
        skip_payment = (payment_mode == "none")
        paid_manually = (payment_mode == "paid")
        manual_payment_method = (request.POST.get("payment_method") or "").strip().lower()
        if paid_manually and manual_payment_method not in {"cash", "bit", "paybox", "bank_transfer"}:
            messages.error(request, "יש לבחור איך שולם.")
            return redirect(reverse("admin:homePage_appointment_book"))
        # מדלג על שליחת קבלה/מייל/SMS ("ללא שליחת מייל, SMS וללא קבלה" בטופס) - שימושי
        # למשל ליבוא הזמנות ישנות, אבל זה פיצ'ר קבוע ולא זמני.
        silent_import = str(request.POST.get("silent_import", "")).lower() in {"1", "true", "on", "yes"}

        # פרטי הלקוח
        first_name = (request.POST.get("first_name") or "").strip()
        last_name = (request.POST.get("last_name") or "").strip()
        phone = (request.POST.get("phone") or "").strip()
        email = (request.POST.get("email") or "").strip()
        couple_variant = (request.POST.get("couple_variant") or "").strip().lower()  # 'day'|'night'|'sunrise'

        # אישור פרסום ושיווק - אותה רשומה כמו בטופס האתר (payment.py)
        if request.POST.get("marketing_optin") and phone:
            MarketingConsent.objects.get_or_create(
                subject_id=normalize_phone_il(phone),
                defaults={
                    "version": getattr(settings, "MARKETING_VERSION", "1.0"),
                    "full_name": f"{first_name} {last_name}".strip(),
                    "customer_email": email.lower(),
                    "ip": request.META.get("REMOTE_ADDR"),
                    "user_agent": (request.META.get("HTTP_USER_AGENT", "") or "")[:255],
                },
            )

        # סכום ידני (אופציונלי)
        manual_total_s = (request.POST.get("manual_total") or "").strip()
        manual_total = None

        if name == "רכיבה זוגית":
            participants = 2

        try:
            minutes_override = int(request.POST.get("duration_override") or 0)
        except ValueError:
            minutes_override = 0
        if minutes_override > 0:
            minutes = minutes_override

        try:
            if manual_total_s != "":
                manual_total = Decimal(manual_total_s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if manual_total < 0:
                    manual_total = None
        except Exception:
            manual_total = None

        # שדות מיוחדים
        wine = (request.POST.get("wine") or "").strip().lower()
        if wine not in ("white", "red", "none", ""):
            wine = ""
        horse_color = (request.POST.get("horse_color") or "").strip().lower()

        if not (name and minutes and date_str and start_str and first_name and last_name and phone and email):
            messages.error(request, "חסרים שדות חובה.")
            return redirect(reverse("admin:homePage_appointment_book"))

        if name == "צילומים" and not horse_color:
            messages.error(request, "בחרי צבע סוס לצילומים.")
            return redirect(reverse("admin:homePage_appointment_book"))

        # בחירת Activity לפי variant ו-activity_type (כמו ב-quote)
        def _qs_for_couple_day():
            return Q(activity_type__isnull=True) | Q(activity_type__exact="") | (
                ~Q(activity_type__icontains="night")
                & ~Q(activity_type__icontains="לילה")
                & ~Q(activity_type__icontains="sunrise")
                & ~Q(activity_type__icontains="זריחה")
                & ~Q(activity_type__icontains="שקיעה")
                & ~Q(activity_type__icontains="sunset")
                & ~Q(activity_type__icontains="picnic")
                & ~Q(activity_type__icontains="פיקניק")
            )

        if name == "רכיבה זוגית":
            base_qs = Activity.objects.filter(name="רכיבה זוגית")
            if couple_variant == "night":
              base_qs = base_qs.filter(Q(activity_type__icontains="night") | Q(activity_type__icontains="לילה"))

            elif couple_variant in ("sunrise", "sunset"):
              base_qs = base_qs.filter(
                Q(activity_type__icontains="sunrise")
                | Q(activity_type__icontains="זריחה")
                | Q(activity_type__icontains="שקיעה")
                | Q(activity_type__icontains="sunset")
              )

            elif couple_variant == "picnic":
              base_qs = base_qs.filter(Q(activity_type__icontains="picnic") | Q(activity_type__icontains="פיקניק"))

            else:  # day
              base_qs = base_qs.filter(_qs_for_couple_day())

            # נסה התאמה מלאה (שם+משך), ואם אין — קח פעילות בסיסית לאותו variant
            activity = (
                base_qs.filter(duration_minutes=minutes).order_by("id").first()
                or base_qs.order_by("duration_minutes", "id").first()
            )
        else:
            base_qs = Activity.objects.filter(name=name)
            activity = (
                base_qs.filter(duration_minutes=minutes).order_by("id").first()
                or base_qs.order_by("duration_minutes", "id").first()
            )

        if not activity:
            messages.error(request, "לא נמצאה פעילות מתאימה למשך/סוג שנבחר.")
            return redirect(reverse("admin:homePage_appointment_book"))

        # פרסינג של תאריך/שעה
        try:
            d = datetime.fromisoformat(date_str).date()
            t = datetime.strptime(start_str, "%H:%M").time()
        except Exception:
            messages.error(request, "תאריך/שעה לא תקינים.")
            return redirect(reverse("admin:homePage_appointment_book"))

        start_dt = datetime.combine(d, t)
        slot_count = max(1, (minutes + 14) // 15)
        times_needed = [(start_dt + timedelta(minutes=15 * i)).time() for i in range(slot_count)]

        # הבחירה עצמה לא תופסת/נועלת את הסלוט (בכוונה - כדי שמילוי הטופס לא יחסום
        # לקוחות באתר). הבדיקה שהסלוט עדיין פנוי נעשית רק כאן, ברגע השליחה בפועל.
        hold_token = (request.POST.get("hold_token") or "").strip()

        with transaction.atomic():
            now = timezone.now()

            qs = Appointment.objects.select_for_update().filter(
                date=d,
                time__in=times_needed,
            )

            # חייבים שכל הסלוטים קיימים
            if qs.count() != len(times_needed):
                messages.error(request, "אין רצף סלוטים פנוי.")
                return redirect(reverse("admin:homePage_appointment_book"))

            # חייבים שכל הסלוטים יהיו פנויים: לא תפוסים, ולא מוחזקים כרגע (HOLD) ע"י לקוח באתר
            bad = qs.filter(
                Q(is_booked=True) |
                (Q(hold_until__isnull=False) & Q(hold_until__gt=now))
            ).exists()

            if bad:
                messages.error(request, "התור נתפס/מוחזק כרגע. בחרי שעה אחרת.")
                return redirect(reverse("admin:homePage_appointment_book"))

        t = (activity.activity_type or "").strip().lower()
        allow_wine = ("picnic" in t)

        if not allow_wine:
            wine = ""

        # יצירה ותפיסה אטומית
        # --- במקום כל ה-with transaction.atomic() והיצירה בפועל ---

        # טקסט פרטים (כמו שהיה)
        details_txt = ""
        if allow_wine and wine:
            details_txt = "יין: " + {"white": "יין לבן", "red": "יין אדום", "none": "בלי יין"}.get(wine, "")
        if name == "צילומים" and horse_color:
            color_map = {"white": "סוס לבן", "brown": "סוס חום"}
            details_txt = (
                              details_txt + " | " if details_txt else "") + f"צבע סוס: {color_map.get(horse_color, horse_color)}"

        # חישוב מחיר (כמו שהיה אצלך)
        unit_price = activity.price
        total_price = None
        if unit_price is not None:
            if activity.name in ("טיול כרכרה", "רכיבה זוגית"):
                total_price = unit_price
            else:
                total_price = unit_price * max(1, participants)
        if manual_total is not None:
            total_price = manual_total

        # --- מסלולים ללא PayPlus: "שולם ידנית" (עם קבלה) או "ללא תשלום" - יצירה ישירה ללא draft/pay ---
        if skip_payment or paid_manually:
            from homePage.services.admin_booking import _gen_unique_mz_ref
            try:
                with transaction.atomic():
                    qs_lock = Appointment.objects.select_for_update().filter(
                        date=d, time__in=times_needed
                    )
                    now = timezone.now()
                    if qs_lock.filter(
                        Q(is_booked=True) |
                        (Q(hold_until__isnull=False) & Q(hold_until__gt=now))
                    ).exists():
                        messages.error(request, "התור נתפס/מוחזק כרגע. בחרי שעה אחרת.")
                        return redirect(reverse("admin:homePage_appointment_book"))
                    ref = _gen_unique_mz_ref()
                    booking = Booking.objects.create(
                        activity=activity,
                        customer_name=f"{first_name} {last_name}".strip(),
                        customer_phone=phone,
                        customer_email=email,
                        participants=participants,
                        total_price=total_price,
                        payment_method=manual_payment_method if paid_manually else "admin",
                        payment_ref=ref,
                        status="paid" if paid_manually else "pending",
                        start_dt=start_dt,
                        end_dt=start_dt + timedelta(minutes=minutes),
                        details=details_txt or ("נקבע באדמין – שולם ידנית" if paid_manually else "נקבע באדמין – ללא תשלום"),
                    )
                    for a in qs_lock:
                        a.booking = booking
                        a.is_booked = True
                        a.is_paid = paid_manually
                        a.is_break = False
                        a.hold_token = None
                        a.hold_until = None
                        a.hold_by = None
                        a.payment_reference = ref
                        if a.activity_id != activity.id:
                            a.activity = activity
                        a.save(update_fields=[
                            "booking", "is_booked", "is_paid", "is_break",
                            "hold_token", "hold_until", "hold_by",
                            "payment_reference", "activity",
                        ])
                        if hasattr(a, "activities"):
                            a.activities.add(activity)

                    # הפסקת buffer אם >30 דק' (ורק אם ההפסקה מופעלת בהגדרות האתר)
                    if minutes > 30 and SiteSettings.load().booking_break_enabled:
                        extra_start = start_dt + timedelta(minutes=15 * slot_count)
                        extra = Appointment.objects.select_for_update().filter(
                            date=d, time=extra_start.time(), is_booked=False, is_break=False
                        ).first()
                        if extra:
                            extra.booking = booking
                            extra.is_booked = True
                            extra.is_paid = False
                            extra.is_break = True
                            extra.hold_token = None
                            extra.hold_until = None
                            extra.hold_by = None
                            extra.payment_reference = ref
                            if extra.activity_id != activity.id:
                                extra.activity = activity
                            extra.save(update_fields=[
                                "booking", "is_booked", "is_paid", "is_break",
                                "hold_token", "hold_until", "hold_by",
                                "payment_reference", "activity",
                            ])

            except Exception as e:
                messages.error(request, f"שגיאה ביצירת הזמנה: {e}")
                return redirect(reverse("admin:homePage_appointment_book"))

            # "שולם ידנית" - מייצרים קבלה אמיתית (מספר רץ, לא ניתנת למחיקה/עריכה),
            # אלא אם סומן "ללא שליחת מייל, SMS וללא קבלה" (silent_import)
            receipt = None
            if paid_manually and not silent_import:
                try:
                    receipt = create_manual_receipt(
                        customer_name=booking.customer_name,
                        customer_email=booking.customer_email,
                        items=[{"description": activity.name, "amount": str(total_price or 0)}],
                        payment_method=manual_payment_method,
                        created_by=request.user,
                        booking=booking,
                    )
                except Exception as e:
                    messages.warning(
                        request,
                        f"ההזמנה #{booking.id} נוצרה ושולמה, אך יצירת הקבלה נכשלה ({e}). "
                        "אפשר ליצור קבלה ידנית ממסך הקבלות.",
                    )

            if not silent_import:
                try:
                    agorot = int(Decimal(booking.total_price or 0) * 100)
                    payment_like = SimpleNamespace(
                        email=booking.customer_email,
                        customer_name=booking.customer_name,
                        amount_agorot=agorot,
                        charge_id=booking.payment_ref,
                    )
                    send_booking_email(payment_like, booking, receipt=receipt, paid=paid_manually)
                    if getattr(settings, "SEND_SMS", False) and (booking.customer_phone or "").strip():
                        sms_text = format_booking_sms(payment_like, booking)
                        try:
                            send_sms_via_ntfy(booking.customer_phone, sms_text)
                        except Exception:
                            pass
                except Exception:
                    pass

            # נקה hold מה-session
            request.session.pop("admin_hold_token", None)
            if paid_manually:
                if silent_import:
                    messages.success(request, f"הזמנה #{booking.id} נוצרה ושולמה (ללא שליחת מייל/SMS וללא קבלה). אסמכתא: {ref}")
                elif receipt:
                    messages.success(request, f"הזמנה #{booking.id} נוצרה ושולמה. אסמכתא: {ref}. קבלה: {receipt.receipt_number}")
                else:
                    messages.success(request, f"הזמנה #{booking.id} נוצרה ושולמה. אסמכתא: {ref}")
            else:
                messages.success(request, f"הזמנה #{booking.id} נוצרה (ללא תשלום). אסמכתא: {ref}")
            return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

        # שומר טיוטה ב-session
        draft = {
            "activity_id": activity.id,
            "minutes": minutes,
            "date": d.isoformat(),
            "start": start_dt.strftime("%H:%M:%S"),
            "participants": participants,
            "customer": {
                "first_name": first_name,
                "last_name": last_name,
                "phone": phone,
                "email": email,
            },
            "details": details_txt or "נקבע באדמין",
            "total_price": str(total_price) if total_price is not None else None,
            "manual_total": str(manual_total) if manual_total is not None else None,
            "couple_variant": couple_variant,
            "wine": wine,
            "horse_color": horse_color,
            "hold_token": hold_token,
        }
        request.session["booking_draft"] = draft
        request.session.modified = True

        messages.success(request, "פרטי ההזמנה מוכנים. המשיכי לתשלום.")
        return redirect(f"{reverse('admin:homePage_admin_pay_stub')}?kind=draft")

    def book_times(self, request):
        """AJAX: מחזיר שעות התחלה פנויות לפי שם פעילות/אורך/תאריך."""
        name = (request.GET.get("name") or "").strip()
        minutes = int(request.GET.get("minutes") or 0)
        date_str = (request.GET.get("date") or "").strip()

        if not (name and minutes and date_str):
            return JsonResponse({"times": []})

        try:
            chosen_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except Exception:
            return JsonResponse({"times": []})

        times = find_free_start_times(chosen_date, minutes, name)
        return JsonResponse({"times": times})

    def ajax_start_times(self, request):
        name = request.GET.get("name", "")
        minutes = int(request.GET.get("minutes") or 0)
        date_str = request.GET.get("date") or ""
        try:
            chosen_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except Exception:
            return JsonResponse({"times": []})
        return JsonResponse({"times": find_free_start_times(chosen_date, minutes, name)})

    # --- אופציונלי אם ה-template קורא ב-AJAX ---
    def ajax_durations(self, request):
        name = request.GET.get("name", "")
        return JsonResponse({"durations": durations_for_name(name)})

    @admin.action(description="צור הזמנה מרצף החל מהסלוט")
    def action_create_booking_from_slot(self, request, queryset):
        # נדרש סלוט פתיחה יחיד
        if queryset.count() != 1:
            self.message_user(request, "בחרי סלוט התחלה אחד בלבד.", level=messages.ERROR)
            return

        base_slot: Appointment = queryset.first()

        # פרמטרים מהטופס
        try:
            duration = int(request.POST.get("duration_minutes") or 60)
            participants = int(request.POST.get("participants") or 1)
        except ValueError:
            self.message_user(request, "משך/משתתפים לא תקינים.", level=messages.ERROR)
            return

        activity_id = request.POST.get("activity") or None
        activity = Activity.objects.filter(pk=activity_id).first() if activity_id else None
        capture_buffer = bool(request.POST.get("capture_buffer")) and SiteSettings.load().booking_break_enabled
        mark_paid = str(request.POST.get("mark_paid", "")).lower() in {"1", "true", "on", "yes"}
        skip_payment = str(request.POST.get("skip_payment", "")).lower() in {"1", "true", "on", "yes"}

        # אם לא נבחרה פעילות – ננסה מהסלוט עצמו/ה־M2M
        if not activity:
            activity = getattr(base_slot, "activity", None)
            if not activity and hasattr(base_slot, "activities"):
                activity = base_slot.activities.first()
        if not activity:
            self.message_user(request, "לא נמצאה פעילות מתאימה לסלוט.", level=messages.ERROR)
            return

        # --- מסלול ללא תשלום כלל: יצירה מיידית, ללא redirect לדף סליקה ---
        if skip_payment:
            try:
                from homePage.services.admin_booking import _gen_unique_mz_ref
                with transaction.atomic():
                    base = Appointment.objects.select_for_update().get(pk=base_slot.pk)
                    if base.is_booked or base.is_break:
                        raise ValueError("סלוט ההתחלה תפוס או מסומן כהפסקה.")

                    start_dt = datetime.combine(base.date, base.time)
                    slot_count = max(1, (duration + 14) // 15)
                    times_needed = [(start_dt + timedelta(minutes=15 * i)).time() for i in range(slot_count)]

                    appts = list(
                        Appointment.objects.select_for_update().filter(
                            date=base.date, time__in=times_needed, is_booked=False, is_break=False
                        ).order_by("time")
                    )
                    if len(appts) != slot_count:
                        raise ValueError("אין רצף סלוטים פנוי לכל המשך שנבחר.")

                    ref = _gen_unique_mz_ref()

                    booking = Booking.objects.create(
                        activity=activity,
                        customer_name=(base.customer_name or "").strip(),
                        customer_phone=(base.customer_phone or "").strip(),
                        customer_email="",
                        participants=max(1, participants),
                        total_price=None,
                        payment_method="admin",
                        payment_ref=ref,
                        status="pending",
                        start_dt=start_dt,
                        end_dt=start_dt + timedelta(minutes=duration),
                        details="נקבע באדמין – ללא תשלום",
                    )

                    for a in appts:
                        a.booking = booking
                        a.is_booked = True
                        a.is_paid = False
                        a.is_break = False
                        a.payment_reference = ref
                        if a.activity_id != activity.id:
                            a.activity = activity
                        a.save(update_fields=[
                            "booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"
                        ])
                        if hasattr(a, "activities"):
                            a.activities.add(activity)

                    if capture_buffer and duration > 30:
                        extra_start = start_dt + timedelta(minutes=15 * slot_count)
                        extra = Appointment.objects.select_for_update().filter(
                            date=base.date, time=extra_start.time(), is_booked=False, is_break=False
                        ).first()
                        if extra:
                            extra.booking = booking
                            extra.is_booked = True
                            extra.is_paid = False
                            extra.is_break = True
                            extra.payment_reference = ref
                            if extra.activity_id != activity.id:
                                extra.activity = activity
                            extra.save(update_fields=[
                                "booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"
                            ])

                    # חישוב מחיר
                    minutes_len = int((booking.end_dt - booking.start_dt).total_seconds() // 60)
                    unit_price = (
                        Activity.objects
                        .filter(name=booking.activity.name, duration_minutes=minutes_len)
                        .exclude(price__isnull=True)
                        .values_list("price", flat=True)
                        .first()
                    ) or booking.activity.price
                    if unit_price is not None:
                        total_price = (
                            unit_price if booking.activity.name in ("טיול כרכרה", "רכיבה זוגית")
                            else unit_price * max(1, booking.participants)
                        )
                        booking.total_price = total_price
                        booking.save(update_fields=["total_price"])

            except Exception as e:
                self.message_user(request, f"שגיאה: {e}", level=messages.ERROR)
                return

            self.message_user(
                request,
                f"הזמנה #{booking.id} נוצרה (ללא תשלום). אסמכתא: {booking.payment_ref}",
                level=messages.SUCCESS,
            )
            return redirect(reverse("admin:homePage_booking_change", args=[booking.id]))

        # האם לדחות יצירה/תפיסה עד מסך התשלום?
        # דוחים אם: (א) הפעילות טיפולית/שיעור   או   (ב) המשתמש לא סימן mark_paid
        defer_now = _defer_capture_for_activity(activity) or (not mark_paid)

        if defer_now:
            # --- מצב טיוטה בלבד: לא נוצרת רשומה בבסיס הנתונים, לא נתפסים סלוטים ---
            unit_price = getattr(activity, "price", None)
            total_price = None
            if unit_price is not None:
                if activity.name in ("טיול כרכרה", "רכיבה זוגית"):
                    total_price = unit_price
                else:
                    total_price = unit_price * max(1, participants)

            start_dt = datetime.combine(base_slot.date, base_slot.time)

            # פיצול שם הלקוח מהסלוט אם יש
            full_name = (base_slot.customer_name or "").strip()
            fn, ln = (full_name.split(" ", 1) + [""])[:2]

            draft = {
                "activity_id": activity.id,
                "minutes": duration,
                "date": base_slot.date.isoformat(),
                "start": start_dt.strftime("%H:%M:%S"),
                "participants": max(1, participants),
                "customer": {
                    "first_name": fn,
                    "last_name": ln,
                    "phone": (base_slot.customer_phone or "").strip(),
                    "email": "",
                },
                "details": "נקבע באדמין",
                "total_price": str(total_price) if total_price is not None else None,
                "manual_total": None,
                "couple_variant": "",
                "wine": "",
                "horse_color": "",
            }
            request.session["booking_draft"] = draft
            request.session.modified = True

            self.message_user(
                request,
                "נוצרה טיוטה בלבד. לא נוצרה הזמנה בבסיס הנתונים והסלוטים לא נתפסו. המשיכי לתשלום.",
                level=messages.SUCCESS,
            )
            return redirect(f"{reverse('admin:homePage_admin_pay_stub')}?kind=draft")

        # --- מסלול מיידי (למי שאינו טיפולית/שיעור ובמקרה שסומן mark_paid) ---
        try:
            with transaction.atomic():
                base = Appointment.objects.select_for_update().get(pk=base_slot.pk)
                if base.is_booked or base.is_break:
                    raise ValueError("סלוט ההתחלה תפוס או מסומן כהפסקה.")

                start_dt = datetime.combine(base.date, base.time)
                slot_count = max(1, (duration + 14) // 15)
                times_needed = [(start_dt + timedelta(minutes=15 * i)).time() for i in range(slot_count)]

                appts = list(
                    Appointment.objects.select_for_update().filter(
                        date=base.date, time__in=times_needed, is_booked=False, is_break=False
                    ).order_by("time")
                )
                if len(appts) != slot_count:
                    raise ValueError("אין רצף סלוטים פנוי לכל המשך שנבחר.")

                booking = Booking.objects.create(
                    activity=activity,
                    customer_name=(base.customer_name or "").strip(),
                    customer_phone=(base.customer_phone or "").strip(),
                    customer_email="",
                    participants=max(1, participants),
                    total_price=None,
                    payment_method="admin",
                    status="pending",  # יישאר ממתין עד התשלום במסך ה-Pay
                    start_dt=start_dt,
                    end_dt=start_dt + timedelta(minutes=duration),
                    details="נקבע באדמין",
                )

                # תפיסת סלוטים (ללא תשלום)
                for a in appts:
                    a.booking = booking
                    a.is_booked = True
                    a.is_paid = False
                    a.is_break = False
                    a.payment_reference = ""  # אסמכתא רק לאחר תשלום
                    if a.activity_id != activity.id:
                        a.activity = activity
                    a.save(update_fields=[
                        "booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"
                    ])
                    if hasattr(a, "activities"):
                        a.activities.add(activity)

                # הפסקת 15 דקות אם ביקשו ומשך>30 (רק אם פנוי)
                if capture_buffer and duration > 30:
                    extra_start = start_dt + timedelta(minutes=15 * slot_count)
                    extra = Appointment.objects.select_for_update().filter(
                        date=base.date, time=extra_start.time(), is_booked=False, is_break=False
                    ).first()
                    if extra:
                        extra.booking = booking
                        extra.is_booked = True
                        extra.is_paid = False
                        extra.is_break = True
                        extra.payment_reference = ""
                        if extra.activity_id != activity.id:
                            extra.activity = activity
                        extra.save(update_fields=[
                            "booking", "is_booked", "is_paid", "is_break", "payment_reference", "activity"
                        ])

                # חישוב מחיר להזמנה (אופציונלי)
                minutes_len = int((booking.end_dt - booking.start_dt).total_seconds() // 60)
                unit_price = (
                                 Activity.objects
                                 .filter(name=booking.activity.name, duration_minutes=minutes_len)
                                 .exclude(price__isnull=True)
                                 .values_list("price", flat=True)
                                 .first()
                             ) or booking.activity.price

                if unit_price is not None:
                    total_price = (
                        unit_price if booking.activity.name in ("טיול כרכרה", "רכיבה זוגית")
                        else unit_price * max(1, booking.participants)
                    )
                    booking.total_price = total_price
                    try:
                        booking.save(update_fields=["total_price"])
                    except Exception:
                        booking.save()

        except Exception as e:
            self.message_user(request, f"שגיאה: {e}", level=messages.ERROR)
            return

        self.message_user(request, f"הזמנה #{booking.id} נוצרה. המשיכי לתשלום.", level=messages.SUCCESS)
        return redirect(f"{reverse('admin:homePage_admin_pay_stub')}?kind=booking&id={booking.id}")

@admin.register(SiteReview)
class SiteReviewAdmin(admin.ModelAdmin):
    list_display  = ('name', 'rating', 'created_at')      # הורדנו is_approved/email
    list_filter   = ('rating',)
    search_fields = ('name', 'comment')
    ordering      = ('-created_at',)

@admin.register(GoogleReview)
class GoogleReviewAdmin(admin.ModelAdmin):
    list_display = ('reviewer_name', 'rating', 'create_time', 'synced_at')
    list_filter = ('rating',)
    search_fields = ('reviewer_name', 'comment')
    ordering = ('-create_time',)

    def has_add_permission(self, request):
        return False  # התוכן מגיע רק מסנכרון עם גוגל

    def has_change_permission(self, request, obj=None):
        return False

@admin.register(CancellationRequest)
class CancellationRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "full_name", "phone", "order_id", "status", "created_at")
    list_filter = ("status", "channel", "created_at")
    search_fields = (
        "full_name", "phone", "email", "order_id",
        "booking__payment_ref",  # חיפוש לפי מספר ההזמנה ב-Booking
        "appointment__id",
    )
    actions = ("approve_refund_and_cancel",)

    #  מבטלים מחיקה של בקשות ביטול (שלא ייעלמו תיעודים)
    def has_delete_permission(self, request, obj=None):
        return False

    def release_booking_slots(self, booking):
        """
        משחרר את כל ה-Appointments ששייכים להזמנה:
        - booking=NULL
        - is_booked=False
        - is_break=False
        - is_paid=False
        - payment_reference=""
        - מנקה M2M activities אם קיים
        """
        from .models import Appointment

        with transaction.atomic():
            qs = Appointment.objects.select_for_update().filter(booking=booking)
            for a in qs:
                a.booking = None
                a.is_booked = False
                a.is_break = False
                a.is_paid = False
                a.payment_reference = ""
                # אם יש FK activity ורוצים לנקות אותו:
                try:
                    a.activity = None
                    upd = ["booking", "is_booked", "is_break", "is_paid", "payment_reference", "activity"]
                except Exception:
                    upd = ["booking", "is_booked", "is_break", "is_paid", "payment_reference"]

                a.save(update_fields=upd)

                if hasattr(a, "activities"):
                    a.activities.clear()


    @admin.action(description="בצע החזר + בטל הזמנה (שחרור סלוטים + מייל)")
    def approve_refund_and_cancel(self, request, queryset):
        done = 0
        for cr in queryset.select_related("booking"):
            booking = cr.booking

            if not booking and cr.order_id:
                booking = Booking.objects.filter(payment_ref__iexact=cr.order_id.strip()).first()
                if booking:
                    cr.booking = booking

            if not booking:
                self.message_user(request, f"בקשה #{cr.id}: לא נמצאה הזמנה לשיוך.", level=messages.ERROR)
                continue

            try:
                with transaction.atomic():
                    # 1) שחרור סלוטים
                    self.release_booking_slots(booking)

                    # 2) עדכון הזמנה (לא למחוק!)
                    now = timezone.now()
                    note = f"\n[{now:%d.%m.%Y %H:%M}] בוטל + בוצע החזר כספי (טופל דרך בקשת ביטול #{cr.id})."
                    booking.details = (booking.details or "") + note  # אם אצלך זה notes, החליפי לשם השדה
                    booking.status = "refunded"  # או "cancelled" לפי מה שיש אצלך
                    booking.save(update_fields=["details", "status"])

                    # 3) עדכון בקשת ביטול
                    cr.status = "approved"
                    cr.handled_at = now
                    cr.handled_by = request.user
                    cr.save()

                # 4) שליחת מייל ללקוח (אחרי ה-commit)
                try:
                    send_booking_deleted_email(booking)  # את יכולה לשנות שם לפונקציה "cancelled/refunded"
                except Exception:
                    pass

                done += 1

            except Exception as e:
                self.message_user(request, f"שגיאה בבקשה #{cr.id}: {e}", level=messages.ERROR)

        self.message_user(request, f"טופלו {done} בקשות.", level=messages.SUCCESS)


    def save_model(self, request, obj, form, change):
        raw = (getattr(obj, "order_id", "") or "").strip()
        if raw and not getattr(obj, "booking_id", None):
            b = Booking.objects.filter(payment_ref__iexact=raw).first()
            if b:
                obj.booking = b
                # אופציונלי: להשלים גם רשומת Appointment ו-start_dt
                appt = getattr(b, "appointment", None)
                if appt and not getattr(obj, "appointment_id", None):
                    obj.appointment = appt
                if (not getattr(obj, "start_dt", None)) and appt:
                    try:
                        obj.start_dt = datetime.combine(appt.date, appt.time)
                    except Exception:
                        if getattr(appt, "start_dt", None):
                            obj.start_dt = appt.start_dt
        super().save_model(request, obj, form, change)

@admin.register(TermsConsent)
class TermsConsentAdmin(admin.ModelAdmin):
    list_display   = ("subject_id", "full_name", "policy", "version", "accepted_at", "ip")
    list_filter    = ("policy", "version", "accepted_at")
    search_fields  = ("subject_id", "full_name", "ip", "user_agent")
    date_hierarchy = "accepted_at"
    ordering       = ("-accepted_at",)
    readonly_fields = ("accepted_at",)

_MAX_SUMMARY_MONTHS = 24


def _method_label(code):
    return dict(Receipt.PAYMENT_METHOD_CHOICES).get(code, code) or "לא צוין"


def _period_summary(start, end, now_local=None):
    """
    סיכום הכנסות לטווח [start, end). now_local: אם הטווח כולל את הרגע הנוכחי, מפגשי טיפול
    שעוד לא התקיימו לא נספרים.
    - Booking: ספירה לכל הסטטוסים; הכנסות לפי status=paid/שולם; פירוק לפי payment_method
    - TreatmentSession: ספירה לפי lesson_type; הכנסות למי שיש payment_ref
      (override מתוך details אם קיים; אחרת לפי משך עם _suggest_amount_for_session)
    - Receipt עצמאית (standalone, לא מבוטלת): הכנסה נפרדת; קבלות ידניות אחרות מוצגות לידיעה בלבד
    """
    from collections import defaultdict
    import re

    DEC0 = Value(0, output_field=DecimalField(max_digits=12, decimal_places=2))

    # ===== BOOKINGS =====
    base_qs = Booking.objects.filter(start_dt__gte=start, start_dt__lt=end)
    paid_qs = base_qs.filter(Q(status__iexact="paid") | Q(status__iexact="שולם"))

    counts_map = defaultdict(int)
    for row in base_qs.values("activity__name").annotate(total=Count("id")):
        counts_map[row["activity__name"] or "—"] += int(row["total"] or 0)

    rev_map = {}
    for r in (paid_qs.values("activity__name")
                      .annotate(revenue=Coalesce(Sum("total_price"), DEC0), count_paid=Count("id"))):
        rev_map[r["activity__name"] or "—"] = {
            "revenue": Decimal(r["revenue"] or 0),
            "count_paid": int(r["count_paid"] or 0),
        }

    payment_rows = []
    for row in (paid_qs.values("payment_method")
                      .annotate(revenue=Coalesce(Sum("total_price"), DEC0), count=Count("id"))):
        payment_rows.append({
            "method": _method_label((row["payment_method"] or "").strip()),
            "count": int(row["count"] or 0),
            "revenue": Decimal(row["revenue"] or 0),
        })

    # ===== TREATMENT SESSIONS =====
    if now_local is not None:
        sess_q = TreatmentSession.objects.filter(
            Q(date__gte=start.date(), date__lt=end.date()) |
            Q(date=end.date(), start_time__lt=end.time())
        )
    else:
        sess_q = TreatmentSession.objects.filter(date__gte=start.date(), date__lt=end.date())

    def lesson_type_label(code: str) -> str:
        return dict(TreatmentSession.LESSON_TYPE_CHOICES).get(code or "", "")

    for row in sess_q.values("lesson_type").annotate(total=Count("id")):
        counts_map[lesson_type_label(row["lesson_type"]) or "מפגש"] += int(row["total"] or 0)

    sess_paid_q = sess_q.filter(payment_ref__isnull=False).exclude(payment_ref__exact="")
    ov_re = re.compile(r"מחיר\s+הוגדר\s+ידנית.*?₪\s*([0-9]+(?:\.[0-9]{1,2})?)")

    def _override_from_details(txt: str):
        if not txt: return None
        m_ = ov_re.search(txt)
        if not m_: return None
        try: return Decimal(m_.group(1))
        except Exception: return None

    sess_rev_map = defaultdict(Decimal)
    sess_paid_count_map = defaultdict(int)
    for s in sess_paid_q.iterator():
        lbl = lesson_type_label(getattr(s, "lesson_type", "")) or "מפגש"
        amount = _override_from_details(getattr(s, "details", "")) or _suggest_amount_for_session(s)
        if amount is None:
            continue
        sess_rev_map[lbl] += Decimal(amount)
        sess_paid_count_map[lbl] += 1

    # ===== RECEIPTS =====
    receipts_qs = Receipt.objects.filter(is_void=False, created_at__gte=start, created_at__lt=end)
    standalone_qs = receipts_qs.filter(standalone=True)
    standalone = standalone_qs.aggregate(total=Coalesce(Sum("amount"), DEC0), n=Count("id"))
    for row in standalone_qs.values("payment_method").annotate(revenue=Sum("amount"), count=Count("id")):
        payment_rows.append({
            "method": "קבלה עצמאית – " + _method_label(row["payment_method"]),
            "count": int(row["count"]),
            "revenue": Decimal(row["revenue"] or 0),
        })
    all_receipts = receipts_qs.aggregate(total=Coalesce(Sum("amount"), DEC0), n=Count("id"))
    other_manual = receipts_qs.filter(standalone=False, payment__isnull=True).aggregate(
        total=Coalesce(Sum("amount"), DEC0), n=Count("id"))

    # ===== MERGE =====
    activity_rows = []
    total_paid_count = 0
    for nm in sorted(set(counts_map) | set(rev_map) | set(sess_rev_map)):
        paid_count = int(rev_map.get(nm, {}).get("count_paid", 0)) + int(sess_paid_count_map.get(nm, 0))
        revenue = rev_map.get(nm, {}).get("revenue", Decimal("0")) + sess_rev_map.get(nm, Decimal("0"))
        total_paid_count += paid_count
        activity_rows.append({
            "name": nm, "count_total": int(counts_map.get(nm, 0)), "count_paid": paid_count,
            "revenue": revenue, "revenue_display": _fmt_ils(revenue),
        })
    activity_rows.sort(key=lambda r: r["revenue"], reverse=True)

    payment_rows.sort(key=lambda r: r["revenue"], reverse=True)
    for r in payment_rows:
        r["revenue_display"] = _fmt_ils(r["revenue"])

    bookings_revenue = sum((v["revenue"] for v in rev_map.values()), Decimal("0"))
    sessions_revenue = sum(sess_rev_map.values(), Decimal("0"))
    receipts_revenue = Decimal(standalone["total"])
    total_revenue = bookings_revenue + sessions_revenue + receipts_revenue
    return {
        "activity_rows": activity_rows,
        "payment_rows": payment_rows,
        "total_bookings": base_qs.count() + sess_q.count(),
        "total_paid": total_paid_count,
        "bookings_revenue": _fmt_ils(bookings_revenue),
        "sessions_revenue": _fmt_ils(sessions_revenue),
        "receipts_revenue": _fmt_ils(receipts_revenue),
        "receipts_count": int(standalone["n"]),
        "total_revenue": _fmt_ils(total_revenue),
        "total_value": total_revenue,
        "all_receipts_total": _fmt_ils(Decimal(all_receipts["total"])),
        "all_receipts_count": int(all_receipts["n"]),
        "other_manual_total": _fmt_ils(Decimal(other_manual["total"])),
        "other_manual_count": int(other_manual["n"]),
    }


@admin.register(MonthlySummary)
class MonthlySummaryAdmin(admin.ModelAdmin):
    # לא רוצים "הוספה/מחיקה/עדכון" – כרטיס דוח בלבד
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False

    def changelist_view(self, request, extra_context=None):
        """
        סיכום הכנסות לחודש בודד או לרצף חודשים (?from=YYYY-MM&to=YYYY-MM; ?year&month לחודש בודד):
        הזמנות ששולמו + מפגשי טיפול/שיעור + קבלות עצמאיות (שהונפקו ידנית בלי הזמנה).
        """
        tz = ZoneInfo("Asia/Jerusalem")
        now_local = timezone.now().astimezone(tz)

        def parse_ym(raw, default):
            try:
                yy, mm = map(int, (raw or "").split("-"))
                if 1 <= mm <= 12 and 2000 <= yy <= 2100:
                    return yy * 12 + mm - 1
            except ValueError:
                pass
            return default

        cur_idx = now_local.year * 12 + now_local.month - 1
        if request.GET.get("year") and request.GET.get("month"):
            legacy = f'{request.GET["year"]}-{request.GET["month"]}'
            from_idx = to_idx = parse_ym(legacy, cur_idx)
        else:
            from_idx = parse_ym(request.GET.get("from"), cur_idx)
            to_idx = parse_ym(request.GET.get("to"), from_idx)
        if to_idx < from_idx:
            from_idx, to_idx = to_idx, from_idx
        to_idx = min(to_idx, from_idx + _MAX_SUMMARY_MONTHS - 1)

        def month_start(idx):
            return datetime(idx // 12, idx % 12 + 1, 1, tzinfo=tz)

        def month_name_he(idx):
            names = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]
            return f"{names[idx % 12]} {idx // 12}"

        def summarize(f_idx, t_idx):
            # טווח שכולל את החודש הנוכחי נספר רק עד עכשיו
            is_open = t_idx >= cur_idx
            nxt = month_start(t_idx + 1)
            end = min(now_local, nxt) if is_open else nxt
            return month_start(f_idx), end, is_open, _period_summary(month_start(f_idx), end, now_local if is_open else None)

        start, end, is_open, total = summarize(from_idx, to_idx)

        month_rows = []
        if to_idx > from_idx:
            for idx in range(from_idx, to_idx + 1):
                month_rows.append({"label": month_name_he(idx), **summarize(idx, idx)[3]})

        biggest = max((r["total_value"] for r in month_rows), default=0) or 1
        for r in month_rows:
            r["pct"] = int(r["total_value"] * 100 / biggest)

        span = to_idx - from_idx + 1
        ym = lambda idx: f"{idx // 12}-{idx % 12 + 1:02d}"
        jan_idx = now_local.year * 12
        chips = [
            ("החודש", cur_idx, cur_idx),
            ("חודש שעבר", cur_idx - 1, cur_idx - 1),
            ("3 חודשים אחרונים", cur_idx - 2, cur_idx),
            ("מתחילת השנה", jan_idx, cur_idx),
        ]
        chips = [{"label": lbl, "url": f"?from={ym(f)}&to={ym(t)}", "active": (f, t) == (from_idx, to_idx)}
                 for lbl, f, t in chips]
        ctx = {
            "title": "סיכום הכנסות",
            "opts": self.model._meta,
            "range_label": month_name_he(from_idx) if span == 1 else f"{month_name_he(from_idx)} – {month_name_he(to_idx)}",
            "period_start": start, "period_end": end, "is_open": is_open,
            "total": total,
            "month_rows": month_rows,
            "chips": chips,
            "custom_range": not any(c["active"] for c in chips),
            "nav": {
                "prev_url": f"?from={ym(from_idx - span)}&to={ym(to_idx - span)}",
                "next_url": f"?from={ym(from_idx + span)}&to={ym(to_idx + span)}",
                "this_month_url": f"?from={ym(cur_idx)}&to={ym(cur_idx)}",
                "from_value": ym(from_idx), "to_value": ym(to_idx),
            },
        }
        return render(request, "admin/homePage/monthly_summary.html", ctx)

class SlotGeneratorForm(forms.Form):
    MODE_CHOICES = (("full", "יום מלא לפי שעות עבודה"), ("window", "טווח שעות ידני"))

    date = forms.DateField(
        label="תאריך",
        widget=AdminDateWidget(attrs={"autocomplete": "off"}),
    )
    mode = forms.ChoiceField(label="אופן יצירה", choices=MODE_CHOICES, initial="full")

    start_time = forms.TimeField(label="שעת התחלה", widget=AdminTimeWidget, required=False)
    end_time   = forms.TimeField(label="שעת סיום",    widget=AdminTimeWidget, required=False)

    # ⬇️ חדש: בחירה מרובה ל-M2M (אפשר גם ריק)
    activities = forms.ModelMultipleChoiceField(
        label="שיוך לפעילויות (לילה/זריחה)",
        queryset=Activity.objects.none(),   # נטען ב-__init__
        required=False,
        widget=FilteredSelectMultiple("פעילויות", is_stacked=False),
        help_text="ניתן לבחור כמה פעילויות או להשאיר ריק. רק לא לשכוח שבמקרה של בחירה חייב להגדיר שעת התחלה וסוף",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        qs = Activity.objects.all()
        # אם יש לך activity_type – נעדיף אותו:
        try:
            qs = qs.filter(activity_type__in=["night", "sunrise"])
        except Exception:
            qs = Activity.objects.all()

        # גיבוי לפי שם אם אין תוצאות מספקות:
        if not qs.exists():
            qs = Activity.objects.filter(
                Q(name__icontains="לילה")   | Q(name__icontains="night") |
                Q(name__icontains="זריחה") | Q(name__icontains="sunrise")
            )

        self.fields["activities"].queryset = qs.order_by("name")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("mode") == "window":
            st, et = cleaned.get("start_time"), cleaned.get("end_time")
            if not st or not et:
                raise forms.ValidationError("במצב טווח שעות חובה למלא גם התחלה וגם סוף.")
            if et <= st:
                raise forms.ValidationError("שעת הסיום חייבת להיות אחרי שעת ההתחלה.")
        return cleaned



@admin.register(MarketingConsent)
class MarketingConsentAdmin(admin.ModelAdmin):
    # עמודות שמופיעות ברשימה
    list_display = (
        "channel_badge",
        "subject_id",
        "email_display",
        "full_name",
        "version",
        "accepted_at",
        "ip",
        "ua_short",
    )

    # סינונים בצד
    list_filter = ("channel", "version", "accepted_at")

    # חיפוש
    search_fields = ("subject_id", "customer_email", "full_name", "ip", "user_agent")

    # פירורי תאריך בחלק העליון
    date_hierarchy = "accepted_at"

    # שדות לקריאה בלבד בטופס
    readonly_fields = ("accepted_at",)

    # סדר ברירת מחדל
    ordering = ("-accepted_at",)

    # כמה שורות בעמוד
    list_per_page = 50

    # פעולות (Actions) לבחירה מרובות
    actions = ("export_as_csv",)

    # תצוגה ידידותית של הערוץ
    def channel_badge(self, obj):
        label = dict(MarketingConsent.CHANNEL_CHOICES).get(obj.channel, obj.channel)
        color_map = {
            "sms": "#1f7a1f",       # ירוק
            "email": "#1f4b7a",     # כחול
            "whatsapp": "#128C7E",  # ירוק-ווטסאפ
        }
        color = color_map.get(obj.channel, "#555")
        return format_html(
            '<span style="display:inline-block;padding:2px 8px;border-radius:12px;'
            'color:#fff;font-size:12px;background:{}">{}</span>',
            color, label
        )
    channel_badge.short_description = "ערוץ"

    # קיצור של ה-User-Agent כדי שלא ישבור שורות
    def ua_short(self, obj):
        ua = (obj.user_agent or "").strip()
        return (ua[:70] + "…") if len(ua) > 70 else ua
    ua_short.short_description = "User-Agent"

    # מייל כלינק קליקבילי (או מקף אם אין)
    def email_display(self, obj):
        e = (obj.customer_email or "").strip()
        if not e:
            return "—"
        return format_html('<a href="mailto:{}">{}</a>', e, e)
    email_display.short_description = "מייל"

    # נרמול אוטומטי בעת שמירה ידנית מהאדמין
    def save_model(self, request, obj, form, change):
        # נרמול subject_id לפי הערוץ
        if obj.channel == "sms":
            obj.subject_id = normalize_phone_il(obj.subject_id or "")
        elif obj.channel == "email":
            # אם לא הוזן subject_id – נשתמש במייל
            base = (obj.subject_id or obj.customer_email or "")
            obj.subject_id = base.strip().lower()
            # אם אין customer_email אבל יש subject_id – נשלים אותו
            if not (obj.customer_email or "").strip():
                obj.customer_email = obj.subject_id

        # הקפדה על lowercase למייל
        if obj.customer_email:
            obj.customer_email = obj.customer_email.strip().lower()

        super().save_model(request, obj, form, change)

    # יצוא CSV (תואם אקסל – כולל BOM)
    def export_as_csv(self, request, queryset):
        filename = "marketing_consents.csv"
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        # BOM ל-Excel
        response.write("\ufeff")

        writer = csv.writer(response)
        writer.writerow([
            "channel",
            "subject_id",
            "customer_email",
            "full_name",
            "version",
            "accepted_at",
            "ip",
            "user_agent",
        ])
        for obj in queryset.iterator():
            writer.writerow([
                obj.channel,
                obj.subject_id,
                obj.customer_email or "",
                obj.full_name or "",
                obj.version or "",
                obj.accepted_at.strftime("%Y-%m-%d %H:%M:%S") if obj.accepted_at else "",
                obj.ip or "",
                obj.user_agent or "",
            ])
        return response
    export_as_csv.short_description = "ייצוא בחירה ל-CSV"


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("__str__",)


logger = logging.getLogger(__name__)
_RECEIPTS_PER_PRINT = 400  # עמוד הדפסה בדפדפן — מעל זה הדפדפן עצמו נהיה איטי


class _ReceiptMonthFilter(admin.SimpleListFilter):
    """בסיס לשני פילטרי חודש (מחודש / עד חודש) - בחירה של שניהם נותנת טווח של כמה חודשים."""
    _is_end = False

    def lookups(self, request, model_admin):
        return [(d.strftime("%Y-%m"), d.strftime("%m/%Y")) for d in Receipt.objects.dates("created_at", "month", order="DESC")]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        year, month = map(int, self.value().split("-"))
        if self._is_end:
            month += 1
            if month == 13:
                year, month = year + 1, 1
            boundary = timezone.make_aware(datetime(year, month, 1))
            return queryset.filter(created_at__lt=boundary)
        return queryset.filter(created_at__gte=timezone.make_aware(datetime(year, month, 1)))


class ReceiptFromMonthFilter(_ReceiptMonthFilter):
    title = "מחודש"
    parameter_name = "from_month"


class ReceiptToMonthFilter(_ReceiptMonthFilter):
    title = "עד חודש (כולל)"
    parameter_name = "to_month"
    _is_end = True


from .middleware import ACCOUNTANT_CAN_DOWNLOAD_PDF, is_read_only_accountant  # noqa: E402


class ReceiptPaymentMethodFilter(admin.ChoicesFieldListFilter):
    """הפילטר הרגיל של Django לפי אמצעי תשלום, רק עם כותרת בעברית (לשדה במודל אין verbose_name)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.title = "אמצעי תשלום"


@admin.register(Receipt)
class ReceiptAdmin(admin.ModelAdmin):
    """קבלות נוצרות אוטומטית עם תשלום PayPlus מוצלח, או ידנית דרך 'הנפקת קבלה ידנית' (לתשלומי
    מזומן/ביט/פייבוקס/העברה/שיק). בשני המקרים אי אפשר לערוך/למחוק אחרי היצירה, כדי לשמור על אי-הפיכות."""
    list_display = ("number_col", "customer_name_col", "customer_email_col", "method_col", "amount_col", "issued_col", "status_col")

    # ─── עמודות ברשימה עם כותרות בעברית (הנתונים עצמם לא משתנים) ───
    @admin.display(description="מס' קבלה", ordering="receipt_number")
    def number_col(self, obj):
        return obj.receipt_number

    @admin.display(description="שם לקוח", ordering="customer_name")
    def customer_name_col(self, obj):
        return obj.customer_name

    @admin.display(description="מייל", ordering="customer_email")
    def customer_email_col(self, obj):
        return obj.customer_email

    @admin.display(description="אמצעי תשלום", ordering="payment_method")
    def method_col(self, obj):
        return obj.get_payment_method_display()

    @admin.display(description="סכום", ordering="amount")
    def amount_col(self, obj):
        return f"₪{obj.amount:,.2f}"

    @admin.display(description="תאריך הנפקה", ordering="created_at")
    def issued_col(self, obj):
        return timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M")

    @admin.display(description="סטטוס", ordering="is_void")
    def status_col(self, obj):
        if obj.is_void:
            return format_html('<span style="color:#c62828;font-weight:700">{}</span>', "מבוטלת")
        return "תקפה"
    list_filter = (ReceiptFromMonthFilter, ReceiptToMonthFilter, ("payment_method", ReceiptPaymentMethodFilter), "is_void")
    search_fields = ("receipt_number", "customer_name", "customer_email")
    search_help_text = "חיפוש לפי מס' קבלה, שם לקוח, מייל או סכום (למשל 290)"
    change_list_template = "admin/homePage/receipt_changelist.html"

    def get_search_results(self, request, queryset, search_term):
        """בנוסף לחיפוש הרגיל: אם הוקלד מספר (למשל 290 או 290.50), מוצאים גם קבלות בסכום הזה בדיוק."""
        results, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        term = (search_term or "").replace("₪", "").replace(",", "").strip()
        try:
            amount = Decimal(term)
        except (InvalidOperation, ValueError):
            return results, may_have_duplicates
        return results | queryset.filter(amount=amount), may_have_duplicates

    def get_actions(self, request):
        actions = super().get_actions(request)
        if is_read_only_accountant(request.user):
            # מנהלת חשבונות: רק שמירה כ-PDF דרך הדפדפן — בלי ביטול קבלה / שליחה חוזרת במייל.
            allowed = {"print_receipts"}
            actions = {k: v for k, v in actions.items() if k in allowed}
        return actions
    actions = ("print_receipts", "mark_void", "unmark_void", "resend_receipt_email")

    def has_add_permission(self, request):
        # True רק כדי שכפתור/קישור "הוספה" יופיע בעמודי האדמין (כמו בכל מודל אחר) —
        # בפועל add_view למטה מפנה לטופס "הנפקת קבלה ידנית" ולא לטופס ברירת המחדל,
        # כדי לשמור על אותה ולידציה/מספור כמו תמיד.
        return not is_read_only_accountant(request.user)

    def add_view(self, request, form_url="", extra_context=None):
        return redirect(reverse("admin:homePage_receipt_create"))

    def has_view_permission(self, request, obj=None):
        # בלי זה, משתמש staff שאין לו הרשאת view_receipt/change_receipt מפורשת
        # (רק add_receipt) מקבל 403 מיד אחרי יצירת קבלה, כי הוא מנותב לרשימת
        # הקבלות ו-Django בודק הרשאת view נפרדת שם (has_change_permission למטה
        # תמיד False בכוונה, כדי שאי אפשר יהיה לערוך/למחוק קבלה שהונפקה).
        return True

    def has_change_permission(self, request, obj=None):
        # True (בניגוד למה שהשם מרמז) רק כדי לאפשר גישה לעמוד הקבלה עם כפתור "שמירה" —
        # get_readonly_fields למטה הופך את כל השדות חוץ מ-customer_email לבלתי-ניתנים
        # לעריכה, כך שבפועל אי אפשר לשנות שום דבר בקבלה מלבד כתובת המייל.
        # מנהלת חשבונות: False → עמוד הקבלה נפתח לצפייה בלבד, בלי כפתור שמירה.
        return not is_read_only_accountant(request.user)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name != "customer_email"]

    def get_urls(self):
        urls = super().get_urls()
        extra = [
            path("create/", self.admin_site.admin_view(self.issue_receipt_view), name="homePage_receipt_create"),
            path("<int:pk>/download/", self.admin_site.admin_view(self.download_pdf_direct), name="homePage_receipt_download"),
            path("print/", self.admin_site.admin_view(self.print_view), name="homePage_receipt_print"),
            path("report/", self.admin_site.admin_view(self.income_report_view), name="homePage_receipt_report"),
            path("report/excel/", self.admin_site.admin_view(self.income_report_excel), name="homePage_receipt_report_excel"),
        ]
        return extra + urls

    def resend_receipt_email(self, request, queryset):
        sent_count = 0
        failed = []
        for receipt in queryset:
            if send_manual_receipt_email(receipt):
                sent_count += 1
            else:
                failed.append(receipt.receipt_number)

        if sent_count:
            self.message_user(request, f"נשלחו {sent_count} קבלות במייל.")
        if failed:
            self.message_user(
                request,
                "שליחה נכשלה עבור: " + ", ".join(failed) + " (בדקו שיש כתובת מייל ושהשליחה מופעלת).",
                level=messages.WARNING,
            )
    resend_receipt_email.short_description = "שליחת הקבלה מחדש במייל"

    def issue_receipt_view(self, request):
        """טופס פשוט להנפקת קבלה ידנית: שם+מייל לקוח, שורות פריט (תיאור+סכום), אמצעי תשלום."""
        if request.method == "POST":
            descriptions = request.POST.getlist("item_description")
            amounts = request.POST.getlist("item_amount")
            items = [{"description": d, "amount": a} for d, a in zip(descriptions, amounts)]

            payment_method = request.POST.get("payment_method", "")
            if payment_method not in dict(Receipt.PAYMENT_METHOD_CHOICES):
                messages.error(request, "יש לבחור אמצעי תשלום")
                return redirect(reverse("admin:homePage_receipt_create"))

            try:
                receipt = create_manual_receipt(
                    customer_name=request.POST.get("customer_name", ""),
                    customer_email=request.POST.get("customer_email", ""),
                    items=items,
                    payment_method=payment_method,
                    cheque_bank=request.POST.get("cheque_bank", ""),
                    cheque_branch=request.POST.get("cheque_branch", ""),
                    cheque_due_date=request.POST.get("cheque_due_date", ""),
                    created_by=request.user,
                    standalone=True,
                )
            except ValueError as e:
                messages.error(request, str(e))
                return redirect(reverse("admin:homePage_receipt_create"))

            sent = send_manual_receipt_email(receipt)
            download_url = reverse("admin:homePage_receipt_download", args=[receipt.pk])
            if sent:
                msg = f'קבלה {receipt.receipt_number} נוצרה ונשלחה במייל ל-{receipt.customer_email}. <a href="{download_url}">הורדת PDF</a>'
                messages.success(request, mark_safe(msg))
            else:
                msg = f'קבלה {receipt.receipt_number} נוצרה, אך שליחת המייל נכשלה. <a href="{download_url}">הורדת PDF</a> כדי לשלוח ידנית.'
                messages.warning(request, mark_safe(msg))
            return redirect(reverse("admin:homePage_receipt_changelist"))

        ctx = {
            "opts": self.model._meta,
            "payment_methods": Receipt.PAYMENT_METHOD_CHOICES,
        }
        return TemplateResponse(request, "admin/homePage/receipt_issue.html", ctx)

    def download_pdf_direct(self, request, pk):
        receipt = get_object_or_404(Receipt, pk=pk)
        try:
            pdf_bytes = render_receipt_pdf(receipt)
        except Exception:
            messages.error(request, "יצירת ה-PDF נכשלה")
            return redirect(reverse("admin:homePage_receipt_changelist"))
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{receipt.receipt_number}.pdf"'
        return response

    # ─── דוח הכנסות מקבלות לטווח תאריכים (לרואת החשבון) ───
    # רק קריאה: לא משנה שום קבלה. נספר לפי תאריך ההנפקה; מבוטלות לא נכללות בסכום.

    def _report_dates(self, request):
        from datetime import date as _date

        today = timezone.localdate()

        def parse(name, default):
            raw = (request.GET.get(name) or "").strip()
            if not raw:
                return default, None
            try:
                return _date.fromisoformat(raw), None
            except ValueError:
                return default, f"תאריך לא תקין: {raw}"

        date_from, err_from = parse("from", today.replace(day=1))
        date_to, err_to = parse("to", today)
        error = err_from or err_to
        if not error and date_from > date_to:
            error = "תאריך ההתחלה מאוחר מתאריך הסיום."
        return date_from, date_to, error

    def income_report_view(self, request):
        from datetime import timedelta as _td
        from homePage.services.receipt_report import build_receipt_report

        date_from, date_to, error = self._report_dates(request)
        today = timezone.localdate()
        first_this_month = today.replace(day=1)
        last_month_end = first_this_month - _td(days=1)
        shortcuts = [
            ("החודש", first_this_month, today),
            ("חודש שעבר", last_month_end.replace(day=1), last_month_end),
            ("מתחילת השנה", today.replace(month=1, day=1), today),
            ("שנה שעברה", today.replace(year=today.year - 1, month=1, day=1), today.replace(year=today.year - 1, month=12, day=31)),
        ]
        return render(request, "homePage/receipt_income_report.html", {
            "date_from": date_from,
            "date_to": date_to,
            "error": error,
            "report": None if error else build_receipt_report(date_from, date_to),
            "shortcuts": shortcuts,
            "generated_at": timezone.localtime(),
            "back_url": reverse("admin:homePage_receipt_changelist"),
            "excel_url": reverse("admin:homePage_receipt_report_excel"),
        })

    def income_report_excel(self, request):
        from django.utils.http import content_disposition_header
        from homePage.services.receipt_report import build_receipt_report, build_receipt_report_xlsx

        date_from, date_to, error = self._report_dates(request)
        if error:
            self.message_user(request, error, level=messages.ERROR)
            return redirect(reverse("admin:homePage_receipt_report"))
        data = build_receipt_report_xlsx(build_receipt_report(date_from, date_to))
        response = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = content_disposition_header(
            True, f"קבלות_{date_from:%d-%m-%Y}_עד_{date_to:%d-%m-%Y}.xlsx",
        )
        return response

    # ─── שמירה כ-PDF דרך הדפדפן ───
    # השרת מחזיר רק HTML (קל), והדפדפן של המשתמשת מייצר את ה-PDF — כך השרת לא נתקע
    # גם על הרבה קבלות, ולא שומרים שום קובץ בשרת.

    @admin.action(description="שמירת הקבלות שנבחרו כ-PDF")
    def print_receipts(self, request, queryset):
        ids = list(queryset.order_by("pk").values_list("pk", flat=True))
        if len(ids) > _RECEIPTS_PER_PRINT:
            self.message_user(
                request,
                f"אפשר להכין עד {_RECEIPTS_PER_PRINT} קבלות בכל פעם. נא לצמצם את הבחירה (למשל לפי חודש).",
                level=messages.WARNING,
            )
            return None
        request.session["receipt_print_ids"] = ids
        return redirect(reverse("admin:homePage_receipt_print"))

    def print_view(self, request):
        from django.templatetags.static import static

        ids = request.session.get("receipt_print_ids") or []
        receipts = list(Receipt.objects.filter(pk__in=ids).order_by("pk"))
        if not receipts:
            self.message_user(request, "לא נבחרו קבלות. סמנו קבלות ברשימה ובחרו 'שמירת הקבלות שנבחרו כ-PDF'.")
            return redirect(reverse("admin:homePage_receipt_changelist"))

        # שם הקובץ שהדפדפן יציע = כותרת העמוד
        months = {timezone.localtime(r.created_at).strftime("%Y-%m") for r in receipts}
        if len(receipts) == 1:
            file_title = f"קבלה_{receipts[0].receipt_number}"
        elif len(months) == 1:
            file_title = f"קבלות_{months.pop()}"
        else:
            file_title = f"קבלות_{receipts[0].receipt_number}_עד_{receipts[-1].receipt_number}"

        return render(request, "homePage/receipt_print.html", {
            "receipts": receipts,
            "file_title": file_title,
            "logo_uri": static("homePage/images/logo.png"),
            "signature_uri": static("homePage/images/sign.png"),
            "back_url": reverse("admin:homePage_receipt_changelist"),
        })

    def mark_void(self, request, queryset):
        # לא מוחקים ולא נוגעים במספור — רק מסמנים כמבוטלת, כדי לשמור רצף מספרים תקין.
        updated = queryset.update(is_void=True)
        self.message_user(request, f"{updated} קבלות סומנו כמבוטלות.")
    mark_void.short_description = "סמן כמבוטלת"

    def unmark_void(self, request, queryset):
        updated = queryset.update(is_void=False)
        self.message_user(request, f"{updated} קבלות בוטל הסימון שלהן כמבוטלות.")
    unmark_void.short_description = "בטל סימון מבוטלת"

# ---------- עזרי זמן/חלונות ----------
def _iter_slot_times(date_obj, start_t: dtime, end_t: dtime, minutes: int = MINUTES_PER_SLOT):
    """יוצר זמני התחלה במרווח קבוע. start כולל, end אקסקלוסיבי."""
    step = timedelta(minutes=minutes)
    cur = datetime.combine(date_obj, start_t)
    end_dt = datetime.combine(date_obj, end_t)
    while cur + step <= end_dt:
        yield cur.time()
        cur += step

def _business_windows_for_date(g_date):
    """
    מחזיר רשימת חלונות [(start_time, end_time)] עבור היום הנתון לפי BusinessHours.
    אם קיימות מספר רשומות לאותו יום/עונה – נעבור על כולן.
    ננסה (אם קיים אצלך) לסנן לפי יום בשבוע (days__number=0..6), אחרת ניקח את כל הרשומות לעונה.
    """
    qs = BusinessHours.active_for_date(g_date)
    try:
        wd = g_date.weekday()  # Monday=0 ... Sunday=6
        qs_day = qs.filter(days__number=wd)
        if qs_day.exists():
            qs = qs_day
    except Exception:
        pass

    return [(bh.start_time, bh.end_time) for bh in qs]

MINUTES_PER_SLOT = 15

def _create_slots_for_range(date_obj, start_t, end_t, activities_qs):
    created = skipped = 0

    for t in _iter_slot_times(date_obj, start_t, end_t):
        if Appointment.objects.filter(date=date_obj, time=t).exists():
            skipped += 1
            continue

        new_obj = Appointment.objects.create(
            date=date_obj,
            time=t,
            duration_minutes=MINUTES_PER_SLOT,
            is_booked=False,
            is_break=False,
            activity=None,  # ← לא משתמשים ב-FK הבודד
        )

        # שיוך ל-M2M אם נבחר משהו
        if activities_qs:
            new_obj.activities.add(*activities_qs)

        created += 1

    return created, skipped, 0  # booked_skipped=0 כאן

def _generate_slots_from_form(cleaned):
    date_obj   = cleaned["date"]
    mode       = cleaned["mode"]
    activities = cleaned["activities"]  # ← ה-QuerySet שנבחר בטופס

    totals = dict(created=0, skipped=0, booked_skipped=0)

    if mode == "full":
        windows = _business_windows_for_date(date_obj)
        for (st, et) in windows:
            c, s, b = _create_slots_for_range(date_obj, st, et, activities)
            totals["created"] += c
            totals["skipped"] += s

        # זריחה/לילה חורגים משעות העבודה הרגילות ולא כלולים ב-BusinessHours,
        # אז יוצרים אותם בנפרד לפי חוקי ה-CustomSchedule (allow_sunrise/allow_night לתאריך).
        from homePage.utils import _windows_for_date
        for label, wst, wet, _act_name in _windows_for_date(date_obj):
            if label == "night":
                matched = [a for a in activities if re.search(NIGHT_RE, a.name, re.I)]
            elif label == "sunrise":
                matched = [a for a in activities if re.search(SUNRISE_RE, a.name, re.I)]
            else:
                continue
            if matched:
                c, s, b = _create_slots_for_range(date_obj, wst, wet, matched)
                totals["created"] += c
                totals["skipped"] += s

        if not windows and totals["created"] == 0 and totals["skipped"] == 0:
            return totals, "לא נמצאו שעות עבודה ליום הזה (בדקי BusinessHours והשיוך לימי השבוע)."
        return totals, None

    # window
    st, et = cleaned["start_time"], cleaned["end_time"]
    c, s, b = _create_slots_for_range(date_obj, st, et, activities)
    totals["created"] += c
    totals["skipped"] += s
    return totals, None

def _weekday_number(py_date) -> int:
    # Python: Monday=0 ... Sunday=6
    return py_date.weekday()


