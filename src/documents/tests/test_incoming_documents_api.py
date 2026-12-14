"""Incoming originals are visible only through their durable ingestion jobs."""

from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from documents import incoming_documents
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.ingestion_jobs import stage_consumption
from documents.models import DocumentJob
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from paperless_testing.permissions import grant_global
from paperless_testing.permissions import grant_object

pytestmark = pytest.mark.django_db
LIST = "/api/incoming_documents/"


@pytest.fixture
def stage(paperless_dirs, simple_digital_pdf_file):
    def create(
        source=DocumentSource.ApiUpload, *, uploader=None, root=None, **overrides
    ):
        return stage_consumption(
            ConsumableDocument(
                source,
                simple_digital_pdf_file,
                root_document_id=root.pk if root else None,
            ),
            DocumentMetadataOverrides(**overrides),
            uploader_id=uploader.pk if uploader else None,
        )

    return create


def visible_ids(client):
    response = client.get(LIST)
    assert response.status_code == 200
    return {entry["id"] for entry in response.json()["results"]}


def test_list_opens_each_original_once(
    stage, regular_user, user_client, mocker
) -> None:
    """A refresh checks availability and preview support in one open per row."""
    jobs = [stage(uploader=regular_user), stage(uploader=regular_user)]
    opened = mocker.spy(incoming_documents, "open_staged_input")

    assert visible_ids(user_client) == {str(job.pk) for job in jobs}
    assert opened.call_count == len(jobs)
    for call in opened.call_args_list:
        deferred = call.args[0].get_deferred_fields()
        assert {"result", "configuration", "provider"} <= deferred


def test_scopes_list_and_detail_by_trusted_uploader_and_source(
    stage, regular_user, user_client, admin_user
):
    other = UserFactory()
    admin_client = APIClient()
    admin_client.force_authenticate(admin_user)
    grant_global(regular_user, "view_incoming_documents")
    own = stage(uploader=regular_user, owner_id=other.pk, title="Receipt")
    spoofed = stage(uploader=other, owner_id=regular_user.pk)
    older = stage(owner_id=regular_user.pk)
    web = stage(DocumentSource.WebUI, uploader=regular_user)
    scan = stage(DocumentSource.ConsumeFolder)
    mail = stage(DocumentSource.MailFetch, uploader=regular_user)

    assert visible_ids(user_client) == {str(job.pk) for job in (own, web, scan)}
    assert visible_ids(admin_client) == {
        str(job.pk) for job in (own, spoofed, older, web, scan, mail)
    }
    for job in (spoofed, older, mail):
        assert user_client.get(f"{LIST}{job.pk}/").status_code == 404

    detail = user_client.get(f"{LIST}{own.pk}/").json()
    assert set(detail) == {
        "id",
        "original_filename",
        "title",
        "received",
        "status",
        "file_size",
        "can_download",
        "can_preview",
    }
    assert detail["title"] == "Receipt"
    assert detail["status"] == "queued"
    assert detail["file_size"] > 0
    assert detail["can_download"]
    assert user_client.get(f"{LIST}?page_size=1").json()["count"] == 3
    assert APIClient().get(LIST).status_code == 401

    unprivileged = APIClient()
    unprivileged.force_authenticate(other)
    assert visible_ids(unprivileged) == {str(spoofed.pk)}


def test_http_upload_captures_authenticated_uploader(
    paperless_dirs, simple_digital_pdf_file, regular_user, user_client
):
    grant_global(regular_user, "add_document")
    other = UserFactory()
    response = user_client.post(
        "/api/documents/post_document/",
        {
            "document": SimpleUploadedFile(
                "uploaded.pdf", simple_digital_pdf_file.read_bytes()
            ),
            "owner": other.pk,
        },
        format="multipart",
    )
    assert response.status_code == 200
    identifier = response.json()
    assert DocumentJob.objects.get(pk=identifier).uploader_id == regular_user.pk
    assert user_client.get(f"{LIST}{identifier}/").status_code == 200
    user_client.force_authenticate(other)
    assert user_client.get(f"{LIST}{identifier}/").status_code == 404


def test_versions_require_current_root_view_permission(
    stage, regular_user, user_client, admin_user
):
    root = DocumentFactory(owner=admin_user)
    version = stage(uploader=regular_user, root=root)
    grant_global(regular_user, "view_document")
    assert visible_ids(user_client) == set()
    assert user_client.get(f"{LIST}{version.pk}/").status_code == 404
    grant_object(regular_user, root, "view_document")
    assert visible_ids(user_client) == {str(version.pk)}
    root.delete()
    assert visible_ids(user_client) == set()


def test_visible_states_exclude_unstaged_child_cleaned_and_published(
    stage, admin_client
):
    included = []
    excluded = []
    for status in DocumentJob.Status:
        job = stage()
        DocumentJob.objects.filter(pk=job.pk).update(status=status)
        if status in {
            DocumentJob.Status.STAGING,
            DocumentJob.Status.CANCELLED,
            DocumentJob.Status.COMMITTED,
            DocumentJob.Status.SUCCEEDED,
        }:
            excluded.append(job)
        else:
            included.append(job)

    child = stage()
    child.input["parent_job_id"] = str(uuid4())
    child.save(update_fields=["input"])
    excluded.append(child)

    unstaged = stage()
    del unstaged.input["checksum"]
    unstaged.save(update_fields=["input"])
    excluded.append(unstaged)

    cleaned = stage()
    DocumentJob.objects.filter(pk=cleaned.pk).update(cleaned=True)
    excluded.append(cleaned)

    published = stage()
    published.result["payload"] = {"document_id": 1}
    DocumentJob.objects.filter(pk=published.pk).update(
        status=DocumentJob.Status.FAILED, result=published.result
    )
    excluded.append(published)

    assert visible_ids(admin_client) == {str(job.pk) for job in included}
    for job in excluded:
        assert admin_client.get(f"{LIST}{job.pk}/").status_code == 404
