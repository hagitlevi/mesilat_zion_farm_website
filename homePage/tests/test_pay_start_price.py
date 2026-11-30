"""
pay_start לא סומך על activity_id שמגיע מהדפדפן:
הסכום תמיד לפי הפעילות שמתאימה לשם + משך + סוג, רק אם היא פעילה,
מספר המשתתפים חייב להיות בטווח של הפעילות,
והפעילות חייבת להתאים לתור (תורי זריחה/לילה מול תורים חופשיים).
"""
from datetime import date, time
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from homePage.models import Activity, Appointment, Payment, SiteSettings


def make(minutes, price, activity_type="couple", **kw):
    return Activity.objects.create(
        name="רכיבה זוגית", description="", duration_minutes=minutes, price=Decimal(price),
        activity_type=activity_type, min_participants=2, max_participants=2, **kw,
    )


@override_settings(PAYMENT_PROVIDER="payplus", RATELIMIT_ENABLE=False)
@patch("homePage.middleware.get_closure_status", return_value=(False, None))
class PayStartPriceTamperingTest(TestCase):
    def setUp(self):
        s = SiteSettings.load()
        s.online_booking_enabled = True
        s.save()
        # לא פונים ל-PayPlus אמיתי: מחזירים קישור מזויף לדף הסליקה
        link_patch = patch("homePage.views.payment._create_payplus_payment_link",
                           return_value="https://payplus.example/pay")
        link_patch.start()
        self.addCleanup(link_patch.stop)
        self.cheap = make(30, "150")
        self.expensive = make(120, "380")
        self.free_slot = Appointment.objects.create(date=date(2026, 9, 1), time=time(10, 0))

    def _post(self, **overrides):
        data = {
            "appointment_id": str(self.free_slot.id), "activity_id": str(self.expensive.id),
            "duration_minutes": "120", "participants": "2", "activity_type": "couple",
            "first_name": "בדיקה", "last_name": "אבטחה", "phone": "0500000000",
            "email": "test@example.com", "accept_terms": "1",
        }
        data.update(overrides)
        return self.client.post(reverse("pay_start"), data)

    def test_normal_booking_charges_the_db_price(self, _closure):
        self._post()
        p = Payment.objects.get()
        self.assertEqual(p.amount_agorot, 380 * 2 * 100)
        self.assertEqual(p.activity_id, self.expensive.id)

    def test_swapped_activity_id_does_not_lower_the_price(self, _closure):
        # מה שבדקנו בדפדפן: תור של שעתיים, אבל activity_id של חצי שעה
        self._post(activity_id=str(self.cheap.id))
        p = Payment.objects.get()
        self.assertEqual(p.amount_agorot, 380 * 2 * 100)
        self.assertEqual(p.activity_id, self.expensive.id)

    def test_inactive_activity_is_rejected(self, _closure):
        self.expensive.is_active = False
        self.expensive.save()
        self._post()
        self.assertFalse(Payment.objects.exists())

    def test_participants_outside_range_are_rejected(self, _closure):
        for bad in ("0", "1", "3", "-2"):
            self._post(participants=bad)
        self.assertFalse(Payment.objects.exists())

    def test_type_must_match_when_same_duration_has_two_variants(self, _closure):
        picnic = make(120, "450", activity_type="couple_picnic")
        self._post(activity_id=str(picnic.id), activity_type="couple_picnic")
        self.assertEqual(Payment.objects.get().amount_agorot, 450 * 2 * 100)

    def test_unknown_appointment_is_rejected(self, _closure):
        self._post(appointment_id="999999")
        self.assertFalse(Payment.objects.exists())


@override_settings(PAYMENT_PROVIDER="payplus", RATELIMIT_ENABLE=False)
@patch("homePage.middleware.get_closure_status", return_value=(False, None))
class PayStartSlotMatchesActivityTest(TestCase):
    """פעילות שמוזמנת חייבת להתאים לסוג התור — כמו בדף בחירת התורים."""

    def setUp(self):
        s = SiteSettings.load()
        s.online_booking_enabled = True
        s.save()
        # לא פונים ל-PayPlus אמיתי: מחזירים קישור מזויף לדף הסליקה
        link_patch = patch("homePage.views.payment._create_payplus_payment_link",
                           return_value="https://payplus.example/pay")
        link_patch.start()
        self.addCleanup(link_patch.stop)
        self.sunrise_group = Activity.objects.create(
            name="רכיבה בזריחה", description="", duration_minutes=90, price=Decimal("350"),
            min_participants=3, max_participants=5,
        )
        self.couple_sunrise = make(90, "450", activity_type="couple_sunrise")
        self.couple_day = make(90, "340")
        self.kids = Activity.objects.create(
            name="רכיבת ילדים", description="", duration_minutes=10, price=Decimal("50"),
            min_participants=1, max_participants=1,
        )
        self.free_slot = Appointment.objects.create(date=date(2026, 9, 1), time=time(10, 0))
        self.sunrise_slot = Appointment.objects.create(date=date(2026, 9, 1), time=time(5, 30))
        self.sunrise_slot.activities.add(self.sunrise_group)

    def _post(self, appointment, activity, participants, activity_type="none"):
        return self.client.post(reverse("pay_start"), {
            "appointment_id": str(appointment.id), "activity_id": str(activity.id),
            "duration_minutes": str(activity.duration_minutes), "participants": str(participants),
            "activity_type": activity_type, "first_name": "בדיקה", "last_name": "אבטחה",
            "phone": "0500000000", "email": "test@example.com", "accept_terms": "1",
        })

    def test_couple_sunrise_on_sunrise_slot_is_allowed(self, _closure):
        self._post(self.sunrise_slot, self.couple_sunrise, 2, "couple_sunrise")
        self.assertEqual(Payment.objects.get().amount_agorot, 450 * 2 * 100)

    def test_couple_sunrise_on_free_slot_is_rejected(self, _closure):
        self._post(self.free_slot, self.couple_sunrise, 2, "couple_sunrise")
        self.assertFalse(Payment.objects.exists())

    def test_couple_day_on_sunrise_slot_is_rejected(self, _closure):
        self._post(self.sunrise_slot, self.couple_day, 2, "couple")
        self.assertFalse(Payment.objects.exists())

    def test_kids_riding_on_sunrise_slot_is_rejected(self, _closure):
        # החלפת ה-ID לפעילות אחרת לגמרי על תור של זריחה
        self._post(self.sunrise_slot, self.kids, 1)
        self.assertFalse(Payment.objects.exists())

    def test_group_sunrise_on_its_own_slot_is_allowed(self, _closure):
        self._post(self.sunrise_slot, self.sunrise_group, 3)
        self.assertEqual(Payment.objects.get().amount_agorot, 350 * 3 * 100)
