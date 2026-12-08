from django.db import migrations


# Map generic / legacy codenames -> replacement domain codenames so existing
# user and group assignments are preserved before deleting redundant permissions.
GENERIC_TO_DOMAIN_MAP = {
    # IncidentRegister -> Database + Infrastructure Incidents
    'view_incidentregister': ['view_databaseincident', 'view_infrastructureincident'],
    'add_incidentregister': ['add_databaseincident', 'add_infrastructureincident'],
    'change_incidentregister': ['change_databaseincident', 'change_infrastructureincident'],
    'delete_incidentregister': ['delete_databaseincident', 'delete_infrastructureincident'],
    # MaintenanceRegister -> Database + Infrastructure Maintenance
    'view_maintenanceregister': ['view_databasemaintenance', 'view_infrastructuremaintenance'],
    'add_maintenanceregister': ['add_databasemaintenance', 'add_infrastructuremaintenance'],
    'change_maintenanceregister': ['change_databasemaintenance', 'change_infrastructuremaintenance'],
    'delete_maintenanceregister': ['delete_databasemaintenance', 'delete_infrastructuremaintenance'],
    # ServerHealth -> Database + Infrastructure Server Health
    'view_serverhealth': ['view_databaseserverhealth', 'view_infrastructureserverhealth'],
    'add_serverhealth': ['add_databaseserverhealth', 'add_infrastructureserverhealth'],
    'change_serverhealth': ['change_databaseserverhealth', 'change_infrastructureserverhealth'],
    'delete_serverhealth': ['delete_databaseserverhealth', 'delete_infrastructureserverhealth'],
    # CapacityPlanning -> Database + Infrastructure Capacity
    'view_capacityplanning': ['view_databasecapacity', 'view_infrastructurecapacity'],
    'add_capacityplanning': ['add_databasecapacity', 'add_infrastructurecapacity'],
    'change_capacityplanning': ['change_databasecapacity', 'change_infrastructurecapacity'],
    'delete_capacityplanning': ['delete_databasecapacity', 'delete_infrastructurecapacity'],
    # IncidentStaging -> Database + Infrastructure Staging
    'view_incidentstaging': ['view_databasestaging', 'view_infrastructurestaging'],
    'change_incidentstaging': ['change_databasestaging', 'change_infrastructurestaging'],
    'delete_incidentstaging': ['delete_databasestaging', 'delete_infrastructurestaging'],
    # Legacy TargetHours -> SLAConfig
    'view_targethours': ['view_slaconfig'],
    'add_targethours': ['add_slaconfig'],
    'change_targethours': ['change_slaconfig'],
    'delete_targethours': ['delete_slaconfig'],
}

REDUNDANT_PERMISSIONS_BY_MODEL = {
    'incidentregister': [
        'add_incidentregister', 'change_incidentregister', 'delete_incidentregister', 'view_incidentregister',
    ],
    'maintenanceregister': [
        'add_maintenanceregister', 'change_maintenanceregister', 'delete_maintenanceregister', 'view_maintenanceregister',
    ],
    'serverhealth': [
        'add_serverhealth', 'change_serverhealth', 'delete_serverhealth', 'view_serverhealth',
    ],
    'capacityplanning': [
        'add_capacityplanning', 'change_capacityplanning', 'delete_capacityplanning', 'view_capacityplanning',
    ],
    'incidentstaging': [
        'add_incidentstaging', 'change_incidentstaging', 'delete_incidentstaging', 'view_incidentstaging',
    ],
    'incidentchangelog': [
        'add_incidentchangelog', 'change_incidentchangelog', 'delete_incidentchangelog', 'view_incidentchangelog',
    ],
    'maintenancechangelog': [
        'add_maintenancechangelog', 'change_maintenancechangelog', 'delete_maintenancechangelog', 'view_maintenancechangelog',
    ],
    'capacitychangelog': [
        'add_capacitychangelog', 'change_capacitychangelog', 'delete_capacitychangelog', 'view_capacitychangelog',
    ],
    'slaconfig': [
        'add_targethours', 'change_targethours', 'delete_targethours', 'view_targethours',
    ],
    'targethours': [
        'add_targethours', 'change_targethours', 'delete_targethours', 'view_targethours',
    ],
}


def cleanup_redundant_permissions(apps, schema_editor):
    Permission = apps.get_model('auth', 'Permission')
    Group = apps.get_model('auth', 'Group')
    ContentType = apps.get_model('contenttypes', 'ContentType')

    # Cache replacement permissions by codename
    all_target_codenames = {c for targets in GENERIC_TO_DOMAIN_MAP.values() for c in targets}
    target_perms_by_code = {
        p.codename: p
        for p in Permission.objects.filter(
            codename__in=all_target_codenames,
            content_type__app_label='api',
        )
    }

    # 1. Migrate Group grants from generic/legacy permissions to domain equivalents
    for old_code, new_codes in GENERIC_TO_DOMAIN_MAP.items():
        old_perms = Permission.objects.filter(codename=old_code, content_type__app_label='api')
        replacements = [target_perms_by_code[c] for c in new_codes if c in target_perms_by_code]
        if not replacements:
            continue
        for old_perm in old_perms:
            for group in Group.objects.filter(permissions=old_perm):
                group.permissions.add(*replacements)
            for user in old_perm.user_set.all():
                user.user_permissions.add(*replacements)

    # 2. Delete redundant & orphan permissions
    for model_name, codenames in REDUNDANT_PERMISSIONS_BY_MODEL.items():
        Permission.objects.filter(
            codename__in=codenames,
            content_type__app_label='api',
            content_type__model=model_name,
        ).delete()

    # 3. Remove orphaned legacy 'targethours' ContentType if unreferenced
    try:
        orphan_ct = ContentType.objects.filter(app_label='api', model='targethours').first()
        if orphan_ct is not None:
            orphan_ct.delete()
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0028_add_granular_domain_permissions'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='capacitychangelog',
            options={'default_permissions': (), 'ordering': ['-changed_at']},
        ),
        migrations.AlterModelOptions(
            name='capacityplanning',
            options={
                'default_permissions': (),
                'permissions': [
                    ('view_databasecapacity', 'Can view Database Capacity'),
                    ('view_infrastructurecapacity', 'Can view Infrastructure Capacity'),
                    ('add_databasecapacity', 'Can add Database Capacity'),
                    ('add_infrastructurecapacity', 'Can add Infrastructure Capacity'),
                    ('change_databasecapacity', 'Can change Database Capacity'),
                    ('change_infrastructurecapacity', 'Can change Infrastructure Capacity'),
                    ('delete_databasecapacity', 'Can delete Database Capacity'),
                    ('delete_infrastructurecapacity', 'Can delete Infrastructure Capacity'),
                ],
                'verbose_name': 'Capacity Planning',
                'verbose_name_plural': 'Capacity Planning',
            },
        ),
        migrations.AlterModelOptions(
            name='incidentchangelog',
            options={'default_permissions': (), 'ordering': ['-changed_at']},
        ),
        migrations.AlterModelOptions(
            name='incidentregister',
            options={
                'default_permissions': (),
                'permissions': [
                    ('view_databaseincident', 'Can view Database Incidents'),
                    ('view_infrastructureincident', 'Can view Infrastructure Incidents'),
                    ('add_databaseincident', 'Can add Database Incidents'),
                    ('add_infrastructureincident', 'Can add Infrastructure Incidents'),
                    ('change_databaseincident', 'Can change Database Incidents'),
                    ('change_infrastructureincident', 'Can change Infrastructure Incidents'),
                    ('delete_databaseincident', 'Can delete Database Incidents'),
                    ('delete_infrastructureincident', 'Can delete Infrastructure Incidents'),
                ],
                'verbose_name': 'Incident Register',
                'verbose_name_plural': 'Incident Registers',
            },
        ),
        migrations.AlterModelOptions(
            name='incidentstaging',
            options={
                'default_permissions': (),
                'permissions': [
                    ('view_databasestaging', 'Can view Database Incident Staging'),
                    ('view_infrastructurestaging', 'Can view Infrastructure Incident Staging'),
                    ('change_databasestaging', 'Can change/promote Database Incident Staging'),
                    ('change_infrastructurestaging', 'Can change/promote Infrastructure Incident Staging'),
                    ('delete_databasestaging', 'Can delete Database Incident Staging'),
                    ('delete_infrastructurestaging', 'Can delete Infrastructure Incident Staging'),
                ],
                'verbose_name': 'Incident Staging',
                'verbose_name_plural': 'Incident Staging Records',
            },
        ),
        migrations.AlterModelOptions(
            name='maintenancechangelog',
            options={'default_permissions': (), 'ordering': ['-changed_at']},
        ),
        migrations.AlterModelOptions(
            name='maintenanceregister',
            options={
                'default_permissions': (),
                'permissions': [
                    ('view_databasemaintenance', 'Can view Database Maintenance'),
                    ('view_infrastructuremaintenance', 'Can view Infrastructure Maintenance'),
                    ('add_databasemaintenance', 'Can add Database Maintenance'),
                    ('add_infrastructuremaintenance', 'Can add Infrastructure Maintenance'),
                    ('change_databasemaintenance', 'Can change Database Maintenance'),
                    ('change_infrastructuremaintenance', 'Can change Infrastructure Maintenance'),
                    ('delete_databasemaintenance', 'Can delete Database Maintenance'),
                    ('delete_infrastructuremaintenance', 'Can delete Infrastructure Maintenance'),
                ],
                'verbose_name': 'Maintenance Register',
                'verbose_name_plural': 'Maintenance Registers',
            },
        ),
        migrations.AlterModelOptions(
            name='serverhealth',
            options={
                'default_permissions': (),
                'permissions': [
                    ('view_databasedashboard', 'Can view Database Operations Dashboard'),
                    ('view_infrastructuredashboard', 'Can view Node Infrastructure Dashboard'),
                    ('view_databaseserverhealth', 'Can view Database Server Health'),
                    ('view_infrastructureserverhealth', 'Can view Infrastructure Server Health'),
                    ('add_databaseserverhealth', 'Can add Database Server Health'),
                    ('add_infrastructureserverhealth', 'Can add Infrastructure Server Health'),
                    ('change_databaseserverhealth', 'Can change Database Server Health'),
                    ('change_infrastructureserverhealth', 'Can change Infrastructure Server Health'),
                    ('delete_databaseserverhealth', 'Can delete Database Server Health'),
                    ('delete_infrastructureserverhealth', 'Can delete Infrastructure Server Health'),
                ],
                'verbose_name': 'Server Health',
                'verbose_name_plural': 'Server Health',
            },
        ),
        migrations.RunPython(cleanup_redundant_permissions, migrations.RunPython.noop),
    ]
