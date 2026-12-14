from __future__ import annotations

import datetime
import logging
import shutil
from contextlib import nullcontext
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import async_to_sync
from celery import shared_task
from celery.signals import before_task_publish
from celery.signals import task_failure
from celery.signals import task_postrun
from celery.signals import task_prerun
from celery.signals import task_revoked
from celery.signals import worker_process_init
from celery.signals import worker_process_shutdown
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.auth.models import User
from django.db import close_old_connections
from django.db import connections
from django.db import models
from django.db import transaction
from django.db.models import Q
from django.dispatch import receiver
from django.utils import timezone
from filelock import FileLock
from rest_framework import serializers

from documents import matching
from documents.caching import invalidate_llm_suggestions_cache
from documents.caching import invalidate_suggestions_cache
from documents.classification_operations import classification_assignment
from documents.file_handling import delete_empty_directories
from documents.models import Correspondent
from documents.models import CustomField
from documents.models import Document
from documents.models import DocumentJob
from documents.models import DocumentType
from documents.models import PaperlessTask
from documents.models import SavedView
from documents.models import StoragePath
from documents.models import Tag
from documents.models import UiSettings
from documents.models import WorkflowTrigger
from documents.permissions import restrict_queryset_to_visible
from documents.plugins.helpers import DocumentsStatusManager
from documents.updates import document_metadata_update
from documents.utils import copy_file_with_basic_stats
from paperless.config import AIConfig

if TYPE_CHECKING:
    import uuid

    from documents.classifier import DocumentClassifier

logger = logging.getLogger("paperless.handlers")
DRF_DATETIME_FIELD = serializers.DateTimeField()


def legacy_consumption_receiver(function):
    """Keep legacy signal calls while coordinated ingestion owns built-in steps."""

    @wraps(function)
    def receive(*args, **kwargs):
        if not kwargs.get("coordinated", False):
            return function(*args, **kwargs)
        return None

    return receive


@legacy_consumption_receiver
def add_inbox_tags(sender, document: Document, logging_group=None, **kwargs) -> None:
    inbox_tags = restrict_queryset_to_visible(
        Tag.objects.filter(is_inbox_tag=True),
        document.owner,
        "view_tag",
    )
    with document_metadata_update(document):
        document.add_nested_tags(inbox_tags)


@legacy_consumption_receiver
@classification_assignment
def set_correspondent(
    sender: object,
    document: Document,
    *,
    logging_group: object = None,
    classifier: DocumentClassifier | None = None,
    replace: bool = False,
    use_first: bool = True,
    dry_run: bool = False,
    **kwargs: Any,
) -> Correspondent | None:
    """
    Assign a correspondent to a document based on classifier results.

    Args:
        document: The document to classify.
        logging_group: Optional logging group for structured log output.
        classifier: The trained classifier. If None, only rule-based matching runs.
        replace: If True, overwrite an existing correspondent assignment.
        use_first: If True, pick the first match when multiple correspondents
            match. If False, skip assignment when multiple match.
        dry_run: If True, compute and return the selection without saving.
        **kwargs: Absorbed for Django signal compatibility (e.g. sender, signal).

    Returns:
        The correspondent that was (or would be) assigned, or None if no match
        was found or assignment was skipped.
    """
    if document.correspondent and not replace:
        return None

    potential_correspondents = matching.match_correspondents(document, classifier)
    potential_count = len(potential_correspondents)
    selected = potential_correspondents[0] if potential_correspondents else None

    if potential_count > 1:
        if use_first:
            logger.debug(
                f"Detected {potential_count} potential correspondents, "
                f"so we've opted for {selected}",
                extra={"group": logging_group},
            )
        else:
            logger.debug(
                f"Detected {potential_count} potential correspondents, "
                f"not assigning any correspondent",
                extra={"group": logging_group},
            )
            return None

    if (selected or replace) and not dry_run:
        logger.info(
            f"Assigning correspondent {selected} to {document}",
            extra={"group": logging_group},
        )
        document.correspondent = selected
        with document_metadata_update(document):
            document.save(update_fields=("correspondent",))

    return selected


@legacy_consumption_receiver
@classification_assignment
def set_document_type(
    sender: object,
    document: Document,
    *,
    logging_group: object = None,
    classifier: DocumentClassifier | None = None,
    replace: bool = False,
    use_first: bool = True,
    dry_run: bool = False,
    **kwargs: Any,
) -> DocumentType | None:
    """
    Assign a document type to a document based on classifier results.

    Args:
        document: The document to classify.
        logging_group: Optional logging group for structured log output.
        classifier: The trained classifier. If None, only rule-based matching runs.
        replace: If True, overwrite an existing document type assignment.
        use_first: If True, pick the first match when multiple types match.
            If False, skip assignment when multiple match.
        dry_run: If True, compute and return the selection without saving.
        **kwargs: Absorbed for Django signal compatibility (e.g. sender, signal).

    Returns:
        The document type that was (or would be) assigned, or None if no match
        was found or assignment was skipped.
    """
    if document.document_type and not replace:
        return None

    potential_document_types = matching.match_document_types(document, classifier)
    potential_count = len(potential_document_types)
    selected = potential_document_types[0] if potential_document_types else None

    if potential_count > 1:
        if use_first:
            logger.info(
                f"Detected {potential_count} potential document types, "
                f"so we've opted for {selected}",
                extra={"group": logging_group},
            )
        else:
            logger.info(
                f"Detected {potential_count} potential document types, "
                f"not assigning any document type",
                extra={"group": logging_group},
            )
            return None

    if (selected or replace) and not dry_run:
        logger.info(
            f"Assigning document type {selected} to {document}",
            extra={"group": logging_group},
        )
        document.document_type = selected
        with document_metadata_update(document):
            document.save(update_fields=("document_type",))

    return selected


@legacy_consumption_receiver
@classification_assignment
def set_tags(
    sender: object,
    document: Document,
    *,
    logging_group: object = None,
    classifier: DocumentClassifier | None = None,
    replace: bool = False,
    dry_run: bool = False,
    **kwargs: Any,
) -> tuple[set[Tag], set[Tag]]:
    """
    Assign tags to a document based on classifier results.

    When replace=True, existing auto-matched and rule-matched tags are removed
    before applying the new set (inbox tags and manually-added tags are preserved).

    Args:
        document: The document to classify.
        logging_group: Optional logging group for structured log output.
        classifier: The trained classifier. If None, only rule-based matching runs.
        replace: If True, remove existing classifier-managed tags before applying
            new ones. Inbox tags and manually-added tags are always preserved.
        dry_run: If True, compute what would change without saving anything.
        **kwargs: Absorbed for Django signal compatibility (e.g. sender, signal).

    Returns:
        A two-tuple of (tags_added, tags_removed). In non-replace mode,
        tags_removed is always an empty set. In dry_run mode, neither set
        is applied to the database.
    """
    # Compute which tags would be removed under replace mode.
    # The filter mirrors the .delete() call below: keep inbox tags and
    # manually-added tags (match="" and not auto-matched).
    if replace:
        tags_to_remove: set[Tag] = set(
            document.tags.exclude(
                is_inbox_tag=True,
            ).exclude(
                Q(match="") & ~Q(matching_algorithm=Tag.MATCH_AUTO),
            ),
        )
    else:
        tags_to_remove = set()

    matched_tags = matching.match_tags(document, classifier)

    current_tags = set(document.tags.all())
    if replace and not dry_run:
        current_tags -= tags_to_remove
    tags_to_add = set(matched_tags) - current_tags
    with (
        document_metadata_update(document)
        if not dry_run and (tags_to_add or tags_to_remove)
        else nullcontext()
    ):
        if replace and not dry_run:
            Document.tags.through.objects.filter(document=document).exclude(
                Q(tag__is_inbox_tag=True),
            ).exclude(
                Q(tag__match="") & ~Q(tag__matching_algorithm=Tag.MATCH_AUTO),
            ).delete()

        if tags_to_add and not dry_run:
            logger.info(
                f'Tagging "{document}" with "{", ".join(t.name for t in tags_to_add)}"',
                extra={"group": logging_group},
            )
            document.add_nested_tags(tags_to_add)

    return tags_to_add, tags_to_remove


@legacy_consumption_receiver
@classification_assignment
def set_storage_path(
    sender: object,
    document: Document,
    *,
    logging_group: object = None,
    classifier: DocumentClassifier | None = None,
    replace: bool = False,
    use_first: bool = True,
    dry_run: bool = False,
    **kwargs: Any,
) -> StoragePath | None:
    """
    Assign a storage path to a document based on classifier results.

    Args:
        document: The document to classify.
        logging_group: Optional logging group for structured log output.
        classifier: The trained classifier. If None, only rule-based matching runs.
        replace: If True, overwrite an existing storage path assignment.
        use_first: If True, pick the first match when multiple paths match.
            If False, skip assignment when multiple match.
        dry_run: If True, compute and return the selection without saving.
        **kwargs: Absorbed for Django signal compatibility (e.g. sender, signal).

    Returns:
        The storage path that was (or would be) assigned, or None if no match
        was found or assignment was skipped.
    """
    if document.storage_path and not replace:
        return None

    potential_storage_paths = matching.match_storage_paths(document, classifier)
    potential_count = len(potential_storage_paths)
    selected = potential_storage_paths[0] if potential_storage_paths else None

    if potential_count > 1:
        if use_first:
            logger.info(
                f"Detected {potential_count} potential storage paths, "
                f"so we've opted for {selected}",
                extra={"group": logging_group},
            )
        else:
            logger.info(
                f"Detected {potential_count} potential storage paths, "
                f"not assigning any storage directory",
                extra={"group": logging_group},
            )
            return None

    if (selected or replace) and not dry_run:
        logger.info(
            f"Assigning storage path {selected} to {document}",
            extra={"group": logging_group},
        )
        document.storage_path = selected
        with document_metadata_update(document):
            document.save(update_fields=("storage_path",))

    return selected


# see empty_trash in documents/tasks.py for signal handling
def cleanup_document_deletion(sender, instance, **kwargs) -> None:
    with FileLock(settings.MEDIA_LOCK):
        if settings.EMPTY_TRASH_DIR:
            # Find a non-conflicting filename in case a document with the same
            # name was moved to trash earlier
            counter = 0
            old_filename = Path(instance.source_path).name
            old_filebase = Path(old_filename).stem
            old_fileext = Path(old_filename).suffix

            while True:
                new_file_path = settings.EMPTY_TRASH_DIR / (
                    old_filebase + (f"_{counter:02}" if counter else "") + old_fileext
                )

                if new_file_path.exists():
                    counter += 1
                else:
                    break

            logger.debug(f"Moving {instance.source_path} to trash at {new_file_path}")
            try:
                shutil.move(
                    instance.source_path,
                    new_file_path,
                    copy_function=copy_file_with_basic_stats,
                )
            except OSError as e:
                logger.error(
                    f"Failed to move {instance.source_path} to trash at "
                    f"{new_file_path}: {e}. Skipping cleanup!",
                )
                return

        files = (
            instance.archive_path,
            instance.thumbnail_path,
        )
        if not settings.EMPTY_TRASH_DIR:
            # Only delete the original file if we are not moving it to trash dir
            files += (instance.source_path,)

        for filename in files:
            if filename and filename.is_file():
                try:
                    filename.unlink()
                    logger.debug(f"Deleted file {filename}.")
                except OSError as e:
                    logger.warning(
                        f"While deleting document {instance!s}, the file "
                        f"{filename} could not be deleted: {e}",
                    )
            elif filename and not filename.is_file():
                logger.warning(f"Expected {filename} to exist, but it did not")

        delete_empty_directories(
            Path(instance.source_path).parent,
            root=settings.ORIGINALS_DIR,
        )

        if instance.has_archive_version:
            delete_empty_directories(
                Path(instance.archive_path).parent,
                root=settings.ARCHIVE_DIR,
            )


@shared_task
def process_cf_select_update(
    custom_field: CustomField | None = None,
    *,
    custom_field_id: int | None = None,
    select_options: list[dict[str, str]] | None = None,
) -> None:
    """
    Update documents tied to a select custom field:

    1. 'Select' custom field instances get their end-user value (e.g. in file names) from the select_options in extra_data,
    which is contained in the custom field itself. So when the field is changed, we (may) need to update the file names
    of all documents that have this custom field.
    2. If a 'Select' field option was removed, we need to nullify the custom field instances that have the option.
    """
    if custom_field is not None:
        custom_field_id = custom_field.pk
        select_options = custom_field.extra_data.get("select_options", [])
    if custom_field_id is None or select_options is None:
        raise ValueError("A custom field ID and select-option snapshot are required.")
    from documents.updates import update_select_custom_field_documents

    update_select_custom_field_documents(custom_field_id, select_options)


# should be disabled in /src/documents/management/commands/document_importer.py handle
@receiver(models.signals.post_save, sender=CustomField)
def check_paths_and_prune_custom_fields(
    sender,
    instance: CustomField,
    **kwargs,
) -> None:
    """
    When a custom field is updated, check if we need to update any documents. Done async to avoid slowing down the save operation.
    """
    if (
        instance.data_type == CustomField.FieldDataType.SELECT
        and instance.fields.count() > 0
        and instance.extra_data
    ):  # Only select fields, for now
        process_cf_select_update.apply_async_on_commit(
            kwargs={
                "custom_field_id": instance.pk,
                "select_options": [
                    option.copy()
                    for option in instance.extra_data.get("select_options", [])
                ],
            },
        )


@receiver(models.signals.post_delete, sender=CustomField)
def cleanup_custom_field_deletion(sender, instance: CustomField, **kwargs) -> None:
    """
    When a custom field is deleted, ensure no saved views reference it.
    """
    field_identifier = SavedView.DisplayFields.CUSTOM_FIELD % instance.pk
    # remove field from display_fields of all saved views
    for view in SavedView.objects.filter(display_fields__isnull=False).distinct():
        if field_identifier in view.display_fields:
            logger.debug(
                f"Removing custom field {instance} from view {view}",
            )
            view.display_fields.remove(field_identifier)
            view.save()

    # remove from sort_field of all saved views
    views_with_sort_updated = SavedView.objects.filter(
        sort_field=field_identifier,
    ).update(
        sort_field=SavedView.DisplayFields.CREATED,
    )
    if views_with_sort_updated > 0:
        logger.debug(
            f"Removing custom field {instance} from sort field of {views_with_sort_updated} views",
        )


@receiver(models.signals.post_save, sender=DocumentJob)
def refresh_incoming_documents(
    sender, instance: DocumentJob, *, raw, using, update_fields, **kwargs
) -> None:
    if (
        raw
        or instance.kind != "consume"
        or instance.status == DocumentJob.Status.STAGING
        or not instance.input.get("checksum")
        or instance.input.get("parent_job_id")
        or (update_fields is not None and not {"status", "cleaned"} & update_fields)
    ):
        return
    transaction.on_commit(
        DocumentsStatusManager().send_incoming_documents_changed,
        using=using,
        robust=True,
    )


@receiver(models.signals.post_save, sender=Document)
def update_llm_suggestions_cache(sender, instance, **kwargs):
    """
    Invalidate suggestions caches when a document is saved.
    """
    invalidate_suggestions_cache(instance.pk)
    invalidate_llm_suggestions_cache(instance.pk)


@receiver(models.signals.post_delete, sender=User)
@receiver(models.signals.post_delete, sender=Group)
def cleanup_user_deletion(sender, instance: User | Group, **kwargs) -> None:
    """
    When a user or group is deleted, remove non-cascading references.
    At the moment, just the default permission settings in UiSettings.
    """
    # Remove the user permission settings e.g.
    #   DEFAULT_PERMS_OWNER: 'general-settings:permissions:default-owner',
    #   DEFAULT_PERMS_VIEW_USERS: 'general-settings:permissions:default-view-users',
    #   DEFAULT_PERMS_VIEW_GROUPS: 'general-settings:permissions:default-view-groups',
    #   DEFAULT_PERMS_EDIT_USERS: 'general-settings:permissions:default-edit-users',
    #   DEFAULT_PERMS_EDIT_GROUPS: 'general-settings:permissions:default-edit-groups',
    for ui_settings in UiSettings.objects.all():
        try:
            permissions = ui_settings.settings.get("permissions", {})
            updated = False
            if isinstance(instance, User):
                if permissions.get("default_owner") == instance.pk:
                    permissions["default_owner"] = None
                    updated = True
                if instance.pk in permissions.get("default_view_users", []):
                    permissions["default_view_users"].remove(instance.pk)
                    updated = True
                if instance.pk in permissions.get("default_change_users", []):
                    permissions["default_change_users"].remove(instance.pk)
                    updated = True
            elif isinstance(instance, Group):
                if instance.pk in permissions.get("default_view_groups", []):
                    permissions["default_view_groups"].remove(instance.pk)
                    updated = True
                if instance.pk in permissions.get("default_change_groups", []):
                    permissions["default_change_groups"].remove(instance.pk)
                    updated = True
            if updated:
                ui_settings.settings["permissions"] = permissions
                ui_settings.save(update_fields=["settings"])
        except Exception as e:
            logger.error(
                f"Error while cleaning up user {instance.pk} ({instance.username}) from ui_settings: {e}"
                if isinstance(instance, User)
                else f"Error while cleaning up group {instance.pk} ({instance.name}) from ui_settings: {e}",
            )


@legacy_consumption_receiver
def add_to_index(sender, document, **kwargs) -> None:
    from documents.job_context import active_ingestion_job

    if active_ingestion_job.get() is not None:
        return
    from documents.search import get_backend

    # A newly consumed version is not searchable on its own, its content
    # becomes the effective_content of the root document
    if document.root_document_id:
        document = document.root_document

    get_backend().add_or_update(document)


@legacy_consumption_receiver
def run_workflows_added(
    sender,
    document: Document,
    logging_group: uuid.UUID | None = None,
    original_file=None,
    **kwargs,
) -> None:
    """Adapt document-consumption signals to explicit workflow execution."""
    from documents.workflows.runner import run_workflows

    run_workflows(
        trigger_type=WorkflowTrigger.WorkflowTriggerType.DOCUMENT_ADDED,
        document=document,
        logging_group=logging_group,
        overrides=None,
        original_file=original_file,
    )


def send_websocket_document_updated(
    sender,
    document: Document,
    **kwargs,
) -> None:
    # At this point, workflows may already have applied additional changes.
    document.refresh_from_db()

    from documents.data_models import DocumentMetadataOverrides

    doc_overrides = DocumentMetadataOverrides.from_document(document)

    with DocumentsStatusManager() as status_mgr:
        status_mgr.send_document_updated(
            document_id=document.id,
            modified=DRF_DATETIME_FIELD.to_representation(document.modified),
            owner_id=doc_overrides.owner_id,
            users_can_view=doc_overrides.view_users,
            groups_can_view=doc_overrides.view_groups,
        )


# ---------------------------------------------------------------------------
# Task tracking -- Celery signal handlers
# ---------------------------------------------------------------------------

BULK_OPERATION_TASK_NAME = "documents.bulk_operations.execute_bulk_operation"

TRACKED_TASKS: dict[str, PaperlessTask.TaskType] = {
    "documents.search_operations.run_search": PaperlessTask.TaskType.SEARCH_MAINTENANCE,
    "documents.enrichment_jobs.execute_enrichment": PaperlessTask.TaskType.METADATA_CLASSIFY,
    "documents.tasks.consume_file": PaperlessTask.TaskType.CONSUME_FILE,
    "documents.tasks.train_classifier": PaperlessTask.TaskType.TRAIN_CLASSIFIER,
    "documents.tasks.sanity_check": PaperlessTask.TaskType.SANITY_CHECK,
    "documents.tasks.llmindex_index": PaperlessTask.TaskType.LLM_INDEX,
    "documents.tasks.empty_trash": PaperlessTask.TaskType.EMPTY_TRASH,
    "documents.tasks.check_scheduled_workflows": PaperlessTask.TaskType.CHECK_WORKFLOWS,
    "paperless_mail.tasks.process_mail_accounts": PaperlessTask.TaskType.MAIL_FETCH,
    "documents.tasks.bulk_update_documents": PaperlessTask.TaskType.BULK_UPDATE,
    "documents.tasks.update_document_content_maybe_archive_file": PaperlessTask.TaskType.REPROCESS_DOCUMENT,
    "documents.tasks.build_share_link_bundle": PaperlessTask.TaskType.BUILD_SHARE_LINK,
    "documents.bulk_edit.delete": PaperlessTask.TaskType.BULK_DELETE,
    "documents.tasks.apply_ai_suggestions": PaperlessTask.TaskType.APPLY_AI_SUGGESTIONS,
    BULK_OPERATION_TASK_NAME: PaperlessTask.TaskType.BULK_UPDATE,
}

_CELERY_STATE_TO_STATUS: dict[str, PaperlessTask.Status] = {
    "SUCCESS": PaperlessTask.Status.SUCCESS,
    "FAILURE": PaperlessTask.Status.FAILURE,
    "REVOKED": PaperlessTask.Status.REVOKED,
}


def _extract_input_data(
    task_type: PaperlessTask.TaskType,
    task_kwargs: dict,
) -> dict:
    """Build the input_data dict stored on the PaperlessTask record.

    For consume_file tasks this includes the filename, MIME type, and any
    non-null overrides from the DocumentMetadataOverrides object.  For
    mail_fetch tasks it captures the account_ids list.
    """
    if task_type == PaperlessTask.TaskType.CONSUME_FILE:
        if task_kwargs.get("job_id"):
            from documents.models import DocumentJob

            job = DocumentJob.objects.get(pk=task_kwargs["job_id"])
            return {
                "filename": job.input["filename"],
                "mime_type": None,
                **(
                    {"source_path": job.input["original_path"]}
                    if job.input["original_path"]
                    else {}
                ),
                **(
                    {"mailrule_id": job.input["mailrule_id"]}
                    if job.input["mailrule_id"]
                    else {}
                ),
                "overrides": {
                    key: value
                    for key, value in job.input["overrides"].items()
                    if value is not None
                },
            }
        input_doc = task_kwargs.get("input_doc")
        overrides = task_kwargs.get("overrides")
        if input_doc is None:
            return {}
        data: dict = {
            "filename": input_doc.original_file.name,
            "mime_type": input_doc.mime_type,
        }
        if input_doc.original_path:  # pragma: no cover
            data["source_path"] = str(input_doc.original_path)
        if input_doc.mailrule_id:  # pragma: no cover
            data["mailrule_id"] = input_doc.mailrule_id
        if overrides:
            override_dict = {}
            for k, v in vars(overrides).items():
                if v is None or k.startswith("_"):
                    continue
                if isinstance(v, datetime.date):
                    v = v.isoformat()
                elif isinstance(v, Path):
                    v = str(v)
                override_dict[k] = v
            if override_dict:
                data["overrides"] = override_dict
        return data

    if task_type == PaperlessTask.TaskType.MAIL_FETCH:
        account_ids = task_kwargs.get("account_ids")
        if account_ids is not None:
            return {"account_ids": account_ids}
        return {}

    if task_type == PaperlessTask.TaskType.APPLY_AI_SUGGESTIONS:
        document_id = task_kwargs.get("document_id")
        if document_id is not None:
            return {"document_id": document_id}
        return {}

    return {}


def _determine_trigger_source(
    headers: dict,
) -> PaperlessTask.TriggerSource:
    """Resolve the TriggerSource for a task being published to the broker.

    Reads the trigger_source header set by the caller; falls back to MANUAL
    when the header is absent or contains an unrecognised value.
    """
    header_source = headers.get("trigger_source")
    if header_source is not None:
        try:
            return PaperlessTask.TriggerSource(header_source)
        except ValueError:
            pass
    return PaperlessTask.TriggerSource.MANUAL


def _extract_owner_id(
    task_type: PaperlessTask.TaskType,
    task_kwargs: dict,
) -> int | None:
    """Return the document owner for consumption tasks."""
    if task_type != PaperlessTask.TaskType.CONSUME_FILE:
        return None
    if task_kwargs.get("job_id"):
        from documents.models import DocumentJob

        return (
            DocumentJob.objects.get(pk=task_kwargs["job_id"])
            .input["overrides"]
            .get("owner_id")
        )
    overrides = task_kwargs.get("overrides")
    if overrides and hasattr(overrides, "owner_id"):
        return overrides.owner_id
    return None  # pragma: no cover


@before_task_publish.connect
def before_task_publish_handler(
    sender=None,
    headers=None,
    body=None,
    **kwargs,
) -> None:
    """
    Creates the PaperlessTask record when the task is published to broker.

    https://docs.celeryq.dev/en/stable/userguide/signals.html#before-task-publish
    https://docs.celeryq.dev/en/stable/internals/protocol.html#version-2
    """
    if headers is None or body is None:
        return

    task_name = headers.get("task", "")
    task_type = TRACKED_TASKS.get(task_name)
    if task_type is None:
        return

    try:
        # Close stale connections without disrupting a transaction publishing a task
        for connection in connections.all(initialized_only=True):
            if not connection.in_atomic_block:
                connection.close_if_unusable_or_obsolete()

        _, task_kwargs, _ = body
        task_id = headers["id"]

        if task_name == BULK_OPERATION_TASK_NAME:
            input_data = {
                "operation": task_kwargs["operation"],
                "document_count": len(task_kwargs["document_ids"]),
            }
            owner_id = task_kwargs["user_id"]
            if task_kwargs["operation"] == "delete":
                task_type = PaperlessTask.TaskType.BULK_DELETE
        else:
            input_data = _extract_input_data(task_type, task_kwargs)
            owner_id = _extract_owner_id(task_type, task_kwargs)
        if task_type in {
            PaperlessTask.TaskType.SEARCH_MAINTENANCE,
            PaperlessTask.TaskType.METADATA_CLASSIFY,
        }:
            from documents.models import DocumentJob

            job = DocumentJob.objects.get(pk=task_id)
            input_data = {
                key: job.input[key]
                for key in ("document_id", "operation")
                if key in job.input
            }
            owner_id = job.input.get("actor_id")
        trigger_source = _determine_trigger_source(headers)

        # A retried task is republished with the same task_id, so this fires
        # again for it; get_or_create keeps the original PENDING record
        # instead of raising a duplicate-key IntegrityError on the retry.
        PaperlessTask.objects.get_or_create(
            task_id=task_id,
            defaults={
                "task_type": task_type,
                "trigger_source": trigger_source,
                "status": PaperlessTask.Status.PENDING,
                "input_data": input_data,
                "owner_id": owner_id,
            },
        )
    except Exception:  # pragma: no cover
        logger.exception("Creating PaperlessTask failed")


@task_prerun.connect
def task_prerun_handler(sender=None, task_id=None, task=None, **kwargs) -> None:
    """
    Marks the task STARTED when execution begins on a worker.

    https://docs.celeryq.dev/en/stable/userguide/signals.html#task-prerun
    """
    if task_id is None:  # pragma: no cover
        return
    if task and task.name not in TRACKED_TASKS:
        return
    try:
        close_old_connections()
        PaperlessTask.objects.filter(
            task_id=task_id,
            status__in=[PaperlessTask.Status.PENDING, PaperlessTask.Status.STARTED],
        ).update(
            status=PaperlessTask.Status.STARTED,
            date_started=timezone.now(),
        )
    except Exception:  # pragma: no cover
        logger.exception("Setting PaperlessTask started failed")


def _send_bulk_operation_status(task: PaperlessTask | None) -> None:
    """Send the recorded outcome to the initiator."""
    try:
        if task is None or task.owner_id is None:
            return
        result_data = task.result_data or {}
        async_to_sync(get_channel_layer().group_send)(
            f"bulk_operations_{task.owner_id}",
            {
                "type": "bulk_operation_status",
                "data": {
                    "task_id": task.task_id,
                    "status": task.status,
                    "operation": task.input_data["operation"],
                    "error": result_data.get("error_message")
                    or result_data.get("reason", ""),
                },
            },
        )
    except Exception:
        # Just a notification failure
        logger.exception("Sending bulk operation status failed")


@task_postrun.connect
def task_postrun_handler(
    sender=None,
    task_id=None,
    task=None,
    retval=None,
    state=None,
    **kwargs,
) -> None:
    """
    Records task completion and result data for non-failure outcomes.

    Skips FAILURE states entirely, since task_failure_handler fires first
    and fully owns the failure path (status, date_done, duration, result_data).

    https://docs.celeryq.dev/en/stable/userguide/signals.html#task-postrun
    """
    if task_id is None:  # pragma: no cover
        return
    if task and task.name not in TRACKED_TASKS:
        return
    try:
        close_old_connections()

        new_status = _CELERY_STATE_TO_STATUS.get(state, PaperlessTask.Status.FAILURE)
        if new_status == PaperlessTask.Status.FAILURE:
            return

        now = timezone.now()
        try:
            task_instance = PaperlessTask.objects.get(task_id=task_id)
        except PaperlessTask.DoesNotExist:
            return
        if task_instance.status in PaperlessTask.COMPLETE_STATUSES:
            return

        from django.core.exceptions import ValidationError

        from documents.job_state import task_history_status
        from documents.models import DocumentJob

        try:
            job = DocumentJob.objects.filter(pk=task_id).first()
        except ValidationError:
            job = None
        if job is not None:
            new_status = task_history_status(job.status)
            if new_status is None:
                PaperlessTask.objects.filter(
                    pk=task_instance.pk,
                    status__in=[
                        PaperlessTask.Status.PENDING,
                        PaperlessTask.Status.STARTED,
                    ],
                ).update(status=PaperlessTask.Status.STARTED)
                return

        task_instance.status = new_status
        task_instance.date_done = now
        changed_fields = ["status", "date_done"]

        if task_instance.date_started:
            task_instance.duration_seconds = (
                now - task_instance.date_started
            ).total_seconds()
            changed_fields.append("duration_seconds")
        if task_instance.date_started and task_instance.date_created:
            task_instance.wait_time_seconds = (
                task_instance.date_started - task_instance.date_created
            ).total_seconds()
            changed_fields.append("wait_time_seconds")

        if isinstance(retval, dict):
            task_instance.result_data = retval
            changed_fields.append("result_data")
            if "duplicate_of" in retval:
                task_instance.status = PaperlessTask.Status.FAILURE
                changed_fields.append("status")

        updated = PaperlessTask.objects.filter(
            pk=task_instance.pk,
            status__in=[PaperlessTask.Status.PENDING, PaperlessTask.Status.STARTED],
        ).update(**{field: getattr(task_instance, field) for field in changed_fields})
        if updated and task and task.name == BULK_OPERATION_TASK_NAME:
            _send_bulk_operation_status(task_instance)
    except Exception:  # pragma: no cover
        logger.exception("Updating PaperlessTask failed")


@task_failure.connect
def task_failure_handler(
    sender=None,
    task_id=None,
    exception=None,
    args=None,
    traceback=None,
    **kwargs,
) -> None:
    """
    Records failure details when a task raises an exception.

    Fully owns the FAILURE path. task_postrun_handler skips FAILURE
    states so there is no overlap.

    https://docs.celeryq.dev/en/stable/userguide/signals.html#task-failure
    """
    if task_id is None:  # pragma: no cover
        return
    if sender and sender.name not in TRACKED_TASKS:  # pragma: no cover
        return
    try:
        from paperless_worker.outcome_helper import apply_outcome
        from paperless_worker.outcomes import failure_data

        apply_outcome(
            task_id,
            PaperlessTask.Status.FAILURE,
            failure_data(exception, traceback),
            timezone.now(),
            task_name=sender.name if sender else None,
        )
    except Exception:  # pragma: no cover
        logger.exception("Updating PaperlessTask on failure failed")


@task_revoked.connect
def task_revoked_handler(
    sender=None,
    request=None,
    *,
    terminated: bool = False,
    signum=None,
    expired: bool = False,
    **kwargs,
) -> None:
    """
    Marks the task REVOKED when it is cancelled before or during execution.

    This fires for tasks revoked while still queued (before task_prerun) as
    well as for tasks terminated mid-run.  task_postrun does NOT fire for
    pre-start revocations, so this handler is the only way to move those
    records out of PENDING.

    https://docs.celeryq.dev/en/stable/userguide/signals.html#task-revoked
    """
    task_id = request.id if request else None
    if task_id is None:  # pragma: no cover
        return
    if sender and sender.name not in TRACKED_TASKS:  # pragma: no cover
        return
    try:
        from paperless_worker.outcome_helper import apply_outcome
        from paperless_worker.outcomes import revoked_data

        apply_outcome(
            task_id,
            PaperlessTask.Status.REVOKED,
            revoked_data(expired=expired, terminated=terminated),
            timezone.now(),
            task_name=sender.name if sender else None,
        )
    except Exception:  # pragma: no cover
        logger.exception("Updating PaperlessTask on revocation failed")


@worker_process_init.connect
def close_connection_pool_on_worker_init(**kwargs) -> None:
    """
    Close the DB connection pool for each Celery child process after it starts.

    This is necessary because the parent process parse the Django configuration,
    initializes connection pools then forks.

    Closing these pools after forking ensures child processes have a valid connection.
    """
    for conn in connections.all(initialized_only=True):
        if conn.alias == "default" and hasattr(conn, "pool") and conn.pool:
            conn.close_pool()


@worker_process_shutdown.connect
def close_connection_pool_on_worker_shutdown(**kwargs) -> None:  # pragma: no cover
    """
    Close the DB connection pool when a Celery child process exits.

    When a child is replaced, closing its pool prevents connections lingering
    on the server until TCP keepalive reaps them and accumulating over time.
    """
    for conn in connections.all(initialized_only=True):
        if conn.alias == "default" and hasattr(conn, "pool") and conn.pool:
            conn.close_pool()


@legacy_consumption_receiver
def add_or_update_document_in_llm_index(sender, document, **kwargs):
    """
    Add or update a document in the LLM index when it is created or updated.
    """
    from documents.job_context import active_ingestion_job

    if kwargs.get("skip_ai_index") or active_ingestion_job.get() is not None:
        return
    ai_config = AIConfig()
    if ai_config.llm_index_enabled:
        from documents.tasks import update_document_in_llm_index

        update_document_in_llm_index.apply_async_on_commit(
            kwargs={"document_id": document.pk},
        )


@receiver(models.signals.post_delete, sender=Document)
def delete_document_from_llm_index(
    sender: Any,
    instance: Document,
    **kwargs: Any,
) -> None:
    """
    Delete a document from the LLM index when it is deleted.
    """
    ai_config = AIConfig()
    if ai_config.llm_index_enabled:
        from documents.tasks import remove_document_from_llm_index

        remove_document_from_llm_index.apply_async_on_commit(
            kwargs={"document_id": instance.pk},
        )
