"""Join the two equivalent 0052 merge migrations from parallel branches."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("logsheet", "0052_merge_tow_scheme_and_operational_permissions"),
        ("logsheet", "0052_merge_towplane_charge_and_permissions"),
    ]

    operations = []
