"""Transactional invalidation of the rebuildable list-only projection."""
from django.db import migrations, models
from django.utils import timezone

FORWARD = r"""
CREATE SEQUENCE mice_summary_revision_seq;
CREATE FUNCTION mice_summary_touch(mid text) RETURNS void LANGUAGE sql AS $$
    UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq')
    WHERE message_id = mid;
$$;
CREATE FUNCTION mice_summary_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM message_summary WHERE message_id = OLD.id;
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO message_summary
            (message_id, revision, valid, version, state, processing,
             attachment_count, incident_count, assessment_incomplete, created_at, updated_at)
        VALUES (NEW.id, nextval('mice_summary_revision_seq'), false, '', '', '{}'::jsonb, 0, 0, NULL, NEW.created_at, CURRENT_TIMESTAMP)
        ON CONFLICT (message_id) DO NOTHING;
    ELSIF OLD.status IS DISTINCT FROM NEW.status
       OR OLD.content_id IS DISTINCT FROM NEW.content_id
       OR OLD.created_at IS DISTINCT FROM NEW.created_at THEN
        UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq'),
            created_at = NEW.created_at WHERE message_id = NEW.id;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER mice_summary_message_change AFTER INSERT OR UPDATE OR DELETE ON messages
FOR EACH ROW EXECUTE FUNCTION mice_summary_message();

CREATE FUNCTION mice_summary_child() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN PERFORM mice_summary_touch(OLD.message_id); END IF;
    IF TG_OP <> 'DELETE' THEN
        IF TG_OP = 'INSERT' THEN PERFORM mice_summary_touch(NEW.message_id);
        ELSIF NEW.message_id IS DISTINCT FROM OLD.message_id THEN
            PERFORM mice_summary_touch(NEW.message_id);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER mice_summary_attachment_change AFTER INSERT OR UPDATE OR DELETE ON attachments
FOR EACH ROW EXECUTE FUNCTION mice_summary_child();
CREATE TRIGGER mice_summary_incident_change AFTER INSERT OR UPDATE OR DELETE ON incidents
FOR EACH ROW EXECUTE FUNCTION mice_summary_child();
CREATE TRIGGER mice_summary_revision_change AFTER INSERT OR UPDATE OR DELETE ON mice_analysis_revisions
FOR EACH ROW EXECUTE FUNCTION mice_summary_child();

CREATE FUNCTION mice_summary_content() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.analysis IS NOT DISTINCT FROM OLD.analysis THEN RETURN NULL; END IF;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq')
        WHERE message_id IN (
            SELECT id FROM messages WHERE content_id = OLD.id
            UNION SELECT payload->>'message_id' FROM mice_work_items
            WHERE payload->>'content_id' = OLD.id
        );
    END IF;
    IF TG_OP = 'INSERT' THEN
        UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq')
        WHERE message_id IN (
            SELECT id FROM messages WHERE content_id = NEW.id
            UNION SELECT payload->>'message_id' FROM mice_work_items
            WHERE payload->>'content_id' = NEW.id
        );
    END IF;
    RETURN NULL;
END;
$$;
CREATE INDEX mice_work_content_summary_idx ON mice_work_items ((payload->>'content_id'));
CREATE INDEX mice_work_message_summary_idx ON mice_work_items ((payload->>'message_id'), created_at DESC);
CREATE INDEX mice_message_content_summary_idx ON messages (content_id);
CREATE TRIGGER mice_summary_content_change AFTER INSERT OR UPDATE OR DELETE ON contents
FOR EACH ROW EXECUTE FUNCTION mice_summary_content();

CREATE FUNCTION mice_summary_job() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE old_mid text; new_mid text; old_job uuid; new_job uuid;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        IF OLD.kind IN ('analysis.analyze', 'ingestion.parse', 'analysis.grouped',
            'neural.grouped', 'llm.grouped', 'visual.detect', 'semantic.detect',
            'ml.infer', 'neural.infer', 'policy.evaluate') THEN
            old_mid := OLD.payload->>'message_id';
        END IF;
        old_job := OLD.id;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        IF NEW.kind IN ('analysis.analyze', 'ingestion.parse', 'analysis.grouped',
            'neural.grouped', 'llm.grouped', 'visual.detect', 'semantic.detect',
            'ml.infer', 'neural.infer', 'policy.evaluate') THEN
            new_mid := NEW.payload->>'message_id';
        END IF;
        new_job := NEW.id;
    END IF;
    UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq')
    WHERE message_id IN (
        SELECT old_mid UNION SELECT new_mid UNION
        SELECT r.message_id FROM mice_policy_evaluations e
        JOIN mice_analysis_revisions r ON r.id = e.analysis_id
        WHERE e.job_id IN (old_job, new_job)
    );
    RETURN NULL;
END;
$$;
CREATE TRIGGER mice_summary_job_change AFTER INSERT OR UPDATE OR DELETE ON mice_work_items
FOR EACH ROW EXECUTE FUNCTION mice_summary_job();

CREATE FUNCTION mice_summary_evaluation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE old_revision uuid; new_revision uuid;
BEGIN
    IF TG_OP <> 'INSERT' THEN old_revision := OLD.analysis_id; END IF;
    IF TG_OP <> 'DELETE' THEN new_revision := NEW.analysis_id; END IF;
    UPDATE message_summary SET valid = false, revision = nextval('mice_summary_revision_seq')
    WHERE message_id IN (
        SELECT message_id FROM mice_analysis_revisions
        WHERE id IN (old_revision, new_revision)
    );
    RETURN NULL;
END;
$$;
CREATE TRIGGER mice_summary_evaluation_change AFTER INSERT OR UPDATE OR DELETE ON mice_policy_evaluations
FOR EACH ROW EXECUTE FUNCTION mice_summary_evaluation();

INSERT INTO message_summary
    (message_id, revision, valid, version, state, processing,
     attachment_count, incident_count, assessment_incomplete, created_at, updated_at)
SELECT id, nextval('mice_summary_revision_seq'), false, '', '', '{}'::jsonb, 0, 0, NULL, created_at, CURRENT_TIMESTAMP
FROM messages ON CONFLICT (message_id) DO NOTHING;
"""
REVERSE = """
DROP TRIGGER IF EXISTS mice_summary_evaluation_change ON mice_policy_evaluations;
DROP TRIGGER IF EXISTS mice_summary_job_change ON mice_work_items;
DROP TRIGGER IF EXISTS mice_summary_content_change ON contents;
DROP TRIGGER IF EXISTS mice_summary_revision_change ON mice_analysis_revisions;
DROP TRIGGER IF EXISTS mice_summary_incident_change ON incidents;
DROP TRIGGER IF EXISTS mice_summary_attachment_change ON attachments;
DROP TRIGGER IF EXISTS mice_summary_message_change ON messages;
DROP FUNCTION IF EXISTS mice_summary_evaluation();
DROP FUNCTION IF EXISTS mice_summary_job();
DROP FUNCTION IF EXISTS mice_summary_content();
DROP FUNCTION IF EXISTS mice_summary_child();
DROP FUNCTION IF EXISTS mice_summary_message();
DROP FUNCTION IF EXISTS mice_summary_touch(text);
DROP INDEX IF EXISTS mice_work_content_summary_idx;
DROP INDEX IF EXISTS mice_work_message_summary_idx;
DROP INDEX IF EXISTS mice_message_content_summary_idx;
DROP SEQUENCE IF EXISTS mice_summary_revision_seq;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("records", "0021_workspace_search_indexes"),
        ("policy_engine", "0001_initial"),
    ]
    operations = [
        migrations.CreateModel(name="MessageSummary", fields=[
            ("message_id", models.CharField(max_length=36, primary_key=True, serialize=False)),
            ("revision", models.BigIntegerField(default=1)),
            ("valid", models.BooleanField(default=False)),
            ("version", models.CharField(max_length=64, default="")),
            ("state", models.CharField(max_length=24, default="")),
            ("processing", models.JSONField(default=dict)),
            ("attachment_count", models.PositiveIntegerField(default=0)),
            ("incident_count", models.PositiveIntegerField(default=0)),
            ("assessment_incomplete", models.JSONField(null=True)),
            ("created_at", models.DateTimeField()),
            ("updated_at", models.DateTimeField(default=timezone.now)),
        ], options={"db_table": "message_summary", "indexes": [
            models.Index(fields=["valid", "version", "state"], name="msg_summary_state_idx"),
            models.Index(fields=["valid", "-created_at"], name="msg_summary_hot_idx"),
        ]}),
        migrations.RunSQL(FORWARD, REVERSE),
    ]
