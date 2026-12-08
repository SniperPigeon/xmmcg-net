from django.core.management.base import BaseCommand, CommandError

from songs.maidata import backfill_maidata_designers
from songs.models import Chart


class Command(BaseCommand):
    help = "从已保存的 maidata.txt 补齐谱师名义；可用于重试迁移时无法读取的文件。"

    def add_arguments(self, parser):
        parser.add_argument("chart_ids", nargs="*", type=int, help="仅处理指定谱面 ID")

    def handle(self, *args, **options):
        charts = Chart.objects.filter(maidata_designer="")
        if options["chart_ids"]:
            charts = charts.filter(pk__in=options["chart_ids"])
        result = backfill_maidata_designers(charts)
        self.stdout.write(f"已解析 {result['updated']} 张谱面")
        if result["failed"]:
            raise CommandError(
                "以下谱面读取失败，请修复文件后重试："
                + ", ".join(map(str, result["failed"]))
            )
