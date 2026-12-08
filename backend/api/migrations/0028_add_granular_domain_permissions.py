from django.db import migrations


MODEL_PERMISSIONS = {
    'incidentregister': [
        ('change_databaseincident', 'Can change Database Incidents'),
        ('change_infrastructureincident', 'Can change Infrastructure Incidents'),
        ('delete_databaseincident', 'Can delete Database Incidents'),
        ('delete_infrastructureincident', 'Can delete Infrastructure Incidents'),
    ],
    'maintenanceregister': [
        ('change_databasemaintenance', 'Can change Database Maintenance'),
        ('change_infrastructuremaintenance', 'Can change Infrastructure Maintenance'),
        ('delete_databasemaintenance', 'Can delete Database Maintenance'),
        ('delete_infrastructuremaintenance', 'Can delete Infrastructure Maintenance'),
    ],
    'serverhealth': [
        ('view_databaseserverhealth', 'Can view Database Server Health'),
        ('view_infrastructureserverhealth', 'Can view Infrastructure Server Health'),
        ('add_databaseserverhealth', 'Can add Database Server Health'),
        ('add_infrastructureserverhealth', 'Can add Infrastructure Server Health'),
        ('change_databaseserverhealth', 'Can change Database Server Health'),
        ('change_infrastructureserverhealth', 'Can change Infrastructure Server Health'),
        ('delete_databaseserverhealth', 'Can delete Database Server Health'),
        ('delete_infrastructureserverhealth', 'Can delete Infrastructure Server Health'),
    ],
    'capacityplanning': [
        ('add_databasecapacity', 'Can add Database Capacity'),
        ('add_infrastructurecapacity', 'Can add Infrastructure Capacity'),
        ('change_databasecapacity', 'Can change Database Capacity'),
        ('change_infrastructurecapacity', 'Can change Infrastructure Capacity'),
        ('delete_databasecapacity', 'Can delete Database Capacity'),
        ('delete_infrastructurecapacity', 'Can delete Infrastructure Capacity'),
    ],
    'incidentstaging': [
        ('change_incidentstaging', 'Can change Incident Staging'),
        ('delete_incidentstaging', 'Can delete Incident Staging'),
        ('view_databasestaging', 'Can view Database Incident Staging'),
        ('view_infrastructurestaging', 'Can view Infrastructure Incident Staging'),
        ('change_databasestaging', 'Can change/promote Database Incident Staging'),
        ('change_infrastructurestaging', 'Can change/promote Infrastructure Incident Staging'),
        ('delete_databasestaging', 'Can delete Database Incident Staging'),
        ('delete_infrastructurestaging', 'Can delete Infrastructure Incident Staging'),
    ],
    'ugandaholiday': [
        ('change_ugandaholiday', 'Can change Uganda Holiday'),
        ('delete_ugandaholiday', 'Can delete Uganda Holiday'),
    ],
}


def create_granular_permissions(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Permission = apps.get_model('auth', 'Permission')

    for model_name, perm_list in MODEL_PERMISSIONS.items():
        ct, _ = ContentType.objects.get_or_create(app_label='api', model=model_name)
        for codename, name in perm_list:
            Permission.objects.get_or_create(
                codename=codename,
                content_type=ct,
                defaults={'name': name},
            )


def reverse_granular_permissions(apps, schema_editor):
    Permission = apps.get_model('auth', 'Permission')
    all_codenames = [c for plist in MODEL_PERMISSIONS.values() for c, _ in plist]
    Permission.objects.filter(codename__in=all_codenames, content_type__app_label='api').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0027_serverhealth_db_perf_metrics'),
    ]

    operations = [
        migrations.RunPython(create_granular_permissions, reverse_granular_permissions),
    ]
