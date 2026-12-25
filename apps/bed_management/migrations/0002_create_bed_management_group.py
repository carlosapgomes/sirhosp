"""Create the Gestão de Leitos Django group idempotently.

Idempotent: safe to reapply. Creates no users and no patient content.
"""

from __future__ import annotations

from django.db import migrations


def create_bed_management_group(apps, schema_editor) -> None:
    Group = apps.get_model("auth", "Group")
    Group.objects.get_or_create(name="Gestão de Leitos")


class Migration(migrations.Migration):
    dependencies = [
        ("bed_management", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(
            create_bed_management_group,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
