"""读取谱面内的署名，保留网站填写的名义和原始文件。"""

import logging
import re

logger = logging.getLogger(__name__)
DESIGNER_LINE = re.compile(r"^[^\S\r\n]*&des[^\S\r\n]*=([^\r\n]*)", re.MULTILINE)


def parse_maidata_designer(content):
    match = DESIGNER_LINE.search(content.decode("utf-8-sig"))
    return match.group(1).strip() if match else ""


def backfill_maidata_designers(queryset):
    updated = 0
    failed = []
    for chart in (
        queryset.exclude(chart_file="")
        .exclude(chart_file__isnull=True)
        .only("pk", "chart_file", "maidata_designer")
        .order_by("pk")
        .iterator(chunk_size=100)
    ):
        try:
            with chart.chart_file.open("rb") as source:
                designer = parse_maidata_designer(source.read())
        except Exception as error:
            failed.append(chart.pk)
            logger.warning(
                "谱面 #%s 的 maidata 名义读取失败：%s；"
                "修复文件后可运行 backfill_maidata_designers 重试",
                chart.pk,
                error,
            )
            continue
        # 对象读取在写事务外；避免覆盖读取期间由后台替换文件得到的新名义。
        updated += (
            queryset.model.objects.using(queryset.db)
            .filter(
                pk=chart.pk,
                chart_file=chart.chart_file.name,
                maidata_designer=chart.maidata_designer,
            )
            .update(maidata_designer=designer)
        )
    return {"updated": updated, "failed": failed}
