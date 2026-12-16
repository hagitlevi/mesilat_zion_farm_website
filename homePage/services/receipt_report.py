"""
דוח הכנסות מקבלות לטווח תאריכים + ייצוא ל-Excel (לרואת החשבון).

הכל נספר לפי תאריך ההנפקה של הקבלה (created_at, בשעון ישראל).
קבלות מבוטלות מופיעות ברשימה, אבל לא נכללות בסכום ההכנסה.
הקובץ הזה רק קורא נתונים — הוא לא משנה שום קבלה.
"""
import io
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from homePage.models import Receipt

_NUMBER_RE = re.compile(r"A-(\d+)")

# כבוי זמנית: אמצעי התשלום לא מופיע בקובץ ה-Excel (לא בעמודה ולא בגיליון הסיכום).
# להחזרה — לשנות ל-True.
EXCEL_INCLUDE_PAYMENT_METHOD = False
_MONTHS_HE = ["", "ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי",
              "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]


@dataclass
class ReceiptReport:
    date_from: date
    date_to: date
    receipts: list = field(default_factory=list)       # כל הקבלות בטווח, לפי מספר
    valid_count: int = 0
    void_count: int = 0
    valid_total: Decimal = Decimal("0")
    void_total: Decimal = Decimal("0")
    by_method: list = field(default_factory=list)      # [(שם אמצעי תשלום, כמות, סכום)] — תקפות בלבד
    by_month: list = field(default_factory=list)       # [("נובמבר 2026", כמות, סכום)] — תקפות בלבד
    first_number: str = ""
    last_number: str = ""
    missing_numbers: list = field(default_factory=list)  # מספרים שחסרים ברצף בתוך הטווח

    @property
    def total_count(self):
        return self.valid_count + self.void_count


def _local_day_bounds(date_from, date_to):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(date_from, time.min), tz)
    end = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min), tz)
    return start, end


def _number_of(receipt):
    m = _NUMBER_RE.fullmatch(receipt.receipt_number or "")
    return int(m.group(1)) if m else None


def build_receipt_report(date_from, date_to) -> ReceiptReport:
    start, end = _local_day_bounds(date_from, date_to)
    qs = Receipt.objects.filter(created_at__gte=start, created_at__lt=end)
    valid = qs.filter(is_void=False)
    void = qs.filter(is_void=True)

    report = ReceiptReport(date_from=date_from, date_to=date_to)
    report.receipts = sorted(qs, key=lambda r: (_number_of(r) is None, _number_of(r) or 0, r.pk))
    report.valid_count = valid.count()
    report.void_count = void.count()
    report.valid_total = valid.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    report.void_total = void.aggregate(s=Sum("amount"))["s"] or Decimal("0")

    labels = dict(Receipt.PAYMENT_METHOD_CHOICES)
    rows = valid.values("payment_method").annotate(n=Count("id"), s=Sum("amount"))
    by_method = {r["payment_method"]: (r["n"], r["s"] or Decimal("0")) for r in rows}
    report.by_method = [
        (labels[code], *by_method[code]) for code, _ in Receipt.PAYMENT_METHOD_CHOICES if code in by_method
    ]

    months = OrderedDict()
    for r in sorted((r for r in report.receipts if not r.is_void), key=lambda r: r.created_at):
        local = timezone.localtime(r.created_at)
        key = (local.year, local.month)
        n, s = months.get(key, (0, Decimal("0")))
        months[key] = (n + 1, s + r.amount)
    report.by_month = [(f"{_MONTHS_HE[m]} {y}", n, s) for (y, m), (n, s) in months.items()]

    # בדיקת רצף: בין המספר הנמוך לגבוה בטווח, אילו מספרים לא קיימים בכלל (בשום תאריך)
    numbers = sorted(n for n in (_number_of(r) for r in report.receipts) if n is not None)
    if numbers:
        report.first_number = f"A-{numbers[0]:06d}"
        report.last_number = f"A-{numbers[-1]:06d}"
        expected = {f"A-{n:06d}" for n in range(numbers[0], numbers[-1] + 1)}
        existing = set(Receipt.objects.filter(receipt_number__in=expected).values_list("receipt_number", flat=True))
        report.missing_numbers = sorted(expected - existing)
    return report


def _receipt_description(receipt):
    return " + ".join((i.get("description") or "").strip() for i in (receipt.items or []) if i.get("description"))


def build_receipt_report_xlsx(report: ReceiptReport) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="F1E6D3")
    void_font = Font(color="A0A0A0", strike=True)
    thin = Side(style="thin", color="D9CBB5")
    money = '#,##0.00 "₪"'
    period = f"{report.date_from:%d/%m/%Y} – {report.date_to:%d/%m/%Y}"

    # ─── גיליון 1: כל הקבלות ───
    ws = wb.active
    ws.title = "קבלות"
    ws.sheet_view.rightToLeft = True
    headers = ["מס' קבלה", "תאריך הנפקה", "שעה", "סכום", "שם לקוח", "תיאור", "אמצעי תשלום", "סטטוס"]
    widths = [14, 14, 8, 13, 24, 40, 15, 11]
    if not EXCEL_INCLUDE_PAYMENT_METHOD:
        del headers[6], widths[6]
    ws.append(headers)
    for col, w in enumerate(widths, 1):
        cell = ws.cell(row=1, column=col)
        cell.font, cell.fill = bold, head_fill
        cell.border = Border(bottom=thin)
        ws.column_dimensions[get_column_letter(col)].width = w

    for r in report.receipts:
        local = timezone.localtime(r.created_at)
        values = [
            r.receipt_number, local.date(), local.time().replace(second=0, microsecond=0), float(r.amount),
            r.customer_name, _receipt_description(r), r.get_payment_method_display(),
            "מבוטלת" if r.is_void else "תקפה",
        ]
        if not EXCEL_INCLUDE_PAYMENT_METHOD:
            del values[6]
        ws.append(values)
        row = ws.max_row
        ws.cell(row=row, column=2).number_format = "dd/mm/yyyy"
        ws.cell(row=row, column=3).number_format = "hh:mm"
        ws.cell(row=row, column=4).number_format = money
        if r.is_void:
            for col in range(1, len(headers) + 1):
                ws.cell(row=row, column=col).font = void_font

    last_data_row = ws.max_row
    ws.freeze_panes = "A2"
    if report.receipts:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last_data_row}"

    ws.append([])
    for label, value, fmt in [
        ("סה״כ הכנסה (קבלות תקפות)", float(report.valid_total), money),
        ("קבלות תקפות", report.valid_count, None),
        ("קבלות מבוטלות (לא נכללות בסכום)", report.void_count, None),
    ]:
        ws.append([label, None, None, value])
        row = ws.max_row
        ws.cell(row=row, column=1).font = bold
        ws.cell(row=row, column=4).font = bold
        if fmt:
            ws.cell(row=row, column=4).number_format = fmt

    # ─── גיליון 2: סיכום ───
    s = wb.create_sheet("סיכום")
    s.sheet_view.rightToLeft = True
    s.column_dimensions["A"].width = 34
    s.column_dimensions["B"].width = 14
    s.column_dimensions["C"].width = 16

    def title(text):
        s.append([text])
        s.cell(row=s.max_row, column=1).font = Font(bold=True, size=12)

    def pair(label, value, fmt=None):
        s.append([label, value])
        if fmt:
            s.cell(row=s.max_row, column=2).number_format = fmt

    s.append(["דוח הכנסות — חוות מסילת ציון"])
    s.cell(row=1, column=1).font = Font(bold=True, size=14)
    pair("תקופה", period)
    pair("הופק בתאריך", timezone.localtime().strftime("%d/%m/%Y %H:%M"))
    s.append([])
    title("סיכום")
    pair("סה״כ הכנסה (קבלות תקפות)", float(report.valid_total), money)
    pair("קבלות שהונפקו", report.total_count)
    pair("מתוכן תקפות", report.valid_count)
    pair("מתוכן מבוטלות", report.void_count)
    pair("סכום הקבלות המבוטלות (לא נכלל)", float(report.void_total), money)
    if report.first_number:
        pair("טווח מספרי קבלות", f"{report.first_number} – {report.last_number}")
    if report.missing_numbers:
        pair("⚠ מספרים חסרים ברצף", ", ".join(report.missing_numbers))
        s.cell(row=s.max_row, column=1).font = Font(bold=True, color="C62828")
        s.cell(row=s.max_row, column=2).font = Font(bold=True, color="C62828")

    if report.by_method and EXCEL_INCLUDE_PAYMENT_METHOD:
        s.append([])
        title("לפי אמצעי תשלום (תקפות)")
        s.append(["אמצעי תשלום", "קבלות", "סכום"])
        for label, n, total in report.by_method:
            s.append([label, n, float(total)])
            s.cell(row=s.max_row, column=3).number_format = money

    if len(report.by_month) > 1:
        s.append([])
        title("לפי חודש (תקפות)")
        s.append(["חודש", "קבלות", "סכום"])
        for label, n, total in report.by_month:
            s.append([label, n, float(total)])
            s.cell(row=s.max_row, column=3).number_format = money

    for row in s.iter_rows():
        for cell in row:
            cell.alignment = Alignment(horizontal="right")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
