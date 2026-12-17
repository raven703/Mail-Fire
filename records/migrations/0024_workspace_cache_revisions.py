"""Transactional list dependencies, independent of metrics/audit/session writes."""
from django.db import migrations


TABLES = {
    'messages': 'messages', 'incidents': 'incidents', 'attachments': 'attachments',
    'contents': 'contents', 'mail_events': 'events', 'policies': 'policies',
    'categories': 'categories', 'mice_users': 'users',
    'mice_analysis_revisions': 'analysis', 'mice_policy_evaluations': 'evaluations',
}

FORWARD = """
CREATE TABLE mice_workspace_revisions (scope text PRIMARY KEY, revision bigint NOT NULL DEFAULT 0);
CREATE FUNCTION mice_workspace_bump(key text) RETURNS void LANGUAGE sql AS $$
    INSERT INTO mice_workspace_revisions(scope, revision) VALUES (key, 1)
    ON CONFLICT (scope) DO UPDATE SET revision = mice_workspace_revisions.revision + 1;
$$;
CREATE FUNCTION mice_workspace_table_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM mice_workspace_bump(TG_ARGV[0]);
    RETURN NULL;
END;
$$;
CREATE FUNCTION mice_workspace_receipt_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN PERFORM mice_workspace_bump('read:' || OLD.user_id::text); END IF;
    IF TG_OP <> 'DELETE' THEN
        IF TG_OP = 'INSERT' THEN PERFORM mice_workspace_bump('read:' || NEW.user_id::text);
        ELSIF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
            PERFORM mice_workspace_bump('read:' || NEW.user_id::text);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
CREATE FUNCTION mice_workspace_job_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        IF OLD.kind IN ('analysis.analyze', 'ingestion.parse', 'analysis.grouped',
            'neural.grouped', 'llm.grouped', 'visual.detect', 'semantic.detect',
            'ml.infer', 'neural.infer', 'policy.evaluate') THEN
            PERFORM mice_workspace_bump('jobs'); RETURN NULL;
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        IF NEW.kind IN ('analysis.analyze', 'ingestion.parse', 'analysis.grouped',
            'neural.grouped', 'llm.grouped', 'visual.detect', 'semantic.detect',
            'ml.infer', 'neural.infer', 'policy.evaluate') THEN
            PERFORM mice_workspace_bump('jobs');
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
CREATE FUNCTION mice_workspace_settings_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Other settings (mail transport, export state, operational housekeeping)
    -- are not list dependencies. The performance options also enter the token.
    IF TG_OP <> 'INSERT' THEN
        IF OLD.key IN ('workspace_performance') THEN PERFORM mice_workspace_bump('settings'); END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        IF NEW.key IN ('workspace_performance') THEN PERFORM mice_workspace_bump('settings'); END IF;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER mice_workspace_receipts AFTER INSERT OR UPDATE OR DELETE ON records_readreceipt
FOR EACH ROW EXECUTE FUNCTION mice_workspace_receipt_changed();
CREATE TRIGGER mice_workspace_jobs AFTER INSERT OR UPDATE OR DELETE ON mice_work_items
FOR EACH ROW EXECUTE FUNCTION mice_workspace_job_changed();
CREATE TRIGGER mice_workspace_settings AFTER INSERT OR UPDATE OR DELETE ON settings
FOR EACH ROW EXECUTE FUNCTION mice_workspace_settings_changed();
"""


class Migration(migrations.Migration):
    dependencies = [('records', '0023_workspace_cyrillic_indexes')]
    operations = [migrations.RunSQL(
        FORWARD + '\n'.join(
            f"CREATE TRIGGER mice_workspace_changed AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION mice_workspace_table_changed('{scope}');"
            for table, scope in TABLES.items()),
        '\n'.join(f'DROP TRIGGER mice_workspace_changed ON {table};' for table in TABLES) + """
DROP TRIGGER mice_workspace_receipts ON records_readreceipt;
DROP TRIGGER mice_workspace_jobs ON mice_work_items;
DROP TRIGGER mice_workspace_settings ON settings;
DROP FUNCTION mice_workspace_settings_changed();
DROP FUNCTION mice_workspace_receipt_changed();
DROP FUNCTION mice_workspace_job_changed();
DROP FUNCTION mice_workspace_table_changed();
DROP FUNCTION mice_workspace_bump(text);
DROP TABLE mice_workspace_revisions;
"""
    )]