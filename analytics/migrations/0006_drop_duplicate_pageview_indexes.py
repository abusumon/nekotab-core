from django.db import migrations, models


class Migration(migrations.Migration):
    """PageView had three indexes on timestamp and two on session_key. The
    two-column ones cover the same lookups, so the single-column copies only
    cost disk and a write on every page view."""

    dependencies = [
        ('analytics', '0005_promoad'),
    ]

    operations = [
        migrations.RemoveIndex(model_name='pageview', name='analytics_pv_ts_idx'),
        migrations.AlterField(
            model_name='pageview', name='session_key',
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AlterField(
            model_name='pageview', name='timestamp',
            field=models.DateTimeField(auto_now_add=True),
        ),
    ]
