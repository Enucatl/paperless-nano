from pathlib import Path

from django.db.models import BigIntegerField
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.urls.converters import UUIDConverter
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ReadOnlyModelViewSet

from documents.data_models import DocumentSource
from documents.job_storage import job_directory
from documents.models import DocumentJob
from documents.permissions import permitted_document_ids
from paperless.views import StandardPagination


def staged_path(job: DocumentJob) -> Path:
    return job_directory(job.pk) / "input"


class IncomingDocumentSerializer(serializers.ModelSerializer[DocumentJob]):
    original_filename = serializers.SerializerMethodField()
    title = serializers.CharField(source="input.overrides.title", allow_null=True)
    received = serializers.DateTimeField(source="created")
    file_size = serializers.SerializerMethodField()
    can_download = serializers.SerializerMethodField()
    can_preview = serializers.SerializerMethodField()

    class Meta:
        model = DocumentJob
        fields = (
            "id",
            "original_filename",
            "title",
            "received",
            "status",
            "file_size",
            "can_download",
            "can_preview",
        )

    def get_original_filename(self, job: DocumentJob) -> str:
        return job.input["overrides"].get("filename") or job.input["filename"]

    def get_file_size(self, job: DocumentJob) -> int:
        return job.input["source_identity"][2]

    def get_can_download(self, job: DocumentJob) -> bool:
        return staged_path(job).is_file()

    def get_can_preview(self, _job: DocumentJob) -> bool:
        return False


class IncomingDocumentViewSet(ReadOnlyModelViewSet[DocumentJob]):
    permission_classes = (IsAuthenticated,)
    serializer_class = IncomingDocumentSerializer
    pagination_class = StandardPagination
    lookup_value_regex = UUIDConverter.regex

    def get_queryset(self):
        user = self.request.user
        jobs = (
            DocumentJob.objects.filter(
                kind="consume",
                cleaned=False,
                status__in=[
                    DocumentJob.Status.QUEUED,
                    DocumentJob.Status.WAITING,
                    DocumentJob.Status.RUNNING,
                    DocumentJob.Status.PREPARED,
                    DocumentJob.Status.FAILED,
                    DocumentJob.Status.ATTENTION,
                    DocumentJob.Status.REJECTED,
                ],
                input__has_key="checksum",
                result__published__isnull=True,
                result__payload__document_id__isnull=True,
            )
            .filter(Q(input__parent_job_id=None) | Q(input__parent_job_id__isnull=True))
            .order_by("-created", "-pk")
        )
        if not user.is_active:
            return jobs.none()

        non_version = Q(input__root_document_id=None) | Q(
            input__root_document_id__isnull=True,
        )
        if user.has_perm("documents.view_document"):
            jobs = jobs.alias(
                version_root_id=Cast(
                    KeyTextTransform("root_document_id", "input"),
                    BigIntegerField(),
                ),
            )
            non_version |= Q(version_root_id__in=permitted_document_ids(user))
        jobs = jobs.filter(non_version)

        if user.is_superuser:
            return jobs
        allowed_sources = Q(
            input__source__in=[DocumentSource.ApiUpload, DocumentSource.WebUI],
            uploader_id=user.pk,
        )
        if user.has_perm("documents.view_incoming_documents"):
            allowed_sources |= Q(input__source=DocumentSource.ConsumeFolder)
        return jobs.filter(allowed_sources)
