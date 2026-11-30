from homePage.models import Activity, SiteReview, is_phone_only_date
from django.http import Http404
from django.db.models import Avg, Min, Max
from ..utils import group_consecutive_hours
from ..services.booking_service import build_business_hours_rows
import json
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render, get_object_or_404
from datetime import timedelta
from django.utils import timezone
import logging

logger = logging.getLogger(__name__)

DURATION_LABELS = {10: "10 דקות", 30: "חצי שעה", 45: "45 דקות", 60: "שעה", 90: "שעה וחצי", 120: "שעתיים"}


def _duration_label(minutes):
  return DURATION_LABELS.get(minutes, f"{minutes} דקות")


def _price_rows(qs, multiplier=1, label=None):
  """שורות מחיר לתצוגה בדף הפעילות — תמיד מה-DB, רק פעילויות פעילות.
  multiplier: למשל 2 ברכיבה זוגית (ה-DB שומר מחיר לאדם, הדף מציג לזוג).
  label: פונקציה שמקבלת Activity ומחזירה את הטקסט לשורה (ברירת מחדל: משך הזמן)."""
  label = label or (lambda a: _duration_label(a.duration_minutes))
  return [
    {"label": label(a), "price": a.price * multiplier}
    for a in qs.filter(is_active=True).order_by("duration_minutes", "id")
  ]

def home(request):
  """דף הבית - מציג שעות פעילות, ביקורות אחרונות, ומידע כללי"""
  logger.debug("home view called")

  raw_hours_rows = build_business_hours_rows()  # שלך, מחזיר ראשון..שבת
  hours_rows = group_consecutive_hours(raw_hours_rows)  # קיבוץ רצפים זהים לתצוגה
  schema_hours_rows = [r for r in raw_hours_rows if not r["closed"]]  # ל-Schema (JSON-LD) בלבד
  popup_payload = request.session.pop('payment_popup', None)  # קריאה חד-פעמית
  is_winter = ((timezone.localtime().dst() or timedelta(0)) == timedelta(0))
  latest_reviews = list(SiteReview.objects.order_by('-created_at')[:4])  # ← 4 אחרונות
  reviews_total = SiteReview.objects.count()
  reviews_avg = SiteReview.objects.aggregate(avg=Avg('rating'))['avg'] or 0
  phone_only_today = is_phone_only_date(timezone.localtime().date())
  return render(request, "homePage/home.html", {
    "hours_rows": hours_rows,  # שם המפתח לא משתנה → אין שינוי בתבנית
    "schema_hours_rows": schema_hours_rows,
    "is_winter": is_winter,
    "payment_popup_json": json.dumps(popup_payload) if popup_payload else None,
    "latest_reviews": latest_reviews,
    "reviews_total": reviews_total,
    "reviews_avg": reviews_avg,
    "phone_only_today": phone_only_today,
  })

@staff_member_required
def shabbat_preview_view(request):
  """תצוגה מקדימה של עמוד 'האתר סגור' - תמיד מציגה אותו, בלי קשר לזמן בפועל."""
  return render(request, "homePage/shabbat_closed.html", status=200)

def riding_lessons_view(request):
  """דף שיעורי רכיבה וטיפולית"""
  logger.debug("riding_lessons_view called")

  activity = get_object_or_404(Activity, name="שיעורי רכיבה/ טיפולית")
  return render(request, 'homePage/riding_lessons.html', {'activity': activity})

def night_riding_view(request):
  """דף רכיבת לילה - זמין רק בקיץ"""
  logger.debug("night_riding_view called")

  is_winter_now = ((timezone.localtime().dst() or timedelta(0)) == timedelta(0))
  if is_winter_now:
    raise Http404("‌رכיבת לילה אינה פעילה בחורף")

  activity = get_object_or_404(Activity, name="רכיבת לילה")
  return render(request, "homePage/night_riding.html", {"activity": activity})

def sunrise_riding_view(request):
  """דף רכיבת זריחה - זמין רק בקיץ"""
  logger.debug("sunrise_riding_view called")

  activity = get_object_or_404(Activity, name="רכיבה בזריחה")
  return render(request, 'homePage/sunrise_riding.html', {'activity': activity})

def couple_riding_view(request):
  """דף רכיבה זוגית - זמין רק בקיץ"""
  logger.debug("couple_riding_view called")

  activity = (
    Activity.objects
    .filter(name="רכיבה זוגית", activity_type="couple")  # יום רגיל כברירת מחדל
    .first()
  )

  if not activity:
    activity = Activity.objects.filter(name="רכיבה זוגית").order_by("id").first()
  if not activity:
    raise Http404("לא נמצאה פעילות 'רכיבה זוגית'")

  price_range = Activity.objects.filter(name="רכיבה זוגית", is_active=True).aggregate(min_price=Min('price'), max_price=Max('price'))
  # ה-DB שומר מחיר לאדם; העמוד מציג את הסכום הכולל לזוג (כפול 2)
  price_min = price_range['min_price'] * 2 if price_range['min_price'] is not None else None
  price_max = price_range['max_price'] * 2 if price_range['max_price'] is not None else None

  couple_qs = Activity.objects.filter(name="רכיבה זוגית")
  day_rows = _price_rows(couple_qs.filter(activity_type="couple"), multiplier=2)
  special_rows = (
    _price_rows(couple_qs.filter(activity_type="couple_picnic"), multiplier=2,
                label=lambda a: f"{_duration_label(a.duration_minutes)} עם פיקניק")
    + _price_rows(couple_qs.filter(activity_type="couple_sunrise"), multiplier=2,
                  label=lambda a: f"רכיבת זריחה — {_duration_label(a.duration_minutes)}")
    + _price_rows(couple_qs.filter(activity_type="couple_night"), multiplier=2,
                  label=lambda a: f"רכיבת לילה — {_duration_label(a.duration_minutes)}")
  )

  return render(request, 'homePage/couple_riding.html', {
    'activity': activity,
    'price_min': price_min,
    'price_max': price_max,
    'day_rows': day_rows,
    'special_rows': special_rows,
  })

def group_riding_view(request):
  """דף רכיבת שטח - זמין רק בקיץ"""
  logger.debug("group_riding_view called")

  qs = Activity.objects.filter(name="רכיבת שטח").order_by('id')
  activity = qs.first()
  if not activity:
    raise Http404("לא נמצאה פעילות 'רכיבת שטח'")

  price_range = qs.filter(is_active=True).aggregate(min_price=Min('price'), max_price=Max('price'))

  return render(request, 'homePage/group_riding.html', {
    'activity': activity,
    'price_min': price_range['min_price'],
    'price_max': price_range['max_price'],
    'price_rows': _price_rows(qs),
  })

def carriage_trip_view(request):
  """דף טיול כרכרה - זמין רק בקיץ"""
  logger.debug("carriage_trip_view called")

  qs = Activity.objects.filter(name="טיול כרכרה").order_by('id')
  activity = qs.first()  # תחזירי אחת – הראשונה
  if not activity:
    raise Http404("לא נמצאה פעילות 'טיול כירכרה'")

  price_range = qs.filter(is_active=True).aggregate(min_price=Min('price'), max_price=Max('price'))

  return render(request, 'homePage/carriage_trip.html', {
    'activity': activity,
    'price_min': price_range['min_price'],
    'price_max': price_range['max_price'],
    'price_rows': _price_rows(qs),
  })

def photographs_view(request):
  """דף צילומים - זמין רק בקיץ"""
  logger.debug("photographs_view called")

  qs = Activity.objects.filter(name="צילומים").order_by('id')
  activity = qs.first()  # תחזירי אחת – הראשונה
  if not activity:
    raise Http404("לא נמצאה פעילות 'צילומים'")

  price_range = qs.filter(is_active=True).aggregate(min_price=Min('price'), max_price=Max('price'))

  return render(request, 'homePage/photographs.html', {
    'activity': activity,
    'price_min': price_range['min_price'],
    'price_max': price_range['max_price'],
    'price_rows': _price_rows(qs, label=lambda a: f"עם {a.get_activity_type_display()}"),
  })

def children_riding_view(request):
  """דף רכיבת ילדים - זמין רק בקיץ"""
  logger.debug("children_riding_view called")

  activity = get_object_or_404(Activity, name="רכיבת ילדים")
  return render(request, 'homePage/children_riding.html', {'activity': activity})

def gallery_view(request):
  """דף גלריה - זמין רק בקיץ"""
  logger.debug("gallery_view called")

  return render(request, 'homePage/gallery.html')
