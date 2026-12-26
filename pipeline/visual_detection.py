"""Visual indexing, matching and archive queries on the existing semantic worker."""
import base64
import hashlib
import json
import os
from time import monotonic

from django.db import transaction
from pgvector.django import CosineDistance

from app.visual_pages import supported
from app.evidence import box_overlap
from app.visual_vectors import MODEL, decode, embeddings, regions, verify
from pipeline.attachment_cache import file_route
from pipeline.parser_client import call
from records import result_cache
from pipeline.parser_errors import ParserUnavailable
from pipeline.services import enqueue, finish, locked_current
from records.models import Attachment, Content, Message, Reference, VisualIndex, VisualRegion

MAX_PAGES = 200
MAX_REGIONS = 10000
MAX_HITS = 100


def failure(exc):
    """Keep parser dependency failures separate from visual model failures."""
    from pipeline.parser_errors import ParserError
    if isinstance(exc, ParserError):
        return {'error': type(exc).__name__, 'reason': str(exc),
                'component': exc.service, 'reason_code': 'parser_' + exc.reason}
    return {'error': type(exc).__name__, 'component': 'visual'}


def config(snapshot):
    options = snapshot.get("settings", {}).get("visual_detection", {})
    return {"enabled": options.get("enabled", True) is True,
            "index_all": options.get("index_all") is True}


def visual_category(spec):
    # A specific built-in type is a native finding, not a second generic
    # reference category. Legacy/other reference types keep their old route.
    return "RU_PASSPORT" if spec.get("kind") == "passport_ru" else "REFERENCE_DOCUMENT"


from app.rule_scope import rule_allowed


def references(snapshot):
    result = {}
    flags = snapshot.get("settings", {}).get("detectors", {})
    rules = [r for b in snapshot.get('groups', []) for r in b['rules']
             if r['kind'] == 'visual' and r.get('enabled', True)
             and rule_allowed(b['category'], r, snapshot.get('mail_direction'))
             and b['category']['id'] not in snapshot.get('inactive_categories', [])]
    if not flags.get('visual', True) or not flags.get('reference', True):
        return result
    for row in snapshot.get("references", []):
        spec = (row.get("fingerprint") or {}).get("visual_template")
        if not isinstance(spec, dict) or not spec.get("enabled", True):
            continue
        selected = [r for r in rules if r['config'].get('method') != 'russian_docs' and row['id'] in r['config'].get('reference_ids', [])]
        if selected:
            result[row['id']] = {**spec, 'threshold': min(r['config'].get('min_similarity', .85) for r in selected),
                                 'method': 'vector', 'rules': selected, 'original': spec}
    return result


def russian_rules(snapshot):
    flags = snapshot.get("settings", {}).get("detectors", {})
    if not flags.get("visual", True) or not flags.get("reference", True):
        return []
    return [r for b in snapshot.get("groups", []) if b["category"]["id"] not in snapshot.get("inactive_categories", [])
            for r in b["rules"] if r["kind"] == "visual" and r.get("enabled", True)
            and rule_allowed(b["category"], r, snapshot.get("mail_direction"))
            and r["config"].get("method") == "russian_docs"]


def visual_signature(name, mime):
    from django.conf import settings
    from app.config import settings as parser_settings
    return [os.getenv("MICE_VISUAL_CACHE_REVISION"), file_route(name, mime), MAX_PAGES, MAX_REGIONS,
            settings.MICE_IMPORT_MAX_OBJECTS, settings.MICE_IMPORT_MAX_BYTES, parser_settings().max_archive_depth]


def classify_attachment(raw, name, mime, document_id, rules):
    from app.russian_docs import MODEL as DOC_MODEL, DEFAULT_THRESHOLD, recognize, rule_accepts
    if not rules or not supported(name, mime):
        return [], []
    allowed = {kind for r in rules for kind in r["config"]["doc_types"]}
    threshold = min(r["config"].get("min_similarity", DEFAULT_THRESHOLD) for r in rules)
    signature = visual_signature(name, mime)
    key = result_cache.key("russian-docs-v1", signature[0],
                           [hashlib.sha256(raw).hexdigest(), DOC_MODEL, signature, sorted(allowed), threshold])
    root = name[:450]

    def compute():
        pages, errors = [], []
        for batch in page_batches(raw, name, mime=mime):
            errors.extend(e for e in batch.get("errors", []) if e != "image_too_small")
            for page in batch["pages"]:
                try:
                    image = decode(base64.b64decode(page["image"], validate=True))
                    classified = recognize(image, allowed=allowed, threshold=threshold)
                except Exception as exc:
                    errors.append("russian_docs_page_" + str(page["index"]) + ":" + type(exc).__name__)
                    continue
                part = page["part"]
                pages.append({"page": page["page"], "index": page["index"], "classified": classified,
                              "part": part[len(root):] if part.startswith(root) else part,
                              "relative": part.startswith(root)})
        return {"pages": pages, "errors": sorted(set(errors))}

    result = result_cache.reuse(key, "visual", compute, lambda value: not value["errors"])
    hits = []
    for page in result["pages"]:
        for hit in page["classified"]:
            accepted = [r["id"] for r in rules if rule_accepts(r["config"], hit)]
            if not accepted:
                continue
            hits.append({"category": "VISUAL_CANDIDATE", "source": "visual-reference",
                         "visual_rule_ids": accepted, "rule_id": accepted[0], "document_id": document_id,
                         "filename": name, "confidence": hit["score"], "threshold": threshold, "risk": 75,
                         "excerpt": "RussianDocsOCR: " + hit["label"], "reason": "Визуальная классификация документа",
                         "status": "ANALYZED", "start": 0, "end": 0, "version": DOC_MODEL,
                         "visual": {"page": page["page"], "page_index": page["index"],
                                    "part": root + page["part"] if page["relative"] else page["part"],
                                    "box": hit["box"], "method": "russian_docs", "doc_type": hit["doc_type"],
                                    "label": hit["label"], "model": DOC_MODEL,
                                    "score_kind": "centroid_distance", "object_count_uncertain": True}})
    return hits, result["errors"]


def needed(snapshot):
    opts = config(snapshot)
    return opts["index_all"] or (opts["enabled"] and bool(references(snapshot) or russian_rules(snapshot)))


def page_batches(raw, name, *, start=0, count=8, crop=None, mime=""):
    while start < MAX_PAGES:
        options = {"name": name[:450], "start": start, "count": count, "mime": mime[:100]}
        if crop is not None:
            options["crop"] = crop
        value = call("visual_pages", raw, json.dumps(options, ensure_ascii=False))
        yield value
        nxt = value.get("next")
        if nxt is None:
            return
        if type(nxt) is not int or nxt <= start:
            raise ValueError("Invalid visual page continuation")
        start = nxt
    yield {"pages": [], "errors": ["visual_page_limit"], "next": None}


def make_rows(raw, name, *, reference=False, mime=""):
    rows, errors, pages = [], [], 0
    if reference:
        image = decode(raw)
        for angle in (0, 90, 180, 270):
            rotated = image.rotate(angle, expand=True)
            rows.append({"page": 1, "page_index": 0, "part": "", "box": [0,0,1,1],
                         "rotation": angle, "embedding": next(embeddings([rotated]))})
        return rows, [], 1
    for batch in page_batches(raw, name, mime=mime):
        errors.extend(e for e in batch.get("errors", []) if e != "image_too_small")
        for page in batch["pages"]:
            image = decode(base64.b64decode(page["image"], validate=True))
            boxes = regions(image)
            if len(rows) + len(boxes) > MAX_REGIONS:
                return rows, sorted(set(errors + ["visual_region_limit"])), pages
            vectors = embeddings(image.crop(box) for box in boxes)
            for box, vector in zip(boxes, vectors, strict=True):
                normalized = [round(v/(image.width if i%2 == 0 else image.height), 6) for i,v in enumerate(box)]
                rows.append({"page": page["page"], "page_index": page["index"], "part": page["part"],
                             "box": normalized, "rotation": 0, "embedding": vector})
            pages += 1
    return rows, sorted(set(errors)), pages


def ensure_index(source, *, reference=False, job=None):
    field = "reference" if reference else "attachment"
    lookup = {field + "_id": source.pk}
    sha = source.blob_sha_ref_id
    mime = getattr(source, "mime", "")
    signature = visual_signature(source.name, mime)
    stamp = hashlib.sha256(json.dumps(signature).encode()).hexdigest()
    complete = VisualIndex.objects.filter(source_sha=sha, model=MODEL, cache_signature=stamp, complete=True)
    key = None if reference else result_cache.key("dinov2-index", signature[0], [sha, MODEL, stamp])

    def lookup_ready():
        current = complete.filter(**lookup).first()
        if current or reference:
            return current
        return complete.filter(attachment__isnull=False).select_related("attachment").first()

    with result_cache.fill(key, lookup=lookup_ready, seconds=720) as (cached, _):
        if not reference:
            result_cache.record("visual", eligible=True, hit=cached is not None, called=cached is None)
        if cached and getattr(cached, field + "_id") == source.pk:
            return cached
        if cached:
            rows = list(cached.regions.values("page", "page_index", "part", "box", "rotation", "embedding"))
            old = cached.attachment.name[:450]
            for row in rows:
                if row["part"].startswith(old):
                    row["part"] = source.name[:450] + row["part"][len(old):]
            errors, pages = [], cached.pages
        else:
            rows, errors, pages = make_rows(bytes(source.blob_sha_ref.data), source.name, reference=reference, mime=mime)
        with transaction.atomic():
            if job is not None:
                locked_current(job.pk, job.token)
            parent = type(source).objects.select_for_update().get(pk=source.pk)
            if parent.blob_sha_ref_id != sha:
                raise ValueError("Visual source changed")
            index, _ = VisualIndex.objects.update_or_create(**lookup, defaults={
                "source_sha": sha, "model": MODEL, "cache_signature": stamp, "complete": not errors,
                "errors": errors, "pages": pages})
            index.regions.all().delete()
            VisualRegion.objects.bulk_create([VisualRegion(index=index, **row) for row in rows], batch_size=100)
        return index


def crop_image(image, box):
    return image.crop(tuple(round(v*(image.width if i%2 == 0 else image.height)) for i,v in enumerate(box)))


def load_page(source, page_index):
    result = next(page_batches(bytes(source.blob_sha_ref.data), source.name, start=page_index, count=1, mime=source.mime))
    if not result["pages"] or result["pages"][0]["index"] != page_index:
        raise ValueError("Visual candidate page unavailable")
    return decode(base64.b64decode(result["pages"][0]["image"], validate=True))


def compare_attachment(source, index, ref_configs, ref_indexes):
    hits, errors = [], []
    if not ref_indexes:
        return hits, errors
    candidates = {}
    floor = min(ref_configs[r]["threshold"] for r in ref_indexes)
    targets = VisualRegion.objects.filter(index_id__in=[i.pk for i in ref_indexes.values()])
    reverse_ids = {i.pk:r for r,i in ref_indexes.items()}
    for region in index.regions.all().iterator(chunk_size=32):
        rows = list(targets.annotate(distance=CosineDistance("embedding", region.embedding))
                    .filter(distance__lte=1-floor).order_by("distance","pk")[:MAX_HITS+1])
        if len(rows)>MAX_HITS:
            errors.append("visual_candidate_limit")
        for target in rows[:MAX_HITS]:
            ref_id = reverse_ids[target.index_id]
            score = max(0.,min(1.,1-float(target.distance)))
            if score < ref_configs[ref_id]["threshold"]:
                continue
            pool = candidates.setdefault(ref_id, [])
            if any(existing.pk == region.pk for _, existing in pool):
                continue
            pool.append((score, region))
            pool.sort(key=lambda x: -x[0])
            del pool[5:]
    pages, samples = {}, {}
    for ref_id, pool in candidates.items():
        spec = ref_configs[ref_id]
        accepted_regions = []
        for score, region in pool:
            if any(existing.page_index == region.page_index and existing.part == region.part
                   and box_overlap(existing.box, region.box) >= .5 for existing in accepted_regions):
                continue
            result = None
            checks = spec.get('rules', [])
            needs_cv = spec["method"] == "combined" or any(r['config'].get('method', 'combined') == 'combined' for r in checks)
            if needs_cv:
                if ref_id not in samples:
                    samples[ref_id] = decode(bytes(ref_indexes[ref_id].reference.blob_sha_ref.data))
                if region.page_index not in pages:
                    pages[region.page_index] = load_page(source, region.page_index)
                result = verify(samples[ref_id], crop_image(pages[region.page_index], region.box))
            accepted = []
            for rule in checks:
                options = rule['config']
                if score < options.get('min_similarity', .85):
                    continue
                if options.get('method', 'combined') == 'combined' and (not result or not result['confirmed'] or
                        result.get('inliers', 0) < options.get('min_inliers', 8) or
                        result.get('inlier_ratio', 0) < options.get('min_inlier_ratio', .35)):
                    continue
                accepted.append(rule['id'])
            if not accepted:
                continue
            hits.append({"category": "VISUAL_CANDIDATE", "source": "visual-reference",
                         'visual_rule_ids': accepted,
                         "rule_id": ref_id, "reference_id": ref_id, "document_id": source.pk,
                         "filename": source.name, "confidence": score, "threshold": spec["threshold"], "risk": 75,
                         "reference_name": ref_indexes[ref_id].reference.name,
                         "excerpt": "Визуальное совпадение: " + ref_indexes[ref_id].reference.name,
                         "reason": "Визуальное сходство; не подтверждение подлинности",
                         "status": "ANALYZED", "start": 0, "end": 0, "version": MODEL,
                         "visual": {"page": region.page, "page_index": region.page_index,
                                    "part": region.part, "box": region.box, "opencv": result,
                                    "reference_id": ref_id}})
            accepted_regions.append(region)
    return hits, sorted(set(errors))


def analyze_message(message, snapshot, *, archive_only=False, job=None):
    opts = config(snapshot)
    refs = {} if archive_only or not opts["enabled"] else references(snapshot)
    doc_rules = [] if archive_only or not opts["enabled"] else russian_rules(snapshot)
    errors, hits, indexed = [], [], 0
    ref_indexes = {}
    for ref_id, spec in refs.items():
        try:
            ref = Reference.objects.get(pk=ref_id)
            if ref.fingerprint.get("visual_template") != spec.get('original', spec):
                raise ValueError("Reference changed")
            idx = ensure_index(ref, reference=True, job=job)
            if not idx.complete:
                raise ValueError("Reference index incomplete")
            ref_indexes[ref_id] = idx
        except (ParserUnavailable, result_cache.CacheBusy):
            # The worker defers temporary parser pressure; never publish partial evidence.
            raise
        except Exception as exc:
            errors.append({"engine":"visual","reference_id":ref_id, **failure(exc)})
    for source in Attachment.objects.filter(message=message).order_by("pk"):
        if not supported(source.name, source.mime):
            continue
        if not doc_rules or refs or opts["index_all"] or archive_only:
            try:
                index = ensure_index(source,job=job)
                indexed += 1
                errors.extend({"engine":"visual","document_id":source.pk,"error":e} for e in index.errors if e != "image_too_small")
                local, warnings = compare_attachment(source,index,refs,ref_indexes)
                hits.extend(local)
                errors.extend({"engine":"visual","document_id":source.pk,"error":e} for e in warnings)
            except (ParserUnavailable, result_cache.CacheBusy):
                raise
            except Exception as exc:
                errors.append({"engine":"visual","document_id":source.pk, **failure(exc)})
        if doc_rules:
            try:
                local, warnings = classify_attachment(bytes(source.blob_sha_ref.data), source.name, source.mime, source.pk, doc_rules)
                hits.extend(local)
                errors.extend({"engine":"visual","method":"russian_docs","document_id":source.pk,"error":e} for e in warnings)
            except (ParserUnavailable, result_cache.CacheBusy):
                raise
            except Exception as exc:
                errors.append({"engine":"visual","method":"russian_docs","document_id":source.pk, **failure(exc)})
    return hits, errors, indexed


def schedule(message, key):
    snapshot = message.content.analysis.get("configuration_snapshot", {})
    if not needed(snapshot) or not any(supported(name,mime) for name,mime in Attachment.objects.filter(message=message).values_list("name","mime")):
        return None
    return enqueue("visual.detect", {"message_id":message.pk,"content_id":message.content_id},
                   "visual-detect:"+key, max_attempts=1)


@transaction.atomic
def persist(job, hits, errors, indexed, *, terminal=False):
    if not terminal:
        locked_current(job.pk,job.token)
    from pipeline.evidence import same_generation
    from pipeline.inference import route
    source = Content.objects.filter(pk=job.payload["content_id"]).first()
    message = Message.objects.select_for_update().filter(pk=job.payload["message_id"]).first()
    if not source or not message or not same_generation(message,source):
        if not terminal:
            finish(job.pk,job.token,{"superseded":True})
        return
    current = message.content
    analysis = dict(current.analysis)
    # Older parser versions reported tiny natural images as errors; the
    # non-applicable visual check must not downgrade the whole message.
    errors = [e for e in errors if not (e.get("engine") == "visual" and e.get("error") == "image_too_small")]
    analysis['visual_candidates'] = hits
    analysis["findings"] = [f for f in analysis.get("findings",[]) if f.get("source")!="visual-reference"]
    analysis["engine_errors"] = [e for e in analysis.get("engine_errors",[]) if e.get("engine")!="visual"] + errors
    analysis["visual_detection"] = {"status":"PARTIAL" if errors else "OK","indexed":indexed,"matches":len(hits)}
    from app.check_diagnostics import execution_diagnostics
    analysis["execution_diagnostics"] = execution_diagnostics(analysis)
    content,_ = Content.objects.get_or_create(normalized_sha=hashlib.sha256(
        ("visual:"+str(job.pk)+":"+current.pk).encode()).hexdigest(),
        defaults={"text":current.text,"analysis":analysis,"version":current.version})
    message.content = content
    if errors:
        message.status="PARTIAL"
    message.save(update_fields=["content","status"])
    next_job = route(message,"visual:"+str(job.pk),after_visual=True)
    if not terminal:
        finish(job.pk,job.token,{"content_id":content.pk,"matches":len(hits),
                                "indexed":indexed,"errors":len(errors),"next_job_id":str(next_job.pk)})


@result_cache.tracked
def run(job):
    from pipeline.evidence import same_generation
    source = Content.objects.get(pk=job.payload["content_id"])
    message = Message.objects.get(pk=job.payload["message_id"])
    if not same_generation(message,source):
        finish(job.pk,job.token,{"superseded":True})
        return
    hits, errors, count = analyze_message(message,source.analysis["configuration_snapshot"],job=job)
    persist(job,hits,errors,count)


def authorized(job, *, write=False):
    from identity.models import User
    actor = User.objects.filter(pk=job.payload.get("actor"),is_active=True).first()
    if not actor or not actor.has_perm("identity.view_originals") or not actor.has_perm("identity.access_mice") or (
            write and not actor.has_perm("identity.investigate")):
        raise ValueError("Visual authorization revoked")
    return actor


def index_reference(job):
    authorized(job,write=True)
    ref = Reference.objects.get(pk=job.payload["reference_id"])
    if not ref.fingerprint.get("visual_template"):
        raise ValueError("Not a visual reference")
    idx = ensure_index(ref,reference=True,job=job)
    finish(job.pk,job.token,{"reference_id":ref.pk,"regions":idx.regions.count()})


def index_archive(job):
    authorized(job,write=True)
    message = Message.objects.get(pk=job.payload["message_id"])
    _, errors, count = analyze_message(message,{},archive_only=True,job=job)
    finish(job.pk,job.token,{"indexed":count,"errors":errors})


def search(job):
    authorized(job)
    from django.utils import timezone
    from datetime import timedelta
    if job.created_at < timezone.now()-timedelta(minutes=30):
        raise ValueError("Visual query expired")
    image = decode(base64.b64decode(job.payload["upload"],validate=True))
    threshold = float(job.payload["threshold"])
    target = job.payload.get("reference_id")
    method = job.payload.get("method", "auto")
    result_model = MODEL
    if method == "russian_docs":
        from app.russian_docs import MODEL as DOC_MODEL, recognize
        result_model = DOC_MODEL
        results = [{**hit, "matched": hit["score"] >= threshold,
                    "method": "russian_docs", "threshold": threshold,
                    "page": job.payload.get('page', 1), "part": job.payload.get('part', ''),
                    "score_kind": "centroid_distance"} for hit in recognize(image, threshold=0.)][:20]
    elif target:
        # Trial: query whole image and local regions against one selected reference.
        ref = Reference.objects.get(pk=target)
        idx = ensure_index(ref,reference=True)
        rows = []
        sample = decode(bytes(ref.blob_sha_ref.data))
        boxes = regions(image)
        for box, vector in zip(boxes, embeddings(image.crop(b) for b in boxes), strict=True):
            hit = idx.regions.annotate(distance=CosineDistance("embedding",vector)).order_by("distance").first()
            if hit is None:
                continue
            score = max(0.,min(1.,1-float(hit.distance)))
            if score >= threshold:
                check = verify(sample,image.crop(box)) if (ref.fingerprint["visual_template"]["method"] if method == "auto" else method)=="combined" else None
                rows.append({"score":score,"box":[round(v/(image.width if i%2==0 else image.height),6) for i,v in enumerate(box)],
                             "opencv":check,"matched":check is None or check["confirmed"]})
        results = sorted(rows,key=lambda x:(x["matched"],x["score"]),reverse=True)[:20]
    else:
        query = next(embeddings([image]))
        rows = VisualRegion.objects.filter(index__attachment__isnull=False,index__model=MODEL)
        rows = rows.annotate(distance=CosineDistance("embedding",query)).filter(distance__lte=1-threshold)
        results = []
        seen = set()
        for row in rows.select_related("index__attachment").order_by("distance","pk")[:500]:
            attachment = row.index.attachment
            key = (attachment.pk,row.page_index)
            if key in seen:
                continue
            seen.add(key)
            results.append({"attachment":attachment.pk,"message":attachment.message_id,"filename":attachment.name,
                            "page":row.page,"page_index":row.page_index,"part":row.part,"box":row.box,"score":max(0.,min(1.,1-float(row.distance)))})
            if len(results)>=MAX_HITS:
                break
    with transaction.atomic():
        current = locked_current(job.pk,job.token)
        current.payload = {k:v for k,v in current.payload.items() if k!="upload"}
        current.save(update_fields=["payload"])
        finish(job.pk,job.token,{"items":results,"model":result_model,
            "indexed_attachments":VisualIndex.objects.filter(attachment__isnull=False,model=MODEL,complete=True).count(),
            "partial_indexes":VisualIndex.objects.filter(attachment__isnull=False,model=MODEL,complete=False).count()})
