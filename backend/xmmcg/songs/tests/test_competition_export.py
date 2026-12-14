from datetime import timedelta
from io import BytesIO

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from songs.exports import export_competition_table
from songs.models import Competition, PeerReview, PeerReviewAllocation
from songs.reviews import review_display_titles
from .test_peer_review_allocation import make_chart, make_competition, make_user


class CompetitionTableTests(TestCase):
    def setUp(self):
        self.competition = make_competition()
        self.author = make_user("uploader")

    def workbook(self):
        return load_workbook(BytesIO(export_competition_table(self.competition)))

    def test_no_submissions_still_produces_headers(self):
        book = self.workbook()
        self.assertEqual(book.active.max_row, 2)
        self.assertEqual(book.active["F2"].value, "去高低均分")
        self.assertEqual(book["评分人对照"].max_row, 2)
        self.assertEqual(book["谱师反查"].max_row, 2)

    def test_edition_order_matches_review_page_and_includes_all_authors(self):
        other = Competition.objects.create(name="往届", status="archived")
        old = make_chart(self.author, "其他届", other)
        PeerReview.objects.create(chart=old, reviewer=make_user("old"), score=50)
        draft = make_chart(self.author, "历史半成品")
        draft.status = "archived"
        draft.save()
        last = make_chart(self.author, "同名曲")
        first = make_chart(self.author, "同名曲")
        second = make_chart(self.author, "另一首")
        last.submitted_at = second.created_at + timedelta(days=1)
        last.save()
        first.maidata_designer = "文件署名"
        first.designer = "网站署名"
        first.save()
        first.contributors.add(make_user("bob"), make_user("amy"))
        second.contributors.clear()
        self.author.profile.preferred_name = "资料署名"
        self.author.profile.save()

        with self.assertNumQueries(4):
            book = self.workbook()
        self.assertEqual(book.sheetnames, ["比赛汇总", "评分人对照", "谱师反查"])
        rows = list(book["比赛汇总"].values)
        self.assertEqual(rows[1][:4], ("ID", "曲名", "谱师名义", "谱师"))
        self.assertEqual(
            rows[2:],
            [
                (1, "同名曲", "文件署名", "uploader、amy、bob", 0, None, 0),
                (2, "另一首", None, "uploader", 0, None, 0),
                (3, "同名曲", None, "uploader", 0, None, 0),
            ],
        )
        self.assertEqual(book["评分人对照"].max_row, 2)
        author_sheet = book["谱师反查"]
        self.assertEqual(author_sheet.auto_filter.ref, "A2:E7")
        self.assertEqual(
            list(author_sheet.values)[1:],
            [
                ("谱师账号", "谱面ID", "曲名", "谱师名义", "参与方式"),
                ("amy", 1, "同名曲", "文件署名", "合作谱师"),
                ("bob", 1, "同名曲", "文件署名", "合作谱师"),
                ("uploader", 1, "同名曲", "文件署名", "合作投稿者"),
                ("uploader", 2, "另一首", None, "独立投稿"),
                ("uploader", 3, "同名曲", None, "独立投稿"),
            ],
        )
        self.assertEqual(
            list(review_display_titles(self.competition)),
            [first.pk, second.pk, last.pk],
        )

    def test_reverse_lookup_groups_uploads_and_collaborations_by_account(self):
        partner = make_user("partner")
        first = make_chart(self.author, "第一首")
        first.contributors.add(partner)
        second = make_chart(partner, "第二首")
        second.contributors.add(self.author)
        make_chart(partner, "第三首")
        rows = list(self.workbook()["谱师反查"].values)[2:]
        self.assertEqual(
            [(row[0], row[1], row[4]) for row in rows],
            [
                ("partner", 1, "合作谱师"),
                ("partner", 2, "合作投稿者"),
                ("partner", 3, "独立投稿"),
                ("uploader", 1, "合作投稿者"),
                ("uploader", 2, "合作谱师"),
            ],
        )

    def test_partial_and_extra_reviews_are_anonymous_and_lookup_is_removable(self):
        chart = make_chart(self.author)
        make_chart(self.author, "未评分")
        reviewers = [make_user(f"judge-{i}") for i in range(5)]
        for index, reviewer in enumerate(reviewers):
            # 末位只有任务，首位仅做额外评分。两个最低分只去掉一个。
            allocation = None
            if index:
                allocation = PeerReviewAllocation.objects.create(
                    chart=chart, reviewer=reviewer
                )
            if index < 4:
                PeerReview.objects.create(
                    chart=chart,
                    reviewer=reviewer,
                    allocation=allocation,
                    score=[0, 0, "40.50", 50][index],
                    comment=f"评语{index}",
                    favorite=index == 1,
                )
        book = self.workbook()
        sheet = book["比赛汇总"]
        aliases = {
            uid: alias for alias, uid, name in list(book["评分人对照"].values)[2:]
        }
        self.assertEqual(list(aliases.values()), [1, 2, 3, 4, 5])
        self.assertEqual(list(sheet.values)[0][7::2], (1, 2, 3, 4, 5))
        columns = {cell.value: cell.column for cell in sheet[1] if cell.value}
        self.assertEqual(list(sheet.values)[2][4:7], (4, 20.25, 1))
        self.assertEqual(list(sheet.values)[3][4:7], (0, None, 0))
        for i, reviewer in enumerate(reviewers):
            col = columns[aliases[reviewer.pk]]
            self.assertEqual(
                (sheet.cell(2, col).value, sheet.cell(2, col + 1).value),
                ("评分", "评语"),
            )
            self.assertEqual(sheet.cell(3, col).value, [0, 0, 40.5, 50, None][i])
            self.assertEqual(
                sheet.cell(3, col + 1).value, f"评语{i}" if i < 4 else None
            )
            self.assertIsNone(sheet.cell(4, col).value)
        del book["评分人对照"]
        output = BytesIO()
        book.save(output)
        public = load_workbook(output, data_only=True)
        self.assertEqual(list(public.active.values), list(sheet.values))
        self.assertEqual(list(public["谱师反查"].values), list(book["谱师反查"].values))
        self.assertNotIn("judge-", str(list(public.active.values)))

    def test_alias_stays_with_reviewer_as_more_scores_arrive(self):
        first = make_chart(self.author, "第一首")
        second = make_chart(self.author, "第二首")
        extra = make_user("extra")
        reviewer = make_user("reviewer")
        allocation = PeerReviewAllocation.objects.create(chart=first, reviewer=reviewer)
        initial = self.workbook().active
        self.assertEqual(initial["H1"].value, 1)
        self.assertIsNone(initial["F3"].value)
        PeerReview.objects.create(chart=second, reviewer=extra, score="41.50")
        PeerReview.objects.create(
            chart=first, reviewer=reviewer, allocation=allocation, score=0
        )
        PeerReview.objects.create(chart=second, reviewer=reviewer, score=30)
        updated = self.workbook()
        self.assertEqual(
            list(updated["评分人对照"].values)[2:],
            [(1, reviewer.pk, "reviewer"), (2, extra.pk, "extra")],
        )
        self.assertEqual(updated.active["F3"].value, 0)
        self.assertEqual(updated.active["F4"].value, 35.75)
        columns = {cell.value: cell.column for cell in updated.active[1] if cell.value}
        col = columns[initial["H1"].value]
        self.assertEqual(updated.active.cell(3, col).value, 0)
        self.assertEqual(updated.active.cell(4, col).value, 30)

    def test_export_keeps_text_literal_and_ids_restart_each_competition(self):
        other = Competition.objects.create(name="另一届", status="archived")
        reviewer = make_user("reviewer")
        for competition in (self.competition, other):
            chart = make_chart(self.author, "=1+2", competition)
            chart.maidata_designer = "@署名\x0b"
            chart.save()
            PeerReview.objects.create(
                chart=chart, reviewer=reviewer, score=1, comment="=A1\n短评"
            )
            book = load_workbook(BytesIO(export_competition_table(competition)))
            sheet = book.active
            self.assertEqual(sheet["B3"].value, "=1+2")
            self.assertEqual(sheet["C3"].value, "@署名")
            self.assertEqual(sheet["I3"].value, "=A1\n短评")
            self.assertEqual(sheet["I3"].data_type, "s")
            self.assertEqual(book["谱师反查"]["C3"].data_type, "s")
            self.assertEqual(sheet["H1"].value, 1)
            self.assertEqual(
                tuple(book["评分人对照"].values)[2],
                (sheet["H1"].value, reviewer.pk, reviewer.username),
            )


class CompetitionTableAdminTests(TestCase):
    def setUp(self):
        self.staff = make_user("staff")
        self.staff.is_staff = True
        self.staff.save()
        self.client.force_login(self.staff)
        self.competition = Competition.objects.create(
            name="已归档", status="archived", reviews_open=False
        )
        self.url = reverse("admin:competition_export_table", args=[self.competition.pk])
        self.list_url = reverse("admin:songs_competition_changelist")

    def select(self, *ids):
        return self.client.post(
            self.list_url,
            {
                "action": "export_selected_competition",
                "_selected_action": ids,
            },
            follow=True,
        )

    def test_detail_and_list_require_view_permission_and_export_only_one_edition(self):
        make_chart(self.staff, "当前届")
        make_chart(self.staff, "选中届", self.competition)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.select(self.competition.pk).status_code, 403)
        self.staff.user_permissions.add(
            Permission.objects.get(codename="view_competition")
        )
        detail = reverse("admin:songs_competition_change", args=[self.competition.pk])
        self.assertContains(self.client.get(detail), self.url)
        self.assertContains(self.client.get(self.list_url), "导出比赛表格")
        for response in (self.client.get(self.url), self.select(self.competition.pk)):
            self.assertEqual(response.status_code, 200)
            self.assertIn(
                f'filename="competition-{self.competition.pk}.xlsx"',
                response["Content-Disposition"],
            )
            book = load_workbook(BytesIO(response.content))
            self.assertEqual(book.active.max_row, 3)
            self.assertEqual(book.active["B3"].value, "选中届")
        self.assertContains(
            self.select(self.competition.pk, Competition.current().pk),
            "请只选择一届比赛导出",
        )
