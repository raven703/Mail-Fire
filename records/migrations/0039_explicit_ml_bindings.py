"""Freeze the old automatic model set before removing automatic selection."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


def bind_models(apps, schema_editor):
    from app.ml_bindings import legacy_binding
    alias = schema_editor.connection.alias
    Model = apps.get_model("records", "MLModel")
    Rule = apps.get_model("records", "CategoryRule")
    Category = apps.get_model("records", "Category")
    models = [model for model in Model.objects.using(alias).filter(active=True)
              .exclude(artifact_sha256="").values("artifact_sha256", "category_id", "engine", "metrics")
              if not model["metrics"].get("smoke_only")]

    def candidates(category):
        return [model["artifact_sha256"] for model in models
                if (model["engine"] != "tfidf" and model["category_id"] == category)
                or (model["engine"] == "tfidf" and model["category_id"] is None
                    and (not model["metrics"].get("labels") or category in model["metrics"]["labels"]))]

    rules = Rule.objects.using(alias).filter(kind="ml", deleted_at__isnull=True)
    for rule in rules.iterator():
        if not rule.config.get("model_sha256"):
            binding = legacy_binding(candidates(rule.category_id))
            if binding:
                rules.filter(pk=rule.pk).update(config={**rule.config, **binding})

    for category in Category.objects.using(alias).filter(mode="builtin", unified_rules=False):
        for sha in sorted(set(candidates(category.pk))):
            rules.get_or_create(pk=str(uuid5(NAMESPACE_URL, f"mice:legacy-ml:{category.pk}:{sha}")),
                defaults={"category_id": category.pk, "kind": "ml", "title": "ML: существующая проверка",
                          "risk": 50, "inherit_risk": False, "config": {
                              "model_sha256": sha, "model_thresholds": True, "legacy_standalone": True,
                          }})


PROTECT_BINDINGS = """
CREATE FUNCTION mice_protect_ml_binding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM category_rules
        WHERE kind = 'ml' AND deleted_at IS NULL
          AND (config->>'model_sha256' = OLD.artifact_sha256
               OR config->'legacy_model_sha256s' ? OLD.artifact_sha256)
    ) THEN
        RAISE integrity_constraint_violation USING
            CONSTRAINT = 'ml_model_rule_binding', MESSAGE = 'ML model is assigned to a rule';
    END IF;
    RETURN OLD;
END $$;
CREATE TRIGGER mice_protect_ml_binding BEFORE DELETE ON ml_models
FOR EACH ROW EXECUTE FUNCTION mice_protect_ml_binding();

CREATE FUNCTION mice_lock_rule_models() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    sha text;
    previous jsonb := '{}'::jsonb;
BEGIN
    IF NEW.kind <> 'ml' OR NEW.deleted_at IS NOT NULL THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.kind = 'ml' AND OLD.deleted_at IS NULL THEN
        previous := OLD.config;
    END IF;
    FOR sha IN
        SELECT value FROM jsonb_array_elements_text(
            CASE WHEN NEW.config ? 'model_sha256' THEN jsonb_build_array(NEW.config->>'model_sha256')
                 ELSE coalesce(NEW.config->'legacy_model_sha256s', '[]'::jsonb) END
        )
        WHERE value <> '' AND value IS DISTINCT FROM previous->>'model_sha256'
          AND NOT coalesce(previous->'legacy_model_sha256s' ? value, false)
        ORDER BY value
    LOOP
        PERFORM 1 FROM ml_models WHERE artifact_sha256 = sha ORDER BY id FOR KEY SHARE;
        IF NOT FOUND THEN
            RAISE foreign_key_violation USING
                CONSTRAINT = 'ml_rule_model_binding', MESSAGE = 'Assigned ML model was not found';
        END IF;
    END LOOP;
    RETURN NEW;
END $$;
CREATE TRIGGER mice_lock_rule_models BEFORE INSERT OR UPDATE OF kind, config, deleted_at ON category_rules
FOR EACH ROW EXECUTE FUNCTION mice_lock_rule_models();

"""

DROP_PROTECTION = """
DROP TRIGGER mice_lock_rule_models ON category_rules;
DROP FUNCTION mice_lock_rule_models();
DROP TRIGGER mice_protect_ml_binding ON ml_models;
DROP FUNCTION mice_protect_ml_binding();
"""


class Migration(migrations.Migration):
    dependencies = [("records", "0038_category_mail_directions")]
    operations = [
        migrations.RunPython(bind_models, migrations.RunPython.noop),
        migrations.RunSQL(PROTECT_BINDINGS, DROP_PROTECTION),
    ]
