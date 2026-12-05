from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import migrations, models


def preserve_risks(apps, schema_editor):
    Category = apps.get_model('records', 'Category')
    Rule = apps.get_model('records', 'CategoryRule')
    Rule.objects.all().update(inherit_risk=False)
    for category in Category.objects.all():
        maximum = Rule.objects.filter(category=category, deleted_at__isnull=True).aggregate(value=models.Max('risk'))['value']
        if maximum is not None:
            Category.objects.filter(pk=category.pk).update(base_risk=maximum)


class Migration(migrations.Migration):
    dependencies = [('records', '0010_readreceipt')]
    operations = [
        migrations.AddField('category', 'base_risk', models.IntegerField(default=70, validators=[MinValueValidator(0), MaxValueValidator(100)])),
        migrations.AddField('category', 'override_builtin_risk', models.BooleanField(default=False)),
        migrations.AddField('categoryrule', 'inherit_risk', models.BooleanField(default=True)),
        migrations.AlterField('categoryrule', 'risk', models.IntegerField(default=70, validators=[MinValueValidator(0), MaxValueValidator(100)])),
        migrations.RunPython(preserve_risks, migrations.RunPython.noop),
        migrations.AddConstraint('category', models.CheckConstraint(condition=models.Q(base_risk__gte=0, base_risk__lte=100), name='category_base_risk_range')),
        migrations.AddConstraint('categoryrule', models.CheckConstraint(condition=models.Q(risk__gte=0, risk__lte=100), name='category_rule_risk_range')),
    ]