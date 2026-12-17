"""Search/list indexes for the frozen PostgreSQL schema. No source data rewrite."""
from django.db import migrations

INDEXES = (
    ("mice_msg_date_id_idx", "messages", "(created_at DESC, id ASC)"),
    ("mice_inc_date_id_idx", "incidents", "(created_at DESC, id ASC)"),
    ("mice_inc_status_date_idx", "incidents", "(status, created_at DESC, id ASC)"),
    ("mice_inc_owner_date_idx", "incidents", "(assignee, created_at DESC, id ASC)"),
    ("mice_event_first_idx", "mail_events", "(message_id, created_at, id)"),
    ("mice_event_source_idx", "mail_events", "(source, message_id)"),
    ("mice_event_direction_idx", "mail_events", "(direction, message_id)"),
    ("mice_attachment_msg_idx", "attachments", "(message_id)"),
    ("mice_msg_subject_trgm", "messages", "USING gin (UPPER(TRANSLATE(CAST(subject AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_msg_sender_trgm", "messages", "USING gin (UPPER(TRANSLATE(CAST(sender AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_msg_recip_trgm", "messages", "USING gin (UPPER(TRANSLATE(CAST(recipients::varchar AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_msg_header_trgm", "messages", "USING gin (UPPER(TRANSLATE(CAST(headers::varchar AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_content_text_trgm", "contents", "USING gin (UPPER(TRANSLATE(CAST(text AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_content_fts_idx", "contents", "USING gin (to_tsvector('simple'::regconfig, COALESCE(text, '')))"),
    ("mice_attachment_name_trgm", "attachments", "USING gin (UPPER(TRANSLATE(CAST(name AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_attachment_mime_trgm", "attachments", "USING gin (UPPER(TRANSLATE(CAST(mime AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_attachment_text_trgm", "attachments", "USING gin (UPPER(TRANSLATE(CAST(text AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_policy_name_trgm", "policies", "USING gin (UPPER(TRANSLATE(CAST(name AS text), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')) gin_trgm_ops)"),
    ("mice_inc_policy_hits_gin", "incidents", "USING gin (policy_hits jsonb_path_ops)"),
    ("mice_inc_findings_gin", "incidents", "USING gin (findings jsonb_path_ops)"),
)


def index_definition(definition):
    # Frozen equivalent of UnicodeIContains' necessary ASCII condition. Keep
    # the exact Unicode predicate in the lookup to reject transliteration
    # collisions. This also indexes Cyrillic on existing LC_CTYPE=C databases.
    if "gin_trgm_ops" not in definition:
        return definition
    return definition.replace("USING gin (", "USING gin (TRANSLATE(", 1).replace(
        " gin_trgm_ops)",
        ", 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456') gin_trgm_ops)")


class Migration(migrations.Migration):
    dependencies = [("records", "0020_unified_detector_rules")]
    operations = [
        migrations.RunSQL(
            sql=f"CREATE INDEX IF NOT EXISTS {name} ON {table} {index_definition(definition)}",
            reverse_sql=f"DROP INDEX IF EXISTS {name}",
        )
        for name, table, definition in INDEXES
    ]
