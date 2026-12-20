from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("records", "0032_ueba_repair")]
    operations = [
        migrations.RunSQL("""
            CREATE INDEX mice_address_email_lower ON addresses (lower(email));
            CREATE INDEX mice_address_owner ON addresses (identity_id);
            CREATE TRIGGER mice_analytics_decision_insert AFTER INSERT ON audit
              FOR EACH ROW WHEN (NEW.action = 'incident_decision')
              EXECUTE FUNCTION mice_workspace_table_changed('decisions');
            CREATE TRIGGER mice_analytics_decision_update AFTER UPDATE ON audit
              FOR EACH ROW WHEN (OLD.action = 'incident_decision' OR NEW.action = 'incident_decision')
              EXECUTE FUNCTION mice_workspace_table_changed('decisions');
            CREATE TRIGGER mice_analytics_decision_delete AFTER DELETE ON audit
              FOR EACH ROW WHEN (OLD.action = 'incident_decision')
              EXECUTE FUNCTION mice_workspace_table_changed('decisions');
            CREATE TRIGGER mice_analytics_imports AFTER INSERT OR UPDATE OR DELETE ON imports
              FOR EACH STATEMENT EXECUTE FUNCTION mice_workspace_table_changed('imports');
        """, """
            DROP TRIGGER mice_analytics_imports ON imports;
            DROP TRIGGER mice_analytics_decision_delete ON audit;
            DROP TRIGGER mice_analytics_decision_update ON audit;
            DROP TRIGGER mice_analytics_decision_insert ON audit;
            DROP INDEX mice_address_owner;
            DROP INDEX mice_address_email_lower;
        """),
    ]
