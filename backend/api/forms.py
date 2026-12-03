from django import forms
from .models import (
    IncidentRegister, ReplicationMonitor, BackupRecovery, ServerHealth,
    MaintenanceRegister, CapacityPlanning, SLAConfig, UgandaHoliday
)

INFRASTRUCTURE_NODE_CHOICES = [
    ('', '— Select Infrastructure Node —'),
    ('OLKVM', 'OLKVM (Oracle DB & EBS)'),
    ('pvenode1', 'Proxmox — pvenode1 (tomcatvm & Internal Systems)'),
    ('pvenode2', 'Proxmox — pvenode2 (jumphostvm & monitoringvm)'),
    ('pvenode3', 'Proxmox — pvenode3 (databasevm / Pentana)'),
    ('Proxmox', 'Proxmox Cluster (General)'),
]

class IncidentRegisterForm(forms.ModelForm):
    ticket = forms.CharField(
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={
            'placeholder': 'Auto-generated (e.g., INC-261021-0904)',
            'autocomplete': 'off',
        }),
        label="Ticket",
        help_text="Leave blank to auto-generate standard notation."
    )
    change_comment = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Reason for change (Required if status or assignee changes)'}),
        required=False,
        label="Change Comment / Reason"
    )

    class Meta:
        model = IncidentRegister
        exclude = ['duration_hrs', 'created_by', 'planned']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'start': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'end': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'root_cause': forms.Textarea(attrs={'rows': 3}),
            'business_impact': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, can_add_db=True, can_add_infra=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_add_infra and can_add_db:
            if 'category' in self.fields:
                self.fields['category'].choices = [('Database', 'Database')]
                self.fields['category'].initial = 'Database'
        elif not can_add_db and can_add_infra:
            if 'category' in self.fields:
                self.fields['category'].choices = [('Infrastructure', 'Infrastructure')]
                self.fields['category'].initial = 'Infrastructure'

        if not self.instance.pk:
            from .models import generate_incident_ticket
            from django.utils import timezone
            cat = self.initial.get('category') or (self.data.get('category') if self.data else ('Infrastructure' if can_add_infra and not can_add_db else 'Database'))
            if not self.initial.get('ticket') and (not self.data or not self.data.get('ticket')):
                self.initial['ticket'] = generate_incident_ticket(category=cat)
            now = timezone.now()
            if not self.initial.get('date'):
                self.initial['date'] = now.date().strftime('%Y-%m-%d')
            if not self.initial.get('start'):
                self.initial['start'] = now.strftime('%Y-%m-%dT%H:%M')
            if not self.initial.get('status'):
                self.initial['status'] = 'Open'
            if not self.initial.get('severity'):
                self.initial['severity'] = 'Medium'

        if 'system' in self.fields:
            self.fields['system'].required = False
        if 'node_name' in self.fields:
            self.fields['node_name'].widget = forms.Select(choices=INFRASTRUCTURE_NODE_CHOICES)
            self.fields['node_name'].required = False
        if 'database' in self.fields:
            self.fields['database'].required = False
        iso_formats = ['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
        if 'start' in self.fields:
            self.fields['start'].input_formats = iso_formats
        if 'end' in self.fields:
            self.fields['end'].input_formats = iso_formats

    def clean_ticket(self):
        ticket = self.cleaned_data.get('ticket', '').strip()
        if not ticket:
            from .models import generate_incident_ticket
            cat = self.cleaned_data.get('category') or 'Database'
            start = self.cleaned_data.get('start')
            ticket = generate_incident_ticket(category=cat, dt=start)
        return ticket

    def clean(self):
        cleaned_data = super().clean()
        
        cat = cleaned_data.get('category') or 'Database'
        cleaned_data['category'] = cat
        node = cleaned_data.get('node_name')
        db = cleaned_data.get('database')
        
        if not cleaned_data.get('date'):
            start_val = cleaned_data.get('start')
            from django.utils import timezone
            cleaned_data['date'] = start_val.date() if start_val else timezone.now().date()
        
        if cat == 'Infrastructure':
            if not node:
                self.add_error('node_name', forms.ValidationError(
                    "Please select the target Infrastructure Node for an infrastructure-level incident."
                ))
            else:
                if node in ['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM Cluster'] or any(k in str(node).lower() for k in ['infra', 'ebs', 'olkvm']):
                    cleaned_data['node_name'] = 'OLKVM'
                    node = 'OLKVM'
                if not cleaned_data.get('system'):
                    cleaned_data['system'] = 'OLKVM' if node == 'OLKVM' else str(node)
            cleaned_data['database'] = 'Infrastructure'
        elif cat == 'Database':
            if not db or db == 'Infrastructure':
                self.add_error('database', forms.ValidationError(
                    "Please select the database platform (Oracle, MySQL, MS SQL Server, or PostgreSQL)."
                ))
            if not cleaned_data.get('system'):
                cleaned_data['system'] = db or 'Database'

        # Chronological validation with 24-hour cross-midnight intelligence
        start = cleaned_data.get('start')
        end = cleaned_data.get('end')
        if start and end:
            if end < start:
                if start.date() == end.date() and end.time() < start.time():
                    self.add_error('end', forms.ValidationError(
                        f"End time ({end.strftime('%H:%M')}) is earlier than start time ({start.strftime('%H:%M')}) on the same date. "
                        f"If this event crossed midnight into the next morning, please set the End Date to the following day."
                    ))
                else:
                    self.add_error('end', forms.ValidationError(
                        f"End datetime ({end.strftime('%d/%m/%Y %H:%M')}) cannot be earlier than start datetime ({start.strftime('%d/%m/%Y %H:%M')})."
                    ))

        # Only enforce on editing existing records
        if self.instance and self.instance.pk:
            old_status = self.instance.status
            old_assigned = self.instance.assigned_to
            
            new_status = cleaned_data.get('status')
            new_assigned = cleaned_data.get('assigned_to')
            comment = cleaned_data.get('change_comment', '').strip()
            
            status_changed = old_status != new_status
            assigned_changed = old_assigned != new_assigned
            
            if (status_changed or assigned_changed) and not comment:
                self.add_error('change_comment', forms.ValidationError(
                    "A change-reason comment is required whenever you change the status or assignee."
                ))
                
        return cleaned_data

class ReplicationMonitorForm(forms.ModelForm):
    class Meta:
        model = ReplicationMonitor
        fields = [
            'date', 'master', 'replica',
            'io_thread', 'sql_thread', 'seconds_behind',
            'last_error', 'database', 'severity',
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'last_error': forms.Textarea(attrs={'rows': 3}),
        }

class BackupRecoveryForm(forms.ModelForm):
    class Meta:
        model = BackupRecovery
        exclude = ['created_by']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'start': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'end': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'comments': forms.Textarea(attrs={'rows': 3}),
            'failure_reason': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Reason for backup failure (if any)'}),
            'location': forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['backup_type'].required = False
        self.fields['backup_used'].required = False
        self.fields['location'].required = False
        self.fields['comments'].required = False
        self.fields['failure_reason'].required = False
        self.fields['tested_by'].required = False
        iso_formats = ['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
        if 'start' in self.fields:
            self.fields['start'].input_formats = iso_formats
        if 'end' in self.fields:
            self.fields['end'].input_formats = iso_formats

class ServerHealthForm(forms.ModelForm):
    class Meta:
        model = ServerHealth
        fields = [
            'date', 'node_name', 'hosted_systems', 'server', 'database', 'entered_by',
            'uptime_percent', 'uptime_days', 'cpu_percent', 'memory_percent',
            'memory_total_gb', 'memory_used_gb', 'disk_percent',
            'disk_1_type', 'disk_1_size_gb', 'disk_1_used_gb', 'disk_1_percent',
            'disk_2_type', 'disk_2_size_gb', 'disk_2_used_gb', 'disk_2_percent',
            'disk_3_type', 'disk_3_size_gb', 'disk_3_used_gb', 'disk_3_percent',
            'tablespace_percent', 'connections', 'max_connections', 'slow_queries', 'threads', 'status'
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        optional_fields = [
            'node_name', 'hosted_systems', 'uptime_percent', 'uptime_days',
            'memory_total_gb', 'memory_used_gb',
            'disk_1_type', 'disk_1_size_gb', 'disk_1_used_gb', 'disk_1_percent',
            'disk_2_type', 'disk_2_size_gb', 'disk_2_used_gb', 'disk_2_percent',
            'disk_3_type', 'disk_3_size_gb', 'disk_3_used_gb', 'disk_3_percent',
            'tablespace_percent', 'connections', 'max_connections', 'slow_queries', 'threads'
        ]
        for fname in optional_fields:
            if fname in self.fields:
                self.fields[fname].required = False

class MaintenanceRegisterForm(forms.ModelForm):
    change_id = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'placeholder': 'Auto-generated (e.g., CHG-261203-1227)'}),
        label="Change ID"
    )
    change_comment = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Reason for change (Required if status changes)'}),
        required=False,
        label="Change Comment / Reason"
    )

    class Meta:
        model = MaintenanceRegister
        exclude = ['created_by']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'start': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'end': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'activity': forms.Textarea(attrs={'rows': 3}),
            'rollback_plan': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, can_add_db=True, can_add_infra=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_add_infra and can_add_db:
            if 'category' in self.fields:
                self.fields['category'].choices = [('Database', 'Database')]
                self.fields['category'].initial = 'Database'
        elif not can_add_db and can_add_infra:
            if 'category' in self.fields:
                self.fields['category'].choices = [('Infrastructure', 'Infrastructure')]
                self.fields['category'].initial = 'Infrastructure'

        if not self.instance.pk:
            from .models import generate_change_id
            cat = self.initial.get('category') or (self.data.get('category') if self.data else ('Infrastructure' if can_add_infra and not can_add_db else 'Database'))
            if not self.initial.get('change_id') and (not self.data or not self.data.get('change_id')):
                self.initial['change_id'] = generate_change_id(category=cat)

        if 'duration_hrs' in self.fields:
            self.fields['duration_hrs'].required = False
        if 'rollback_plan' in self.fields:
            self.fields['rollback_plan'].required = False
        if 'status' in self.fields and not self.fields['status'].initial:
            self.fields['status'].initial = 'Scheduled'
        if 'system' in self.fields:
            self.fields['system'].required = False
        if 'node_name' in self.fields:
            self.fields['node_name'].widget = forms.Select(choices=INFRASTRUCTURE_NODE_CHOICES)
            self.fields['node_name'].required = False
        if 'database' in self.fields:
            self.fields['database'].required = False
        iso_formats = ['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
        if 'start' in self.fields:
            self.fields['start'].input_formats = iso_formats
        if 'end' in self.fields:
            self.fields['end'].input_formats = iso_formats

    def clean_change_id(self):
        change_id = self.cleaned_data.get('change_id', '').strip()
        if not change_id:
            from .models import generate_change_id
            cat = self.cleaned_data.get('category') or 'Database'
            start = self.cleaned_data.get('start')
            change_id = generate_change_id(category=cat, dt=start)
        return change_id

    def clean(self):
        cleaned_data = super().clean()
        cat = cleaned_data.get('category') or 'Database'
        cleaned_data['category'] = cat
        node = cleaned_data.get('node_name')
        db = cleaned_data.get('database')

        if not cleaned_data.get('date'):
            start_val = cleaned_data.get('start')
            from django.utils import timezone
            cleaned_data['date'] = start_val.date() if start_val else timezone.now().date()

        if cat == 'Infrastructure':
            if not node:
                self.add_error('node_name', forms.ValidationError(
                    "Please select the target Infrastructure Node for an infrastructure maintenance activity."
                ))
            else:
                if node in ['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM Cluster'] or any(k in str(node).lower() for k in ['infra', 'ebs', 'olkvm']):
                    cleaned_data['node_name'] = 'OLKVM'
                    node = 'OLKVM'
                if not cleaned_data.get('system'):
                    cleaned_data['system'] = 'OLKVM' if node == 'OLKVM' else str(node)
            cleaned_data['database'] = 'Infrastructure'
        elif cat == 'Database':
            if not db or db == 'Infrastructure':
                self.add_error('database', forms.ValidationError(
                    "Please select the database platform (Oracle, MySQL, MS SQL Server, or PostgreSQL)."
                ))
            if not cleaned_data.get('system'):
                cleaned_data['system'] = db or 'Database'

        start = cleaned_data.get('start')
        end = cleaned_data.get('end')
        if start and end:
            if end < start:
                if start.date() == end.date() and end.time() < start.time():
                    self.add_error('end', forms.ValidationError(
                        f"End time ({end.strftime('%H:%M')}) is earlier than start time ({start.strftime('%H:%M')}) on the same date. "
                        f"If this maintenance crossed midnight into the next morning, please set the End Date to the following day."
                    ))
                else:
                    self.add_error('end', forms.ValidationError(
                        f"End datetime ({end.strftime('%d/%m/%Y %H:%M')}) cannot be earlier than start datetime ({start.strftime('%d/%m/%Y %H:%M')})."
                    ))

        if self.instance and self.instance.pk:
            old_status = self.instance.status
            new_status = cleaned_data.get('status')
            comment = cleaned_data.get('change_comment', '').strip()
            if old_status != new_status and not comment:
                self.add_error('change_comment', forms.ValidationError(
                    "A change-reason comment is required whenever you change the maintenance status."
                ))
        return cleaned_data

class CapacityPlanningForm(forms.ModelForm):
    month = forms.CharField(widget=forms.TextInput(attrs={'type': 'month'}))
    change_comment = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Reason for capacity update / note'}),
        required=False,
        label="Change Comment / Reason"
    )

    class Meta:
        model = CapacityPlanning
        exclude = ['created_by']
        labels = {
            'database_size_gb': 'Database Size (GB)',
            'disk_used_percent': 'Disk Used %',
            'tablespace_used_percent': 'Tablespace Used %',
            'available_capacity_gb': 'Free Disk Space (GB)',
            'growth_gb': 'Growth (GB)',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['database'].choices = [
            ('MySQL', 'MySQL'),
            ('Oracle', 'Oracle (nmsinfra)'),
            ('MS SQL Server', 'MS SQL Server'),
            ('PostgreSQL', 'PostgreSQL (ccisprod_db)'),
        ]
        if self.instance and self.instance.pk and self.instance.month:
            self.fields['month'].initial = self.instance.month.strftime('%Y-%m')

    def clean_month(self):
        m_str = self.cleaned_data.get('month')
        if m_str:
            from datetime import datetime
            try:
                # Appends -01 to save as a valid DateField (YYYY-MM-DD)
                return datetime.strptime(f"{m_str}-01", "%Y-%m-%d").date()
            except ValueError:
                raise forms.ValidationError("Enter a valid month (YYYY-MM).")
        return m_str

class SLAConfigForm(forms.ModelForm):
    month = forms.CharField(widget=forms.TextInput(attrs={'type': 'month'}))
    database = forms.ChoiceField(choices=[
        ('MySQL', 'MySQL'),
        ('Oracle', 'Oracle'),
        ('MS SQL Server', 'MS SQL Server'),
        ('PostgreSQL', 'PostgreSQL'),
    ])
    target_hours = forms.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        help_text="Leave blank to auto-calculate (Oracle: 18 hrs/day, 7 days/wk; Others: 9 hrs/day, 5 days/wk, excluding weekends and public holidays)."
    )

    class Meta:
        model = SLAConfig
        exclude = ['created_by']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.month:
            self.fields['month'].initial = self.instance.month.strftime('%Y-%m')

    def clean_month(self):
        m_str = self.cleaned_data.get('month')
        if m_str:
            from datetime import datetime
            try:
                return datetime.strptime(f"{m_str}-01", "%Y-%m-%d").date()
            except ValueError:
                raise forms.ValidationError("Enter a valid month (YYYY-MM).")
        return m_str

    def clean(self):
        cleaned_data = super().clean()
        month_val = cleaned_data.get('month')
        target_hours = cleaned_data.get('target_hours')
        
        if month_val and target_hours is None:
            import calendar
            from datetime import date
            from .models import UgandaHoliday
            
            year = month_val.year
            month = month_val.month
            db = cleaned_data.get('database')
            
            # Fetch all holiday dates for this month as a set
            holidays = set(UgandaHoliday.objects.filter(
                holiday_date__year=year,
                holiday_date__month=month
            ).values_list('holiday_date', flat=True))
            
            _, num_days = calendar.monthrange(year, month)
            calculated_val = 0
            
            for day in range(1, num_days + 1):
                d = date(year, month, day)
                is_holiday = d in holidays
                is_weekend = d.weekday() >= 5  # 5 is Saturday, 6 is Sunday
                
                if not is_holiday:
                    if db == 'Oracle':
                        # Oracle: 18 hours/day, 7 days/week
                        calculated_val += 18
                    else:
                        # Non-Oracle: 9 hours/day, 5 days/week (Monday to Friday)
                        if not is_weekend:
                            calculated_val += 9
            
            cleaned_data['target_hours'] = calculated_val
            
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.database = self.cleaned_data.get('database')
        instance.target_hours = self.cleaned_data.get('target_hours')
        if commit:
            instance.save()
        return instance

class UgandaHolidayForm(forms.ModelForm):
    class Meta:
        model = UgandaHoliday
        fields = ['holiday_date', 'name']
        widgets = {
            'holiday_date': forms.DateInput(attrs={'type': 'date'}),
        }