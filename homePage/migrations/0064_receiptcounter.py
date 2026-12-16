import re

from django.db import migrations, models


def init_counter(apps, schema_editor):
    """המונה ממשיך מהמספר הגבוה ביותר שכבר קיים (A-NNNNNN), כדי שקבלה חדשה לא תתנגש בקיימת."""
    Receipt = apps.get_model("homePage", "Receipt")
    ReceiptCounter = apps.get_model("homePage", "ReceiptCounter")
    highest = 0
    for number in Receipt.objects.filter(receipt_number__startswith="A-").values_list("receipt_number", flat=True):
        m = re.fullmatch(r"A-(\d+)", number)
        if m:
            highest = max(highest, int(m.group(1)))
    ReceiptCounter.objects.update_or_create(pk=1, defaults={"last_number": highest})


class Migration(migrations.Migration):

    dependencies = [
        ("homePage", "0063_accountant_group"),
    ]

    operations = [
        migrations.CreateModel(
            name="ReceiptCounter",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("last_number", models.PositiveIntegerField(default=0, verbose_name="מספר הקבלה האחרון שהוקצה")),
            ],
            options={"verbose_name": "מונה קבלות", "verbose_name_plural": "מונה קבלות"},
        ),
        migrations.RunPython(init_counter, migrations.RunPython.noop),
    ]
