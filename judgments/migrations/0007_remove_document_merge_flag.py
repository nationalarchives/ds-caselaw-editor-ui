from django.db import migrations


def remove_document_merge_flag(apps, schema_editor):
    Flag = apps.get_model("waffle", "Flag")
    Flag.objects.filter(name="document_merge").delete()


def restore_document_merge_flag(apps, schema_editor):
    Flag = apps.get_model("waffle", "Flag")
    Flag.objects.get_or_create(
        name="document_merge",
        defaults={
            "everyone": False,
            "superusers": False,
            "staff": False,
            "authenticated": False,
            "note": "Allow editors to merge one document into another.",
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ("judgments", "0006_remove_metadata_aside_judges_flag"),
        ("waffle", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(remove_document_merge_flag, restore_document_merge_flag),
    ]
