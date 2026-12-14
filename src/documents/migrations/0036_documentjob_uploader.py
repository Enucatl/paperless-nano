from django.conf import settings
from django.db import migrations
from django.db import models
from django.db.models.deletion import SET_NULL


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0035_merge_upstream_3_5"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="documentjob",
            name="uploader",
            field=models.ForeignKey(
                null=True, on_delete=SET_NULL, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AlterModelOptions(
            name="documentjob",
            options={
                "permissions": [
                    ("process_parser", "Can process external parser work"),
                    ("process_metadata", "Can process external metadata work"),
                    ("process_search", "Can process external search maintenance"),
                    ("process_ingestion", "Can process external ingestion extensions"),
                    ("view_incoming_documents", "Can view incoming scanner documents"),
                ],
            },
        ),
    ]
