from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def shekel(value):
    """6590 → '6,590.00 ₪' (פסיק אלפים קבוע, בלי תלות בהגדרות השפה)."""
    try:
        return f"{Decimal(value):,.2f} ₪"
    except (InvalidOperation, TypeError, ValueError):
        return value
