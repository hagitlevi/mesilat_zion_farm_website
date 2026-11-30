"""
המחירים בדפי הפעילויות נלקחים מה-DB (ולא כתובים קשיח ב-HTML),
ופעילות כבויה (is_active=False) לא מוצגת.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from homePage.models import Activity


def make(name, minutes, price, activity_type="none", **kw):
    return Activity.objects.create(
        name=name, description="", duration_minutes=minutes,
        price=Decimal(price), activity_type=activity_type, **kw,
    )


@patch("homePage.middleware.get_closure_status", return_value=(False, None))
class ActivityPagePricesTest(TestCase):
    def test_couple_page_shows_db_price_times_two(self, _closure):
        make("רכיבה זוגית", 30, "123", "couple")
        make("רכיבה זוגית", 120, "450", "couple_picnic")

        resp = self.client.get(reverse("couple_riding"))

        self.assertContains(resp, "246 ₪")   # 123 לאדם × 2
        self.assertContains(resp, "900 ₪")   # פיקניק 450 × 2
        self.assertContains(resp, "שעתיים עם פיקניק")

    def test_inactive_activity_is_hidden(self, _closure):
        make("רכיבה זוגית", 30, "123", "couple")
        make("רכיבה זוגית", 90, "391", "couple_picnic", is_active=False)

        resp = self.client.get(reverse("couple_riding"))

        self.assertNotContains(resp, "782 ₪")
        self.assertNotContains(resp, "שעה וחצי עם פיקניק")

    def test_group_page_lists_every_active_duration(self, _closure):
        make("רכיבת שטח", 30, "151")
        make("רכיבת שטח", 60, "222")

        resp = self.client.get(reverse("group_riding"))

        self.assertContains(resp, "151 ₪")
        self.assertContains(resp, "222 ₪")

    def test_single_price_page_uses_db_price(self, _closure):
        make("רכיבת ילדים", 10, "57")

        resp = self.client.get(reverse("children_riding"))

        self.assertContains(resp, "57 ₪")
