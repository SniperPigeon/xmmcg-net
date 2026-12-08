from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from rest_framework.exceptions import APIException, ValidationError

from .maidata import parse_maidata_designer
from .models import Chart, Competition
from .phases import require_capability
from .serializers import ChartUploadSerializer
from .submissions import validate_authors


class ChartAdminForm(forms.ModelForm):
    class Meta:
        model = Chart
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("chart_file", "audio_file", "cover_image"):
            if name in self.fields:
                self.fields[name].required = True

    def clean(self):
        cleaned = super().clean()
        if self.instance.net_sync_status == "syncing":
            raise forms.ValidationError("谱面正在同步到 Net，请稍后再编辑")
        # Validate only replacements, leaving stored assets untouched. The same
        # serializer enforces upload sizes, extensions, UTF-8 and required names.
        validator = ChartUploadSerializer()
        for name in (
            "title",
            "designer",
            "chart_file",
            "audio_file",
            "cover_image",
            "background_video",
        ):
            if name not in cleaned:
                continue
            value = cleaned[name]
            if name not in ("title", "designer") and name not in self.files:
                continue
            try:
                value = validator.fields[name].run_validation(value)
                validate = getattr(validator, f"validate_{name}", None)
                cleaned[name] = validate(value) if validate else value
            except ValidationError as error:
                self.add_error(
                    name, forms.ValidationError([str(item) for item in error.detail])
                )
        if "chart_file" in self.files and "chart_file" in cleaned:
            chart_file = cleaned["chart_file"]
            try:
                self.instance.maidata_designer = parse_maidata_designer(
                    chart_file.read()
                )
            finally:
                chart_file.seek(0)
        return cleaned


class ChartAdminUploadForm(ChartAdminForm):
    upload_key = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    collaborators = forms.ModelMultipleChoiceField(
        queryset=get_user_model().objects.filter(is_active=True).order_by("username"),
        required=False,
        label="合作谱师",
        help_text="无需选择投稿账号本人；合作授权和名额按所选投稿账号校验。",
    )

    class Meta:
        model = Chart
        fields = (
            "competition",
            "user",
            "collaborators",
            "title",
            "designer",
            "chart_file",
            "audio_file",
            "cover_image",
            "background_video",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["competition"].queryset = Competition.objects.filter(
            status="active"
        )
        self.fields["competition"].initial = Competition.current()
        self.fields["user"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("username")
        )
        self.fields["user"].label = "投稿账号"
        self.fields["user"].help_text = "谱面归属此账号，并占用此账号的投稿名额。"
        self.existing_chart = None

    def validate_submission(self):
        data = self.cleaned_data
        competition = require_capability("chart_upload", data["competition"].pk)
        return validate_authors(
            competition, data["user"], [user.pk for user in data["collaborators"]]
        )

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        existing = Chart.objects.filter(submission_key=cleaned["upload_key"]).first()
        if existing:
            if (
                existing.user_id != cleaned["user"].pk
                or existing.competition_id != cleaned["competition"].pk
            ):
                raise forms.ValidationError("投稿标识已使用，请重新打开上传页面")
            self.existing_chart = existing
            return cleaned
        try:
            self.validate_submission()
        except APIException as error:
            raise forms.ValidationError(error.detail)
        return cleaned
