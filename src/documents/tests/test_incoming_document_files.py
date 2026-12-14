"""File responses expose only authorized staged originals."""

import pytest
from PIL import Image

from documents import incoming_documents
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.ingestion_jobs import run_consumption
from documents.ingestion_jobs import stage_consumption
from documents.job_storage import job_directory
from documents.models import Document
from documents.models import DocumentJob
from documents.tests.test_ingestion_jobs import parser as parser_fixture
from paperless_testing.factories import UserFactory
from paperless_testing.queued import drive_processors

parser = parser_fixture
pytestmark = pytest.mark.django_db


def test_staged_download(
    user_client, paperless_dirs, regular_user, simple_digital_pdf_file
):
    original = simple_digital_pdf_file.read_bytes()
    path = paperless_dirs.scratch_dir / "upload.pdf"
    path.write_bytes(original)
    job = stage_consumption(
        ConsumableDocument(DocumentSource.ApiUpload, path),
        DocumentMetadataOverrides(filename="../private\\report.pdf\r\n"),
        uploader_id=regular_user.pk,
    )
    path.unlink()
    url = f"/api/incoming_documents/{job.pk}/"

    response = user_client.get(f"{url}download/")
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == original
    assert response["Content-Disposition"] == 'attachment; filename="report.pdf"'
    assert response["Content-Type"] == "application/octet-stream"
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Content-Type-Options"] == "nosniff"

    response = user_client.get(f"{url}preview/")
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == original
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"] == 'inline; filename="report.pdf"'
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["X-Frame-Options"] == "SAMEORIGIN"
    assert response["Content-Security-Policy"] == "frame-ancestors 'self'"

    user_client.force_authenticate(UserFactory())
    assert user_client.get(f"{url}download/").status_code == 404
    assert user_client.get(f"{url}preview/").status_code == 404

    user_client.force_authenticate(regular_user)
    (job_directory(job.pk) / "input").unlink()
    detail = user_client.get(url).json()
    assert not detail["can_download"]
    assert not detail["can_preview"]
    assert user_client.get(f"{url}download/").status_code == 404
    assert user_client.get(f"{url}preview/").status_code == 404


@pytest.mark.parametrize(
    ("image_format", "content", "expected_type"),
    [
        ("JPEG", None, "image/jpeg"),
        ("PNG", None, "image/png"),
        (None, b"<html><script>alert(1)</script></html>", None),
        (None, b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', None),
        (None, b"%PDF-1.7\ninvalid", None),
    ],
)
def test_preview_allowlist(
    user_client, regular_user, paperless_dirs, image_format, content, expected_type
):
    path = paperless_dirs.scratch_dir / "claimed.pdf"
    if image_format:
        Image.new("RGB", (2, 2)).save(path, image_format)
    else:
        path.write_bytes(content)
    job = stage_consumption(
        ConsumableDocument(DocumentSource.ApiUpload, path),
        uploader_id=regular_user.pk,
    )
    url = f"/api/incoming_documents/{job.pk}/"

    detail = user_client.get(url).json()
    assert detail["can_download"]
    assert detail["can_preview"] == (expected_type is not None)
    response = user_client.get(f"{url}preview/")
    if expected_type:
        assert response.status_code == 200
        assert response["Content-Type"] == expected_type
        assert b"".join(response.streaming_content) == path.read_bytes()
    else:
        assert response.status_code == 415
        response = user_client.get(f"{url}download/")
        assert response["Content-Type"] == "application/octet-stream"
        assert b"".join(response.streaming_content) == content


@pytest.mark.django_db(transaction=True)
def test_staged_files_disappear_after_publication(
    user_client,
    regular_user,
    admin_user,
    parser,
    paperless_dirs,
    simple_digital_pdf_file,
):
    path = paperless_dirs.scratch_dir / "upload.pdf"
    original = simple_digital_pdf_file.read_bytes()
    path.write_bytes(original)
    job = stage_consumption(
        ConsumableDocument(DocumentSource.ApiUpload, path),
        uploader_id=regular_user.pk,
    )
    url = f"/api/incoming_documents/{job.pk}/"
    response = user_client.get(f"{url}download/")
    assert b"".join(response.streaming_content) == original

    result = drive_processors(run_consumption, admin_user)(job.pk)

    document = Document.objects.get(pk=result["document_id"])
    assert document.source_path.read_bytes() == original
    assert user_client.get(url).status_code == 404
    assert user_client.get(f"{url}download/").status_code == 404
    assert user_client.get(f"{url}preview/").status_code == 404


def test_publication_during_open_closes_the_file(
    user_client, regular_user, paperless_dirs, simple_digital_pdf_file, mocker
):
    job = stage_consumption(
        ConsumableDocument(DocumentSource.ApiUpload, simple_digital_pdf_file),
        uploader_id=regular_user.pk,
    )
    staged_input = incoming_documents.open_staged_input(job)

    def open_as_worker_commits(job):
        DocumentJob.objects.filter(pk=job.pk).update(
            status=DocumentJob.Status.COMMITTED
        )
        return staged_input

    mocker.patch.object(incoming_documents, "open_staged_input", open_as_worker_commits)
    assert (
        user_client.get(f"/api/incoming_documents/{job.pk}/download/").status_code
        == 404
    )
    assert staged_input.closed
