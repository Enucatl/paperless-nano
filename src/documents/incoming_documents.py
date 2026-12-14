from __future__ import annotations

from contextlib import ExitStack
from os import SEEK_END
from pathlib import Path
from typing import TYPE_CHECKING

import magic
import pathvalidate
import pikepdf
from django.db.models import BigIntegerField
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.http import FileResponse
from django.http import Http404
from django.urls.converters import UUIDConverter
from PIL import Image
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import UnsupportedMediaType
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ReadOnlyModelViewSet

from documents.data_models import DocumentSource
from documents.job_storage import job_directory
from documents.models import DocumentJob
from documents.permissions import permitted_document_ids
from paperless.views import StandardPagination

if TYPE_CHECKING:
    from typing import BinaryIO


def open_staged_input(job: DocumentJob) -> BinaryIO:
    path = job_directory(job.pk) / "input"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    return path.open("rb")


def original_filename(job: DocumentJob) -> str:
    return job.input["overrides"].get("filename") or job.input["filename"]


def preview_type(file: BinaryIO) -> str | None:
    content_type = magic.from_buffer(file.read(8192), mime=True)
    if content_type == "application/pdf":
        file.seek(max(0, file.seek(0, SEEK_END) - 1024))
        if b"%%EOF" not in file.read(1024):
            content_type = None
    file.seek(0)
    return (
        content_type
        if content_type in {"application/pdf", "image/jpeg", "image/png"}
        else None
    )


def verified_preview_type(file: BinaryIO) -> str | None:
    content_type = preview_type(file)
    try:
        if content_type == "application/pdf":
            with pikepdf.open(file, attempt_recovery=False) as pdf:
                if pdf.pages:
                    return content_type
        elif content_type in {"image/jpeg", "image/png"}:
            with Image.open(
                file, formats=[content_type.split("/")[1].upper()]
            ) as image:
                image.verify()
                return content_type
    except (
        OSError,
        SyntaxError,
        ValueError,
        pikepdf.PdfError,
        Image.DecompressionBombError,
    ):
        return None
    finally:
        file.seek(0)
    return None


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
        return original_filename(job)

    def get_file_size(self, job: DocumentJob) -> int:
        return job.input["source_identity"][2]

    def get_can_download(self, job: DocumentJob) -> bool:
        try:
            with open_staged_input(job):
                return True
        except OSError:
            return False

    def get_can_preview(self, job: DocumentJob) -> bool:
        try:
            with open_staged_input(job) as file:
                return preview_type(file) is not None
        except OSError:
            return False


class IncomingDocumentViewSet(ReadOnlyModelViewSet[DocumentJob]):
    permission_classes = (IsAuthenticated,)
    serializer_class = IncomingDocumentSerializer
    pagination_class = StandardPagination
    lookup_value_regex = UUIDConverter.regex

    @action(detail=True)
    def download(self, request, pk=None):
        return self._serve_staged_input(inline=False)

    @action(detail=True)
    def preview(self, request, pk=None):
        return self._serve_staged_input(inline=True)

    def _serve_staged_input(self, *, inline: bool) -> FileResponse:
        job = self.get_object()
        with ExitStack() as resources:
            try:
                file = resources.enter_context(open_staged_input(job))
                content_type = (
                    verified_preview_type(file)
                    if inline
                    else "application/octet-stream"
                )
            except OSError as error:
                raise Http404 from error
            # The open file can outlive removal by a worker.
            if not self.get_queryset().filter(pk=job.pk).exists():
                raise Http404
            if content_type is None:
                raise UnsupportedMediaType("staged input")
            filename = pathvalidate.sanitize_filename(
                Path(original_filename(job).replace("\\", "/")).name.strip(),
                replacement_text="-",
            )
            response = FileResponse(
                file,
                as_attachment=not inline,
                filename=filename or "original",
                content_type=content_type,
            )
            response["Cache-Control"] = "private, no-store"
            response["X-Content-Type-Options"] = "nosniff"
            if inline:
                response["Content-Security-Policy"] = "frame-ancestors 'self'"
            resources.pop_all()
            return response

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
