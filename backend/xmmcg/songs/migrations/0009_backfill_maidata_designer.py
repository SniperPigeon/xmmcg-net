from django.db import migrations

from songs.maidata import backfill_maidata_designers


def backfill(apps, schema_editor):
    Chart = apps.get_model("songs", "Chart")
    backfill_maidata_designers(
        Chart.objects.using(schema_editor.connection.alias).filter(maidata_designer="")
    )


class Migration(migrations.Migration):
    # 与加字段的迁移分开，读取 R2 时不持有 SQLite 写锁。
    atomic = False

    dependencies = [
        ("songs", "0008_chart_maidata_designer"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
