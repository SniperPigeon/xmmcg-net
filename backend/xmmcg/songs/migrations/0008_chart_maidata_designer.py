from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("songs", "0007_alter_collaborationconsent_used_by"),
    ]

    operations = [
        migrations.AddField(
            model_name="chart",
            name="maidata_designer",
            field=models.TextField(
                blank=True,
                default="",
                editable=False,
                help_text="从谱面文件的 &des 解析，用于评分时区分同名歌曲。",
                verbose_name="maidata 谱师名义",
            ),
        ),
    ]
