"""按届导出匿名评分及独立对照表，另保留原有实名评分双表。"""

import io
from collections import defaultdict
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Chart, Competition, PeerReview, PeerReviewAllocation
from .reviews import submitted_charts_in_order

# 样式常量
_FILL_TITLE = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
_FILL_HEADER = PatternFill(start_color="BDD7EE", end_color="BDD7EE", fill_type="solid")
_FILL_SUBHDR = PatternFill(start_color="DEEAF1", end_color="DEEAF1", fill_type="solid")
_FILL_ROW_ODD = PatternFill(fill_type=None)
_FILL_ROW_EVEN = PatternFill(
    start_color="F2F2F2", end_color="F2F2F2", fill_type="solid"
)

_FONT_TITLE = Font(bold=True, size=13, color="FFFFFF")
_FONT_HEADER = Font(bold=True, size=10)
_ALIGN_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_ALIGN_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------


def safe_cell(value):
    # 文本保持原样显示，避免被 Excel 当作公式执行。
    return (
        "'" + value
        if isinstance(value, str) and value.startswith(("=", "+", "-", "@"))
        else value
    )


def export_competition_table(competition: Competition) -> bytes:
    """按当前进度导出整届比赛，不依赖活跃比赛、评分开关或完成度。"""
    charts = list(
        submitted_charts_in_order(competition)
        .select_related("user")
        .prefetch_related("contributors")
    )
    reviewers, reviews = _competition_reviews([chart.pk for chart in charts])
    workbook = Workbook()
    summary = workbook.active
    summary.title = "比赛汇总"
    columns = _competition_headers(summary, competition.name, reviewers)
    by_author = defaultdict(list)

    for position, chart in enumerate(charts, 1):
        row = position + 2
        authors = [chart.user.username] + sorted(
            user.username
            for user in chart.contributors.all()
            if user.pk != chart.user_id
        )
        for name in authors:
            if len(authors) == 1:
                role = "独立投稿"
            else:
                role = "合作投稿者" if name == chart.user.username else "合作谱师"
            by_author[name].append(
                (position, chart.title, chart.maidata_designer, role)
            )
        entries = reviews[chart.pk]
        _write_cells(
            summary,
            row,
            1,
            [
                position,
                chart.title,
                chart.maidata_designer,
                "、".join(authors),
                len(entries),
                trimmed_mean([r["score"] for r in entries]),
                sum(r["favorite"] for r in entries),
            ],
        )
        # 只创建有评分的单元格，避免为每张谱面分配整届的空单元格。
        for review in entries:
            col = columns[review["reviewer_id"]]
            _write_cells(summary, row, col, [review["score"], review["comment"]])
    summary.auto_filter.ref = (
        f"A2:{get_column_letter(summary.max_column)}{summary.max_row}"
    )

    lookup = _lookup_sheet(
        workbook,
        "评分人对照",
        "含评分人身份，公开前请删除本表",
        ["匿名ID", "账号ID", "用户名"],
        [16, 14, 32],
        reviewers,
    )
    lookup.sheet_properties.tabColor = "DC6B26"

    _lookup_sheet(
        workbook,
        "谱师反查",
        "谱师参与的谱面",
        ["谱师账号", "谱面ID", "曲名", "谱师名义", "参与方式"],
        [24, 12, 30, 26, 18],
        (
            (name, *entry)
            for name in sorted(by_author, key=str.casefold)
            for entry in by_author[name]
        ),
    )

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _competition_reviews(chart_ids):
    # 已分配但未交卷的评分人也有列。额外评分可能没有对应任务。
    events = list(
        PeerReviewAllocation.objects.filter(chart_id__in=chart_ids)
        .order_by()
        .values_list("allocated_at", "reviewer_id", "reviewer__username")
    )
    reviews = defaultdict(list)
    for review in (
        PeerReview.objects.filter(chart_id__in=chart_ids)
        .order_by()
        .values(
            "chart_id",
            "created_at",
            "reviewer_id",
            "reviewer__username",
            "score",
            "comment",
            "favorite",
        )
    ):
        events.append(
            (review["created_at"], review["reviewer_id"], review["reviewer__username"])
        )
        reviews[review["chart_id"]].append(review)

    # 按本届首次收到任务或提交评分的时间编号，后加入的评分人排在已有编号之后。
    names = {}
    for _, uid, name in sorted(events):
        names.setdefault(uid, name)
    reviewers = [(alias, uid, names[uid]) for alias, uid in enumerate(names, 1)]
    return reviewers, reviews


def _competition_headers(summary, name, reviewers):
    headers = ["ID", "曲名", "谱师名义", "谱师", "评分数", "去高低均分", "真爱票数"]
    widths = [9, 30, 26, 28, 12, 17, 13]
    _style_title_row(summary, 1, len(headers), f"比赛汇总（{_excel_text(name)}）")
    summary.append(headers)
    for cell in summary[2]:
        _style_header_cell(cell)
    columns = {}
    for alias, uid, _ in reviewers:
        col = len(widths) + 1
        columns[uid] = col
        summary.merge_cells(
            start_row=1, end_row=1, start_column=col, end_column=col + 1
        )
        _style_header_cell(summary.cell(1, col, alias))
        _style_header_cell(summary.cell(2, col, "评分"), _FILL_SUBHDR)
        _style_header_cell(summary.cell(2, col + 1, "评语"), _FILL_SUBHDR)
        widths.extend([12, 44])
    _set_col_widths(summary, widths)
    summary.freeze_panes = "C3"
    summary.row_dimensions[2].height = 21
    return columns


def _lookup_sheet(workbook, name, title, headers, widths, rows):
    sheet = workbook.create_sheet(name)
    _style_title_row(sheet, 1, len(headers), title)
    sheet.append(headers)
    for cell in sheet[2]:
        _style_header_cell(cell)
    _set_col_widths(sheet, widths)
    sheet.freeze_panes = "A3"
    sheet.row_dimensions[2].height = 21
    for row, values in enumerate(rows, 3):
        _write_cells(sheet, row, 1, values)
    sheet.auto_filter.ref = f"A2:{get_column_letter(len(headers))}{sheet.max_row}"
    return sheet


def _excel_text(value):
    # 谱面文件和评语可能含有 XML 不接受的控制字符。
    return (
        ILLEGAL_CHARACTERS_RE.sub("", value).replace("\ufffe", "").replace("\uffff", "")
    )


def _write_cells(sheet, row, column, values):
    for col, value in enumerate(values, column):
        cell = sheet.cell(row, col)
        if isinstance(value, str):
            cell.value = _excel_text(value)
            # 显式存为文本，保留以 = 等符号开头的原文，避免 Excel 执行公式。
            cell.data_type = "s"
            cell.alignment = _ALIGN_LEFT
        else:
            cell.value = value
            cell.alignment = _ALIGN_CENTER
            if isinstance(value, Decimal):
                cell.number_format = "0.00"
        if row % 2 == 0:
            cell.fill = _FILL_ROW_EVEN


def export_peer_review_scores(chart_ids=None, *, competition=None) -> bytes:
    """保留原有中文双工作表、列分组、格式、排序及署名优先级。"""
    if chart_ids is None and competition is None:
        competition = Competition.current()
    charts_qs = (
        Chart.objects.select_related("user", "user__profile")
        .filter(status="submitted")
        .order_by("id")
    )
    if chart_ids is not None:
        charts_qs = charts_qs.filter(id__in=chart_ids)
    if chart_ids is None:
        charts_qs = charts_qs.filter(competition=competition)
    charts = list(charts_qs)
    records = (
        PeerReview.objects.filter(chart_id__in=[chart.pk for chart in charts])
        .order_by("chart_id", "reviewer__username", "created_at", "id")
        .values("chart_id", "reviewer__username", "score", "comment", "favorite")
    )
    chart_reviews = defaultdict(dict)
    reviewer_names = set()
    for review in records:
        name = review["reviewer__username"]
        chart_reviews[review["chart_id"]][name] = review
        reviewer_names.add(name)
    reviewers = sorted(reviewer_names)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "评分"
    _build_scores_sheet(sheet, charts, chart_reviews, reviewers, "")
    sheet = workbook.create_sheet(title="评分与评语")
    _build_scores_comments_sheet(sheet, charts, chart_reviews, reviewers, "")
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------

_META_COLS = ["谱面ID", "歌曲名", "谱师"]  # 固定的左侧列
_N_META = len(_META_COLS)


def _style_title_row(ws, row_idx: int, total_cols: int, text: str):
    """合并第 row_idx 行所有列并应用标题样式。"""
    ws.merge_cells(
        start_row=row_idx,
        start_column=1,
        end_row=row_idx,
        end_column=total_cols,
    )
    cell = ws.cell(row=row_idx, column=1, value=text)
    cell.font = _FONT_TITLE
    cell.fill = _FILL_TITLE
    cell.alignment = _ALIGN_CENTER
    ws.row_dimensions[row_idx].height = 22


def _style_header_cell(cell, fill=None):
    cell.font = _FONT_HEADER
    cell.fill = fill or _FILL_HEADER
    cell.alignment = _ALIGN_CENTER


def _preferred_name(user, fallback: str) -> str:
    """优先返回 UserProfile.preferred_name，不存在时用 fallback。"""
    try:
        pn = user.profile.preferred_name
        if pn:
            return pn
    except Exception:
        pass
    return fallback


def trimmed_mean(scores: list) -> Decimal | None:
    """去掉最高分和最低分后的平均值（各去一个）。
    - n >= 3：去一高一低后平均，保留两位小数
    - n == 2：直接平均两分
    - n <= 1：原值或 None
    """
    valid = [Decimal(str(s)) for s in scores if s is not None]
    if not valid:
        return None
    if len(valid) <= 2:
        return round(sum(valid) / len(valid), 2)
    trimmed = sorted(valid)[1:-1]
    return round(sum(trimmed) / len(trimmed), 2)


def _meta_row_data(chart) -> list:
    # 与原导出一致：优先资料中的谱师名义，未设置时使用用户名。
    name = _preferred_name(chart.user, chart.user.username)
    return [chart.id, safe_cell(chart.title), safe_cell(name)]


# --- Sheet 1：纯评分 ---


def _build_scores_sheet(ws, charts, chart_reviews, reviewers, title_suffix):
    """
    结构：
      行1：标题（合并）
      行2：谱面ID | 歌曲名 | 谱师名 | reviewer1 | reviewer2 | … | 真爱票数
      行3+：数据
    """
    total_cols = _N_META + len(reviewers) + 2  # +1 去高低均分 +1 真爱票数

    # 标题行
    _style_title_row(ws, 1, total_cols, f"互评评分表{title_suffix}")

    # 列头行
    header = (
        _META_COLS
        + [safe_cell(name) for name in reviewers]
        + ["去高低均分", "真爱票数"]
    )
    ws.append(header)
    for col_idx, cell in enumerate(ws[2], start=1):
        _style_header_cell(cell)

    # 数据行
    for data_row_idx, chart in enumerate(charts, start=1):
        rv = chart_reviews[chart.id]
        scores = [rv[u]["score"] if u in rv else None for u in reviewers]
        trimmed = trimmed_mean(scores)
        fav_count = sum(1 for u in rv.values() if u["favorite"])
        row = _meta_row_data(chart) + scores + [trimmed, fav_count]
        ws.append(row)
        # 隔行底色
        if data_row_idx % 2 == 0:
            for cell in ws[2 + data_row_idx]:
                cell.fill = _FILL_ROW_EVEN

    # 列宽
    col_widths = [8, 28, 16] + [12] * len(reviewers) + [12, 10]
    _set_col_widths(ws, col_widths)

    # 冻结前两行和前三列
    ws.freeze_panes = ws.cell(row=3, column=_N_META + 1)


# --- Sheet 2：评分 + 评语 ---


def _build_scores_comments_sheet(ws, charts, chart_reviews, reviewers, title_suffix):
    """
    结构：
      行1：标题（合并）
      行2：谱面ID | 歌曲名 | 谱师名 | ← reviewer1 (合并2列) → | ← reviewer2 → | … | 真爱票数
      行3：(空) | (空) | (空) | 评分 | 评语 | 评分 | 评语 | … | (空)
      行4+：数据
    """
    n_rv = len(reviewers)
    total_cols = _N_META + n_rv * 2 + 2  # 每人占2列 + 去高低均分 + 真爱票数

    # 标题行
    _style_title_row(ws, 1, total_cols, f"互评评分与评语表{title_suffix}")

    # 第2行：合并每位评分人的双列，写入用户名
    ws.append([""] * total_cols)  # 占一行
    # 固定元信息列表头
    for col_idx, label in enumerate(_META_COLS, start=1):
        cell = ws.cell(row=2, column=col_idx, value=label)
        _style_header_cell(cell)
    # 合并每位评分人占的两列
    for rv_idx, uname in enumerate(reviewers):
        col_start = _N_META + rv_idx * 2 + 1
        col_end = col_start + 1
        ws.merge_cells(
            start_row=2, start_column=col_start, end_row=2, end_column=col_end
        )
        cell = ws.cell(row=2, column=col_start, value=safe_cell(uname))
        _style_header_cell(cell)
    # 去高低均分列头（跨行2-3合并）
    trimmed_col = _N_META + n_rv * 2 + 1
    ws.merge_cells(
        start_row=2, start_column=trimmed_col, end_row=3, end_column=trimmed_col
    )
    cell = ws.cell(row=2, column=trimmed_col, value="去高低均分")
    _style_header_cell(cell)
    # 真爱票数列头（跨行2-3合并）
    fav_col = _N_META + n_rv * 2 + 2
    ws.merge_cells(start_row=2, start_column=fav_col, end_row=3, end_column=fav_col)
    cell = ws.cell(row=2, column=fav_col, value="真爱票数")
    _style_header_cell(cell)
    ws.row_dimensions[2].height = 18

    # 第3行：评分 / 评语 子表头
    subheader = [""] * _N_META
    for _ in reviewers:
        subheader += ["评分", "评语"]
    subheader += ["", ""]  # 去高低均分和真爱票数已合并
    ws.append(subheader)
    for col_idx, cell in enumerate(ws[3], start=1):
        if cell.value:
            _style_header_cell(cell, fill=_FILL_SUBHDR)
        else:
            cell.fill = _FILL_SUBHDR
    ws.row_dimensions[3].height = 16

    # 数据行（从第4行起）
    for data_row_idx, chart in enumerate(charts, start=1):
        rv = chart_reviews[chart.id]
        interleaved = []
        for uname in reviewers:
            if uname in rv:
                interleaved.append(rv[uname]["score"])
                interleaved.append(safe_cell(rv[uname]["comment"] or ""))
            else:
                interleaved += [None, None]
        scores_only = [rv[u]["score"] if u in rv else None for u in reviewers]
        trimmed = trimmed_mean(scores_only)
        fav_count = sum(1 for u in rv.values() if u["favorite"])
        row = _meta_row_data(chart) + interleaved + [trimmed, fav_count]
        ws.append(row)
        if data_row_idx % 2 == 0:
            for cell in ws[3 + data_row_idx]:
                cell.fill = _FILL_ROW_EVEN

    # 列宽
    col_widths = [8, 28, 16]
    for _ in reviewers:
        col_widths += [10, 32]
    col_widths += [12, 10]
    _set_col_widths(ws, col_widths)

    # 冻结前3行和前3列
    ws.freeze_panes = ws.cell(row=4, column=_N_META + 1)


def _set_col_widths(ws, widths: list[int]):
    for col_idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width
