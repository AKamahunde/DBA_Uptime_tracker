_LAST_CONN_PRUNE = {}
import json
import os
import sys
import threading
import time
from django.shortcuts import render, redirect, get_object_or_404
from django.core.paginator import Paginator
from django.core.exceptions import PermissionDenied
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse, HttpResponse

_PROM_BG_LOCK = threading.Lock()
_PROM_LAST_BG_TRIGGER = 0.0


def _maybe_trigger_bg_prometheus_sync(latest_prom_ts, now_utc, cooldown_secs=300):
    """Triggers a non-blocking background Prometheus sync when live telemetry is >= 5 minutes old."""
    global _PROM_LAST_BG_TRIGGER
    if 'test' in sys.argv or os.environ.get('DISABLE_BG_PROM_SYNC') == '1':
        return False
    age_secs = (now_utc - latest_prom_ts).total_seconds() if latest_prom_ts else (cooldown_secs + 1)
    if age_secs < cooldown_secs:
        return False

    now_mono = time.monotonic()
    with _PROM_BG_LOCK:
        if (now_mono - _PROM_LAST_BG_TRIGGER) < cooldown_secs:
            return False
        try:
            from django.core.cache import cache
            if not cache.add('dbtrac_prom_bg_sync_lock', 1, timeout=cooldown_secs):
                return False
        except Exception:
            pass
        _PROM_LAST_BG_TRIGGER = now_mono

    def _bg_worker():
        try:
            from django.db import close_old_connections
            from etl.services.rest_client import sync_all_nodes_from_prometheus
            close_old_connections()
            sync_all_nodes_from_prometheus()
        except Exception:
            pass
        finally:
            try:
                from django.db import close_old_connections
                close_old_connections()
            except Exception:
                pass

    threading.Thread(target=_bg_worker, name="dbtrac-prom-bg-sync", daemon=True).start()
    return True
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib import messages
from django.utils import timezone
from datetime import timedelta, datetime
from decimal import Decimal
from .models import (
    IncidentRegister, ReplicationMonitor, BackupRecovery, ServerHealth,
    MaintenanceRegister, CapacityPlanning, SLAConfig, IncidentChangeLog, UgandaHoliday,
    IncidentStaging, MaintenanceChangeLog, CapacityChangeLog
)
from .forms import (
    IncidentRegisterForm, ReplicationMonitorForm, BackupRecoveryForm,
    ServerHealthForm, MaintenanceRegisterForm, CapacityPlanningForm,
    SLAConfigForm, UgandaHolidayForm
)
from users.models import User
from django.db.models import Sum, Count, Avg, Q, F, Case, When, Value, IntegerField
from .sla_utils import (
    calculate_operational_downtime,
    calculate_service_desk_resolution_hours,
    calculate_merged_operational_downtime,
)
from .context_processors import is_sysadmin_user

try:
    from etl.services.rest_client import consolidate_olkvm_incidents
except ImportError:
    consolidate_olkvm_incidents = None

def about(request):
    return render(request, 'about.html')


def auto_close_incidents():
    # Auto-closes incidents resolved for more than 24 hours (1 day)
    cutoff = timezone.now() - timedelta(days=1)
    resolved_incidents = IncidentRegister.objects.filter(
        status='Resolved',
        end__lte=cutoff
    )
    for incident in resolved_incidents:
        incident.status = 'Closed'
        incident.save()
        IncidentChangeLog.objects.create(
            incident=incident,
            changed_by=None,  # System
            action="Auto-closed by system after 24 hours of resolution",
            new_status="Closed"
        )

def auto_update_maintenance_statuses():
    # Auto-updates maintenance windows based on start and end times
    now = timezone.now()
    
    # 1. Scheduled -> In Progress: if start <= now < end
    active_maintenances = MaintenanceRegister.objects.filter(
        status='Scheduled',
        start__lte=now,
        end__gt=now
    )
    for maint in active_maintenances:
        maint.status = 'In Progress'
        maint.save()
        
    # 2. Scheduled/In Progress -> Completed: if end <= now
    passed_maintenances = MaintenanceRegister.objects.filter(
        end__lte=now,
        status__in=['Scheduled', 'In Progress']
    )
    for maint in passed_maintenances:
        maint.status = 'Completed'
        maint.save()

def autopopulate_fixed_holidays():
    from datetime import date
    current_year = date.today().year
    # Fast exit if current year is already seeded
    if UgandaHoliday.objects.filter(holiday_date__year=current_year).exists():
        return

    years_to_check = [current_year, current_year + 1]
    fixed_holidays = [
        ((1, 1), 'New Year'),
        ((1, 26), 'NRM Liberation'),
        ((2, 16), 'Luwum Day'),
        ((3, 8), 'Women Day'),
        ((5, 1), 'Labour Day'),
        ((6, 3), 'Martyr Day'),
        ((6, 9), 'Heroes Day'),
        ((10, 9), 'Independence Day'),
        ((12, 25), 'Christmas'),
        ((12, 26), 'Boxing Day')
    ]
    
    for y in years_to_check:
        for (month, day), name in fixed_holidays:
            try:
                h_date = date(y, month, day)
                UgandaHoliday.objects.get_or_create(
                    holiday_date=h_date,
                    defaults={'name': name}
                )
            except Exception:
                pass

def get_status(current, target_val, operator, warning_val=None):
    if current == 'No Data' or current is None or current == 'N/A':
        return 'N/A'
    try:
        if isinstance(current, str) and '%' in current:
            current = float(current.replace('%', ''))
        else:
            current = float(current)
        
        if operator == '>=':
            if current >= target_val:
                return 'Meets SLA'
            elif warning_val is not None and current >= warning_val:
                return 'Warning'
            else:
                return 'Below SLA'
        elif operator == '<=':
            if current > target_val:
                return 'Below SLA'
            elif warning_val is not None and current >= warning_val:
                return 'Warning'
            else:
                return 'Meets SLA'
    except:
        return 'N/A'
    return 'N/A'

def _resolve_reporting_period(params, prefix=''):
    import calendar
    from datetime import date as _date
    today_dt = timezone.now().date()
    if prefix:
        period_mode = (params.get(f'{prefix}period_mode') or '').strip().lower()
        month_str = (params.get(f'{prefix}month') or '').strip()
        start_str = (params.get(f'{prefix}start_date') or '').strip()
        end_str = (params.get(f'{prefix}end_date') or '').strip()
        if not (period_mode or month_str or start_str or end_str):
            # Fallback when called from direct export endpoints using unprefixed keys
            period_mode = (params.get('period_mode') or '').strip().lower()
            month_str = (params.get('month') or '').strip()
            start_str = (params.get('start_date') or '').strip()
            end_str = (params.get('end_date') or '').strip()
    else:
        period_mode = (params.get('period_mode') or '').strip().lower()
        month_str = (params.get('month') or '').strip()
        start_str = (params.get('start_date') or '').strip()
        end_str = (params.get('end_date') or '').strip()

    if not period_mode:
        if start_str or end_str:
            period_mode = 'custom'
        else:
            period_mode = 'month'

    if month_str:
        try:
            reporting_month = datetime.strptime(month_str[:7], '%Y-%m').date().replace(day=1)
        except ValueError:
            reporting_month = today_dt.replace(day=1)
    else:
        reporting_month = today_dt.replace(day=1)

    is_custom_period = (period_mode != 'month')

    if period_mode == 'last_7d':
        end_date = today_dt
        start_date = today_dt - timedelta(days=6)
        period_display = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')} (Last 7 Days)"
        reporting_month = end_date.replace(day=1)
    elif period_mode == 'last_30d':
        end_date = today_dt
        start_date = today_dt - timedelta(days=29)
        period_display = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')} (Last 30 Days)"
        reporting_month = end_date.replace(day=1)
    elif period_mode == 'this_quarter':
        q_idx = (today_dt.month - 1) // 3
        q_start_month = q_idx * 3 + 1
        start_date = _date(today_dt.year, q_start_month, 1)
        end_date = today_dt
        period_display = f"Q{q_idx + 1} {today_dt.year} ({start_date.strftime('%d %b')} – {end_date.strftime('%d %b %Y')})"
        reporting_month = end_date.replace(day=1)
    elif period_mode == 'ytd':
        start_date = _date(today_dt.year, 1, 1)
        end_date = today_dt
        period_display = f"YTD {today_dt.year} ({start_date.strftime('%d %b')} – {end_date.strftime('%d %b %Y')})"
        reporting_month = end_date.replace(day=1)
    elif period_mode == 'custom':
        try:
            start_date = datetime.strptime(start_str[:10], '%Y-%m-%d').date() if start_str else reporting_month
        except ValueError:
            start_date = reporting_month
        try:
            _, m_days = calendar.monthrange(reporting_month.year, reporting_month.month)
            default_end = reporting_month.replace(day=m_days)
            end_date = datetime.strptime(end_str[:10], '%Y-%m-%d').date() if end_str else default_end
        except ValueError:
            _, m_days = calendar.monthrange(start_date.year, start_date.month)
            end_date = start_date.replace(day=m_days)
        if start_date > end_date:
            start_date, end_date = end_date, start_date
        period_display = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
        reporting_month = end_date.replace(day=1)
    else:
        period_mode = 'month'
        is_custom_period = False
        start_date = reporting_month.replace(day=1)
        _, last_day = calendar.monthrange(reporting_month.year, reporting_month.month)
        end_date = reporting_month.replace(day=last_day)
        period_display = reporting_month.strftime('%B %Y')

    return {
        'period_mode': period_mode,
        'reporting_month': reporting_month,
        'start_date': start_date,
        'end_date': end_date,
        'is_custom_period': is_custom_period,
        'period_display': period_display,
    }


def _get_dashboard_data(reporting_month, start_date=None, end_date=None):
    import calendar
    from datetime import date as _date
    if start_date is None or end_date is None:
        start_date = reporting_month.replace(day=1)
        _, last_day = calendar.monthrange(reporting_month.year, reporting_month.month)
        end_date = reporting_month.replace(day=last_day)

    is_full_single_month = (
        start_date.year == end_date.year
        and start_date.month == end_date.month
        and start_date.day == 1
        and end_date.day == calendar.monthrange(start_date.year, start_date.month)[1]
    )

    db_types = ['Oracle', 'MySQL', 'MS SQL Server']
    if (end_date.year, end_date.month) >= (2026, 11) or SLAConfig.objects.filter(
        database__iexact='PostgreSQL', month__year=end_date.year, month__month=end_date.month
    ).exists():
        db_types.append('PostgreSQL')

    dashboard_data = []
    tz = timezone.get_current_timezone()
    period_start_dt = timezone.make_aware(datetime.combine(start_date, datetime.min.time()), tz)
    period_end_dt = timezone.make_aware(datetime.combine(end_date, datetime.max.time()), tz)
    all_holiday_dates = set(UgandaHoliday.objects.values_list('holiday_date', flat=True))

    for db_type in db_types:
        # Planned Downtime
        planned = MaintenanceRegister.objects.filter(
            database__iexact=db_type, success=True, date__range=(start_date, end_date)
        ).aggregate(Sum('duration_hrs'))['duration_hrs__sum'] or 0

        # Unplanned Downtime & MTTR & Incidents across the selected period
        incidents = IncidentRegister.objects.filter(
            database__iexact=db_type
        ).filter(
            Q(date__range=(start_date, end_date)) |
            Q(start__date__range=(start_date, end_date)) |
            (Q(start__lt=period_start_dt) & (Q(end__gte=period_start_dt) | Q(end__isnull=True)))
        ).distinct()
        total_incidents = incidents.count()

        # Only UNPLANNED incidents affect availability, MTTR and the incident volume KPI.
        # Events under 5 minutes (< 0.0833 hrs) are classified as transient alerts / intermittent network blips
        # and do not contribute to SLA downtime or MTTR calculations.
        unplanned_incidents = incidents.filter(planned=False)

        # IT Service Desk Policy §20.4.5.2 — resolution targets per severity (in hours)
        # Q-005: Service Desk resolution SLAs (SLA-005 to SLA-012) are measured strictly
        # on the 08:00-17:00 Mon-Fri business clock (excl. Uganda public holidays) for all platforms.
        SLA_RESOLUTION_TARGETS = {
            'Critical': 9,    # 1 working day
            'High': 9,        # 1 working day
            'Medium': 18,     # 2 working days
            'Low': 180,       # 4 weeks
        }

        unplanned = 0.0
        total_unplanned = 0
        sla_breach_count = 0
        now = timezone.now()
        for inc in unplanned_incidents:
            if not inc.end and inc.status not in ['Resolved', 'Closed'] and inc.start:
                eff_start = max(inc.start, period_start_dt)
                eff_end = min(now, period_end_dt)
                inc_dt = float(calculate_operational_downtime(
                    eff_start, eff_end, inc.database, holiday_dates_override=all_holiday_dates
                )) if eff_end > eff_start else 0.0
                if inc_dt >= (5.0 / 60.0):
                    unplanned += inc_dt
                    total_unplanned += 1
            else:
                if inc.start and inc.end and (inc.start < period_start_dt or inc.end > period_end_dt):
                    eff_start = max(inc.start, period_start_dt)
                    eff_end = min(inc.end, period_end_dt)
                    inc_dt = float(calculate_operational_downtime(
                        eff_start, eff_end, inc.database, holiday_dates_override=all_holiday_dates
                    )) if eff_end > eff_start else 0.0
                else:
                    inc_dt = float(inc.duration_hrs or 0.0)
                if inc_dt >= (5.0 / 60.0):
                    unplanned += inc_dt
                    total_unplanned += 1
                    target_hrs = SLA_RESOLUTION_TARGETS.get(inc.severity, 9)
                    if inc.start and inc.end:
                        res_dt = float(calculate_service_desk_resolution_hours(
                            inc.start, inc.end, holiday_dates_override=all_holiday_dates
                        ))
                    else:
                        res_dt = inc_dt
                    if res_dt > target_hrs:
                        sla_breach_count += 1

        mttr_hrs = (unplanned / total_unplanned) if total_unplanned > 0 else 0
        mttr_mins = round(mttr_hrs * 60, 2)

        # Target Hours (Availability)
        sla_config_record = SLAConfig.objects.filter(
            database__iexact=db_type, month__year=reporting_month.year, month__month=reporting_month.month
        ).first()

        if is_full_single_month:
            sla_exists = (sla_config_record is not None)
            th = sla_config_record.target_hours if sla_exists else 0

            # Auto-ensure default target hours and SLA target if not manually configured
            if not sla_exists or not th:
                yr = reporting_month.year
                mo = reporting_month.month
                holidays = set(UgandaHoliday.objects.filter(
                    holiday_date__year=yr, holiday_date__month=mo
                ).values_list('holiday_date', flat=True))
                _, num_days = calendar.monthrange(yr, mo)
                calc_th = 0
                for day in range(1, num_days + 1):
                    d = _date(yr, mo, day)
                    if d not in holidays:
                        if db_type == 'Oracle':
                            calc_th += 18
                        elif d.weekday() < 5:
                            calc_th += 9
                if calc_th > 0:
                    try:
                        target_pct_default = 99.95
                        first_of_month = reporting_month.replace(day=1)
                        sla_config_record, _ = SLAConfig.objects.get_or_create(
                            database=db_type,
                            month=first_of_month,
                            defaults={'target_hours': calc_th, 'sla_percent': target_pct_default}
                        )
                        sla_exists = True
                        th = sla_config_record.target_hours
                    except Exception:
                        th = calc_th
                        sla_exists = True
        else:
            # Dynamic period target operational hours across [start_date, end_date]
            holidays = set(UgandaHoliday.objects.filter(
                holiday_date__range=(start_date, end_date)
            ).values_list('holiday_date', flat=True))
            calc_th = 0
            cur_d = start_date
            while cur_d <= end_date:
                if cur_d not in holidays:
                    if db_type == 'Oracle':
                        calc_th += 18
                    elif cur_d.weekday() < 5:
                        calc_th += 9
                cur_d += timedelta(days=1)
            th = calc_th
            sla_exists = True

        if th and th > 0:
            avail = max(0.0, ((float(th) - float(unplanned)) / float(th)) * 100.0)
            avail_str = f"{round(avail, 2)}%"
        elif not is_full_single_month and end_date >= start_date:
            avail_str = "100.0%" if unplanned == 0 else "0.0%"
        else:
            avail_str = 'No Data'

        # Backups
        backups = BackupRecovery.objects.filter(
            database__iexact=db_type, record_type='Backup', date__range=(start_date, end_date)
        )
        total_backups = backups.count()
        success_backups = backups.filter(outcome='Success').count()
        failed_backups = backups.filter(outcome='Failed').count()
        backup_success_pct = f"{round((success_backups/total_backups)*100, 1)}%" if total_backups > 0 else 'No Data'

        # Restores
        restores = BackupRecovery.objects.filter(
            database__iexact=db_type, record_type='Recovery', date__range=(start_date, end_date)
        )
        total_restores = restores.count()
        success_restores = restores.filter(outcome='Success').count()
        restore_success_pct = f"{round((success_restores/total_restores)*100, 1)}%" if total_restores > 0 else 'No Data'

        # Replication Status
        latest_rep = ReplicationMonitor.objects.filter(
            database__iexact=db_type, date__range=(start_date, end_date)
        ).order_by('-date', '-created_at').first()
        if not latest_rep and not is_full_single_month:
            latest_rep = ReplicationMonitor.objects.filter(
                database__iexact=db_type, date__lte=end_date
            ).order_by('-date', '-created_at').first()
        rep_status = latest_rep.status if latest_rep else 'No Data'
        
        if db_type in ['MS SQL Server', 'PostgreSQL']:
            rep_status = 'N/A'

        # Health status calculation
        active_incidents = IncidentRegister.objects.filter(
            database__iexact=db_type,
            status__in=['Open', 'In Progress']
        ).count()
        
        failed_backups_count = BackupRecovery.objects.filter(
            database__iexact=db_type,
            record_type='Backup',
            outcome='Failed',
            date__range=(start_date, end_date)
        ).count()
        
        replication_issues = False
        if db_type in ['MySQL', 'Oracle']:
            latest_rep_check = ReplicationMonitor.objects.filter(
                database__iexact=db_type
            ).order_by('-date', '-created_at').first()
            if latest_rep_check and (latest_rep_check.status != 'Healthy' or latest_rep_check.severity == 'Critical'):
                replication_issues = True
                
        high_disk_usage = False
        capacity_record = CapacityPlanning.objects.filter(
            database__iexact=db_type,
            month__range=(start_date.replace(day=1), end_date.replace(day=1))
        ).order_by('-month', '-updated_at').first()
        
        if not capacity_record:
            capacity_record = CapacityPlanning.objects.filter(
                database__iexact=db_type
            ).order_by('-month', '-updated_at').first()
            
        if capacity_record and capacity_record.disk_used_percent and capacity_record.disk_used_percent > 85:
            high_disk_usage = True
            
        if active_incidents > 0:
            health_status = 'OUTAGE'
        elif failed_backups_count > 0 or replication_issues or high_disk_usage:
            health_status = 'WARNING'
        else:
            health_status = 'HEALTHY'

        # Last backup details
        last_backup = BackupRecovery.objects.filter(
            database__iexact=db_type,
            record_type='Backup'
        ).order_by('-date', '-created_at').first()
        
        last_backup_str = 'No Backups Logged'
        if last_backup:
            last_backup_str = f"{last_backup.outcome} - {last_backup.date.strftime('%d %b')}"

        target_pct = float(sla_config_record.sla_percent) if (sla_config_record and sla_config_record.sla_percent) else 99.95

        try:
            sh_base = ServerHealth.objects.filter(date__range=(start_date, end_date))
            latest_sh = (
                sh_base.filter(database__icontains=db_type, max_connections__gt=0)
                .order_by('-date', '-updated_at', '-id')
                .first()
            )
            if not latest_sh:
                latest_sh = sh_base.filter(database__icontains=db_type).order_by('-date', '-updated_at', '-id').first()
            if not latest_sh and db_type == 'MySQL':
                latest_sh = sh_base.filter(server__icontains='nickledb').order_by('-date', '-updated_at', '-id').first()
            if not latest_sh:
                sh_hist = ServerHealth.objects.filter(date__lte=end_date)
                latest_sh = (
                    sh_hist.filter(database__icontains=db_type, max_connections__gt=0)
                    .order_by('-date', '-updated_at', '-id')
                    .first()
                )
                if not latest_sh:
                    latest_sh = sh_hist.filter(database__icontains=db_type).order_by('-date', '-updated_at', '-id').first()
                if not latest_sh and db_type == 'MySQL':
                    latest_sh = sh_hist.filter(server__icontains='nickledb').order_by('-date', '-updated_at', '-id').first()
        except Exception:
            try:
                sh_hist = ServerHealth.objects.defer(
                    'max_connections', 'blocked_queries', 'long_running_queries', 'cache_hit_percent', 'aborted_connections'
                ).filter(date__lte=end_date)
                latest_sh = sh_hist.filter(database__icontains=db_type, date__range=(start_date, end_date)).order_by('-date', '-updated_at', '-id').first()
                if not latest_sh:
                    latest_sh = sh_hist.filter(database__icontains=db_type).order_by('-date', '-updated_at', '-id').first()
                if not latest_sh and db_type == 'MySQL':
                    latest_sh = sh_hist.filter(server__icontains='nickledb').order_by('-date', '-updated_at', '-id').first()
            except Exception:
                latest_sh = None

        sh_conn = int(getattr(latest_sh, 'connections', 0) or 0) if latest_sh else 0
        sh_max_conn = int(getattr(latest_sh, 'max_connections', 0) or 0) if latest_sh else 0
        sh_conn_util = latest_sh.connection_utilization_percent if latest_sh else 0.0
        sh_slow = int(getattr(latest_sh, 'slow_queries', 0) or 0) if latest_sh else 0
        sh_threads = int(getattr(latest_sh, 'threads', 0) or 0) if latest_sh else 0
        sh_blocked = int(getattr(latest_sh, 'blocked_queries', 0) or 0) if latest_sh else 0
        sh_long = int(getattr(latest_sh, 'long_running_queries', 0) or 0) if latest_sh else 0
        sh_cache = float(getattr(latest_sh, 'cache_hit_percent', 100.0) or 100.0) if latest_sh else 100.0
        sh_aborted = int(getattr(latest_sh, 'aborted_connections', 0) or 0) if latest_sh else 0
        sh_txlog = float(getattr(latest_sh, 'tablespace_percent', 0.0) or 0.0) if (latest_sh and db_type == 'MS SQL Server') else 0.0

        if sh_conn_util >= 90.0 or sh_blocked >= 5 or sh_long >= 5:
            perf_status = 'Critical'
        elif sh_conn_util >= 70.0 or sh_blocked >= 2 or sh_long >= 3:
            perf_status = 'Warning'
        else:
            perf_status = 'Healthy'

        dashboard_data.append({
            'database': db_type,
            'availability': avail_str,
            'target_sla_val': target_pct,
            'availability_status': get_status(avail_str, target_pct, '>=') if sla_exists else 'N/A',
            'planned_downtime': round(planned, 2) if sla_exists else 'No Data',
            'planned_downtime_status': get_status(planned, 48.0, '<=') if sla_exists else 'N/A',
            'unplanned_downtime': round(unplanned, 2) if sla_exists else 'No Data',
            'unplanned_downtime_status': get_status(unplanned, 2.0, '<=') if sla_exists else 'N/A',
            'total_incidents': total_incidents if sla_exists else 'No Data',
            'total_incidents_status': get_status(total_unplanned, 4, '<=') if sla_exists else 'N/A',
            'sla_breach_count': sla_breach_count if sla_exists else 0,
            'mttr_mins': mttr_mins if sla_exists else 'No Data',
            'mttr_mins_status': get_status(mttr_mins, 240, '<=') if sla_exists else 'N/A',
            'backup_success': backup_success_pct,
            'backup_success_status': get_status(backup_success_pct, 95.0, '>=') if (sla_exists and backup_success_pct != 'No Data') else 'N/A',
            'restore_success': restore_success_pct,
            'restore_success_status': get_status(restore_success_pct, 80.0, '>=') if (sla_exists and restore_success_pct != 'No Data') else 'N/A',
            'replication_status': rep_status,
            'replication_status_status': 'N/A' if (rep_status in ['No Data', 'N/A'] or not sla_exists) else ('Meets SLA' if rep_status == 'Healthy' else 'Below SLA'),
            'failed_backups': failed_backups if sla_exists else 'No Data',
            'health_status': health_status,
            'active_incidents': active_incidents,
            'last_backup_detail': last_backup_str,
            
            # Latest Server Health & Connection Pool Performance Metrics
            'connections': sh_conn,
            'max_connections': sh_max_conn,
            'conn_util_pct': sh_conn_util,
            'slow_queries': sh_slow,
            'threads_running': sh_threads,
            'blocked_queries': sh_blocked,
            'long_running_queries': sh_long,
            'cache_hit_percent': round(sh_cache, 2),
            'aborted_connections': sh_aborted,
            'tx_log_percent': round(sh_txlog, 2),
            'perf_status': perf_status,
            'conn_headroom': max(0, sh_max_conn - sh_conn),
            'conn_threshold_val': int(round(sh_max_conn * 0.70)),
            'conn_updated_at': latest_sh.updated_at if latest_sh else None,

            # Disk space and tablespace capacity planning values
            'database_size_gb': float(capacity_record.database_size_gb) if (capacity_record and capacity_record.database_size_gb is not None) else 'No Data',
            'available_capacity_gb': float(capacity_record.available_capacity_gb) if (capacity_record and capacity_record.available_capacity_gb is not None) else 'No Data',
            'disk_used_percent': float(capacity_record.disk_used_percent) if (capacity_record and capacity_record.disk_used_percent is not None) else 'No Data',
            'tablespace_used_percent': float(capacity_record.tablespace_used_percent) if (capacity_record and capacity_record.tablespace_used_percent is not None) else 'No Data',
            'growth_gb': float(capacity_record.growth_gb) if (capacity_record and capacity_record.growth_gb is not None) else 'No Data',
        })
    return dashboard_data, db_types

def _get_database_detail(selected_db, reporting_month, dashboard_data, start_date=None, end_date=None):
    import calendar
    if start_date is None or end_date is None:
        start_date = reporting_month.replace(day=1)
        _, last_day = calendar.monthrange(reporting_month.year, reporting_month.month)
        end_date = reporting_month.replace(day=last_day)
    _, m_last = calendar.monthrange(reporting_month.year, reporting_month.month)
    is_full_single_month = (
        start_date.year == end_date.year
        and start_date.month == end_date.month
        and start_date.day == 1
        and end_date.day == m_last
    )
    if selected_db in ['MKInsight', 'Pentana']:
        selected_db = 'MS SQL Server'
    elif selected_db in ['CCIS', 'ODKX', 'ODK-X', 'ccisprod_db']:
        selected_db = 'PostgreSQL'
    database_detail = None
    db_types = ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']
    if selected_db in db_types:
        row_data = next((item for item in dashboard_data if item['database'] == selected_db), None)
        if row_data:
            # Query if SLA Config exists for the selected database
            selected_sla_exists = (not is_full_single_month) or SLAConfig.objects.filter(
                database__iexact=selected_db, month__year=reporting_month.year, month__month=reporting_month.month
            ).exists()
            # Query additional details for SLA table
            # Last Full Backup
            last_full = BackupRecovery.objects.filter(
                database__iexact=selected_db, record_type='Backup', backup_type='Full', outcome='Success'
            ).order_by('-date').first()
            last_full_str = last_full.date.strftime('%d/%m/%Y') if last_full else 'No Data'
            
            # Last Incremental Backup
            last_inc = BackupRecovery.objects.filter(
                database__iexact=selected_db, record_type='Backup', backup_type='Incremental', outcome='Success'
            ).order_by('-date').first()
            last_inc_str = last_inc.date.strftime('%d/%m/%Y') if last_inc else 'No Data'
            
            # Last DR Test
            last_dr = BackupRecovery.objects.filter(
                database__iexact=selected_db, record_type='Recovery', outcome='Success'
            ).order_by('-date').first()
            last_dr_str = last_dr.date.strftime('%d/%m/%Y') if last_dr else 'No Data'
            
            # Failed Restore Tests
            failed_restores = BackupRecovery.objects.filter(
                database__iexact=selected_db, record_type='Recovery', date__range=(start_date, end_date), outcome='Failed'
            ).count()
            
            # Replication Lag
            latest_rep_detail = ReplicationMonitor.objects.filter(
                database__iexact=selected_db, date__range=(start_date, end_date)
            ).order_by('-date', '-created_at').first()
            if not latest_rep_detail and not is_full_single_month:
                latest_rep_detail = ReplicationMonitor.objects.filter(
                    database__iexact=selected_db, date__lte=end_date
                ).order_by('-date', '-created_at').first()
            
            rep_lag = latest_rep_detail.seconds_behind if latest_rep_detail and latest_rep_detail.seconds_behind is not None else 'No Data'
            if rep_lag != 'No Data':
                rep_lag_mins = round(rep_lag / 60, 2)
                rep_lag_str = f"{rep_lag_mins} mins" if rep_lag_mins > 0 else "0 mins"
            else:
                rep_lag_str = "No Data"
                
            if selected_db in ['MS SQL Server', 'PostgreSQL']:
                rep_lag_str = 'N/A'

            # Calculate Statuses
            target_avail_sla = float(row_data.get('target_sla_val', 99.95))
            avail_status = get_status(row_data['availability'], target_avail_sla, '>=', round(target_avail_sla - 0.05, 2)) if selected_sla_exists else 'N/A'
            planned_status = get_status(row_data['planned_downtime'], 48.0, '<=', 40.0) if selected_sla_exists else 'N/A'
            unplanned_status = get_status(row_data['unplanned_downtime'], 2.0, '<=', 1.5) if selected_sla_exists else 'N/A'
            incidents_status = get_status(row_data['total_incidents'], 4, '<=', 3) if selected_sla_exists else 'N/A'
            mttr_status = get_status(row_data['mttr_mins'], 240, '<=', 180) if selected_sla_exists else 'N/A'
            backup_status = get_status(row_data['backup_success'], 95.0, '>=', 90.0) if (selected_sla_exists and row_data['backup_success'] != 'No Data') else 'N/A'
            restore_status = get_status(row_data['restore_success'], 80.0, '>=', 75.0) if (selected_sla_exists and row_data['restore_success'] != 'No Data') else 'N/A'
            
            if row_data['replication_status'] in ['No Data', 'N/A'] or not selected_sla_exists:
                rep_status_check = 'N/A'
            else:
                rep_status_check = 'Meets SLA' if row_data['replication_status'] == 'Healthy' else 'Below SLA'
            
            # Date checks
            now = timezone.now().date()
            if last_full:
                days_since_full = (now - last_full.date).days
                full_status = 'Meets SLA' if days_since_full < 5 else ('Warning' if days_since_full < 7 else 'Below SLA')
            else:
                full_status = 'N/A'
                
            if last_inc:
                days_since_inc = (now - last_inc.date).days
                inc_status = 'Meets SLA' if days_since_inc <= 1 else ('Warning' if days_since_inc <= 2 else 'Below SLA') # 24 hrs
            else:
                inc_status = 'N/A'
                
            if last_dr:
                days_since_dr = (now - last_dr.date).days
                dr_status = 'Meets SLA' if days_since_dr <= 300 else ('Warning' if days_since_dr <= 365 else 'Below SLA')
            else:
                dr_status = 'N/A'

            failed_backup_status = 'Meets SLA' if (row_data['failed_backups'] == 0 and selected_sla_exists) else ('Warning' if (row_data['failed_backups'] == 1 and selected_sla_exists) else ('Below SLA' if selected_sla_exists else 'N/A'))
            failed_restore_status = 'Meets SLA' if (failed_restores == 0 and selected_sla_exists) else ('Warning' if (failed_restores == 1 and selected_sla_exists) else ('Below SLA' if selected_sla_exists else 'N/A'))
            
            rep_lag_status = 'Below SLA'
            if rep_lag not in ['No Data', 'N/A'] and selected_sla_exists:
                lag_mins = rep_lag / 60
                if lag_mins < 2:
                    rep_lag_status = 'Meets SLA'
                elif lag_mins <= 5:
                    rep_lag_status = 'Warning'
                else:
                    rep_lag_status = 'Below SLA'
            else:
                rep_lag_status = 'N/A'

            database_detail = {
                'database': selected_db,
                'current': {
                    'availability': row_data['availability'],
                    'planned_downtime': row_data['planned_downtime'],
                    'unplanned_downtime': row_data['unplanned_downtime'],
                    'total_incidents': row_data['total_incidents'],
                    'sla_breach_count': row_data.get('sla_breach_count', 0),
                    'mttr_mins': row_data['mttr_mins'],
                    'backup_success': row_data['backup_success'],
                    'restore_success': row_data['restore_success'],
                    'replication_status': row_data['replication_status'],
                    'last_full': last_full_str,
                    'last_inc': last_inc_str,
                    'last_dr': last_dr_str,
                    'failed_backups': row_data['failed_backups'],
                    'failed_restores': failed_restores,
                    'replication_lag': rep_lag_str
                },
                'status': {
                    'availability': avail_status,
                    'planned_downtime': planned_status,
                    'unplanned_downtime': unplanned_status,
                    'total_incidents': incidents_status,
                    'mttr_mins': mttr_status,
                    'backup_success': backup_status,
                    'restore_success': restore_status,
                    'replication_status': rep_status_check,
                    'last_full': full_status,
                    'last_inc': inc_status,
                    'last_dr': dr_status,
                    'failed_backups': failed_backup_status,
                    'failed_restores': failed_restore_status,
                    'replication_lag': rep_lag_status
                }
            }
    return database_detail

def _build_db_summary_narrative(filtered_data, selected_db, period_display, start_date, end_date):
    """
    Builds the executive Summary (lede_text) and Watch Item narrative for the
    Database Operations Overview modal and PDF printout, incorporating Uptime SLA,
    Incidents/MTTR, DR Replication failures/degradations, and Backup failures.
    """
    all_within_sla = True
    total_incidents_all = 0
    max_incidents_db = None
    max_incidents_val = -1
    mttr_values = []
    operational_alerts = []

    for item in filtered_data:
        db_name = item['database']
        if item.get('availability_status') != 'Meets SLA':
            all_within_sla = False

        inc_count = item.get('total_incidents')
        if isinstance(inc_count, int):
            total_incidents_all += inc_count
            if inc_count > max_incidents_val:
                max_incidents_val = inc_count
                max_incidents_db = db_name

        mttr_min = item.get('mttr_mins')
        if isinstance(mttr_min, (int, float)):
            mttr_values.append(mttr_min)

        # Check DR Replication status & failures in the reporting period
        if db_name in ['MySQL', 'Oracle']:
            latest_rep = ReplicationMonitor.objects.filter(
                database__iexact=db_name,
                date__range=(start_date, end_date)
            ).order_by('-date', '-created_at').first()
            if not latest_rep:
                latest_rep = ReplicationMonitor.objects.filter(
                    database__iexact=db_name,
                    date__lte=end_date
                ).order_by('-date', '-created_at').first()

            failed_rep_count = ReplicationMonitor.objects.filter(
                database__iexact=db_name,
                date__range=(start_date, end_date)
            ).exclude(status='Healthy').count()

            rep_stat = item.get('replication_status')
            is_rep_unhealthy = (
                (rep_stat not in ['Healthy', 'No Data', 'N/A', None, '—'])
                or (latest_rep and (latest_rep.status != 'Healthy' or latest_rep.severity in ['Critical', 'High'] or latest_rep.io_thread != 'Yes' or latest_rep.sql_thread != 'Yes'))
            )
            if is_rep_unhealthy:
                stream_str = f" ({latest_rep.master} → {latest_rep.replica})" if (latest_rep and latest_rep.master and latest_rep.replica) else ""
                status_str = latest_rep.status if (latest_rep and latest_rep.status) else (rep_stat or 'Failed')
                thread_str = f" (IO: {latest_rep.io_thread}, SQL: {latest_rep.sql_thread})" if latest_rep else ""
                err_str = ""
                if latest_rep and latest_rep.last_error:
                    short_err = latest_rep.last_error.split('|')[0].strip()
                    if len(short_err) > 130:
                        short_err = short_err[:127] + "..."
                    err_str = f" — {short_err}"
                operational_alerts.append(
                    f"{db_name} disaster recovery replication{stream_str} recorded a {status_str} status{thread_str}{err_str} and requires DBA attention"
                )
            elif failed_rep_count > 0:
                operational_alerts.append(
                    f"{db_name} disaster recovery replication logged {failed_rep_count} failure/degradation event(s) during this period before recovering to Healthy"
                )

        # Check Backup failures in the reporting period
        failed_bks = item.get('failed_backups')
        if isinstance(failed_bks, int) and failed_bks > 0:
            operational_alerts.append(
                f"{db_name} recorded {failed_bks} failed backup(s) during this period"
            )

    avg_mttr = f"{round((sum(mttr_values)/len(mttr_values))/60, 2)} hrs" if mttr_values else '—'

    if selected_db != 'All Databases':
        if all_within_sla:
            lede_prefix = f"The {selected_db} production database held within SLA during {period_display}."
        else:
            lede_prefix = f"The {selected_db} production database did not meet the SLA target during {period_display}."

        if total_incidents_all > 0:
            lede_suffix = f"A total of {total_incidents_all} incident(s) were logged, with a mean time to resolution of {avg_mttr}."
            if operational_alerts:
                lede_suffix += " Additionally, " + "; ".join(operational_alerts) + "."
        else:
            if operational_alerts:
                lede_suffix = "While no primary database outage incidents were logged during this period, " + "; ".join(operational_alerts) + "."
            else:
                lede_suffix = "No incidents or service interruptions were logged during this period."
    else:
        db_count_word = 'four' if len(filtered_data) == 4 else ('three' if len(filtered_data) == 3 else str(len(filtered_data)))
        if all_within_sla:
            lede_prefix = f"All {db_count_word} production databases held within SLA during {period_display}."
        else:
            lede_prefix = f"Not all production databases met the SLA target during {period_display}."

        if max_incidents_db and max_incidents_val > 0:
            others_combined = total_incidents_all - max_incidents_val
            if max_incidents_val > others_combined:
                compare_str = "more than the other systems combined"
            else:
                compare_str = "more than any other system"
            lede_suffix = f"The one thing worth a second look: {max_incidents_db} logged {max_incidents_val} incidents — {compare_str} — even though its uptime never slipped."
            if operational_alerts:
                lede_suffix += " Additionally, " + "; ".join(operational_alerts) + "."
        else:
            if operational_alerts:
                lede_suffix = "While no primary database outage incidents were logged during this period, " + "; ".join(operational_alerts) + "."
            else:
                lede_suffix = "No significant incident trends were logged during this period."

    lede_text = f"{lede_prefix} {lede_suffix}"

    if selected_db != 'All Databases':
        if operational_alerts:
            watch_item_text = f"<strong>Watch item —</strong> {'; '.join(operational_alerts)}."
        elif total_incidents_all > 0:
            watch_item_text = f"<strong>Watch item —</strong> {selected_db} logged {total_incidents_all} incident(s) during this period. Mean time to resolution was {avg_mttr}."
        else:
            watch_item_text = f"<strong>Watch item —</strong> No major watch items logged for {selected_db}. Performance is within baseline thresholds."
    else:
        if operational_alerts:
            watch_item_text = f"<strong>Watch item —</strong> {'; '.join(operational_alerts)}."
        elif max_incidents_db and max_incidents_val > 0:
            watch_item_text = f"<strong>Watch item —</strong> {max_incidents_db}'s incident count is the outlier this period. Uptime and MTTR were both within range, so this didn't threaten SLA, but the volume is worth a root-cause review before it trends upward."
        else:
            watch_item_text = "<strong>Watch item —</strong> No major watch items logged for this period. All systems are performing within baseline thresholds."

    return lede_text, watch_item_text, avg_mttr


def _build_sparkline_geometry(values, width=320, height=92, pad_x=10, pad_y=10, labels=None, short_labels=None, legend_names=None, bar_colors=None, warn_pct=None, crit_pct=None, unit="", max_bars=12):
    """Compute SVG mini-bar and sparkline geometry with x-axis, value labels, and legend metadata."""
    raw_vals = []
    raw_labels = []
    raw_short = []
    raw_legend = []
    raw_colors = []
    for idx, v in enumerate(values or []):
        try:
            raw_vals.append(float(v))
            lbl = labels[idx] if labels and idx < len(labels) else f"Sample {idx + 1}"
            raw_labels.append(lbl)
            s_lbl = short_labels[idx] if short_labels and idx < len(short_labels) else str(lbl)[:6]
            raw_short.append(s_lbl)
            l_name = legend_names[idx] if legend_names and idx < len(legend_names) else lbl
            raw_legend.append(l_name)
            raw_colors.append(bar_colors[idx] if bar_colors and idx < len(bar_colors) else None)
        except (TypeError, ValueError):
            pass

    bar_slice = raw_vals[-max_bars:]
    bar_label_slice = raw_labels[-max_bars:]
    bar_short_slice = raw_short[-max_bars:]
    bar_legend_slice = raw_legend[-max_bars:]
    bar_color_slice = raw_colors[-max_bars:]
    bars = []
    baseline_y = height - 16.0
    if bar_slice:
        n_bars = len(bar_slice)
        b_max = max(max(bar_slice), 1.0)
        slot_w = max(1.0, (width - 2 * pad_x) / n_bars)
        bar_w = round(min(28.0, max(10.0, slot_w * 0.56)), 1)
        bar_rx = round(min(6.0, bar_w / 2.0), 1)
        usable_h = max(12.0, baseline_y - 16.0)
        for i, bval in enumerate(bar_slice):
            is_zero = (max(0.0, bval) <= 0.0)
            bh = 3.0 if is_zero else round(max(6.0, (bval / b_max) * usable_h), 1)
            bx = round(pad_x + i * slot_w + (slot_w - bar_w) / 2.0, 1)
            by = round(baseline_y - bh, 1)
            cx = round(bx + bar_w / 2.0, 1)
            custom_c = bar_color_slice[i]
            if is_zero:
                color = "#cbd5e1"
            elif custom_c:
                color = custom_c
            elif crit_pct is not None and bval >= crit_pct:
                color = "#dc2626"
            elif warn_pct is not None and bval >= warn_pct:
                color = "#F2A900"
            elif i == n_bars - 1:
                color = "#00205B"
            else:
                color = "#70B300" if crit_pct is None else "#5A7B9C"
            val_disp = int(round(bval)) if bval == int(bval) else round(bval, 1)
            bars.append({
                'x': bx,
                'y': by,
                'w': bar_w,
                'h': bh,
                'rx': bar_rx,
                'cx': cx,
                'value_y': round(by - 4.0, 1),
                'label_y': round(height - 3.0, 1),
                'baseline_y': baseline_y,
                'val_disp': val_disp,
                'short_label': bar_short_slice[i],
                'legend_name': bar_legend_slice[i],
                'legend_color': custom_c or color,
                'color': color,
                'title': f"{bar_label_slice[i]}: {val_disp}{unit}",
                'is_last': i == n_bars - 1,
                'is_categorical': bool(custom_c),
            })

    clean_vals = list(raw_vals)
    if len(clean_vals) == 1:
        clean_vals = [clean_vals[0], clean_vals[0]]
    if not clean_vals:
        clean_vals = [0.0, 0.0]

    v_min = min(clean_vals)
    v_max = max(clean_vals)
    span = max(1.0, v_max - v_min)
    inner_w = max(1.0, width - 2 * pad_x)
    inner_h = max(1.0, height - 2 * pad_y)
    step_x = inner_w / max(1, len(clean_vals) - 1)

    pts = []
    for idx, val in enumerate(clean_vals):
        x = round(pad_x + idx * step_x, 1)
        y = round(pad_y + (1.0 - (val - v_min) / span) * inner_h, 1)
        pts.append((x, y))

    polyline_points = " ".join(f"{x},{y}" for x, y in pts)
    area_points = f"{pts[0][0]},{height} {polyline_points} {pts[-1][0]},{height}"
    return {
        'polyline_points': polyline_points,
        'area_points': area_points,
        'last_x': pts[-1][0],
        'last_y': pts[-1][1],
        'bars': bars,
        'has_data': len(raw_vals) > 0,
    }


@login_required
def dashboard(request):
    can_view_db_dashboard = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.view_databasedashboard')
    )
    can_view_infra_dashboard = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.view_infrastructuredashboard')
    )

    if not can_view_db_dashboard and not can_view_infra_dashboard:
        # Route users without dashboard permissions directly to their operational workspace
        if request.user.has_perm('api.view_infrastructureserverhealth') or request.user.has_perm('api.view_databaseserverhealth'):
            return redirect('server_health_list')
        elif request.user.has_perm('api.view_infrastructureincident') or request.user.has_perm('api.view_databaseincident') or is_sysadmin_user(request.user):
            return redirect('incident_list')
        elif request.user.has_perm('api.view_infrastructuremaintenance') or request.user.has_perm('api.view_databasemaintenance'):
            return redirect('maintenance_list')
        elif request.user.has_perm('api.view_infrastructurecapacity') or request.user.has_perm('api.view_databasecapacity'):
            return redirect('capacity_list')

    # Run all counts in a single DB round-trip by using lazy evaluation
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT
                (SELECT COUNT(*) FROM incident_register),
                (SELECT COUNT(*) FROM replication_monitor),
                (SELECT COUNT(*) FROM backup_recovery),
                (SELECT COUNT(*) FROM server_health),
                (SELECT COUNT(*) FROM maintenance_register),
                (SELECT COUNT(*) FROM capacity_planning)
        """)
        row = cursor.fetchone()

    # Resolve reporting period (single month, preset window, or custom date range)
    period_info = _resolve_reporting_period(request.GET)
    reporting_month = period_info['reporting_month']
    start_date = period_info['start_date']
    end_date = period_info['end_date']
    period_mode = period_info['period_mode']
    is_custom_period = period_info['is_custom_period']
    period_display = period_info['period_display']

    selected_db = request.GET.get('database_select', 'All Databases')
    if selected_db in ['MKInsight', 'Pentana']:
        selected_db = 'MS SQL Server'
    elif selected_db in ['CCIS', 'ODKX', 'ODK-X', 'ccisprod_db']:
        selected_db = 'PostgreSQL'
    dashboard_data, db_types = _get_dashboard_data(reporting_month, start_date=start_date, end_date=end_date)
    database_detail = _get_database_detail(selected_db, reporting_month, dashboard_data, start_date=start_date, end_date=end_date)

    # KPI Calculations for Dashboard Redesign
    import math
    
    # Filter dashboard_data by selected_db if a specific database is selected
    filtered_dashboard_data = dashboard_data
    if selected_db != 'All Databases':
        filtered_dashboard_data = [item for item in dashboard_data if item['database'].lower() == selected_db.lower()]
        
    # 1. Overall Availability & Change
    avail_list = []
    for item in filtered_dashboard_data:
        val = item['availability']
        if val != 'No Data':
            try:
                avail_list.append(float(str(val).replace('%', '')))
            except ValueError:
                pass
    kpi_availability = f"{round(sum(avail_list)/len(avail_list), 2)}%" if avail_list else "No Data"
    
    # Previous month delta
    if reporting_month.month == 1:
        prev_month = reporting_month.replace(year=reporting_month.year - 1, month=12)
    else:
        prev_month = reporting_month.replace(month=reporting_month.month - 1)
        
    prev_dashboard_data, _ = _get_dashboard_data(prev_month)
    filtered_prev_dashboard_data = prev_dashboard_data
    if selected_db != 'All Databases':
        filtered_prev_dashboard_data = [item for item in prev_dashboard_data if item['database'].lower() == selected_db.lower()]
        
    prev_avail_list = []
    for item in filtered_prev_dashboard_data:
        val = item['availability']
        if val != 'No Data':
            try:
                prev_avail_list.append(float(str(val).replace('%', '')))
            except ValueError:
                pass
                
    kpi_availability_change = ""
    if avail_list and prev_avail_list:
        current_val = sum(avail_list)/len(avail_list)
        prev_val = sum(prev_avail_list)/len(prev_avail_list)
        diff = current_val - prev_val
        if diff > 0:
            kpi_availability_change = f"▲ +{round(diff, 2)}%"
        elif diff < 0:
            kpi_availability_change = f"▼ {round(diff, 2)}%"
        else:
            kpi_availability_change = "0.00%"
    else:
        kpi_availability_change = "N/A"
            
    # 2. SLA Compliance (databases meeting SLA)
    met_count = 0
    total_count = 0
    for item in filtered_dashboard_data:
        sla_configured = is_custom_period or SLAConfig.objects.filter(
            database__iexact=item['database'], month__year=reporting_month.year, month__month=reporting_month.month
        ).exists()
        if sla_configured:
            total_count += 1
            if item['availability_status'] == 'Meets SLA':
                met_count += 1
    kpi_sla_compliance = f"{met_count}/{total_count} Met" if total_count > 0 else "N/A"
    
    # 3. Incidents (Database scope + reporting period)
    incidents_qs = IncidentRegister.objects.filter(
        category='Database',
        date__range=(start_date, end_date)
    ).exclude(database='Infrastructure')
    open_incidents_qs = IncidentRegister.objects.filter(
        category='Database',
        status__in=['Open', 'In Progress'],
        date__lte=end_date
    ).exclude(database='Infrastructure')
    if selected_db != 'All Databases':
        incidents_qs = incidents_qs.filter(database__iexact=selected_db)
        open_incidents_qs = open_incidents_qs.filter(database__iexact=selected_db)
        
    kpi_incidents_total = incidents_qs.count()
    kpi_incidents_open = open_incidents_qs.count()
    
    # 4. Backups
    month_backups = BackupRecovery.objects.filter(
        record_type='Backup', date__range=(start_date, end_date)
    )
    if selected_db != 'All Databases':
        month_backups = month_backups.filter(database__iexact=selected_db)
        
    total_bk = month_backups.count()
    success_bk = month_backups.filter(outcome='Success').count()
    kpi_backup_success = f"{round((success_bk / total_bk) * 100, 1)}%" if total_bk > 0 else "No Data"
    kpi_backup_failed = month_backups.filter(outcome='Failed').count()
    
    # 5. Replication
    rep_streams = ['MySQL', 'Oracle']
    if selected_db != 'All Databases':
        rep_streams = [db for db in rep_streams if db.lower() == selected_db.lower()]
        
    healthy_count = 0
    total_rep_streams = 0
    for db in rep_streams:
        latest_rep = ReplicationMonitor.objects.filter(
            database__iexact=db, date__range=(start_date, end_date)
        ).order_by('-date', '-created_at').first()
        if not latest_rep and is_custom_period:
            latest_rep = ReplicationMonitor.objects.filter(
                database__iexact=db, date__lte=end_date
            ).order_by('-date', '-created_at').first()
        if latest_rep:
            total_rep_streams += 1
            if latest_rep.severity != 'Critical' and latest_rep.io_thread == 'Yes' and latest_rep.sql_thread == 'Yes':
                healthy_count += 1
    kpi_replication_status = f"{healthy_count}/{total_rep_streams} Healthy" if total_rep_streams > 0 else "N/A"

    # 6. Availability Trend (Last 6 Months)
    trend_months = []
    for i in range(5, -1, -1):
        m_year = reporting_month.year
        m_month = reporting_month.month - i
        while m_month <= 0:
            m_month += 12
            m_year -= 1
        t_month = reporting_month.replace(year=m_year, month=m_month)
        
        t_data, _ = _get_dashboard_data(t_month)
        filtered_t_data = t_data
        if selected_db != 'All Databases':
            filtered_t_data = [item for item in t_data if item['database'].lower() == selected_db.lower()]
            
        t_avails = []
        for item in filtered_t_data:
            val = item['availability']
            if val != 'No Data':
                try:
                    t_avails.append(float(str(val).replace('%', '')))
                except ValueError:
                    pass
        # All months before July 2026 should be 0 because we don't have data for them
        if t_month.year < 2026 or (t_month.year == 2026 and t_month.month < 7):
            avg_avail = 0.0
            bkp_pct = 0.0
            down_hrs = 0.0
            has_bkp_data = False
        else:
            avg_avail = round(sum(t_avails)/len(t_avails), 2) if t_avails else 100.0
            m_start = t_month.replace(day=1)
            m_end = (t_month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            m_bkps = BackupRecovery.objects.filter(record_type='Backup', date__range=(m_start, m_end))
            if selected_db != 'All Databases':
                m_bkps = m_bkps.filter(database__iexact=selected_db)
            m_total_bk = m_bkps.count()
            m_ok_bk = m_bkps.filter(outcome='Success').count() if m_total_bk > 0 else 0
            bkp_pct = round((m_ok_bk / m_total_bk) * 100.0, 1) if m_total_bk > 0 else 0.0
            has_bkp_data = m_total_bk > 0

            down_hrs = 0.0
            for item in filtered_t_data:
                for col in ('planned_downtime', 'unplanned_downtime'):
                    try:
                        down_hrs += float(str(item.get(col, 0) or 0).replace(' hrs', '').strip())
                    except (ValueError, TypeError):
                        pass
            down_hrs = round(down_hrs, 2)

        trend_months.append({
            'name': t_month.strftime('%b'),
            'value': avg_avail,
            'backup_pct': bkp_pct,
            'has_backup_data': has_bkp_data,
            'downtime_hrs': down_hrs,
        })
        
    # Calculate dynamic target SLA based on database configurations (flat >= 99.95% default across all DB engines)
    target_sla_val = 99.95
    if selected_db != 'All Databases':
        sla_conf = SLAConfig.objects.filter(
            database__iexact=selected_db, month__year=reporting_month.year, month__month=reporting_month.month
        ).first()
        if sla_conf:
            target_sla_val = float(sla_conf.sla_percent)

    valid_trend_vals = [m['value'] for m in trend_months if m['value'] > 0.0]
    trend_recent_avg = round(sum(valid_trend_vals) / len(valid_trend_vals), 2) if valid_trend_vals else 100.0

    min_val = min([m['value'] for m in trend_months if m['value'] > 0.0] + [target_sla_val])
    if min_val <= 0.0:
        y_min = 0.0
    else:
        y_min = math.floor(min_val - 0.2) if min_val < 98.0 else 98.0
    y_max = 100.0
    y_range = max(0.1, y_max - y_min)
    
    points = []
    for idx, m in enumerate(trend_months):
        x = 42 + idx * 63
        m['x'] = x
        if m['value'] > 0.0:
            y = 22 + (100.0 - m['value']) * 96 / y_range
            points.append(f"{x},{y}")
            m['y'] = y
            m['text_y'] = y - 7
            m['has_data'] = True
        else:
            # Plot at baseline y=118 (bottom of visual chart area)
            y = 118
            points.append(f"{x},{y}")
            m['y'] = y
            m['text_y'] = 110
            m['has_data'] = False
    trend_polyline_points = " ".join(points)
    # Generate polygon points for the area chart fill
    trend_area_points = ""
    if points:
        first_x = trend_months[0]['x']
        last_x = trend_months[-1]['x']
        trend_area_points = f"{first_x},118 " + trend_polyline_points + f" {last_x},118"
    sla_y_coord = 22 + (100.0 - target_sla_val) * 96 / y_range
    
    # 7. Attention Required Alerts
    attention_items = []
    # Staging review alert (Database scope only)
    staging_reviews_qs = IncidentStaging.objects.filter(
        status='Awaiting Review',
        category='Database'
    ).exclude(database='Infrastructure')
    if selected_db != 'All Databases':
        staging_reviews_qs = staging_reviews_qs.filter(database__iexact=selected_db)
    staging_reviews = staging_reviews_qs.count()
    if staging_reviews > 0:
        attention_items.append({
            'type': 'warning',
            'action_kind': 'staging',
            'url_name': 'incident_staging_list',
            'title': 'Database Alert Staging Review',
            'meta': f"{staging_reviews} Awaiting Review",
            'detail': f"{staging_reviews} automated database alert(s) are waiting in Staging Review for DBA classification.",
            'hint': "Promote genuine outages to the Incident Register or planned maintenance windows.",
            'message': f"Staging Area: {staging_reviews} alert(s) awaiting review."
        })
    # Failed backups
    recent_failed_backups_qs = BackupRecovery.objects.filter(
        record_type='Backup', outcome='Failed', date__range=(start_date, end_date)
    )
    if selected_db != 'All Databases':
        recent_failed_backups_qs = recent_failed_backups_qs.filter(database__iexact=selected_db)
    recent_failed_backups = recent_failed_backups_qs.count()
    if recent_failed_backups > 0:
        failed_dbs = ", ".join(sorted(set(recent_failed_backups_qs.values_list('database', flat=True)))) or selected_db
        attention_items.append({
            'type': 'danger',
            'action_kind': 'backup',
            'scope': selected_db if selected_db != 'All Databases' else (failed_dbs if ',' not in failed_dbs else ''),
            'title': f"Database Backup Failures ({failed_dbs})",
            'meta': f"{recent_failed_backups} Failed Backup(s) \u00b7 {period_display}",
            'detail': f"{recent_failed_backups} database backup job(s) failed during {period_display} ({failed_dbs}).",
            'hint': "Review backup error logs and verify free disk space on the backup destination.",
            'message': f"Backups: {recent_failed_backups} backup failure(s) detected in {period_display}."
        })
    # Open incidents (Database scope only)
    active_incidents = IncidentRegister.objects.filter(
        status__in=['Open', 'In Progress'],
        category='Database',
        date__lte=end_date
    ).exclude(database='Infrastructure').order_by('-created_at')
    if selected_db != 'All Databases':
        active_incidents = active_incidents.filter(database__iexact=selected_db)
    for inc in active_incidents:
        inc_ticket = inc.ticket or f"INC-{inc.id}"
        attention_items.append({
            'type': 'danger',
            'action_kind': 'incident',
            'scope': inc.database or '',
            'title': f"Open Incident: {inc_ticket} ({inc.database})",
            'meta': f"{inc.severity} Priority \u00b7 {inc.status}",
            'detail': inc.root_cause or inc.impact or f"Active incident {inc_ticket} affecting {inc.database}.",
            'hint': "Open the Incident Register to update status, timeline, or resolution.",
            'message': f"Open Incident: {inc_ticket} ({inc.database}) &mdash; {inc.severity} priority."
        })

    # Replication failures / issues (Database scope)
    rep_alert_dbs = ['MySQL', 'Oracle'] if selected_db == 'All Databases' else ([selected_db] if selected_db in ['MySQL', 'Oracle'] else [])
    for r_db in rep_alert_dbs:
        latest_rep_alert = ReplicationMonitor.objects.filter(
            database__iexact=r_db,
            date__range=(start_date, end_date)
        ).order_by('-date', '-created_at').first()
        if not latest_rep_alert and is_custom_period:
            latest_rep_alert = ReplicationMonitor.objects.filter(
                database__iexact=r_db,
                date__lte=end_date
            ).order_by('-date', '-created_at').first()
        if latest_rep_alert and (latest_rep_alert.status != 'Healthy' or latest_rep_alert.severity in ['Critical', 'High']):
            lag_txt = f"{latest_rep_alert.seconds_behind}s lag" if latest_rep_alert.seconds_behind is not None else "NULL lag"
            err_snippet = ""
            full_err = (latest_rep_alert.last_error or "").strip()
            if full_err:
                short_err = full_err.split('|')[0].strip()
                if len(short_err) > 110:
                    short_err = short_err[:107] + "..."
                err_snippet = f" &mdash; {short_err}"
            attention_items.append({
                'type': 'danger' if (latest_rep_alert.status == 'Failed' or latest_rep_alert.severity == 'Critical') else 'warning',
                'action_kind': 'replication',
                'scope': r_db,
                'title': f"{r_db} DR Replication: {latest_rep_alert.master} \u2192 {latest_rep_alert.replica}",
                'meta': f"{latest_rep_alert.status} \u00b7 IO {latest_rep_alert.io_thread} / SQL {latest_rep_alert.sql_thread} \u00b7 {lag_txt}",
                'detail': full_err or f"Replication stream {latest_rep_alert.master} -> {latest_rep_alert.replica} reported {latest_rep_alert.status} ({lag_txt}).",
                'hint': f"Open Replication Monitor or check {r_db} replica worker threads and binary/archive log transport.",
                'message': f"Replication ({r_db}): {latest_rep_alert.master} &rarr; {latest_rep_alert.replica} is <strong>{latest_rep_alert.status}</strong> (IO: {latest_rep_alert.io_thread}, SQL: {latest_rep_alert.sql_thread}, {lag_txt}){err_snippet}"
            })

    # Database Engine Performance Alerts (Connections, Locks, Long Queries, Cache Hit Ratio)
    for item in filtered_dashboard_data:
        p_db = item['database']
        if item.get('conn_util_pct', 0.0) >= 70.0 and item.get('max_connections', 0) > 0:
            attention_items.append({
                'type': 'danger' if item['conn_util_pct'] >= 90.0 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': f"{p_db} Connection Pool Utilization",
                'meta': f"{item['connections']} / {item['max_connections']} ({item['conn_util_pct']}%)",
                'detail': f"Active connections for {p_db} reached {item['connections']} of {item['max_connections']} max ({item['conn_util_pct']}%).",
                'hint': f"Inspect {p_db} connection pooling / idle client sessions or increase pool limits if warranted.",
                'message': f"{p_db} Connection Pool: Active sessions at <strong>{item['connections']} / {item['max_connections']} ({item['conn_util_pct']}%)</strong>."
            })
        if item.get('blocked_queries', 0) >= 2:
            attention_items.append({
                'type': 'danger' if item['blocked_queries'] >= 5 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': f"{p_db} Lock Contention",
                'meta': f"{item['blocked_queries']} Blocked Session(s)",
                'detail': f"{item['blocked_queries']} active {p_db} session(s) are currently waiting on row/table locks.",
                'hint': f"Check blocking SPIDs/locks on {p_db} and review long-held transactions.",
                'message': f"{p_db} Lock Contention: <strong>{item['blocked_queries']}</strong> blocked session(s) waiting on locks."
            })
        if item.get('long_running_queries', 0) >= 3:
            attention_items.append({
                'type': 'danger' if item['long_running_queries'] >= 5 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': f"{p_db} Long-Running Queries",
                'meta': f"{item['long_running_queries']} Query(ies) > 10s",
                'detail': f"{p_db} currently has {item['long_running_queries']} active query(ies) executing for longer than 10 seconds.",
                'hint': f"Inspect slow query logs / execution plans on {p_db}.",
                'message': f"{p_db} Query Latency: <strong>{item['long_running_queries']}</strong> active query(ies) running &gt; 10s."
            })
        if p_db == 'PostgreSQL' and item.get('slow_queries', 0) >= 2:
            attention_items.append({
                'type': 'danger' if item['slow_queries'] >= 5 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': 'PostgreSQL Idle-in-Transaction Sessions',
                'meta': f"{item['slow_queries']} Session(s) > 60s",
                'detail': f"PostgreSQL has {item['slow_queries']} session(s) idle in transaction for over 60 seconds, risking autovacuum/MVCC bloat.",
                'hint': "Check pg_stat_activity for uncommitted application transactions.",
                'message': f"PostgreSQL Transaction Bloat Risk: <strong>{item['slow_queries']}</strong> session(s) stuck idle-in-transaction &gt; 60s."
            })
        if p_db == 'MS SQL Server' and item.get('slow_queries', 0) > 0:
            attention_items.append({
                'type': 'danger' if item['slow_queries'] >= 5 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': 'MS SQL Server Deadlocks Detected',
                'meta': f"{item['slow_queries']} Deadlock(s)",
                'detail': f"MS SQL Server recorded {item['slow_queries']} deadlock(s) since the previous monitoring check.",
                'hint': "Review SQL Server deadlock graph / system_health extended events.",
                'message': f"MS SQL Server Deadlocks: <strong>{item['slow_queries']}</strong> deadlock(s) recorded since previous check."
            })
        if p_db == 'MS SQL Server' and item.get('tx_log_percent', 0.0) >= 80.0:
            attention_items.append({
                'type': 'danger' if item['tx_log_percent'] >= 90.0 else 'warning',
                'action_kind': 'db_perf',
                'scope': p_db,
                'title': 'MS SQL Server Transaction Log High',
                'meta': f"Log {item['tx_log_percent']}% Used",
                'detail': f"MS SQL Server transaction log utilization reached {item['tx_log_percent']}%.",
                'hint': "Verify transaction log backups and open transactions preventing log truncation.",
                'message': f"MS SQL Server Transaction Log: Log space used at <strong>{item['tx_log_percent']}%</strong>."
            })
        
    # 8. Combined Recent Activity
    activities = []
    # Backups
    recent_backups = BackupRecovery.objects.filter(date__lte=end_date).order_by('-date', '-created_at')
    if selected_db != 'All Databases':
        recent_backups = recent_backups.filter(database__iexact=selected_db)
    recent_backups = recent_backups[:8]
    for r in recent_backups:
        sort_time = r.created_at if r.created_at else timezone.now().replace(year=r.date.year, month=r.date.month, day=r.date.day, hour=0, minute=0, second=0, microsecond=0)
        activities.append({
            'sort_time': sort_time,
            'time_str': r.created_at.strftime('%H:%M') if r.created_at else '',
            'date_str': r.date.strftime('%d/%m'),
            'action': f"{r.backup_type or r.record_type} run",
            'database': r.database,
            'status': r.outcome,
            'status_class': 'success' if r.outcome == 'Success' else 'danger'
        })
    # Incidents (Database scope only)
    recent_incidents = IncidentRegister.objects.filter(
        category='Database',
        date__lte=end_date
    ).exclude(database='Infrastructure').order_by('-created_at')
    if selected_db != 'All Databases':
        recent_incidents = recent_incidents.filter(database__iexact=selected_db)
    recent_incidents = recent_incidents[:8]
    for r in recent_incidents:
        action_str = "Incident logged" if r.status in ['Open', 'In Progress'] else f"Incident {r.status.lower()}"
        activities.append({
            'sort_time': r.created_at,
            'time_str': r.created_at.strftime('%H:%M') if r.created_at else '',
            'date_str': r.date.strftime('%d/%m'),
            'action': action_str,
            'database': r.database,
            'status': r.status,
            'status_class': 'danger' if r.status in ['Open', 'In Progress'] else 'success'
        })
    # Replication
    recent_rep = ReplicationMonitor.objects.filter(date__lte=end_date).order_by('-date', '-created_at')
    if selected_db != 'All Databases':
        recent_rep = recent_rep.filter(database__iexact=selected_db)
    recent_rep = recent_rep[:8]
    for r in recent_rep:
        status_val = 'Healthy' if (r.severity != 'Critical' and r.io_thread == 'Yes' and r.sql_thread == 'Yes') else 'Issue'
        sort_time = r.created_at if r.created_at else timezone.now().replace(year=r.date.year, month=r.date.month, day=r.date.day, hour=0, minute=0, second=0, microsecond=0)
        activities.append({
            'sort_time': sort_time,
            'time_str': r.created_at.strftime('%H:%M') if r.created_at else '',
            'date_str': r.date.strftime('%d/%m'),
            'action': "Replication check",
            'database': r.database,
            'status': status_val,
            'status_class': 'success' if status_val == 'Healthy' else 'warning'
        })
        
    activities.sort(key=lambda x: x['sort_time'], reverse=True)
    recent_activity = activities[:8]

    # Calculate Default Lede narrative for modal preview (including Replication & Backup failures)
    default_lede_text, _, _ = _build_db_summary_narrative(
        filtered_dashboard_data, selected_db, period_display, start_date, end_date
    )

    can_view_db_dashboard = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.view_databasedashboard')
    )
    can_view_infra_dashboard = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.view_infrastructuredashboard')
    )

    if can_view_db_dashboard and can_view_infra_dashboard:
        req_tab = (request.GET.get('tab') or '').strip().lower()
        if req_tab in ('infrastructure', 'infra', 'nodes'):
            active_dashboard_tab = 'infrastructure'
        elif req_tab in ('databases', 'db'):
            active_dashboard_tab = 'databases'
        elif any(k in request.GET for k in ('node_select', 'node_period_mode', 'node_month', 'node_start_date', 'node_end_date')):
            active_dashboard_tab = 'infrastructure'
        else:
            active_dashboard_tab = 'databases'
    elif can_view_db_dashboard:
        active_dashboard_tab = 'databases'
    else:
        active_dashboard_tab = 'infrastructure'

    db_trend_series_json = json.dumps({
        'labels': [m['name'].upper() for m in trend_months],
        'avail': [m['value'] for m in trend_months],
        'backups': [m.get('backup_pct', 0.0) for m in trend_months],
        'downtime': [m.get('downtime_hrs', 0.0) for m in trend_months],
        'sla_target': target_sla_val,
    })

    if selected_db == 'All Databases':
        engine_code_map = {
            'Oracle': ('ORA', '#00205B'),
            'MySQL': ('MY', '#70B300'),
            'MS SQL Server': ('MS', '#F2A900'),
            'PostgreSQL': ('PG', '#1d4ed8'),
        }
        eng_vals = []
        eng_labels = []
        eng_short = []
        eng_colors = []
        for item in dashboard_data:
            db_lbl = item['database']
            short_c, eng_c = engine_code_map.get(db_lbl, (db_lbl[:3].upper(), '#00205B'))
            eng_vals.append(float(item.get('connections', 0) or 0))
            eng_labels.append(f"{db_lbl} ({int(item.get('connections', 0) or 0)}/{int(item.get('max_connections', 0) or 0)})")
            eng_short.append(short_c)
            eng_colors.append(eng_c)
        db_conn_sparkline = _build_sparkline_geometry(
            eng_vals,
            width=320,
            height=92,
            labels=eng_labels,
            short_labels=eng_short,
            legend_names=[item['database'].replace('MS SQL Server', 'MS SQL') for item in dashboard_data],
            bar_colors=eng_colors,
            unit=" conn",
            max_bars=4,
        )
        db_conn_sparkline['mode_caption'] = 'Active sessions by database engine'
    else:
        conn_qs = ServerHealth.objects.filter(
            database__iexact=selected_db,
            date__range=(start_date, end_date),
        ).order_by('-date', '-created_at')
        if not conn_qs.exists():
            conn_qs = ServerHealth.objects.filter(
                database__iexact=selected_db,
                date__lte=end_date,
            ).order_by('-date', '-created_at')
        daily_conn_map = {}
        for d_val, c_val in conn_qs.values_list('date', 'connections')[:60]:
            c_num = float(c_val or 0)
            if d_val not in daily_conn_map or c_num > daily_conn_map[d_val]:
                daily_conn_map[d_val] = c_num
        sorted_days = sorted(daily_conn_map.keys())[-8:]
        db_conn_sparkline = _build_sparkline_geometry(
            [daily_conn_map[d] for d in sorted_days],
            width=320,
            height=92,
            labels=[f"{selected_db} ({d.strftime('%d %b')})" for d in sorted_days],
            short_labels=[d.strftime('%d/%m') for d in sorted_days],
            unit=" conn",
            max_bars=8,
        )
        db_conn_sparkline['mode_caption'] = f'Daily peak {selected_db} sessions'
    total_active_conns = sum(int(item.get('connections', 0) or 0) for item in filtered_dashboard_data)
    total_max_conns = sum(int(item.get('max_connections', 0) or 0) for item in filtered_dashboard_data)
    db_conn_sparkline.update({
        'connections': total_active_conns,
        'max_connections': total_max_conns,
        'util_pct': round((total_active_conns / total_max_conns) * 100.0, 1) if total_max_conns > 0 else 0.0,
    })

    planned_sum = 0.0
    unplanned_sum = 0.0
    mttr_vals = []
    for item in filtered_dashboard_data:
        try:
            planned_sum += float(str(item.get('planned_downtime', 0) or 0).replace(' hrs', '').strip())
        except (ValueError, TypeError):
            pass
        try:
            unplanned_sum += float(str(item.get('unplanned_downtime', 0) or 0).replace(' hrs', '').strip())
        except (ValueError, TypeError):
            pass
        try:
            mv = float(item.get('mttr_mins', 0) or 0)
            if mv > 0:
                mttr_vals.append(mv)
        except (ValueError, TypeError):
            pass
    planned_sum = round(planned_sum, 2)
    unplanned_sum = round(unplanned_sum, 2)
    total_down_sum = round(planned_sum + unplanned_sum, 2)
    avg_mttr_overall = int(round(sum(mttr_vals) / len(mttr_vals))) if mttr_vals else 0

    circ = 276.46
    planned_frac = (planned_sum / total_down_sum) if total_down_sum > 0 else 1.0
    unplanned_frac = (unplanned_sum / total_down_sum) if total_down_sum > 0 else 0.0
    planned_dash = round(planned_frac * circ, 1)
    unplanned_dash = round(unplanned_frac * circ, 1)
    db_incidents_breakdown = {
        'planned_hrs': planned_sum,
        'unplanned_hrs': unplanned_sum,
        'total_down_hrs': total_down_sum,
        'planned_pct': round(planned_frac * 100.0, 1) if total_down_sum > 0 else 0.0,
        'unplanned_pct': round(unplanned_frac * 100.0, 1) if total_down_sum > 0 else 0.0,
        'avg_mttr_mins': avg_mttr_overall,
        'planned_dash': planned_dash,
        'unplanned_dash': unplanned_dash,
        'unplanned_offset': round(-planned_dash, 1),
        'has_downtime': total_down_sum > 0,
    }

    context = {
        'incident_count': row[0],
        'replication_count': row[1],
        'backup_count': row[2],
        'server_health_count': row[3],
        'maintenance_count': row[4],
        'capacity_count': row[5],
        'is_admin': request.user.is_admin,
        'can_view_db_dashboard': can_view_db_dashboard,
        'can_view_infra_dashboard': can_view_infra_dashboard,
        'active_dashboard_tab': active_dashboard_tab,
        'db_trend_series_json': db_trend_series_json,
        'db_conn_sparkline': db_conn_sparkline,
        'db_incidents_breakdown': db_incidents_breakdown,
        'dashboard_data': filtered_dashboard_data,
        'all_dashboard_data': dashboard_data,
        'database_detail': database_detail,
        'selected_db': selected_db,
        'reporting_month': reporting_month.strftime('%Y-%m'),
        'period_mode': period_mode,
        'start_date': start_date.strftime('%Y-%m-%d'),
        'end_date': end_date.strftime('%Y-%m-%d'),
        'is_custom_period': is_custom_period,
        'period_display': period_display,
        'default_lede_text': default_lede_text,
        'target_sla_val': target_sla_val,
        
        # New Redesign KPIs
        'kpi_availability': kpi_availability,
        'kpi_availability_change': kpi_availability_change,
        'kpi_sla_compliance': kpi_sla_compliance,
        'kpi_incidents_total': kpi_incidents_total,
        'kpi_incidents_open': kpi_incidents_open,
        'kpi_backup_success': kpi_backup_success,
        'kpi_backup_failed': kpi_backup_failed,
        'kpi_replication_status': kpi_replication_status,
        'trend_months': trend_months,
        'trend_recent_avg': trend_recent_avg,
        'trend_polyline_points': trend_polyline_points,
        'trend_area_points': trend_area_points,
        'sla_y_coord': sla_y_coord,
        'y_min': y_min,
        'y_max': y_max,
        'attention_items': attention_items,
        'db_attention_json': json.dumps([
            {
                'type': a.get('type', 'warning'),
                'action_kind': a.get('action_kind', 'db_perf'),
                'scope': a.get('scope') or '',
                'url_name': a.get('url_name') or '',
                'title': a.get('title') or 'Database Alert',
                'meta': a.get('meta') or '',
                'detail': a.get('detail') or a.get('message', ''),
                'hint': a.get('hint') or '',
            }
            for a in attention_items
        ]),
        'db_last_synced_str': (lambda ts: (
            "" if not ts else (
                f"Last Synced: Today {timezone.localtime(timezone.make_aware(ts, timezone.get_current_timezone()) if timezone.is_naive(ts) else ts).strftime('%H:%M')}"
                if timezone.localtime(timezone.make_aware(ts, timezone.get_current_timezone()) if timezone.is_naive(ts) else ts).date() == timezone.localtime(timezone.now()).date()
                else f"Last Synced: {timezone.localtime(timezone.make_aware(ts, timezone.get_current_timezone()) if timezone.is_naive(ts) else ts).strftime('%d %b %H:%M')}"
            )
        ))(
            ServerHealth.objects.filter(
                database__iexact=selected_db if selected_db != 'All Databases' else 'Oracle',
                updated_at__isnull=False,
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
            if selected_db != 'All Databases'
            else ServerHealth.objects.filter(
                database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'],
                updated_at__isnull=False,
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
        ),
        'db_is_stale': (lambda ts: bool(
            end_date >= timezone.now().date() and ts and (
                timezone.now() - (timezone.make_aware(ts, timezone.get_current_timezone()) if timezone.is_naive(ts) else ts)
            ).total_seconds() > 900
        ))(
            ServerHealth.objects.filter(
                database__iexact=selected_db,
                updated_at__isnull=False,
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
            if selected_db != 'All Databases'
            else ServerHealth.objects.filter(
                database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'],
                updated_at__isnull=False,
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
        ),
        'recent_activity': recent_activity,
    }
    selected_node = request.GET.get('node_select', 'All Nodes')
    if any(k in request.GET for k in ('node_period_mode', 'node_month', 'node_start_date', 'node_end_date')):
        node_period_info = _resolve_reporting_period(request.GET, prefix='node_')
    else:
        # Default to current month independently so DB filter changes don't overwrite Node period
        node_period_info = _resolve_reporting_period({}, prefix='node_')
    node_reporting_month = node_period_info['reporting_month']
    node_period_mode = node_period_info['period_mode']
    node_start_date = node_period_info['start_date']
    node_end_date = node_period_info['end_date']
    node_is_custom_period = node_period_info['is_custom_period']
    node_period_display = node_period_info['period_display']

    context.update({
        'node_reporting_month': node_reporting_month.strftime('%Y-%m'),
        'node_period_mode': node_period_mode,
        'node_start_date': node_start_date.strftime('%Y-%m-%d'),
        'node_end_date': node_end_date.strftime('%Y-%m-%d'),
        'node_is_custom_period': node_is_custom_period,
        'node_period_display': node_period_display,
    })
    context.update(_build_node_dashboard_context(
        selected_node=selected_node,
        reporting_month=node_reporting_month,
        start_date=node_start_date,
        end_date=node_end_date,
        period_display=node_period_display,
    ))
    local_hr = timezone.localtime(timezone.now()).hour
    if 5 <= local_hr < 12:
        greeting_prefix = 'Good Morning'
    elif 12 <= local_hr < 17:
        greeting_prefix = 'Good Afternoon'
    elif 17 <= local_hr < 21:
        greeting_prefix = 'Good Evening'
    else:
        greeting_prefix = 'Welcome Back'
    context['greeting_prefix'] = greeting_prefix
    return render(request, 'dashboard.html', context)

@login_required
def dashboard_print(request):
    if not (request.user.is_admin or request.user.is_superuser or request.user.has_perm('api.view_databasedashboard')):
        messages.error(request, 'You do not have permission to view or export the Database Operations report.')
        return redirect('dashboard')

    params = request.POST if request.method == 'POST' else request.GET
    period_info = _resolve_reporting_period(params)
    reporting_month = period_info['reporting_month']
    start_date = period_info['start_date']
    end_date = period_info['end_date']
    period_display = period_info['period_display']

    selected_db = params.get('database_select', 'All Databases')
    summary_narrative = params.get('summary_narrative', '').strip()
    download_mode = params.get('download', 'false')

    if selected_db in ['MKInsight', 'Pentana']:
        selected_db = 'MS SQL Server'
    elif selected_db in ['CCIS', 'ODKX', 'ODK-X', 'ccisprod_db']:
        selected_db = 'PostgreSQL'

    dashboard_data, _ = _get_dashboard_data(reporting_month, start_date=start_date, end_date=end_date)
    
    # Filter dashboard_data by selected_db if a specific database is selected
    if selected_db != 'All Databases':
        dashboard_data = [item for item in dashboard_data if item['database'].lower() == selected_db.lower()]

    database_detail = _get_database_detail(selected_db, reporting_month, dashboard_data, start_date=start_date, end_date=end_date)
    
    # Calculate target SLA dynamically for print view (flat >= 99.95% default across all DB engines)
    target_sla_val = 99.95
    if selected_db != 'All Databases':
        sla_conf = SLAConfig.objects.filter(
            database__iexact=selected_db, month__year=reporting_month.year, month__month=reporting_month.month
        ).first()
        if sla_conf:
            target_sla_val = float(sla_conf.sla_percent)
    
    user_display = request.user.get_full_name()
    if not user_display:
        user_display = request.user.username.replace('.', ' ').title()

    # Dynamic KPI & Editorial Calculations
    formatted_data = []
    total_incidents_all = 0
    total_breaches_all = 0
    all_within_sla = True
    max_incidents_db = None
    max_incidents_val = -1
    
    uptimes = []
    mttr_values = []
    
    for item in dashboard_data:
        db_type = item['database']
        avail_str = item['availability']
        
        is_compliant = item['availability_status'] == 'Meets SLA'
        if not is_compliant:
            all_within_sla = False
            
        inc_count = item['total_incidents']
        if isinstance(inc_count, int):
            total_incidents_all += inc_count
            if inc_count > max_incidents_val:
                max_incidents_val = inc_count
                max_incidents_db = db_type
                
        breach_count = item.get('sla_breach_count', 0)
        if isinstance(breach_count, int):
            total_breaches_all += breach_count
            
        if avail_str and avail_str != 'No Data':
            try:
                uptimes.append(float(avail_str.replace('%', '')))
            except ValueError:
                pass
                
        mttr_min = item['mttr_mins']
        if isinstance(mttr_min, (int, float)):
            mttr_values.append(mttr_min)
            
        mttr_hrs_str = f"{round(mttr_min / 60.0, 2)} hrs" if (isinstance(mttr_min, (int, float)) and mttr_min > 0) else '—'
        
        # Calculate scaled width mapping the range [99.0%, 100.0%] to [0%, 100%]
        scaled_width = 0.0
        if avail_str and avail_str != 'No Data':
            try:
                avail_val = float(avail_str.replace('%', ''))
                if avail_val >= 99.0:
                    scaled_width = round((avail_val - 99.0) * 100.0, 2)
            except ValueError:
                pass

        target_val = item.get('target_sla_val', 99.95)
        target_scaled = round((target_val - 99.0) * 100.0, 2) if target_val >= 99.0 else 0.0

        role_desc = 'Core Enterprise ERP Suite' if db_type == 'Oracle' else ('NMS360, DMT and other in-house applications' if db_type == 'MySQL' else ('Cold Chain Information System (CCIS / ODK-X)' if db_type == 'PostgreSQL' else ('OLKVM & Proxmox Virtualization Fleet' if db_type == 'Infrastructure' else 'MKInsight Audit Framework')))
        host_desc = 'nmsinfra.nms.go.ug (DB) & nmsebs.nms.go.ug (App)' if db_type == 'Oracle' else ('nickledbnew (Replicated to nickledbdr for DR)' if db_type == 'MySQL' else ('ccisprod_db (PostgreSQL 17 + PostGIS 3.5 on Docker Swarm)' if db_type == 'PostgreSQL' else ('OLKVM, pvenode1, pvenode2, pvenode3' if db_type == 'Infrastructure' else 'Windows Server Host (Standalone)')))

        formatted_data.append({
            'database': db_type,
            'code_name': 'nmsinfra / nmsebs' if db_type == 'Oracle' else ('nickledbnew' if db_type == 'MySQL' else ('ccisprod_db' if db_type == 'PostgreSQL' else ('OLKVM & Proxmox' if db_type == 'Infrastructure' else 'Pentana'))),
            'role_desc': role_desc,
            'host_desc': host_desc,
            'availability': avail_str,
            'availability_num': float(avail_str.replace('%', '')) if (avail_str and avail_str != 'No Data') else 0.0,
            'availability_scaled_num': scaled_width,
            'availability_status': item['availability_status'],
            'planned_downtime': f"{item['planned_downtime']} hrs" if isinstance(item['planned_downtime'], (int, float)) else item['planned_downtime'],
            'unplanned_downtime': f"{item['unplanned_downtime']} hrs" if isinstance(item['unplanned_downtime'], (int, float)) else item['unplanned_downtime'],
            'total_incidents': item['total_incidents'],
            'sla_breach_count': item['sla_breach_count'],
            'mttr_str': mttr_hrs_str,
            'backup_success': item['backup_success'],
            'restore_success': item['restore_success'],
            'replication_status': item['replication_status'],
            'target_sla_val': target_val,
            'target_sla_scaled': target_scaled,
            
            # Disk space and tablespace capacity planning values
            'database_size_gb': f"{item['database_size_gb']} GB" if isinstance(item.get('database_size_gb'), (int, float)) else item.get('database_size_gb', 'No Data'),
            'available_capacity_gb': f"{item['available_capacity_gb']} GB" if isinstance(item.get('available_capacity_gb'), (int, float)) else item.get('available_capacity_gb', 'No Data'),
            'disk_used_percent': f"{item['disk_used_percent']}%" if isinstance(item.get('disk_used_percent'), (int, float)) else item.get('disk_used_percent', 'No Data'),
            'tablespace_used_percent': f"{item['tablespace_used_percent']}%" if isinstance(item.get('tablespace_used_percent'), (int, float)) else item.get('tablespace_used_percent', 'No Data'),
        })

    avg_uptime = f"{round(sum(uptimes)/len(uptimes), 2)}%" if uptimes else 'No Data'
    avg_mttr = f"{round((sum(mttr_values)/len(mttr_values))/60, 2)} hrs" if mttr_values else '—'

    # Build Lede & Watch Item Text (including Replication & Backup failures)
    auto_lede_text, watch_item_text, _ = _build_db_summary_narrative(
        dashboard_data, selected_db, period_display, start_date, end_date
    )
    if summary_narrative:
        lede_text = summary_narrative
    else:
        lede_text = auto_lede_text

    context = {
        'dashboard_data': formatted_data,
        'reporting_month_str': period_display,
        'extracted_by': user_display,
        'extracted_at': timezone.localtime(timezone.now()).strftime('%d %b %Y, %H:%M'),
        'database_detail': database_detail,
        'selected_db': selected_db,
        'avg_uptime': avg_uptime,
        'total_breaches': total_breaches_all,
        'total_incidents': total_incidents_all,
        'avg_mttr': avg_mttr,
        'lede_text': lede_text,
        'watch_item_text': watch_item_text,
        'target_sla_val': target_sla_val,
        'download_mode': download_mode,
    }
    return render(request, 'dashboard_print.html', context)

@login_required
def dashboard_excel(request):
    if not (request.user.is_admin or request.user.is_superuser or request.user.has_perm('api.view_databasedashboard')):
        messages.error(request, 'You do not have permission to export the Database Operations report.')
        return redirect('dashboard')

    period_info = _resolve_reporting_period(request.GET)
    reporting_month = period_info['reporting_month']
    start_date = period_info['start_date']
    end_date = period_info['end_date']
    period_display = period_info['period_display']
    month_str = f"{start_date.strftime('%Y-%m-%d')}_to_{end_date.strftime('%Y-%m-%d')}" if period_info['is_custom_period'] else reporting_month.strftime('%Y-%m')

    selected_db = request.GET.get('database_select', 'All Databases')
    if selected_db in ['MKInsight', 'Pentana']:
        selected_db = 'MS SQL Server'
    elif selected_db in ['CCIS', 'ODKX', 'ODK-X', 'ccisprod_db']:
        selected_db = 'PostgreSQL'
    dashboard_data, _ = _get_dashboard_data(reporting_month, start_date=start_date, end_date=end_date)
    database_detail = _get_database_detail(selected_db, reporting_month, dashboard_data, start_date=start_date, end_date=end_date)
    month_display = period_display

    scoped_data = [d for d in dashboard_data if d['database'] == selected_db] if (selected_db and selected_db != 'All Databases') else dashboard_data
    uptimes = []
    mttr_vals = []
    total_inc = 0
    total_breaches = 0
    compliant_count = 0
    for item in scoped_data:
        av = item.get('availability', '')
        if av and av != 'No Data':
            try:
                uptimes.append(float(av.replace('%', '')))
            except ValueError:
                pass
        if item.get('availability_status') == 'Meets SLA':
            compliant_count += 1
        if isinstance(item.get('total_incidents'), int):
            total_inc += item['total_incidents']
        if isinstance(item.get('sla_breach_count'), int):
            total_breaches += item['sla_breach_count']
        if isinstance(item.get('mttr_mins'), (int, float)):
            mttr_vals.append(item['mttr_mins'])

    avg_uptime_str = f"{round(sum(uptimes)/len(uptimes), 2)}%" if uptimes else "No Data"
    avg_mttr_str = f"{round(sum(mttr_vals)/len(mttr_vals), 1)} mins ({round((sum(mttr_vals)/len(mttr_vals))/60.0, 2)} hrs)" if mttr_vals else "0 mins"
    sla_comp_str = f"{compliant_count} / {len(scoped_data)} Engines Meeting SLA"
    auto_lede_text, watch_item_text, _ = _build_db_summary_narrative(
        dashboard_data, selected_db, period_display, start_date, end_date
    )

    user_display = request.user.get_full_name()
    if not user_display:
        user_display = request.user.username.replace('.', ' ').title()

    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter
        
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "DB Performance Summary"
        
        # Style Definitions
        font_title = Font(name='Segoe UI', size=14, bold=True, color='002569')
        font_section = Font(name='Segoe UI', size=11, bold=True, color='002569')
        font_header = Font(name='Segoe UI', size=10, bold=True, color='FFFFFF')
        font_body = Font(name='Segoe UI', size=10)
        font_bold = Font(name='Segoe UI', size=10, bold=True)
        font_meets = Font(name='Segoe UI', size=10, color='2E7D32', bold=True)
        font_below = Font(name='Segoe UI', size=10, color='C62828', bold=True)
        
        fill_header = PatternFill(start_color='002569', end_color='002569', fill_type='solid')
        fill_even = PatternFill(start_color='F4F7FC', end_color='F4F7FC', fill_type='solid')
        fill_kpi_label = PatternFill(start_color='EEF2F6', end_color='EEF2F6', fill_type='solid')
        fill_meets = PatternFill(start_color='E8F5E9', end_color='E8F5E9', fill_type='solid')
        fill_below = PatternFill(start_color='FFEBEE', end_color='FFEBEE', fill_type='solid')
        
        align_center = Alignment(horizontal='center', vertical='center')
        align_left = Alignment(horizontal='left', vertical='center')
        
        border_thin = Border(
            left=Side(style='thin', color='D1D7E0'),
            right=Side(style='thin', color='D1D7E0'),
            top=Side(style='thin', color='D1D7E0'),
            bottom=Side(style='thin', color='D1D7E0')
        )
        
        # Title Block
        ws.merge_cells('A1:N1')
        if selected_db and selected_db != 'All Databases':
            ws['A1'] = f"Database Operations & SLA Performance Report ({selected_db}) - {month_display}"
        else:
            ws['A1'] = f"Database Operations & SLA Performance Report (All Databases) - {month_display}"
        ws['A1'].font = font_title
        ws['A1'].alignment = align_left
        ws.row_dimensions[1].height = 28

        # Executive Summary Narrative
        ws.merge_cells('A2:N2')
        ws['A2'] = f"Executive Summary: {auto_lede_text}" + (f" | Watch Item: {watch_item_text}" if watch_item_text else "")
        ws['A2'].font = Font(name='Segoe UI', size=9.5, italic=True, color='334155')
        ws['A2'].alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
        ws.row_dimensions[2].height = 28

        ws.append([])
        row_num = 4

        # Section 1: Executive KPI Strip
        ws.cell(row=row_num, column=1, value="1. Executive KPI Summary").font = font_section
        ws.row_dimensions[row_num].height = 22
        row_num += 1

        kpi_rows = [
            ("Reporting Period", month_display, "Database Scope", selected_db),
            ("Average Uptime SLA", avg_uptime_str, "SLA Compliance", sla_comp_str),
            ("Total Incidents", total_inc, "SLA Breaches", total_breaches),
            ("Average MTTR", avg_mttr_str, "Target Availability SLA", ">= 99.95%"),
        ]
        for k1, v1, k2, v2 in kpi_rows:
            c_k1 = ws.cell(row=row_num, column=1, value=k1)
            c_v1 = ws.cell(row=row_num, column=2, value=v1)
            c_k2 = ws.cell(row=row_num, column=3, value=k2)
            c_v2 = ws.cell(row=row_num, column=4, value=v2)
            for c_lbl in (c_k1, c_k2):
                c_lbl.font = font_bold
                c_lbl.fill = fill_kpi_label
                c_lbl.alignment = align_left
                c_lbl.border = border_thin
            for c_val in (c_v1, c_v2):
                c_val.font = font_body
                c_val.alignment = align_center
                c_val.border = border_thin
            ws.row_dimensions[row_num].height = 20
            row_num += 1

        ws.append([])
        row_num += 1

        # Section 2: Database SLA & Operational Performance Summary
        ws.cell(row=row_num, column=1, value="2. Database SLA, Availability, Backup & Replication Performance").font = font_section
        ws.row_dimensions[row_num].height = 22
        row_num += 1

        headers = [
            "Database Engine", "Host / Workload", "Target SLA", "Actual Uptime", "SLA Status",
            "Planned Down (Hrs)", "Unplanned Down (Hrs)", "Total Incidents", "SLA Breaches",
            "MTTR (Mins)", "Backup Success %", "Restore Success %", "Replication Status"
        ]
        ws.append(headers)
        ws.row_dimensions[row_num].height = 24
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=row_num, column=col_num)
            cell.font = font_header
            cell.fill = fill_header
            cell.alignment = align_center
            cell.border = border_thin
        row_num += 1

        for item in scoped_data:
            db_name = item['database']
            host_lbl = 'nmsinfra / nmsebs (ERP)' if db_name == 'Oracle' else ('nickledbnew -> nickeldbdr (NMS360/DMT)' if db_name == 'MySQL' else ('ccisprod_db (CCIS / ODK-X)' if db_name == 'PostgreSQL' else 'Pentana (MKInsight Audit)'))
            target_sla = f">= {item.get('target_sla_val', 99.95)}%"
            row_data = [
                db_name,
                host_lbl,
                target_sla,
                item['availability'],
                item.get('availability_status', 'Meets SLA'),
                item['planned_downtime'],
                item['unplanned_downtime'],
                item['total_incidents'],
                item['sla_breach_count'],
                item['mttr_mins'],
                item['backup_success'],
                item['restore_success'],
                item['replication_status']
            ]
            ws.append(row_data)
            ws.row_dimensions[row_num].height = 20

            for col_num in range(1, len(headers) + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = font_body
                cell.border = border_thin
                if row_num % 2 == 0:
                    cell.fill = fill_even
                cell.alignment = align_left if col_num in (1, 2) else align_center
                if col_num == 5:
                    if str(cell.value) == 'Meets SLA':
                        cell.fill = fill_meets
                        cell.font = font_meets
                    elif str(cell.value) in ('Below SLA', 'Misses SLA'):
                        cell.fill = fill_below
                        cell.font = font_below
            row_num += 1

        ws.append([])
        row_num += 1

        # Section 3: Detailed Backup, DR & Storage Capacity Breakdown (for all scoped databases)
        ws.cell(row=row_num, column=1, value="3. Operational Backup Schedule, DR Readiness & Storage Capacity Breakdown").font = font_section
        ws.row_dimensions[row_num].height = 22
        row_num += 1

        cap_headers = [
            "Database Engine", "DB Size (GB)", "Available Free (GB)", "Disk Used %", "Tablespace Used %",
            "Last Full Backup", "Last Inc / WAL Backup", "Last DR / Restore Test",
            "Failed Backups", "Failed Restores", "Replication Lag"
        ]
        ws.append(cap_headers)
        ws.row_dimensions[row_num].height = 24
        for col_num in range(1, len(cap_headers) + 1):
            cell = ws.cell(row=row_num, column=col_num)
            cell.font = font_header
            cell.fill = fill_header
            cell.alignment = align_center
            cell.border = border_thin
        row_num += 1

        for item in scoped_data:
            db_name = item['database']
            det = _get_database_detail(db_name, reporting_month, dashboard_data, start_date=start_date, end_date=end_date)
            cur = det['current'] if det else {}
            db_size = f"{item['database_size_gb']} GB" if isinstance(item.get('database_size_gb'), (int, float)) else item.get('database_size_gb', 'No Data')
            avail_cap = f"{item['available_capacity_gb']} GB" if isinstance(item.get('available_capacity_gb'), (int, float)) else item.get('available_capacity_gb', 'No Data')
            disk_pct = f"{item['disk_used_percent']}%" if isinstance(item.get('disk_used_percent'), (int, float)) else item.get('disk_used_percent', 'No Data')
            ts_pct = f"{item['tablespace_used_percent']}%" if isinstance(item.get('tablespace_used_percent'), (int, float)) else item.get('tablespace_used_percent', 'No Data')

            cap_row = [
                db_name,
                db_size,
                avail_cap,
                disk_pct,
                ts_pct,
                cur.get('last_full', '—'),
                cur.get('last_inc', '—'),
                cur.get('last_dr', '—'),
                cur.get('failed_backups', 0),
                cur.get('failed_restores', 0),
                cur.get('replication_lag', '—'),
            ]
            ws.append(cap_row)
            ws.row_dimensions[row_num].height = 20
            for col_num in range(1, len(cap_headers) + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = font_body
                cell.border = border_thin
                if row_num % 2 == 0:
                    cell.fill = fill_even
                cell.alignment = align_left if col_num == 1 else align_center
            row_num += 1

        # Add Legend / Key below table
        ws.append([])
        row_num += 1
        legend_start = row_num
        
        ws.cell(row=legend_start, column=1, value="Database Key & Host Systems:").font = font_bold
        ws.cell(row=legend_start+1, column=1, value="• Oracle: nmsinfra.nms.go.ug (DB) & nmsebs.nms.go.ug (App) - Powers the core NMS ERP suite supporting finance, procurement, stores, and order management.").font = font_body
        ws.cell(row=legend_start+2, column=1, value="• MySQL: nickledbnew (replicated live to nickeldbdr) - Hosts vital collaboration and support systems including the NMS360 suite, IT ServiceDesk, DMT, and other in-house applications.").font = font_body
        ws.cell(row=legend_start+3, column=1, value="• MS SQL Server: Windows Server host - Hosts MKInsight, which runs Pentana Audit, the system used by internal auditors.").font = font_body
        ws.cell(row=legend_start+4, column=1, value="• PostgreSQL: ccisprod_db (PostGIS 17-3.5 on Docker Swarm) - Hosts the Cold Chain Information System (CCIS / ODK-X) national cold-chain equipment & telemetry platform.").font = font_body
        ws.cell(row=legend_start+5, column=1, value=f"Extracted by {user_display} on {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')} EAT").font = Font(name='Segoe UI', size=9, italic=True, color='64748B')
        
        # Adjust Column Widths
        import io
        for col_idx, col in enumerate(ws.columns, 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for cell in col:
                if cell.row in (1, 2) or cell.row >= legend_start:
                    continue
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter].width = max(max_len + 3, 14)
            
        filename_prefix = f"DB_Performance_Summary_{selected_db.replace(' ', '_')}_{month_str}" if selected_db and selected_db != 'All Databases' else f"DB_Performance_Summary_{month_str}"
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()
        response = HttpResponse(xlsx_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename_prefix}.xlsx"'
        response['Content-Length'] = str(len(xlsx_bytes))
        return response
        
    except Exception:
        import csv
        filename_prefix = f"DB_Performance_Summary_{selected_db.replace(' ', '_')}_{month_str}" if selected_db and selected_db != 'All Databases' else f"DB_Performance_Summary_{month_str}"
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename_prefix}.csv"'
        writer = csv.writer(response)
        if selected_db and selected_db != 'All Databases':
            writer.writerow([f"Summary of Database Performance for {selected_db} - {month_display}"])
        else:
            writer.writerow([f"Summary of Database Performance - {month_display}"])
        writer.writerow([])
        
        if selected_db == 'All Databases':
            writer.writerow([
                "Database", "SLA Uptime", "Planned Downtime (Hrs)", "Unplanned Downtime (Hrs)",
                "Total Incidents", "SLA Breaches", "MTTR (Mins)", 
                "Backup Success %", "Restore Success %", "Replication Status"
            ])
            for item in dashboard_data:
                writer.writerow([
                    item['database'],
                    item['availability'],
                    item['planned_downtime'],
                    item['unplanned_downtime'],
                    item['total_incidents'],
                    item['sla_breach_count'],
                    item['mttr_mins'],
                    item['backup_success'],
                    item['restore_success'],
                    item['replication_status']
                ])
                
        if database_detail:
            if selected_db == 'All Databases':
                writer.writerow([])
                writer.writerow([])
            writer.writerow([f"Database Detail - {database_detail['database']}"])
            writer.writerow([])
            
            detail_headers = [
                "Type", "Overall Uptime", "Planned Downtime", "Unplanned Downtime",
                "Incidents", "SLA Breaches", "MTTR (Mins)", "Backup Success %",
                "Restore Success %", "Replication Status", "Last Full", "Last Inc",
                "Last DR Test", "Failed Backups", "Failed Restores", "Replication Lag"
            ]
            writer.writerow(detail_headers)
            
            current = database_detail['current']
            writer.writerow([
                "Current",
                current['availability'],
                f"{current['planned_downtime']} hrs" if current['planned_downtime'] != 'No Data' else 'No Data',
                f"{current['unplanned_downtime']} hrs" if current['unplanned_downtime'] != 'No Data' else 'No Data',
                current['total_incidents'],
                current['sla_breach_count'],
                f"{current['mttr_mins']} mins" if current['mttr_mins'] != 'No Data' else 'No Data',
                current['backup_success'],
                current['restore_success'],
                current['replication_status'],
                current['last_full'],
                current['last_inc'],
                current['last_dr'],
                current['failed_backups'],
                current['failed_restores'],
                current['replication_lag']
            ])
            
            status = database_detail['status']
            writer.writerow([
                "Status",
                status['availability'],
                status['planned_downtime'],
                status['unplanned_downtime'],
                status['total_incidents'],
                "—",
                status['mttr_mins'],
                status['backup_success'],
                status['restore_success'],
                status['replication_status'],
                status['last_full'],
                status['last_inc'],
                status['last_dr'],
                status['failed_backups'],
                status['failed_restores'],
                status['replication_lag']
            ])
            
        writer.writerow([])
        writer.writerow(["Database Key & Host Systems:"])
        writer.writerow(["Oracle: nmsinfra.nms.go.ug (DB) & nmsebs.nms.go.ug (App) - Powers the core NMS ERP suite supporting finance, procurement, stores, and order management."])
        writer.writerow(["MySQL: nickledbnew (replicated live to nickeldbdr) - Hosts vital collaboration and support systems including the NMS360 suite, IT ServiceDesk, DMT, and other in-house applications."])
        writer.writerow(["MS SQL Server: Windows Server host - Hosts MKInsight, which runs Pentana Audit, the system used by internal auditors."])
        writer.writerow(["PostgreSQL: ccisprod_db (PostGIS 17-3.5 on Docker Swarm) - Hosts the Cold Chain Information System (CCIS / ODK-X) national cold-chain equipment & telemetry platform."])
        return response

@login_required
def incident_list(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db_incident = is_admin_or_super or request.user.has_perm('api.view_databaseincident')
    can_view_infra_incident = is_admin_or_super or request.user.has_perm('api.view_infrastructureincident')
    can_view_all_incidents = is_admin_or_super or (can_view_db_incident and can_view_infra_incident)

    if not can_view_db_incident and not can_view_infra_incident:
        messages.error(request, 'You do not have permission to view incident records.')
        return redirect('dashboard')
        
    from django.db.models import Sum, Q, Case, When, Value, IntegerField
    
    base_qs = IncidentRegister.objects.prefetch_related('change_logs', 'change_logs__changed_by').all().annotate(
        priority_order=Case(
            When(status__in=['Open', 'In Progress'], then=Value(0)),
            default=Value(1),
            output_field=IntegerField()
        )
    ).order_by('priority_order', '-date', '-start')
    
    # Tabs: 'all', 'database', 'infrastructure' with granular permissions enforcement
    requested_tab = request.GET.get('tab', '').lower()
    if requested_tab == 'infrastructure':
        if not can_view_infra_incident:
            messages.warning(request, 'You do not have permission to view Infrastructure Incidents.')
            return redirect('/incidents/?tab=database')
        current_tab = 'infrastructure'
    elif requested_tab == 'database':
        if not can_view_db_incident:
            messages.warning(request, 'You do not have permission to view Database Incidents.')
            return redirect('/incidents/?tab=infrastructure')
        current_tab = 'database'
    elif requested_tab == 'all':
        if not can_view_all_incidents:
            current_tab = 'database' if can_view_db_incident else 'infrastructure'
        else:
            current_tab = 'all'
    else:
        if can_view_all_incidents:
            current_tab = 'all'
        elif can_view_db_incident:
            current_tab = 'database'
        else:
            current_tab = 'infrastructure'

    # Target filter: single db or single node
    current_target = request.GET.get('target', '').strip()
    if not current_target and request.GET.get('database'):
        current_target = request.GET.get('database').strip()
        
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')

    # Tab counts for headers
    total_all_count = IncidentRegister.objects.count()
    total_db_count = IncidentRegister.objects.filter(
        Q(category='Database') | Q(database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'])
    ).exclude(category='Infrastructure').count()
    total_infra_count = IncidentRegister.objects.filter(
        Q(category='Infrastructure') | Q(database='Infrastructure') | Q(node_name='OLKVM')
    ).count()

    queryset = base_qs

    # 1. Filter by category tab and normalize cross-tab target filters
    if current_tab == 'database':
        if current_target and current_target not in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            current_target = ''
        queryset = queryset.filter(
            Q(category='Database') | Q(database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'])
        ).exclude(category='Infrastructure')
    elif current_tab == 'infrastructure':
        if current_target in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            current_target = ''
        queryset = queryset.filter(
            Q(category='Infrastructure') | Q(database='Infrastructure') | Q(node_name='OLKVM')
        )

    # 2. Filter by single target (specific DB or specific Node)
    if current_target:
        if current_target in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            queryset = queryset.filter(database=current_target)
        elif current_target == 'Infrastructure':
            queryset = queryset.filter(Q(category='Infrastructure') | Q(database='Infrastructure'))
        elif current_target == 'OLKVM' or current_target in ['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM Cluster']:
            queryset = queryset.filter(
                Q(node_name__iexact='OLKVM') |
                Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug']) |
                Q(system__icontains='olkvm') |
                Q(system__icontains='nmsinfra') |
                Q(system__icontains='nmsebs')
            )
        else:
            queryset = queryset.filter(
                Q(node_name__icontains=current_target) | 
                Q(system__icontains=current_target) |
                Q(database__icontains=current_target)
            )

    if start_date:
        queryset = queryset.filter(date__gte=start_date)
    if end_date:
        queryset = queryset.filter(date__lte=end_date)
        
    paginator = Paginator(queryset, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Calculate KPIs based on the filtered queryset
    kpi_active_outages = queryset.filter(status__in=['Open', 'In Progress']).count()
    kpi_resolved_count = queryset.filter(status__in=['Resolved', 'Closed']).count()
    
    # Exclude intermittent network alerts under 5 minutes (< 0.0833h)
    kpi_downtime_hours = queryset.filter(planned=False, duration_hrs__gte=0.0833).aggregate(total=Sum('duration_hrs'))['total'] or 0.0
    kpi_downtime_hours = round(float(kpi_downtime_hours), 1)

    node_choices = [
        ('OLKVM', 'OLKVM (Oracle DB & EBS)'),
        ('pvenode1', 'Proxmox — pvenode1 (tomcatvm)'),
        ('pvenode2', 'Proxmox — pvenode2 (jumphost & monitoring)'),
        ('pvenode3', 'Proxmox — pvenode3 (databasevm / Pentana)'),
        ('Proxmox', 'Proxmox Cluster (General)'),
    ]

    can_add_incident = (
        is_admin_or_super or 
        (can_view_db_incident and request.user.has_perm('api.add_databaseincident')) or
        (can_view_infra_incident and request.user.has_perm('api.add_infrastructureincident'))
    )

    return render(request, 'incidents/list.html', {
        'page_obj': page_obj, 
        'is_admin': request.user.is_admin,
        'can_view_all_incidents': can_view_all_incidents,
        'can_view_db_incident': can_view_db_incident,
        'can_view_infra_incident': can_view_infra_incident,
        'can_add_incident': can_add_incident,
        'current_tab': current_tab,
        'current_target': current_target,
        'current_db': current_target,
        'start_date': start_date,
        'end_date': end_date,
        'total_all_count': total_all_count,
        'total_db_count': total_db_count,
        'total_infra_count': total_infra_count,
        'kpi_active_outages': kpi_active_outages,
        'kpi_resolved_count': kpi_resolved_count,
        'kpi_downtime_hours': kpi_downtime_hours,
        'node_choices': node_choices,
    })

@login_required
def incident_create(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_add_db = is_admin_or_super or request.user.has_perm('api.add_databaseincident')
    can_add_infra = is_admin_or_super or request.user.has_perm('api.add_infrastructureincident')

    if not can_add_db and not can_add_infra:
        messages.error(request, 'You do not have permission to create incident records.')
        return redirect('incident_list')
        
    if request.method == 'POST':
        form = IncidentRegisterForm(request.POST, can_add_db=can_add_db, can_add_infra=can_add_infra)
        if form.is_valid():
            incident = form.save(commit=False)
            if incident.category == 'Infrastructure' and not can_add_infra:
                messages.error(request, 'You do not have permission to create Infrastructure Incidents.')
                return render(request, 'incidents/form.html', {'form': form, 'title': 'Create Incident', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})
            if incident.category == 'Database' and not can_add_db:
                messages.error(request, 'You do not have permission to create Database Incidents.')
                return render(request, 'incidents/form.html', {'form': form, 'title': 'Create Incident', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})

            incident.created_by = request.user
            incident.save()
            action_text = 'Created'
            if incident.assigned_to:
                action_text += f' and assigned to {incident.assigned_to}'
                
            IncidentChangeLog.objects.create(
                incident=incident,
                changed_by=request.user,
                action=action_text,
                new_status=incident.status,
                assigned_to=incident.assigned_to,
                comment=form.cleaned_data.get('change_comment', '')
            )
            messages.success(request, f'Incident {incident.ticket} created successfully.')
            redirect_tab = 'infrastructure' if incident.category == 'Infrastructure' else 'database'
            return redirect(f'/incidents/?tab={redirect_tab}')
        else:
            messages.error(request, 'Failed to save incident. Please review the highlighted errors below.')
    else:
        form = IncidentRegisterForm(can_add_db=can_add_db, can_add_infra=can_add_infra)
    return render(request, 'incidents/form.html', {'form': form, 'title': 'Create Incident', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})

@login_required
def incident_edit(request, pk):
    incident = get_object_or_404(IncidentRegister, pk=pk)

    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db = is_admin_or_super or request.user.has_perm('api.view_databaseincident')
    can_view_infra = is_admin_or_super or request.user.has_perm('api.view_infrastructureincident')

    if (incident.category == 'Database' and not can_view_db) or (incident.category == 'Infrastructure' and not can_view_infra):
        messages.error(request, 'You do not have permission to view or edit this incident.')
        return redirect('incident_list')
    
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        (incident.category == 'Database' and request.user.has_perm('api.change_databaseincident')) or
        (incident.category == 'Infrastructure' and request.user.has_perm('api.change_infrastructureincident'))
    )
    is_creator_within_time = (incident.created_by == request.user) and ((timezone.now() - incident.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You can only edit your own records within 5 minutes of creation.')
        return redirect('incident_list')
    
    if request.method == 'POST':
        old_status = incident.status
        old_assigned = incident.assigned_to
        
        form = IncidentRegisterForm(request.POST, instance=incident, can_add_db=can_view_db, can_add_infra=can_view_infra)
        if form.is_valid():
            incident = form.save()
            
            new_status = incident.status
            new_assigned = incident.assigned_to
            comment = form.cleaned_data.get('change_comment', '')
            
            if old_status != new_status or old_assigned != new_assigned or comment:
                action_parts = []
                if old_status != new_status:
                    action_parts.append(f"Status changed from {old_status} to {new_status}")
                if old_assigned != new_assigned:
                    if old_assigned:
                        action_parts.append(f"Escalated to {new_assigned}")
                    else:
                        action_parts.append(f"Assigned to {new_assigned}")
                
                action = " | ".join(action_parts) if action_parts else "Update Logged"
                
                IncidentChangeLog.objects.create(
                    incident=incident,
                    changed_by=request.user,
                    action=action,
                    old_status=old_status,
                    new_status=new_status,
                    assigned_to=new_assigned,
                    comment=comment
                )
            
            messages.success(request, 'Incident updated successfully.')
            return redirect('incident_list')
    else:
        form = IncidentRegisterForm(instance=incident, can_add_db=can_view_db, can_add_infra=can_view_infra)
    
    return render(request, 'incidents/form.html', {
        'form': form, 
        'title': 'Edit Incident',
        'can_edit': True,
        'incident': incident,
        'change_logs': incident.change_logs.all(),
        'can_add_db': can_view_db,
        'can_add_infra': can_view_infra
    })


@login_required
@require_POST
def incident_reclassify_maintenance(request, pk):
    incident = get_object_or_404(IncidentRegister, pk=pk)
    
    can_reclassify = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        (incident.category == 'Database' and (request.user.has_perm('api.change_databaseincident') or request.user.has_perm('api.add_databasemaintenance'))) or
        (incident.category == 'Infrastructure' and (request.user.has_perm('api.change_infrastructureincident') or request.user.has_perm('api.add_infrastructuremaintenance'))) or
        (incident.created_by == request.user)
    )
    if not can_reclassify:
        messages.error(request, 'You do not have permission to reclassify this incident.')
        return redirect(request.META.get('HTTP_REFERER', 'incident_list'))

    ticket_ref = incident.ticket
    maint_date = incident.start.date() if incident.start else incident.date
    maint_start = incident.start if incident.start else timezone.now()
    maint_end = incident.end if incident.end else maint_start

    # Create/update the MaintenanceRegister entry with a standardized Change ID
    from .models import generate_change_id
    existing_maint = MaintenanceRegister.objects.filter(
        activity__icontains=f"Transferred from Incident {ticket_ref}"
    ).first() or MaintenanceRegister.objects.filter(change_id=ticket_ref).first()

    maint_defaults = {
        'database': incident.database,
        'category': incident.category,
        'node_name': incident.node_name,
        'system': incident.system,
        'date': maint_date,
        'activity': f"Scheduled Maintenance (Transferred from Incident {ticket_ref}): {incident.root_cause or 'Approved RFC'}",
        'start': maint_start,
        'end': maint_end,
        'risk': 'Medium',
        'rollback_plan': 'Awaiting DBA input.',
        'approved_by': '',
        'success': True if incident.status in ['Resolved', 'Closed'] else False,
        'created_by': request.user
    }
    if existing_maint:
        for k, v in maint_defaults.items():
            setattr(existing_maint, k, v)
        existing_maint.save()
        maint = existing_maint
    else:
        maint = MaintenanceRegister.objects.create(
            change_id=generate_change_id(category=incident.category, dt=maint_start),
            **maint_defaults
        )

    MaintenanceChangeLog.objects.create(
        maintenance=maint,
        changed_by=request.user,
        action='Transferred from Incident Register',
        comment=f"Reclassified and transferred from Incident {ticket_ref} by {request.user.username}."
    )

    # Re-point any staged alert records
    IncidentStaging.objects.filter(incident_record=incident).update(
        status='Promoted to Maintenance',
        maintenance_record=maint,
        incident_record=None,
        processed_at=timezone.now()
    )

    # Cleanly remove the incident record so it never duplicates across registers
    IncidentChangeLog.objects.filter(incident=incident).delete()
    incident.delete()

    messages.success(request, f"Incident {ticket_ref} successfully reclassified and moved to the Maintenance Register as {maint.change_id}. It no longer appears under Incidents or penalizes SLA availability.")
    return redirect('maintenance_list')


@login_required
@require_POST
def incident_reclassify_unplanned(request, pk):
    incident = get_object_or_404(IncidentRegister, pk=pk)
    
    can_reclassify = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        (incident.category == 'Database' and (request.user.has_perm('api.change_databaseincident') or request.user.has_perm('api.add_databasemaintenance'))) or
        (incident.category == 'Infrastructure' and (request.user.has_perm('api.change_infrastructureincident') or request.user.has_perm('api.add_infrastructuremaintenance'))) or
        (incident.created_by == request.user)
    )
    if not can_reclassify:
        messages.error(request, 'You do not have permission to reclassify this incident.')
        return redirect(request.META.get('HTTP_REFERER', 'incident_list'))

    if not incident.planned:
        messages.info(request, f"Incident {incident.ticket} is already an unplanned incident.")
        return redirect(request.META.get('HTTP_REFERER', 'incident_list'))

    incident.planned = False
    incident.save()  # Automatically removes linked MaintenanceRegister entry via IncidentRegister.save()

    IncidentChangeLog.objects.create(
        incident=incident,
        changed_by=request.user,
        action='Reclassified as Unplanned Incident',
        new_status=incident.status,
        comment='Reclassified back to an unplanned incident.'
    )

    messages.warning(request, f"Incident {incident.ticket} reverted to Unplanned Incident. It will now count towards SLA availability metrics.")
    return redirect(request.META.get('HTTP_REFERER', 'incident_list'))


@login_required
def replication_list(request):
    if not (request.user.is_admin or request.user.has_perm('api.view_replicationmonitor')):
        messages.error(request, 'You do not have permission to view replication records.')
        return redirect('dashboard')
    from django.db.models import Case, When, Value, IntegerField
    queryset = ReplicationMonitor.objects.all().annotate(
        priority_order=Case(
            When(status='Failed', then=Value(0)),
            When(status='Warning', then=Value(1)),
            default=Value(2),
            output_field=IntegerField()
        )
    ).order_by('priority_order', '-date', '-created_at')
    
    current_db = request.GET.get('database', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    
    if current_db:
        queryset = queryset.filter(database=current_db)
        
    try:
        if start_date:
            parsed_start = datetime.strptime(start_date, '%Y-%m-%d').date()
            queryset = queryset.filter(date__gte=parsed_start)
        if end_date:
            parsed_end = datetime.strptime(end_date, '%Y-%m-%d').date()
            queryset = queryset.filter(date__lte=parsed_end)
    except ValueError:
        pass
        
    paginator = Paginator(queryset, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Calculate KPIs based on filtered scope/dates
    kpi_queryset = ReplicationMonitor.objects.all()
    if current_db:
        kpi_queryset = kpi_queryset.filter(database=current_db)
    if start_date:
        kpi_queryset = kpi_queryset.filter(date__gte=start_date)
    if end_date:
        kpi_queryset = kpi_queryset.filter(date__lte=end_date)
        
    total_checks = kpi_queryset.count()
    healthy_checks = kpi_queryset.filter(status='Healthy').count()
    kpi_replication_health_rate = f"{round((healthy_checks / total_checks) * 100, 1)}%" if total_checks > 0 else 'No Data'
    kpi_replication_failed_count = kpi_queryset.filter(status='Failed').count()
    
    lag_queryset = kpi_queryset.filter(seconds_behind__isnull=False)
    kpi_max_lag = lag_queryset.order_by('-seconds_behind').first().seconds_behind if lag_queryset.exists() else 0
    
    return render(request, 'replication/list.html', {
        'page_obj': page_obj, 
        'is_admin': request.user.is_admin,
        'current_db': current_db,
        'start_date': start_date,
        'end_date': end_date,
        'kpi_replication_health_rate': kpi_replication_health_rate,
        'kpi_replication_failed_count': kpi_replication_failed_count,
        'kpi_max_lag': kpi_max_lag
    })

@login_required
def replication_create(request):
    if not (request.user.is_admin or request.user.has_perm('api.add_replicationmonitor')):
        messages.error(request, 'You do not have permission to create replication records.')
        return redirect('replication_list')

    if request.method == 'POST':
        form = ReplicationMonitorForm(request.POST)
        if form.is_valid():
            replication = form.save(commit=False)
            replication.created_by = request.user
            replication.save()
            messages.success(request, 'Replication record created successfully.')
            return redirect('replication_list')
    else:
        form = ReplicationMonitorForm()
    return render(request, 'replication/form.html', {'form': form, 'title': 'Create Replication Record'})

@login_required
def replication_edit(request, pk):
    replication = get_object_or_404(ReplicationMonitor, pk=pk)
    
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        request.user.has_perm('api.change_replicationmonitor')
    )
    is_creator_within_time = (replication.created_by == request.user) and ((timezone.now() - replication.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You can only edit your own records within 5 minutes of creation.')
        return redirect('replication_list')
    
    if request.method == 'POST':
        form = ReplicationMonitorForm(request.POST, instance=replication)
        if form.is_valid():
            form.save()
            messages.success(request, 'Replication record updated successfully.')
            return redirect('replication_list')
    else:
        form = ReplicationMonitorForm(instance=replication)
    
    return render(request, 'replication/form.html', {
        'form': form, 
        'title': 'Edit Replication Record',
        'can_edit': True,
        'replication': replication
    })

@login_required
def backup_list(request):
    if not (request.user.is_admin or request.user.has_perm('api.view_backuprecovery')):
        messages.error(request, 'You do not have permission to view backup records.')
        return redirect('dashboard')
    queryset = BackupRecovery.objects.all().order_by('-date', '-created_at')
    
    current_db = request.GET.get('database', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    if current_db:
        queryset = queryset.filter(database=current_db)
    if start_date:
        queryset = queryset.filter(date__gte=start_date)
    if end_date:
        queryset = queryset.filter(date__lte=end_date)
        
    paginator = Paginator(queryset, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Calculate KPIs based on filtered scope/dates
    kpi_queryset = BackupRecovery.objects.all()
    if current_db:
        kpi_queryset = kpi_queryset.filter(database=current_db)
    if start_date:
        kpi_queryset = kpi_queryset.filter(date__gte=start_date)
    if end_date:
        kpi_queryset = kpi_queryset.filter(date__lte=end_date)
        
    total_backups = kpi_queryset.filter(record_type='Backup').count()
    success_backups = kpi_queryset.filter(record_type='Backup', outcome='Success').count()
    kpi_backup_success_rate = f"{round((success_backups / total_backups) * 100, 1)}%" if total_backups > 0 else 'No Data'
    kpi_backup_failed_count = kpi_queryset.filter(record_type='Backup', outcome='Failed').count()
    kpi_restore_count = kpi_queryset.filter(record_type='Recovery').count()
    
    return render(request, 'backups/list.html', {
        'page_obj': page_obj, 
        'is_admin': request.user.is_admin,
        'current_db': current_db,
        'start_date': start_date,
        'end_date': end_date,
        'kpi_backup_success_rate': kpi_backup_success_rate,
        'kpi_backup_failed_count': kpi_backup_failed_count,
        'kpi_restore_count': kpi_restore_count
    })

@login_required
def backup_create(request):
    if not (request.user.is_admin or request.user.has_perm('api.add_backuprecovery')):
        messages.error(request, 'You do not have permission to create backup records.')
        return redirect('backup_list')

    if request.method == 'POST':
        form = BackupRecoveryForm(request.POST)
        if form.is_valid():
            backup = form.save(commit=False)
            backup.created_by = request.user
            backup.save()
            messages.success(request, 'Backup record created successfully.')
            return redirect('backup_list')
    else:
        form = BackupRecoveryForm()
    return render(request, 'backups/form.html', {'form': form, 'title': 'Create Backup Record', 'can_edit': True})

@login_required
def backup_edit(request, pk):
    backup = get_object_or_404(BackupRecovery, pk=pk)
    
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        request.user.has_perm('api.change_backuprecovery')
    )
    is_creator_within_time = (backup.created_by == request.user) and ((timezone.now() - backup.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You do not have permission to edit this backup record.')
        return redirect('backup_list')
    
    if request.method == 'POST':
        form = BackupRecoveryForm(request.POST, instance=backup)
        if form.is_valid():
            form.save()
            messages.success(request, 'Backup record updated successfully.')
            return redirect('backup_list')
    else:
        form = BackupRecoveryForm(instance=backup)
    
    return render(request, 'backups/form.html', {
        'form': form, 
        'title': 'Edit Backup Record',
        'can_edit': True,
        'backup': backup
    })

@login_required
@require_POST
def server_health_sync_prometheus(request):
    if not (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.add_infrastructureserverhealth')
    ):
        messages.error(request, 'You do not have permission to sync Prometheus node metrics.')
        return redirect('server_health_list')

    prom_url = request.POST.get('prometheus_url', '').strip() or None
    from etl.services.rest_client import sync_all_nodes_from_prometheus, PROMETHEUS_URL
    synced, errors = sync_all_nodes_from_prometheus(prometheus_url=prom_url)

    if synced and not errors:
        messages.success(
            request,
            f"Successfully synced live Prometheus metrics for {', '.join(f'{r.server} ({r.node_name})' for r in synced)}."
        )
    elif synced and errors:
        messages.warning(
            request,
            f"Synced {', '.join(r.server for r in synced)}, but encountered errors on: {'; '.join(errors)}"
        )
    else:
        target_url = prom_url or PROMETHEUS_URL
        messages.error(
            request,
            f"Could not reach Prometheus API at {target_url}. Verify PROMETHEUS_URL or push via prometheus_node_agent.py. ({'; '.join(errors)})"
        )
    return redirect('server_health_list')


def _get_guest_vm_fleet_summary(selected_node='All Nodes', target_month_dt=None, selected_vm=None, include_ccis=False, start_date=None, end_date=None):
    """
    Summarizes Guest Virtual Machine health across the hypervisor fleet
    (OLKVM and Proxmox) into a consolidated single-pane-of-glass status matrix.
    Inherits parent host hypervisor unplanned outages and factors in direct VM incidents.
    """
    from django.db.models import Q
    today_dt = timezone.now().date()
    target_date = target_month_dt if target_month_dt else today_dt
    if start_date is not None and end_date is not None:
        start_of_month = start_date
        next_month = end_date + timedelta(days=1)
        total_month_hours = max(24.0, ((end_date - start_date).days + 1) * 24.0)
    else:
        start_of_month = target_date.replace(day=1)
        if target_date.month == 12:
            next_month = target_date.replace(year=target_date.year + 1, month=1, day=1)
        else:
            next_month = target_date.replace(month=target_date.month + 1, day=1)
        total_month_hours = (next_month - start_of_month).total_seconds() / 3600.0

    period_start_dt = timezone.make_aware(datetime.combine(start_of_month, datetime.min.time()))
    period_end_dt = timezone.make_aware(datetime.combine(next_month - timedelta(days=1), datetime.max.time()))
    month_inc_filter = Q(date__gte=start_of_month, date__lt=next_month) | Q(start__gte=period_start_dt, start__lte=period_end_dt) | Q(start__lt=period_start_dt, end__gte=period_start_dt) | Q(start__lt=period_start_dt, end__isnull=True)
    now_dt = timezone.now()

    canonical_vms = [
        {
            'vm_key': 'nmsinfra',
            'display_name': 'nmsinfra.nms.go.ug',
            'short_name': 'nmsinfra',
            'host_node': 'OLKVM Host Cluster',
            'parent_node_key': 'OLKVM',
            'cluster': 'OLKVM',
            'role': 'Oracle ERP Database (Production)',
            'database': 'Oracle',
            'ip_address': '192.168.30.26',
            'vmid': 'N/A (OLKVM)',
            'filter_q': Q(server__iexact='nmsinfra.nms.go.ug') | Q(server__iexact='nmsinfra'),
            'default_cores': 64,
            'default_ram_gb': 315.74,
        },
        {
            'vm_key': 'nmsebs',
            'display_name': 'nmsebs.nms.go.ug',
            'short_name': 'nmsebs',
            'host_node': 'OLKVM Host Cluster',
            'parent_node_key': 'OLKVM',
            'cluster': 'OLKVM',
            'role': 'Oracle EBS Applications (Production)',
            'database': '—',
            'ip_address': '192.168.30.25',
            'vmid': 'N/A (OLKVM)',
            'filter_q': Q(server__iexact='nmsebs.nms.go.ug') | Q(server__iexact='nmsebs'),
            'default_cores': 16,
            'default_ram_gb': 62.51,
        },
        {
            'vm_key': 'databasevm',
            'display_name': 'databasevm (nickledbnew)',
            'short_name': 'databasevm',
            'host_node': 'pvenode3',
            'parent_node_key': 'pvenode3',
            'cluster': 'Proxmox',
            'role': 'MySQL Database / Pentana Audit Server',
            'database': 'MySQL & MS SQL Server',
            'ip_address': '10.10.17.34',
            'vmid': 'qemu/103',
            'filter_q': Q(server__iexact='nickledbnew'),
            'pve_vm_q': Q(server__iexact='databasevm'),
            'fallback_host_q': Q(server__iexact='pvenode3'),
            'default_cores': 32,
            'default_ram_gb': 66.0,
        },
        {
            'vm_key': 'tomcatvm',
            'display_name': 'tomcatvm',
            'short_name': 'tomcatvm',
            'host_node': 'pvenode1',
            'parent_node_key': 'pvenode1',
            'cluster': 'Proxmox',
            'role': 'Internal Web Applications & Services',
            'database': '—',
            'ip_address': '10.10.17.34',
            'vmid': 'qemu/102',
            'filter_q': Q(server__iexact='tomcatvm'),
            'fallback_host_q': Q(server__iexact='pvenode1'),
            'default_cores': 32,
            'default_ram_gb': 66.0,
        },
        {
            'vm_key': 'jumphostvm',
            'display_name': 'jumphostvm',
            'short_name': 'jumphostvm',
            'host_node': 'pvenode2',
            'parent_node_key': 'pvenode2',
            'cluster': 'Proxmox',
            'role': 'Secure Bastion & Gateway Access',
            'database': '—',
            'ip_address': '10.10.17.34',
            'vmid': 'qemu/100',
            'filter_q': Q(server__iexact='jumphostvm'),
            'fallback_host_q': Q(server__iexact='pvenode2'),
            'default_cores': 2,
            'default_ram_gb': 3.0,
        },
        {
            'vm_key': 'monitoringvm',
            'display_name': 'monitoringvm',
            'short_name': 'monitoringvm',
            'host_node': 'pvenode2',
            'parent_node_key': 'pvenode2',
            'cluster': 'Proxmox',
            'role': 'Prometheus, Grafana & Ops Telemetry',
            'database': '—',
            'ip_address': '10.10.17.34',
            'vmid': 'qemu/101',
            'filter_q': Q(server__iexact='monitoringvm'),
            'fallback_host_q': Q(server__iexact='pvenode2'),
            'default_cores': 12,
            'default_ram_gb': 17.0,
        },
        {
            'vm_key': 'nickledbdr',
            'display_name': 'nickledbdr',
            'short_name': 'nickledbdr',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'MySQL DR Replica Server',
            'database': 'MySQL',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/105',
            'filter_q': Q(server__iexact='nickledbdr'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 4,
            'default_ram_gb': 16.0,
        },
        {
            'vm_key': 'nickledbdrclone',
            'display_name': 'nickledbdrclone',
            'short_name': 'nickledbdrclone',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'MySQL DR Clone / Test Node',
            'database': 'MySQL',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/106',
            'filter_q': Q(server__iexact='nickledbdrclone'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 4,
            'default_ram_gb': 16.0,
        },
        {
            'vm_key': 'nicklemysql',
            'display_name': 'nicklemysql',
            'short_name': 'nicklemysql',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'MySQL DR Instance',
            'database': 'MySQL',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/107',
            'filter_q': Q(server__iexact='nicklemysql'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 4,
            'default_ram_gb': 16.0,
        },
        {
            'vm_key': 'ebstest',
            'display_name': 'ebstest',
            'short_name': 'ebstest',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'Oracle EBS Test / DR Instance',
            'database': 'Oracle',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/101',
            'filter_q': Q(server__iexact='ebstest'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 8,
            'default_ram_gb': 32.0,
        },
        {
            'vm_key': 'pbs',
            'display_name': 'PBS',
            'short_name': 'PBS',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'Proxmox Backup Server (DR)',
            'database': '—',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/100',
            'filter_q': Q(server__iexact='PBS'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 32,
            'default_ram_gb': 64.0,
        },
        {
            'vm_key': 'freepbx',
            'display_name': 'FREEPBX',
            'short_name': 'FREEPBX',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'DR Telephony / FreePBX (Standby)',
            'database': '—',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/102',
            'filter_q': Q(server__iexact='FREEPBX'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 4,
            'default_ram_gb': 8.0,
        },
        {
            'vm_key': 'test-odkx',
            'display_name': 'test-odkx',
            'short_name': 'test-odkx',
            'host_node': 'nmspvedr01',
            'parent_node_key': 'nmspvedr01',
            'cluster': 'Proxmox DR',
            'role': 'ODK-X DR Test Server (Standby)',
            'database': '—',
            'ip_address': '192.168.81.51',
            'vmid': 'qemu/103',
            'filter_q': Q(server__iexact='test-odkx'),
            'fallback_host_q': Q(server__iexact='nmspvedr01'),
            'default_cores': 2,
            'default_ram_gb': 16.0,
        },
    ]

    def _safe_sh_first(q_obj, prefer_prometheus=False):
        for use_defer in (False, True):
            try:
                base_qs = ServerHealth.objects.defer('max_connections') if use_defer else ServerHealth.objects
                # First try exact selected window [start_of_month, next_month), then <= window end (never future dates)
                for win_qs in (
                    base_qs.filter(q_obj, date__gte=start_of_month, date__lt=next_month),
                    base_qs.filter(q_obj, date__lt=next_month),
                ):
                    if prefer_prometheus:
                        prom = win_qs.filter(entered_by='Prometheus').order_by('-date', '-updated_at', '-id').first()
                        if prom:
                            return prom
                    rec_found = win_qs.order_by('-date', '-updated_at', '-id').first()
                    if rec_found:
                        return rec_found
                return None
            except Exception:
                continue
        return None

    fleet_vms = []
    seen_canonical_servers = set()
    for defn in canonical_vms:
        rec = _safe_sh_first(defn['filter_q'], prefer_prometheus=(defn['vm_key'] != 'databasevm'))
        pve_vm_rec = _safe_sh_first(defn['pve_vm_q'], prefer_prometheus=True) if defn.get('pve_vm_q') else None
        is_fallback = False
        if not rec and defn.get('fallback_host_q'):
            rec = _safe_sh_first(defn['fallback_host_q'], prefer_prometheus=True)
            is_fallback = True

        # Determine any unplanned outages affecting this VM directly or via its active host hypervisor.
        # Overlap unioning ensures simultaneous host + VM outage intervals are never double-counted (Q-006).
        parent_k = defn.get('parent_node_key', '')
        if rec and rec.node_name and rec.node_name.strip().lower().startswith('pvenode'):
            parent_k = rec.node_name.strip()
        short_k = defn.get('short_name', '')

        if parent_k == 'OLKVM':
            vm_inc_q = (
                Q(node_name__iexact='OLKVM') |
                Q(node_name__iexact='OLKVM Cluster') |
                Q(node_name__icontains=short_k) |
                Q(system__icontains='olkvm') |
                Q(system__icontains=short_k)
            )
            if short_k == 'nmsinfra':
                vm_inc_q = vm_inc_q | (Q(database__iexact='Oracle') & Q(category__iexact='Database'))
        else:
            vm_inc_q = (
                Q(node_name__iexact=parent_k) |
                Q(node_name__iexact='Proxmox') |
                Q(node_name__iexact='Proxmox Cluster') |
                Q(node_name__icontains=short_k) |
                Q(system__icontains=short_k)
            )

        vm_inc_qs = IncidentRegister.objects.filter(month_inc_filter, planned=False).filter(vm_inc_q).distinct()
        vm_timed_intervals = []
        vm_untimed_hrs = 0.0
        for inc in vm_inc_qs:
            # Events under 5 minutes (< 0.0833h) are classified as intermittent network alerts
            if inc.duration_hrs and float(inc.duration_hrs) < (5.0 / 60.0):
                continue
            if inc.start:
                eff_start = max(inc.start, period_start_dt)
                eff_end = min(inc.end if inc.end else now_dt, period_end_dt)
                if eff_end > eff_start:
                    active_dt = calculate_operational_downtime(eff_start, eff_end, 'Infrastructure')
                    if float(active_dt) >= (5.0 / 60.0):
                        vm_timed_intervals.append((eff_start, eff_end))
            elif inc.duration_hrs:
                vm_untimed_hrs += float(inc.duration_hrs)
        vm_unplanned_hrs = calculate_merged_operational_downtime(
            vm_timed_intervals,
            untimed_hours=vm_untimed_hrs,
            database='Infrastructure',
        )

        if rec and not is_fallback:
            seen_canonical_servers.add((rec.server or '').lower())
            up_pct = float(rec.uptime_percent if rec.uptime_percent is not None else 100.0)
            cpu_pct = float(rec.cpu_percent or 0.0)
            mem_pct = float(rec.memory_percent or 0.0)
            mem_tot = float(rec.memory_total_gb or (pve_vm_rec.memory_total_gb if pve_vm_rec and pve_vm_rec.memory_total_gb else defn['default_ram_gb']))
            mem_used = float(rec.memory_used_gb or (mem_tot * mem_pct / 100.0 if mem_tot > 0 else 0.0))
            if mem_used == 0.0 and mem_tot > 0 and mem_pct > 0:
                mem_used = round(mem_tot * mem_pct / 100.0, 2)

            disk_pct = float(rec.disk_3_percent or rec.disk_percent or 0.0)
            disk_sz = float(rec.disk_3_size_gb or (pve_vm_rec.disk_3_size_gb if pve_vm_rec and pve_vm_rec.disk_3_size_gb else 0.0))
            disk_us = float(rec.disk_3_used_gb or (disk_sz * disk_pct / 100.0 if disk_sz > 0 else 0.0))
            if disk_us == 0.0 and disk_sz > 0 and disk_pct > 0:
                disk_us = round(disk_sz * disk_pct / 100.0, 2)

            last_date = rec.date
            last_updated = rec.updated_at
            source = rec.entered_by or ('Prometheus' if is_fallback else 'System')
            has_data = True
        elif rec and is_fallback:
            # Parent host exists (for uptime SLA only), but VM-level Prometheus/OS telemetry hasn't synced yet
            up_pct = float(rec.uptime_percent if rec.uptime_percent is not None else 100.0)
            cpu_pct = 0.0
            mem_pct = 0.0
            mem_tot = defn['default_ram_gb']
            mem_used = 0.0
            disk_pct = 0.0
            disk_sz = 0.0
            disk_us = 0.0
            last_date = rec.date
            last_updated = rec.updated_at
            source = 'Host Fallback'
            has_data = False
        else:
            up_pct = 100.00
            cpu_pct = 0.0
            mem_pct = 0.0
            mem_tot = defn['default_ram_gb']
            mem_used = 0.0
            disk_pct = 0.0
            disk_sz = 0.0
            disk_us = 0.0
            last_date = today_dt
            last_updated = None
            source = 'Baseline'
            has_data = False

        # Factor in host node unplanned downtime into guest VM Uptime SLA
        if vm_unplanned_hrs > 0 and total_month_hours > 0:
            sla_vm_up_pct = round(max(0.0, (total_month_hours - vm_unplanned_hrs) / total_month_hours * 100.0), 2)
            up_pct = min(up_pct, sla_vm_up_pct)

        active_vm_inc = vm_inc_qs.filter(status__in=['Open', 'In Progress']).count()
        if active_vm_inc > 0:
            status = 'Outage'
        elif up_pct < 99.0:
            status = 'Below SLA'
        elif vm_unplanned_hrs > 0 or up_pct < 99.90:
            status = 'Warning'
        elif rec:
            status = rec.status or 'Healthy'
        else:
            status = 'Healthy'

        conn_val = int(getattr(rec, 'connections', 0) or 0) if rec else 0
        max_conn_val = int(getattr(rec, 'max_connections', 0) or 0) if rec else 0
        conn_util = rec.connection_utilization_percent if rec else 0.0

        if rec and max_conn_val > 0:
            if conn_util >= 90.0 and status in ('Healthy', 'Warning'):
                status = 'Critical'
            elif conn_util >= 70.0 and status == 'Healthy':
                status = 'Warning'

        fleet_vms.append({
            'pk': rec.pk if rec else None,
            'vm_key': defn['vm_key'],
            'display_name': defn['display_name'],
            'short_name': defn['short_name'],
            'host_node': defn['host_node'],
            'parent_node_key': defn['parent_node_key'],
            'cluster': defn['cluster'],
            'role': defn['role'],
            'database': defn['database'],
            'ip_address': defn['ip_address'],
            'vmid': defn['vmid'],
            'logical_cpus': (int(pve_vm_rec.logical_cpus) if (pve_vm_rec and pve_vm_rec.logical_cpus) else (int(rec.logical_cpus or defn['default_cores']) if (rec and not is_fallback and (defn['vm_key'] != 'databasevm' or int(rec.logical_cpus or 0) >= 16)) else defn['default_cores'])),
            'uptime_percent': round(up_pct, 2),
            'uptime_str': f"{round(up_pct, 2)}%",
            'unplanned_down_hrs': vm_unplanned_hrs,
            'incident_count': vm_inc_qs.count(),
            'cpu_percent': round(cpu_pct, 2),
            'memory_percent': round(mem_pct, 2),
            'memory_total_gb': round(mem_tot, 2),
            'memory_used_gb': round(mem_used, 2),
            'disk_percent': round(disk_pct, 2),
            'disk_size_gb': round(disk_sz, 2),
            'disk_used_gb': round(disk_us, 2),
            'connections': conn_val,
            'max_connections': max_conn_val,
            'conn_util_pct': conn_util,
            'status': status,
            'has_data': has_data,
            'is_fallback': is_fallback,
            'last_date': last_date,
            'last_updated': last_updated,
            'entered_by': source,
        })

    # Discover any additional unique guest VMs recorded in ServerHealth
    dyn_base_q = Q(entered_by='Script') | ~Q(server__iregex=r'^(pvenode|nmspvedr|nmspvehq|ceph-dr|ceph-hq|infra|ebs|olkvm|proxmox)')
    dynamic_vm_recs = (
        ServerHealth.objects.filter(dyn_base_q, date__gte=start_of_month, date__lt=next_month)
        .order_by('-date', '-updated_at', '-id')
    )
    if not dynamic_vm_recs.exists():
        dynamic_vm_recs = (
            ServerHealth.objects.filter(dyn_base_q, date__lt=next_month)
            .order_by('-date', '-updated_at', '-id')
        )
    seen_dynamic = set()
    for d_rec in dynamic_vm_recs:
        s_low = (d_rec.server or '').lower()
        n_low = (d_rec.node_name or '').lower()
        is_hq_vm = n_low.startswith('nmspvehq') or 'hq' in n_low
        if any(h in s_low for h in ('nmspvehq', 'nmspvedr', 'pvenode', 'ceph-dr', 'ceph-hq')):
            continue
        skip_keys = ['infra', 'ebs', 'databasevm', 'nickledb', 'nicklemysql', 'tomcat', 'jumphost', 'monitoring', 'pentana', 'mkinsight', 'pbs', 'freepbx', 'test-odkx']
        if not is_hq_vm and any(c in s_low for c in skip_keys):
            continue
        dedup_key = (s_low, n_low if is_hq_vm else '')
        if dedup_key in seen_dynamic:
            continue
        seen_dynamic.add(dedup_key)

        up_pct = float(d_rec.uptime_percent if d_rec.uptime_percent is not None else 100.0)
        cpu_pct = float(d_rec.cpu_percent or 0.0)
        mem_pct = float(d_rec.memory_percent or 0.0)
        mem_tot = float(d_rec.memory_total_gb or 0.0)
        mem_used = float(d_rec.memory_used_gb or (mem_tot * mem_pct / 100.0 if mem_tot > 0 else 0.0))
        if mem_used == 0.0 and mem_tot > 0 and mem_pct > 0:
            mem_used = round(mem_tot * mem_pct / 100.0, 2)
        disk_pct = float(d_rec.disk_3_percent or d_rec.disk_percent or 0.0)
        disk_sz = float(d_rec.disk_3_size_gb or 0.0)
        disk_us = float(d_rec.disk_3_used_gb or (disk_sz * disk_pct / 100.0 if disk_sz > 0 else 0.0))
        if disk_us == 0.0 and disk_sz > 0 and disk_pct > 0:
            disk_us = round(disk_sz * disk_pct / 100.0, 2)

        # Enrich hypervisor-only VM rows with inside-OS disk usage from matching DB/OS agents
        agent_disk_rec = None
        if disk_us == 0.0 and disk_pct == 0.0:
            agent_srv_q = None
            if s_low == 'nickledb':
                agent_srv_q = Q(server__iexact='nickledbnew')
            elif s_low == 'odkx':
                agent_srv_q = Q(server__icontains='ccis-vm')
            if agent_srv_q is not None:
                agent_disk_rec = (
                    ServerHealth.objects.filter(agent_srv_q, entered_by='Script', date__lt=next_month)
                    .filter(Q(disk_3_used_gb__gt=0) | Q(disk_percent__gt=0))
                    .order_by('-date', '-updated_at', '-id')
                    .first()
                )
                if agent_disk_rec:
                    disk_pct = float(agent_disk_rec.disk_3_percent or agent_disk_rec.disk_percent or 0.0)
                    disk_sz = float(agent_disk_rec.disk_3_size_gb or disk_sz or 0.0)
                    disk_us = float(agent_disk_rec.disk_3_used_gb or (disk_sz * disk_pct / 100.0 if disk_sz > 0 else 0.0))
                    if disk_us == 0.0 and disk_sz > 0 and disk_pct > 0:
                        disk_us = round(disk_sz * disk_pct / 100.0, 2)

        is_container = 'ccisprod_db' in s_low or 'container' in (d_rec.hosted_systems or '').lower()
        is_ccis_vm = 'ccis-vm' in s_low or 'ccisuganda' in s_low

        fleet_vms.append({
            'pk': d_rec.pk,
            'vm_key': d_rec.server,
            'display_name': d_rec.server,
            'short_name': d_rec.server,
            'host_node': 'ccis-vm' if is_container else (d_rec.node_name or 'Proxmox'),
            'parent_node_key': d_rec.node_name or 'Proxmox',
            'cluster': 'Docker Swarm' if is_container else ('Proxmox HQ' if is_hq_vm else ('Proxmox DR' if n_low.startswith('nmspvedr') else (d_rec.node_name or 'Proxmox'))),
            'role': d_rec.clean_hosted_systems or 'Guest Virtual Machine',
            'database': d_rec.database or 'System',
            'ip_address': 'DHCP / Static',
            'vmid': 'docker / postgis:17-3.5' if is_container else ('Linux Host VM (LVM)' if is_ccis_vm else 'qemu'),
            'logical_cpus': int(d_rec.logical_cpus or 4),
            'uptime_percent': round(up_pct, 2),
            'uptime_str': f"{round(up_pct, 2)}%",
            'cpu_percent': round(cpu_pct, 2),
            'memory_percent': round(mem_pct, 2),
            'memory_total_gb': round(mem_tot, 2),
            'memory_used_gb': round(mem_used, 2),
            'disk_percent': round(disk_pct, 2),
            'disk_size_gb': round(disk_sz, 2),
            'disk_used_gb': round(disk_us, 2),
            'status': d_rec.status or 'Healthy',
            'has_data': True,
            'is_fallback': False,
            'last_date': d_rec.date,
            'last_updated': d_rec.updated_at,
            'entered_by': d_rec.entered_by or 'Script',
        })

    # Apply Node Scope and VM selection filter
    filtered_fleet = fleet_vms
    if selected_node == 'OLKVM':
        filtered_fleet = [v for v in fleet_vms if v['cluster'] == 'OLKVM']
    elif selected_node == 'Proxmox':
        filtered_fleet = [v for v in fleet_vms if v['cluster'] == 'Proxmox']
    elif selected_node == 'Proxmox HQ':
        filtered_fleet = [v for v in fleet_vms if v['cluster'] == 'Proxmox HQ']
    elif selected_node == 'Proxmox DR':
        filtered_fleet = [v for v in fleet_vms if v['cluster'] == 'Proxmox DR']
    elif selected_node != 'All Nodes':
        sel_low = selected_node.lower()
        filtered_fleet = [
            v for v in fleet_vms
            if sel_low in v['parent_node_key'].lower() or sel_low in v['host_node'].lower() or sel_low in v['vm_key'].lower()
        ]

    if selected_vm:
        vm_low = selected_vm.lower()
        filtered_fleet = [v for v in filtered_fleet if vm_low in v['vm_key'].lower() or vm_low in v['display_name'].lower()]

    # Bubble outages, critical states, and warnings to the top of the table (Row 1)
    def _vm_priority_key(v):
        st = v.get('status', 'Healthy')
        if st in ('Outage', 'Critical', 'Offline'):
            return (0, v.get('display_name', ''))
        elif st in ('Below SLA', 'Warning'):
            return (1, v.get('display_name', ''))
        elif st == 'Powered Off':
            return (3, v.get('display_name', ''))
        return (2, v.get('display_name', ''))

    filtered_fleet.sort(key=_vm_priority_key)

    total_count = len(filtered_fleet)
    healthy_count = sum(1 for v in filtered_fleet if v['status'] == 'Healthy')
    powered_off_count = sum(1 for v in filtered_fleet if v['status'] == 'Powered Off')
    outage_vms = [v for v in filtered_fleet if v['status'] in ['Outage', 'Offline']]
    critical_vms = [v for v in filtered_fleet if v['status'] == 'Critical']
    outage_count = len(outage_vms)
    online_count = total_count - outage_count - powered_off_count
    below_sla_count = sum(1 for v in filtered_fleet if v['status'] == 'Below SLA')
    warning_count = sum(1 for v in filtered_fleet if v['status'] == 'Warning')
    critical_count = outage_count + len(critical_vms)

    if total_count == 0:
        vms_healthy_display = "0 Virtual Machines"
        vms_status_color = "#64748b"
    elif outage_count > 0:
        outage_names = [v.get('short_name') or v.get('display_name') for v in outage_vms]
        names_str = f": {', '.join(outage_names)}" if outage_names else ""
        vms_healthy_display = f"{online_count}/{total_count} Online ({outage_count} Outage{names_str})"
        vms_status_color = "#dc2626"
    elif len(critical_vms) > 0:
        crit_names = [v.get('short_name') or v.get('display_name') for v in critical_vms]
        names_str = f": {', '.join(crit_names)}" if crit_names else ""
        extra_parts = []
        if warning_count > 0:
            extra_parts.append(f"{warning_count} Warning")
        if powered_off_count > 0:
            extra_parts.append(f"{powered_off_count} Standby")
        extra_str = f", {', '.join(extra_parts)}" if extra_parts else ""
        vms_healthy_display = f"{online_count}/{total_count} Online ({len(critical_vms)} Critical{names_str}{extra_str})"
        vms_status_color = "#dc2626"
    elif warning_count > 0 and healthy_count > 0:
        suffix = f", {powered_off_count} Standby" if powered_off_count > 0 else ""
        vms_healthy_display = f"{online_count}/{total_count} Online ({healthy_count} Healthy, {warning_count} Warning{suffix})"
        vms_status_color = "#d97706"
    elif warning_count > 0 and healthy_count == 0:
        suffix = f", {powered_off_count} Standby" if powered_off_count > 0 else ""
        vms_healthy_display = f"{online_count}/{total_count} Online ({warning_count} Warning{suffix})"
        vms_status_color = "#d97706"
    elif below_sla_count > 0:
        vms_healthy_display = f"{online_count}/{total_count} Online ({below_sla_count} Below SLA)"
        vms_status_color = "#dc2626"
    else:
        suffix = f" ({powered_off_count} Standby)" if powered_off_count > 0 else ""
        vms_healthy_display = f"{online_count}/{total_count - powered_off_count} Active & Healthy{suffix}" if powered_off_count > 0 else f"{online_count}/{total_count} Online & Healthy"
        vms_status_color = "#16a34a"

    active_data_vms = [v for v in filtered_fleet if v['has_data'] and v.get('status') != 'Powered Off']
    avg_up = round(sum(v['uptime_percent'] for v in active_data_vms) / len(active_data_vms), 2) if active_data_vms else 100.00
    avg_cpu = round(sum(v['cpu_percent'] for v in active_data_vms) / len(active_data_vms), 2) if active_data_vms else 0.0
    avg_mem = round(sum(v['memory_percent'] for v in active_data_vms) / len(active_data_vms), 2) if active_data_vms else 0.0
    disk_reporting_vms = [
        v for v in active_data_vms
        if v.get('disk_used_gb', 0) > 0 or v.get('disk_percent', 0) > 0 or v.get('entered_by') != 'Prometheus'
    ]
    avg_disk = round(sum(v['disk_percent'] for v in disk_reporting_vms) / len(disk_reporting_vms), 2) if disk_reporting_vms else None

    kpis = {
        'total_vms_count': total_count,
        'vms_healthy_count': healthy_count,
        'vms_online_count': online_count,
        'vms_outage_count': outage_count,
        'vms_healthy_display': vms_healthy_display,
        'vms_status_color': vms_status_color,
        'vms_warning_count': warning_count,
        'vms_critical_count': critical_count,
        'fleet_avg_uptime': f"{avg_up}%",
        'fleet_avg_cpu': f"{avg_cpu}%",
        'fleet_avg_mem': f"{avg_mem}%",
        'fleet_avg_disk': f"{avg_disk}%" if avg_disk is not None else "Provisioned Only",
    }

    return {
        'vms': filtered_fleet,
        'kpis': kpis,
    }


def _resolve_proxmox_hosted_vms(node_key, fallback_name='VM', fallback_systems='', end_lt_date=None):
    """Return structured hosted VM workload items for a Proxmox hypervisor node."""
    pkey = (node_key or '').lower()
    if 'pvenode1' in pkey:
        return [{'name': 'tomcatvm', 'label': 'tomcatvm (qemu/102)', 'role': 'Internal Web'}]
    if 'pvenode2' in pkey:
        return [
            {'name': 'jumphostvm', 'label': 'jumphostvm (qemu/100)', 'role': 'Secure Access'},
            {'name': 'monitoringvm', 'label': 'monitoringvm (qemu/101)', 'role': 'Prometheus & Ops'},
        ]
    if 'pvenode3' in pkey:
        return [{'name': 'databasevm', 'label': 'databasevm (qemu/103)', 'role': 'MySQL / Pentana'}]
    if 'nmspvedr01' in pkey:
        return [
            {'name': 'PBS', 'label': 'PBS (qemu/100)', 'role': 'Backup Server'},
            {'name': 'ebstest', 'label': 'ebstest (qemu/101)', 'role': 'Oracle EBS DR'},
            {'name': 'nickledbdr', 'label': 'nickledbdr (qemu/105)', 'role': 'MySQL DR'},
            {'name': 'nickledbdrclone', 'label': 'nickledbdrclone (qemu/106)', 'role': 'MySQL Clone'},
            {'name': 'nicklemysql', 'label': 'nicklemysql (qemu/107)', 'role': 'MySQL DR'},
        ]

    hq_role_map = {
        'prometheusgrafana': 'Monitoring',
        'nickledb': 'MySQL DB',
        'nmsdatawarehouse': 'Data Warehouse',
        'nickletest': 'MySQL Test',
        'nickleappnew': 'Application',
        'nickledbdrclone': 'MySQL Clone',
        'nacmaster': 'Network Access',
        'nacslave': 'Network Access',
        'siemcollector': 'Security SIEM',
        'orchestrator': 'Automation',
        'insightidr-honeypot-collector': 'Security Honeypot',
        'riskregister': 'Risk Management',
        'vdesk1': 'Service Desk',
        'dhcp-svr': 'DHCP Services',
        'sandbox': 'Sandbox',
        'nmsnext': 'App Server',
        'proxysvr': 'Proxy Gateway',
        'freepbx': 'Telephony',
        'dc': 'Domain Controller',
        'sage': 'Finance ERP',
        'odkx': 'ODK-X Platform',
        'pentanasvr': 'Pentana Audit',
    }
    qs = ServerHealth.objects.filter(node_name__iexact=node_key, entered_by='Prometheus')
    if end_lt_date is not None:
        qs = qs.filter(date__lt=end_lt_date)
    qs = qs.order_by('-date', '-updated_at', '-id')

    seen = set()
    items = []
    for vm_rec in qs:
        srv = (vm_rec.server or '').strip()
        s_low = srv.lower()
        if not srv or s_low == pkey or s_low in seen:
            continue
        if (vm_rec.status or '') == 'Powered Off':
            continue
        seen.add(s_low)
        role = hq_role_map.get(s_low, '')
        if not role and '(' in (vm_rec.hosted_systems or ''):
            role = vm_rec.hosted_systems.split('(', 1)[1].rstrip(')')
        items.append({'name': srv, 'label': vm_rec.hosted_systems or srv, 'role': role})
    if items:
        return items
    return [{'name': fallback_name, 'label': fallback_systems or fallback_name, 'role': ''}]


def _build_node_dashboard_context(selected_node='All Nodes', reporting_month=None, start_date=None, end_date=None, period_display=None):
    from django.db.models import Avg, Q
    import math
    from etl.services.rest_client import PROMETHEUS_URL, sync_all_nodes_from_prometheus

    today_dt = timezone.now().date()
    if not reporting_month:
        target_month_dt = today_dt.replace(day=1)
    elif isinstance(reporting_month, str):
        try:
            target_month_dt = datetime.strptime(reporting_month[:7], '%Y-%m').date().replace(day=1)
        except ValueError:
            target_month_dt = today_dt.replace(day=1)
    elif hasattr(reporting_month, 'year'):
        target_month_dt = reporting_month.replace(day=1)
    else:
        target_month_dt = today_dt.replace(day=1)

    target_node_sla = 99.90
    if start_date is not None and end_date is not None:
        start_of_month = start_date
        next_month = end_date + timedelta(days=1)
        total_month_hours = max(24.0, ((end_date - start_date).days + 1) * 24.0)
    else:
        start_of_month = target_month_dt
        if start_of_month.month == 12:
            next_month = start_of_month.replace(year=start_of_month.year + 1, month=1, day=1)
        else:
            next_month = start_of_month.replace(month=start_of_month.month + 1, day=1)
        import calendar
        _, num_days = calendar.monthrange(target_month_dt.year, target_month_dt.month)
        total_month_hours = num_days * 24.0

    period_start_dt = timezone.make_aware(datetime.combine(start_of_month, datetime.min.time()))
    period_end_dt = timezone.make_aware(datetime.combine(next_month - timedelta(days=1), datetime.max.time()))

    node_definitions = [
        {
            'node_key': 'nmsinfra.nms.go.ug',
            'node_name': 'OLKVM',
            'display_name': 'nmsinfra.nms.go.ug',
            'role_title': 'OLKVM — Oracle Database Node',
            'hosted_systems': 'Oracle DB (nmsinfra)',
            'primary_db': 'Oracle',
            'filter_q': Q(server__iexact='nmsinfra.nms.go.ug') | Q(server__iexact='nmsinfra'),
            'default_disks': [
                '/nmsddbkp (Shared NFS)',
                '/u01 (Oracle Data)',
                '/ (OS Root)',
            ],
        },
        {
            'node_key': 'nmsebs.nms.go.ug',
            'node_name': 'OLKVM',
            'display_name': 'nmsebs.nms.go.ug',
            'role_title': 'OLKVM — Oracle EBS App Node',
            'hosted_systems': 'Oracle EBS App (nmsebs)',
            'primary_db': 'Oracle',
            'filter_q': Q(server__iexact='nmsebs.nms.go.ug') | Q(server__iexact='nmsebs'),
            'default_disks': [
                '/nmsddbkp (Shared NFS)',
                '/stagearea (LVM XFS)',
                '/ (OS Root)',
            ],
        },
        {
            'node_key': 'pvenode1',
            'node_name': 'Proxmox',
            'display_name': 'pvenode1',
            'role_title': 'Proxmox Cluster Node 1',
            'hosted_systems': 'tomcatvm & Internal Systems',
            'primary_db': 'MySQL / Internal',
            'filter_q': Q(server__iexact='pvenode1'),
            'default_disks': [
                'VMSAN (Shared)',
                'local-lvm (LVM-Thin)',
                'local (Root / ISO)',
            ],
        },
        {
            'node_key': 'pvenode2',
            'node_name': 'Proxmox',
            'display_name': 'pvenode2',
            'role_title': 'Proxmox Cluster Node 2',
            'hosted_systems': 'jumphostvm & monitoringvm',
            'primary_db': 'Monitoring / Ops',
            'filter_q': Q(server__iexact='pvenode2'),
            'default_disks': [
                'VMSAN (Shared)',
                'local-lvm (LVM-Thin)',
                'local (Root / ISO)',
            ],
        },
        {
            'node_key': 'pvenode3',
            'node_name': 'Proxmox',
            'display_name': 'pvenode3',
            'role_title': 'Proxmox Cluster Node 3',
            'hosted_systems': 'databasevm (MySQL / Pentana)',
            'primary_db': 'MySQL / MS SQL Server',
            'filter_q': Q(server__iexact='pvenode3'),
            'default_disks': [
                'VMSAN (Shared)',
                'local-lvm (LVM-Thin)',
                'local (Root / ISO)',
            ],
        },
        {
            'node_key': 'nmspvedr01',
            'node_name': 'Proxmox DR',
            'display_name': 'nmspvedr01',
            'role_title': 'Proxmox VE DR Node (nmspvedrcluster)',
            'hosted_systems': 'PBS, ebstest, nickledbdr, nickledbdrclone, nicklemysql',
            'primary_db': 'MySQL / Oracle DR',
            'filter_q': Q(server__iexact='nmspvedr01'),
            'default_disks': [
                'PBS-Backup (Shared)',
                'Ceph SSD (ssd_pool)',
                'Ceph HDD Pools (large/small/local)',
            ],
        },
        {
            'node_key': 'nmspvehq1',
            'node_name': 'Proxmox HQ',
            'display_name': 'nmspvehq1',
            'role_title': 'Proxmox VE HQ Node 1 (nmshqcluster)',
            'hosted_systems': 'PrometheusGrafana, nickledbdrclone, NACMASTER, SIEMCOLLECTOR, ORCHESTRATOR',
            'primary_db': 'MySQL / Security Ops',
            'filter_q': Q(server__iexact='nmspvehq1'),
            'default_disks': [
                'PBS (HQ Shared)',
                'Ceph SSD (ssd_pool)',
                'HQ HDD & Local Pools',
            ],
        },
        {
            'node_key': 'nmspvehq2',
            'node_name': 'Proxmox HQ',
            'display_name': 'nmspvehq2',
            'role_title': 'Proxmox VE HQ Node 2 (nmshqcluster)',
            'hosted_systems': 'NickleDB, NMSDATAWAREHOUSE, SAGE, ODKX, Pentanasvr, NMSNEXT',
            'primary_db': 'MySQL / MS SQL / ODK-X',
            'filter_q': Q(server__iexact='nmspvehq2'),
            'default_disks': [
                'PBS (HQ Shared)',
                'Ceph SSD (ssd_pool)',
                'HQ HDD & Local Pools',
            ],
        },
    ]

    def _disk_status(pct):
        if pct > 90:
            return 'Critical'
        elif pct > 80:
            return 'Warning'
        return 'Healthy'

    def _clean_disk_label(raw_label, default_label):
        lbl = (raw_label or default_label or '').strip()
        if lbl.startswith('storage/'):
            parts = lbl.split('/')
            lbl = parts[-1] if len(parts) >= 3 else lbl
        low = lbl.lower()
        if 'vmsan' in low:
            return 'VMSAN (Shared)'
        if 'local-lvm' in low:
            return 'local-lvm (LVM-Thin)'
        if low == 'local' or 'local (' in low:
            return 'local (Root / ISO)'
        if 'nmsddbkp' in low:
            return '/nmsddbkp (Shared NFS)'
        if 'local xfs' in low:
            return lbl
        if '/u01' in low:
            return '/u01 (Oracle Data)'
        if 'root' in low or lbl == '/':
            return '/ (OS Root)'
        return lbl

    def _calculate_runway(free_gb, daily_burn_gb, used_pct=0.0):
        if daily_burn_gb is None:
            if free_gb is not None and float(free_gb or 0.0) <= 0.0:
                return {'days': 0, 'text': 'Exhausted (0d)', 'badge': 'critical'}
            return {'days': None, 'text': '—', 'badge': 'neutral'}

        free_gb = float(free_gb or 0.0)
        daily_burn_gb = float(daily_burn_gb or 0.0)
        used_pct = float(used_pct or 0.0)

        # 1. Truly exhausted / 0 bytes free
        if free_gb <= 0.0:
            return {'days': 0, 'text': 'Exhausted (0d)', 'badge': 'critical'}

        # 2. Critical utilization boundary (>= 95% full)
        if used_pct >= 95.0:
            return {'days': 3, 'text': '< 7 days (Critical)', 'badge': 'critical'}

        # 3. Non-positive or negligible daily growth (stable or shrinking)
        if daily_burn_gb <= 0.05:
            return {'days': 9999, 'text': '> 1 Year', 'badge': 'stable'}

        # 4. Compute projected days until storage exhaustion
        days = max(1, int(free_gb / daily_burn_gb))

        # 5. Sanity guard against temporary delta bursts on healthy disks:
        # A 24h burst (backup dump, archivelog surge, index rebuild) on a healthy disk (<75% used, >100GB free)
        # must NOT falsely trigger "0 days" or "< 7 days" panic alarms.
        if used_pct < 75.0 and free_gb >= 100.0:
            if days < 60:
                return {'days': 365, 'text': '> 1 Year (Stable)', 'badge': 'stable'}
        elif used_pct < 85.0 and free_gb >= 50.0:
            if days < 14:
                return {'days': 90, 'text': '> 3 mos (Spike)', 'badge': 'healthy'}

        # 6. Standard threshold categorization
        if days <= 7:
            return {'days': days, 'text': f"{days} days", 'badge': 'critical'}
        elif days <= 30:
            return {'days': days, 'text': f"{days} days", 'badge': 'warning'}
        elif days <= 90:
            return {'days': days, 'text': f"{days} days", 'badge': 'warning'}
        elif days <= 365:
            mos = round(days / 30.4, 1)
            return {'days': days, 'text': f"{mos} mos ({days}d)", 'badge': 'healthy'}
        else:
            return {'days': days, 'text': '> 1 Year', 'badge': 'stable'}

    node_overview_data = []
    for nd in node_definitions:
        # Prefer telemetry record within target month (from start of the month), fallback to latest overall
        month_scoped_qs = (
            ServerHealth.objects.filter(nd['filter_q'], date__gte=start_of_month, date__lt=next_month)
            .filter(Q(entered_by='Prometheus') | Q(disk_1_size_gb__gt=0) | Q(disk_2_size_gb__gt=0))
            .order_by('-date', '-updated_at')
        )
        latest_rec = month_scoped_qs.first()
        if not latest_rec:
            latest_rec = ServerHealth.objects.filter(nd['filter_q'], date__gte=start_of_month, date__lt=next_month).order_by('-date', '-updated_at').first()
        if not latest_rec:
            latest_rec = (
                ServerHealth.objects.filter(nd['filter_q'], date__lt=next_month)
                .filter(Q(entered_by='Prometheus') | Q(disk_1_size_gb__gt=0) | Q(disk_2_size_gb__gt=0))
                .order_by('-date', '-updated_at')
                .first()
            )
        if not latest_rec:
            latest_rec = ServerHealth.objects.filter(nd['filter_q'], date__lt=next_month).order_by('-date', '-updated_at').first()

        # Monthly average uptime for this specific node across the period starting from the start of the month
        month_node_qs = ServerHealth.objects.filter(
            nd['filter_q'],
            date__gte=start_of_month,
            date__lt=next_month,
        ).exclude(uptime_percent__isnull=True)

        month_up_agg = month_node_qs.aggregate(Avg('uptime_percent'))['uptime_percent__avg']

        # Query unplanned incidents for this node in the reporting period (matching by date or start/end overlap)
        month_inc_filter = (
            Q(date__gte=start_of_month, date__lt=next_month) |
            Q(start__gte=period_start_dt, start__lte=period_end_dt) |
            Q(start__lt=period_start_dt, end__gte=period_start_dt) |
            Q(start__lt=period_start_dt, end__isnull=True, status__in=['Open', 'In Progress'])
        )
        if nd['node_name'] == 'OLKVM':
            node_inc_qs = IncidentRegister.objects.filter(
                month_inc_filter,
                planned=False
            ).filter(
                Q(category__iexact='Infrastructure') | Q(database__iexact='Infrastructure') | Q(database__iexact='Oracle')
            ).filter(
                Q(node_name__iexact='OLKVM') |
                Q(node_name__iexact=nd['node_key']) |
                Q(node_name__iexact=nd['display_name']) |
                Q(system__icontains=nd['node_key']) |
                Q(system__icontains='olkvm') |
                Q(system__icontains='nmsinfra') |
                Q(system__icontains='nmsebs') |
                (Q(node_name__icontains='infra') if 'infra' in nd['node_key'] else Q(node_name__icontains='ebs'))
            )
        else:
            pve_key = (nd['node_key'] or '').lower()
            pve_vm_q = Q()
            if 'pvenode1' in pve_key:
                pve_vm_q = Q(system__icontains='tomcat') | Q(node_name__icontains='tomcat') | Q(node_name__icontains='pvenode1')
            elif 'pvenode2' in pve_key:
                pve_vm_q = Q(system__icontains='jumphost') | Q(system__icontains='monitoring') | Q(node_name__icontains='pvenode2') | Q(node_name__icontains='jumphost') | Q(node_name__icontains='monitoring')
            elif 'pvenode3' in pve_key:
                pve_vm_q = Q(system__icontains='databasevm') | Q(system__icontains='pentana') | Q(node_name__icontains='pvenode3') | Q(node_name__icontains='databasevm')

            node_inc_qs = IncidentRegister.objects.filter(
                month_inc_filter,
                planned=False
            ).filter(
                Q(node_name__iexact=nd['node_key']) |
                Q(node_name__iexact=nd['display_name']) |
                Q(node_name__icontains='Proxmox') |
                Q(system__icontains=nd['node_key']) |
                Q(system__icontains='proxmox') |
                pve_vm_q
            )

        node_inc_qs = node_inc_qs.distinct()
        node_timed_intervals = []
        node_untimed_hrs = 0.0
        now_dt = timezone.now()
        for inc in node_inc_qs:
            # Events under 5 minutes (< 0.0833h) are classified as intermittent network alerts
            if inc.duration_hrs and float(inc.duration_hrs) < (5.0 / 60.0):
                continue
            if inc.start:
                eff_start = max(inc.start, period_start_dt)
                eff_end = min(inc.end if inc.end else now_dt, period_end_dt)
                if eff_end > eff_start:
                    active_dt = calculate_operational_downtime(eff_start, eff_end, 'Infrastructure')
                    if float(active_dt) >= (5.0 / 60.0):
                        node_timed_intervals.append((eff_start, eff_end))
            elif inc.duration_hrs:
                node_untimed_hrs += float(inc.duration_hrs)

        node_unplanned_hrs = calculate_merged_operational_downtime(
            node_timed_intervals,
            untimed_hours=node_untimed_hrs,
            database='Infrastructure',
        )
        node_inc_count = node_inc_qs.count()

        if latest_rec:
            if month_up_agg is not None:
                up_pct = round(float(month_up_agg), 2)
            else:
                up_pct = float(latest_rec.uptime_percent if latest_rec.uptime_percent is not None else 100.0)

            # Deduct unplanned outage downtime from SLA uptime percentage
            if node_unplanned_hrs > 0:
                sla_node_up_pct = round(max(0.0, (total_month_hours - node_unplanned_hrs) / total_month_hours * 100.0), 2)
                up_pct = min(up_pct, sla_node_up_pct)

            active_node_inc = node_inc_qs.filter(status__in=['Open', 'In Progress']).count()
            if active_node_inc > 0:
                node_status_str = 'Outage'
            elif up_pct < target_node_sla:
                node_status_str = 'Below SLA'
            elif node_unplanned_hrs > 0:
                node_status_str = 'Warning'
            else:
                node_status_str = latest_rec.status if (latest_rec and latest_rec.status) else 'Healthy'
            up_days = float(latest_rec.uptime_days or 0.0)
            logical_cpus = int(latest_rec.logical_cpus or latest_rec.threads or (64 if nd['node_name'] == 'Proxmox HQ' else (88 if nd['node_name'] == 'Proxmox DR' else (48 if nd['node_name'] == 'Proxmox' else (64 if 'nmsinfra' in nd['node_key'] else 16)))))
            cpu_val = float(latest_rec.cpu_percent or 0.0)
            mem_val = float(latest_rec.memory_percent or 0.0)
            mem_tot = float(latest_rec.memory_total_gb or 0.0)
            mem_used = float(latest_rec.memory_used_gb or (mem_tot * mem_val / 100.0 if mem_tot > 0 else 0.0))
            if mem_used == 0.0 and mem_tot > 0 and mem_val > 0:
                mem_used = round(mem_tot * mem_val / 100.0, 2)
            growth_gb = float(getattr(latest_rec, 'storage_growth_gb', 0.0) or 0.0)
            growth_pct = float(latest_rec.storage_growth_pct or 0.0)

            d1_pct = float(latest_rec.disk_1_percent or 0.0)
            d1_size = float(latest_rec.disk_1_size_gb or 0.0)
            d1_used = float(latest_rec.disk_1_used_gb or (d1_size * d1_pct / 100.0 if d1_size > 0 else 0.0))
            if d1_used == 0.0 and d1_size > 0 and d1_pct > 0:
                d1_used = round(d1_size * d1_pct / 100.0, 2)
            if d1_pct == 0.0 and d1_size == 0.0 and float(latest_rec.disk_percent or 0.0) > 0:
                d1_pct = float(latest_rec.disk_percent)

            d2_pct = float(latest_rec.disk_2_percent or 0.0)
            d2_size = float(latest_rec.disk_2_size_gb or 0.0)
            d2_used = float(latest_rec.disk_2_used_gb or (d2_size * d2_pct / 100.0 if d2_size > 0 else 0.0))
            if d2_used == 0.0 and d2_size > 0 and d2_pct > 0:
                d2_used = round(d2_size * d2_pct / 100.0, 2)

            d3_pct = float(latest_rec.disk_3_percent or 0.0)
            d3_size = float(latest_rec.disk_3_size_gb or 0.0)
            d3_used = float(latest_rec.disk_3_used_gb or (d3_size * d3_pct / 100.0 if d3_size > 0 else 0.0))
            if d3_used == 0.0 and d3_size > 0 and d3_pct > 0:
                d3_used = round(d3_size * d3_pct / 100.0, 2)

            # Baseline confirmed telemetry starts from October 1, 2026
            # Daily 24h Delta: compare against yesterday's run (most recent prior run with valid telemetry)
            oct_baseline_date = datetime(2026, 10, 1).date()
            prev_run_rec = None
            if latest_rec.date > oct_baseline_date:
                prev_run_rec = (
                    ServerHealth.objects.filter(nd['filter_q'], date__lt=latest_rec.date, date__gte=oct_baseline_date)
                    .filter(Q(entered_by='Prometheus') | Q(disk_1_size_gb__gt=0) | Q(disk_2_size_gb__gt=0))
                    .order_by('-date', '-updated_at')
                    .first()
                )

            if prev_run_rec:
                prev_d1_sz = float(prev_run_rec.disk_1_size_gb or 0.0)
                prev_d1_pct = float(prev_run_rec.disk_1_percent or 0.0)
                prev_d1_used = float(prev_run_rec.disk_1_used_gb or (prev_d1_sz * prev_d1_pct / 100.0 if prev_d1_sz > 0 else 0.0))
                if prev_d1_used == 0.0 and prev_d1_sz > 0 and prev_d1_pct > 0:
                    prev_d1_used = round(prev_d1_sz * prev_d1_pct / 100.0, 2)

                prev_d2_sz = float(prev_run_rec.disk_2_size_gb or 0.0)
                prev_d2_pct = float(prev_run_rec.disk_2_percent or 0.0)
                prev_d2_used = float(prev_run_rec.disk_2_used_gb or (prev_d2_sz * prev_d2_pct / 100.0 if prev_d2_sz > 0 else 0.0))
                if prev_d2_used == 0.0 and prev_d2_sz > 0 and prev_d2_pct > 0:
                    prev_d2_used = round(prev_d2_sz * prev_d2_pct / 100.0, 2)

                prev_d3_sz = float(prev_run_rec.disk_3_size_gb or 0.0)
                prev_d3_pct = float(prev_run_rec.disk_3_percent or 0.0)
                prev_d3_used = float(prev_run_rec.disk_3_used_gb or (prev_d3_sz * prev_d3_pct / 100.0 if prev_d3_sz > 0 else 0.0))
                if prev_d3_used == 0.0 and prev_d3_sz > 0 and prev_d3_pct > 0:
                    prev_d3_used = round(prev_d3_sz * prev_d3_pct / 100.0, 2)

                prev_local_used = prev_d2_used + prev_d3_used
                curr_local_used = d2_used + d3_used

                # Safe delta calculation: only compute if previous run had positive usage
                d1_delta_gb = round(d1_used - prev_d1_used, 2) if (prev_d1_used > 0 and d1_used > 0) else None
                # Guard against delta anomalies (>25% disk size jump or baseline shift)
                if d1_delta_gb is not None and d1_size > 0 and abs(d1_delta_gb) > (d1_size * 0.25):
                    d1_delta_gb = None
                d1_delta_pct = round((d1_delta_gb / prev_d1_used) * 100.0, 2) if (d1_delta_gb is not None and prev_d1_used > 0) else None

                d2_delta_gb = round(d2_used - prev_d2_used, 2) if (prev_d2_used > 0 and d2_used > 0) else None
                if d2_delta_gb is not None and d2_size > 0 and abs(d2_delta_gb) > (d2_size * 0.25):
                    d2_delta_gb = None
                d2_delta_pct = round((d2_delta_gb / prev_d2_used) * 100.0, 2) if (d2_delta_gb is not None and prev_d2_used > 0) else None

                d3_delta_gb = round(d3_used - prev_d3_used, 2) if (prev_d3_used > 0 and d3_used > 0) else None
                if d3_delta_gb is not None and d3_size > 0 and abs(d3_delta_gb) > (d3_size * 0.25):
                    d3_delta_gb = None
                d3_delta_pct = round((d3_delta_gb / prev_d3_used) * 100.0, 2) if (d3_delta_gb is not None and prev_d3_used > 0) else None

                local_delta_gb = round(curr_local_used - prev_local_used, 2) if (prev_local_used > 0 and curr_local_used > 0) else None
                local_cap_est = d2_size + d3_size
                if local_delta_gb is not None and local_cap_est > 0 and abs(local_delta_gb) > (local_cap_est * 0.25):
                    local_delta_gb = None
                local_delta_pct = round((local_delta_gb / prev_local_used) * 100.0, 2) if (local_delta_gb is not None and prev_local_used > 0) else None
            else:
                d1_delta_gb = None
                d1_delta_pct = None
                d2_delta_gb = None
                d2_delta_pct = None
                d3_delta_gb = None
                d3_delta_pct = None
                local_delta_gb = None
                local_delta_pct = None

            d1_runway = _calculate_runway(max(0.0, d1_size - d1_used), d1_delta_gb, d1_pct)
            d2_runway = _calculate_runway(max(0.0, d2_size - d2_used), d2_delta_gb, d2_pct)
            d3_runway = _calculate_runway(max(0.0, d3_size - d3_used), d3_delta_gb, d3_pct)

            disks = [
                {
                    'slot': 1,
                    'type': _clean_disk_label(latest_rec.disk_1_type, nd['default_disks'][0]),
                    'size_gb': round(d1_size, 2),
                    'used_gb': round(d1_used, 2),
                    'free_gb': round(max(0.0, d1_size - d1_used), 2),
                    'percent': round(d1_pct, 2),
                    'status': _disk_status(d1_pct),
                    'is_shared': True,
                    'delta_24h_gb': d1_delta_gb,
                    'delta_24h_pct': d1_delta_pct,
                    'runway_days': d1_runway['days'],
                    'runway_text': d1_runway['text'],
                    'runway_badge': d1_runway['badge'],
                },
                {
                    'slot': 2,
                    'type': _clean_disk_label(latest_rec.disk_2_type, nd['default_disks'][1]),
                    'size_gb': round(d2_size, 2),
                    'used_gb': round(d2_used, 2),
                    'free_gb': round(max(0.0, d2_size - d2_used), 2),
                    'percent': round(d2_pct, 2),
                    'status': _disk_status(d2_pct),
                    'is_shared': False,
                    'delta_24h_gb': d2_delta_gb,
                    'delta_24h_pct': d2_delta_pct,
                    'runway_days': d2_runway['days'],
                    'runway_text': d2_runway['text'],
                    'runway_badge': d2_runway['badge'],
                },
                {
                    'slot': 3,
                    'type': _clean_disk_label(latest_rec.disk_3_type, nd['default_disks'][2]),
                    'size_gb': round(d3_size, 2),
                    'used_gb': round(d3_used, 2),
                    'free_gb': round(max(0.0, d3_size - d3_used), 2),
                    'percent': round(d3_pct, 2),
                    'status': _disk_status(d3_pct),
                    'is_shared': False,
                    'delta_24h_gb': d3_delta_gb,
                    'delta_24h_pct': d3_delta_pct,
                    'runway_days': d3_runway['days'],
                    'runway_text': d3_runway['text'],
                    'runway_badge': d3_runway['badge'],
                },
            ]

            exclude_shared_from_total = (nd['node_name'] == 'OLKVM')
            counted_disks = [d for d in disks if not (exclude_shared_from_total and d['is_shared'])]
            tot_cap = round(sum(d['size_gb'] for d in counted_disks), 2)
            tot_used = round(sum(d['used_gb'] for d in counted_disks), 2)
            tot_free = round(max(0.0, tot_cap - tot_used), 2)
            local_cap = round(sum(d['size_gb'] for d in disks if not d['is_shared']), 2)
            local_used = round(sum(d['used_gb'] for d in disks if not d['is_shared']), 2)
            local_free = round(max(0.0, local_cap - local_used), 2)
            local_util_pct = round((local_used / local_cap) * 100.0, 2) if local_cap > 0 else 0.0
            peak_disk = round(
                max(
                    ([float(latest_rec.disk_percent or 0.0)] if not exclude_shared_from_total else [])
                    + [d['percent'] for d in counted_disks],
                    default=0.0,
                ),
                2,
            )

            node_runway = _calculate_runway(local_free, local_delta_gb, local_util_pct)

            clean_hosted = latest_rec.hosted_systems or nd['hosted_systems']
            import re
            clean_hosted = re.sub(r'\s*-\s*\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}', '', clean_hosted)
            clean_hosted = re.sub(r'\s*\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', '', clean_hosted)
            if 'infra' in clean_hosted and 'nmsinfra' not in clean_hosted:
                clean_hosted = clean_hosted.replace('infra', 'nmsinfra')
            if 'ebs' in clean_hosted and 'nmsebs' not in clean_hosted:
                clean_hosted = clean_hosted.replace('ebs', 'nmsebs')
            clean_hosted = re.sub(r'\(\s*\)', '', clean_hosted).strip(' -') or nd['hosted_systems']

            srv_clean = latest_rec.server or nd['display_name']
            if srv_clean.startswith('infra'):
                srv_clean = 'nms' + srv_clean
            elif srv_clean.startswith('ebs'):
                srv_clean = 'nms' + srv_clean

            node_lbl = "OLKVM" if nd['node_name'] == 'OLKVM' else f"{nd['node_name']} — {nd['display_name']}"
            node_overview_data.append({
                'node_key': nd['node_key'],
                'node_name': nd['node_name'],
                'display_name': nd['display_name'],
                'full_node_label': node_lbl,
                'role_title': nd['role_title'],
                'hosted_systems': clean_hosted,
                'primary_db': nd['primary_db'],
                'server': srv_clean,
                'has_data': True,
                'uptime_percent': round(up_pct, 2),
                'uptime_str': f"{round(up_pct, 2)}%",
                'uptime_days': round(up_days, 1),
                'uptime_status': 'Meets SLA' if up_pct >= 99.90 else ('Warning' if up_pct >= 99.0 else 'Below SLA'),
                'unplanned_down_hrs': node_unplanned_hrs,
                'incident_count': node_inc_count,
                'logical_cpus': logical_cpus,
                'cpu_percent': round(cpu_val, 2),
                'memory_percent': round(mem_val, 2),
                'memory_total_gb': round(mem_tot, 2),
                'memory_used_gb': round(mem_used, 2),
                'disk_percent': peak_disk,
                'storage_growth_gb': round(local_delta_gb, 2) if local_delta_gb is not None else None,
                'storage_growth_pct': round(local_delta_pct, 2) if local_delta_pct is not None else None,
                'delta_24h_gb': round(local_delta_gb, 2) if local_delta_gb is not None else None,
                'delta_24h_pct': round(local_delta_pct, 2) if local_delta_pct is not None else None,
                'runway_days': node_runway['days'],
                'runway_text': node_runway['text'],
                'runway_badge': node_runway['badge'],
                'disks': disks,
                'disk_1': disks[0],
                'disk_2': disks[1],
                'disk_3': disks[2],
                'total_disk_capacity_gb': tot_cap,
                'total_disk_used_gb': tot_used,
                'total_disk_free_gb': tot_free,
                'local_disk_capacity_gb': local_cap,
                'local_disk_used_gb': local_used,
                'local_disk_free_gb': local_free,
                'local_disk_util_pct': local_util_pct,
                'total_disk_used_pct': round((tot_used / tot_cap * 100.0), 1) if tot_cap > 0 else peak_disk,
                'connections': latest_rec.connections,
                'threads': latest_rec.threads,
                'slow_queries': latest_rec.slow_queries,
                'status': node_status_str,
                'entered_by': latest_rec.entered_by,
                'updated_at': latest_rec.updated_at,
                'date': latest_rec.date,
            })
        else:
            empty_disks = [
                {'slot': i + 1, 'type': _clean_disk_label(nd['default_disks'][i], nd['default_disks'][i]), 'size_gb': 0.0, 'used_gb': 0.0, 'free_gb': 0.0, 'percent': 0.0, 'status': 'No Data', 'is_shared': i == 0}
                for i in range(3)
            ]
            node_lbl = "OLKVM" if nd['node_name'] == 'OLKVM' else f"{nd['node_name']} — {nd['display_name']}"
            has_node_inc = (node_inc_count > 0 or node_unplanned_hrs > 0)
            fallback_up_pct = round(max(0.0, (total_month_hours - node_unplanned_hrs) / total_month_hours * 100.0), 2) if total_month_hours > 0 else 100.0
            fallback_status = 'Outage' if node_inc_qs.filter(status__in=['Open', 'In Progress']).exists() else ('Below SLA' if fallback_up_pct < target_node_sla else 'Healthy')

            node_overview_data.append({
                'node_key': nd['node_key'],
                'node_name': nd['node_name'],
                'display_name': nd['display_name'],
                'full_node_label': node_lbl,
                'role_title': nd['role_title'],
                'hosted_systems': nd['hosted_systems'],
                'primary_db': nd['primary_db'],
                'server': nd['display_name'],
                'has_data': has_node_inc,
                'uptime_percent': fallback_up_pct if has_node_inc else 0.0,
                'uptime_str': f"{fallback_up_pct}%" if has_node_inc else 'No Data',
                'uptime_days': 0.0,
                'uptime_status': ('Meets SLA' if fallback_up_pct >= 99.90 else ('Warning' if fallback_up_pct >= 99.0 else 'Below SLA')) if has_node_inc else 'N/A',
                'unplanned_down_hrs': node_unplanned_hrs,
                'incident_count': node_inc_count,
                'logical_cpus': 64 if nd['node_name'] == 'Proxmox HQ' else (88 if nd['node_name'] == 'Proxmox DR' else (48 if nd['node_name'] == 'Proxmox' else (64 if 'nmsinfra' in nd['node_key'] else 16))),
                'cpu_percent': 0.0,
                'memory_percent': 0.0,
                'memory_total_gb': 0.0,
                'memory_used_gb': 0.0,
                'disk_percent': 0.0,
                'storage_growth_gb': None,
                'storage_growth_pct': None,
                'delta_24h_gb': None,
                'delta_24h_pct': None,
                'runway_days': None,
                'runway_text': '—',
                'runway_badge': 'neutral',
                'disks': empty_disks,
                'disk_1': empty_disks[0],
                'disk_2': empty_disks[1],
                'disk_3': empty_disks[2],
                'total_disk_capacity_gb': 0.0,
                'total_disk_used_gb': 0.0,
                'total_disk_free_gb': 0.0,
                'local_disk_capacity_gb': 0.0,
                'local_disk_used_gb': 0.0,
                'local_disk_free_gb': 0.0,
                'local_disk_util_pct': 0.0,
                'total_disk_used_pct': 0.0,
                'connections': 0,
                'threads': 0,
                'slow_queries': 0,
                'status': fallback_status if has_node_inc else 'No Data',
                'entered_by': 'Prometheus',
                'updated_at': None,
                'date': None,
            })

    # Consolidate OLKVM workloads (nmsinfra and nmsebs) into a single Node-level record
    olkvm_workloads = [n for n in node_overview_data if n['node_name'] == 'OLKVM']
    proxmox_nodes = [n for n in node_overview_data if n['node_name'] in ('Proxmox', 'Proxmox HQ', 'Proxmox DR')]

    # Map hosted VMs / Workloads for Proxmox physical nodes
    for p_node in proxmox_nodes:
        p_node['hosted_vms'] = _resolve_proxmox_hosted_vms(
            p_node.get('node_key') or p_node.get('display_name'),
            fallback_name=p_node.get('display_name', 'VM'),
            fallback_systems=p_node.get('hosted_systems', ''),
            end_lt_date=next_month,
        )

    consolidated_node_overview = []
    if olkvm_workloads:
        infra_w = next((w for w in olkvm_workloads if 'infra' in w['node_key'].lower()), olkvm_workloads[0])
        ebs_w = next((w for w in olkvm_workloads if 'ebs' in w['node_key'].lower()), None)
        olkvm_has_data = any(w['has_data'] for w in olkvm_workloads)

        # Query single deduplicated incident count and downtime for OLKVM host
        olkvm_inc_qs = IncidentRegister.objects.filter(
            month_inc_filter,
            planned=False
        ).filter(
            Q(category__iexact='Infrastructure') | Q(database__iexact='Infrastructure')
        ).filter(
            Q(node_name__iexact='OLKVM') |
            Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM Cluster']) |
            Q(system__icontains='olkvm') |
            Q(system__icontains='nmsinfra') |
            Q(system__icontains='nmsebs')
        )
        olkvm_inc_qs = olkvm_inc_qs.distinct()
        olkvm_timed_intervals = []
        olkvm_untimed_hrs = 0.0
        for inc in olkvm_inc_qs:
            # Events under 5 minutes (< 0.0833h) are classified as intermittent network alerts
            if inc.duration_hrs and float(inc.duration_hrs) < (5.0 / 60.0):
                continue
            if inc.start:
                eff_start = max(inc.start, period_start_dt)
                eff_end = min(inc.end if inc.end else now_dt, period_end_dt)
                if eff_end > eff_start:
                    active_dt = calculate_operational_downtime(eff_start, eff_end, 'Infrastructure')
                    if float(active_dt) >= (5.0 / 60.0):
                        olkvm_timed_intervals.append((eff_start, eff_end))
            elif inc.duration_hrs:
                olkvm_untimed_hrs += float(inc.duration_hrs)
        olkvm_unplanned_hrs = calculate_merged_operational_downtime(
            olkvm_timed_intervals,
            untimed_hours=olkvm_untimed_hrs,
            database='Infrastructure',
        )
        olkvm_inc_count = olkvm_inc_qs.count()

        olkvm_telemetry_ups = [w['uptime_percent'] for w in olkvm_workloads if w['has_data'] and w['uptime_percent'] > 0]
        base_olkvm_up = (sum(olkvm_telemetry_ups) / len(olkvm_telemetry_ups)) if olkvm_telemetry_ups else 100.0
        if olkvm_unplanned_hrs > 0 and total_month_hours > 0:
            sla_olkvm_up = round(max(0.0, (total_month_hours - olkvm_unplanned_hrs) / total_month_hours * 100.0), 2)
            olkvm_up_pct = min(base_olkvm_up, sla_olkvm_up)
        else:
            olkvm_up_pct = base_olkvm_up
        olkvm_up_pct = round(olkvm_up_pct, 2)

        olkvm_cpus = sum(w['logical_cpus'] for w in olkvm_workloads)
        olkvm_mem_tot = round(sum(w['memory_total_gb'] for w in olkvm_workloads), 2)
        olkvm_mem_used = round(sum(w['memory_used_gb'] for w in olkvm_workloads), 2)
        olkvm_mem_pct = round((olkvm_mem_used / olkvm_mem_tot * 100.0), 2) if olkvm_mem_tot > 0 else 0.0

        tot_cpu_weight = sum(w['cpu_percent'] * w['logical_cpus'] for w in olkvm_workloads)
        olkvm_cpu_pct = round(tot_cpu_weight / olkvm_cpus, 2) if olkvm_cpus > 0 else 0.0

        olkvm_local_cap = round(sum(w['local_disk_capacity_gb'] for w in olkvm_workloads), 2)
        olkvm_local_used = round(sum(w['local_disk_used_gb'] for w in olkvm_workloads), 2)
        olkvm_local_free = round(max(0.0, olkvm_local_cap - olkvm_local_used), 2)
        olkvm_local_pct = round((olkvm_local_used / olkvm_local_cap * 100.0), 2) if olkvm_local_cap > 0 else 0.0

        olkvm_growth_vals = [w['storage_growth_gb'] for w in olkvm_workloads if w.get('storage_growth_gb') is not None]
        olkvm_storage_growth = round(sum(olkvm_growth_vals), 2) if olkvm_growth_vals else None
        olkvm_delta_vals = [w['delta_24h_gb'] for w in olkvm_workloads if w.get('delta_24h_gb') is not None]
        olkvm_delta_24h = round(sum(olkvm_delta_vals), 2) if olkvm_delta_vals else None
        olkvm_runway = _calculate_runway(olkvm_local_free, olkvm_delta_24h, olkvm_local_pct)

        active_olkvm_inc = olkvm_inc_qs.filter(status__in=['Open', 'In Progress']).count()
        if active_olkvm_inc > 0:
            olkvm_status = 'Outage'
        elif olkvm_up_pct < target_node_sla:
            olkvm_status = 'Below SLA'
        elif olkvm_unplanned_hrs > 0:
            olkvm_status = 'Warning'
        else:
            olkvm_status = 'Healthy'

        hosted_vms = [
            {
                'name': 'nmsinfra',
                'label': 'Oracle DB (nmsinfra)',
                'role': 'Oracle Database',
                'storage_used': infra_w['local_disk_used_gb'],
                'storage_cap': infra_w['local_disk_capacity_gb'],
                'storage_pct': infra_w['local_disk_util_pct'],
                'cpus': infra_w['logical_cpus'],
                'ram_gb': infra_w['memory_total_gb'],
            }
        ]
        storage_breakdown = f"nmsinfra: {round(infra_w['local_disk_used_gb']/1024.0, 2)}TB"
        if ebs_w:
            hosted_vms.append({
                'name': 'nmsebs',
                'label': 'Oracle EBS App (nmsebs)',
                'role': 'Oracle EBS App',
                'storage_used': ebs_w['local_disk_used_gb'],
                'storage_cap': ebs_w['local_disk_capacity_gb'],
                'storage_pct': ebs_w['local_disk_util_pct'],
                'cpus': ebs_w['logical_cpus'],
                'ram_gb': ebs_w['memory_total_gb'],
            })
            storage_breakdown += f" · nmsebs: {round(ebs_w['local_disk_used_gb']/1024.0, 2)}TB"

        olkvm_disks = [
            infra_w['disk_1'],
            infra_w['disk_2'],
            infra_w['disk_3'],
        ]

        consolidated_olkvm = {
            'node_key': 'OLKVM',
            'node_name': 'OLKVM',
            'display_name': 'OLKVM',
            'full_node_label': 'OLKVM',
            'role_title': 'Oracle Linux KVM (OLKVM) Host Cluster',
            'hosted_systems': 'Oracle DB (nmsinfra), Oracle EBS App (nmsebs)',
            'hosted_vms': hosted_vms,
            'storage_breakdown': storage_breakdown,
            'primary_db': 'Oracle',
            'server': 'OLKVM',
            'has_data': olkvm_has_data,
            'uptime_percent': olkvm_up_pct,
            'uptime_str': f"{olkvm_up_pct}%" if olkvm_has_data else 'No Data',
            'uptime_days': max(w['uptime_days'] for w in olkvm_workloads),
            'uptime_status': 'Meets SLA' if olkvm_up_pct >= 99.90 else ('Warning' if olkvm_up_pct >= 99.0 else 'Below SLA'),
            'unplanned_down_hrs': olkvm_unplanned_hrs,
            'incident_count': olkvm_inc_count,
            'logical_cpus': olkvm_cpus,
            'cpu_percent': olkvm_cpu_pct,
            'memory_percent': olkvm_mem_pct,
            'memory_total_gb': olkvm_mem_tot,
            'memory_used_gb': olkvm_mem_used,
            'disk_percent': max(max((d['percent'] for d in w['disks'] if not d.get('is_shared')), default=0.0) for w in olkvm_workloads),
            'storage_growth_gb': olkvm_storage_growth,
            'storage_growth_pct': round((olkvm_storage_growth / olkvm_local_used * 100.0), 2) if (olkvm_storage_growth is not None and olkvm_local_used > 0) else None,
            'delta_24h_gb': olkvm_delta_24h,
            'delta_24h_pct': round((olkvm_delta_24h / olkvm_local_used * 100.0), 2) if (olkvm_delta_24h is not None and olkvm_local_used > 0) else None,
            'runway_days': olkvm_runway['days'],
            'runway_text': olkvm_runway['text'],
            'runway_badge': olkvm_runway['badge'],
            'disks': olkvm_disks,
            'disk_1': olkvm_disks[0],
            'disk_2': olkvm_disks[1],
            'disk_3': olkvm_disks[2] if len(olkvm_disks) > 2 else olkvm_disks[1],
            'total_disk_capacity_gb': olkvm_local_cap,
            'total_disk_used_gb': olkvm_local_used,
            'total_disk_free_gb': olkvm_local_free,
            'local_disk_capacity_gb': olkvm_local_cap,
            'local_disk_used_gb': olkvm_local_used,
            'local_disk_free_gb': olkvm_local_free,
            'local_disk_util_pct': olkvm_local_pct,
            'total_disk_used_pct': olkvm_local_pct,
            'connections': sum(w['connections'] for w in olkvm_workloads),
            'threads': sum(w['threads'] for w in olkvm_workloads),
            'slow_queries': sum(w['slow_queries'] for w in olkvm_workloads),
            'status': olkvm_status,
            'entered_by': 'Prometheus',
            'updated_at': infra_w['updated_at'],
            'date': infra_w['date'],
        }
        consolidated_node_overview.append(consolidated_olkvm)

    def _consolidate_proxmox_cluster(members, cluster_key, cluster_name, display_name, role_title, primary_db, shared_pools=False):
        if not members:
            return None
        active_m = [m for m in members if m.get('has_data')]
        has_data = bool(active_m)
        src_m = active_m if active_m else members
        up_vals = [m['uptime_percent'] for m in active_m if m.get('uptime_percent', 0) > 0]
        avg_up = round(sum(up_vals) / len(up_vals), 2) if up_vals else (100.0 if has_data else 0.0)
        tot_cpus = sum(int(m.get('logical_cpus') or 0) for m in members)
        cpu_pct = round(
            sum(float(m.get('cpu_percent') or 0.0) * int(m.get('logical_cpus') or 0) for m in src_m) / max(1, sum(int(m.get('logical_cpus') or 0) for m in src_m)),
            2,
        ) if src_m else 0.0
        mem_tot = round(sum(float(m.get('memory_total_gb') or 0.0) for m in src_m), 2)
        mem_used = round(sum(float(m.get('memory_used_gb') or 0.0) for m in src_m), 2)
        mem_pct = round((mem_used / mem_tot) * 100.0, 2) if mem_tot > 0 else 0.0

        lead = next((m for m in src_m if m['disk_1']['size_gb'] > 0), src_m[0])
        disk_1 = dict(lead['disk_1'])
        if shared_pools or len(members) == 1:
            disk_2 = dict(lead['disk_2'])
            disk_3 = dict(lead['disk_3'])
            local_cap = round(disk_2['size_gb'] + disk_3['size_gb'], 2)
            local_used = round(disk_2['used_gb'] + disk_3['used_gb'], 2)
        else:
            d2_cap = round(sum(m['disk_2']['size_gb'] for m in src_m), 2)
            d2_used = round(sum(m['disk_2']['used_gb'] for m in src_m), 2)
            d2_free = round(max(0.0, d2_cap - d2_used), 2)
            d2_pct = round((d2_used / d2_cap) * 100.0, 2) if d2_cap > 0 else 0.0
            d2_deltas = [m['disk_2'].get('delta_24h_gb') for m in src_m if m['disk_2'].get('delta_24h_gb') is not None]
            d2_delta = round(sum(d2_deltas), 2) if d2_deltas else None
            rw2 = _calculate_runway(d2_free, d2_delta, d2_pct)

            d3_cap = round(sum(m['disk_3']['size_gb'] for m in src_m), 2)
            d3_used = round(sum(m['disk_3']['used_gb'] for m in src_m), 2)
            d3_free = round(max(0.0, d3_cap - d3_used), 2)
            d3_pct = round((d3_used / d3_cap) * 100.0, 2) if d3_cap > 0 else 0.0
            d3_deltas = [m['disk_3'].get('delta_24h_gb') for m in src_m if m['disk_3'].get('delta_24h_gb') is not None]
            d3_delta = round(sum(d3_deltas), 2) if d3_deltas else None
            rw3 = _calculate_runway(d3_free, d3_delta, d3_pct)

            disk_2 = {
                'slot': 2, 'type': lead['disk_2']['type'], 'size_gb': d2_cap, 'used_gb': d2_used,
                'free_gb': d2_free, 'percent': d2_pct,
                'delta_24h_gb': d2_delta,
                'delta_24h_pct': round((d2_delta / d2_used) * 100.0, 2) if (d2_delta is not None and d2_used > 0) else None,
                'runway_days': rw2['days'], 'runway_text': rw2['text'], 'runway_badge': rw2['badge'],
                'status': 'Critical' if d2_pct >= 90 else ('Warning' if d2_pct >= 80 else 'Healthy'),
                'is_shared': False,
            }
            disk_3 = {
                'slot': 3, 'type': lead['disk_3']['type'], 'size_gb': d3_cap, 'used_gb': d3_used,
                'free_gb': d3_free, 'percent': d3_pct,
                'delta_24h_gb': d3_delta,
                'delta_24h_pct': round((d3_delta / d3_used) * 100.0, 2) if (d3_delta is not None and d3_used > 0) else None,
                'runway_days': rw3['days'], 'runway_text': rw3['text'], 'runway_badge': rw3['badge'],
                'status': 'Critical' if d3_pct >= 90 else ('Warning' if d3_pct >= 80 else 'Healthy'),
                'is_shared': False,
            }
            local_cap = round(d2_cap + d3_cap, 2)
            local_used = round(d2_used + d3_used, 2)

        local_free = round(max(0.0, local_cap - local_used), 2)
        local_pct = round((local_used / local_cap) * 100.0, 2) if local_cap > 0 else 0.0
        deltas = [m.get('delta_24h_gb') for m in src_m if m.get('delta_24h_gb') is not None]
        delta_gb = round(sum(deltas), 2) if deltas else None
        rw = _calculate_runway(local_free, delta_gb, local_pct)

        combined_vms = []
        seen_vm_names = set()
        for m in members:
            for hv in m.get('hosted_vms', []):
                vn = (hv.get('name') or '').lower()
                if vn and vn not in seen_vm_names:
                    seen_vm_names.add(vn)
                    combined_vms.append(hv)

        down_hrs = round(max((float(m.get('unplanned_down_hrs') or 0.0) for m in members), default=0.0), 2)
        inc_cnt = max((int(m.get('incident_count') or 0) for m in members), default=0)
        if any(m.get('status') == 'Outage' for m in members):
            st = 'Outage'
        elif avg_up < target_node_sla and has_data:
            st = 'Below SLA'
        elif any(m.get('status') == 'Critical' for m in active_m):
            st = 'Critical'
        elif any(m.get('status') == 'Warning' for m in active_m) or down_hrs > 0:
            st = 'Warning'
        else:
            st = 'Healthy' if has_data else 'No Data'

        dates = [m['date'] for m in src_m if m.get('date')]
        upds = [m['updated_at'] for m in src_m if m.get('updated_at')]
        member_keys = ', '.join(m['display_name'] for m in members)
        return {
            'node_key': cluster_key,
            'node_name': cluster_name,
            'display_name': display_name,
            'full_node_label': display_name,
            'role_title': role_title,
            'hosted_systems': member_keys,
            'hosted_vms': combined_vms,
            'primary_db': primary_db,
            'server': display_name,
            'has_data': has_data,
            'uptime_percent': avg_up,
            'uptime_str': f"{avg_up}%" if has_data else 'No Data',
            'uptime_days': round(max((float(m.get('uptime_days') or 0.0) for m in src_m), default=0.0), 1),
            'uptime_status': 'Meets SLA' if avg_up >= 99.90 else ('Warning' if avg_up >= 99.0 else 'Below SLA'),
            'unplanned_down_hrs': down_hrs,
            'incident_count': inc_cnt,
            'logical_cpus': tot_cpus,
            'cpu_percent': cpu_pct,
            'memory_percent': mem_pct,
            'memory_total_gb': mem_tot,
            'memory_used_gb': mem_used,
            'disk_percent': max(disk_1['percent'], disk_2['percent'], disk_3['percent']),
            'storage_growth_gb': delta_gb,
            'storage_growth_pct': round((delta_gb / local_used * 100.0), 2) if (delta_gb is not None and local_used > 0) else None,
            'delta_24h_gb': delta_gb,
            'delta_24h_pct': round((delta_gb / local_used * 100.0), 2) if (delta_gb is not None and local_used > 0) else None,
            'runway_days': rw['days'],
            'runway_text': rw['text'],
            'runway_badge': rw['badge'],
            'disks': [disk_1, disk_2, disk_3],
            'disk_1': disk_1,
            'disk_2': disk_2,
            'disk_3': disk_3,
            'total_disk_capacity_gb': round(disk_1['size_gb'] + local_cap, 2),
            'total_disk_used_gb': round(disk_1['used_gb'] + local_used, 2),
            'total_disk_free_gb': round(disk_1['free_gb'] + local_free, 2),
            'local_disk_capacity_gb': local_cap,
            'local_disk_used_gb': local_used,
            'local_disk_free_gb': local_free,
            'local_disk_util_pct': local_pct,
            'total_disk_used_pct': round(((disk_1['used_gb'] + local_used) / (disk_1['size_gb'] + local_cap) * 100.0), 1) if (disk_1['size_gb'] + local_cap) > 0 else local_pct,
            'connections': sum(int(m.get('connections') or 0) for m in src_m),
            'threads': tot_cpus,
            'slow_queries': max((int(m.get('slow_queries') or 0) for m in src_m), default=0),
            'status': st,
            'entered_by': 'Prometheus',
            'updated_at': max(upds) if upds else None,
            'date': max(dates) if dates else None,
        }

    pve_prod_members = [p for p in proxmox_nodes if p.get('node_name') == 'Proxmox']
    pve_hq_members = [p for p in proxmox_nodes if p.get('node_name') == 'Proxmox HQ']
    pve_dr_members = [p for p in proxmox_nodes if p.get('node_name') == 'Proxmox DR']

    for c_row in (
        _consolidate_proxmox_cluster(pve_prod_members, 'Proxmox', 'Proxmox', 'Proxmox', 'Proxmox VE Production Cluster (pvenode1–3)', 'MySQL / MS SQL Server', shared_pools=False),
        _consolidate_proxmox_cluster(pve_hq_members, 'Proxmox HQ', 'Proxmox HQ', 'Proxmox HQ', 'Proxmox VE HQ Cluster (nmspvehq1–2)', 'MySQL / MS SQL / ODK-X', shared_pools=True),
        _consolidate_proxmox_cluster(pve_dr_members, 'nmspvedr01', 'Proxmox DR', 'Proxmox DR', 'Proxmox VE DR Node (nmspvedr01)', 'MySQL / Oracle DR', shared_pools=True),
    ):
        if c_row:
            consolidated_node_overview.append(c_row)

    node_overview_data = consolidated_node_overview

    def _fmt_cap_val(gb):
        try:
            val = float(gb or 0.0)
        except (TypeError, ValueError):
            val = 0.0
        if abs(val) >= 1024.0:
            return f"{round(val / 1024.0, 2)} TB"
        return f"{round(val, 1)} GB"

    for nd_item in node_overview_data + olkvm_workloads + proxmox_nodes:
        nd_item['local_used_display'] = _fmt_cap_val(nd_item.get('local_disk_used_gb'))
        nd_item['local_cap_display'] = _fmt_cap_val(nd_item.get('local_disk_capacity_gb'))
        nd_item['total_used_display'] = _fmt_cap_val(nd_item.get('total_disk_used_gb'))
        nd_item['total_cap_display'] = _fmt_cap_val(nd_item.get('total_disk_capacity_gb'))
        for d in nd_item.get('disks', []):
            d['size_display'] = _fmt_cap_val(d.get('size_gb'))
            d['used_display'] = _fmt_cap_val(d.get('used_gb'))
            d['free_display'] = _fmt_cap_val(d.get('free_gb'))
            if not d.get('runway_text'):
                d['runway_text'] = 'Baseline'
                d['runway_badge'] = 'neutral'
            elif d.get('runway_text') == '—':
                d['runway_text'] = 'Baseline'
                d['runway_badge'] = 'neutral'

    if selected_node == 'All Nodes':
        filtered_nodes = node_overview_data
    elif selected_node in ('OLKVM', 'Proxmox', 'Proxmox HQ', 'Proxmox DR'):
        filtered_nodes = [n for n in node_overview_data if n['node_name'].lower() == selected_node.lower()]
    else:
        filtered_nodes = [n for n in proxmox_nodes if n['node_key'].lower() == selected_node.lower()]
        if not filtered_nodes:
            filtered_nodes = [n for n in node_overview_data if n['node_key'].lower() == selected_node.lower()]

    scoped_node_detail = filtered_nodes[0] if (len(filtered_nodes) == 1) else None

    if selected_node == 'OLKVM' and olkvm_workloads:
        infra_host_nodes = olkvm_workloads
        is_cluster_drilldown = True
    elif selected_node == 'Proxmox' and pve_prod_members:
        infra_host_nodes = pve_prod_members
        is_cluster_drilldown = True
    elif selected_node == 'Proxmox HQ' and pve_hq_members:
        infra_host_nodes = pve_hq_members
        is_cluster_drilldown = True
    elif selected_node == 'Proxmox DR' and pve_dr_members:
        infra_host_nodes = pve_dr_members
        is_cluster_drilldown = True
    else:
        infra_host_nodes = filtered_nodes
        is_cluster_drilldown = False

    shared_storage_records = []
    seen_shared = set()
    for n in filtered_nodes:
        if not n['has_data'] or n['node_name'] in seen_shared:
            continue
        seen_shared.add(n['node_name'])
        d1 = n['disk_1']
        if d1['size_gb'] > 0:
            shared_storage_records.append({
                'cluster': n['node_name'],
                'storage_id': 'PBS' if n['node_name'] == 'Proxmox HQ' else ('PBS-Backup' if n['node_name'] == 'Proxmox DR' else ('VMSAN' if n['node_name'] == 'Proxmox' else '/nmsddbkp')),
                'type_label': d1['type'],
                'total_gb': d1['size_gb'],
                'total_tb': round(d1['size_gb'] / 1024.0, 2),
                'used_gb': d1['used_gb'],
                'free_gb': d1['free_gb'],
                'percent': d1['percent'],
                'growth_gb': d1.get('delta_24h_gb', 0.0),
                'growth_pct': d1.get('delta_24h_pct', 0.0),
                'delta_24h_gb': d1.get('delta_24h_gb', 0.0),
                'delta_24h_pct': d1.get('delta_24h_pct', 0.0),
                'runway_days': d1.get('runway_days', 9999),
                'runway_text': d1.get('runway_text', 'Stable'),
                'runway_badge': d1.get('runway_badge', 'stable'),
                'status': d1['status'],
                'date': n['date'] or today_dt,
                'updated_at': n.get('updated_at'),
            })

    # Build clean grouped capacity records (Option B: 7-Row Consolidated Storage Architecture)
    node_capacity_records = []

    # Reference dates for the report
    latest_date = today_dt
    latest_updated = None
    for n in filtered_nodes:
        if n.get('date') and (latest_date is None or n['date'] > latest_date):
            latest_date = n['date']
        if n.get('updated_at') and (latest_updated is None or n['updated_at'] > latest_updated):
            latest_updated = n['updated_at']

    prod_proxmox_nodes = [p for p in proxmox_nodes if p.get('node_name') == 'Proxmox']
    hq_proxmox_nodes = [p for p in proxmox_nodes if p.get('node_name') == 'Proxmox HQ']
    dr_proxmox_node = next((p for p in proxmox_nodes if p.get('node_name') == 'Proxmox DR'), None)

    # 1. Proxmox Shared SAN pool (VMSAN)
    pve_shared_src = next((p for p in prod_proxmox_nodes if p.get('has_data') and p['disk_1']['size_gb'] > 0), prod_proxmox_nodes[0] if prod_proxmox_nodes else None)
    vmsan_rec = None
    if pve_shared_src:
        d1 = pve_shared_src['disk_1']
        vmsan_rec = {
            'month': pve_shared_src.get('date') or latest_date,
            'date': pve_shared_src.get('date') or latest_date,
            'updated_at': pve_shared_src.get('updated_at') or latest_updated,
            'node_key': 'Proxmox',
            'node_name': 'Proxmox',
            'display_name': 'Proxmox Shared SAN',
            'hosted_systems': 'VMSAN',
            'storage_tier': 'VMSAN (Shared SAN)',
            'capacity_gb': d1['size_gb'],
            'used_gb': d1['used_gb'],
            'free_gb': d1['free_gb'],
            'used_percent': d1['percent'],
            'growth_gb': d1.get('delta_24h_gb'),
            'growth_percent': d1.get('delta_24h_pct'),
            'delta_24h_gb': d1.get('delta_24h_gb'),
            'delta_24h_percent': d1.get('delta_24h_pct'),
            'runway_days': d1.get('runway_days', 9999),
            'runway_text': d1.get('runway_text', 'Stable'),
            'runway_badge': d1.get('runway_badge', 'stable'),
            'has_data': pve_shared_src.get('has_data', False),
            'is_shared': True,
        }

    # 2. OLKVM Shared NFS pool (/nmsddbkp)
    olkvm_shared_src = infra_w if infra_w else (ebs_w if ebs_w else None)
    nmsddbkp_rec = None
    if olkvm_shared_src:
        d1 = olkvm_shared_src['disk_1']
        nmsddbkp_rec = {
            'month': olkvm_shared_src.get('date') or latest_date,
            'date': olkvm_shared_src.get('date') or latest_date,
            'updated_at': olkvm_shared_src.get('updated_at') or latest_updated,
            'node_key': 'OLKVM',
            'node_name': 'OLKVM',
            'display_name': 'OLKVM Shared NFS',
            'hosted_systems': '/nmsddbkp',
            'storage_tier': '/nmsddbkp (Shared NFS)',
            'capacity_gb': d1['size_gb'],
            'used_gb': d1['used_gb'],
            'free_gb': d1['free_gb'],
            'used_percent': d1['percent'],
            'growth_gb': d1.get('delta_24h_gb'),
            'growth_percent': d1.get('delta_24h_pct'),
            'delta_24h_gb': d1.get('delta_24h_gb'),
            'delta_24h_percent': d1.get('delta_24h_pct'),
            'runway_days': d1.get('runway_days', 9999),
            'runway_text': d1.get('runway_text', 'Stable'),
            'runway_badge': d1.get('runway_badge', 'stable'),
            'has_data': olkvm_shared_src.get('has_data', False),
            'is_shared': True,
        }

    # 3. Oracle Local Data volumes (/data, /u01, /) - nmsinfra (disk_3)
    u01_rec = None
    if infra_w:
        d2 = infra_w['disk_3']
        u01_rec = {
            'month': infra_w.get('date') or latest_date,
            'date': infra_w.get('date') or latest_date,
            'updated_at': infra_w.get('updated_at') or latest_updated,
            'node_key': 'nmsinfra',
            'node_name': 'OLKVM',
            'display_name': 'Oracle DB (nmsinfra)',
            'hosted_systems': 'nmsinfra',
            'storage_tier': d2['type'] or 'Local XFS (/data, /u01, /)',
            'capacity_gb': d2['size_gb'],
            'used_gb': d2['used_gb'],
            'free_gb': d2['free_gb'],
            'used_percent': d2['percent'],
            'growth_gb': d2.get('delta_24h_gb'),
            'growth_percent': d2.get('delta_24h_pct'),
            'delta_24h_gb': d2.get('delta_24h_gb'),
            'delta_24h_percent': d2.get('delta_24h_pct'),
            'runway_days': d2.get('runway_days', 9999),
            'runway_text': d2.get('runway_text', 'Stable'),
            'runway_badge': d2.get('runway_badge', 'stable'),
            'has_data': infra_w.get('has_data', False),
            'is_shared': False,
        }

    # 4. Oracle Fast Recovery Area (/fra) - nmsinfra (disk_2)
    fra_rec = None
    if infra_w:
        d3 = infra_w['disk_2']
        fra_rec = {
            'month': infra_w.get('date') or latest_date,
            'date': infra_w.get('date') or latest_date,
            'updated_at': infra_w.get('updated_at') or latest_updated,
            'node_key': 'nmsinfra',
            'node_name': 'OLKVM',
            'display_name': 'Oracle DB (nmsinfra)',
            'hosted_systems': 'nmsinfra',
            'storage_tier': d3['type'] or '/fra (Recovery Area)',
            'capacity_gb': d3['size_gb'],
            'used_gb': d3['used_gb'],
            'free_gb': d3['free_gb'],
            'used_percent': d3['percent'],
            'growth_gb': d3.get('delta_24h_gb'),
            'growth_percent': d3.get('delta_24h_pct'),
            'delta_24h_gb': d3.get('delta_24h_gb'),
            'delta_24h_percent': d3.get('delta_24h_pct'),
            'runway_days': d3.get('runway_days', 9999),
            'runway_text': d3.get('runway_text', 'Stable'),
            'runway_badge': d3.get('runway_badge', 'stable'),
            'has_data': infra_w.get('has_data', False),
            'is_shared': False,
        }

    # 5. Oracle Staging volume (/stagearea) - nmsebs
    stage_rec = None
    if ebs_w:
        d2 = ebs_w['disk_2']
        stage_rec = {
            'month': ebs_w.get('date') or latest_date,
            'date': ebs_w.get('date') or latest_date,
            'updated_at': ebs_w.get('updated_at') or latest_updated,
            'node_key': 'nmsebs',
            'node_name': 'OLKVM',
            'display_name': 'Oracle EBS App (nmsebs)',
            'hosted_systems': 'nmsebs',
            'storage_tier': d2['type'] or '/stagearea (Staging)',
            'capacity_gb': d2['size_gb'],
            'used_gb': d2['used_gb'],
            'free_gb': d2['free_gb'],
            'used_percent': d2['percent'],
            'growth_gb': d2.get('delta_24h_gb'),
            'growth_percent': d2.get('delta_24h_pct'),
            'delta_24h_gb': d2.get('delta_24h_gb'),
            'delta_24h_percent': d2.get('delta_24h_pct'),
            'runway_days': d2.get('runway_days', 9999),
            'runway_text': d2.get('runway_text', 'Stable'),
            'runway_badge': d2.get('runway_badge', 'stable'),
            'has_data': ebs_w.get('has_data', False),
            'is_shared': False,
        }

    # 6. Oracle EBS Middleware & OS volume (/fmw, /) - nmsebs
    fmw_rec = None
    if ebs_w:
        d3 = ebs_w['disk_3']
        fmw_rec = {
            'month': ebs_w.get('date') or latest_date,
            'date': ebs_w.get('date') or latest_date,
            'updated_at': ebs_w.get('updated_at') or latest_updated,
            'node_key': 'nmsebs',
            'node_name': 'OLKVM',
            'display_name': 'Oracle EBS App (nmsebs)',
            'hosted_systems': 'nmsebs',
            'storage_tier': d3['type'] or '/fmw, / (Middleware & OS)',
            'capacity_gb': d3['size_gb'],
            'used_gb': d3['used_gb'],
            'free_gb': d3['free_gb'],
            'used_percent': d3['percent'],
            'growth_gb': d3.get('delta_24h_gb'),
            'growth_percent': d3.get('delta_24h_pct'),
            'delta_24h_gb': d3.get('delta_24h_gb'),
            'delta_24h_percent': d3.get('delta_24h_pct'),
            'runway_days': d3.get('runway_days', 9999),
            'runway_text': d3.get('runway_text', 'Stable'),
            'runway_badge': d3.get('runway_badge', 'stable'),
            'has_data': ebs_w.get('has_data', False),
            'is_shared': False,
        }

    # 7. Proxmox Host Local Pools summary (pvenode1, pvenode2, pvenode3 local-lvm & root)
    pve_local_summary_rec = None
    if prod_proxmox_nodes:
        tot_pve_local_cap = round(sum(p['disk_2']['size_gb'] + p['disk_3']['size_gb'] for p in prod_proxmox_nodes), 2)
        tot_pve_local_used = round(sum(p['disk_2']['used_gb'] + p['disk_3']['used_gb'] for p in prod_proxmox_nodes), 2)
        tot_pve_local_free = round(max(0.0, tot_pve_local_cap - tot_pve_local_used), 2)
        tot_pve_local_pct = round((tot_pve_local_used / tot_pve_local_cap * 100.0), 2) if tot_pve_local_cap > 0 else 0.0
        pve_deltas = [p.get('delta_24h_gb') for p in prod_proxmox_nodes if p.get('delta_24h_gb') is not None]
        tot_pve_delta = round(sum(pve_deltas), 2) if pve_deltas else None
        tot_pve_delta_pct = round((tot_pve_delta / tot_pve_local_used) * 100.0, 2) if (tot_pve_delta is not None and tot_pve_local_used > 0) else None
        pve_rw = _calculate_runway(tot_pve_local_free, tot_pve_delta, tot_pve_local_pct)
        pve_local_summary_rec = {
            'month': prod_proxmox_nodes[0].get('date') or latest_date,
            'date': prod_proxmox_nodes[0].get('date') or latest_date,
            'updated_at': prod_proxmox_nodes[0].get('updated_at') or latest_updated,
            'node_key': 'Proxmox',
            'node_name': 'Proxmox',
            'display_name': 'Proxmox Nodes 1–3 (Local)',
            'hosted_systems': 'pvenode1, pvenode2, pvenode3',
            'storage_tier': 'Local Disks (root & lvm)',
            'capacity_gb': tot_pve_local_cap,
            'used_gb': tot_pve_local_used,
            'free_gb': tot_pve_local_free,
            'used_percent': tot_pve_local_pct,
            'growth_gb': tot_pve_delta,
            'growth_percent': tot_pve_delta_pct,
            'delta_24h_gb': tot_pve_delta,
            'delta_24h_percent': tot_pve_delta_pct,
            'runway_days': pve_rw['days'],
            'runway_text': pve_rw['text'],
            'runway_badge': pve_rw['badge'],
            'has_data': any(p.get('has_data') for p in prod_proxmox_nodes),
            'is_shared': False,
        }

    # 8. Proxmox DR Pools (nmspvedr01: PBS-Backup, Ceph SSD, Ceph HDD)
    dr_cap_records = []
    if dr_proxmox_node and dr_proxmox_node.get('has_data'):
        for idx_d, d in enumerate((dr_proxmox_node['disk_1'], dr_proxmox_node['disk_2'], dr_proxmox_node['disk_3'])):
            if d['size_gb'] > 0:
                dr_cap_records.append({
                    'month': dr_proxmox_node.get('date') or latest_date,
                    'date': dr_proxmox_node.get('date') or latest_date,
                    'updated_at': dr_proxmox_node.get('updated_at') or latest_updated,
                    'node_key': 'nmspvedr01',
                    'node_name': 'Proxmox DR',
                    'display_name': 'Proxmox DR (nmspvedr01)',
                    'hosted_systems': 'nmspvedr01',
                    'storage_tier': d['type'],
                    'capacity_gb': d['size_gb'],
                    'used_gb': d['used_gb'],
                    'free_gb': d['free_gb'],
                    'used_percent': d['percent'],
                    'growth_gb': d.get('delta_24h_gb'),
                    'growth_percent': d.get('delta_24h_pct'),
                    'delta_24h_gb': d.get('delta_24h_gb'),
                    'delta_24h_percent': d.get('delta_24h_pct'),
                    'runway_days': d.get('runway_days', 9999),
                    'runway_text': d.get('runway_text', 'Stable'),
                    'runway_badge': d.get('runway_badge', 'stable'),
                    'has_data': True,
                    'is_shared': (idx_d == 0),
                })

    # 8b. Proxmox HQ Pools (nmspvehq1..2: PBS, Ceph SSD, HQ HDD & Local Pools)
    hq_cap_records = []
    hq_active_src = next((p for p in hq_proxmox_nodes if p.get('has_data')), None)
    if hq_active_src:
        for idx_d, d in enumerate((hq_active_src['disk_1'], hq_active_src['disk_2'], hq_active_src['disk_3'])):
            if d['size_gb'] > 0:
                hq_cap_records.append({
                    'month': hq_active_src.get('date') or latest_date,
                    'date': hq_active_src.get('date') or latest_date,
                    'updated_at': hq_active_src.get('updated_at') or latest_updated,
                    'node_key': 'Proxmox HQ',
                    'node_name': 'Proxmox HQ',
                    'display_name': 'Proxmox HQ (nmspvehq1–2)',
                    'hosted_systems': 'nmspvehq1, nmspvehq2',
                    'storage_tier': d['type'],
                    'capacity_gb': d['size_gb'],
                    'used_gb': d['used_gb'],
                    'free_gb': d['free_gb'],
                    'used_percent': d['percent'],
                    'growth_gb': d.get('delta_24h_gb'),
                    'growth_percent': d.get('delta_24h_pct'),
                    'delta_24h_gb': d.get('delta_24h_gb'),
                    'delta_24h_percent': d.get('delta_24h_pct'),
                    'runway_days': d.get('runway_days', 9999),
                    'runway_text': d.get('runway_text', 'Stable'),
                    'runway_badge': d.get('runway_badge', 'stable'),
                    'has_data': True,
                    'is_shared': (idx_d == 0),
                })

    # 9. Ceph Cluster Summaries (Ceph DR & Ceph HQ)
    def _build_ceph_summary(server_key, label_prefix, default_cluster, allowed_scopes):
        if selected_node not in allowed_scopes:
            return None
        c_rec = None
        try:
            c_rec = ServerHealth.objects.filter(
                server__iexact=server_key, date__gte=start_of_month, date__lt=next_month
            ).order_by('-date', '-updated_at', '-id').first()
            if not c_rec:
                c_rec = ServerHealth.objects.filter(
                    server__iexact=server_key, date__lt=next_month
                ).order_by('-date', '-updated_at', '-id').first()
        except Exception:
            c_rec = None
        if not c_rec:
            return None
        return {
            'label': label_prefix,
            'cluster': default_cluster,
            'status': c_rec.status or 'Healthy',
            'summary_text': c_rec.hosted_systems or '',
            'osds_up': int(c_rec.connections or 0),
            'osds_total': int(c_rec.threads or 0),
            'mons_up': int(c_rec.slow_queries or 0),
            'raw_total_gb': float(c_rec.disk_1_size_gb or 0.0),
            'raw_used_gb': float(c_rec.disk_1_used_gb or 0.0),
            'raw_percent': float(c_rec.disk_1_percent or 0.0),
            'hdd_total_gb': float(c_rec.disk_2_size_gb or 0.0),
            'hdd_used_gb': float(c_rec.disk_2_used_gb or 0.0),
            'hdd_percent': float(c_rec.disk_2_percent or 0.0),
            'ssd_total_gb': float(c_rec.disk_3_size_gb or 0.0),
            'ssd_used_gb': float(c_rec.disk_3_used_gb or 0.0),
            'ssd_percent': float(c_rec.disk_3_percent or 0.0),
            'updated_at': c_rec.updated_at,
        }

    ceph_dr_summary = _build_ceph_summary('ceph-dr', 'Ceph DR', 'nmspvedrcluster', ('All Nodes', 'Proxmox DR', 'nmspvedr01'))
    ceph_hq_summary = _build_ceph_summary('ceph-hq', 'Ceph HQ', 'nmshqcluster', ('All Nodes', 'Proxmox HQ', 'nmspvehq1', 'nmspvehq2'))
    ceph_summaries = [c for c in (ceph_hq_summary, ceph_dr_summary) if c]

    infra_storage_pools = []
    for sr in shared_storage_records:
        if sr.get('cluster') in ('OLKVM', 'Proxmox') and sr.get('total_gb', 0) > 0:
            infra_storage_pools.append({
                'label': f"{sr['cluster']} {sr['storage_id']}",
                'detail': f"{sr['used_gb']} / {sr['total_gb']} GB ({sr['type_label']})",
                'percent': round(float(sr.get('percent') or 0.0), 2),
                'is_ceph': False,
            })
    for cs in ceph_summaries:
        infra_storage_pools.append({
            'label': f"{cs['label']} SSD Pool",
            'detail': f"{cs['ssd_used_gb']} / {cs['ssd_total_gb']} GB",
            'percent': round(float(cs.get('ssd_percent') or 0.0), 2),
            'is_ceph': True,
        })
        infra_storage_pools.append({
            'label': f"{cs['label']} HDD Pool",
            'detail': f"{cs['hdd_used_gb']} / {cs['hdd_total_gb']} GB",
            'percent': round(float(cs.get('hdd_percent') or 0.0), 2),
            'is_ceph': True,
        })

    # Scope dispatch
    if selected_node == 'All Nodes':
        for r in [vmsan_rec, nmsddbkp_rec, u01_rec, fra_rec, stage_rec, fmw_rec, pve_local_summary_rec] + hq_cap_records + dr_cap_records:
            if r:
                node_capacity_records.append(r)
    elif selected_node == 'OLKVM':
        for r in [nmsddbkp_rec, u01_rec, fra_rec, stage_rec, fmw_rec]:
            if r:
                node_capacity_records.append(r)
    elif selected_node == 'Proxmox':
        for r in [vmsan_rec, pve_local_summary_rec]:
            if r:
                node_capacity_records.append(r)
    elif selected_node in ('Proxmox HQ', 'nmspvehq1', 'nmspvehq2'):
        node_capacity_records.extend(hq_cap_records)
    elif selected_node in ('Proxmox DR', 'nmspvedr01'):
        node_capacity_records.extend(dr_cap_records)
    elif 'infra' in selected_node.lower():
        for r in [nmsddbkp_rec, u01_rec, fra_rec]:
            if r:
                node_capacity_records.append(r)
    elif 'ebs' in selected_node.lower():
        for r in [nmsddbkp_rec, stage_rec, fmw_rec]:
            if r:
                node_capacity_records.append(r)
    else:
        # Specific individual node (e.g. pvenode1, pvenode2, pvenode3)
        matched_pve = next((p for p in proxmox_nodes if p['node_key'].lower() == selected_node.lower() or selected_node.lower() in p['node_key'].lower()), None)
        if matched_pve:
            if vmsan_rec:
                node_capacity_records.append(vmsan_rec)
            for d in (matched_pve['disk_2'], matched_pve['disk_3']):
                node_capacity_records.append({
                    'month': matched_pve.get('date') or latest_date,
                    'date': matched_pve.get('date') or latest_date,
                    'updated_at': matched_pve.get('updated_at') or latest_updated,
                    'node_key': matched_pve['node_key'],
                    'node_name': matched_pve['node_name'],
                    'display_name': matched_pve['display_name'],
                    'hosted_systems': matched_pve['hosted_systems'],
                    'storage_tier': d['type'],
                    'capacity_gb': d['size_gb'],
                    'used_gb': d['used_gb'],
                    'free_gb': d['free_gb'],
                    'used_percent': d['percent'],
                    'growth_gb': d.get('delta_24h_gb'),
                    'growth_percent': d.get('delta_24h_pct'),
                    'delta_24h_gb': d.get('delta_24h_gb'),
                    'delta_24h_percent': d.get('delta_24h_pct'),
                    'runway_days': d.get('runway_days', 9999),
                    'runway_text': d.get('runway_text', 'Stable'),
                    'runway_badge': d.get('runway_badge', 'stable'),
                    'has_data': matched_pve.get('has_data', False),
                    'is_shared': False,
                })

    active_nodes = [n for n in filtered_nodes if n['has_data']]
    avg_node_up = 0.0
    if active_nodes:
        avg_node_up = round(sum(n['uptime_percent'] for n in active_nodes) / len(active_nodes), 2)
        kpi_node_uptime = f"{avg_node_up}%"
        healthy_nodes = sum(1 for n in active_nodes if n['status'] == 'Healthy')
        kpi_nodes_healthy = f"{healthy_nodes}/{len(filtered_nodes)} Healthy"
    else:
        kpi_node_uptime = "No Data"
        kpi_nodes_healthy = f"0/{len(filtered_nodes)} Synced"

    kpi_total_logical_cpus = sum(n['logical_cpus'] for n in filtered_nodes)
    kpi_total_ram_gb = round(sum(n['memory_total_gb'] for n in filtered_nodes), 1)
    kpi_used_ram_gb = round(sum(n['memory_used_gb'] for n in filtered_nodes), 1)

    if selected_node == 'All Nodes':
        kpi_compute_subtext = "OLKVM & Proxmox compute"
    elif selected_node == 'Proxmox':
        kpi_compute_subtext = "Proxmox cluster compute"
    elif selected_node == 'Proxmox HQ':
        kpi_compute_subtext = "Proxmox HQ compute"
    elif selected_node == 'Proxmox DR':
        kpi_compute_subtext = "Proxmox DR compute"
    elif selected_node == 'OLKVM':
        kpi_compute_subtext = "OLKVM compute"
    else:
        kpi_compute_subtext = f"{selected_node} compute"

    seen_shared_clusters = set()
    dedup_total_gb = 0.0
    dedup_used_gb = 0.0
    for n in filtered_nodes:
        if not n['has_data']:
            continue
        dedup_total_gb += n['disk_2']['size_gb'] + n['disk_3']['size_gb']
        dedup_used_gb += n['disk_2']['used_gb'] + n['disk_3']['used_gb']
        if n['node_name'] not in seen_shared_clusters:
            seen_shared_clusters.add(n['node_name'])
            dedup_total_gb += n['disk_1']['size_gb']
            dedup_used_gb += n['disk_1']['used_gb']

    kpi_total_storage_gb = round(dedup_total_gb, 1)
    kpi_used_storage_gb = round(dedup_used_gb, 1)
    kpi_free_storage_gb = round(max(0.0, kpi_total_storage_gb - kpi_used_storage_gb), 1)
    kpi_storage_used_pct = (
        round((kpi_used_storage_gb / kpi_total_storage_gb) * 100.0, 1)
        if kpi_total_storage_gb > 0
        else (round(sum(n['disk_percent'] for n in active_nodes) / len(active_nodes), 1) if active_nodes else 0.0)
    )

    today_date = target_month_dt.replace(day=1)
    target_node_sla = 99.90
    node_trend_months = []

    for i in range(5, -1, -1):
        m_year = today_date.year
        m_month = today_date.month - i
        while m_month <= 0:
            m_month += 12
            m_year -= 1
        t_month = today_date.replace(year=m_year, month=m_month)

        month_qs = ServerHealth.objects.filter(date__year=t_month.year, date__month=t_month.month)
        if selected_node == 'OLKVM':
            month_qs = month_qs.filter(
                Q(node_name__iexact='OLKVM')
                | Q(server__icontains='infra')
                | Q(server__icontains='ebs')
                | Q(server__icontains='nmsinfra')
                | Q(server__icontains='nmsebs')
            )
        elif selected_node == 'Proxmox':
            month_qs = month_qs.filter(Q(node_name__iexact='Proxmox') | Q(server__icontains='pvenode'))
        elif selected_node == 'Proxmox HQ':
            month_qs = month_qs.filter(Q(node_name__iexact='Proxmox HQ') | Q(server__icontains='nmspvehq'))
        elif selected_node == 'Proxmox DR':
            month_qs = month_qs.filter(Q(node_name__iexact='Proxmox DR') | Q(server__icontains='nmspvedr'))
        elif selected_node != 'All Nodes':
            month_qs = month_qs.filter(server__iexact=selected_node)

        if t_month == target_month_dt and active_nodes:
            val = avg_node_up
            ram_val = round(sum(float(n.get('memory_percent', 0) or 0) for n in active_nodes) / len(active_nodes), 1)
            cpu_val = round(sum(float(n.get('cpu_percent', 0) or 0) for n in active_nodes) / len(active_nodes), 1)
            has_m_data = True
        elif t_month.year < 2026 or (t_month.year == 2026 and t_month.month < 10):
            # Prior to October 2026, no confirmed telemetry was commissioned
            val = 0.0
            ram_val = 0.0
            cpu_val = 0.0
            has_m_data = False
        elif month_qs.exists():
            prom_qs = month_qs.filter(entered_by='Prometheus')
            eff_qs = prom_qs if prom_qs.exists() else month_qs
            agg_m = eff_qs.aggregate(Avg('uptime_percent'), Avg('memory_percent'), Avg('cpu_percent'))
            avg_up = agg_m['uptime_percent__avg']
            val = round(float(avg_up), 2) if avg_up is not None else 100.0
            ram_val = round(float(agg_m['memory_percent__avg'] or 0.0), 1)
            cpu_val = round(float(agg_m['cpu_percent__avg'] or 0.0), 1)
            has_m_data = True
        else:
            val = 0.0
            ram_val = 0.0
            cpu_val = 0.0
            has_m_data = False

        node_trend_months.append({
            'name': t_month.strftime('%b'),
            'value': val,
            'ram_pct': ram_val,
            'cpu_pct': cpu_val,
            'has_data': has_m_data,
        })

    first_active_idx = next((idx for idx, m in enumerate(node_trend_months) if m['has_data']), None)
    if first_active_idx is not None and first_active_idx > 0:
        node_trend_months = node_trend_months[first_active_idx:]

    valid_vals = [m['value'] for m in node_trend_months if m['has_data'] and m['value'] > 0.0]
    node_trend_recent_avg = round(sum(valid_vals) / len(valid_vals), 2) if valid_vals else 100.0
    valid_rams = [m['ram_pct'] for m in node_trend_months if m['has_data']]
    node_trend_ram_avg = round(sum(valid_rams) / len(valid_rams), 1) if valid_rams else 0.0
    valid_cpus = [m['cpu_pct'] for m in node_trend_months if m['has_data']]
    node_trend_cpu_avg = round(sum(valid_cpus) / len(valid_cpus), 1) if valid_cpus else 0.0

    min_v = min((valid_vals or [100.0]) + [target_node_sla])
    y_min = math.floor(min_v - 0.2) if min_v < 98.0 else 98.0
    y_max = 100.0
    y_range = max(0.1, y_max - y_min)

    pts = []
    n_step = 315 / max(1, len(node_trend_months) - 1) if len(node_trend_months) > 1 else 0
    for idx, m in enumerate(node_trend_months):
        x = round(42 + idx * n_step, 1)
        m['x'] = x
        if m['has_data'] and m['value'] > 0.0:
            y = 22 + (100.0 - m['value']) * 96 / y_range
            pts.append(f"{x},{y}")
            m['y'] = y
            m['text_y'] = y - 7
        else:
            m['y'] = 118
            m['text_y'] = 110

    node_trend_polyline_points = " ".join(pts) if len(pts) > 1 else ""
    node_trend_area_points = ""
    if len(pts) > 1:
        first_pt = pts[0].split(',')
        last_pt = pts[-1].split(',')
        node_trend_area_points = f"{first_pt[0]},118 {node_trend_polyline_points} {last_pt[0]},118"
    node_sla_y_coord = 22 + (100.0 - target_node_sla) * 96 / y_range

    node_attention_items = []

    def _infer_node_scope(target_txt):
        tl = (target_txt or '').lower()
        if 'hq' in tl or 'ceph-hq' in tl:
            return 'Proxmox HQ'
        if 'dr' in tl or 'ceph-dr' in tl:
            return 'Proxmox DR'
        if 'pve' in tl or 'proxmox' in tl:
            return 'Proxmox'
        if 'olkvm' in tl or 'infra' in tl or 'ebs' in tl:
            return 'OLKVM'
        return None

    # 1. Staging review alerts (Infrastructure scope)
    infra_staging_qs = IncidentStaging.objects.filter(
        status='Awaiting Review',
        created_at__lte=period_end_dt
    ).filter(Q(category='Infrastructure') | Q(database='Infrastructure'))
    if selected_node != 'All Nodes':
        infra_staging_qs = infra_staging_qs.filter(
            Q(node_name__iexact=selected_node) | Q(system__icontains=selected_node) |
            (Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM']) if selected_node == 'OLKVM' else Q())
        )
    infra_staging_count = infra_staging_qs.count()
    if infra_staging_count > 0:
        node_attention_items.append({
            'type': 'warning',
            'url_name': 'incident_staging_list',
            'message': f"Staging Area: {infra_staging_count} infrastructure alert(s) awaiting SysAdmin review."
        })

    # 2. Open / In Progress Incidents (Infrastructure scope)
    infra_active_incidents = IncidentRegister.objects.filter(
        status__in=['Open', 'In Progress'],
        date__lt=next_month
    ).filter(Q(category='Infrastructure') | Q(database='Infrastructure')).order_by('-created_at')
    if selected_node != 'All Nodes':
        infra_active_incidents = infra_active_incidents.filter(
            Q(node_name__iexact=selected_node) | Q(system__icontains=selected_node) |
            (Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM']) if selected_node == 'OLKVM' else Q())
        )
    for inc in infra_active_incidents:
        inc_target = inc.node_name or inc.system or 'Infrastructure'
        inc_ticket = inc.ticket or f"INC-{inc.id}"
        node_attention_items.append({
            'type': 'danger',
            'action_kind': 'incident',
            'scope': _infer_node_scope(inc_target),
            'title': f"Open Incident: {inc_ticket} ({inc_target})",
            'meta': f"{inc.severity} Priority \u00b7 {inc.status}",
            'detail': inc.root_cause or inc.impact or f"Active incident {inc_ticket} affecting {inc_target}.",
            'hint': "Open the Incident Register to review live troubleshooting notes and resolution updates.",
            'message': f"Open Incident: {inc_ticket} ({inc_target}) &mdash; {inc.severity} priority."
        })

    # 3. Resolved Outages in selected period (Infrastructure scope)
    infra_resolved_incidents = IncidentRegister.objects.filter(
        month_inc_filter,
        status__in=['Resolved', 'Closed'],
        planned=False
    ).filter(Q(category='Infrastructure') | Q(database='Infrastructure')).order_by('-date', '-created_at')
    if selected_node != 'All Nodes':
        infra_resolved_incidents = infra_resolved_incidents.filter(
            Q(node_name__iexact=selected_node) | Q(system__icontains=selected_node) |
            (Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM']) if selected_node == 'OLKVM' else Q())
        )
    for inc in infra_resolved_incidents:
        inc_target = inc.node_name or inc.system or 'Infrastructure'
        inc_ticket = inc.ticket or f"INC-{inc.id}"
        node_attention_items.append({
            'type': 'warning',
            'action_kind': 'incident',
            'scope': _infer_node_scope(inc_target),
            'title': f"Resolved Outage: {inc_ticket} ({inc_target})",
            'meta': f"{inc.duration_hrs or 0}h downtime \u00b7 {inc.date.strftime('%d %b %Y')}",
            'detail': inc.root_cause or inc.resolution or f"Resolved outage {inc_ticket} recorded {inc.duration_hrs or 0}h downtime.",
            'hint': "Open the Incident Register for full RCA and SLA downtime impact.",
            'message': f"Resolved Outage: <strong>{inc_ticket} ({inc_target})</strong> &mdash; {inc.duration_hrs or 0} hrs downtime on {inc.date.strftime('%d %b %Y')}."
        })
    # Build Guest Virtual Machine Fleet status summary
    vm_fleet_info = _get_guest_vm_fleet_summary(selected_node=selected_node, target_month_dt=target_month_dt, start_date=start_date, end_date=end_date)
    guest_vms_summary = vm_fleet_info['vms']
    guest_vm_kpis = vm_fleet_info['kpis']

    now_utc = timezone.now()
    is_live_window = (period_end_dt.date() >= today_dt)
    ref_utc = now_utc if is_live_window else period_end_dt
    stale_timestamps = []

    def _is_fresh_ts(ts, max_hours=24):
        if not ts:
            return True
        if timezone.is_naive(ts):
            ts = timezone.make_aware(ts, timezone.get_current_timezone())
        if not is_live_window:
            # In historical window views, inspect period-end telemetry rather than suppressing alerts as stale
            return True
        if (ref_utc - ts).total_seconds() > max_hours * 3600:
            stale_timestamps.append(ts)
            return False
        return True

    for ceph_s in ceph_summaries:
        if ceph_s['status'] in ('Warning', 'Critical') and _is_fresh_ts(ceph_s.get('updated_at')):
            c_scope = 'Proxmox HQ' if ceph_s['label'] == 'Ceph HQ' else 'Proxmox DR'
            node_attention_items.append({
                'type': 'danger' if ceph_s['status'] == 'Critical' else 'warning',
                'action_kind': 'ceph',
                'scope': c_scope,
                'title': f"{ceph_s['label']} Cluster Health ({ceph_s['cluster']})",
                'meta': f"{ceph_s['osds_up']}/{ceph_s['osds_total']} OSDs \u00b7 {ceph_s['mons_up']} Mon(s) \u00b7 SSD {ceph_s['ssd_percent']}% / HDD {ceph_s['hdd_percent']}%",
                'detail': ceph_s['summary_text'],
                'hint': f"Run 'ceph health detail' on {ceph_s['cluster']} to inspect degraded or un-scrubbed PGs and rebalance/scrub status.",
                'message': f"<strong>{ceph_s['label']} ({ceph_s['cluster']}):</strong> {ceph_s['summary_text']}",
            })
    seen_backup_clusters = set()
    for n in filtered_nodes:
        display_label = f"OLKVM ({n['hosted_systems']})" if n['node_name'] == 'OLKVM' else (f"{n['node_name']} ({n['display_name']})" if n['node_name'].startswith('Proxmox') else n['display_name'])
        if not n['has_data']:
            node_attention_items.append({
                'type': 'warning',
                'action_kind': 'node_sla',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 No Telemetry",
                'meta': 'Prometheus Target Sync Pending',
                'detail': f"No Prometheus telemetry samples were found for {display_label} in the selected period.",
                'hint': "Verify node_exporter / pve_exporter reachability in Prometheus targets and trigger sync_prometheus.",
                'message': f"<strong>{display_label}:</strong> No Prometheus telemetry synced yet.",
            })
            continue

        if not _is_fresh_ts(n.get('updated_at')):
            continue

        if n['node_name'] in ('Proxmox', 'Proxmox HQ', 'Proxmox DR') and int(n.get('slow_queries') or 0) > 0:
            if n['node_name'] not in seen_backup_clusters:
                seen_backup_clusters.add(n['node_name'])
                unbacked_cnt = int(n['slow_queries'])
                node_attention_items.append({
                    'type': 'warning',
                    'action_kind': 'backup',
                    'scope': n['node_name'],
                    'title': f"{n['node_name']} Backup Coverage Alert",
                    'meta': f"{unbacked_cnt} Guest VM(s) Uncovered",
                    'detail': f"Proxmox VE Exporter reports {unbacked_cnt} guest VM(s) in {n['node_name']} without active PBS / vzdump backup job coverage.",
                    'hint': f"Open Proxmox VE > Datacenter > Backup for {n['node_name']} to include excluded/new guests in scheduled backup jobs, or inspect cluster VMs below.",
                    'message': f"<strong>{n['node_name']} Backups:</strong> {unbacked_cnt} guest VM(s) flagged without Proxmox backup coverage.",
                })

        if n['uptime_percent'] < target_node_sla:
            node_attention_items.append({
                'type': 'danger',
                'action_kind': 'node_sla',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 SLA Breach",
                'meta': f"Uptime {n['uptime_percent']}% (Target \u2265 {target_node_sla}%)",
                'detail': f"Recorded availability ({n['uptime_percent']}%) for {display_label} fell below the {target_node_sla}% SLA threshold ({n['unplanned_down_hrs']}h outage, {n['incident_count']} incident(s)).",
                'hint': "Review incident register entries and host availability logs for this cluster.",
                'message': f"<strong>{display_label} Uptime:</strong> Node availability ({n['uptime_percent']}%) is below the {target_node_sla}% SLA target.",
            })

        if n['cpu_percent'] > 90:
            node_attention_items.append({
                'type': 'danger',
                'action_kind': 'node_cpu',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 Critical CPU Load",
                'meta': f"CPU {n['cpu_percent']}% \u00b7 {n['logical_cpus']} vCPUs",
                'detail': f"Host CPU utilization reached {n['cpu_percent']}% (> 90% critical threshold).",
                'hint': "Inspect member hosts and top CPU guest VMs inside this cluster.",
                'message': f"<strong>{display_label} CPU Critical:</strong> CPU utilisation is at {n['cpu_percent']}% (&gt; 90% threshold).",
            })
        elif n['cpu_percent'] > 75:
            node_attention_items.append({
                'type': 'warning',
                'action_kind': 'node_cpu',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 Elevated CPU Load",
                'meta': f"CPU {n['cpu_percent']}% \u00b7 {n['logical_cpus']} vCPUs",
                'detail': f"Host CPU utilization reached {n['cpu_percent']}% (> 75% warning threshold).",
                'hint': "Inspect member hosts and top CPU guest VMs inside this cluster.",
                'message': f"<strong>{display_label} CPU Warning:</strong> Elevated CPU utilisation at {n['cpu_percent']}%.",
            })

        if n['memory_percent'] > 90:
            node_attention_items.append({
                'type': 'danger',
                'action_kind': 'node_ram',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 Critical Memory Usage",
                'meta': f"RAM {n['memory_percent']}% ({n['memory_used_gb']}/{n['memory_total_gb']} GB)",
                'detail': f"Cluster RAM usage is at {n['memory_percent']}% ({n['memory_used_gb']} of {n['memory_total_gb']} GB allocated).",
                'hint': "Review member host RAM balance and top memory-consuming VMs.",
                'message': f"<strong>{display_label} Memory Critical:</strong> RAM usage is at {n['memory_percent']}% ({n['memory_used_gb']}/{n['memory_total_gb']} GB).",
            })
        elif n['memory_percent'] > 80:
            node_attention_items.append({
                'type': 'warning',
                'action_kind': 'node_ram',
                'scope': n['node_name'],
                'title': f"{display_label} \u2014 High Memory Usage",
                'meta': f"RAM {n['memory_percent']}% ({n['memory_used_gb']}/{n['memory_total_gb']} GB)",
                'detail': f"Cluster RAM usage is at {n['memory_percent']}% ({n['memory_used_gb']} of {n['memory_total_gb']} GB allocated).",
                'hint': "Review member host RAM balance and top memory-consuming VMs.",
                'message': f"<strong>{display_label} Memory Warning:</strong> RAM usage is at {n['memory_percent']}% ({n['memory_used_gb']}/{n['memory_total_gb']} GB).",
            })

        for d in n['disks']:
            disk_lbl = f"{display_label} \u2014 {d['type']}"
            if d['percent'] > 90:
                node_attention_items.append({
                    'type': 'danger',
                    'action_kind': 'node_disk',
                    'scope': n['node_name'],
                    'title': disk_lbl,
                    'meta': f"{d['percent']}% Full \u00b7 {d['free_gb']} GB Free",
                    'detail': f"Storage tier {d['type']} is critically full at {d['percent']}% ({d['free_gb']} GB remaining of {d['size_gb']} GB).",
                    'hint': "Check Storage Pools and reclaim old snapshots/logs or expand volume.",
                    'message': f"<strong>{disk_lbl}:</strong> Critical disk usage at {d['percent']}% ({d['free_gb']} GB free of {d['size_gb']} GB).",
                })
            elif d['percent'] > 80:
                node_attention_items.append({
                    'type': 'warning',
                    'action_kind': 'node_disk',
                    'scope': n['node_name'],
                    'title': disk_lbl,
                    'meta': f"{d['percent']}% Used \u00b7 {d['free_gb']} GB Free",
                    'detail': f"Storage tier {d['type']} is at {d['percent']}% utilization ({d['free_gb']} GB remaining of {d['size_gb']} GB).",
                    'hint': "Monitor storage growth trend and verify retention policies.",
                    'message': f"<strong>{disk_lbl}:</strong> High disk usage at {d['percent']}% ({d['free_gb']} GB free of {d['size_gb']} GB).",
                })

    for vm in guest_vms_summary:
        vm_st = vm.get('status')
        if vm_st not in ('Critical', 'Warning') or vm_st == 'Powered Off' or not _is_fresh_ts(vm.get('last_updated')):
            continue
        vm_lbl = vm.get('short_name') or vm.get('display_name')
        vm_scope = vm.get('cluster') or vm.get('host_node')
        if vm.get('memory_percent', 0) >= 80:
            lvl = 'Critical' if vm.get('memory_percent', 0) >= 90 else 'High'
            node_attention_items.append({
                'type': 'danger' if vm_st == 'Critical' else 'warning',
                'action_kind': 'vm',
                'vm_name': vm.get('display_name'),
                'scope': vm.get('cluster'),
                'title': f"VM {vm_lbl} ({vm_scope}) \u2014 {lvl} RAM",
                'meta': f"RAM {vm['memory_percent']}% ({vm['memory_used_gb']}/{vm['memory_total_gb']} GB) \u00b7 Host {vm.get('host_node')}",
                'detail': f"Guest VM {vm.get('display_name')} on {vm.get('host_node')} is using {vm['memory_percent']}% RAM ({vm['memory_used_gb']}/{vm['memory_total_gb']} GB).",
                'hint': "Inspect process memory usage/pagecache inside the VM or review RAM allocation.",
                'message': f"<strong>VM {vm_lbl} ({vm_scope}):</strong> {lvl} RAM usage at {vm['memory_percent']}% ({vm['memory_used_gb']}/{vm['memory_total_gb']} GB).",
            })
        elif vm.get('cpu_percent', 0) >= 75:
            lvl = 'Critical' if vm.get('cpu_percent', 0) >= 90 else 'High'
            node_attention_items.append({
                'type': 'danger' if vm_st == 'Critical' else 'warning',
                'action_kind': 'vm',
                'vm_name': vm.get('display_name'),
                'scope': vm.get('cluster'),
                'title': f"VM {vm_lbl} ({vm_scope}) \u2014 {lvl} CPU",
                'meta': f"CPU {vm['cpu_percent']}% \u00b7 {vm.get('logical_cpus', 0)} cores \u00b7 Host {vm.get('host_node')}",
                'detail': f"Guest VM {vm.get('display_name')} on {vm.get('host_node')} is running at {vm['cpu_percent']}% CPU utilization.",
                'hint': "Inspect active processes or vCPU sizing on the guest VM.",
                'message': f"<strong>VM {vm_lbl} ({vm_scope}):</strong> {lvl} CPU usage at {vm['cpu_percent']}%.",
            })

    if stale_timestamps:
        latest_stale_str = timezone.localtime(max(stale_timestamps)).strftime('%d %b %Y %H:%M')
        node_attention_items.append({
            'type': 'warning',
            'action_kind': 'stale',
            'title': 'Prometheus Telemetry Stale (>24h)',
            'meta': f"Last seen {latest_stale_str} EAT",
            'detail': f"Outdated threshold alerts from {latest_stale_str} EAT were suppressed because live Prometheus telemetry has not refreshed within 24 hours.",
            'hint': "Run 'python manage.py sync_prometheus' on a 5-minute schedule (or via Server Health Sync) for continuous telemetry.",
            'message': f"<strong>Telemetry Stale (&gt;24h):</strong> Suppressed outdated alerts from {latest_stale_str} EAT. Schedule or run <code>sync_prometheus</code> for live status.",
        })

    eff_period_display = period_display or target_month_dt.strftime('%B %Y')
    all_nodes_healthy = all(n['status'] == 'Healthy' for n in active_nodes) if active_nodes else True
    scope_label = "all monitored OLKVM and Proxmox nodes" if selected_node == 'All Nodes' else f"the {selected_node} node scope"
    if all_nodes_healthy:
        default_node_lede_text = (
            f"Infrastructure telemetry across {scope_label} during {eff_period_display} held within the {target_node_sla}% availability SLA target ({kpi_node_uptime} average uptime). "
            f"Compute and storage capacity across {kpi_total_logical_cpus} logical CPUs, {kpi_total_ram_gb} GB RAM, and {kpi_total_storage_gb} GB provisioned storage ({kpi_storage_used_pct}% utilized) remain within normal operational thresholds."
        )
    else:
        default_node_lede_text = (
            f"Infrastructure telemetry for {scope_label} during {eff_period_display} recorded {kpi_nodes_healthy} with an average availability of {kpi_node_uptime}. "
            f"Total provisioned storage stands at {kpi_total_storage_gb} GB ({kpi_used_storage_gb} GB used, {kpi_storage_used_pct}%)."
        )

    def _norm_ts(ts):
        if not ts:
            return None
        if timezone.is_naive(ts):
            return timezone.make_aware(ts, timezone.get_current_timezone())
        return ts

    def _fmt_sync_badge(prefix, ts):
        if not ts:
            return ""
        local_sync = timezone.localtime(ts)
        local_today = timezone.localtime(now_utc).date()
        when = f"Today {local_sync.strftime('%H:%M')}" if local_sync.date() == local_today else local_sync.strftime('%d %b %H:%M')
        return f"{prefix} {when}" if prefix else f"Synced {when}"

    prom_candidates = [
        _norm_ts(n.get('updated_at')) for n in filtered_nodes if n.get('updated_at')
    ] + [
        _norm_ts(cs.get('updated_at')) for cs in ceph_summaries if cs.get('updated_at')
    ]
    prom_candidates = [t for t in prom_candidates if t]
    if not prom_candidates:
        try:
            fallback_prom_ts = ServerHealth.objects.filter(
                entered_by='Prometheus', updated_at__isnull=False
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
            if fallback_prom_ts:
                prom_candidates.append(_norm_ts(fallback_prom_ts))
        except Exception:
            pass
    latest_prom_ts = max(prom_candidates) if prom_candidates else None
    prom_syncing_bg = _maybe_trigger_bg_prometheus_sync(latest_prom_ts, now_utc) if is_live_window else False
    prom_is_stale = bool(is_live_window and latest_prom_ts and (now_utc - latest_prom_ts).total_seconds() > 900)
    prom_last_synced_str = _fmt_sync_badge("Prom", latest_prom_ts)

    agent_ts_raw = None
    try:
        agent_ts_raw = ServerHealth.objects.exclude(
            entered_by='Prometheus'
        ).filter(updated_at__isnull=False).order_by('-updated_at').values_list('updated_at', flat=True).first()
    except Exception:
        agent_ts_raw = None
    latest_agent_ts = _norm_ts(agent_ts_raw)
    agent_last_synced_str = _fmt_sync_badge("Agents", latest_agent_ts)
    agent_is_stale = bool(is_live_window and latest_agent_ts and (now_utc - latest_agent_ts).total_seconds() > 900)

    latest_overall_infra_ts = max([t for t in (latest_prom_ts, latest_agent_ts) if t], default=None)
    infra_last_synced_str = _fmt_sync_badge("Last Synced:", latest_overall_infra_ts) or prom_last_synced_str or agent_last_synced_str
    infra_is_stale = bool(is_live_window and latest_overall_infra_ts and (now_utc - latest_overall_infra_ts).total_seconds() > 900)

    tooltip_parts = []
    if latest_prom_ts:
        tooltip_parts.append(f"Prometheus: {timezone.localtime(latest_prom_ts).strftime('%d %b %Y %H:%M')} EAT")
    if latest_agent_ts:
        tooltip_parts.append(f"Agents: {timezone.localtime(latest_agent_ts).strftime('%d %b %Y %H:%M')} EAT")
    tooltip_parts.append("Auto-refresh every 5m (click to pause/resume)")
    telemetry_sync_tooltip = " | ".join(tooltip_parts)

    node_attention_json = json.dumps([
        {
            'type': a.get('type', 'warning'),
            'action_kind': a.get('action_kind', 'info'),
            'scope': a.get('scope') or '',
            'vm_name': a.get('vm_name') or '',
            'url_name': a.get('url_name') or '',
            'title': a.get('title') or 'Infrastructure Alert',
            'meta': a.get('meta') or '',
            'detail': a.get('detail') or a.get('message', ''),
            'hint': a.get('hint') or '',
        }
        for a in node_attention_items
    ])

    node_trend_series_json = json.dumps({
        'labels': [m['name'].upper() for m in node_trend_months],
        'uptime': [m['value'] for m in node_trend_months],
        'ram': [m.get('ram_pct', 0.0) for m in node_trend_months],
        'cpu': [m.get('cpu_pct', 0.0) for m in node_trend_months],
        'sla_target': target_node_sla,
        'avg_uptime': node_trend_recent_avg,
        'avg_ram': node_trend_ram_avg,
        'avg_cpu': node_trend_cpu_avg,
        'period_months': len(node_trend_months),
    })

    active_vms_non_off = [vm for vm in guest_vms_summary if vm.get('status') != 'Powered Off']
    top_guest_vms = sorted(
        active_vms_non_off,
        key=lambda vm: max(float(vm.get('memory_percent', 0) or 0), float(vm.get('cpu_percent', 0) or 0)),
        reverse=True,
    )[:5]
    for vm in top_guest_vms:
        mem_p = float(vm.get('memory_percent', 0) or 0)
        cpu_p = float(vm.get('cpu_percent', 0) or 0)
        vm['peak_pct'] = round(max(mem_p, cpu_p), 1)
        vm['peak_metric'] = 'RAM' if mem_p >= cpu_p else 'CPU'

    top_vms_ram = sorted(
        active_vms_non_off,
        key=lambda vm: float(vm.get('memory_percent', 0) or 0),
        reverse=True,
    )[:5]
    top_vms_cpu = sorted(
        active_vms_non_off,
        key=lambda vm: float(vm.get('cpu_percent', 0) or 0),
        reverse=True,
    )[:5]
    top_vms_disk = sorted(
        [vm for vm in active_vms_non_off if float(vm.get('disk_percent', 0) or 0) > 0],
        key=lambda vm: float(vm.get('disk_percent', 0) or 0),
        reverse=True,
    )[:5]

    active_vms_for_bars = sorted(
        [vm for vm in guest_vms_summary if vm.get('status') != 'Powered Off' and vm.get('has_data')],
        key=lambda vm: float(vm.get('memory_percent', 0) or 0),
        reverse=True,
    )[:10]
    vm_palette = ['#dc2626', '#ea580c', '#F2A900', '#1d4ed8', '#0891b2', '#70B300', '#7c3aed', '#00205B', '#be185d', '#0f766e']
    if active_vms_for_bars:
        vm_label_map = {
            'nickledbdrclone': 'drclon',
            'nickledbdr': 'nkdbdr',
            'nicklemysql': 'nkmysq',
            'nickleappnew': 'nkapp',
            'nickletest': 'nktest',
            'nickledb': 'nkdb',
            'nmsdatawarehouse': 'NMSDW',
            'prometheusgrafana': 'promgf',
            'nacmaster': 'NAC',
            'nacslave': 'nacsla',
            'riskregister': 'RISK',
            'proxysvr': 'PROXY',
            'insightidr-honeypot-collector': 'honeyp',
            'pentanasvr': 'pentan',
            'siemcollector': 'SIEM',
            'orchestrator': 'ORCH',
            'dhcp-svr': 'dhcp',
            'vdesk1': 'vdesk1',
            'ccisprod_db': 'ccisdb',
            'ccis-vm': 'ccisvm',
            'monitoringvm': 'monit',
            'jumphostvm': 'jump',
            'databasevm': 'dbvm',
            'tomcatvm': 'tomcat',
            'nmsinfra': 'nmsinf',
            'nmsebs': 'nmsebs',
            'test-odkx': 'odkx',
        }
        vm_bar_vals = [float(vm.get('memory_percent', 0) or 0) for vm in active_vms_for_bars]
        vm_bar_labels = [f"{vm.get('display_name', 'VM')} RAM" for vm in active_vms_for_bars]
        vm_short_labels = [
            vm_label_map.get((vm.get('vm_key') or vm.get('short_name') or '').lower(), (vm.get('short_name') or vm.get('display_name') or 'VM').split()[0][:6])
            for vm in active_vms_for_bars
        ]
        vm_legend_names = [(vm.get('short_name') or vm.get('display_name') or 'VM').replace('databasevm (nickledbnew)', 'databasevm') for vm in active_vms_for_bars]
        vm_bar_colors = [vm_palette[i % len(vm_palette)] for i in range(len(active_vms_for_bars))]
    else:
        vm_bar_vals = [float(n.get('memory_percent', 0) or 0) for n in active_nodes[:10]]
        vm_bar_labels = [f"{n.get('display_name', n.get('node_name', 'Node'))} RAM" for n in active_nodes[:10]]
        vm_short_labels = [(n.get('display_name') or n.get('node_name') or 'Node')[:6] for n in active_nodes[:10]]
        vm_legend_names = [n.get('display_name') or n.get('node_name') or 'Node' for n in active_nodes[:10]]
        vm_bar_colors = [vm_palette[i % len(vm_palette)] for i in range(len(active_nodes[:10]))]
    vm_fleet_sparkline = _build_sparkline_geometry(
        vm_bar_vals, width=440, height=130, labels=vm_bar_labels, short_labels=vm_short_labels, legend_names=vm_legend_names, bar_colors=vm_bar_colors, unit="%", max_bars=10
    )

    return {
        'selected_node': selected_node,
        'prometheus_url': PROMETHEUS_URL,
        'node_overview_data': node_overview_data,
        'filtered_nodes': filtered_nodes,
        'infra_host_nodes': infra_host_nodes,
        'is_cluster_drilldown': is_cluster_drilldown,
        'scoped_node_detail': scoped_node_detail,
        'guest_vms_summary': guest_vms_summary,
        'guest_vms_json': json.dumps(guest_vms_summary, default=str),
        'top_guest_vms': top_guest_vms,
        'top_vms_ram': top_vms_ram,
        'top_vms_cpu': top_vms_cpu,
        'top_vms_disk': top_vms_disk,
        'infra_storage_pools': infra_storage_pools,
        'infra_last_synced_str': infra_last_synced_str,
        'infra_is_stale': infra_is_stale,
        'prom_last_synced_str': prom_last_synced_str,
        'prom_is_stale': prom_is_stale,
        'prom_syncing_bg': prom_syncing_bg,
        'agent_last_synced_str': agent_last_synced_str,
        'agent_is_stale': agent_is_stale,
        'telemetry_sync_tooltip': telemetry_sync_tooltip,
        'node_attention_json': node_attention_json,
        'guest_vm_kpis': guest_vm_kpis,
        'vm_fleet_sparkline': vm_fleet_sparkline,
        'node_trend_series_json': node_trend_series_json,
        'ceph_dr_summary': ceph_dr_summary,
        'ceph_hq_summary': ceph_hq_summary,
        'ceph_summaries': ceph_summaries,
        'shared_storage_records': shared_storage_records,
        'node_capacity_records': node_capacity_records,
        'kpi_node_uptime': kpi_node_uptime,
        'kpi_node_uptime_val': avg_node_up,
        'kpi_nodes_healthy': kpi_nodes_healthy,
        'kpi_total_logical_cpus': kpi_total_logical_cpus,
        'kpi_compute_subtext': kpi_compute_subtext,
        'kpi_total_ram_gb': kpi_total_ram_gb,
        'kpi_used_ram_gb': kpi_used_ram_gb,
        'kpi_total_storage_gb': kpi_total_storage_gb,
        'kpi_total_storage_display': _fmt_cap_val(kpi_total_storage_gb),
        'kpi_used_storage_gb': kpi_used_storage_gb,
        'kpi_used_storage_display': _fmt_cap_val(kpi_used_storage_gb),
        'kpi_free_storage_gb': kpi_free_storage_gb,
        'kpi_free_storage_display': _fmt_cap_val(kpi_free_storage_gb),
        'kpi_total_ram_display': _fmt_cap_val(kpi_total_ram_gb),
        'kpi_storage_used_pct': kpi_storage_used_pct,
        'target_node_sla': target_node_sla,
        'node_trend_months': node_trend_months,
        'node_trend_recent_avg': node_trend_recent_avg,
        'node_trend_polyline_points': node_trend_polyline_points,
        'node_trend_area_points': node_trend_area_points,
        'node_sla_y_coord': node_sla_y_coord,
        'node_attention_items': node_attention_items,
        'default_node_lede_text': default_node_lede_text,
        'node_reporting_month_display': eff_period_display,
    }


@login_required
def dashboard_node_print(request):
    if not (request.user.is_admin or request.user.is_superuser or request.user.has_perm('api.view_infrastructuredashboard')):
        messages.error(request, 'You do not have permission to view or export the Node Infrastructure report.')
        return redirect('dashboard')

    params = request.POST if request.method == 'POST' else request.GET
    period_info = _resolve_reporting_period(params, prefix='node_')
    reporting_month = period_info['reporting_month']
    start_date = period_info['start_date']
    end_date = period_info['end_date']
    period_display = period_info['period_display']

    selected_node = params.get('node_select', 'All Nodes')
    summary_narrative = params.get('summary_narrative', '').strip()
    download_mode = params.get('download', 'false')

    node_ctx = _build_node_dashboard_context(
        selected_node=selected_node,
        reporting_month=reporting_month,
        start_date=start_date,
        end_date=end_date,
        period_display=period_display,
    )

    user_display = request.user.get_full_name()
    if not user_display:
        user_display = request.user.username.replace('.', ' ').title()

    lede_text = summary_narrative if summary_narrative else node_ctx['default_node_lede_text']

    ctx = {
        'reporting_month_str': period_display,
        'extracted_by': user_display,
        'extracted_at': timezone.localtime(timezone.now()).strftime('%d %b %Y, %H:%M'),
        'lede_text': lede_text,
        'download_mode': download_mode,
    }
    ctx.update(node_ctx)
    return render(request, 'dashboard_node_print.html', ctx)


@login_required
def dashboard_node_excel(request):
    if not (request.user.is_admin or request.user.is_superuser or request.user.has_perm('api.view_infrastructuredashboard')):
        messages.error(request, 'You do not have permission to export the Node Infrastructure report.')
        return redirect('dashboard')

    period_info = _resolve_reporting_period(request.GET, prefix='node_')
    reporting_month = period_info['reporting_month']
    start_date = period_info['start_date']
    end_date = period_info['end_date']
    period_display = period_info['period_display']

    selected_node = request.GET.get('node_select', 'All Nodes')
    node_ctx = _build_node_dashboard_context(
        selected_node=selected_node,
        reporting_month=reporting_month,
        start_date=start_date,
        end_date=end_date,
        period_display=period_display,
    )
    filtered_nodes = node_ctx['filtered_nodes']
    node_capacity_records = node_ctx['node_capacity_records']
    month_display = period_display

    user_display = request.user.get_full_name()
    if not user_display:
        user_display = request.user.username.replace('.', ' ').title()

    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Node Performance & SLA"

        font_title = Font(name='Segoe UI', size=14, bold=True, color='002569')
        font_section = Font(name='Segoe UI', size=11, bold=True, color='002569')
        font_header = Font(name='Segoe UI', size=10, bold=True, color='FFFFFF')
        font_body = Font(name='Segoe UI', size=10)

        fill_header = PatternFill(start_color='002569', end_color='002569', fill_type='solid')
        fill_even = PatternFill(start_color='F4F7FC', end_color='F4F7FC', fill_type='solid')

        align_center = Alignment(horizontal='center', vertical='center')
        align_left = Alignment(horizontal='left', vertical='center')

        border_thin = Border(
            left=Side(style='thin', color='D1D7E0'),
            right=Side(style='thin', color='D1D7E0'),
            top=Side(style='thin', color='D1D7E0'),
            bottom=Side(style='thin', color='D1D7E0')
        )

        ws.merge_cells('A1:I1')
        ws['A1'] = f"Node Infrastructure Performance & SLA Summary ({selected_node}) - {month_display}"
        ws['A1'].font = font_title
        ws['A1'].alignment = align_left
        ws.row_dimensions[1].height = 30

        ws.append([])
        row_num = 3

        headers = [
            "Node", "Hypervisor", "Workloads", "Monthly Avg Uptime (%)", "Unplanned Down (Hrs)", "Incidents", "Local Storage (Used / Total GB)",
            "Storage Util (%)", "Memory (Used / Total GB)", "Memory Util (%)", "Logical CPUs", "CPU Util (%)", "Status"
        ]
        ws.append(headers)
        ws.row_dimensions[row_num].height = 24
        for col_num in range(1, len(headers) + 1):
            c = ws.cell(row=row_num, column=col_num)
            c.font = font_header
            c.fill = fill_header
            c.alignment = align_center
            c.border = border_thin
        row_num += 1

        for n in filtered_nodes:
            node_lbl = "OLKVM" if n['node_name'] == 'OLKVM' else n['display_name']
            r_data = [
                node_lbl,
                n['node_name'],
                n['hosted_systems'],
                f"{n['uptime_percent']}%" if n['has_data'] else "No Data",
                f"{n.get('unplanned_down_hrs', 0.0)} hrs",
                n.get('incident_count', 0),
                f"{n['local_disk_used_gb']} / {n['local_disk_capacity_gb']}" if n['has_data'] else "No Data",
                f"{n['local_disk_util_pct']}%" if n['has_data'] else "No Data",
                f"{n['memory_used_gb']} / {n['memory_total_gb']}" if n['has_data'] else "No Data",
                f"{n['memory_percent']}%" if n['has_data'] else "No Data",
                n['logical_cpus'],
                f"{n['cpu_percent']}%" if n['has_data'] else "No Data",
                n['status'],
            ]
            ws.append(r_data)
            ws.row_dimensions[row_num].height = 20
            for col_num in range(1, len(headers) + 1):
                c = ws.cell(row=row_num, column=col_num)
                c.font = font_body
                c.border = border_thin
                if row_num % 2 == 0:
                    c.fill = fill_even
                c.alignment = align_left if col_num in (1, 2, 3) else align_center
            row_num += 1

        guest_vms_summary = node_ctx.get('guest_vms_summary', [])

        ws.append([])
        row_num += 1
        ws.cell(row=row_num, column=1, value="Guest Virtual Machine Status").font = font_section
        row_num += 1

        vm_headers = [
            "Virtual Machine", "Host Hypervisor", "Cluster", "Workload / Role", "Uptime SLA (%)", "Unplanned Down (Hrs)", "CPU Util (%)", "Memory (Used / Total GB)", "Memory Util (%)", "Status"
        ]
        ws.append(vm_headers)
        ws.row_dimensions[row_num].height = 24
        for col_num in range(1, len(vm_headers) + 1):
            c = ws.cell(row=row_num, column=col_num)
            c.font = font_header
            c.fill = fill_header
            c.alignment = align_center
            c.border = border_thin
        row_num += 1

        for vm in guest_vms_summary:
            vm_data = [
                vm['display_name'],
                vm['host_node'],
                vm['cluster'],
                vm['role'],
                f"{vm['uptime_percent']}%",
                f"{vm.get('unplanned_down_hrs', 0.0)} hrs" if vm.get('unplanned_down_hrs', 0.0) > 0 else "0.00 hrs",
                f"{vm['cpu_percent']}%",
                f"{vm['memory_used_gb']} / {vm['memory_total_gb']} GB" if vm.get('memory_total_gb', 0) > 0 else "—",
                f"{vm['memory_percent']}%",
                vm['status'],
            ]
            ws.append(vm_data)
            ws.row_dimensions[row_num].height = 20
            for col_num in range(1, len(vm_headers) + 1):
                c = ws.cell(row=row_num, column=col_num)
                c.font = font_body
                c.border = border_thin
                if row_num % 2 == 0:
                    c.fill = fill_even
                c.alignment = align_left if col_num in (1, 2, 3, 4) else align_center
            row_num += 1

        ws.append([])
        row_num += 1
        ws.cell(row=row_num, column=1, value=f"Extracted by {user_display} on {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')}").font = Font(name='Segoe UI', size=9, italic=True)

        import io
        for col_idx, col in enumerate(ws.columns, 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for cell in col:
                if cell.row == 1 or cell.row >= row_num:
                    continue
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter].width = max(max_len + 3, 13)

        safe_scope = selected_node.replace(' ', '_').replace('.', '_')
        filename = f"Node_Performance_SLA_{safe_scope}_{reporting_month.strftime('%Y_%m')}.xlsx"
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()
        response = HttpResponse(xlsx_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Content-Length'] = str(len(xlsx_bytes))
        return response
    except Exception:
        import csv
        response = HttpResponse(content_type='text/csv')
        safe_scope = selected_node.replace(' ', '_').replace('.', '_')
        filename = f"Node_Performance_SLA_{safe_scope}_{reporting_month.strftime('%Y_%m')}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow([f"Node Infrastructure Performance & SLA Summary ({selected_node}) - {month_display}"])
        writer.writerow([])
        writer.writerow(["Node", "Hypervisor", "Workloads", "Monthly Avg Uptime (%)", "Local Storage (Used / Total GB)", "Storage Util (%)", "Memory (Used / Total GB)", "Memory Util (%)", "Logical CPUs", "CPU Util (%)", "Status"])
        for n in filtered_nodes:
            node_lbl = "OLKVM" if n['node_name'] == 'OLKVM' else n['display_name']
            writer.writerow([
                node_lbl, n['node_name'], n['hosted_systems'],
                f"{n['uptime_percent']}%", f"{n['local_disk_used_gb']} / {n['local_disk_capacity_gb']}",
                f"{n['local_disk_util_pct']}%", f"{n['memory_used_gb']} / {n['memory_total_gb']}",
                f"{n['memory_percent']}%", n['logical_cpus'], f"{n['cpu_percent']}%", n['status']
            ])

        writer.writerow([])
        writer.writerow(["Guest Virtual Machine Status"])
        writer.writerow(["Virtual Machine", "Host Hypervisor", "Cluster", "Workload / Role", "Database", "Uptime SLA (%)", "Unplanned Down (Hrs)", "CPU Util (%)", "Memory (Used / Total GB)", "Memory Util (%)", "Status"])
        for vm in node_ctx.get('guest_vms_summary', []):
            writer.writerow([
                vm['display_name'], vm['host_node'], vm['cluster'], vm['role'],
                vm['database'], f"{vm['uptime_percent']}%", f"{vm.get('unplanned_down_hrs', 0.0)} hrs",
                f"{vm['cpu_percent']}%", f"{vm['memory_used_gb']} / {vm['memory_total_gb']} GB",
                f"{vm['memory_percent']}%", vm['status']
            ])
        writer.writerow(["Timestamp", "Node", "Hypervisor", "Storage Tier", "Capacity (GB)", "Used (GB)", "Free (GB)", "Utilisation (%)", "24h Delta (GB)", "24h Delta (%)", "Headroom"])
        for cap in node_capacity_records:
            cap_node_lbl = "OLKVM" if cap['node_name'] == 'OLKVM' else cap['display_name']
            cap_ts = ""
            if cap.get('updated_at') and hasattr(cap['updated_at'], 'strftime'):
                cap_ts = cap['updated_at'].strftime('%d %b %Y %H:%M')
            elif cap.get('date') and hasattr(cap['date'], 'strftime'):
                cap_ts = cap['date'].strftime('%d %b %Y')
            elif hasattr(cap.get('month'), 'strftime'):
                cap_ts = cap['month'].strftime('%d %b %Y')
            else:
                cap_ts = str(cap.get('date') or cap.get('month') or "")
            writer.writerow([
                cap_ts, cap_node_lbl, cap['node_name'], cap['storage_tier'],
                cap['capacity_gb'], cap['used_gb'], cap['free_gb'],
                f"{cap['used_percent']}%", cap['delta_24h_gb'], f"{cap['delta_24h_percent']}%",
                cap['runway_text']
            ])
        return response



@login_required
def server_health_list(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db_sh = (
        is_admin_or_super
        or request.user.has_perm('api.view_databaseserverhealth')
    )
    can_view_infra_sh = (
        is_admin_or_super
        or request.user.has_perm('api.view_infrastructureserverhealth')
    )
    if not can_view_db_sh and not can_view_infra_sh:
        messages.error(request, 'You do not have permission to view server health records.')
        return redirect('dashboard')

    from django.db.models import Avg, Q, Case, When, Value, IntegerField

    current_tab = request.GET.get('tab', 'nodes').lower()
    if current_tab not in ['nodes', 'vms']:
        current_tab = 'nodes'
    if current_tab == 'nodes' and not can_view_infra_sh and can_view_db_sh:
        current_tab = 'vms'

    selected_node = request.GET.get('node_select', 'All Nodes')
    selected_vm = request.GET.get('vm_select', '').strip()
    current_db = request.GET.get('database', '').strip()
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')

    # Distinct tab badge counts
    node_server_q = Q(server__iregex=r'^(pvenode|nmspvedr|ceph-dr|nmsinfra|nmsebs|infra\.|ebs\.|olkvm|proxmox)') & ~Q(server__icontains='(DB)') & ~Q(server__icontains='(APP)')
    total_node_health_count = ServerHealth.objects.filter(
        Q(entered_by='Prometheus') | Q(entered_by='User')
    ).filter(node_server_q).count()
    total_vm_health_count = ServerHealth.objects.filter(
        Q(entered_by='Script') | ~Q(server__iregex=r'^(pvenode|nmspvedr|ceph-dr|infra|ebs|olkvm|proxmox)')
    ).count()

    # Distinct VM server names for filter dropdown
    vm_choices = list(ServerHealth.objects.filter(
        Q(entered_by='Script') | ~Q(server__iregex=r'^(pvenode|nmspvedr|ceph-dr|infra|ebs|olkvm|proxmox)')
    ).values_list('server', flat=True).distinct().order_by('server'))

    if current_tab == 'nodes':
        base_qs = ServerHealth.objects.filter(
            Q(entered_by='Prometheus') | Q(entered_by='User')
        ).filter(node_server_q).order_by('-date', '-updated_at', '-id')

        if current_db:
            base_qs = base_qs.filter(database=current_db)
        if start_date:
            base_qs = base_qs.filter(date__gte=start_date)
        if end_date:
            base_qs = base_qs.filter(date__lte=end_date)

        from collections import defaultdict
        grouped_by_date = defaultdict(list)
        for r in base_qs:
            grouped_by_date[r.date].append(r)

        consolidated_nodes = []
        for d, recs in grouped_by_date.items():
            # 1. Check for OLKVM workloads on this date
            olkvm_recs = [
                r for r in recs 
                if (r.node_name or '').upper() == 'OLKVM' or any(k in (r.server or '').lower() for k in ['nmsinfra', 'nmsebs', 'olkvm'])
            ]
            proxmox_recs = [r for r in recs if r not in olkvm_recs]

            if olkvm_recs and (selected_node in ['All Nodes', 'OLKVM']):
                infra_r = next((r for r in olkvm_recs if 'infra' in (r.server or '').lower()), olkvm_recs[0])
                ebs_r = next((r for r in olkvm_recs if 'ebs' in (r.server or '').lower()), None)

                # Weighted CPU (64 logical cores for nmsinfra, 16 for nmsebs)
                tot_c = sum(64 if 'infra' in (r.server or '').lower() else 16 for r in olkvm_recs)
                c_weight = sum((float(r.cpu_percent or 0.0)) * (64 if 'infra' in (r.server or '').lower() else 16) for r in olkvm_recs)
                olkvm_cpu = round(c_weight / tot_c, 2) if tot_c > 0 else float(olkvm_recs[0].cpu_percent or 0.0)

                # Combined memory
                mem_tot = round(sum(float(r.memory_total_gb or 0.0) for r in olkvm_recs), 2)
                mem_used = round(sum(float(r.memory_used_gb or ((float(r.memory_total_gb or 0.0) * float(r.memory_percent or 0.0) / 100.0) if float(r.memory_total_gb or 0.0) > 0 else 0.0)) for r in olkvm_recs), 2)
                mem_pct = round((mem_used / mem_tot * 100.0), 2) if mem_tot > 0 else round(sum(float(r.memory_percent or 0.0) for r in olkvm_recs)/len(olkvm_recs), 2)

                # Storage tiers
                d1_type = infra_r.disk_1_type or '/nmsddbkp (Shared NFS)'
                d1_size = float(infra_r.disk_1_size_gb or 0.0)
                d1_pct = float(infra_r.disk_1_percent or 0.0)
                d1_used = float(infra_r.disk_1_used_gb or (d1_size * d1_pct / 100.0 if d1_size > 0 else 0.0))

                d2_size = round(sum(float(r.disk_2_size_gb or 0.0) for r in olkvm_recs), 2)
                d2_used = round(sum(float(r.disk_2_used_gb or ((float(r.disk_2_size_gb or 0.0) * float(r.disk_2_percent or 0.0) / 100.0) if float(r.disk_2_size_gb or 0.0) > 0 else 0.0)) for r in olkvm_recs), 2)
                d2_pct = round((d2_used / d2_size * 100.0), 2) if d2_size > 0 else round(sum(float(r.disk_2_percent or 0.0) for r in olkvm_recs)/len(olkvm_recs), 2)
                d2_type = '/u01 (nmsinfra) + /stagearea (nmsebs)'

                d3_size = round(sum(float(r.disk_3_size_gb or 0.0) for r in olkvm_recs), 2)
                d3_used = round(sum(float(r.disk_3_used_gb or ((float(r.disk_3_size_gb or 0.0) * float(r.disk_3_percent or 0.0) / 100.0) if float(r.disk_3_size_gb or 0.0) > 0 else 0.0)) for r in olkvm_recs), 2)
                d3_pct = round((d3_used / d3_size * 100.0), 2) if d3_size > 0 else round(sum(float(r.disk_3_percent or 0.0) for r in olkvm_recs)/len(olkvm_recs), 2)
                d3_type = 'OS Root (nmsinfra + nmsebs)'

                storage_breakdown = ""
                if infra_r and ebs_r and infra_r.disk_3_used_gb and ebs_r.disk_3_used_gb:
                    storage_breakdown = f"nmsinfra: {round(float(infra_r.disk_3_used_gb)/1024.0, 2)} TB · nmsebs: {round(float(ebs_r.disk_3_used_gb)/1024.0, 2)} TB"

                if any(r.status == 'Critical' for r in olkvm_recs):
                    olkvm_status = 'Critical'
                elif any(r.status == 'Warning' for r in olkvm_recs):
                    olkvm_status = 'Warning'
                else:
                    olkvm_status = 'Healthy'

                uptime_avg = round(sum(float(r.uptime_percent or 100.0) for r in olkvm_recs) / len(olkvm_recs), 2)
                latest_up = max(r.updated_at for r in olkvm_recs if r.updated_at)

                hosted_vms = [
                    {'name': 'nmsinfra', 'label': 'Oracle DB (nmsinfra)', 'role': 'Oracle Database'},
                ]
                if ebs_r:
                    hosted_vms.append({'name': 'nmsebs', 'label': 'Oracle EBS App (nmsebs)', 'role': 'Oracle EBS App'})

                consolidated_nodes.append({
                    'pk': infra_r.pk,
                    'date': d,
                    'updated_at': latest_up,
                    'node_name': 'OLKVM',
                    'display_node_label': 'OLKVM',
                    'server': 'OLKVM',
                    'clean_hosted_systems': 'Oracle DB (nmsinfra) & Oracle EBS App (nmsebs)',
                    'hosted_vms': hosted_vms,
                    'uptime_percent': uptime_avg,
                    'cpu_percent': olkvm_cpu,
                    'memory_percent': mem_pct,
                    'memory_used_gb': mem_used,
                    'memory_total_gb': mem_tot,
                    'disk_1_type': d1_type,
                    'disk_1_size_gb': d1_size,
                    'disk_1_used_gb': d1_used,
                    'disk_1_percent': d1_pct,
                    'disk_2_type': d2_type,
                    'disk_2_size_gb': d2_size,
                    'disk_2_used_gb': d2_used,
                    'disk_2_percent': d2_pct,
                    'disk_3_type': d3_type,
                    'disk_3_size_gb': d3_size,
                    'disk_3_used_gb': d3_used,
                    'disk_3_percent': d3_pct,
                    'storage_breakdown': storage_breakdown,
                    'status': olkvm_status,
                    'entered_by': 'Prometheus',
                    'created_by': None,
                })

            # 2. Add Proxmox nodes
            if selected_node in ['All Nodes', 'Proxmox', 'Proxmox HQ', 'Proxmox DR'] or selected_node.startswith(('pvenode', 'nmspvedr', 'nmspvehq')):
                for p_rec in proxmox_recs:
                    pserver = (p_rec.server or '').lower()
                    if selected_node == 'Proxmox' and ('nmspvedr' in pserver or 'nmspvehq' in pserver or 'ceph-' in pserver):
                        continue
                    if selected_node == 'Proxmox HQ' and 'nmspvehq' not in pserver and 'ceph-hq' not in pserver:
                        continue
                    if selected_node == 'Proxmox DR' and 'nmspvedr' not in pserver and 'ceph-dr' not in pserver:
                        continue
                    if selected_node.startswith('pvenode') and selected_node.lower() not in pserver:
                        continue

                    p_vms = _resolve_proxmox_hosted_vms(
                        p_rec.server,
                        fallback_name=p_rec.server,
                        fallback_systems=p_rec.clean_hosted_systems,
                    )

                    consolidated_nodes.append({
                        'pk': p_rec.pk,
                        'date': p_rec.date,
                        'updated_at': p_rec.updated_at,
                        'node_name': p_rec.node_name or 'Proxmox',
                        'display_node_label': p_rec.display_node_label,
                        'server': p_rec.server,
                        'clean_hosted_systems': p_rec.clean_hosted_systems,
                        'hosted_vms': p_vms,
                        'uptime_percent': float(p_rec.uptime_percent if p_rec.uptime_percent is not None else 100.0),
                        'cpu_percent': float(p_rec.cpu_percent or 0.0),
                        'memory_percent': float(p_rec.memory_percent or 0.0),
                        'memory_used_gb': round(float(p_rec.memory_used_gb or ((float(p_rec.memory_total_gb or 0.0) * float(p_rec.memory_percent or 0.0) / 100.0) if float(p_rec.memory_total_gb or 0.0) > 0 else 0.0)), 2),
                        'memory_total_gb': float(p_rec.memory_total_gb or 0.0),
                        'disk_1_type': p_rec.disk_1_type,
                        'disk_1_size_gb': float(p_rec.disk_1_size_gb or 0.0),
                        'disk_1_used_gb': round(float(p_rec.disk_1_used_gb or ((float(p_rec.disk_1_size_gb or 0.0) * float(p_rec.disk_1_percent or 0.0) / 100.0) if float(p_rec.disk_1_size_gb or 0.0) > 0 else 0.0)), 2),
                        'disk_1_percent': float(p_rec.disk_1_percent or 0.0),
                        'disk_2_type': p_rec.disk_2_type,
                        'disk_2_size_gb': float(p_rec.disk_2_size_gb or 0.0),
                        'disk_2_used_gb': round(float(p_rec.disk_2_used_gb or ((float(p_rec.disk_2_size_gb or 0.0) * float(p_rec.disk_2_percent or 0.0) / 100.0) if float(p_rec.disk_2_size_gb or 0.0) > 0 else 0.0)), 2),
                        'disk_2_percent': float(p_rec.disk_2_percent or 0.0),
                        'disk_3_type': p_rec.disk_3_type,
                        'disk_3_size_gb': float(p_rec.disk_3_size_gb or 0.0),
                        'disk_3_used_gb': round(float(p_rec.disk_3_used_gb or ((float(p_rec.disk_3_size_gb or 0.0) * float(p_rec.disk_3_percent or 0.0) / 100.0) if float(p_rec.disk_3_size_gb or 0.0) > 0 else 0.0)), 2),
                        'disk_3_percent': float(p_rec.disk_3_percent or 0.0),
                        'storage_breakdown': '',
                        'status': p_rec.status or 'Healthy',
                        'entered_by': p_rec.entered_by or 'Prometheus',
                        'created_by': p_rec.created_by,
                    })

        def _node_priority_key(n):
            st = n.get('status', 'Healthy')
            if st in ('Outage', 'Critical', 'Offline', 'Failed'):
                return 0
            elif st in ('Below SLA', 'Warning'):
                return 1
            return 2

        consolidated_nodes.sort(key=lambda n: (_node_priority_key(n), -n.get('date').toordinal() if hasattr(n.get('date'), 'toordinal') else 0))

        total_node_health_count = len(consolidated_nodes)
        paginator = Paginator(consolidated_nodes, 10)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        kpi_unhealthy_count = sum(1 for n in consolidated_nodes if n['status'] in ['Critical', 'Warning'])
        avg_cpu = sum(n['cpu_percent'] for n in consolidated_nodes) / len(consolidated_nodes) if consolidated_nodes else 0.0
        avg_mem = sum(n['memory_percent'] for n in consolidated_nodes) / len(consolidated_nodes) if consolidated_nodes else 0.0
        kpi_avg_cpu = f"{round(avg_cpu, 1)}%" if consolidated_nodes else 'N/A'
        kpi_avg_mem = f"{round(avg_mem, 1)}%" if consolidated_nodes else 'N/A'
    else:
        # Virtual Machines (VM-level)
        queryset = ServerHealth.objects.filter(
            Q(entered_by='Script') | ~Q(server__iregex=r'^(pvenode|nmspvedr|ceph-dr|infra|ebs|olkvm|proxmox)')
        ).annotate(
            priority_order=Case(
                When(status__in=['Outage', 'Critical', 'Offline'], then=Value(0)),
                When(status__in=['Below SLA', 'Warning'], then=Value(1)),
                default=Value(2),
                output_field=IntegerField()
            )
        ).order_by('priority_order', '-date', '-updated_at')

        if selected_vm:
            queryset = queryset.filter(server__iexact=selected_vm)

        if current_db:
            queryset = queryset.filter(database=current_db)
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        paginator = Paginator(queryset, 10)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        kpi_unhealthy_count = queryset.filter(status__in=['Critical', 'Warning']).count()
        avg_cpu = queryset.aggregate(Avg('cpu_percent'))['cpu_percent__avg']
        avg_mem = queryset.aggregate(Avg('memory_percent'))['memory_percent__avg']
        kpi_avg_cpu = f"{round(avg_cpu, 1)}%" if avg_cpu is not None else 'N/A'
        kpi_avg_mem = f"{round(avg_mem, 1)}%" if avg_mem is not None else 'N/A'

    # Build deduplicated single-pane-of-glass current VM fleet status
    vm_fleet_info = _get_guest_vm_fleet_summary(selected_node='All Nodes', selected_vm=selected_vm, include_ccis=True)
    current_vm_fleet = vm_fleet_info['vms']
    vm_fleet_kpis = vm_fleet_info['kpis']

    ctx = {
        'page_obj': page_obj,
        'current_vm_fleet': current_vm_fleet,
        'vm_fleet_kpis': vm_fleet_kpis,
        'is_admin': request.user.is_admin,
        'can_view_db_sh': can_view_db_sh,
        'can_view_infra_sh': can_view_infra_sh,
        'can_add_sh': (
            is_admin_or_super
            or request.user.has_perm('api.add_databaseserverhealth')
            or request.user.has_perm('api.add_infrastructureserverhealth')
        ),
        'current_tab': current_tab,
        'selected_node': selected_node,
        'selected_vm': selected_vm,
        'vm_choices': vm_choices,
        'total_node_health_count': total_node_health_count,
        'total_vm_health_count': total_vm_health_count,
        'current_db': current_db,
        'start_date': start_date,
        'end_date': end_date,
        'kpi_unhealthy_count': kpi_unhealthy_count,
        'kpi_avg_cpu': kpi_avg_cpu,
        'kpi_avg_mem': kpi_avg_mem,
    }
    return render(request, 'server_health/list.html', ctx)

@login_required
def server_health_create(request):
    if not (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.add_databaseserverhealth')
        or request.user.has_perm('api.add_infrastructureserverhealth')
    ):
        messages.error(request, 'You do not have permission to create server health records.')
        return redirect('server_health_list')

    if request.method == 'POST':
        form = ServerHealthForm(request.POST)
        if form.is_valid():
            health = form.save(commit=False)
            health.created_by = request.user
            health.save()
            messages.success(request, 'Server health record created successfully.')
            return redirect('server_health_list')
    else:
        form = ServerHealthForm()
    return render(request, 'server_health/form.html', {'form': form, 'title': 'Create Server Health Record'})

@login_required
def server_health_edit(request, pk):
    health = get_object_or_404(ServerHealth, pk=pk)
    
    if health.entered_by in ['Script', 'Prometheus']:
        messages.error(request, 'Server health records generated by automated scripts or Prometheus cannot be edited.')
        return redirect('server_health_list')
        
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        request.user.has_perm('api.change_databaseserverhealth') or
        request.user.has_perm('api.change_infrastructureserverhealth')
    )
    is_creator_within_time = (health.created_by == request.user) and ((timezone.now() - health.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You can only edit your own records within 5 minutes of creation.')
        return redirect('server_health_list')
    
    if request.method == 'POST':
        form = ServerHealthForm(request.POST, instance=health)
        if form.is_valid():
            form.save()
            messages.success(request, 'Server health record updated successfully.')
            return redirect('server_health_list')
    else:
        form = ServerHealthForm(instance=health)
    
    return render(request, 'server_health/form.html', {
        'form': form, 
        'title': 'Edit Server Health Record',
        'can_edit': True,
        'health': health
    })

@login_required
def maintenance_list(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db_maint = is_admin_or_super or request.user.has_perm('api.view_databasemaintenance')
    can_view_infra_maint = is_admin_or_super or request.user.has_perm('api.view_infrastructuremaintenance')
    can_view_all_maint = is_admin_or_super or (can_view_db_maint and can_view_infra_maint)

    if not can_view_db_maint and not can_view_infra_maint:
        messages.error(request, 'You do not have permission to view maintenance records.')
        return redirect('dashboard')

    from django.db.models import Sum, Q

    base_qs = MaintenanceRegister.objects.prefetch_related('change_logs', 'change_logs__changed_by').all().order_by('-date', '-created_at')

    # Tabs: 'all', 'database', 'infrastructure' with granular permissions enforcement
    requested_tab = request.GET.get('tab', '').lower()
    if requested_tab == 'infrastructure':
        if not can_view_infra_maint:
            messages.warning(request, 'You do not have permission to view Infrastructure Maintenance.')
            return redirect('/maintenance/?tab=database')
        current_tab = 'infrastructure'
    elif requested_tab == 'database':
        if not can_view_db_maint:
            messages.warning(request, 'You do not have permission to view Database Maintenance.')
            return redirect('/maintenance/?tab=infrastructure')
        current_tab = 'database'
    elif requested_tab == 'all':
        if not can_view_all_maint:
            current_tab = 'database' if can_view_db_maint else 'infrastructure'
        else:
            current_tab = 'all'
    else:
        if can_view_all_maint:
            current_tab = 'all'
        elif can_view_db_maint:
            current_tab = 'database'
        else:
            current_tab = 'infrastructure'

    # Target filter: single db or single node
    current_target = request.GET.get('target', '').strip()
    if not current_target and request.GET.get('database'):
        current_target = request.GET.get('database').strip()

    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')

    # Tab counts for headers
    total_all_count = MaintenanceRegister.objects.count()
    total_db_count = MaintenanceRegister.objects.filter(
        Q(category='Database') | Q(database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'])
    ).exclude(category='Infrastructure').count()
    total_infra_count = MaintenanceRegister.objects.filter(
        Q(category='Infrastructure') | Q(database='Infrastructure')
    ).count()

    queryset = base_qs

    # Filter by tab
    if current_tab == 'database':
        if current_target and current_target not in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            current_target = ''
        queryset = queryset.filter(
            Q(category='Database') | Q(database__in=['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL'])
        ).exclude(category='Infrastructure')
    elif current_tab == 'infrastructure':
        if current_target in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            current_target = ''
        queryset = queryset.filter(
            Q(category='Infrastructure') | Q(database='Infrastructure')
        )

    # Filter by specific target
    if current_target:
        if current_target in ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']:
            queryset = queryset.filter(database=current_target)
        elif current_target == 'Infrastructure':
            queryset = queryset.filter(Q(category='Infrastructure') | Q(database='Infrastructure'))
        elif current_target == 'OLKVM' or current_target in ['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug', 'OLKVM Cluster']:
            queryset = queryset.filter(
                Q(node_name__iexact='OLKVM') |
                Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug']) |
                Q(system__icontains='olkvm') |
                Q(system__icontains='nmsinfra') |
                Q(system__icontains='nmsebs')
            )
        else:
            queryset = queryset.filter(
                Q(node_name__icontains=current_target) |
                Q(system__icontains=current_target) |
                Q(database__icontains=current_target)
            )

    if start_date:
        queryset = queryset.filter(date__gte=start_date)
    if end_date:
        queryset = queryset.filter(date__lte=end_date)

    # Calculate KPIs based on the active query filters
    kpis = {
        'scheduled': queryset.filter(status__in=['Scheduled', 'In Progress']).count(),
        'completed': queryset.filter(status='Completed').count(),
        'downtime': round(sum(float(r.duration_hrs) for r in queryset.filter(status__in=['Completed', 'Failed'])), 1),
    }

    completed_failed_count = queryset.filter(status__in=['Completed', 'Failed']).count()
    if completed_failed_count > 0:
        kpis['success_rate'] = round((kpis['completed'] / completed_failed_count * 100.0), 1)
    else:
        kpis['success_rate'] = 100.0

    paginator = Paginator(queryset, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    node_choices = [
        ('OLKVM', 'OLKVM (Oracle DB & EBS)'),
        ('pvenode1', 'Proxmox — pvenode1 (tomcatvm)'),
        ('pvenode2', 'Proxmox — pvenode2 (jumphost & monitoring)'),
        ('pvenode3', 'Proxmox — pvenode3 (databasevm / Pentana)'),
        ('Proxmox', 'Proxmox Cluster (General)'),
    ]

    can_add_maint = (
        is_admin_or_super or 
        (can_view_db_maint and request.user.has_perm('api.add_databasemaintenance')) or
        (can_view_infra_maint and request.user.has_perm('api.add_infrastructuremaintenance'))
    )

    return render(request, 'maintenance/list.html', {
        'page_obj': page_obj, 
        'is_admin': request.user.is_admin,
        'can_view_all_maint': can_view_all_maint,
        'can_view_db_maint': can_view_db_maint,
        'can_view_infra_maint': can_view_infra_maint,
        'can_add_maint': can_add_maint,
        'current_tab': current_tab,
        'current_target': current_target,
        'current_db': current_target,
        'start_date': start_date,
        'end_date': end_date,
        'total_all_count': total_all_count,
        'total_db_count': total_db_count,
        'total_infra_count': total_infra_count,
        'node_choices': node_choices,
        'kpis': kpis
    })

@login_required
def maintenance_create(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_add_db = is_admin_or_super or request.user.has_perm('api.add_databasemaintenance')
    can_add_infra = is_admin_or_super or request.user.has_perm('api.add_infrastructuremaintenance')

    if not can_add_db and not can_add_infra:
        messages.error(request, 'You do not have permission to create maintenance records.')
        return redirect('maintenance_list')

    if request.method == 'POST':
        form = MaintenanceRegisterForm(request.POST, can_add_db=can_add_db, can_add_infra=can_add_infra)
        if form.is_valid():
            maintenance = form.save(commit=False)
            if maintenance.category == 'Infrastructure' and not can_add_infra:
                messages.error(request, 'You do not have permission to create Infrastructure Maintenance records.')
                return render(request, 'maintenance/form.html', {'form': form, 'title': 'Create Maintenance Record', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})
            if maintenance.category == 'Database' and not can_add_db:
                messages.error(request, 'You do not have permission to create Database Maintenance records.')
                return render(request, 'maintenance/form.html', {'form': form, 'title': 'Create Maintenance Record', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})

            maintenance.created_by = request.user
            maintenance.save()

            MaintenanceChangeLog.objects.create(
                maintenance=maintenance,
                changed_by=request.user,
                action='Created',
                new_status=maintenance.status,
                comment=form.cleaned_data.get('change_comment', '') or 'Initial change window registration'
            )

            messages.success(request, f'Maintenance record {maintenance.change_id} created successfully.')
            redirect_tab = 'infrastructure' if maintenance.category == 'Infrastructure' else 'database'
            return redirect(f'/maintenance/?tab={redirect_tab}')
        else:
            messages.error(request, 'Failed to save maintenance record. Please review the highlighted errors below.')
    else:
        form = MaintenanceRegisterForm(can_add_db=can_add_db, can_add_infra=can_add_infra)
    return render(request, 'maintenance/form.html', {'form': form, 'title': 'Create Maintenance Record', 'can_add_db': can_add_db, 'can_add_infra': can_add_infra})

@login_required
def maintenance_edit(request, pk):
    maintenance = get_object_or_404(MaintenanceRegister, pk=pk)

    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db = is_admin_or_super or request.user.has_perm('api.view_databasemaintenance')
    can_view_infra = is_admin_or_super or request.user.has_perm('api.view_infrastructuremaintenance')

    if (maintenance.category == 'Database' and not can_view_db) or (maintenance.category == 'Infrastructure' and not can_view_infra):
        messages.error(request, 'You do not have permission to view or edit this maintenance record.')
        return redirect('maintenance_list')
    
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        (maintenance.category == 'Database' and request.user.has_perm('api.change_databasemaintenance')) or
        (maintenance.category == 'Infrastructure' and request.user.has_perm('api.change_infrastructuremaintenance'))
    )
    is_creator_within_time = (maintenance.created_by == request.user) and ((timezone.now() - maintenance.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You can only edit your own records within 5 minutes of creation.')
        return redirect('maintenance_list')
    
    if request.method == 'POST':
        old_status = maintenance.status
        form = MaintenanceRegisterForm(request.POST, instance=maintenance, can_add_db=can_view_db, can_add_infra=can_view_infra)
        if form.is_valid():
            maint = form.save()
            comment = form.cleaned_data.get('change_comment', '').strip()
            MaintenanceChangeLog.objects.create(
                maintenance=maint,
                changed_by=request.user,
                action='Updated',
                old_status=old_status,
                new_status=maint.status,
                comment=comment or f'Status updated to {maint.status}'
            )
            messages.success(request, f'Maintenance record {maint.change_id} updated successfully.')
            redirect_tab = 'infrastructure' if maint.category == 'Infrastructure' else 'database'
            return redirect(f'/maintenance/?tab={redirect_tab}')
        else:
            messages.error(request, 'Failed to update maintenance record. Please review the errors below.')
    else:
        form = MaintenanceRegisterForm(instance=maintenance, can_add_db=can_view_db, can_add_infra=can_view_infra)
    
    change_logs = maintenance.change_logs.all().select_related('changed_by')
    
    return render(request, 'maintenance/form.html', {
        'form': form, 
        'title': 'Edit Maintenance Record',
        'can_edit': True,
        'maintenance': maintenance,
        'change_logs': change_logs,
        'can_add_db': can_view_db,
        'can_add_infra': can_view_infra
    })

def _annotate_cumulative_growth(queryset):
    """
    Annotates each CapacityPlanning record in a queryset/list with:
    - cumulative_growth_gb: net growth from the earliest record of that database in the filtered period
    - cumulative_growth_percent: percentage growth relative to that earliest baseline record
    - baseline_month_label: formatted month of the baseline record (e.g., 'Jul 2026')
    """
    records = list(queryset)
    baselines = {}
    for rec in reversed(records):
        db = rec.database
        if db not in baselines:
            baselines[db] = rec

    for rec in records:
        base_rec = baselines.get(rec.database)
        if base_rec and base_rec.database_size_gb and float(base_rec.database_size_gb) > 0:
            base_size = float(base_rec.database_size_gb)
            curr_size = float(rec.database_size_gb or 0.0)
            cum_gb = round(curr_size - base_size, 2)
            cum_pct = round((cum_gb / base_size) * 100.0, 2)
            rec.cumulative_growth_gb = Decimal(f"{cum_gb:.2f}")
            rec.cumulative_growth_percent = Decimal(f"{cum_pct:.2f}")
            rec.baseline_month_label = base_rec.month.strftime('%b %Y')
            rec.is_baseline_month = (rec.pk == base_rec.pk)
        else:
            rec.cumulative_growth_gb = Decimal('0.00')
            rec.cumulative_growth_percent = Decimal('0.00')
            rec.baseline_month_label = ''
            rec.is_baseline_month = True
    return records


@login_required
def capacity_list(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db_capacity = is_admin_or_super or request.user.has_perm('api.view_databasecapacity')
    can_view_infra_capacity = is_admin_or_super or request.user.has_perm('api.view_infrastructurecapacity')

    if not can_view_db_capacity and not can_view_infra_capacity:
        messages.error(request, 'You do not have permission to view Database or Infrastructure Capacity records.')
        return redirect('dashboard')

    requested_tab = request.GET.get('tab', '').lower()
    if requested_tab == 'infrastructure':
        if not can_view_infra_capacity:
            messages.warning(request, 'You do not have permission to view Infrastructure Capacity.')
            return redirect('capacity_list')
        current_tab = 'infrastructure'
    elif requested_tab == 'database':
        if not can_view_db_capacity:
            messages.warning(request, 'You do not have permission to view Database Capacity.')
            return redirect('/capacity/?tab=infrastructure')
        current_tab = 'database'
    else:
        current_tab = 'database' if can_view_db_capacity else 'infrastructure'

    selected_node = request.GET.get('node_select', 'All Nodes')
    node_ctx = _build_node_dashboard_context(selected_node=selected_node)

    queryset = CapacityPlanning.objects.all().order_by('-month', '-updated_at')
    
    current_db = request.GET.get('database', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    if current_db:
        queryset = queryset.filter(database=current_db)
    if start_date:
        queryset = queryset.filter(month__gte=start_date)
    if end_date:
        queryset = queryset.filter(month__lte=end_date)

    annotated_records = _annotate_cumulative_growth(queryset)
    paginator = Paginator(annotated_records, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Capacity Redesign calculations
    dbs = ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']
    latest_records = {}
    for db in dbs:
        rec = CapacityPlanning.objects.filter(database=db).order_by('-month', '-updated_at').first()
        if rec:
            latest_records[db] = rec
            
    # Calculate overall KPIs
    kpi_capacity = 0.0
    kpi_used = 0.0
    kpi_free = 0.0
    kpi_growth = 0.0
    kpi_size = 0.0
    
    for db, rec in latest_records.items():
        if current_db and db != current_db:
            continue
        cap = float(rec.disk_capacity_gb)
        used_pct = float(rec.disk_used_percent)
        free = float(rec.available_capacity_gb)
        growth = float(rec.growth_gb)
        size = float(rec.database_size_gb)
        
        # Handle MySQL July 0.00 capacity inconsistency in-memory
        if cap == 0.0 and free == 0.0 and used_pct > 0:
            cap = size * 5.0 if used_pct == 20 else size / (used_pct/100.0)
            free = cap - size
            
        kpi_capacity += cap
        kpi_used += (cap * used_pct / 100.0)
        kpi_free += free
        kpi_growth += growth
        kpi_size += size
        
    kpi_used_percent = round((kpi_used / kpi_capacity * 100.0), 1) if kpi_capacity > 0 else 0.0
    kpi_growth_percent = round((kpi_growth / kpi_capacity * 100.0), 2) if kpi_capacity > 0 else 0.0
    
    # Build capacity health panels
    health_panels = []
    for db in dbs:
        rec = latest_records.get(db)
        if rec:
            cap = float(rec.disk_capacity_gb)
            used_pct = float(rec.disk_used_percent)
            free = float(rec.available_capacity_gb)
            growth = float(rec.growth_gb)
            size = float(rec.database_size_gb)
            
            if cap == 0.0 and free == 0.0 and used_pct > 0:
                cap = size * 5.0 if used_pct == 20 else size / (used_pct/100.0)
                free = cap - size
                
            if used_pct < 70.0:
                status = 'Healthy'
                status_class = 'success'
            elif used_pct < 85.0:
                status = 'Monitor'
                status_class = 'warning'
            elif used_pct < 95.0:
                status = 'Warning'
                status_class = 'orange'
            else:
                status = 'Critical'
                status_class = 'danger'
                
            health_panels.append({
                'database': db,
                'used_percent': round(used_pct, 1),
                'used_gb': round(cap * used_pct / 100.0, 1),
                'capacity_gb': round(cap, 1),
                'database_size_gb': round(size, 1),
                'free_gb': round(free, 1),
                'growth_gb': round(growth, 2),
                'growth_percent': round((growth / size * 100.0), 2) if size > 0 else 0.0,
                'status': status,
                'status_class': status_class
            })
            
    # Build growth trend chart data (SVG coordinates)
    if current_db:
        trend_db = current_db
        trend_recs = CapacityPlanning.objects.filter(database=trend_db).order_by('month')
        trend_months_list = [
            {'month': r.month, 'size_gb': float(r.database_size_gb)}
            for r in list(trend_recs)[-6:]
        ]
    else:
        trend_db = "All Databases"
        # Group by month and sum database_size_gb across all databases
        unique_months = (
            CapacityPlanning.objects.order_by('month')
            .values_list('month', flat=True)
            .distinct()
        )
        unique_months = list(unique_months)[-6:]
        trend_months_list = []
        for m in unique_months:
            m_size = CapacityPlanning.objects.filter(month=m).aggregate(Sum('database_size_gb'))['database_size_gb__sum'] or 0.0
            trend_months_list.append({'month': m, 'size_gb': float(m_size)})
    
    trend_polyline_points = ""
    trend_data_points = []
    if trend_months_list:
        max_gb = float(max(r['size_gb'] for r in trend_months_list))
        min_gb = float(min(r['size_gb'] for r in trend_months_list))
        gb_range = max(1.0, max_gb - min_gb)
        
        svg_points = []
        for idx, r in enumerate(trend_months_list):
            m_val = float(r['size_gb'])
            x = 40 + idx * 64
            y = 20 + (max_gb - m_val) * 80 / gb_range
            svg_points.append(f"{x},{y}")
            
            trend_data_points.append({
                'x': x,
                'y': y,
                'text_y': y - 8,
                'name': r['month'].strftime('%b'),
                'value': round(m_val, 1)
            })
        trend_polyline_points = " ".join(svg_points)
        
    # Build Forecast Block (Linear projection aligned with capacity log metrics)
    forecast_info = {}
    if current_db:
        # Specific database scope
        db_recs = CapacityPlanning.objects.filter(database=current_db).order_by('-month', '-updated_at')[:3]
        if db_recs.exists():
            latest = db_recs[0]
            # Use the latest verified runway and consumption metrics for consistent alignment with the log table
            runway_data = latest.runway_info
            growth_val = float(latest.growth_gb or 0.0)
            
            cap = float(latest.disk_capacity_gb)
            used_pct = float(latest.disk_used_percent)
            free = float(latest.available_capacity_gb)
            size = float(latest.database_size_gb)
            
            if cap == 0.0 and free == 0.0 and used_pct > 0:
                cap = size * 5.0 if used_pct == 20 else size / (used_pct/100.0)
                free = cap - size
                
            warning_used_gb = cap * 0.8
            current_used_gb = cap * used_pct / 100.0
            space_left_gb = warning_used_gb - current_used_gb
            
            if growth_val > 0.01:
                headroom_months = space_left_gb / growth_val
                daily_burn = round(growth_val / 30.4, 2)
                if headroom_months < 0:
                    headroom_str = "Exceeded threshold"
                    est_date_str = "Exceeded (>=80%)"
                elif headroom_months > 60:
                    headroom_str = "> 5 years"
                    est_date_str = "Safe (> 5 yrs)"
                else:
                    headroom_str = f"{round(headroom_months, 1)} months"
                    est_days = headroom_months * 30.44
                    est_date = latest.month + timedelta(days=est_days)
                    est_date_str = est_date.strftime('%B %Y')
            else:
                headroom_str = "Infinite"
                est_date_str = "Safe"
                daily_burn = 0.0

            forecast_info = {
                'database': current_db,
                'current_used_pct': round(used_pct, 1),
                'monthly_burn': round(growth_val, 2),
                'daily_burn': daily_burn,
                'avg_growth': round(growth_val, 2),
                'headroom_months': headroom_str,
                'est_date': est_date_str,
                'runway_days': runway_data['days'],
                'runway_text': runway_data['text'],
                'runway_badge': runway_data['badge'],
            }
    else:
        # Fleet-wide scope (All Databases combined)
        unique_months = CapacityPlanning.objects.order_by('-month').values_list('month', flat=True).distinct()[:3]
        if unique_months:
            fleet_months = []
            for month in unique_months:
                month_recs = CapacityPlanning.objects.filter(month=month)
                total_cap = 0.0
                total_used = 0.0
                total_growth = 0.0
                total_free = 0.0
                
                for r in month_recs:
                    cap = float(r.disk_capacity_gb)
                    used_pct = float(r.disk_used_percent)
                    size = float(r.database_size_gb)
                    free = float(r.available_capacity_gb)
                    
                    if cap == 0.0 and free == 0.0 and used_pct > 0:
                        cap = size * 5.0 if used_pct == 20 else size / (used_pct/100.0)
                        free = cap - size
                        
                    total_cap += cap
                    total_used += (cap * used_pct / 100.0)
                    total_growth += float(r.growth_gb)
                    total_free += free
                    
                fleet_months.append({
                    'month': month,
                    'capacity_gb': total_cap,
                    'used_gb': total_used,
                    'growth_gb': total_growth,
                    'free_gb': total_free
                })
                
            if fleet_months:
                latest = fleet_months[0]
                growth_val = latest['growth_gb']
                cap = latest['capacity_gb']
                used_pct = (latest['used_gb'] / cap * 100.0) if cap > 0 else 0.0
                fleet_free = latest['free_gb'] if latest['free_gb'] > 0 else max(0.0, cap - latest['used_gb'])
                
                warning_used_gb = cap * 0.8
                current_used_gb = latest['used_gb']
                space_left_gb = warning_used_gb - current_used_gb
                
                if growth_val > 0.01 and fleet_free > 0:
                    daily_burn = round(growth_val / 30.4, 2)
                    runway_days = max(1, int(fleet_free / (growth_val / 30.4))) if (growth_val / 30.4) > 0 else 9999
                    if used_pct < 75.0 and fleet_free >= 50.0 and runway_days < 60:
                        runway_days = 9999
                    headroom_months = space_left_gb / growth_val
                    if headroom_months < 0:
                        headroom_str = "Exceeded threshold"
                        est_date_str = "Exceeded (>=80%)"
                    elif headroom_months > 60:
                        headroom_str = "> 5 years"
                        est_date_str = "Safe (> 5 yrs)"
                    else:
                        headroom_str = f"{round(headroom_months, 1)} months"
                        est_days = headroom_months * 30.44
                        est_date = latest['month'] + timedelta(days=est_days)
                        est_date_str = est_date.strftime('%B %Y')
                else:
                    headroom_str = "Infinite"
                    est_date_str = "Safe"
                    daily_burn = 0.0
                    runway_days = 9999

                if used_pct >= 95.0:
                    runway_text = "< 7 days (Critical)"
                    runway_badge = 'critical'
                elif runway_days <= 7:
                    runway_text = f"{runway_days} days"
                    runway_badge = 'critical'
                elif runway_days <= 30:
                    runway_text = f"{runway_days} days"
                    runway_badge = 'warning'
                elif runway_days <= 90:
                    runway_text = f"{runway_days} days"
                    runway_badge = 'warning'
                elif runway_days <= 365:
                    mos = round(runway_days / 30.4, 1)
                    runway_text = f"{mos} mos ({runway_days}d)"
                    runway_badge = 'healthy'
                else:
                    runway_text = "> 1 Year"
                    runway_badge = 'stable'
                    
                forecast_info = {
                    'database': 'All Databases',
                    'current_used_pct': round(used_pct, 1),
                    'monthly_burn': round(growth_val, 2),
                    'daily_burn': daily_burn,
                    'avg_growth': round(growth_val, 2),
                    'headroom_months': headroom_str,
                    'est_date': est_date_str,
                    'runway_days': runway_days,
                    'runway_text': runway_text,
                    'runway_badge': runway_badge,
                }
    
    raw_node_capacity = node_ctx.get('node_capacity_records', [])
    for cap_r in raw_node_capacity:
        cap_gb_val = float(cap_r.get('capacity_gb') or 0.0)
        used_gb_val = float(cap_r.get('used_gb') or 0.0)
        free_gb_val = float(cap_r.get('free_gb') or 0.0)
        cap_r['capacity_display'] = f"{round(cap_gb_val / 1024.0, 2)} TB" if abs(cap_gb_val) >= 1024.0 else f"{round(cap_gb_val, 1)} GB"
        cap_r['used_display'] = f"{round(used_gb_val / 1024.0, 2)} TB" if abs(used_gb_val) >= 1024.0 else f"{round(used_gb_val, 1)} GB"
        cap_r['free_display'] = f"{round(free_gb_val / 1024.0, 2)} TB" if abs(free_gb_val) >= 1024.0 else f"{round(free_gb_val, 1)} GB"
    total_infra_capacity = len(raw_node_capacity)
    infra_page = request.GET.get('page') if current_tab == 'infrastructure' else request.GET.get('infra_page')
    infra_paginator = Paginator(raw_node_capacity, 10)
    node_cap_page_obj = infra_paginator.get_page(infra_page)

    def _cap_disp(v):
        fv = float(v or 0.0)
        return f"{round(fv / 1024.0, 2)} TB" if abs(fv) >= 1024.0 else f"{round(fv, 1)} GB"

    for hp in health_panels:
        hp['capacity_display'] = _cap_disp(hp.get('capacity_gb'))
        hp['used_display'] = _cap_disp(hp.get('used_gb'))
        hp['free_display'] = _cap_disp(hp.get('free_gb'))
        hp['database_size_display'] = _cap_disp(hp.get('database_size_gb'))

    ctx = {
        'page_obj': page_obj, 
        'is_admin': request.user.is_admin,
        'can_view_db_capacity': can_view_db_capacity,
        'can_view_infra_capacity': can_view_infra_capacity,
        'current_tab': current_tab,
        'selected_node': selected_node,
        'total_db_capacity_count': CapacityPlanning.objects.count(),
        'total_infra_capacity_count': total_infra_capacity,
        'node_cap_page_obj': node_cap_page_obj,
        'current_db': current_db,
        'start_date': start_date,
        'end_date': end_date,
        
        # Redesign KPIs
        'kpi_capacity': round(kpi_capacity, 1),
        'kpi_capacity_display': _cap_disp(kpi_capacity),
        'kpi_used_gb': round(kpi_used, 1),
        'kpi_used_display': _cap_disp(kpi_used),
        'kpi_used_percent': kpi_used_percent,
        'kpi_free_gb': round(kpi_free, 1),
        'kpi_free_display': _cap_disp(kpi_free),
        'kpi_growth_gb': round(kpi_growth, 2),
        'kpi_growth_percent': kpi_growth_percent,
        'health_panels': health_panels,
        'trend_db': trend_db,
        'trend_polyline_points': trend_polyline_points,
        'trend_data_points': trend_data_points,
        'forecast_info': forecast_info
    }
    ctx.update(node_ctx)
    ctx['node_capacity_records'] = node_cap_page_obj
    ctx['node_cap_page_obj'] = node_cap_page_obj
    ctx['total_infra_capacity_count'] = total_infra_capacity
    return render(request, 'capacity/list.html', ctx)

@login_required
def capacity_print(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    if not (is_admin_or_super or request.user.has_perm('api.view_databasecapacity')):
        messages.error(request, 'You do not have permission to print database capacity reports.')
        return redirect('capacity_list')
    queryset = CapacityPlanning.objects.all().order_by('-month', '-updated_at')
    
    current_db = request.GET.get('database', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    download_mode = request.GET.get('download', '').lower() == 'true'
    if current_db:
        queryset = queryset.filter(database=current_db)
    if start_date:
        queryset = queryset.filter(month__gte=start_date)
    if end_date:
        queryset = queryset.filter(month__lte=end_date)
    queryset = _annotate_cumulative_growth(queryset)

    dbs = ['Oracle', 'MySQL', 'MS SQL Server', 'PostgreSQL']
    latest_records = {}
    for db in dbs:
        if current_db and db != current_db:
            continue
        rec_qs = CapacityPlanning.objects.filter(database=db)
        if start_date:
            rec_qs = rec_qs.filter(month__gte=start_date)
        if end_date:
            rec_qs = rec_qs.filter(month__lte=end_date)
        rec = rec_qs.order_by('-month', '-updated_at').first()
        if rec:
            latest_records[db] = rec

    kpi_capacity = 0.0
    kpi_used = 0.0
    kpi_free = 0.0
    kpi_growth = 0.0
    kpi_size = 0.0
    health_panels = []

    for db, rec in latest_records.items():
        cap = float(rec.disk_capacity_gb)
        used_pct = float(rec.disk_used_percent)
        free = float(rec.available_capacity_gb)
        growth = float(rec.growth_gb)
        size = float(rec.database_size_gb)

        if cap == 0.0 and free == 0.0 and used_pct > 0:
            cap = size * 5.0 if used_pct == 20 else size / (used_pct / 100.0)
            free = cap - size

        used_gb = round(cap * used_pct / 100.0, 2)
        kpi_capacity += cap
        kpi_used += used_gb
        kpi_free += free
        kpi_growth += growth
        kpi_size += size

        if used_pct < 70.0:
            status = 'Healthy'
            status_class = 'healthy'
        elif used_pct < 85.0:
            status = 'Monitor'
            status_class = 'warning'
        else:
            status = 'Critical'
            status_class = 'critical'

        health_panels.append({
            'database': db,
            'host': 'nmsinfra' if db == 'Oracle' else ('nickledbnew' if db == 'MySQL' else ('ccisprod_db' if db == 'PostgreSQL' else 'Pentana')),
            'month_str': rec.month.strftime('%b %Y'),
            'database_size_gb': round(size, 2),
            'disk_capacity_gb': round(cap, 2),
            'disk_used_gb': used_gb,
            'available_capacity_gb': round(free, 2),
            'disk_used_percent': round(used_pct, 2),
            'tablespace_used_percent': f"{rec.tablespace_used_percent}%" if db != 'MS SQL Server' else 'N/A',
            'growth_gb': round(growth, 2),
            'growth_percent': round(float(rec.growth_percent), 2),
            'largest_table': rec.largest_table,
            'status': status,
            'status_class': status_class,
        })

    kpi_used_percent = round((kpi_used / kpi_capacity * 100.0), 1) if kpi_capacity > 0 else 0.0
    kpi_growth_percent = round((kpi_growth / kpi_capacity * 100.0), 2) if kpi_capacity > 0 else 0.0

    # Format user extracted name
    user = request.user
    full_name = f"{user.first_name} {user.last_name}".strip()
    if not full_name:
        username = user.username
        if '.' in username:
            parts = username.split('.')
            full_name = " ".join([p.capitalize() for p in parts])
        else:
            full_name = username.capitalize()

    context = {
        'queryset': queryset,
        'current_db': current_db if current_db else 'All Databases',
        'start_date': start_date,
        'end_date': end_date,
        'extracted_by': full_name,
        'extracted_at': timezone.localtime(timezone.now()).strftime('%d %b %Y, %H:%M'),
        'reporting_period_str': f"{start_date} to {end_date}" if (start_date or end_date) else "All Time",
        'kpi_size': round(kpi_size, 2),
        'kpi_capacity': round(kpi_capacity, 2),
        'kpi_used': round(kpi_used, 2),
        'kpi_free': round(kpi_free, 2),
        'kpi_growth': round(kpi_growth, 2),
        'kpi_used_percent': kpi_used_percent,
        'kpi_growth_percent': kpi_growth_percent,
        'health_panels': health_panels,
        'download_mode': download_mode,
    }
    return render(request, 'capacity/print.html', context)

@login_required
def capacity_excel(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    if not (is_admin_or_super or request.user.has_perm('api.view_databasecapacity')):
        messages.error(request, 'You do not have permission to export database capacity records.')
        return redirect('capacity_list')
    
    queryset = CapacityPlanning.objects.all().order_by('-month', '-updated_at')
    current_db = request.GET.get('database', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    if current_db:
        queryset = queryset.filter(database=current_db)
    if start_date:
        queryset = queryset.filter(month__gte=start_date)
    if end_date:
        queryset = queryset.filter(month__lte=end_date)
    queryset = _annotate_cumulative_growth(queryset)

    db_display = current_db if current_db else "All Databases"
    period_display = f"{start_date}_to_{end_date}" if (start_date or end_date) else "All_Time"
    
    # Format user name
    user = request.user
    full_name = f"{user.first_name} {user.last_name}".strip()
    if not full_name:
        username = user.username
        if '.' in username:
            parts = username.split('.')
            full_name = " ".join([p.capitalize() for p in parts])
        else:
            full_name = username.capitalize()

    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter
        
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Capacity Planning"
        
        # Style Definitions
        font_title = Font(name='Segoe UI', size=14, bold=True, color='002569')
        font_header = Font(name='Segoe UI', size=11, bold=True, color='FFFFFF')
        font_body = Font(name='Segoe UI', size=10)
        
        fill_header = PatternFill(start_color='002569', end_color='002569', fill_type='solid')
        fill_even = PatternFill(start_color='F4F7FC', end_color='F4F7FC', fill_type='solid')
        
        align_center = Alignment(horizontal='center', vertical='center')
        align_left = Alignment(horizontal='left', vertical='center')
        
        border_thin = Border(
            left=Side(style='thin', color='D1D7E0'),
            right=Side(style='thin', color='D1D7E0'),
            top=Side(style='thin', color='D1D7E0'),
            bottom=Side(style='thin', color='D1D7E0')
        )
        
        # Title Block
        ws.merge_cells('A1:J1')
        ws['A1'] = f"Capacity Tracking Report for {db_display} - ({period_display.replace('_', ' ')})"
        ws['A1'].font = font_title
        ws['A1'].alignment = align_left
        ws.row_dimensions[1].height = 30
        
        ws.append([]) # Empty row
        
        # Headers
        headers = [
            "Month", "Database", "Database Size (GB)", "Monthly Growth (GB)", "Monthly Growth (%)",
            "Cumulative Growth (GB)", "Cumulative Growth (%)",
            "Total Disk Capacity (GB)", "Disk Used %", "Tablespace Used %", "Free Disk Space (GB)", "Largest Table"
        ]
        ws.append(headers)
        ws.row_dimensions[3].height = 25
        
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=3, column=col_num)
            cell.font = font_header
            cell.fill = fill_header
            cell.alignment = align_center
            cell.border = border_thin
            
        row_num = 4
        for item in queryset:
            growth_pct = f"{item.growth_percent}%"
            disk_cap = item.disk_capacity_gb
            tablespace_val = f"{item.tablespace_used_percent}%" if item.database != 'MS SQL Server' else 'N/A'
            
            row_data = [
                item.month.strftime('%B %Y'),
                item.database,
                float(item.database_size_gb),
                float(item.growth_gb),
                growth_pct,
                float(getattr(item, 'cumulative_growth_gb', 0.0)),
                f"{getattr(item, 'cumulative_growth_percent', 0.0)}%",
                float(disk_cap),
                float(item.disk_used_percent),
                tablespace_val if tablespace_val == 'N/A' else float(item.tablespace_used_percent),
                float(item.available_capacity_gb),
                item.largest_table
            ]
            ws.append(row_data)
            ws.row_dimensions[row_num].height = 20
            
            for col_num in range(1, 13):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = font_body
                cell.border = border_thin
                if row_num % 2 == 0:
                    cell.fill = fill_even
                
                if col_num in [1, 2, 12]:
                    cell.alignment = align_left
                else:
                    cell.alignment = align_center
            row_num += 1
            
        # Add metadata footer
        ws.append([])
        row_num += 1
        ws.cell(row=row_num, column=1, value=f"Extracted by {full_name} on {timezone.now().strftime('%d/%m/%Y')}").font = Font(name='Segoe UI', size=9, italic=True)
        
        # Adjust Column Widths
        import io
        for col_idx, col in enumerate(ws.columns, 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for cell in col:
                if cell.row == 1 or cell.row > row_num:
                    continue
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter].width = max(max_len + 3, 12)
            
        filename = f"Capacity_Report_{db_display.replace(' ', '_')}_{period_display}.xlsx"
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()
        response = HttpResponse(xlsx_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Content-Length'] = str(len(xlsx_bytes))
        return response
        
    except Exception:
        import csv
        response = HttpResponse(content_type='text/csv')
        filename = f"Capacity_Report_{db_display.replace(' ', '_')}_{period_display}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        writer = csv.writer(response)
        writer.writerow([f"Capacity Tracking Report for {db_display} - ({period_display.replace('_', ' ')})"])
        writer.writerow([])
        writer.writerow([
            "Month", "Database", "Database Size (GB)", "Growth (GB)", "Growth (%)",
            "Total Disk Capacity (GB)", "Disk Used %", "Tablespace Used %", "Free Disk Space (GB)", "Largest Table"
        ])
        for item in queryset:
            tablespace_val = f"{item.tablespace_used_percent}%" if item.database != 'MS SQL Server' else 'N/A'
            writer.writerow([
                item.month.strftime('%B %Y'),
                item.database,
                item.database_size_gb,
                item.growth_gb,
                f"{item.growth_percent}%",
                item.disk_capacity_gb,
                item.disk_used_percent,
                tablespace_val,
                item.available_capacity_gb,
                item.largest_table
            ])
            
        writer.writerow([])
        writer.writerow([f"Extracted by {full_name} on {timezone.now().strftime('%d/%m/%Y')}"])
        return response


@login_required
def capacity_infra_print(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    if not (is_admin_or_super or request.user.has_perm('api.view_infrastructurecapacity') or request.user.has_perm('api.view_infrastructuredashboard')):
        messages.error(request, 'You do not have permission to print Infrastructure Capacity reports.')
        return redirect('capacity_list')

    selected_node = request.GET.get('node_select', 'All Nodes')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    month_str = request.GET.get('month', '')

    reporting_month = None
    if month_str:
        try:
            reporting_month = datetime.strptime(month_str, '%Y-%m').date()
        except ValueError:
            reporting_month = None
    if not reporting_month and start_date:
        try:
            reporting_month = datetime.strptime(start_date, '%Y-%m-%d').date().replace(day=1)
        except ValueError:
            reporting_month = None
    if not reporting_month:
        reporting_month = timezone.now().date().replace(day=1)

    node_ctx = _build_node_dashboard_context(selected_node=selected_node, reporting_month=reporting_month)

    user = request.user
    full_name = f"{user.first_name} {user.last_name}".strip()
    if not full_name:
        username = user.username
        if '.' in username:
            parts = username.split('.')
            full_name = " ".join([p.capitalize() for p in parts])
        else:
            full_name = username.capitalize()

    reporting_period_str = f"{start_date} to {end_date}" if (start_date and end_date) else reporting_month.strftime('%B %Y')

    context = {
        'selected_node': selected_node,
        'start_date': start_date,
        'end_date': end_date,
        'reporting_period_str': reporting_period_str,
        'reporting_month_str': reporting_month.strftime('%B %Y'),
        'extracted_by': full_name,
        'extracted_at': timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M:%S'),
        'node_capacity_records': node_ctx['node_capacity_records'],
        'filtered_nodes': node_ctx['filtered_nodes'],
        'kpi_total_storage_gb': node_ctx['kpi_total_storage_gb'],
        'kpi_used_storage_gb': node_ctx['kpi_used_storage_gb'],
        'kpi_free_storage_gb': node_ctx['kpi_free_storage_gb'],
        'kpi_storage_used_pct': node_ctx['kpi_storage_used_pct'],
        'download_mode': request.GET.get('download', 'false'),
    }
    return render(request, 'capacity/infra_print.html', context)


@login_required
def capacity_infra_excel(request):
    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    if not (is_admin_or_super or request.user.has_perm('api.view_infrastructurecapacity') or request.user.has_perm('api.view_infrastructuredashboard')):
        messages.error(request, 'You do not have permission to export Infrastructure Capacity records.')
        return redirect('capacity_list')

    selected_node = request.GET.get('node_select', 'All Nodes')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    month_str = request.GET.get('month', '')

    reporting_month = None
    if month_str:
        try:
            reporting_month = datetime.strptime(month_str, '%Y-%m').date()
        except ValueError:
            reporting_month = None
    if not reporting_month and start_date:
        try:
            reporting_month = datetime.strptime(start_date, '%Y-%m-%d').date().replace(day=1)
        except ValueError:
            reporting_month = None
    if not reporting_month:
        reporting_month = timezone.now().date().replace(day=1)

    node_ctx = _build_node_dashboard_context(selected_node=selected_node, reporting_month=reporting_month)
    node_capacity_records = node_ctx['node_capacity_records']

    user = request.user
    full_name = f"{user.first_name} {user.last_name}".strip()
    if not full_name:
        username = user.username
        if '.' in username:
            parts = username.split('.')
            full_name = " ".join([p.capitalize() for p in parts])
        else:
            full_name = username.capitalize()

    reporting_period_str = f"{start_date} to {end_date}" if (start_date and end_date) else reporting_month.strftime('%B %Y')
    node_scope_display = selected_node if selected_node else "All Nodes"

    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Infra Storage Capacity"

        font_title = Font(name='Segoe UI', size=14, bold=True, color='002569')
        font_header = Font(name='Segoe UI', size=11, bold=True, color='FFFFFF')
        font_body = Font(name='Segoe UI', size=10)
        font_kpi_label = Font(name='Segoe UI', size=9, bold=True, color='64748B')
        font_kpi_val = Font(name='Segoe UI', size=12, bold=True, color='002569')

        fill_header = PatternFill(start_color='002569', end_color='002569', fill_type='solid')
        fill_even = PatternFill(start_color='F4F7FC', end_color='F4F7FC', fill_type='solid')
        fill_kpi = PatternFill(start_color='F8FAFC', end_color='F8FAFC', fill_type='solid')

        align_center = Alignment(horizontal='center', vertical='center')
        align_left = Alignment(horizontal='left', vertical='center')
        align_right = Alignment(horizontal='right', vertical='center')

        border_thin = Border(
            left=Side(style='thin', color='D1D7E0'),
            right=Side(style='thin', color='D1D7E0'),
            top=Side(style='thin', color='D1D7E0'),
            bottom=Side(style='thin', color='D1D7E0')
        )

        # Title Block
        ws.merge_cells('A1:J1')
        ws['A1'] = f"Infrastructure Storage Capacity Tracking Report — {node_scope_display} ({reporting_period_str})"
        ws['A1'].font = font_title
        ws['A1'].alignment = align_left
        ws.row_dimensions[1].height = 30

        # KPI Summary Cards Block
        ws.merge_cells('A3:B3')
        ws['A3'] = "TOTAL PROVISIONED STORAGE"
        ws['A3'].font = font_kpi_label
        ws['A3'].alignment = align_center

        ws.merge_cells('A4:B4')
        ws['A4'] = f"{node_ctx['kpi_total_storage_gb']} GB"
        ws['A4'].font = font_kpi_val
        ws['A4'].alignment = align_center

        ws.merge_cells('C3:D3')
        ws['C3'] = "USED STORAGE"
        ws['C3'].font = font_kpi_label
        ws['C3'].alignment = align_center

        ws.merge_cells('C4:D4')
        ws['C4'] = f"{node_ctx['kpi_used_storage_gb']} GB ({node_ctx['kpi_storage_used_pct']}%)"
        ws['C4'].font = font_kpi_val
        ws['C4'].alignment = align_center

        ws.merge_cells('E3:F3')
        ws['E3'] = "FREE HEADROOM"
        ws['E3'].font = font_kpi_label
        ws['E3'].alignment = align_center

        ws.merge_cells('E4:F4')
        ws['E4'] = f"{node_ctx['kpi_free_storage_gb']} GB"
        ws['E4'].font = font_kpi_val
        ws['E4'].alignment = align_center

        ws.merge_cells('G3:H3')
        ws['G3'] = "MONITORED STORAGE POOLS"
        ws['G3'].font = font_kpi_label
        ws['G3'].alignment = align_center

        ws.merge_cells('G4:H4')
        ws['G4'] = f"{len(node_capacity_records)} Storage Tiers"
        ws['G4'].font = font_kpi_val
        ws['G4'].alignment = align_center

        for r_k in (3, 4):
            for col_k in range(1, 9):
                c_k = ws.cell(row=r_k, column=col_k)
                c_k.fill = fill_kpi
                c_k.border = border_thin

        ws.append([]) # Row 5 empty

        # Headers
        headers = [
            "Timestamp", "Cluster / Node", "Host / Workload", "Storage Tier",
            "Capacity (GB)", "Used (GB)", "Free (GB)", "Utilisation (%)", "24h Delta (GB)", "24h Delta (%)", "Operational Runway"
        ]
        ws.append(headers)
        row_num = 6
        ws.row_dimensions[row_num].height = 25

        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=row_num, column=col_num)
            cell.font = font_header
            cell.fill = fill_header
            cell.alignment = align_center
            cell.border = border_thin

        row_num = 7
        for cap in node_capacity_records:
            cap_ts = ""
            if cap.get('updated_at') and hasattr(cap['updated_at'], 'strftime'):
                cap_ts = cap['updated_at'].strftime('%d %b %Y %H:%M')
            elif cap.get('date') and hasattr(cap['date'], 'strftime'):
                cap_ts = cap['date'].strftime('%d %b %Y')
            elif hasattr(cap.get('month'), 'strftime'):
                cap_ts = cap['month'].strftime('%d %b %Y')
            else:
                cap_ts = str(cap.get('date') or cap.get('month') or "")

            delta_gb_val = f"+{cap['delta_24h_gb']} GB" if (cap.get('delta_24h_gb') is not None and cap['delta_24h_gb'] > 0) else (f"{cap['delta_24h_gb']} GB" if cap.get('delta_24h_gb') is not None else "—")
            delta_pct_val = f"+{cap['delta_24h_percent']}%" if (cap.get('delta_24h_percent') is not None and cap['delta_24h_percent'] > 0) else (f"{cap['delta_24h_percent']}%" if cap.get('delta_24h_percent') is not None else "—")

            row_data = [
                cap_ts,
                cap['node_name'],
                cap.get('hosted_systems', ''),
                cap['storage_tier'],
                float(cap['capacity_gb']),
                float(cap['used_gb']),
                float(cap['free_gb']),
                f"{cap['used_percent']}%",
                delta_gb_val,
                delta_pct_val,
                cap.get('runway_text', 'Stable'),
            ]
            ws.append(row_data)
            ws.row_dimensions[row_num].height = 20

            for col_num in range(1, len(headers) + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = font_body
                cell.border = border_thin
                if row_num % 2 == 0:
                    cell.fill = fill_even
                if col_num in [1, 2, 3, 4]:
                    cell.alignment = align_left
                elif col_num in [5, 6, 7]:
                    cell.alignment = align_right
                else:
                    cell.alignment = align_center
            row_num += 1

        # Metadata footer
        ws.append([])
        row_num += 1
        ws.cell(row=row_num, column=1, value=f"Extracted by {full_name} on {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')} EAT").font = Font(name='Segoe UI', size=9, italic=True)

        import io
        for col_idx, col in enumerate(ws.columns, 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for cell in col:
                if cell.row in (1, 3, 4) or cell.row > row_num:
                    continue
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter].width = max(max_len + 3, 13)

        clean_scope = node_scope_display.replace(' ', '_')
        filename = f"Infra_Storage_Capacity_Tracking_Report_{clean_scope}_{timezone.now().strftime('%Y%m%d_%H%M')}.xlsx"
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()
        response = HttpResponse(xlsx_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Content-Length'] = str(len(xlsx_bytes))
        return response

    except Exception:
        import csv
        response = HttpResponse(content_type='text/csv')
        clean_scope = node_scope_display.replace(' ', '_')
        filename = f"Infra_Storage_Capacity_Tracking_Report_{clean_scope}_{timezone.now().strftime('%Y%m%d_%H%M')}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)
        writer.writerow([f"Infrastructure Storage Capacity Tracking Report - {node_scope_display} ({reporting_period_str})"])
        writer.writerow([])
        writer.writerow([
            "Timestamp", "Cluster / Node", "Host / Workload", "Storage Tier",
            "Capacity (GB)", "Used (GB)", "Free (GB)", "Utilisation (%)", "24h Delta (GB)", "24h Delta (%)", "Operational Runway"
        ])
        for cap in node_capacity_records:
            writer.writerow([
                str(cap.get('date') or cap.get('month') or ''),
                cap['node_name'],
                cap.get('hosted_systems', ''),
                cap['storage_tier'],
                cap['capacity_gb'],
                cap['used_gb'],
                cap['free_gb'],
                f"{cap['used_percent']}%",
                cap.get('delta_24h_gb', ''),
                cap.get('delta_24h_percent', ''),
                cap.get('runway_text', 'Stable'),
            ])
        writer.writerow([])
        writer.writerow([f"Extracted by {full_name} on {timezone.now().strftime('%d/%m/%Y')}"])
        return response


@login_required
def capacity_create(request):
    if not (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.add_databasecapacity')
        or request.user.has_perm('api.add_infrastructurecapacity')
    ):
        messages.error(request, 'You do not have permission to create capacity planning records.')
        return redirect('capacity_list')

    if request.method == 'POST':
        form = CapacityPlanningForm(request.POST)
        if form.is_valid():
            capacity = form.save(commit=False)
            # Check if a record already exists for the same database and month
            existing_record = CapacityPlanning.objects.filter(
                database=capacity.database,
                month__year=capacity.month.year,
                month__month=capacity.month.month
            ).first()
            target_record = None
            action_type = 'Created'
            if existing_record:
                # Update existing record
                existing_record.database_size_gb = capacity.database_size_gb
                existing_record.available_capacity_gb = capacity.available_capacity_gb
                existing_record.disk_used_percent = capacity.disk_used_percent
                existing_record.tablespace_used_percent = capacity.tablespace_used_percent
                existing_record.largest_table = capacity.largest_table
                existing_record.growth_gb = capacity.growth_gb
                existing_record.created_by = request.user
                existing_record.save()
                target_record = existing_record
                action_type = 'Updated'
                messages.success(request, f"Updated existing capacity planning record for {capacity.database} in {capacity.month.strftime('%B %Y')}.")
            else:
                capacity.created_by = request.user
                capacity.save()
                target_record = capacity
                action_type = 'Created'
                messages.success(request, 'Capacity planning record created successfully.')

            comment = form.cleaned_data.get('change_comment', '').strip()
            CapacityChangeLog.objects.create(
                capacity=target_record,
                changed_by=request.user,
                action=action_type,
                comment=comment or f"{action_type} capacity record for {target_record.database} ({target_record.month.strftime('%b %Y')})"
            )
            return redirect('capacity_list')
    else:
        form = CapacityPlanningForm()
    return render(request, 'capacity/form.html', {'form': form, 'title': 'Create Capacity Planning Record'})

@login_required
def capacity_edit(request, pk):
    capacity = get_object_or_404(CapacityPlanning, pk=pk)
    
    can_edit_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        request.user.has_perm('api.change_databasecapacity') or
        request.user.has_perm('api.change_infrastructurecapacity')
    )
    is_creator_within_time = (capacity.created_by == request.user) and ((timezone.now() - capacity.created_at).total_seconds() < 300)
    
    if not (can_edit_always or is_creator_within_time):
        messages.error(request, 'You can only edit your own records within 5 minutes of creation.')
        return redirect('capacity_list')
    
    if request.method == 'POST':
        form = CapacityPlanningForm(request.POST, instance=capacity)
        if form.is_valid():
            cap = form.save()
            comment = form.cleaned_data.get('change_comment', '').strip()
            CapacityChangeLog.objects.create(
                capacity=cap,
                changed_by=request.user,
                action='Updated',
                comment=comment or f"Updated capacity figures for {cap.database} ({cap.month.strftime('%b %Y')})"
            )
            messages.success(request, 'Capacity planning record updated successfully.')
            return redirect('capacity_list')
    else:
        form = CapacityPlanningForm(instance=capacity)
    
    change_logs = capacity.change_logs.all().select_related('changed_by')

    return render(request, 'capacity/form.html', {
        'form': form, 
        'title': 'Edit Capacity Planning Record',
        'can_edit': True,
        'capacity': capacity,
        'change_logs': change_logs
    })

# --- DELETE VIEWS ---

@login_required
def incident_delete(request, pk):
    if request.method != 'POST':
        return redirect('incident_list')
    obj = get_object_or_404(IncidentRegister, pk=pk)

    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db = is_admin_or_super or request.user.has_perm('api.view_databaseincident')
    can_view_infra = is_admin_or_super or request.user.has_perm('api.view_infrastructureincident')
    if (obj.category == 'Database' and not can_view_db) or (obj.category == 'Infrastructure' and not can_view_infra):
        messages.error(request, 'You do not have permission to delete this incident.')
        return redirect(request.META.get('HTTP_REFERER', 'incident_list'))
    
    can_delete_always = (
        request.user.is_admin or 
        request.user.is_superuser or 
        request.user.is_staff or 
        (obj.category == 'Database' and request.user.has_perm('api.delete_databaseincident')) or
        (obj.category == 'Infrastructure' and request.user.has_perm('api.delete_infrastructureincident'))
    )
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'incident_list'))
            
    obj.delete()
    messages.success(request, 'Incident record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'incident_list'))

@login_required
def replication_delete(request, pk):
    if request.method != 'POST':
        return redirect('replication_list')
    obj = get_object_or_404(ReplicationMonitor, pk=pk)
    
    can_delete_always = request.user.is_admin
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'replication_list'))
            
    obj.delete()
    messages.success(request, 'Replication record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'replication_list'))

@login_required
def backup_delete(request, pk):
    if request.method != 'POST':
        return redirect('backup_list')
    obj = get_object_or_404(BackupRecovery, pk=pk)
    
    can_delete_always = request.user.is_admin
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'backup_list'))
            
    obj.delete()
    messages.success(request, 'Backup record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'backup_list'))

@login_required
def server_health_delete(request, pk):
    if request.method != 'POST':
        return redirect('server_health_list')
    obj = get_object_or_404(ServerHealth, pk=pk)
    
    if obj.entered_by == 'Script' and not request.user.is_admin:
        messages.error(request, 'Server health records generated by automated scripts cannot be deleted.')
        return redirect(request.META.get('HTTP_REFERER', 'server_health_list'))
        
    can_delete_always = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.delete_databaseserverhealth')
        or request.user.has_perm('api.delete_infrastructureserverhealth')
    )
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'server_health_list'))
            
    obj.delete()
    messages.success(request, 'Server health record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'server_health_list'))

@login_required
def maintenance_delete(request, pk):
    if request.method != 'POST':
        return redirect('maintenance_list')
    obj = get_object_or_404(MaintenanceRegister, pk=pk)

    is_admin_or_super = request.user.is_admin or request.user.is_superuser
    can_view_db = is_admin_or_super or request.user.has_perm('api.view_databasemaintenance')
    can_view_infra = is_admin_or_super or request.user.has_perm('api.view_infrastructuremaintenance')
    if (obj.category == 'Database' and not can_view_db) or (obj.category == 'Infrastructure' and not can_view_infra):
        messages.error(request, 'You do not have permission to delete this maintenance record.')
        return redirect(request.META.get('HTTP_REFERER', 'maintenance_list'))
    
    can_delete_always = (
        request.user.is_admin
        or request.user.is_superuser
        or (obj.category == 'Database' and request.user.has_perm('api.delete_databasemaintenance'))
        or (obj.category == 'Infrastructure' and request.user.has_perm('api.delete_infrastructuremaintenance'))
    )
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'maintenance_list'))
            
    obj.delete()
    messages.success(request, 'Maintenance record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'maintenance_list'))

@login_required
def capacity_delete(request, pk):
    if request.method != 'POST':
        return redirect('capacity_list')
    obj = get_object_or_404(CapacityPlanning, pk=pk)
    
    can_delete_always = (
        request.user.is_admin
        or request.user.is_superuser
        or request.user.has_perm('api.delete_databasecapacity')
        or request.user.has_perm('api.delete_infrastructurecapacity')
    )
    is_creator_within_time = (obj.created_by == request.user) and ((timezone.now() - obj.created_at).total_seconds() < 300)
    
    if not (can_delete_always or is_creator_within_time):
        messages.error(request, 'You can only delete your own records within 5 minutes of creation.')
        return redirect(request.META.get('HTTP_REFERER', 'capacity_list'))
            
    obj.delete()
    messages.success(request, 'Capacity planning record deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'capacity_list'))


@csrf_exempt
@require_POST
def replication_ingest(request):
    api_key = request.headers.get('X-API-KEY')
    expected_key = os.environ.get('REPLICATION_API_KEY', 'uptimetracker_api_9f2c1d8e45x9')
    
    if api_key != expected_key:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
        
    try:
        data = json.loads(request.body)
        
        raw_lag = data.get('seconds_behind')
        if raw_lag in (None, '', 'NULL'):
            seconds_behind = None
        else:
            try:
                seconds_behind = int(raw_lag)
            except (ValueError, TypeError):
                seconds_behind = None

        io_thread = data.get('io_thread', 'No')
        sql_thread = data.get('sql_thread', 'No')
        binlog_stalled = bool(data.get('binlog_stalled', False))
        last_error = data.get('last_error', '') or ''

        # Determine severity based on threads, NULL lag, binlog stall, and delay
        severity = 'Low'
        if io_thread != 'Yes' or sql_thread != 'Yes' or seconds_behind is None or binlog_stalled:
            severity = 'Critical'
        elif seconds_behind > 300:
            severity = 'High'
        elif seconds_behind > 60:
            severity = 'Medium'
            
        replication = ReplicationMonitor.objects.create(
            date=timezone.now().date(),
            master=data.get('master', 'Unknown'),
            replica=data.get('replica', 'Unknown'),
            io_thread=io_thread,
            sql_thread=sql_thread,
            seconds_behind=seconds_behind,
            last_error=last_error,
            database=data.get('database', 'MySQL'),
            severity=severity
        )
        if severity in ['Critical', 'High']:
            try:
                from api.alerts import dispatch_alert_async
                dispatch_alert_async(
                    title=f"Replication Alert: {data.get('database', 'MySQL')}",
                    details=f"Master: {replication.master} -> Replica: {replication.replica}\nIO: {io_thread} | SQL: {sql_thread} | Lag: {seconds_behind}s\nError: {last_error or 'Threads stopped'}",
                    severity=severity,
                    target=f"{data.get('database', 'MySQL')} ({replication.replica})",
                    action_url=f"/?database_select={data.get('database', 'MySQL')}",
                    dedup_key=f"replication:{data.get('database', 'MySQL')}:{replication.replica}"
                )
            except Exception:
                pass

        return JsonResponse({'status': 'success', 'id': replication.id})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)

@csrf_exempt
@require_POST
def backup_ingest(request):
    api_key = request.headers.get('X-API-KEY')
    expected_key = os.environ.get('REPLICATION_API_KEY', 'uptimetracker_api_9f2c1d8e45x9')  # We can reuse the same API key
    
    if api_key != expected_key:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
        
    try:
        data = json.loads(request.body)
        
        start_str = data.get('start')
        start_dt = datetime.fromisoformat(start_str.replace('Z', '+00:00')) if start_str else datetime.now()
        
        # De-duplication check: avoid double registering the same backup
        exists = BackupRecovery.objects.filter(
            database=data.get('database', 'MySQL'),
            database_instance=data.get('database_instance', 'Unknown'),
            backup_type=data.get('backup_type', 'Incremental'),
            start=start_dt
        ).exists()
        
        if exists:
            return JsonResponse({'status': 'ignored', 'message': 'Backup already registered'}, status=200)
            
        backup_used = data.get('backup_used', 'N/A')
        location = data.get('location', 'Unknown')
        compression = data.get('compression', True)
        b_type = data.get('backup_type', 'Incremental')
        db_type = data.get('database', 'MySQL')
        db_inst = data.get('database_instance', 'Unknown')
        
        # Guard against log checkpoint strings mistakenly sent as file references
        if any(k in str(backup_used).lower() for k in ['binlog', 'checkpoint', 'nfs']) or backup_used in ('Unknown', 'N/A', ''):
            if db_type == 'MySQL' or 'nickle' in str(db_inst).lower():
                inst_name = 'nickledbnew' if db_inst == 'Unknown' else db_inst
                backup_used = f"{inst_name}_{start_dt.strftime('%Y-%m-%d_%H-%M-%S')}_{b_type.lower()}.tar.gz"
                location = backup_used
                compression = True

        backup = BackupRecovery.objects.create(
            date=start_dt.date(),
            record_type='Backup',
            database=db_type,
            database_instance=db_inst,
            backup_type=b_type,
            backup_used=backup_used,
            start=start_dt,
            end=data.get('end'),
            duration_mins=data.get('duration_mins', 0),
            outcome=data.get('outcome', 'Failed'),
            failure_reason=data.get('failure_reason', ''),
            location=location,
            verified=data.get('verified', False),
            compression=compression,
        )
        if backup.outcome == 'Failed':
            from api.alerts import dispatch_alert_async
            reason_txt = (backup.failure_reason or 'Backup reported Failed without an error message.').strip()
            dispatch_alert_async(
                title=f"Backup Failed: {db_type} ({db_inst})",
                details=(
                    f"Backup Type: {b_type}\n"
                    f"Reference: {backup_used}\n"
                    f"Duration: {backup.duration_mins} min\n"
                    f"Error: {reason_txt}"
                ),
                severity="Critical",
                target=f"{db_type} / {db_inst}",
                action_url="/backups/",
                dedup_key=f"backup_failed:{db_type}:{db_inst}:{b_type}".lower(),
            )
        return JsonResponse({'status': 'success', 'id': backup.id})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)

@csrf_exempt
@require_POST
def server_health_ingest(request):
    api_key = request.headers.get('X-API-KEY')
    expected_key = os.environ.get('REPLICATION_API_KEY', 'uptimetracker_api_9f2c1d8e45x9')
    
    if api_key != expected_key:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
        
    try:
        data = json.loads(request.body)
        
        cpu = min(100.0, max(0.0, float(data.get('cpu_percent', 0))))
        memory = float(data.get('memory_percent', 0))
        d1_pct = float(data.get('disk_1_percent', 0))
        d2_pct = float(data.get('disk_2_percent', 0))
        d3_pct = float(data.get('disk_3_percent', 0))
        disk = max(float(data.get('disk_percent', 0)), d1_pct, d2_pct, d3_pct)
        uptime_pct = float(data.get('uptime_percent', 100.0))
        
        max_connections = int(data.get('max_connections', 0))
        connections = int(data.get('connections', 0))
        conn_util_pct = round((connections / max_connections * 100.0), 2) if max_connections > 0 else 0.0
        blocked_queries = int(data.get('blocked_queries', 0))
        long_running_queries = int(data.get('long_running_queries', 0))
        cache_hit_percent = round(min(100.0, max(0.0, float(data.get('cache_hit_percent', 100.0)))), 2)
        aborted_connections = int(data.get('aborted_connections', 0))

        active_threads_val = int(data.get('threads', 0))
        status = 'Healthy'
        if (
            cpu > 90 or memory > 90 or disk > 90 or uptime_pct < 99.0 or conn_util_pct >= 90.0
            or blocked_queries >= 5 or long_running_queries >= 5
        ):
            status = 'Critical'
        elif (
            cpu > 75 or memory > 80 or disk > 80 or uptime_pct < 99.9 or conn_util_pct >= 70.0
            or blocked_queries >= 2 or long_running_queries >= 3
        ):
            status = 'Warning'
            
        # Check for optional custom date override (for backfilling)
        date_str = data.get('date')
        if date_str:
            health_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        else:
            health_date = datetime.now().date()

        node_name = data.get('node_name', '')
        server_name = data.get('server', 'Unknown')
        db_name = data.get('database', 'MySQL')
        if not node_name:
            if db_name == 'Oracle' or any(k in server_name.lower() for k in ['olkvm', 'kvm', 'nmsinfra', 'nmsebs']):
                node_name = 'OLKVM'
            else:
                node_name = 'Proxmox'

        source = data.get('entered_by') or ('Prometheus' if 'disk_1_type' in data else 'Script')

        if server_name.startswith('infra'):
            server_name = 'nms' + server_name
        elif server_name.startswith('ebs'):
            server_name = 'nms' + server_name

        raw_hosted = data.get('hosted_systems', '')
        import re
        clean_hosted = re.sub(r'\s*-\s*\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}', '', raw_hosted)
        clean_hosted = re.sub(r'\s*\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', '', clean_hosted)
        clean_hosted = clean_hosted.replace('Oracle DB (infra)', 'Oracle DB (nmsinfra)').replace('Oracle EBS App (ebs)', 'Oracle EBS App (nmsebs)')
        if 'infra' in clean_hosted and 'nmsinfra' not in clean_hosted:
            clean_hosted = clean_hosted.replace('infra', 'nmsinfra')
        if 'ebs' in clean_hosted and 'nmsebs' not in clean_hosted:
            clean_hosted = clean_hosted.replace('ebs', 'nmsebs')
        clean_hosted = re.sub(r'\(\s*\)', '', clean_hosted).strip(' -()')

        # Find existing entry for this server/node/date combination
        health = ServerHealth.objects.filter(
            date=health_date,
            server=server_name,
            database=db_name
        ).first()

        fields_map = {
            'node_name': node_name,
            'hosted_systems': clean_hosted,
            'entered_by': source,
            'uptime_percent': uptime_pct,
            'uptime_days': float(data.get('uptime_days', 0)),
            'logical_cpus': int(data.get('logical_cpus', data.get('threads', 0))),
            'cpu_percent': cpu,
            'memory_percent': memory,
            'memory_total_gb': float(data.get('memory_total_gb', 0)),
            'memory_used_gb': float(data.get('memory_used_gb', 0)),
            'disk_percent': disk,
            'storage_growth_gb': float(data.get('storage_growth_gb', 0)),
            'storage_growth_pct': float(data.get('storage_growth_pct', 0)),
            'disk_1_type': data.get('disk_1_type', 'Disk 1 (SSD / OS)'),
            'disk_1_size_gb': float(data.get('disk_1_size_gb', 0)),
            'disk_1_used_gb': float(data.get('disk_1_used_gb', 0)),
            'disk_1_percent': d1_pct if d1_pct > 0 else disk,
            'disk_2_type': data.get('disk_2_type', 'Disk 2 (SAS / Data)'),
            'disk_2_size_gb': float(data.get('disk_2_size_gb', 0)),
            'disk_2_used_gb': float(data.get('disk_2_used_gb', 0)),
            'disk_2_percent': d2_pct,
            'disk_3_type': data.get('disk_3_type', 'Disk 3 (SAN / Backup)'),
            'disk_3_size_gb': float(data.get('disk_3_size_gb', 0)),
            'disk_3_used_gb': float(data.get('disk_3_used_gb', 0)),
            'disk_3_percent': d3_pct,
            'tablespace_percent': float(data.get('tablespace_percent', disk)),
            'connections': connections,
            'max_connections': max_connections,
            'slow_queries': int(data.get('slow_queries', 0)),
            'threads': int(data.get('threads', 0)),
            'blocked_queries': blocked_queries,
            'long_running_queries': long_running_queries,
            'cache_hit_percent': cache_hit_percent,
            'aborted_connections': aborted_connections,
            'status': status,
        }

        _optional_cols = {'max_connections', 'blocked_queries', 'long_running_queries', 'cache_hit_percent', 'aborted_connections'}
        try:
            if health:
                for k, v in fields_map.items():
                    setattr(health, k, v)
                health.save()
            else:
                health = ServerHealth.objects.create(
                    date=health_date,
                    server=server_name,
                    database=db_name,
                    **fields_map
                )
        except Exception:
            fields_map_fallback = {k: v for k, v in fields_map.items() if k not in _optional_cols}
            if health:
                for k, v in fields_map_fallback.items():
                    setattr(health, k, v)
                health.save()
            else:
                health = ServerHealth.objects.create(
                    date=health_date,
                    server=server_name,
                    database=db_name,
                    **fields_map_fallback
                )

        # Consolidated DB Engine Health & Contention Alerting (cross-worker shared cooldown in api.alerts)
        if not server_name.lower().startswith('ccis-vm'):
            alert_lines = []
            alert_sev = None

            def _escalate(sev):
                nonlocal alert_sev
                if sev == "Critical" or alert_sev is None:
                    alert_sev = sev

            if conn_util_pct >= 70.0 and max_connections > 0:
                thresh_70 = int(round(max_connections * 0.70))
                alert_lines.append(f"Connection Pool Saturation: {connections} / {max_connections} ({conn_util_pct}%, 70% threshold ~{thresh_70})")
                _escalate("Critical" if conn_util_pct >= 90.0 else "High")
            if blocked_queries >= 5:
                alert_lines.append(f"Blocked / Lock-Waiting Sessions: {blocked_queries}")
                _escalate("Critical")
            if long_running_queries >= 10:
                alert_lines.append(f"Active Long-Running Queries (>10s): {long_running_queries}")
                _escalate("Critical")

            if alert_lines and alert_sev:
                try:
                    from api.alerts import dispatch_alert_async
                    if conn_util_pct >= 70.0 and len(alert_lines) == 1:
                        alert_title = f"{db_name} Connection Pool Saturation: {server_name}"
                    else:
                        alert_title = f"{db_name} Engine Alert ({len(alert_lines)} issue{'s' if len(alert_lines) > 1 else ''}): {server_name}"
                    dispatch_alert_async(
                        title=alert_title,
                        details=(
                            f"Host / Server: {server_name}\n"
                            f"Database Engine: {db_name}\n"
                            + "\n".join(alert_lines)
                            + f"\nRunning Threads: {fields_map['threads']} | Slow Queries/Deadlocks (d): {fields_map['slow_queries']} | Aborted/Rollbacks (d): {aborted_connections}\n\n"
                            f"Recommended DBA Action: Inspect active sessions, lock chains, and connection pooling on {server_name}."
                        ),
                        severity=alert_sev,
                        target=f"{db_name} ({server_name})",
                        action_url=f"/?database_select={db_name}",
                        dedup_key=f"dbhealth:{db_name}:{server_name}",
                    )
                except Exception:
                    pass

        # Enforce 6-month (180-day) retention policy for ingested telemetry (throttled once per day per server)
        if max_connections > 0 or 'connections' in data:
            now_prune = datetime.now()
            last_prune = _LAST_CONN_PRUNE.get(server_name)
            if not last_prune or (now_prune - last_prune).total_seconds() >= 86400:
                _LAST_CONN_PRUNE[server_name] = now_prune
                cutoff_date = health_date - timedelta(days=180)
                try:
                    ServerHealth.objects.filter(
                        server=server_name,
                        database=db_name,
                        date__lt=cutoff_date,
                    ).delete()
                except Exception:
                    pass

        return JsonResponse({'status': 'success', 'id': health.id, 'node_name': health.node_name})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)
 
@csrf_exempt
@require_POST
def capacity_ingest(request):
    api_key = request.headers.get('X-API-KEY')
    expected_key = os.environ.get('REPLICATION_API_KEY', 'uptimetracker_api_9f2c1d8e45x9')
    
    if api_key != expected_key:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
        
    try:
        data = json.loads(request.body)
        
        database_instance = data.get('database', 'MySQL')
        incoming_size = Decimal(str(data.get('database_size_gb', 0)))
        avail_gb = Decimal(str(data.get('available_capacity_gb', 0)))
        ts_pct = Decimal(str(data.get('tablespace_percent', 0)))
        if database_instance == 'Oracle' and incoming_size > avail_gb and avail_gb > 0 and ts_pct > 0:
            if abs(float((incoming_size - avail_gb) / incoming_size * 100) - float(ts_pct)) < 1.0:
                incoming_size = round(incoming_size - avail_gb, 2)
        
        # Get client IP address for debugging
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        client_ip = x_forwarded_for.split(',')[0] if x_forwarded_for else request.META.get('REMOTE_ADDR')
        print(f"[DEBUG CAPACITY] Received payload from IP {client_ip} for DB '{database_instance}': size_gb={incoming_size}, largest_table='{data.get('largest_table')}'")
        
        # Check if custom month is provided in payload (e.g. "2026-07")
        month_str = data.get('month')
        if month_str:
            try:
                if len(month_str) == 7:
                    first_day_of_month = datetime.strptime(month_str, "%Y-%m").date()
                else:
                    first_day_of_month = datetime.strptime(month_str[:10], "%Y-%m-%d").date().replace(day=1)
            except ValueError:
                first_day_of_month = datetime.now().date().replace(day=1)
        else:
            first_day_of_month = datetime.now().date().replace(day=1)
        
        # Calculate growth by comparing with the size from the most recent PREVIOUS month
        most_recent = CapacityPlanning.objects.filter(
            database=database_instance,
            month__lt=first_day_of_month
        ).order_by('-month').first()
        
        growth = Decimal('0.00')
        if most_recent:
            growth = incoming_size - most_recent.database_size_gb
            
        # Find the existing entry for this database/month combination
        capacity = CapacityPlanning.objects.filter(
            month=first_day_of_month,
            database=database_instance
        ).first()
        
        if capacity:
            capacity.database_size_gb = incoming_size
            capacity.disk_used_percent = Decimal(str(data.get('disk_percent', 0)))
            capacity.tablespace_used_percent = Decimal(str(data.get('tablespace_percent', 0)))
            capacity.available_capacity_gb = Decimal(str(data.get('available_capacity_gb', 0)))
            capacity.largest_table = data.get('largest_table', 'Unknown')
            capacity.growth_gb = growth
            capacity.save()
        else:
            capacity = CapacityPlanning.objects.create(
                month=first_day_of_month,
                database=database_instance,
                database_size_gb=incoming_size,
                disk_used_percent=Decimal(str(data.get('disk_percent', 0))),
                tablespace_used_percent=Decimal(str(data.get('tablespace_percent', 0))),
                available_capacity_gb=Decimal(str(data.get('available_capacity_gb', 0))),
                largest_table=data.get('largest_table', 'Unknown'),
                growth_gb=growth
            )
        return JsonResponse({'status': 'success', 'id': capacity.id})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@require_POST
def incident_ingest(request):
    api_key = request.headers.get('X-API-KEY')
    expected_key = os.environ.get('REPLICATION_API_KEY', 'uptimetracker_api_9f2c1d8e45x9')
    
    if api_key != expected_key:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
        
    try:
        data = json.loads(request.body)
        
        category = data.get('category', 'Database')
        node_name = data.get('node_name', '')
        raw_db = data.get('database', '')
        
        if str(category).lower() == 'infrastructure' or raw_db.strip().lower() in ['infrastructure', 'node', 'infra', 'olkvm', 'proxmox'] or node_name:
            category = 'Infrastructure'
            db_type = 'Infrastructure'
            raw_node = node_name or data.get('server') or data.get('node') or ''
            raw_sys = data.get('system') or ''
            if any(k in raw_node.lower() for k in ['infra', 'ebs', 'olkvm']) or any(k in raw_sys.lower() for k in ['infra', 'ebs', 'olkvm']):
                node_name = 'OLKVM'
                system = 'OLKVM Host Node (Oracle DB & EBS)'
            else:
                node_name = raw_node or 'Infrastructure Node'
                system = raw_sys or node_name or 'Host Node'
        elif raw_db.strip().lower() in ['mkinsight', 'pentana', 'mssql', 'ms sql', 'ms sql server']:
            category = 'Database'
            db_type = 'MS SQL Server'
            system = data.get('system') or 'MKInsight (Pentana)'
        elif raw_db.strip().lower() in ['postgresql', 'postgres', 'ccis', 'odkx', 'odk-x', 'ccisprod', 'ccisprod_db']:
            category = 'Database'
            db_type = 'PostgreSQL'
            system = data.get('system') or 'CCIS (ODK-X)'
        else:
            category = 'Database'
            db_type = raw_db or 'MySQL'
            system = data.get('system', f"{db_type} Instance")
        
        start_str = data.get('start')
        end_str = data.get('end')
        
        if not start_str or not end_str:
            return JsonResponse({'error': 'start and end timestamps are required'}, status=400)
            
        def parse_dt(dt_str):
            try:
                dt_str_clean = dt_str.replace(' ', 'T')
                if dt_str_clean.endswith('Z'):
                    dt_str_clean = dt_str_clean[:-1] + '+00:00'
                if '.' in dt_str_clean:
                    parts = dt_str_clean.split('.')
                    time_part = parts[0]
                    tz_part = ''
                    second_part = parts[1]
                    for suffix in ['+', '-']:
                        if suffix in second_part:
                            tz_part = suffix + second_part.split(suffix, 1)[1]
                            break
                    dt_str_clean = time_part + tz_part
                
                return datetime.fromisoformat(dt_str_clean)
            except Exception as e:
                raise ValueError(f"Invalid timestamp format '{dt_str}': {e}")
                
        start_dt = parse_dt(start_str)
        end_dt = parse_dt(end_str)
        
        if category == 'Infrastructure':
            # Infrastructure host nodes operate 24/7 (24 hours/day, 7 days/week)
            duration_hrs = round(max(0.0, (end_dt - start_dt).total_seconds()) / 3600.0, 2)
        else:
            duration_hrs = calculate_operational_downtime(start_dt, end_dt, db_type)
        
        # De-duplication check: avoid double registering the same outage in staging or active register
        if category == 'Infrastructure':
            window_start = start_dt - timedelta(minutes=15)
            window_end = start_dt + timedelta(minutes=15)
            target_nodes = ['OLKVM', 'nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug'] if node_name == 'OLKVM' else [node_name]
            if IncidentStaging.objects.filter(category='Infrastructure', node_name__in=target_nodes, start__range=(window_start, window_end)).exists():
                return JsonResponse({'status': 'ignored', 'message': f'Outage already staged for node {node_name}'}, status=200)
            if IncidentRegister.objects.filter(category='Infrastructure', node_name__in=target_nodes, start__range=(window_start, window_end)).exists():
                return JsonResponse({'status': 'ignored', 'message': f'Outage already registered as an active incident for node {node_name}'}, status=200)
        else:
            if IncidentStaging.objects.filter(database=db_type, start=start_dt).exists():
                return JsonResponse({'status': 'ignored', 'message': 'Outage already staged'}, status=200)
            if IncidentRegister.objects.filter(database=db_type, start=start_dt).exists():
                return JsonResponse({'status': 'ignored', 'message': 'Outage already registered as an active incident'}, status=200)
            
        # Check if this incident occurred within a registered maintenance window
        maint_query = Q(start__lte=start_dt, end__gte=end_dt)
        if category == 'Infrastructure':
            maintenance = MaintenanceRegister.objects.filter(
                maint_query & (
                    Q(database='Infrastructure') |
                    Q(system__icontains=node_name) |
                    Q(system__icontains=system) |
                    Q(activity__icontains=node_name) |
                    Q(system__icontains='OLKVM') |
                    Q(activity__icontains='OLKVM')
                )
            ).first()
        else:
            maintenance = MaintenanceRegister.objects.filter(
                maint_query & Q(database=db_type)
            ).first()
        
        maint_ticket = None
        is_infra = (category == 'Infrastructure' or bool(node_name) or str(raw_db).lower() in ['infrastructure', 'node', 'infra', 'olkvm', 'proxmox'])
        default_rc = (
            'AUTO-LOGGED: Outage detected on infrastructure node. Awaiting SysAdmin review.'
            if is_infra else
            'AUTO-LOGGED: Outage detected. Awaiting DBA review.'
        )
        default_impact = (
            'Awaiting SysAdmin business impact assessment.'
            if is_infra else
            'Awaiting DBA business impact assessment.'
        )
        root_cause = data.get('root_cause', default_rc)
        business_impact = data.get('business_impact', default_impact)
        status = 'Awaiting Review'
        maint_record = None
        processed_at = None
        
        if maintenance:
            maint_ticket = maintenance.change_id
            maint_record = maintenance
            status = 'Promoted to Maintenance'
            processed_at = timezone.now()
            root_cause = f"AUTO-LOGGED: Outage occurred within scheduled Maintenance Window ({maint_ticket})."
        else:
            # Highlight that this graceful restart was unplanned
            root_cause = root_cause.replace(
                "DBA Summary: [MAINTENANCE - CLEAN RESTART]",
                "DBA Summary: [UNPLANNED MAINTENANCE - CLEAN RESTART]\n"
                "WARNING: This graceful restart occurred OUTSIDE of a scheduled maintenance window."
            )

        if is_infra and not maintenance:
            # Infrastructure events outside maintenance windows route to IncidentStaging for SysAdmin review.
            # Events under 15 minutes (< 0.25h) are flagged as potential network intermittence.
            is_intermittent = (duration_hrs < 0.25)
            rc_final = root_cause
            if is_intermittent and not root_cause.startswith("[POTENTIAL NETWORK INTERMITTENCE"):
                rc_final = f"[POTENTIAL NETWORK INTERMITTENCE (< 15m)] {root_cause}"
                if not data.get('business_impact'):
                    business_impact = f"Duration {round(duration_hrs * 60, 1)}m under 15-minute threshold; potential network/scrape intermittence under SysAdmin review."

            staging = IncidentStaging.objects.create(
                category='Infrastructure',
                node_name=node_name or ('OLKVM' if any(k in str(system).lower() for k in ['infra', 'ebs', 'olkvm']) else None),
                database='Infrastructure',
                system=system,
                start=start_dt,
                end=end_dt,
                duration_hrs=duration_hrs,
                root_cause=rc_final,
                status='Awaiting Review',
                incident_record=None,
                maintenance_record=None,
                processed_at=None
            )
            return JsonResponse({
                'status': 'success',
                'id': staging.id,
                'staged': True,
                'intermittence_risk': is_intermittent,
                'maint_linked': False
            })
            
        staging = IncidentStaging.objects.create(
            category=category,
            node_name=node_name,
            database=db_type,
            system=system,
            start=start_dt,
            end=end_dt,
            duration_hrs=duration_hrs,
            root_cause=root_cause,
            status=status,
            maintenance_record=maint_record,
            processed_at=processed_at
        )
        if not maint_record:
            try:
                from api.alerts import dispatch_alert_async
                dispatch_alert_async(
                    title=f"Unplanned Outage: {system or db_type}",
                    details=f"Target: {system or db_type}\nWindow: {start_str} to {end_str}\nDuration: {duration_hrs}h",
                    severity="Critical",
                    target=system or db_type,
                    action_url=f"/?database_select={db_type}" if category == 'Database' else None,
                    dedup_key=f"outage:{category}:{system or db_type}"
                )
            except Exception:
                pass
        
        return JsonResponse({
            'status': 'success',
            'id': staging.id,
            'maint_linked': maint_ticket is not None
        })
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)



# --- TARGET HOURS VIEWS ---

@login_required
def sla_config_list(request):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage SLA Configurations.')
        return redirect('dashboard')
    
    query = request.GET.get('database', '')
    targets = SLAConfig.objects.all().order_by('-month', 'database')
    if query:
        targets = targets.filter(database__icontains=query)
        
    paginator = Paginator(targets, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'sla_config/list.html', {'page_obj': page_obj, 'query': query})

@login_required
def sla_config_create(request):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage SLA Configurations.')
        return redirect('dashboard')
        
    if request.method == 'POST':
        form = SLAConfigForm(request.POST)
        if form.is_valid():
            target = form.save(commit=False)
            target.created_by = request.user
            target.save()
            messages.success(request, 'SLA Configuration created successfully.')
            return redirect('sla_config_list')
    else:
        form = SLAConfigForm()
    return render(request, 'sla_config/form.html', {'form': form, 'title': 'Create SLA Configuration'})

@login_required
def sla_config_edit(request, pk):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage SLA Configurations.')
        return redirect('dashboard')
        
    target = get_object_or_404(SLAConfig, pk=pk)
    if request.method == 'POST':
        form = SLAConfigForm(request.POST, instance=target)
        if form.is_valid():
            form.save()
            messages.success(request, 'SLA Configuration updated successfully.')
            return redirect('sla_config_list')
    else:
        form = SLAConfigForm(instance=target)
    return render(request, 'sla_config/form.html', {'form': form, 'title': 'Edit SLA Configuration', 'target': target})

@login_required
def sla_config_delete(request, pk):
    if request.method != 'POST':
        return redirect('sla_config_list')
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage SLA Configurations.')
        return redirect('dashboard')
        
    target = get_object_or_404(SLAConfig, pk=pk)
    target.delete()
    messages.success(request, 'SLA Configuration deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'sla_config_list'))


# --- UGANDA HOLIDAYS VIEWS ---

@login_required
def holiday_list(request):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage Public Holidays.')
        return redirect('dashboard')
        
    autopopulate_fixed_holidays()
    holidays = UgandaHoliday.objects.all().order_by('-holiday_date')
    paginator = Paginator(holidays, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'holidays/list.html', {'page_obj': page_obj})

@login_required
def holiday_create(request):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage Public Holidays.')
        return redirect('dashboard')
        
    if request.method == 'POST':
        form = UgandaHolidayForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Public Holiday created successfully.')
            return redirect('holiday_list')
    else:
        form = UgandaHolidayForm()
    return render(request, 'holidays/form.html', {'form': form, 'title': 'Create Public Holiday'})

@login_required
def holiday_edit(request, pk):
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage Public Holidays.')
        return redirect('dashboard')
        
    holiday = get_object_or_404(UgandaHoliday, pk=pk)
    if holiday.is_fixed:
        messages.error(request, 'Standard public holidays cannot be edited.')
        return redirect('holiday_list')
        
    if request.method == 'POST':
        form = UgandaHolidayForm(request.POST, instance=holiday)
        if form.is_valid():
            form.save()
            messages.success(request, 'Public Holiday updated successfully.')
            return redirect('holiday_list')
    else:
        form = UgandaHolidayForm(instance=holiday)
    return render(request, 'holidays/form.html', {'form': form, 'title': 'Edit Public Holiday', 'holiday': holiday})

@login_required
def holiday_delete(request, pk):
    if request.method != 'POST':
        return redirect('holiday_list')
    if not request.user.is_admin:
        messages.error(request, 'Only administrators can manage Public Holidays.')
        return redirect('dashboard')
        
    holiday = get_object_or_404(UgandaHoliday, pk=pk)
    if holiday.is_fixed:
        messages.error(request, 'Standard public holidays cannot be deleted.')
        return redirect(request.META.get('HTTP_REFERER', 'holiday_list'))
        
    holiday.delete()
    messages.success(request, 'Public Holiday deleted successfully.')
    return redirect(request.META.get('HTTP_REFERER', 'holiday_list'))


@login_required
def incident_staging_list(request):
    is_sysadmin = is_sysadmin_user(request.user)
    is_elevated = (
        request.user.is_superuser or
        request.user.is_staff or
        getattr(request.user, 'is_admin', False)
    )
    can_view_db_staging = (
        is_elevated or
        request.user.has_perm('api.view_databaseincident') or
        request.user.has_perm('api.view_databasestaging')
    )
    can_view_infra_staging = (
        is_elevated or
        request.user.has_perm('api.view_infrastructureincident') or
        request.user.has_perm('api.view_infrastructurestaging') or
        is_sysadmin
    )
    if not can_view_db_staging and not can_view_infra_staging:
        messages.error(request, 'You do not have permission to view incident staging records.')
        return redirect('dashboard')
        
    current_category = request.GET.get('category', '').strip()
    current_db = request.GET.get('database', '').strip()
    current_node = request.GET.get('node', '').strip()

    if is_sysadmin or (can_view_infra_staging and not can_view_db_staging):
        current_category = 'Infrastructure'
        current_db = ''
    elif can_view_db_staging and not can_view_infra_staging:
        current_category = 'Database'
    
    # Consolidate any legacy VM records into single OLKVM host node records
    if consolidate_olkvm_incidents:
        try:
            consolidate_olkvm_incidents()
        except Exception:
            pass

    # Auto-resolve/sync any staging records that were manually logged or resolved in registers
    awaiting_records = IncidentStaging.objects.filter(status='Awaiting Review')
    if is_sysadmin:
        awaiting_records = awaiting_records.filter(
            Q(category='Infrastructure') | Q(database='Infrastructure') | Q(root_cause__icontains='Prometheus')
        )

    for record in awaiting_records:
        is_infra = (record.category == 'Infrastructure' or record.database == 'Infrastructure')
        if is_infra:
            incident = IncidentRegister.objects.filter(
                Q(category='Infrastructure') | Q(database='Infrastructure'),
                start=record.start
            ).first()
            if incident:
                record.status = 'Promoted to Incident'
                record.incident_record = incident
                record.processed_at = timezone.now()
                record.save()
                continue
                
            maintenance = MaintenanceRegister.objects.filter(
                Q(database='Infrastructure') | Q(system__icontains=record.node_name or record.system),
                start=record.start
            ).first()
            if maintenance:
                record.status = 'Promoted to Maintenance'
                record.maintenance_record = maintenance
                record.processed_at = timezone.now()
                record.save()
                continue
        else:
            incident = IncidentRegister.objects.filter(database=record.database, start=record.start).first()
            if incident:
                record.status = 'Promoted to Incident'
                record.incident_record = incident
                record.processed_at = timezone.now()
                record.save()
                continue
                
            maintenance = MaintenanceRegister.objects.filter(database=record.database, start=record.start).first()
            if maintenance:
                record.status = 'Promoted to Maintenance'
                record.maintenance_record = maintenance
                record.processed_at = timezone.now()
                record.save()
                continue
            
    base_qs = IncidentStaging.objects.filter(status='Awaiting Review')
    if is_sysadmin:
        base_qs = base_qs.filter(
            Q(category='Infrastructure') | Q(database='Infrastructure') | Q(root_cause__icontains='Prometheus')
        )
    total_awaiting_count = base_qs.count()
    db_awaiting_count = 0 if is_sysadmin else base_qs.filter(category='Database').exclude(database='Infrastructure').count()
    infra_awaiting_count = total_awaiting_count if is_sysadmin else base_qs.filter(Q(category='Infrastructure') | Q(database='Infrastructure')).count()

    queryset = base_qs.order_by('-start')
    
    if current_category == 'Database' and not is_sysadmin:
        queryset = queryset.filter(category='Database').exclude(database='Infrastructure')
    elif current_category == 'Infrastructure' or is_sysadmin:
        queryset = queryset.filter(Q(category='Infrastructure') | Q(database='Infrastructure') | Q(root_cause__icontains='Prometheus'))

    if current_db and not is_sysadmin:
        queryset = queryset.filter(database=current_db)
        
    if current_node:
        if current_node.upper() == 'OLKVM' or current_node in ['nmsinfra', 'nmsebs']:
            queryset = queryset.filter(
                Q(node_name__iexact='OLKVM') |
                Q(node_name__in=['nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug']) |
                Q(system__icontains='olkvm') |
                Q(system__icontains='nmsinfra') |
                Q(system__icontains='nmsebs')
            )
        else:
            queryset = queryset.filter(Q(node_name__iexact=current_node) | Q(system__icontains=current_node))
        
    paginator = Paginator(queryset, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Calculate waiting duration for each record in the page
    now = timezone.now()
    for record in page_obj:
        delta = now - record.created_at
        days = delta.days
        hours = delta.seconds // 3600
        minutes = (delta.seconds % 3600) // 60
        
        if days > 0:
            record.waiting_duration = f"{days}d {hours}h"
        elif hours > 0:
            record.waiting_duration = f"{hours}h {minutes}m"
        else:
            record.waiting_duration = f"{minutes}m"
            
    context = {
        'page_obj': page_obj,
        'current_category': current_category,
        'current_db': current_db,
        'current_node': current_node,
        'total_awaiting_count': total_awaiting_count,
        'db_awaiting_count': db_awaiting_count,
        'infra_awaiting_count': infra_awaiting_count,
        'is_sysadmin': is_sysadmin,
    }
    return render(request, 'incidents/staging_list.html', context)


@login_required
def staging_promote_incident(request, pk):
    is_sysadmin = is_sysadmin_user(request.user)
    can_promote = (
        request.user.is_superuser or
        request.user.is_staff or
        getattr(request.user, 'is_admin', False) or
        request.user.has_perm('api.add_databaseincident') or
        request.user.has_perm('api.add_infrastructureincident') or
        request.user.has_perm('api.change_databasestaging') or
        request.user.has_perm('api.change_infrastructurestaging') or
        is_sysadmin
    )
    if not can_promote:
        messages.error(request, 'You do not have permission to create incidents.')
        return redirect('incident_staging_list')
        
    staging_item = get_object_or_404(IncidentStaging, pk=pk, status='Awaiting Review')
    rc_upper = (staging_item.root_cause or '').upper()
    is_infra = (
        staging_item.category == 'Infrastructure' or
        staging_item.database == 'Infrastructure' or
        'PROMETHEUS' in rc_upper or
        bool(staging_item.node_name)
    )

    if is_sysadmin and not is_infra:
        messages.error(request, 'SysAdmins are only permitted to review and promote Prometheus/Infrastructure alerts.')
        return redirect('incident_staging_list')
    
    if request.method == 'POST':
        form = IncidentRegisterForm(request.POST)
        if form.is_valid():
            incident = form.save(commit=False)
            incident.created_by = request.user
            if is_infra:
                incident.category = 'Infrastructure'
                incident.database = 'Infrastructure'
                raw_node = incident.node_name or staging_item.node_name or 'OLKVM'
                if any(k in raw_node.lower() for k in ['infra', 'ebs', 'olkvm']):
                    incident.node_name = 'OLKVM'
                    if not incident.system or any(k in incident.system.lower() for k in ['nmsinfra', 'nmsebs', 'olkvm', 'host node']):
                        incident.system = 'OLKVM Host Node (Oracle DB & EBS)'
                else:
                    incident.node_name = raw_node
            incident.save()
            
            # Link/process the staging record
            staging_item.status = 'Promoted to Incident'
            staging_item.processed_by = request.user
            staging_item.processed_at = timezone.now()
            staging_item.incident_record = incident
            staging_item.save()
            
            messages.success(request, f"Staged alert successfully promoted to Incident: {incident.ticket}")
            return redirect('incident_staging_list')
    else:
        # Determine appropriate severity default from alert text
        severity = 'Medium'
        if 'CRITICAL' in rc_upper:
            severity = 'Critical'
        elif 'HIGH' in rc_upper:
            severity = 'High'
        elif 'LOW' in rc_upper:
            severity = 'Low'

        from .models import generate_incident_ticket
        ticket_id = generate_incident_ticket(
            category='Infrastructure' if is_infra else 'Database',
            dt=staging_item.start
        )
        if is_infra:
            default_impact = 'Awaiting SysAdmin business impact assessment.'
            resolved_by = 'Prometheus / System'
            db_val = 'Infrastructure'
            raw_node = staging_item.node_name or staging_item.system or 'OLKVM'
            if any(k in raw_node.lower() for k in ['infra', 'ebs', 'olkvm']):
                target_node = 'OLKVM'
                target_system = 'OLKVM Host Node (Oracle DB & EBS)'
            else:
                target_node = raw_node
                target_system = staging_item.system
        else:
            default_impact = 'Awaiting DBA business impact assessment.'
            resolved_by = 'System'
            db_val = staging_item.database
            target_node = ''
            target_system = staging_item.system

        initial = {
            'ticket': ticket_id,
            'category': 'Infrastructure' if is_infra else 'Database',
            'node_name': target_node,
            'date': staging_item.start.date(),
            'start': staging_item.start,
            'end': staging_item.end,
            'severity': severity,
            'system': target_system,
            'database': db_val,
            'root_cause': staging_item.root_cause,
            'resolved_by': resolved_by,
            'status': 'Resolved',
            'business_impact': default_impact,
            'assigned_to': request.user.username if request.user.is_authenticated else ''
        }
        form = IncidentRegisterForm(initial=initial)
        
    context = {
        'form': form,
        'title': 'Promote Staging to Incident (SysAdmin)' if is_infra else 'Promote Staging to Incident (DBA)',
        'staging_item': staging_item,
        'is_infra': is_infra,
    }
    return render(request, 'incidents/staging_promote_incident.html', context)


@login_required
def staging_promote_maintenance(request, pk):
    is_sysadmin = is_sysadmin_user(request.user)
    can_maint = (
        request.user.is_superuser or
        request.user.is_staff or
        getattr(request.user, 'is_admin', False) or
        request.user.has_perm('api.add_databasemaintenance') or
        request.user.has_perm('api.add_infrastructuremaintenance') or
        request.user.has_perm('api.change_databasestaging') or
        request.user.has_perm('api.change_infrastructurestaging') or
        is_sysadmin
    )
    if not can_maint:
        messages.error(request, 'You do not have permission to log maintenance activities.')
        return redirect('incident_staging_list')
        
    staging_item = get_object_or_404(IncidentStaging, pk=pk, status='Awaiting Review')
    rc_upper = (staging_item.root_cause or '').upper()
    is_infra = (
        staging_item.category == 'Infrastructure' or
        staging_item.database == 'Infrastructure' or
        'PROMETHEUS' in rc_upper or
        bool(staging_item.node_name)
    )

    if is_infra:
        messages.error(request, 'Infrastructure alerts are at the host node level and cannot be logged as Database Maintenance. Please promote to an Incident instead.')
        return redirect('incident_staging_list')
    
    if request.method == 'POST':
        post_data = request.POST.copy()
        post_data.setdefault('category', 'Infrastructure' if is_infra else 'Database')
        post_data.setdefault('database', 'Infrastructure' if is_infra else staging_item.database)
        form = MaintenanceRegisterForm(post_data)
        if form.is_valid():
            maintenance = form.save(commit=False)
            maintenance.created_by = request.user
            maintenance.save()
            
            # Link/process the staging record
            staging_item.status = 'Promoted to Maintenance'
            staging_item.processed_by = request.user
            staging_item.processed_at = timezone.now()
            staging_item.maintenance_record = maintenance
            staging_item.save()
            
            messages.success(request, f"Staged alert successfully promoted to Maintenance: {maintenance.change_id}")
            return redirect('incident_staging_list')
    else:
        # Pre-populate fields from staging record
        if is_infra:
            raw_sys = staging_item.node_name or staging_item.system or 'OLKVM'
            target_sys = 'OLKVM Host Node (Oracle DB & EBS)' if any(k in raw_sys.lower() for k in ['infra', 'ebs', 'olkvm']) else raw_sys
        else:
            target_sys = staging_item.system

        from .models import generate_change_id
        maint_cat = 'Infrastructure' if is_infra else 'Database'
        initial = {
            'change_id': generate_change_id(category=maint_cat, dt=staging_item.start),
            'category': maint_cat,
            'date': staging_item.start.date(),
            'database': 'Infrastructure' if is_infra else staging_item.database,
            'system': target_sys,
            'start': staging_item.start,
            'end': staging_item.end,
            'duration_hrs': staging_item.duration_hrs,
            'activity': staging_item.root_cause,
            'risk': 'Medium',
            'rollback_plan': 'Self-heal recovery / Planned restart verification',
            'approved_by': request.user.username if request.user.is_authenticated else '',
            'status': 'Completed',
            'success': True
        }
        form = MaintenanceRegisterForm(initial=initial)
        
    context = {
        'form': form,
        'title': 'Promote Staging to Maintenance',
        'staging_item': staging_item,
        'is_infra': is_infra,
    }
    return render(request, 'incidents/staging_promote_maintenance.html', context)


@login_required
def staging_delete(request, pk):
    is_sysadmin = is_sysadmin_user(request.user)
    can_delete = (
        request.user.is_superuser or
        request.user.is_staff or
        getattr(request.user, 'is_admin', False) or
        request.user.has_perm('api.delete_databasestaging') or
        request.user.has_perm('api.delete_infrastructurestaging') or
        is_sysadmin
    )
    if not can_delete:
        messages.error(request, 'You do not have permission to delete staging records.')
        return redirect('incident_staging_list')
        
    staging_item = get_object_or_404(IncidentStaging, pk=pk, status='Awaiting Review')
    rc_upper = (staging_item.root_cause or '').upper()
    is_infra = (
        staging_item.category == 'Infrastructure' or
        staging_item.database == 'Infrastructure' or
        'PROMETHEUS' in rc_upper or
        bool(staging_item.node_name)
    )

    if is_sysadmin and not is_infra:
        messages.error(request, 'SysAdmins are only permitted to dismiss Prometheus/Infrastructure alerts.')
        return redirect('incident_staging_list')
    
    if request.method == 'POST':
        staging_item.delete()
        messages.success(request, "Staging alert successfully dismissed.")
        
    return redirect('incident_staging_list')


from django.contrib.auth import update_session_auth_hash
from users.forms import ForcedPasswordChangeForm

@login_required
def password_change_required(request):
    is_forced = getattr(request.user, 'must_change_password', False)

    if request.method == 'POST':
        form = ForcedPasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, request.user)
            messages.success(
                request,
                "Your password has been updated successfully. Welcome to DIMS!" if is_forced else "Your password has been changed successfully."
            )
            return redirect('dashboard')
    else:
        form = ForcedPasswordChangeForm(user=request.user)

    return render(request, 'password_change_required.html', {
        'form': form,
        'title': 'Change Password Required - DIMS' if is_forced else 'Change Password - DIMS',
        'is_forced': is_forced,
    })


from django.contrib.auth import views as auth_views
from django.contrib.auth import login as auth_login
from django.views.decorators.csrf import ensure_csrf_cookie
from django.utils.decorators import method_decorator

@method_decorator(ensure_csrf_cookie, name='dispatch')
class CustomLoginView(auth_views.LoginView):
    template_name = 'login.html'

    def form_valid(self, form):
        auth_login(self.request, form.get_user())
        user = form.get_user()
        if getattr(user, 'must_change_password', False):
            return redirect('password_change_required')
        # Route users without dashboard permissions directly to their operational workspace
        can_view_db = user.is_admin or user.is_superuser or user.has_perm('api.view_databasedashboard')
        can_view_infra = user.is_admin or user.is_superuser or user.has_perm('api.view_infrastructuredashboard')
        if not can_view_db and not can_view_infra:
            if user.has_perm('api.view_infrastructureserverhealth') or user.has_perm('api.view_databaseserverhealth'):
                return redirect('server_health_list')
            elif user.has_perm('api.view_infrastructureincident') or user.has_perm('api.view_databaseincident') or is_sysadmin_user(user):
                return redirect('incident_list')
            elif user.has_perm('api.view_infrastructuremaintenance') or user.has_perm('api.view_databasemaintenance'):
                return redirect('maintenance_list')
            elif user.has_perm('api.view_infrastructurecapacity') or user.has_perm('api.view_databasecapacity'):
                return redirect('capacity_list')
        return redirect(self.get_success_url())


