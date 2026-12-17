import logging
import os
import requests
from datetime import date

logger = logging.getLogger(__name__)

# Default Prometheus endpoint (Grafana/Prometheus server at grafana.nms.go.ug:9090)
DEFAULT_PROMETHEUS_URL = os.getenv('PROMETHEUS_URL', 'http://grafana.nms.go.ug:9090')
PROMETHEUS_URL = DEFAULT_PROMETHEUS_URL

# OLKVM Nodes monitored via node_exporter (job="node")
OLKVM_NODES = [
    {
        'node_name': 'OLKVM',
        'server': 'nmsinfra.nms.go.ug',
        'instance': os.getenv('PROMETHEUS_NMSINFRA_INSTANCE', '192.168.30.26:9100'),
        'nodename': 'nmsinfra.nms.go.ug',
        'hosted_systems': 'Oracle DB (nmsinfra)',
        'database': 'Oracle',
    },
    {
        'node_name': 'OLKVM',
        'server': 'nmsebs.nms.go.ug',
        'instance': os.getenv('PROMETHEUS_NMSEBS_INSTANCE', '192.168.30.25:9100'),
        'nodename': 'nmsebs.nms.go.ug',
        'hosted_systems': 'Oracle EBS App (nmsebs)',
        'database': 'Oracle',
    },
]

PROD_PROXMOX_INSTANCE = os.getenv('PROMETHEUS_PROXMOX_INSTANCE', '10.10.17.34')
DR_PROXMOX_INSTANCE = os.getenv('PROMETHEUS_PROXMOX_DR_INSTANCE', '192.168.81.51')
DR_CEPH_INSTANCE = os.getenv('PROMETHEUS_CEPH_DR_INSTANCE', '192.168.81.51:9283')
HQ_PROXMOX_INSTANCE = os.getenv('PROMETHEUS_PROXMOX_HQ_INSTANCE', '192.168.80.51')
HQ_CEPH_INSTANCE = os.getenv('PROMETHEUS_CEPH_HQ_INSTANCE', '192.168.80.51:9283')

# Proxmox Cluster Nodes monitored via pve_exporter (job="proxmox", instance="10.10.17.34")
PROXMOX_NODES = [
    {
        'node_name': 'Proxmox',
        'server': 'pvenode1',
        'pve_node': 'pvenode1',
        'instance': PROD_PROXMOX_INSTANCE,
        'hosted_systems': 'tomcatvm & Internal Systems',
        'database': 'MySQL',
    },
    {
        'node_name': 'Proxmox',
        'server': 'pvenode2',
        'pve_node': 'pvenode2',
        'instance': PROD_PROXMOX_INSTANCE,
        'hosted_systems': 'jumphostvm & monitoringvm',
        'database': 'MySQL',
    },
    {
        'node_name': 'Proxmox',
        'server': 'pvenode3',
        'pve_node': 'pvenode3',
        'instance': PROD_PROXMOX_INSTANCE,
        'hosted_systems': 'databasevm (MySQL / Pentana)',
        'database': 'MySQL',
    },
]

# Proxmox DR Cluster Node monitored via pve_exporter (job="proxmox", module="dr", instance="192.168.81.51")
PROXMOX_DR_NODES = [
    {
        'node_name': 'Proxmox DR',
        'server': 'nmspvedr01',
        'pve_node': 'nmspvedr01',
        'instance': DR_PROXMOX_INSTANCE,
        'hosted_systems': 'PBS, ebstest, nickledbdr, nickledbdrclone, nicklemysql',
        'database': 'MySQL',
        'is_dr': True,
    },
]

# Proxmox HQ Cluster Nodes monitored via pve_exporter (job="proxmox", module="hq", instance="192.168.80.51")
PROXMOX_HQ_NODES = [
    {
        'node_name': 'Proxmox HQ',
        'server': 'nmspvehq1',
        'pve_node': 'nmspvehq1',
        'instance': HQ_PROXMOX_INSTANCE,
        'hosted_systems': 'PrometheusGrafana, nickledbdrclone, NACMASTER, SIEMCOLLECTOR, ORCHESTRATOR',
        'database': 'MySQL',
        'is_hq': True,
    },
    {
        'node_name': 'Proxmox HQ',
        'server': 'nmspvehq2',
        'pve_node': 'nmspvehq2',
        'instance': HQ_PROXMOX_INSTANCE,
        'hosted_systems': 'NickleDB, NMSDATAWAREHOUSE, SAGE, ODKX, Pentanasvr, NMSNEXT',
        'database': 'MySQL',
        'is_hq': True,
    },
]


def fetch_json_from_api(url, headers=None, params=None, timeout=10):
    """Generic helper to fetch JSON data from a REST API endpoint."""
    try:
        response = requests.get(url, headers=headers, params=params, timeout=timeout)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching from API {url}: {e}")
        return None


def query_prometheus(promql, prometheus_url=None, timeout=8):
    """
    Execute an instant PromQL query against Prometheus HTTP API (/api/v1/query).
    Returns the list of result vectors, or an empty list on error.
    """
    base_url = (prometheus_url or DEFAULT_PROMETHEUS_URL).rstrip('/')
    endpoint = f"{base_url}/api/v1/query"
    try:
        response = requests.get(endpoint, params={'query': promql}, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if payload.get('status') == 'success':
            return payload.get('data', {}).get('result', [])
        logger.warning(f"Prometheus query returned non-success status: {payload}")
    except Exception as exc:
        logger.error(f"Prometheus query failed ({promql}): {exc}")
    return []


def _extract_scalar(results, default=0.0):
    """Extract the first float value from a Prometheus instant vector result."""
    if not results:
        return default
    try:
        val = float(results[0]['value'][1])
        if val != val:  # NaN check
            return default
        return val
    except (KeyError, IndexError, ValueError, TypeError):
        return default


def _classify_olkvm_3_disks(instance, prometheus_url=None):
    """
    Queries Prometheus node_filesystem_* metrics for an OLKVM host (nmsinfra.nms.go.ug or nmsebs.nms.go.ug)
    and classifies its filesystems into the 3 disk tiers by size and storage type:
      - Disk 1: Shared NFS Backup Storage (fstype="nfs", e.g. /fra/nmsddbkp or /nmsddbkp ~31.2 TB)
      - Disk 2: LVM XFS Volume (device=~"/dev/mapper/.*", e.g. /fra 4 TB or /stagearea 2 TB)
      - Disk 3: Local VirtIO Block Disk (device=~"/dev/vda.*", e.g. /data, /u01, /fmw, /)
    Falls back to sorting the top 3 non-virtual filesystems by size if any tier is missing.
    """
    size_query = (
        f'node_filesystem_size_bytes{{instance="{instance}",'
        f'fstype!~"tmpfs|devtmpfs|overlay|squashfs|iso9660|autofs",mountpoint!~"/boot.*|/run.*|/swap.*"}}'
    )
    avail_query = (
        f'node_filesystem_avail_bytes{{instance="{instance}",'
        f'fstype!~"tmpfs|devtmpfs|overlay|squashfs|iso9660|autofs",mountpoint!~"/boot.*|/run.*|/swap.*"}}'
    )

    size_results = query_prometheus(size_query, prometheus_url=prometheus_url)
    avail_results = query_prometheus(avail_query, prometheus_url=prometheus_url)

    avail_map = {}
    for item in avail_results:
        m = item.get('metric', {})
        key = (m.get('mountpoint', ''), m.get('device', ''))
        try:
            avail_map[key] = float(item['value'][1])
        except (KeyError, IndexError, ValueError, TypeError):
            pass

    nfs_disks = []
    lvm_disks = []
    local_disks = []
    all_disks = []

    for item in size_results:
        m = item.get('metric', {})
        mountpoint = m.get('mountpoint', '/')
        device = m.get('device', 'disk')
        fstype = m.get('fstype', '')
        try:
            size_bytes = float(item['value'][1])
        except (KeyError, IndexError, ValueError, TypeError):
            continue

        if size_bytes <= 1024 * 1024 * 1024:  # Ignore < 1 GiB
            continue

        avail_bytes = avail_map.get((mountpoint, device), 0.0)
        used_bytes = max(0.0, size_bytes - avail_bytes)
        size_gb = round(size_bytes / (1024 ** 3), 2)
        used_gb = round(used_bytes / (1024 ** 3), 2)
        pct = round((used_gb / size_gb) * 100.0, 2) if size_gb > 0 else 0.0

        entry = {
            'mountpoint': mountpoint,
            'device': device,
            'fstype': fstype,
            'size_gb': size_gb,
            'used_gb': used_gb,
            'percent': min(100.0, max(0.0, pct)),
        }
        all_disks.append(entry)

        if fstype.lower() == 'nfs' or ':' in device:
            nfs_disks.append(entry)
        elif 'mapper' in device.lower() or 'lv_' in device.lower() or 'vg_' in device.lower():
            lvm_disks.append(entry)
        else:
            local_disks.append(entry)

    tiers = []

    # Tier 1: Shared NFS Backup (Largest)
    if nfs_disks:
        nfs_disks.sort(key=lambda d: d['size_gb'], reverse=True)
        top_nfs = nfs_disks[0]
        tiers.append({
            'type': f"NFS Backup ({top_nfs['mountpoint']})",
            'size_gb': top_nfs['size_gb'],
            'used_gb': top_nfs['used_gb'],
            'percent': top_nfs['percent'],
        })

    # Tier 2: LVM Volume (/fra or /stagearea)
    if lvm_disks:
        lvm_disks.sort(key=lambda d: d['size_gb'], reverse=True)
        top_lvm = lvm_disks[0]
        tiers.append({
            'type': f"LVM XFS ({top_lvm['mountpoint']})",
            'size_gb': top_lvm['size_gb'],
            'used_gb': top_lvm['used_gb'],
            'percent': top_lvm['percent'],
        })

    # Tier 3: Local VirtIO XFS Disk (/data, /u01, /fmw, /)
    if local_disks:
        local_disks.sort(key=lambda d: d['size_gb'], reverse=True)
        # Exclude /home if larger data mounts exist
        primary_locals = [d for d in local_disks if d['mountpoint'] != '/home'] or local_disks
        tot_size = round(sum(d['size_gb'] for d in primary_locals), 2)
        tot_used = round(sum(d['used_gb'] for d in primary_locals), 2)
        tot_pct = round((tot_used / tot_size) * 100.0, 2) if tot_size > 0 else 0.0
        mounts_label = ', '.join(d['mountpoint'] for d in primary_locals[:3])
        tiers.append({
            'type': f"Local XFS ({mounts_label})",
            'size_gb': tot_size,
            'used_gb': tot_used,
            'percent': min(100.0, max(0.0, tot_pct)),
        })

    # Fallback if fewer than 3 tiers were matched
    if len(tiers) < 3 and all_disks:
        all_disks.sort(key=lambda d: d['size_gb'], reverse=True)
        for d in all_disks:
            if len(tiers) >= 3:
                break
            label = f"{d['fstype'].upper()} ({d['mountpoint']})"
            if not any(t['type'].endswith(f"({d['mountpoint']})") for t in tiers):
                tiers.append({
                    'type': label,
                    'size_gb': d['size_gb'],
                    'used_gb': d['used_gb'],
                    'percent': d['percent'],
                })

    defaults = [
        {'type': 'NFS Backup', 'size_gb': 0.0, 'used_gb': 0.0, 'percent': 0.0},
        {'type': 'LVM XFS Volume', 'size_gb': 0.0, 'used_gb': 0.0, 'percent': 0.0},
        {'type': 'Local XFS Disk', 'size_gb': 0.0, 'used_gb': 0.0, 'percent': 0.0},
    ]
    while len(tiers) < 3:
        tiers.append(defaults[len(tiers)])

    return tiers[:3]


def fetch_olkvm_node_from_prometheus(node_cfg, prometheus_url=None):
    """
    Fetches live node_exporter metrics from Prometheus for an OLKVM host
    (nmsinfra.nms.go.ug or nmsebs.nms.go.ug).
    """
    instance = node_cfg['instance']

    # Check reachability / up metric
    up_res = query_prometheus(f'up{{instance="{instance}"}}', prometheus_url=prometheus_url)
    if not up_res:
        # Try lookup by nodename in node_uname_info
        uname_res = query_prometheus(
            f'node_uname_info{{nodename="{node_cfg["nodename"]}"}}',
            prometheus_url=prometheus_url,
        )
        if uname_res:
            instance = uname_res[0].get('metric', {}).get('instance', instance)
            up_res = query_prometheus(f'up{{instance="{instance}"}}', prometheus_url=prometheus_url)
        if not up_res:
            return None

    is_up = _extract_scalar(up_res, default=1.0) >= 1.0

    # Logical CPUs & CPU Utilization (%)
    logical_cpus = int(_extract_scalar(
        query_prometheus(f'count(node_cpu_seconds_total{{instance="{instance}",mode="idle"}})', prometheus_url), 0.0
    ))
    cpu_q = f'100 - (avg(rate(node_cpu_seconds_total{{instance="{instance}",mode="idle"}}[5m])) * 100)'
    cpu_pct = round(min(100.0, max(0.0, _extract_scalar(query_prometheus(cpu_q, prometheus_url), 0.0))), 2)

    # Memory Utilization (GiB & %)
    mem_tot_bytes = _extract_scalar(
        query_prometheus(f'node_memory_MemTotal_bytes{{instance="{instance}"}}', prometheus_url), 0.0
    )
    mem_avail_bytes = _extract_scalar(
        query_prometheus(f'node_memory_MemAvailable_bytes{{instance="{instance}"}}', prometheus_url), 0.0
    )
    if mem_tot_bytes > 0:
        mem_used_bytes = max(0.0, mem_tot_bytes - mem_avail_bytes)
        memory_total_gb = round(mem_tot_bytes / (1024 ** 3), 2)
        memory_used_gb = round(mem_used_bytes / (1024 ** 3), 2)
        memory_pct = round((mem_used_bytes / mem_tot_bytes) * 100.0, 2)
    else:
        memory_total_gb = 0.0
        memory_used_gb = 0.0
        memory_pct = 0.0

    # Uptime (days) & 30-day Uptime %
    uptime_sec = _extract_scalar(
        query_prometheus(
            f'node_time_seconds{{instance="{instance}"}} - node_boot_time_seconds{{instance="{instance}"}}',
            prometheus_url,
        ),
        0.0,
    )
    uptime_days = round(max(0.0, uptime_sec / 86400.0), 2)

    uptime_pct = _extract_scalar(
        query_prometheus(f'avg_over_time(up{{instance="{instance}"}}[30d]) * 100', prometheus_url),
        100.0 if is_up else 0.0,
    )
    uptime_pct = round(min(100.0, max(0.0, uptime_pct)), 2)

    # Node-Local Storage Growth (GB & %)
    growth_gb_q = f'sum(-delta(node_filesystem_avail_bytes{{instance="{instance}",fstype="xfs"}}[24h])) / (1024^3)'
    storage_growth_gb = round(_extract_scalar(query_prometheus(growth_gb_q, prometheus_url), 0.0), 2)
    growth_q = (
        f'100 * sum(-delta(node_filesystem_avail_bytes{{instance="{instance}",fstype="xfs"}}[24h])) '
        f'/ sum(node_filesystem_size_bytes{{instance="{instance}",fstype="xfs"}})'
    )
    storage_growth_pct = round(_extract_scalar(query_prometheus(growth_q, prometheus_url), 0.0), 3)

    # 3 Disk Tiers
    disks = _classify_olkvm_3_disks(instance, prometheus_url=prometheus_url)
    d1, d2, d3 = disks[0], disks[1], disks[2]
    # External NFS backup appliance (/nmsddbkp) must not drive OLKVM host disk utilization/status
    local_pcts = [
        d['percent'] for d in (d1, d2, d3)
        if 'nfs backup' not in (d.get('type') or '').lower() and 'nmsddbkp' not in (d.get('type') or '').lower()
    ]
    max_disk_pct = round(max(local_pcts) if local_pcts else max(d2['percent'], d3['percent']), 2)

    # Status calculation
    if not is_up or cpu_pct >= 90 or memory_pct >= 90 or max_disk_pct >= 90 or uptime_pct < 95:
        status = 'Critical'
    elif cpu_pct >= 75 or memory_pct >= 80 or max_disk_pct >= 80 or uptime_pct < 99.0:
        status = 'Warning'
    else:
        status = 'Healthy'

    return {
        'node_name': 'OLKVM',
        'server': node_cfg['server'],
        'hosted_systems': node_cfg['hosted_systems'],
        'database': node_cfg['database'],
        'entered_by': 'Prometheus',
        'uptime_percent': uptime_pct,
        'uptime_days': uptime_days,
        'logical_cpus': logical_cpus,
        'cpu_percent': cpu_pct,
        'memory_percent': memory_pct,
        'memory_total_gb': memory_total_gb,
        'memory_used_gb': memory_used_gb,
        'disk_percent': max_disk_pct,
        'storage_growth_gb': storage_growth_gb,
        'storage_growth_pct': storage_growth_pct,
        'disk_1_type': d1['type'],
        'disk_1_size_gb': d1['size_gb'],
        'disk_1_used_gb': d1['used_gb'],
        'disk_1_percent': d1['percent'],
        'disk_2_type': d2['type'],
        'disk_2_size_gb': d2['size_gb'],
        'disk_2_used_gb': d2['used_gb'],
        'disk_2_percent': d2['percent'],
        'disk_3_type': d3['type'],
        'disk_3_size_gb': d3['size_gb'],
        'disk_3_used_gb': d3['used_gb'],
        'disk_3_percent': d3['percent'],
        'tablespace_percent': d3['percent'] if d3['size_gb'] > 0 else d2['percent'],
        'connections': 0,
        'slow_queries': 0,
        'threads': logical_cpus,
        'status': status,
    }


def fetch_proxmox_node_from_prometheus(node_cfg, prometheus_url=None):
    """
    Fetches live Proxmox VE Exporter (pve_*) metrics from Prometheus (job="proxmox")
    for a Proxmox cluster node (pvenode1, pvenode2, pvenode3), including its 3 storage tiers:
      - Disk 1: VMSAN (NFS Shared Storage - storage/pvenodeX/VMSAN)
      - Disk 2: local-lvm (LVM-Thin Storage - storage/pvenodeX/local-lvm)
      - Disk 3: local (Local Directory Storage - storage/pvenodeX/local)
    """
    pve_node = node_cfg['pve_node']
    pve_inst = node_cfg.get('instance', PROD_PROXMOX_INSTANCE)
    node_id = f"node/{pve_node}"
    is_dr = bool(node_cfg.get('is_dr', False))
    is_hq = bool(node_cfg.get('is_hq', False))

    # Verify node exists in pve_up or pve_cpu_usage_ratio
    cpu_res = query_prometheus(f'100 * pve_cpu_usage_ratio{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url)
    if not cpu_res:
        return None

    cpu_pct = round(min(100.0, max(0.0, _extract_scalar(cpu_res, 0.0))), 2)
    logical_cpus = int(_extract_scalar(
        query_prometheus(f'pve_cpu_usage_limit{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
    ))

    # Check pve_up if present
    up_res = query_prometheus(f'pve_up{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url)
    is_up = (_extract_scalar(up_res, 1.0) >= 1.0) if up_res else True

    # Memory (GiB & %)
    mem_tot_bytes = _extract_scalar(
        query_prometheus(f'pve_memory_size_bytes{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
    )
    mem_used_bytes = _extract_scalar(
        query_prometheus(f'pve_memory_usage_bytes{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
    )
    if mem_tot_bytes > 0:
        memory_total_gb = round(mem_tot_bytes / (1024 ** 3), 2)
        memory_used_gb = round(mem_used_bytes / (1024 ** 3), 2)
        memory_pct = round((mem_used_bytes / mem_tot_bytes) * 100.0, 2)
    else:
        memory_total_gb = 0.0
        memory_used_gb = 0.0
        memory_pct = 0.0

    # Uptime (days) & 30-day availability (%)
    uptime_sec = _extract_scalar(
        query_prometheus(f'pve_uptime_seconds{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
    )
    uptime_days = round(max(0.0, uptime_sec / 86400.0), 2)

    avail_res = query_prometheus(f'100 * avg_over_time(pve_up{{id="{node_id}",job="proxmox",instance="{pve_inst}"}}[30d])', prometheus_url)
    if avail_res:
        uptime_pct = round(min(100.0, max(0.0, _extract_scalar(avail_res, 100.0))), 2)
    else:
        uptime_pct = 100.0 if (is_up and uptime_days > 0) else 0.0

    # Node-Local Storage Growth (GB & %) matching Grafana 'Storage Growth'
    if is_dr:
        growth_pool_regex = 'ssd_pool|largehdd_ppol|smallhdd_pool|local|local-lvm'
    elif is_hq:
        growth_pool_regex = 'ssd_pool|largehddstorage|smallhddstorage|local|local-lvm'
    else:
        growth_pool_regex = 'local|local-lvm'
    growth_gb_q = f'sum(delta(pve_disk_usage_bytes{{job="proxmox",instance="{pve_inst}",id=~"storage/{pve_node}/({growth_pool_regex})"}}[24h])) / (1024^3)'
    storage_growth_gb = round(_extract_scalar(query_prometheus(growth_gb_q, prometheus_url), 0.0), 2)
    growth_q = (
        f'100 * sum(delta(pve_disk_usage_bytes{{job="proxmox",instance="{pve_inst}",id=~"storage/{pve_node}/({growth_pool_regex})"}}[24h])) '
        f'/ sum(pve_disk_size_bytes{{job="proxmox",instance="{pve_inst}",id=~"storage/{pve_node}/({growth_pool_regex})"}})'
    )
    storage_growth_pct = round(_extract_scalar(query_prometheus(growth_q, prometheus_url), 0.0), 3)

    # Dynamically discover hosted guest VMs on this Proxmox node
    guest_res = query_prometheus(f'pve_guest_info{{job="proxmox",instance="{pve_inst}",node="{pve_node}"}}', prometheus_url)
    if guest_res:
        guests = []
        for g in guest_res:
            gm = g.get('metric', {})
            if gm.get('template') == '1':
                continue
            gname = gm.get('name', '')
            gid = gm.get('id', '')
            if gname:
                guests.append(f"{gname} ({gid})" if gid else gname)
        hosted_systems = ', '.join(guests) if guests else node_cfg['hosted_systems']
        if len(hosted_systems) > 200:
            hosted_systems = hosted_systems[:197].rstrip(', ') + '...'
    else:
        hosted_systems = node_cfg['hosted_systems']

    # Fetch Proxmox storage pools for this node
    def _get_pve_storage(storage_name, label):
        sid = f"storage/{pve_node}/{storage_name}"
        sz_bytes = _extract_scalar(
            query_prometheus(f'pve_disk_size_bytes{{id="{sid}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
        )
        us_bytes = _extract_scalar(
            query_prometheus(f'pve_disk_usage_bytes{{id="{sid}",job="proxmox",instance="{pve_inst}"}}', prometheus_url), 0.0
        )
        sz_gb = round(sz_bytes / (1024 ** 3), 2)
        us_gb = round(us_bytes / (1024 ** 3), 2)
        pct = round((us_gb / sz_gb) * 100.0, 2) if sz_gb > 0 else 0.0
        return {
            'type': label,
            'size_gb': sz_gb,
            'used_gb': us_gb,
            'percent': min(100.0, max(0.0, pct)),
        }

    if is_dr:
        d1 = _get_pve_storage('PBS-Backup', 'PBS-Backup (Shared)')
        d2 = _get_pve_storage('ssd_pool', 'Ceph SSD (ssd_pool)')
        hdd_large = _get_pve_storage('largehdd_ppol', 'largehdd')
        hdd_small = _get_pve_storage('smallhdd_pool', 'smallhdd')
        hdd_loc = _get_pve_storage('local', 'local')
        d3_sz = round(hdd_large['size_gb'] + hdd_small['size_gb'] + hdd_loc['size_gb'], 2)
        d3_us = round(hdd_large['used_gb'] + hdd_small['used_gb'] + hdd_loc['used_gb'], 2)
        d3 = {
            'type': 'Ceph HDD Pools (large/small/local)',
            'size_gb': d3_sz,
            'used_gb': d3_us,
            'percent': round((d3_us / d3_sz) * 100.0, 2) if d3_sz > 0 else 0.0,
        }
    elif is_hq:
        d1 = _get_pve_storage('PBS', 'PBS (HQ Shared)')
        d2 = _get_pve_storage('ssd_pool', 'Ceph SSD (ssd_pool)')
        hdd_large = _get_pve_storage('largehddstorage', 'largehddstorage')
        hdd_small = _get_pve_storage('smallhddstorage', 'smallhddstorage')
        hq_lvm = _get_pve_storage('local-lvm', 'local-lvm')
        hq_loc = _get_pve_storage('local', 'local')
        d3_sz = round(hdd_large['size_gb'] + hdd_small['size_gb'] + hq_lvm['size_gb'] + hq_loc['size_gb'], 2)
        d3_us = round(hdd_large['used_gb'] + hdd_small['used_gb'] + hq_lvm['used_gb'] + hq_loc['used_gb'], 2)
        d3 = {
            'type': 'HQ HDD & Local Pools',
            'size_gb': d3_sz,
            'used_gb': d3_us,
            'percent': round((d3_us / d3_sz) * 100.0, 2) if d3_sz > 0 else 0.0,
        }
    else:
        d1 = _get_pve_storage('VMSAN', 'VMSAN (Shared)')
        d2 = _get_pve_storage('local-lvm', 'local-lvm (LVM-Thin)')
        d3 = _get_pve_storage('local', 'local (Root / ISO)')

    max_disk_pct = round(max(d1['percent'], d2['percent'], d3['percent']), 2)

    if not is_up or cpu_pct >= 90 or memory_pct >= 90 or max_disk_pct >= 90 or uptime_pct < 95:
        status = 'Critical'
    elif cpu_pct >= 75 or memory_pct >= 80 or max_disk_pct >= 80 or uptime_pct < 99.0:
        status = 'Warning'
    else:
        status = 'Healthy'

    not_backed_up_total = int(_extract_scalar(
        query_prometheus(f'sum(pve_not_backed_up_total{{job="proxmox",instance="{pve_inst}"}})', prometheus_url),
        0.0,
    ))

    return {
        'node_name': node_cfg.get('node_name', 'Proxmox'),
        'server': node_cfg['server'],
        'hosted_systems': hosted_systems,
        'database': node_cfg['database'],
        'entered_by': 'Prometheus',
        'uptime_percent': uptime_pct,
        'uptime_days': uptime_days,
        'logical_cpus': logical_cpus,
        'cpu_percent': cpu_pct,
        'memory_percent': memory_pct,
        'memory_total_gb': memory_total_gb,
        'memory_used_gb': memory_used_gb,
        'disk_percent': max_disk_pct,
        'storage_growth_gb': storage_growth_gb,
        'storage_growth_pct': storage_growth_pct,
        'disk_1_type': d1['type'],
        'disk_1_size_gb': d1['size_gb'],
        'disk_1_used_gb': d1['used_gb'],
        'disk_1_percent': d1['percent'],
        'disk_2_type': d2['type'],
        'disk_2_size_gb': d2['size_gb'],
        'disk_2_used_gb': d2['used_gb'],
        'disk_2_percent': d2['percent'],
        'disk_3_type': d3['type'],
        'disk_3_size_gb': d3['size_gb'],
        'disk_3_used_gb': d3['used_gb'],
        'disk_3_percent': d3['percent'],
        'tablespace_percent': d1['percent'],
        'connections': len(guest_res) if guest_res else 0,
        'slow_queries': not_backed_up_total,
        'threads': logical_cpus,
        'status': status,
    }



def fetch_proxmox_vms_from_prometheus(prometheus_url=None, pve_instance=PROD_PROXMOX_INSTANCE, is_dr=False, is_hq=False):
    """
    Fetches live per-VM metrics from Proxmox VE Exporter (job="proxmox", instance=pve_instance, id=~"qemu/.*")
    so Prod (10.10.17.34) and DR (192.168.81.51) never collide on qemu/100..103 IDs.
    """
    sel = f'job="proxmox",instance="{pve_instance}",id=~"qemu/.*"'
    guest_info = query_prometheus(f'pve_guest_info{{{sel}}}', prometheus_url)
    if not guest_info:
        return []

    def _to_id_map(promql):
        out = {}
        for item in query_prometheus(promql, prometheus_url):
            gid = item.get('metric', {}).get('id', '')
            if gid:
                try:
                    val = float(item['value'][1])
                    if val == val:
                        out[gid] = val
                except (KeyError, IndexError, ValueError, TypeError):
                    pass
        return out

    up_map = _to_id_map(f'pve_up{{{sel}}}')
    cpu_limit_map = _to_id_map(f'pve_cpu_usage_limit{{{sel}}}')
    cpu_ratio_map = _to_id_map(f'pve_cpu_usage_ratio{{{sel}}}')
    mem_size_map = _to_id_map(f'pve_memory_size_bytes{{{sel}}}')
    mem_used_map = _to_id_map(f'pve_memory_usage_bytes{{{sel}}}')
    disk_size_map = _to_id_map(f'pve_disk_size_bytes{{{sel}}}')
    disk_used_map = _to_id_map(f'pve_disk_usage_bytes{{{sel}}}')
    uptime_map = _to_id_map(f'pve_uptime_seconds{{{sel}}}')
    avail_map = _to_id_map(f'100 * avg_over_time(pve_up{{{sel}}}[30d])')

    vm_payloads = []
    for g in guest_info:
        gm = g.get('metric', {})
        if gm.get('template') == '1':
            continue
        vm_id = gm.get('id', '')
        vm_name = gm.get('name', '').strip()
        pve_node = gm.get('node', '').strip() or ('nmspvedr01' if is_dr else 'Proxmox')
        if not vm_id or not vm_name:
            continue

        is_up = up_map.get(vm_id, 1.0) >= 1.0
        logical_cpus = int(cpu_limit_map.get(vm_id, 0.0))
        cpu_pct = round(min(100.0, max(0.0, cpu_ratio_map.get(vm_id, 0.0) * 100.0)), 2)

        mem_tot_bytes = mem_size_map.get(vm_id, 0.0)
        mem_used_bytes = mem_used_map.get(vm_id, 0.0)
        if mem_tot_bytes > 0:
            memory_total_gb = round(mem_tot_bytes / (1024 ** 3), 2)
            memory_used_gb = round(mem_used_bytes / (1024 ** 3), 2)
            memory_pct = round((mem_used_bytes / mem_tot_bytes) * 100.0, 2)
        else:
            memory_total_gb = 0.0
            memory_used_gb = 0.0
            memory_pct = 0.0

        disk_tot_bytes = disk_size_map.get(vm_id, 0.0)
        disk_used_bytes = disk_used_map.get(vm_id, 0.0)
        disk_size_gb = round(disk_tot_bytes / (1024 ** 3), 2) if disk_tot_bytes > 0 else 0.0
        disk_used_gb = round(disk_used_bytes / (1024 ** 3), 2) if disk_used_bytes > 0 else 0.0
        disk_pct = round((disk_used_bytes / disk_tot_bytes) * 100.0, 2) if (disk_tot_bytes > 0 and disk_used_bytes > 0) else 0.0

        uptime_days = round(max(0.0, uptime_map.get(vm_id, 0.0) / 86400.0), 2)
        if vm_id in avail_map:
            uptime_pct = round(min(100.0, max(0.0, avail_map[vm_id])), 2)
        else:
            uptime_pct = 100.0 if (is_up and uptime_days > 0) else 0.0

        if (is_dr or (is_hq and any(k in vm_name.lower() for k in ('clone', 'test', 'sandbox')))) and not is_up:
            status = 'Powered Off'
            uptime_pct = 100.0
        # Note: pve_memory_usage_bytes reflects QEMU host RSS + Linux page cache when guest-agent
        # isn't reporting MemAvailable; only escalate RAM if CPU load is also elevated (>= 50%).
        elif not is_up or cpu_pct >= 90 or (memory_pct >= 90 and cpu_pct >= 50.0) or uptime_pct < 95:
            status = 'Critical'
        elif cpu_pct >= 75 or (memory_pct >= 80 and cpu_pct >= 50.0) or uptime_pct < 99.0:
            status = 'Warning'
        else:
            status = 'Healthy'

        vm_low = vm_name.lower()
        if any(k in vm_low for k in ('database', 'nickledb', 'nicklemysql')):
            db_name = 'MySQL'
        elif 'ebs' in vm_low:
            db_name = 'Oracle'
        else:
            db_name = 'Infrastructure'

        vm_payloads.append({
            'node_name': pve_node,
            'server': vm_name,
            'hosted_systems': f"{vm_name} ({vm_id})",
            'database': db_name,
            'entered_by': 'Prometheus',
            'uptime_percent': uptime_pct,
            'uptime_days': uptime_days,
            'logical_cpus': logical_cpus,
            'cpu_percent': cpu_pct,
            'memory_percent': memory_pct,
            'memory_total_gb': memory_total_gb,
            'memory_used_gb': memory_used_gb,
            'disk_percent': disk_pct,
            'disk_1_type': 'Allocated Virtual Disk',
            'disk_1_size_gb': disk_size_gb,
            'disk_1_used_gb': disk_used_gb,
            'disk_1_percent': disk_pct,
            'disk_3_type': 'Allocated Virtual Disk',
            'disk_3_size_gb': disk_size_gb,
            'disk_3_used_gb': disk_used_gb,
            'disk_3_percent': disk_pct,
            'tablespace_percent': disk_pct,
            'connections': 0,
            'slow_queries': 0,
            'threads': logical_cpus,
            'status': status,
        })

    return vm_payloads


def _fetch_ceph_cluster_from_prometheus(job='ceph-dr', instance=DR_CEPH_INSTANCE, node_name='Ceph DR', server='ceph-dr', default_cluster='nmspvedrcluster', prometheus_url=None):
    """
    Fetches live Ceph cluster telemetry (health, warnings, OSDs, monitors, raw/HDD/SSD capacity)
    for either Ceph DR (job="ceph-dr") or Ceph HQ (job="ceph-hq").
    """
    health_res = query_prometheus(f'ceph_health_status{{job="{job}",instance="{instance}"}}', prometheus_url)
    if not health_res:
        return None

    cluster_name = health_res[0].get('metric', {}).get('cluster', default_cluster)
    health_code = int(_extract_scalar(health_res, 0.0))  # 0=OK, 1=WARN, 2=ERR

    detail_res = query_prometheus(f'ceph_health_detail{{job="{job}",instance="{instance}"}}', prometheus_url)
    warn_flags = [d.get('metric', {}).get('name', '') for d in detail_res if d.get('metric', {}).get('name')]

    osds_up = int(_extract_scalar(query_prometheus(f'sum(ceph_osd_up{{job="{job}",instance="{instance}"}})', prometheus_url), 0.0))
    osds_total = int(_extract_scalar(query_prometheus(f'count(ceph_osd_up{{job="{job}",instance="{instance}"}})', prometheus_url), 0.0))
    mons_up = int(_extract_scalar(query_prometheus(f'sum(ceph_mon_quorum_status{{job="{job}",instance="{instance}"}})', prometheus_url), 0.0))

    tot_bytes = _extract_scalar(query_prometheus(f'ceph_cluster_total_bytes{{job="{job}",instance="{instance}"}}', prometheus_url), 0.0)
    used_bytes = _extract_scalar(query_prometheus(f'ceph_cluster_total_used_bytes{{job="{job}",instance="{instance}"}}', prometheus_url), 0.0)
    hdd_tot = _extract_scalar(query_prometheus(f'ceph_cluster_by_class_total_bytes{{job="{job}",instance="{instance}",device_class="hdd"}}', prometheus_url), 0.0)
    hdd_used = _extract_scalar(query_prometheus(f'ceph_cluster_by_class_total_used_bytes{{job="{job}",instance="{instance}",device_class="hdd"}}', prometheus_url), 0.0)
    ssd_tot = _extract_scalar(query_prometheus(f'ceph_cluster_by_class_total_bytes{{job="{job}",instance="{instance}",device_class="ssd"}}', prometheus_url), 0.0)
    ssd_used = _extract_scalar(query_prometheus(f'ceph_cluster_by_class_total_used_bytes{{job="{job}",instance="{instance}",device_class="ssd"}}', prometheus_url), 0.0)

    def _gb(b):
        return round(b / (1024 ** 3), 2)

    def _pct(u, t):
        return round((u / t) * 100.0, 2) if t > 0 else 0.0

    d1_sz, d1_us = _gb(tot_bytes), _gb(used_bytes)
    d2_sz, d2_us = _gb(hdd_tot), _gb(hdd_used)
    d3_sz, d3_us = _gb(ssd_tot), _gb(ssd_used)
    d1_pct, d2_pct, d3_pct = _pct(d1_us, d1_sz), _pct(d2_us, d2_sz), _pct(d3_us, d3_sz)

    avail_pct = round(min(100.0, max(0.0, _extract_scalar(
        query_prometheus(f'100 * avg_over_time(up{{job="{job}",instance="{instance}"}}[30d])', prometheus_url), 100.0
    ))), 2)

    if health_code >= 2:
        status = 'Critical'
    elif health_code == 1 or max(d1_pct, d2_pct, d3_pct) >= 80:
        status = 'Warning'
    else:
        status = 'Healthy'

    pool_meta = query_prometheus(f'ceph_pool_metadata{{job="{job}",instance="{instance}"}}', prometheus_url)
    pool_names = {p.get('metric', {}).get('pool_id', ''): p.get('metric', {}).get('name', '') for p in pool_meta}
    pg_deg_res = query_prometheus(f'ceph_pg_degraded{{job="{job}",instance="{instance}"}}', prometheus_url)
    pg_tot_res = query_prometheus(f'ceph_pg_total{{job="{job}",instance="{instance}"}}', prometheus_url)
    pg_tot_map = {p.get('metric', {}).get('pool_id', ''): int(float(p['value'][1])) for p in pg_tot_res if p.get('value')}
    degraded_pools = []
    for p in pg_deg_res:
        pid = p.get('metric', {}).get('pool_id', '')
        try:
            deg_cnt = int(float(p['value'][1]))
        except (KeyError, IndexError, ValueError, TypeError):
            deg_cnt = 0
        if deg_cnt > 0:
            pname = pool_names.get(pid) or f"pool_{pid}"
            tot_cnt = pg_tot_map.get(pid, deg_cnt)
            degraded_pools.append(f"{pname}: {deg_cnt}/{tot_cnt} PGs")

    fmt_flags = []
    for wf in warn_flags:
        if wf == 'PG_DEGRADED' and degraded_pools:
            fmt_flags.append(f"PG_DEGRADED ({'; '.join(degraded_pools)})")
        else:
            fmt_flags.append(wf)

    health_lbl = 'HEALTH_OK' if health_code == 0 else ('HEALTH_WARN' if health_code == 1 else 'HEALTH_ERR')
    warn_str = f" [{', '.join(fmt_flags)}]" if fmt_flags else ""
    summary = f"{cluster_name} | {health_lbl}{warn_str} | {osds_up}/{osds_total} OSDs · {mons_up} Mon"

    return {
        'node_name': node_name,
        'server': server,
        'hosted_systems': summary[:200],
        'database': 'Infrastructure',
        'entered_by': 'Prometheus',
        'uptime_percent': avail_pct,
        'uptime_days': 0.0,
        'logical_cpus': 0,
        'cpu_percent': 0.0,
        'memory_percent': 0.0,
        'memory_total_gb': 0.0,
        'memory_used_gb': 0.0,
        'disk_percent': max(d1_pct, d2_pct, d3_pct),
        'storage_growth_gb': 0.0,
        'storage_growth_pct': 0.0,
        'disk_1_type': f'Ceph Raw Cluster ({cluster_name})',
        'disk_1_size_gb': d1_sz,
        'disk_1_used_gb': d1_us,
        'disk_1_percent': d1_pct,
        'disk_2_type': 'Ceph HDD Class (Raw)',
        'disk_2_size_gb': d2_sz,
        'disk_2_used_gb': d2_us,
        'disk_2_percent': d2_pct,
        'disk_3_type': 'Ceph SSD Class (Raw)',
        'disk_3_size_gb': d3_sz,
        'disk_3_used_gb': d3_us,
        'disk_3_percent': d3_pct,
        'tablespace_percent': d1_pct,
        'connections': osds_up,
        'slow_queries': mons_up,
        'threads': osds_total,
        'status': status,
    }


def fetch_ceph_dr_from_prometheus(prometheus_url=None, instance=DR_CEPH_INSTANCE):
    return _fetch_ceph_cluster_from_prometheus(
        job='ceph-dr', instance=instance, node_name='Ceph DR', server='ceph-dr', default_cluster='nmspvedrcluster', prometheus_url=prometheus_url
    )


def fetch_ceph_hq_from_prometheus(prometheus_url=None, instance=HQ_CEPH_INSTANCE):
    return _fetch_ceph_cluster_from_prometheus(
        job='ceph-hq', instance=instance, node_name='Ceph HQ', server='ceph-hq', default_cluster='nmshqcluster', prometheus_url=prometheus_url
    )


def sync_all_nodes_from_prometheus(prometheus_url=None, base_url=None, target_date=None):
    """
    Pulls metrics for all OLKVM nodes (nmsinfra.nms.go.ug, nmsebs.nms.go.ug)
    and all Proxmox nodes (pvenode1, pvenode2, pvenode3) from Prometheus
    and creates/updates today's ServerHealth records.
    Returns (synced_records, errors).
    """
    from api.models import ServerHealth

    effective_url = prometheus_url or base_url or DEFAULT_PROMETHEUS_URL
    sync_date = target_date or date.today()
    synced = []
    errors = []

    all_payloads = []

    # 1. Discover Proxmox Nodes (Prod + HQ + DR) first so node_exporter discovery can deduplicate
    prod_pve_nodes = discover_proxmox_nodes(prometheus_url=effective_url, pve_instance=PROD_PROXMOX_INSTANCE, is_dr=False)
    hq_pve_nodes = discover_proxmox_nodes(prometheus_url=effective_url, pve_instance=HQ_PROXMOX_INSTANCE, is_dr=False, is_hq=True)
    dr_pve_nodes = discover_proxmox_nodes(prometheus_url=effective_url, pve_instance=DR_PROXMOX_INSTANCE, is_dr=True)
    pve_server_names = [cfg['pve_node'] for cfg in (prod_pve_nodes + hq_pve_nodes + dr_pve_nodes)]

    # 2. Fetch OLKVM & any newly added node_exporter Nodes
    for node_cfg in discover_node_exporter_nodes(prometheus_url=effective_url, exclude_servers=pve_server_names):
        data = fetch_olkvm_node_from_prometheus(node_cfg, prometheus_url=effective_url)
        if data:
            all_payloads.append(data)
        else:
            errors.append(
                f"Node {node_cfg['server']} ({node_cfg['instance']}): No metrics returned from Prometheus."
            )

    # 3. Fetch Prod Proxmox Nodes
    for node_cfg in prod_pve_nodes:
        data = fetch_proxmox_node_from_prometheus(node_cfg, prometheus_url=effective_url)
        if data:
            all_payloads.append(data)
        else:
            errors.append(
                f"Proxmox node {node_cfg['server']}: No pve_exporter metrics returned from Prometheus."
            )

    # 4. Fetch Prod Proxmox Guest VMs (instance="10.10.17.34")
    all_payloads.extend(fetch_proxmox_vms_from_prometheus(prometheus_url=effective_url, pve_instance=PROD_PROXMOX_INSTANCE, is_dr=False))

    # 5. Fetch DR Proxmox Nodes & DR Guest VMs (instance="192.168.81.51")
    for node_cfg in dr_pve_nodes:
        data = fetch_proxmox_node_from_prometheus(node_cfg, prometheus_url=effective_url)
        if data:
            all_payloads.append(data)
        else:
            errors.append(
                f"Proxmox DR node {node_cfg['server']}: No pve_exporter metrics returned from Prometheus."
            )
    all_payloads.extend(fetch_proxmox_vms_from_prometheus(prometheus_url=effective_url, pve_instance=DR_PROXMOX_INSTANCE, is_dr=True))

    # 6. Fetch HQ Proxmox Nodes & HQ Guest VMs (instance="192.168.80.51")
    for node_cfg in hq_pve_nodes:
        data = fetch_proxmox_node_from_prometheus(node_cfg, prometheus_url=effective_url)
        if data:
            all_payloads.append(data)
        else:
            errors.append(
                f"Proxmox HQ node {node_cfg['server']}: No pve_exporter metrics returned from Prometheus."
            )
    all_payloads.extend(fetch_proxmox_vms_from_prometheus(prometheus_url=effective_url, pve_instance=HQ_PROXMOX_INSTANCE, is_dr=False, is_hq=True))

    # 7. Fetch Ceph DR & Ceph HQ Clusters
    for ceph_fn in (fetch_ceph_dr_from_prometheus, fetch_ceph_hq_from_prometheus):
        ceph_data = ceph_fn(prometheus_url=effective_url)
        if ceph_data:
            all_payloads.append(ceph_data)

    # Save/update records in ServerHealth
    for data in all_payloads:
        if data.get('hosted_systems') and len(data['hosted_systems']) > 200:
            data['hosted_systems'] = data['hosted_systems'][:197].rstrip(', ') + '...'
        if data.get('server') and len(data['server']) > 100:
            data['server'] = data['server'][:100]
        try:
            existing = (
                ServerHealth.objects.filter(
                    date=sync_date,
                    node_name=data['node_name'],
                    server=data['server'],
                )
                .order_by('-id')
                .first()
            )
            if existing:
                for field, val in data.items():
                    setattr(existing, field, val)
                existing.save()
                synced.append(existing)
            else:
                record = ServerHealth.objects.create(date=sync_date, **data)
                synced.append(record)
        except Exception as exc:
            logger.error(f"Error saving Prometheus health record for {data.get('server')}: {exc}")
            errors.append(f"{data.get('server')}: {exc}")

    # Check for node reboots / outage gaps in Prometheus and auto-log direct 24/7 incidents
    try:
        new_incidents = scan_and_ingest_prometheus_outages(prometheus_url=effective_url)
        if new_incidents:
            logger.info(f"Auto-logged {len(new_incidents)} Prometheus node outage incident(s): {', '.join(i.ticket for i in new_incidents)}")
    except Exception as exc:
        logger.warning(f"Error during Prometheus outage scan: {exc}")

    return synced, errors


def _infer_node_database(text):
    low = (text or '').lower()
    if any(k in low for k in ('oracle', 'nmsinfra', 'nmsebs', 'ebs', 'olkvm')):
        return 'Oracle'
    if any(k in low for k in ('postgres', 'pg', 'ccis', 'odk')):
        return 'PostgreSQL'
    if any(k in low for k in ('mssql', 'sqlserver', 'pentana', 'mkinsight')):
        return 'MS SQL Server'
    return 'MySQL'


def discover_proxmox_nodes(prometheus_url=None, pve_instance=PROD_PROXMOX_INSTANCE, is_dr=False, is_hq=False):
    """
    Dynamically discover all Proxmox cluster nodes for a given pve_exporter instance,
    preserving friendly metadata for known nodes (PROXMOX_NODES / PROXMOX_HQ_NODES / PROXMOX_DR_NODES).
    """
    base_list = PROXMOX_DR_NODES if is_dr else (PROXMOX_HQ_NODES if is_hq else PROXMOX_NODES)
    known_by_pnode = {cfg['pve_node']: dict(cfg) for cfg in base_list}
    discovered = dict(known_by_pnode)
    scope_lbl = 'Proxmox DR' if is_dr else ('Proxmox HQ' if is_hq else 'Proxmox')
    tag_str = 'DR ' if is_dr else ('HQ ' if is_hq else '')

    for metric_name in ('pve_up', 'pve_cpu_usage_ratio'):
        for item in query_prometheus(f'{metric_name}{{job="proxmox",instance="{pve_instance}"}}', prometheus_url=prometheus_url):
            nid = item.get('metric', {}).get('id', '')
            if not nid.startswith('node/'):
                continue
            pnode = nid.split('/', 1)[1]
            if pnode in discovered:
                continue
            discovered[pnode] = {
                'node_name': scope_lbl,
                'server': pnode,
                'pve_node': pnode,
                'instance': pve_instance,
                'hosted_systems': f'Proxmox {tag_str}Cluster Node ({pnode})',
                'database': 'MySQL',
                'is_dr': is_dr,
                'is_hq': is_hq,
            }
    return list(discovered.values())


def discover_node_exporter_nodes(prometheus_url=None, exclude_servers=None):
    """
    Dynamically discover all node_exporter targets from Prometheus, preserving
    friendly metadata for known OLKVM_NODES and skipping Proxmox hosts/localhost.
    """
    exclude_low = {s.lower().split('.')[0] for s in (exclude_servers or []) if s}
    discovered = {cfg['instance']: dict(cfg) for cfg in OLKVM_NODES}

    for promql in ('node_uname_info', 'node_memory_MemTotal_bytes'):
        for item in query_prometheus(promql, prometheus_url=prometheus_url):
            m = item.get('metric', {})
            inst = m.get('instance', '')
            if not inst or inst in discovered or inst.startswith('localhost:'):
                continue
            nodename = m.get('nodename', '') or inst.split(':')[0]
            if nodename.lower().split('.')[0] in exclude_low:
                continue
            job = m.get('job', 'node')
            is_olkvm = any(k in f'{nodename} {job}'.lower() for k in ('olkvm', 'kvm', 'oracle', 'nmsinfra', 'nmsebs'))
            discovered[inst] = {
                'node_name': 'OLKVM' if is_olkvm else 'Proxmox',
                'server': nodename,
                'instance': inst,
                'nodename': nodename,
                'hosted_systems': f'{nodename} ({job})',
                'database': _infer_node_database(f'{nodename} {job}'),
            }
    return list(discovered.values())


def consolidate_olkvm_incidents():
    """
    Consolidates any duplicate or VM-level infrastructure incident/staging records
    (e.g., nmsinfra and nmsebs having identical or overlapping outage times on OLKVM)
    into a single host node-level incident ('OLKVM').
    """
    from datetime import timedelta
    from django.db.models import Q
    from api.models import IncidentRegister, IncidentStaging, IncidentChangeLog

    vm_indicators = ['nmsinfra', 'nmsebs', 'olkvm']

    def is_olkvm_target(node_str, sys_str):
        n = (node_str or '').lower()
        s = (sys_str or '').lower()
        return any(k in n or k in s for k in vm_indicators)

    # 1. Consolidate IncidentRegister strictly for auto-logged infrastructure alerts
    infra_regs = list(IncidentRegister.objects.filter(
        category='Infrastructure',
        created_by__isnull=True
    ).filter(
        Q(node_name__icontains='olkvm') | Q(node_name__icontains='nmsinfra') | Q(node_name__icontains='nmsebs') |
        Q(system__icontains='olkvm') | Q(system__icontains='nmsinfra') | Q(system__icontains='nmsebs')
    ).order_by('start'))

    processed_regs = set()
    for i, reg in enumerate(infra_regs):
        if reg.id in processed_regs:
            continue
        
        if not is_olkvm_target(reg.node_name, reg.system):
            continue

        # Look for duplicate host outages within 15 minutes tolerance (auto-logged only)
        duplicates = [
            r for r in infra_regs[i+1:]
            if r.id not in processed_regs and 
            r.created_by is None and
            is_olkvm_target(r.node_name, r.system) and
            abs((r.start - reg.start).total_seconds()) <= 900
        ]

        # Normalize the primary record to the host node level
        reg.node_name = 'OLKVM'
        reg.system = 'OLKVM Host Node (Oracle DB & EBS)'
        reg.category = 'Infrastructure'
        reg.database = 'Infrastructure'
        reg.save()
        processed_regs.add(reg.id)

        # Merge duplicate incidents
        for dup in duplicates:
            IncidentStaging.objects.filter(incident_record=dup).update(incident_record=reg)
            IncidentChangeLog.objects.filter(incident=dup).update(incident=reg)
            dup.delete()
            processed_regs.add(dup.id)

    # 2. Consolidate IncidentStaging
    staging_records = list(IncidentStaging.objects.filter(
        Q(category='Infrastructure') | Q(database='Infrastructure') | 
        Q(node_name__icontains='olkvm') | Q(node_name__icontains='nmsinfra') | Q(node_name__icontains='nmsebs') |
        Q(system__icontains='olkvm') | Q(system__icontains='nmsinfra') | Q(system__icontains='nmsebs')
    ).order_by('start'))

    processed_stg = set()
    for i, stg in enumerate(staging_records):
        if stg.id in processed_stg:
            continue

        if not is_olkvm_target(stg.node_name, stg.system):
            continue

        duplicates = [
            s for s in staging_records[i+1:]
            if s.id not in processed_stg and 
            is_olkvm_target(s.node_name, s.system) and
            abs((s.start - stg.start).total_seconds()) <= 900
        ]

        stg.node_name = 'OLKVM'
        stg.system = 'OLKVM Host Node (Oracle DB & EBS)'
        stg.category = 'Infrastructure'
        stg.database = 'Infrastructure'
        stg.save()
        processed_stg.add(stg.id)

        for dup in duplicates:
            if dup.incident_record and not stg.incident_record:
                stg.incident_record = dup.incident_record
                stg.status = dup.status
                stg.save()
            dup.delete()
            processed_stg.add(dup.id)


def scan_and_ingest_prometheus_outages(prometheus_url=None, lookback_hours=120):
    """
    Scans OLKVM and Proxmox node metrics in Prometheus for reboot events and telemetry gaps.
    If an outage occurred outside of a registered maintenance window, it is automatically
    logged directly into IncidentRegister on a 24/7 SLA basis, awaiting SysAdmin assessment.
    Consolidates VM-level telemetry to the host node level (e.g., OLKVM) to avoid duplicate
    alerts when a host goes down.
    """
    import time
    from datetime import datetime, timedelta, timezone as dt_timezone
    from django.utils import timezone
    from django.db.models import Q
    from api.models import IncidentRegister, IncidentStaging, MaintenanceRegister, IncidentChangeLog

    effective_url = prometheus_url or DEFAULT_PROMETHEUS_URL
    now_ts = time.time()
    created_incidents = []

    # Run auto-consolidation of any existing legacy VM records
    try:
        consolidate_olkvm_incidents()
    except Exception as exc:
        logger.warning(f"Error during OLKVM incident consolidation: {exc}")

    # 1. Check OLKVM Nodes (consolidated to single host node: OLKVM)
    seen_olkvm_outages = []
    for cfg in OLKVM_NODES:
        inst = cfg['instance']
        srv = cfg['server']
        short_name = srv.split('.')[0]
        try:
            boot_res = query_prometheus(f'node_boot_time_seconds{{instance="{inst}"}}', prometheus_url=effective_url)
            boot_ts = _extract_scalar(boot_res, 0.0)
            if boot_ts > 0 and (now_ts - boot_ts) < (lookback_hours * 3600):
                range_url = f"{effective_url}/api/v1/query_range"
                params = {
                    'query': f'up{{instance="{inst}"}}',
                    'start': int(boot_ts - 86400),
                    'end': int(boot_ts),
                    'step': 15
                }
                res = requests.get(range_url, params=params, timeout=10).json()
                results = res.get('data', {}).get('result', [])
                if results and results[0].get('values'):
                    pts = results[0]['values']
                    last_pt = pts[-1]
                    last_up_ts = float(last_pt[0])
                    gap_seconds = boot_ts - last_up_ts
                    if gap_seconds >= 120:  # Downtime >= 2 minutes
                        start_dt = datetime.fromtimestamp(last_up_ts, tz=dt_timezone.utc)
                        end_dt = datetime.fromtimestamp(boot_ts, tz=dt_timezone.utc)
                        duration_hrs = round(gap_seconds / 3600.0, 2)
                        
                        # Deduplicate: check if this host outage was already processed during this run or in the database
                        is_duplicate = any(abs((start_dt - seen_s).total_seconds()) <= 900 for seen_s in seen_olkvm_outages)
                        if not is_duplicate:
                            window_start = start_dt - timedelta(minutes=15)
                            window_end = start_dt + timedelta(minutes=15)
                            if IncidentRegister.objects.filter(
                                category='Infrastructure',
                                node_name__in=['OLKVM', 'nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug'],
                                start__range=(window_start, window_end)
                            ).exists() or IncidentStaging.objects.filter(
                                category='Infrastructure',
                                node_name__in=['OLKVM', 'nmsinfra', 'nmsebs', 'nmsinfra.nms.go.ug', 'nmsebs.nms.go.ug'],
                                start__range=(window_start, window_end)
                            ).exists():
                                is_duplicate = True

                        if is_duplicate:
                            logger.info(f"Prometheus telemetry outage detected on {srv} matches existing OLKVM host outage around {start_dt}; deduplicated.")
                            continue

                        seen_olkvm_outages.append(start_dt)

                        target_node = 'OLKVM'
                        target_system = 'OLKVM Host Node (Oracle DB & EBS)'

                        maint = MaintenanceRegister.objects.filter(
                            Q(start__lte=start_dt, end__gte=end_dt) &
                            (Q(database='Infrastructure') | Q(system__icontains='OLKVM') | Q(activity__icontains='OLKVM') |
                             Q(system__icontains=short_name) | Q(activity__icontains=short_name))
                        ).first()

                        mins_down = int((gap_seconds % 3600) // 60)
                        hrs_down = int(gap_seconds // 3600)
                        human_dur = f"{hrs_down}h {mins_down}m" if hrs_down > 0 else f"{mins_down}m"
                        root_cause = (
                            f"PROMETHEUS AUTO-DETECTED: Host power outage / abrupt reboot on OLKVM host node. "
                            f"Host node lost telemetry at {start_dt.astimezone().strftime('%I:%M:%S %p')} and booted back up at {end_dt.astimezone().strftime('%I:%M:%S %p')} ({human_dur} downtime). "
                            f"Telemetry verified via {srv}."
                        )
                        
                        if maint:
                            IncidentStaging.objects.get_or_create(
                                category='Infrastructure',
                                node_name=target_node,
                                start=start_dt,
                                defaults={
                                    'database': 'Infrastructure',
                                    'system': target_system,
                                    'end': end_dt,
                                    'duration_hrs': duration_hrs,
                                    'root_cause': f"AUTO-LOGGED: Outage occurred within scheduled Maintenance Window ({maint.change_id}).",
                                    'status': 'Promoted to Maintenance',
                                    'maintenance_record': maint,
                                    'processed_at': timezone.now()
                                }
                            )
                        else:
                            is_intermittent = (duration_hrs < 0.25)
                            rc_text = root_cause
                            if is_intermittent and not rc_text.startswith("[POTENTIAL NETWORK INTERMITTENCE"):
                                rc_text = f"[POTENTIAL NETWORK INTERMITTENCE (< 15m)] {root_cause}"
                            staging_obj, created = IncidentStaging.objects.update_or_create(
                                category='Infrastructure',
                                node_name=target_node,
                                start=start_dt,
                                defaults={
                                    'database': 'Infrastructure',
                                    'system': target_system,
                                    'end': end_dt,
                                    'duration_hrs': duration_hrs,
                                    'root_cause': rc_text,
                                    'status': 'Awaiting Review',
                                    'incident_record': None,
                                    'maintenance_record': None,
                                    'processed_at': None
                                }
                            )
                            if created:
                                created_incidents.append(staging_obj)
        except Exception as e:
            logger.warning(f"Error checking Prometheus outage for {srv}: {e}")

    # 2. Check Proxmox Nodes (Prod + HQ + DR)
    for cfg in (PROXMOX_NODES + PROXMOX_HQ_NODES + PROXMOX_DR_NODES):
        pnode = cfg['pve_node']
        p_inst = cfg.get('instance', PROD_PROXMOX_INSTANCE)
        try:
            up_res = query_prometheus(f'pve_node_uptime{{id="node/{pnode}",instance="{p_inst}"}}', prometheus_url=effective_url)
            uptime_sec = _extract_scalar(up_res, 0.0)
            if 0 < uptime_sec < (lookback_hours * 3600):
                boot_ts = now_ts - uptime_sec
                range_url = f"{effective_url}/api/v1/query_range"
                params = {
                    'query': f'pve_up{{id="node/{pnode}",instance="{p_inst}"}}',
                    'start': int(boot_ts - 86400),
                    'end': int(boot_ts),
                    'step': 30
                }
                res = requests.get(range_url, params=params, timeout=10).json()
                results = res.get('data', {}).get('result', [])
                if results and results[0].get('values'):
                    pts = results[0]['values']
                    last_pt = pts[-1]
                    last_up_ts = float(last_pt[0])
                    gap_seconds = boot_ts - last_up_ts
                    if gap_seconds >= 120:
                        start_dt = datetime.fromtimestamp(last_up_ts, tz=dt_timezone.utc)
                        end_dt = datetime.fromtimestamp(boot_ts, tz=dt_timezone.utc)
                        duration_hrs = round(gap_seconds / 3600.0, 2)
                        
                        window_start = start_dt - timedelta(minutes=15)
                        window_end = start_dt + timedelta(minutes=15)
                        if not IncidentRegister.objects.filter(category='Infrastructure', node_name=pnode, start__range=(window_start, window_end)).exists() and not IncidentStaging.objects.filter(category='Infrastructure', node_name=pnode, start__range=(window_start, window_end)).exists():
                            maint = MaintenanceRegister.objects.filter(
                                Q(start__lte=start_dt, end__gte=end_dt) &
                                (Q(database='Infrastructure') | Q(system__icontains=pnode) | Q(activity__icontains=pnode))
                            ).first()

                            mins_down = int((gap_seconds % 3600) // 60)
                            hrs_down = int(gap_seconds // 3600)
                            human_dur = f"{hrs_down}h {mins_down}m" if hrs_down > 0 else f"{mins_down}m"
                            root_cause = (
                                f"PROMETHEUS AUTO-DETECTED: Proxmox node reboot / power outage. "
                                f"Node lost telemetry at {start_dt.astimezone().strftime('%I:%M:%S %p')} and rebooted at {end_dt.astimezone().strftime('%I:%M:%S %p')} ({human_dur} downtime)."
                            )
                            
                            if maint:
                                IncidentStaging.objects.get_or_create(
                                    category='Infrastructure',
                                    node_name=pnode,
                                    start=start_dt,
                                    defaults={
                                        'database': 'Infrastructure',
                                        'system': f"Proxmox Hypervisor ({pnode})",
                                        'end': end_dt,
                                        'duration_hrs': duration_hrs,
                                        'root_cause': f"AUTO-LOGGED: Outage occurred within scheduled Maintenance Window ({maint.change_id}).",
                                        'status': 'Promoted to Maintenance',
                                        'maintenance_record': maint,
                                        'processed_at': timezone.now()
                                    }
                                )
                            else:
                                is_intermittent = (duration_hrs < 0.25)
                                rc_text = root_cause
                                if is_intermittent and not rc_text.startswith("[POTENTIAL NETWORK INTERMITTENCE"):
                                    rc_text = f"[POTENTIAL NETWORK INTERMITTENCE (< 15m)] {root_cause}"
                                staging_obj, created = IncidentStaging.objects.update_or_create(
                                    category='Infrastructure',
                                    node_name=pnode,
                                    start=start_dt,
                                    defaults={
                                        'database': 'Infrastructure',
                                        'system': f"Proxmox Hypervisor ({pnode})",
                                        'end': end_dt,
                                        'duration_hrs': duration_hrs,
                                        'root_cause': rc_text,
                                        'status': 'Awaiting Review',
                                        'incident_record': None,
                                        'maintenance_record': None,
                                        'processed_at': None
                                    }
                                )
                                if created:
                                    created_incidents.append(staging_obj)
        except Exception as e:
            logger.warning(f"Error checking Prometheus outage for {pnode}: {e}")

    # Dispatch at most ONE consolidated alert for significant (>= 15m) new outages
    significant_outages = [inc for inc in created_incidents if float(inc.duration_hrs or 0) >= 0.25]
    if significant_outages:
        try:
            from api.alerts import dispatch_alert_async
            if len(significant_outages) == 1:
                inc = significant_outages[0]
                node_lbl = inc.node_name or inc.system or 'Infrastructure Node'
                dispatch_alert_async(
                    title=f"Node Outage Detected: {node_lbl}",
                    details=f"{inc.root_cause}\nDuration: {inc.duration_hrs} hrs (staged for review).",
                    severity="Critical",
                    target=node_lbl,
                    action_url="/incidents/staging/",
                    dedup_key=f"prom_outage:{node_lbl}".lower(),
                )
            else:
                nodes_list = ", ".join(sorted({inc.node_name or inc.system or 'Node' for inc in significant_outages}))
                summary_lines = [f"- {inc.node_name or inc.system}: {inc.duration_hrs}h" for inc in significant_outages[:6]]
                dispatch_alert_async(
                    title=f"Multiple Node Outages Detected ({len(significant_outages)} nodes)",
                    details="Prometheus detected sustained outages (>= 15m):\n" + "\n".join(summary_lines),
                    severity="Critical",
                    target=nodes_list[:120],
                    action_url="/incidents/staging/",
                    dedup_key=f"prom_outage_batch:{timezone.now().strftime('%Y%m%d%H')}",
                )
        except Exception as exc:
            logger.warning(f"Error dispatching Prometheus outage alert: {exc}")

    return created_incidents
