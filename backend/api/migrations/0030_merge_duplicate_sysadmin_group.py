from django.db import migrations


CANONICAL_NAME = 'System Administration'
TYPO_NAMES = ['System Adminstration']
EXCLUDED_DASHBOARD_CODENAMES = ['view_databasedashboard', 'view_infrastructuredashboard']


def merge_sysadmin_groups(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')

    canonical = Group.objects.filter(name=CANONICAL_NAME).first()
    typo_groups = list(Group.objects.filter(name__in=TYPO_NAMES))

    if not typo_groups:
        return

    if canonical is None:
        # Rename the first typo group to the canonical name
        canonical = typo_groups.pop(0)
        canonical.name = CANONICAL_NAME
        canonical.save(update_fields=['name'])

    for dup in typo_groups:
        for user in dup.user_set.all():
            canonical.user_set.add(user)
        # Preserve any non-dashboard permissions assigned to the old group
        extra_perms = dup.permissions.exclude(
            codename__in=EXCLUDED_DASHBOARD_CODENAMES,
            content_type__app_label='api',
        )
        if extra_perms.exists():
            canonical.permissions.add(*extra_perms)
        dup.delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0029_cleanup_redundant_permissions'),
    ]

    operations = [
        migrations.RunPython(merge_sysadmin_groups, migrations.RunPython.noop),
    ]
