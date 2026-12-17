# DIMS User Guide
**Database & Infrastructure Monitoring System**

This guide explains how to use **DIMS** day-to-day for monitoring database availability, server/VM health, backups, incidents, maintenance windows, and capacity.

---

## 1. Logging In & Access Roles

1. Open DIMS in your browser and sign in with your assigned username and password.
2. What you see in the sidebar depends on your role/permissions:
   - **Database Operations (DBA):** Database Dashboard, Database Incidents, Database Maintenance, Replication, Backups, Server Health, and Database Capacity.
   - **System Administration (SysAdmin):** Infrastructure Incidents, Staging triage, Infrastructure Maintenance, Server Health (`Nodes` & `Guest VMs`), and Infrastructure Capacity.
   - **Administrators / Management:** Full access to both **Database Operations** and **Node Infrastructure** dashboards, reports, and SLA configuration.

> If a section is hidden from your sidebar, your account does not have permission for that domain. Contact an administrator to update your group or permissions in Django Admin.

---

## 2. Using the Dashboards

If you have access to both workspaces, use the workspace switcher at the top of the dashboard to toggle between **Database Operations** and **Node Infrastructure**.

### 2.1 Database Operations Dashboard
- **Reporting Period Filter:** Switch between monthly reporting periods or custom date ranges.
- **Database Selector:** View **All Databases** together or filter to **Oracle**, **MySQL**, **PostgreSQL (CCIS)**, or **MS SQL Server (Pentana)**.
- **SLA & Uptime Cards:** Shows live 30-day / monthly availability against configured SLA targets, active outages, and unplanned downtime hours.
- **Attention / Alert Banner:** Click any warning or critical alert row to open the **Alert Details** popup with recommended checks and quick navigation links.
- **Export Reports:** Click **Export PDF Report** or **Export Excel** to download formatted executive SLA reports.

### 2.2 Node Infrastructure Dashboard
- **Host Clusters Table:** Shows consolidated health for **OLKVM**, **Proxmox**, **Proxmox HQ**, **Proxmox DR**, and **Ceph** storage clusters.
  - **Drill down to member hosts:** Click any **cluster row** to inspect its individual physical hosts (e.g. `nmsinfra` & `nmsebs` inside OLKVM, or `pvenode1`–`pvenode3` inside Proxmox).
- **Guest VMs Tab:** Switch to **Guest VMs** to see all monitored virtual machines across clusters.
  - Use the search box to filter by VM name, host, cluster, role, or status.
  - Use the quick filter chips (**All**, **Critical / Warning**, **Powered Off**) or click column headers to sort by Uptime, CPU, RAM, or OS Disk.
  - **Drill down to a single VM:** Click any **VM row** to open its **VM Detail Modal** showing Uptime SLA, CPU cores/usage, RAM, OS disk usage, telemetry source, and a direct **Server Health History** link.

---

## 3. Operations

### 3.1 Incidents
- Use the **Database** and **Infrastructure** tabs to view unplanned outages.
- Click **+ New Incident** to log an incident (select the category, affected database/node, start/end times, severity, and root cause).
- **Editing / Deleting:** Users with `change` / `delete` permissions for that domain can update or remove records anytime; creators can also edit their own newly created record within 5 minutes.
- **Reclassify:** An incident that turned out to be planned work can be reclassified to Maintenance from the row action menu (`⋮`).

### 3.2 Incident Staging
- Automated monitoring agents and Prometheus outage scans place newly detected events into **Incident Staging** with a badge count in the sidebar.
- Open **Staging** to review each alert and either:
  - **Log Incident** (promote to an unplanned incident),
  - **Log Maintenance** (promote to a planned maintenance window), or
  - **Dismiss Alert** (remove false positives).

### 3.3 Maintenance
- Track planned maintenance windows separately from unplanned outages so planned work does not penalize SLA uptime.
- Filter by **Database** or **Infrastructure** tab, click **+ New Maintenance** to schedule or log a window, and use the action menu (`⋮`) to view details, change logs, or edit.

---

## 4. Monitoring

### 4.1 Replication
- Displays MySQL replication status (`IO Thread`, `SQL Thread`, `Seconds Behind Master`, and `Healthy` / `Failed` status) across primary and DR nodes.

### 4.2 Backup & Recovery
- Tracks scheduled **Full** and **Incremental** backups across Oracle (RMAN), MySQL (`nickledbnew`), PostgreSQL (`ccisprod_db`), and MS SQL Server (`Pentana`), including duration, compression, and **Verified** status.
- **Viewing Failure Causes:** Whenever a backup shows **`FAILED`** in the **Outcome** column, **click the `FAILED` badge or error snippet** to open the **Backup Failure Details** popup with the full error message, file reference, storage location, and a **Copy Error** button.

### 4.3 Server Health
- Switch between **Nodes** (physical hypervisors & Ceph clusters) and **Guest VMs**.
- Use the **VM / Node** and **Date** filters to inspect historical daily CPU, RAM, and disk metrics.
- Authorized users can click **Sync Prometheus** on the **Nodes** tab to pull fresh metrics on demand.

### 4.4 Capacity
- Switch between **Database** and **Infrastructure** capacity views to track database size growth, available disk headroom, and projected storage runway.
- Export PDF or Excel capacity summaries from the top-right action bar.

---

## 5. Administration & Configuration

Authorized administrators can manage:
- **SLA Configurations:** Monthly target uptime hours and SLA percentages per database.
- **Public Holidays:** Uganda public holidays used in operational-hours SLA calculations.
- **Django Admin (`/admin/`):**
  - Manage user accounts and group memberships (e.g., **System Administration**).
  - Assign domain-specific **Database** or **Infrastructure** permissions (`view`, `add`, `change`, `delete`) cleanly per team.
