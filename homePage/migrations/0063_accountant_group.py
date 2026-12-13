from django.db import migrations

GROUP_NAME = "מנהלת חשבונות"


def create_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    ContentType = apps.get_model("contenttypes", "ContentType")

    # על DB חדש (למשל בטסטים) ההרשאות עוד לא נוצרו בשלב הזה — יוצרים אותן אם חסרות
    ct, _ = ContentType.objects.get_or_create(app_label="homePage", model="receipt")
    perm, _ = Permission.objects.get_or_create(
        codename="view_receipt", content_type=ct, defaults={"name": "Can view קבלה"},
    )
    group, _ = Group.objects.get_or_create(name=GROUP_NAME)
    group.permissions.set([perm])


def remove_group(apps, schema_editor):
    apps.get_model("auth", "Group").objects.filter(name=GROUP_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("homePage", "0062_activity_is_active"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [migrations.RunPython(create_group, remove_group)]
