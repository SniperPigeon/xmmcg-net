from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.http import HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone
from rest_framework.exceptions import APIException
from .models import (
    Announcement,
    Banner,
    Chart,
    CollaborationConsent,
    CompetitionPhase,
    Competition,
    LegacyRecord,
    PeerReview,
    PeerReviewAllocation,
    Song,
    SongDraw,
    SongDrawEntry,
)
from .competitions import (
    CONFIG_FIELDS,
    activate_competition,
    archive_competition,
    copy_phases,
)
from .reviews import allocate_reviews
from .draws import run_draw
from .exports import export_competition_table, export_peer_review_scores
from .majdata_service import sync_chart
from .bundles import BundleError, chart_bundle_response
from .admin_forms import ChartAdminForm, ChartAdminUploadForm
from .uploads import discard_new_assets, store_new_assets


def _xlsx_response(content, filename):
    return HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'},
    )


@admin.register(Announcement)
class AnnouncementAdmin(admin.ModelAdmin):
    list_display = ("title", "is_active", "is_pinned", "priority")
    list_editable = ("is_active", "is_pinned", "priority")


@admin.register(Banner)
class BannerAdmin(admin.ModelAdmin):
    list_display = ("title", "is_active", "priority")
    list_editable = ("is_active", "priority")


class CompetitionForm(forms.ModelForm):
    copy_from = forms.ModelChoiceField(
        queryset=Competition.objects.all(),
        required=False,
        label="复制配置来源",
        help_text="仅新建时使用；选择后沿用该届的投稿开关、评分开关和评分参数。",
    )
    include_phases = forms.BooleanField(
        required=False,
        label="同时复制阶段模板",
        help_text="复制的阶段默认停用，请调整日期并启用。不会复制作品、抽选结果或评分。",
    )

    class Meta:
        model = Competition
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields.pop("copy_from", None)
            self.fields.pop("include_phases", None)

    def clean(self):
        data = super().clean()
        if data.get("include_phases") and not data.get("copy_from"):
            self.add_error("copy_from", "请先选择要复制的比赛")
        return data


@admin.register(Competition)
class CompetitionAdmin(admin.ModelAdmin):
    form = CompetitionForm
    change_form_template = "admin/competition.html"
    list_display = ("name", "status", "activated_at", "archived_at")
    list_filter = ("status",)
    search_fields = ("name",)
    actions = ["export_selected_competition"]
    readonly_fields = ("status", "created_at", "activated_at", "archived_at")

    def get_fields(self, request, obj=None):
        fields = (
            "name",
            "status",
            *CONFIG_FIELDS,
            "created_at",
            "activated_at",
            "archived_at",
        )
        return (
            fields if obj else ("name", "copy_from", "include_phases", *CONFIG_FIELDS)
        )

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        source = form.cleaned_data.get("copy_from") if not change else None
        if source:
            for field in CONFIG_FIELDS:
                setattr(obj, field, getattr(source, field))
        super().save_model(request, obj, form, change)
        if source and form.cleaned_data.get("include_phases"):
            copy_phases(source, obj)

    def get_urls(self):
        return [
            path(
                "<int:competition_id>/activate/",
                self.admin_site.admin_view(self.activate),
                name="competition_activate",
            ),
            path(
                "<int:competition_id>/archive/",
                self.admin_site.admin_view(self.archive),
                name="competition_archive",
            ),
            path(
                "<int:competition_id>/allocate/",
                self.admin_site.admin_view(self.allocate),
                name="competition_allocate",
            ),
            path(
                "<int:competition_id>/export/",
                self.admin_site.admin_view(self.export),
                name="competition_export",
            ),
            path(
                "<int:competition_id>/export-table/",
                self.admin_site.admin_view(self.export_table),
                name="competition_export_table",
            ),
        ] + super().get_urls()

    def lifecycle(self, request, competition_id, action):
        competition = get_object_or_404(Competition, pk=competition_id)
        if competition.status == "archived" or not self.has_change_permission(
            request, competition
        ):
            raise PermissionDenied
        label, operation = (
            ("启用比赛", activate_competition)
            if action == "activate"
            else ("归档比赛", archive_competition)
        )
        if request.method == "POST":
            try:
                operation(competition.pk)
                self.message_user(request, f"{competition.name}：已{label[:2]}")
            except Exception as error:
                self.message_user(request, str(error), level=messages.ERROR)
            return redirect("admin:songs_competition_change", competition.pk)
        return TemplateResponse(
            request,
            "admin/competition_confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": label,
                "competition": competition,
                "action": action,
                "charts_count": competition.charts.count(),
                "songs_count": competition.songs.count(),
                "reviews_count": PeerReview.objects.filter(
                    chart__competition=competition
                ).count(),
            },
        )

    def activate(self, request, competition_id):
        return self.lifecycle(request, competition_id, "activate")

    def archive(self, request, competition_id):
        return self.lifecycle(request, competition_id, "archive")

    def allocate(self, request, competition_id):
        competition = get_object_or_404(Competition, pk=competition_id)
        if competition.status == "archived" or not self.has_change_permission(
            request, competition
        ):
            raise PermissionDenied
        if request.method == "POST":
            try:
                result = allocate_reviews(commit=True, competition_id=competition.pk)
                self.message_user(
                    request,
                    f"新增 {result['new_tasks']} 个评分任务；{len(result['shortfalls'])} 张谱面存在缺额",
                )
            except Exception as error:
                self.message_user(request, str(error), level=messages.ERROR)
            return redirect("admin:songs_competition_change", competition.pk)
        try:
            preview = allocate_reviews(competition_id=competition.pk)
        except Exception as error:
            preview = {"error": str(error)}
        return TemplateResponse(
            request,
            "admin/allocation_preview.html",
            {
                **self.admin_site.each_context(request),
                "title": f"{competition.name}：评分任务分配预览",
                "preview": preview,
            },
        )

    def export(self, request, competition_id):
        competition = get_object_or_404(Competition, pk=competition_id)
        if not self.has_view_permission(request, competition):
            raise PermissionDenied
        return _xlsx_response(
            export_peer_review_scores(competition=competition),
            f"scores-{competition.pk}",
        )

    @admin.action(
        description="导出比赛表格（单届，含评分人对照表）", permissions=["view"]
    )
    def export_selected_competition(self, request, queryset):
        try:
            competition = queryset.get()
        except (Competition.DoesNotExist, Competition.MultipleObjectsReturned):
            self.message_user(request, "请只选择一届比赛导出", level=messages.ERROR)
            return
        return self._table_response(request, competition)

    def export_table(self, request, competition_id):
        competition = get_object_or_404(Competition, pk=competition_id)
        return self._table_response(request, competition)

    def _table_response(self, request, competition):
        if not self.has_view_permission(request, competition):
            raise PermissionDenied
        return _xlsx_response(
            export_competition_table(competition), f"competition-{competition.pk}"
        )


@admin.register(CompetitionPhase)
class PhaseAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "competition",
        "kind",
        "start_time",
        "end_time",
        "is_active",
        "status",
    )
    list_filter = ("competition", "kind", "is_active")
    actions = ["draw_songs"]

    def has_delete_permission(self, request, obj=None):
        return (
            obj is None or obj.competition.status != "archived"
        ) and super().has_delete_permission(request, obj)

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        if queryset.filter(competition__status="archived").exists():
            raise PermissionDenied("已归档比赛的阶段不能删除")
        super().delete_queryset(request, queryset)

    @transaction.atomic
    def delete_model(self, request, obj):
        if Competition.objects.filter(
            pk=obj.competition_id, status="archived"
        ).exists():
            raise PermissionDenied("已归档比赛的阶段不能删除")
        super().delete_model(request, obj)

    @admin.action(description="执行歌曲抽选（每阶段仅一次）", permissions=["change"])
    def draw_songs(self, request, queryset):
        for phase in queryset:
            try:
                draw = run_draw(phase.pk)
                self.message_user(
                    request, f"{phase.name}：已抽选 {draw.entries.count()} 位参与者"
                )
            except Exception as error:
                self.message_user(request, str(error), level=messages.ERROR)


@admin.register(Chart)
class ChartAdmin(admin.ModelAdmin):
    form = ChartAdminForm

    list_display = (
        "id",
        "title",
        "competition",
        "designer",
        "user",
        "status",
        "net_sync_status",
    )
    list_filter = ("competition", "status", "net_sync_status")
    search_fields = ("title", "designer", "user__username")
    readonly_fields = (
        "guid",
        "submission_key",
        "created_at",
        "net_synced_at",
        "maidata_designer",
    )
    actions = ["download_charts", "retry_net", "export_scores"]

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        form = ChartAdminUploadForm(
            request.POST if request.method == "POST" else None,
            request.FILES if request.method == "POST" else None,
        )
        if request.method == "POST" and form.is_valid():
            chart = form.existing_chart
            if chart is None:
                chart = form.save(commit=False)
                chart.submission_key = form.cleaned_data["upload_key"]
                chart.submitted_at = timezone.now()
                try:
                    store_new_assets(chart)
                    with transaction.atomic():
                        authors, consents = form.validate_submission()
                        chart.save()
                        chart.contributors.set(authors)
                        CollaborationConsent.objects.filter(
                            pk__in=[row.pk for row in consents]
                        ).update(used_by=chart)
                        self.log_addition(request, chart, [{"added": {}}])
                except Exception as error:
                    discard_new_assets(chart)
                    if isinstance(error, APIException):
                        form.add_error(None, forms.ValidationError(error.detail))
                    elif isinstance(error, IntegrityError):
                        form.add_error(None, "重复投稿，请刷新谱面列表确认上传结果")
                    else:
                        raise
                else:
                    sync_chart(chart)
            if not form.errors:
                level = (
                    messages.WARNING
                    if chart.net_sync_status in {"failed", "unknown"}
                    else messages.SUCCESS
                )
                self.message_user(
                    request,
                    f"{chart.title}：已为 {chart.user} 投稿；"
                    f"Net：{chart.get_net_sync_status_display()}。{chart.net_sync_error}",
                    level=level,
                )
                if self.has_view_or_change_permission(request, chart):
                    return redirect("admin:songs_chart_change", chart.pk)
                return redirect("admin:index")
        return TemplateResponse(
            request,
            "admin/chart_upload.html",
            {
                **self.admin_site.each_context(request),
                "title": "人工上传谱面",
                "opts": self.model._meta,
                "form": form,
                **(extra_context or {}),
            },
        )

    def has_delete_permission(self, request, obj=None):
        return (
            obj is None or obj.competition.status != "archived"
        ) and super().has_delete_permission(request, obj)

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(
            objs, request
        )
        # These records are read-only individually, but belong to the chart being
        # deleted. Keep them visible in the confirmation and preserve chart checks.
        permissions.difference_update(
            model._meta.verbose_name
            for model in (CollaborationConsent, PeerReview, PeerReviewAllocation)
        )
        return deleted, counts, permissions, protected

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        if queryset.filter(competition__status="archived").exists():
            raise PermissionDenied("已归档比赛的谱面不能删除")
        super().delete_queryset(request, queryset)

    @transaction.atomic
    def delete_model(self, request, obj):
        if Competition.objects.filter(
            pk=obj.competition_id, status="archived"
        ).exists():
            raise PermissionDenied("已归档比赛的谱面不能删除")
        super().delete_model(request, obj)

    def save_model(self, request, obj, form, change):
        # Recheck in-flight synchronization inside the admin write transaction.
        current = Chart.objects.select_related("competition").get(pk=obj.pk)
        if current.net_sync_status == "syncing":
            raise PermissionDenied("谱面正在同步，不能编辑")
        assets = {"chart_file", "audio_file", "cover_image", "background_video"}
        if assets.intersection(form.changed_data):
            if current.net_sync_status in {"synced", "unknown"}:
                obj.net_sync_status = "unknown"
                obj.net_sync_error = "后台已修改素材，请人工核对并更新 Net 上的副本"
                self.message_user(request, obj.net_sync_error, level=messages.WARNING)
            else:
                obj.net_sync_status = "pending"
                obj.net_sync_error = ""
        super().save_model(request, obj, form, change)

    @admin.action(description="重试失败的 Net 同步", permissions=["change"])
    def retry_net(self, request, queryset):
        for chart in queryset:
            if chart.competition.status != "active":
                self.message_user(
                    request, f"{chart.title}：比赛未启用或已归档", level=messages.ERROR
                )
                continue
            sync_chart(chart)
            self.message_user(
                request, f"{chart.title}：{chart.get_net_sync_status_display()}"
            )

    @admin.action(description="导出评分与评语", permissions=["view"])
    def export_scores(self, request, queryset):
        return _xlsx_response(
            export_peer_review_scores(queryset.values_list("id", flat=True)), "scores"
        )

    @admin.action(description="批量下载所选谱面（ZIP）", permissions=["view"])
    def download_charts(self, request, queryset):
        try:
            return chart_bundle_response(
                queryset.order_by("id").iterator(), filename="charts.zip", batch=True
            )
        except BundleError as error:
            self.message_user(request, str(error), level=messages.ERROR)


class ExistingRecordAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Song)
class SongAdmin(ExistingRecordAdmin):
    list_display = ("id", "title", "competition", "user", "phase")
    list_filter = ("competition",)


@admin.register(PeerReview)
class ReviewAdmin(ExistingRecordAdmin):
    list_filter = ("chart__competition",)
    list_display = ("reviewer", "chart", "score", "favorite", "created_at")


@admin.register(PeerReviewAllocation)
class AllocationAdmin(ExistingRecordAdmin):
    list_filter = ("chart__competition",)
    list_display = ("reviewer", "chart", "allocated_at")


@admin.register(LegacyRecord)
class LegacyAdmin(ExistingRecordAdmin):
    list_display = ("kind", "original_id")
    list_filter = ("kind",)


@admin.register(SongDraw)
class DrawAdmin(ExistingRecordAdmin):
    list_display = ("phase", "completed_at")
    list_filter = ("phase__competition",)


@admin.register(SongDrawEntry)
class DrawEntryAdmin(ExistingRecordAdmin):
    list_display = ("draw", "user", "song")
    list_filter = ("draw__phase__competition",)


@admin.register(CollaborationConsent)
class CollaborationConsentAdmin(ExistingRecordAdmin):
    list_display = ("competition", "author", "uploader", "used_by", "created_at")
    list_filter = ("competition",)
