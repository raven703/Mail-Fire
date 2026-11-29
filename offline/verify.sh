#!/bin/sh
. "$(dirname "$0")/common.sh"
dc exec -T web python manage.py check
dc exec -T web python -c 'import urllib.request; assert urllib.request.urlopen("http://localhost:8000/api/health").status == 200'
dc exec -T web python manage.py shell -c 'from records.models import Message,Attachment,Incident,Audit,Category,CategoryRule; assert not any(m.objects.exists() for m in (Message,Attachment,Incident,Audit)); assert Category.objects.exists(); assert CategoryRule.objects.exists(); print("Configuration present; no messages, attachments, incidents or audit")'
dc exec -T web python manage.py shell -c 'import hashlib; from records.models import MLModel,CategoryRule; hashes={hashlib.sha256(bytes(m.artifact)).hexdigest() for m in MLModel.objects.all()}; selected={r.config["model_sha256"] for r in CategoryRule.objects.filter(kind="ml") if r.config.get("model_sha256")}; assert selected <= hashes; print("Selected inference artifacts present")'
dc ps