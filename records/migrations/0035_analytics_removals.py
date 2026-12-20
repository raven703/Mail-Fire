"""Invalidate stale previews on actual removals, including retention batches."""
from django.db import migrations

TABLES = ("messages", "incidents", "attachments", "contents", "mail_events", "policies",
          "categories", "mice_users", "mice_analysis_revisions", "mice_policy_evaluations",
          "audit", "imports", "mice_work_items")


class Migration(migrations.Migration):
    dependencies = [("records", "0034_ueba_job_progress")]
    operations = [migrations.RunSQL("""
        CREATE FUNCTION mice_analytics_removed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM removed) THEN
                PERFORM mice_workspace_bump('analytics_removed');
            END IF;
            RETURN NULL;
        END;
        $$;
    """ + "".join(f"""
        CREATE TRIGGER analytics_removed AFTER DELETE ON {table}
            REFERENCING OLD TABLE AS removed FOR EACH STATEMENT
            EXECUTE FUNCTION mice_analytics_removed();
        CREATE TRIGGER analytics_truncated AFTER TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION mice_workspace_table_changed('analytics_removed');
    """ for table in TABLES), "".join(f"""
        DROP TRIGGER analytics_removed ON {table};
        DROP TRIGGER analytics_truncated ON {table};
    """ for table in TABLES) + "DROP FUNCTION mice_analytics_removed();")]
