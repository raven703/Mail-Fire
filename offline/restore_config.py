import json
import os
import secrets
from pathlib import Path

from django.core import serializers
from django.db import transaction
from identity.models import User
from records.models import CategoryRule, Policy, MLModel

with transaction.atomic():
    CategoryRule.all_objects.all().delete()
    Policy.objects.all().delete()
    for obj in serializers.deserialize("json", open("/bundle/config.json").read()):
        if isinstance(obj.object, MLModel):
            manifest = json.loads(Path("/bundle/manifest.json").read_text())
            model = next(m for m in manifest["models"] if m.get("id") == obj.object.pk)
            obj.object.artifact = (Path("/bundle") / model["file"]).read_bytes()
        obj.save()
    if not User.objects.filter(username="admin").exists():
        User.objects.create_superuser("admin", os.environ["ADMIN_PASSWORD"], originals=True)