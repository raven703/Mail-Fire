"""Category group editor and a dry-run route on the existing worker queues."""
import base64
import json
from uuid import uuid4
from time import monotonic
from django.utils import timezone

from django.conf import settings
from pipeline.smtp_config import internal_domains
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from app.rule_groups import fixed_groups, validate_fixed_groups
from policy_engine.rule_config import INDEPENDENT_KINDS
from pipeline.evidence import configuration
from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.models import Audit, Category, CategoryRule, Message, Policy
from pipeline.trial_progress import trial_execution


def draft_config(category, groups):
    config = configuration()
    bucket = next((b for b in config["groups"] if b["category"]["id"] == category.pk), None)
    if bucket is None:
        raise ValueError("Для прогона включите категорию и хотя бы одно правило.")
    bucket["category"]["combination"] = {"groups": groups}
    return {**config, "groups": [bucket]}


def trial_settings(request):
    return {"owner": str(request.user.pk), "submitted_at": timezone.now().isoformat(), "allow_llm": request.POST.get("allow_llm") == "on",
            "internal_domains": internal_domains(),
            "policies": list(Policy.objects.order_by("priority", "id").values(
                "id", "name", "enabled", "archived", "shadow", "conditions"))}


@trial_execution('Подготовка сообщения', 'preparation')
def prepare_trial(job):
    from pipeline.analysis import validate
    from pipeline.grouped_detection import worker_kind
    from pipeline.parser_client import call
    from records.ocr_settings import configuration as ocr_configuration

    config = job.payload["configuration"]
    ocr = ocr_configuration()
    tick = monotonic()
    result = call("analyze_message", json.dumps({
        "original": job.payload["upload"], "configuration": {**config, "groups": []},
        "ocr_enabled": ocr["enabled"], "ocr_provider": ocr["provider"],
    }).encode())
    parsed, rows, evidence = validate(result)
    reference_hits = list(evidence['findings'])
    # Uploaded trial artifacts stay transient: never create Message/Attachment
    # rows or update archive indexes merely to test a category.
    visual_rules = [r for b in config['groups'] for r in b['rules'] if r['kind'] == 'visual']
    flags = config.get('settings', {}).get('detectors', {})
    visual_diagnostics = []
    if visual_rules and flags.get('visual', True) and flags.get('reference', True) and config.get('settings', {}).get('visual_detection', {}).get('enabled', True):
        from app.visual_vectors import decode, embeddings, regions, verify
        from app.visual_trial_diagnostics import diagnostic, observe_vector
        from pipeline.visual_detection import references as visual_references, page_batches, russian_rules, classify_attachment
        from app.visual_pages import supported
        from records.models import Reference
        specs = visual_references(config)
        samples, vectors, names = {}, {}, {}
        for ref_id in specs:
            ref = Reference.objects.select_related('blob_sha_ref').get(pk=ref_id)
            names[ref_id] = ref.name
            samples[ref_id] = decode(bytes(ref.blob_sha_ref.data))
            vectors[ref_id] = list(embeddings(samples[ref_id].rotate(angle, expand=True) for angle in (0, 90, 180, 270)))
        doc_rules = russian_rules(config)
        for row in rows:
            applicable = supported(row['name'], row['mime'])
            classifiers = {rule['id']: diagnostic(rule, row['name'], reason='' if applicable else 'Тип вложения не поддерживается')
                           for rule in doc_rules}
            comparisons = {}
            for rule in visual_rules:
                if not rule.get('enabled', True) or rule['config'].get('method') == 'russian_docs':
                    continue
                for ref_id in rule['config'].get('reference_ids', []):
                    active = any(r['id'] == rule['id'] for r in specs.get(ref_id, {}).get('rules', []))
                    reason = ('Эталон отсутствует, отключён или не выбран для проверки' if not active else
                              '' if applicable else 'Тип вложения не поддерживается')
                    comparisons[rule['id'], ref_id] = diagnostic(rule, row['name'], names.get(ref_id), ref_id, reason)
            visual_diagnostics.extend(classifiers.values())
            visual_diagnostics.extend(comparisons.values())
            if doc_rules and applicable:
                local, errors = classify_attachment(row['raw'], row['name'], row['mime'], row['id'], doc_rules,
                                                    diagnostics=classifiers)
                if errors:
                    raise ValueError('Неполный прогон RussianDocsOCR: ' + ', '.join(errors))
                reference_hits.extend(local)
            if not specs or not applicable:
                continue
            for batch in page_batches(row['raw'], row['name'], mime=row['mime']):
                if batch.get('errors'):
                    raise ValueError('Не удалось полностью подготовить страницы визуального прогона')
                for page in batch['pages']:
                    for entry in comparisons.values():
                        if not entry['reason']:
                            entry['pages'] += 1
                    image = decode(base64.b64decode(page['image'], validate=True))
                    boxes = regions(image)
                    for box, vector in zip(boxes, embeddings(image.crop(b) for b in boxes), strict=True):
                        for ref_id, spec in specs.items():
                            score = max(sum(a*b for a, b in zip(vector, target, strict=True)) for target in vectors[ref_id])
                            cv = None
                            accepted = []
                            for rule in spec['rules']:
                                entry = comparisons[rule['id'], ref_id]
                                if score >= entry['threshold'] and entry['method'] == 'combined' and cv is None:
                                    cv = verify(samples[ref_id], image.crop(box))
                                if observe_vector(entry, score, page['page'], cv):
                                    accepted.append(rule['id'])
                            if accepted:
                                reference_hits.append({'category': 'VISUAL_CANDIDATE', 'source': 'visual-reference',
                                    'reference_id': ref_id, 'rule_id': ref_id, 'visual_rule_ids': accepted,
                                    'confidence': score, 'start': 0, 'end': 0, 'excerpt': 'Визуальное совпадение',
                                    'document_id': row['id'], 'visual': {'page': page['page'], 'page_index': page['index'],
                                        'part': page['part'], 'box': [v/(image.width if i % 2 == 0 else image.height) for i, v in enumerate(box)], 'opencv': cv}})
    elif visual_rules:
        from app.visual_trial_diagnostics import diagnostic
        visual_diagnostics = [diagnostic(rule, row['name'], reason='Визуальная проверка отключена')
                              for rule in visual_rules if rule.get('enabled', True) for row in rows]
    semantic_rules = [r for b in config['groups'] for r in b['rules'] if r['kind'] == 'semantic']
    if semantic_rules and flags.get('semantic', True):
        from pipeline.semantic_detection import compare_documents
        ids = sorted({key for r in semantic_rules for key in r['config']['reference_ids']})
        local, errors, _ = compare_documents([('body', '', parsed['text']), *((r['id'], r['name'], r['text']) for r in rows)], ids,
                                            min(r['config'].get('min_similarity', .8) for r in semantic_rules))
        if errors:
            raise ValueError('Семантический прогон неполон: проверьте существующие индексы эталонов')
        reference_hits.extend(local)
    config = {**config, "attachment_ocr": {row["id"]: row["details"] for row in rows},
              "body_representations": parsed.get("body_representations", [])}
    trial = {**job.payload["trial"], "visual_diagnostics": visual_diagnostics,
             "sender": parsed["sender"], "recipients": parsed["recipients"],
             "subject": parsed["subject"], "parse_ms": round((monotonic() - tick) * 1000, 2),
             "extraction": [{"document": row["name"], "status": row["status"], "chars": len(row["text"])} for row in rows]}
    parts = [["subject", "", parsed["subject"]], ["body", "", parsed["text"]]]
    parts.extend([row["id"], row["name"], row["text"]] for row in rows)
    trial["sources"] = [{"document": "Тема" if key == "subject" else "Тело письма" if key == "body" else name,
                         "chars": len(content)} for key, name, content in parts]
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        following = enqueue(worker_kind(config), {"configuration": config, "trial": trial,
                            'previous_trial_job': str(job.pk),
                            "parts": parts, "references": reference_hits}, "trial:" + str(job.pk), max_attempts=1)
        current.payload = {key: value for key, value in current.payload.items() if key != "upload"}
        current.save(update_fields=["payload"])
        finish(job.pk, job.token, {"next_job": str(following.pk)})


def start_trial(request, category, groups):
    trial, config = trial_settings(request), draft_config(category, groups)
    trial["category_id"] = category.pk
    upload = request.FILES.get("mail")
    identifier = request.POST.get("message_id", "").strip() or request.POST.get("message", "").strip()
    if bool(upload) == bool(identifier):
        raise ValueError("Выберите письмо или загрузите один файл.")
    key = "category-trial:" + uuid4().hex
    if upload:
        if not upload.name.lower().endswith(".eml") or not 0 < upload.size <= settings.MICE_MAX_MESSAGE_BYTES:
            raise ValueError("Выберите непустой файл .eml в пределах лимита входящих писем.")
        trial["filename"] = upload.name
        semantic = any(r['kind'] in {'visual', 'semantic'} for b in config['groups'] for r in b['rules'])
        return enqueue('semantic.group_trial' if semantic else "analysis.group_trial", {"configuration": config, "trial": trial,
                       "upload": base64.b64encode(upload.read()).decode()}, key, max_attempts=1)
    from pipeline.grouped_detection import worker_kind
    message = get_object_or_404(Message.objects.select_related("content"), pk=identifier)
    if not message.content_id or message.status not in {"ANALYZED", "PARTIAL"}:
        raise ValueError("У письма ещё нет сохранённого анализа.")
    from records.models import Incident
    incident = Incident.objects.filter(message=message).only("risk", "policy_hits").first()
    trial.update(sender=message.sender, recipients=message.recipients, subject=message.subject,
                 baseline={"incident": bool(incident and any(h.get("active") for h in incident.policy_hits)),
                           "exists": incident is not None, "risk": incident.risk if incident else 0})
    from records.models import Attachment
    attachments = list(Attachment.objects.filter(message=message).order_by("pk"))
    representations = message.content.analysis.get("body_representations", [])
    if not representations:
        from app.semantic_text import body_representations
        reconstructed, recovered = body_representations(bytes(message.original_sha_ref.data))
        length = message.content.analysis.get('semantic_body_length')
        if type(length) is int and reconstructed == message.content.text[:length]:
            representations = recovered
    config = {**config, "attachment_ocr": {row.pk: row.details for row in attachments},
              "body_representations": representations}
    trial["extraction"] = [{"document": row.name, "status": row.status, "chars": len(row.text)}
                           for row in attachments]
    body_length = message.content.analysis.get("semantic_body_length")
    if type(body_length) is not int or not 0 <= body_length <= len(message.content.text):
        raise ValueError("Для этого письма сначала выполните повторный анализ: граница тела не сохранена.")
    parts = [("subject", "", message.subject), ("body", "", message.content.text[:body_length]),
             *((row.pk, row.name, row.text) for row in attachments)]
    trial["sources"] = [{"document": "Тема" if key == "subject" else "Тело письма" if key == "body" else name,
                         "chars": len(content)} for key, name, content in parts]
    if any(r['kind'] in {'visual', 'semantic'} for b in config['groups'] for r in b['rules']):
        # Recompute against the trial's selected rules/thresholds rather than
        # accepting candidates authorized by a different historical rule set.
        return enqueue('semantic.group_trial', {'configuration': config, 'trial': trial,
            'upload': base64.b64encode(bytes(message.original_sha_ref.data)).decode()}, key, max_attempts=1)
    return enqueue(worker_kind(config), {"configuration": config, "trial": trial,
                   "parts": parts,
                   "references": message.content.analysis.get("findings", []) + message.content.analysis.get('visual_candidates', []) + message.content.analysis.get('detector_candidates', []) + message.content.analysis.get('semantic_candidates', [])}, key, max_attempts=1)


def group_rows(category):
    if not category.pk:
        return []
    return [{"id": r.pk, "title": r.title or r.kind, "kind": r.kind, "enabled": r.enabled,
             "independent_detection": r.kind in INDEPENDENT_KINDS and
                 (r.config or {}).get("independent_detection") is True and not (r.config or {}).get("builtin_context")}
            for r in CategoryRule.objects.filter(category=category).order_by("priority", "created_at", "pk")]


def initial_groups(category, rows):
    return fixed_groups({"id": category.pk, "combination": category.combination,
                         "match_mode": category.match_mode}, rows)


def parse_groups(raw):
    if not raw or not raw.strip():
        raise ValueError("Настройки групп не переданы. Обновите страницу и повторите действие.")
    try:
        groups = json.loads(raw)
        json.dumps(groups, allow_nan=False)
        return groups
    except (ValueError, RecursionError) as exc:
        raise ValueError("Не удалось прочитать настройки групп. Обновите страницу и повторите действие.") from exc


def validate_group_submission(category, submitted, rows):
    # Do not silently overwrite a previously saved multi-group decision.
    initial_groups(category, rows)
    return validate_fixed_groups(submitted, rows)


def group_editor_context(request, category, initial=None, rows=None):
    rows = group_rows(category) if rows is None else rows
    from pipeline.llm_control import configuration, active
    options = configuration()
    model = options["model"] if active(options) else ""
    # Invalid POSTs must never supply a malformed structure to the JS editor.
    valid_shape = isinstance(initial, list) and len(initial) == 2 and all(
        isinstance(g, dict) and isinstance(g.get("title"), str)
        and g.get("mode") in ("any", "all", "priority")
        and g.get("role") in ("context", "neural")
        and isinstance(g.get("rules"), list) and all(isinstance(k, str) for k in g["rules"])
        for g in initial)
    layout_error = ""
    try:
        persisted = initial_groups(category, rows)
    except ValueError as exc:
        # Keep incompatible legacy settings intact; never save a guessed merge.
        layout_error = str(exc)
        persisted = fixed_groups({"combination": {"groups": []}}, rows)
    if not valid_shape or [g.get("role") for g in initial] != ["context", "neural"] or layout_error:
        initial = persisted
    return {
        "group_layout_error": layout_error,
        "initial_groups": initial, "llm_model": model,
        "initial_groups_json": json.dumps(initial, ensure_ascii=False),
        "rules_json": json.dumps(rows, ensure_ascii=False),
        "messages": Message.objects.filter(status__in=("ANALYZED", "PARTIAL")).only("id", "subject").order_by("-created_at")[:50]
                    if request.user.has_perm("identity.view_originals") else (),
        "selected_message": request.POST.get("message", request.GET.get("message", "")),
        "has_group_trial": bool(category.pk),
    }


@require_http_methods(["GET", "POST"])
def group_editor(request, category_id):
    """Compatibility endpoint for existing links and previously opened forms."""
    if not request.user.has_perm("identity.administer"):
        return HttpResponseForbidden("Недостаточно прав")
    category = get_object_or_404(Category.objects.exclude(mode='label'), pk=category_id)
    if request.method == "GET":
        from django.urls import reverse
        from urllib.parse import urlencode
        params = {"edit": "1", "tab": "groups"}
        if request.GET.get("message"):
            params["message"] = request.GET["message"]
        return redirect(reverse("category-detail", kwargs={"category_id": category.pk}) + "?" + urlencode(params))
    error = ""
    initial = None
    try:
        action = request.POST.get("action")
        if action not in {"trial", "save"}:
            raise ValueError("Выберите сохранение или пробный прогон.")
        submitted = parse_groups(request.POST.get("groups"))
        with transaction.atomic():
            category = Category.objects.select_for_update().exclude(mode='label').get(pk=category.pk)
            groups = validate_group_submission(category, submitted, group_rows(category))
            initial = groups
            if action == "trial":
                if not request.user.has_perm("identity.view_originals"):
                    return HttpResponseForbidden("Недостаточно прав")
                trial = start_trial(request, category, groups)
                return redirect("category-group-trial", category_id=category.pk, job_id=trial.pk)
            category.match_mode = "any"
            category.combination = {"groups": groups}
            category.save(update_fields=["match_mode", "combination"])
            Audit.objects.create(actor=request.user.pk, action="category_groups_update", target=category.pk)
        return redirect("categories-page")
    except (ValueError, KeyError, TypeError) as exc:
        error = str(exc)
    return render(request, "policy_engine/group_editor.html", {
        "category": category, "error": error, **group_editor_context(request, category, initial),
    }, status=400)


@require_http_methods(["GET"])
def group_trial(request, category_id, job_id):
    if not (request.user.has_perm("identity.administer") and request.user.has_perm("identity.view_originals")):
        return HttpResponseForbidden("Недостаточно прав")
    job = get_object_or_404(WorkItem, pk=job_id, payload__trial__category_id=category_id,
                           payload__trial__owner=str(request.user.pk))
    if job.output.get("next_job"):
        return redirect("category-group-trial", category_id=category_id, job_id=job.output["next_job"])
    from policy_engine.trial_presentation import trace_sections
    trial = job.payload["trial"]
    from pipeline.trial_progress import execution_view
    execution = execution_view(job)
    return render(request, "policy_engine/group_trial.html", {"category_id": category_id, "job": job,
                  "trial": trial, "execution": execution, "sections": trace_sections(job.output.get("trace", [])),
                  "output": job.output, "extraction": job.payload["trial"].get("extraction", []),
                  "baseline": job.payload["trial"].get("baseline")})
