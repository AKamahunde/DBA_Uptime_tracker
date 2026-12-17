# DIMS User Guide
**Database & Infrastructure Monitoring System — Complete Operational Manual**

**DIMS** is the central operations, availability, and capacity portal for monitoring:
- **Databases:** Oracle ERP (`nmsinfra` / `nmsebs`), MySQL (`nickledbnew` → `nickledbdr`), PostgreSQL / PostGIS (`ccisprod_db` — CCIS / ODK-X), and MS SQL Server (`Pentana` / MKInsight).
- **Infrastructure:** Oracle Linux KVM (`OLKVM`), Proxmox VE (`Proxmox`, `Proxmox HQ`, `Proxmox DR`), Ceph storage clusters (`Ceph HQ`, `Ceph DR`), and hosted Guest VMs.

---

## Table of Contents
1. [Signing In & User Roles](#1-signing-in--user-roles)
2. [Navigation & Workspace Switcher](#2-navigation--workspace-switcher)
3. [Database Operations Dashboard](#3-database-operations-dashboard)
4. [Node Infrastructure Dashboard](#4-node-infrastructure-dashboard)
5. [Incidents](#5-incidents)
6. [Incident Staging (Automated Triage)](#6-incident-staging-automated-triage)
7. [Maintenance Windows](#7-maintenance-windows)
8. [Replication Monitor](#8-replication-monitor)
9. [Backup & Recovery](#9-backup--recovery)
10. [Server Health](#10-server-health)
11. [Capacity Planning](#11-capacity-planning)
12. [Administration & Configuration](#12-administration--configuration)
13. [Common Questions & Troubleshooting](#13-common-questions--troubleshooting)

---

## 1. Signing In & User Roles

1. Open DIMS in your browser and enter your **Username** and **Password** on the Sign In screen.
2. If your account is flagged for a first-time reset, DIMS will prompt you to set a new password before opening the workspace.
3. Your role determines which sections appear in the left sidebar and what actions you can take:

| Role / Team | Dashboards | Operations | Monitoring |
|---|---|---|---|
| **Database Operations (DBA)** | Database Operations Dashboard | Database Incidents, Database Staging, Database Maintenance | Replication, Backups, Server Health (DB), Database Capacity |
| **System Administration (SysAdmin)** | Redirected directly to operational pages (0 dashboard access) | Infrastructure Incidents, Infrastructure Staging triage, Infrastructure Maintenance | Server Health (`Nodes` & `Guest VMs`), Infrastructure Capacity |
| **Administrators / Management** | Both Database Operations & Node Infrastructure Dashboards | Full access across Database & Infrastructure | Full access + SLA Config, Holidays, Django Admin |

> **Note:** If a menu item or tab is hidden, your account does not hold the permission for that domain. Ask an administrator to update your permissions in Django Admin.

---

## 2. Navigation & Workspace Switcher

- **Left Sidebar:** Organized into **Dashboards**, **Operations** (`Incidents`, `Staging`, `Maintenance`), **Monitoring** (`Replication`, `Backups`, `Server Health`, `Capacity`), and **Configuration** (`SLA Config`, `Holidays`). You can collapse/expand the sidebar using the toggle button; DIMS remembers your preference.
- **Workspace Switcher (Top of Dashboard):** Users with access to both dashboards can switch between **Database Operations** and **Node Infrastructure**.
- **Sync / Auto-Refresh Button (Top-Right of Dashboard):** Displays the last telemetry sync timestamp and automatically refreshes every 5 minutes. Click it to pause or resume auto-refresh.
- **Staging Badge:** When automated agents or Prometheus detect new events awaiting review, a numbered badge appears next to **Staging** in the sidebar.

---

## 3. Database Operations Dashboard

The **Database Operations** workspace summarizes SLA compliance, active outages, backup health, and workload performance across all monitored databases.

### 3.1 Filtering by Period & Database
- **Reporting Period:** Switch between monthly periods (e.g., *Current Month*, *Previous Month*) or choose a **Custom Date Range** (`Start Date` – `End Date`).
- **Database Scope:** View **All Databases** together, or select a specific engine (**Oracle**, **MySQL**, **PostgreSQL**, **MS SQL Server**) to focus the cards, charts, and detail table on that database. Use **`← All Databases`** to return to the fleet view.

### 3.2 Reading the Cards & Charts
- **SLA Availability & Target Hours:** Shows overall availability %, configured monthly target hours (after subtracting Uganda public holidays and non-operating hours), and total unplanned downtime.
- **Trend Charts:** Toggle between **Availability %**, **Backup Success**, and **Downtime** to inspect day-by-day or monthly trends.
- **Connection Pool & Performance Cards:** When viewing a database (such as MySQL or PostgreSQL), inspect active vs. max connections (`Connections / Max`), slow queries, and operational status (`Healthy`, `Warning`, `Critical`).
- **Database Summary Table:** Lists each database with Availability (`Meets SLA` / `Below SLA`), Planned Downtime, Unplanned Downtime, Total Incidents, Mean Time to Recovery (`MTTR`), Backup Success %, Restore Success %, Replication status, and Connections.

### 3.3 Attention / Alert Panel
- Any active warnings or critical issues (failed backups, replication lag, high disk/CPU, or open incidents) appear in the **Attention Required** banner.
- **Click any alert row** to open the **Alert Details** popup showing the full description, recommended check, and quick links to the relevant page.

### 3.4 Exporting Reports
- Click **Export PDF Report** to preview/print an executive SLA report for the selected period and database, or **Export Excel** to download a spreadsheet summary.

---

## 4. Node Infrastructure Dashboard

The **Node Infrastructure** workspace tracks physical hypervisors, Ceph storage clusters, and guest virtual machines.

### 4.1 Host Clusters & Cluster Drilldown
- The **Host Clusters** table shows consolidated health for **OLKVM**, **Proxmox**, **Proxmox HQ**, **Proxmox DR**, and **Ceph** clusters (`Uptime SLA`, `CPU`, `RAM`, `Node Storage`, `24h Growth`, `Storage Runway`, and `Status`).
  - **Note on OLKVM Storage:** OLKVM storage totals reflect only OLKVM's local XFS/LVM disks; the external `/nmsddbkp` NFS backup appliance is intentionally excluded from host capacity totals and status alerts.
- **Drill down into Member Hosts:** Click any **cluster row** (for example, `OLKVM` or `Proxmox HQ`) to scope the dashboard to that cluster's physical member nodes (such as `nmsinfra` and `nmsebs`, or `nmspvehq1` and `nmspvehq2`).

### 4.2 Guest VMs Tab & Single-VM Drilldown
Switch to the **Guest VMs** tab in the inventory card to inspect all virtual machines:
1. **Search:** Type a VM name, VMID, parent host, cluster, workload role, or status in the search box to filter instantly.
2. **Status Chips:** Click **All**, **Critical / Warning**, or **Powered Off** to filter by state.
3. **Sort:** Click any sortable column header (**Virtual Machine**, **Uptime SLA**, **CPU Util**, **Memory (RAM)**, **OS Disk**) to sort ascending/descending.
4. **Click a VM Row to Drill Down:** Clicking any VM opens the **VM Detail Modal** showing:
   - VM name, VMID, host node, cluster, role, and live status
   - **Uptime SLA**, unplanned downtime hours, and incident count
   - **CPU Utilization** and assigned `vCPU` cores
   - **Memory (RAM)** used vs. total GB
   - **OS Disk** usage % and used/total GB (enriched with inside-OS agent data where available)
   - Telemetry source, last sync date, workload DB, and **Server Health History** button (opens Server Health pre-filtered to that VM).

### 4.3 Exporting Infrastructure Reports
- Use **Export PDF Report** or **Export Excel** from the top-right actions to generate node/cluster infrastructure SLA reports.

---

## 5. Incidents

Use **Operations → Incidents** to track unplanned outages and service disruptions.

### 5.1 Viewing & Filtering
- Switch between **All**, **Database**, and **Infrastructure** tabs (based on your permissions).
- Filter by target database/node and date range, or inspect KPIs at the top (Active Outages, Resolved Count, Total Downtime).

### 5.2 Logging a New Incident
1. Click **+ New Incident**.
2. Choose **Category** (`Database` or `Infrastructure`) — if your role is restricted to one domain, this is pre-selected.
3. Fill in the **Database / Target Node**, **System**, **Start** and **End** timestamps (leave **End** blank if still ongoing), **Severity**, **Status** (`Open`, `In Progress`, `Resolved`), and **Root Cause**.
4. Save. DIMS automatically generates a unique ticket ID and computes SLA operational downtime (respecting business hours & public holidays for Database incidents, and 24/7 for Infrastructure).

### 5.3 Editing, Reclassifying & Deleting
- Open the **`⋮` Action Menu** on any row:
  - **Details:** View full timeline and change log history.
  - **Edit:** Available anytime to users with `change` permission for that domain, or to the creator within **5 minutes** of creation.
  - **Reclassify as Maintenance:** Converts an unplanned incident into a planned maintenance record so it no longer penalizes SLA availability.
  - **Delete:** Available to administrators or users with `delete` permission for that domain (or creator within 5 minutes).

---

## 6. Incident Staging (Automated Triage)

**Operations → Staging** holds outages automatically detected by Prometheus node scans or database log/uptime agents before they affect SLA numbers.

For each staged alert (`Awaiting Review`), review the outage window, elapsed duration, and staged log snippet, then choose one action:
1. **Log Incident:** Opens the pre-filled Incident form to confirm and promote the event as an unplanned incident.
2. **Log Maintenance:** Opens the pre-filled Maintenance form to record the event as planned maintenance (for example, a scheduled VM/host reboot).
3. **Dismiss Alert:** Removes false positives or test alerts from the staging queue.

---

## 7. Maintenance Windows

Use **Operations → Maintenance** to record planned patches, upgrades, restarts, and configuration changes.

1. Filter by **Database** or **Infrastructure** tab, target system, or date range.
2. Click **+ New Maintenance** to log a window:
   - Enter **Date**, **Category**, **Database / Target**, **System**, **Activity**, **Start/End**, **Risk**, **Rollback Plan**, **Approved By**, and **Status** (`Scheduled`, `In Progress`, `Completed`, `Failed`).
3. Use the **`⋮` Action Menu** to view details, inspect the **Maintenance Change Log**, edit, or delete.
4. *(For automated outages that happened inside an already-registered Maintenance window, DIMS automatically links them to Maintenance instead of penalizing SLA.)*

---

## 8. Replication Monitor

**Monitoring → Replication** tracks live MySQL replication from Primary (`nickledbnew`) to DR (`nickledbdr`):
- **Master / Replica:** Source and target hosts.
- **IO Thread & SQL Thread:** Both should read **`Yes`**.
- **Seconds Behind:** Replication lag in seconds (`0` is ideal).
- **Status:** **`Healthy`** when threads are running normally; **`Failed`** when a thread stops or lag exceeds threshold (triggering an alert).

---

## 9. Backup & Recovery

**Monitoring → Backups** tracks automated and manual backups across **Oracle (RMAN)**, **MySQL (`nickledbnew`)**, **PostgreSQL (`ccisprod_db`)**, and **MS SQL Server (`Pentana`)**.

### 9.1 Reading the Backup Table
- **Type:** `Backup` or `Restore` test.
- **Method:** `Full` or `Incremental`, plus `Compressed` indicator.
- **Backup File / Reference & Duration:** Archive filename/path and runtime in minutes.
- **Outcome:** `SUCCESS` or `FAILED`.
- **Verified:** `YES` when post-backup integrity checks (gzip/tar EOF, SHA256 checksums, `pg_restore`, or RMAN verify) passed.

### 9.2 Inspecting Backup Failures (Click-to-Drilldown)
- Whenever a row shows **`FAILED`** in the **Outcome** column, **click the `FAILED` badge or the red error snippet underneath it**.
- The **Backup Failure Details** popup opens with:
  - Full, untruncated error message (`Error Cause / Failure Reason`)
  - Exact timestamp, duration, backup file reference, and storage path
  - **Copy Error** button for pasting into tickets or troubleshooting logs.

---

## 10. Server Health

**Monitoring → Server Health** stores daily and live hardware telemetry.

- **Nodes Tab:** Physical hypervisors (`nmsinfra`, `nmsebs`, `pvenode1`–`3`, `nmspvehq1`–`2`, `nmspvedr1`–`2`) and Ceph clusters (`Ceph HQ`, `Ceph DR`).
- **Guest VMs Tab:** Individual virtual machines (`NickleDB`, `ccis-vm`, `ODKX`, `Pentana`, etc.).
- **Columns:** Uptime %, CPU %, Memory (used / total GB), and **Disk 1 / Disk 2 / Disk 3** (showing %, used/total GB, and hover tooltip for mountpoint/pool type).
- **Sync Prometheus:** Authorized users on the **Nodes** tab can click **Sync Prometheus** to pull fresh metrics immediately instead of waiting for the 5-minute cron.

---

## 11. Capacity Planning

**Monitoring → Capacity** tracks storage consumption and growth headroom over time:
- **Database Tab:** Monthly database data size (GB), available capacity (GB), disk utilization %, largest table, and month-over-month growth.
- **Infrastructure Tab:** Node and cluster disk capacity, 24h growth deltas, and projected exhaustion runway.
- **Exports:** Download **Export PDF Report** or **Export Excel Summary** from the top-right toolbar.

---

## 12. Administration & Configuration

- **SLA Configurations:** Define monthly target uptime hours and SLA % thresholds per database.
- **Public Holidays:** Maintain Uganda public holidays so Database operational-hours SLA calculations exclude non-working holiday hours accurately.
- **Django Admin (`/admin/`):**
  - Manage user accounts and group memberships.
  - The **`System Administration`** group holds the standard 13 Infrastructure permissions (`view/add/change` for Infrastructure Server Health, Incidents, Maintenance, Staging view/change, and Capacity view/add) with **0** dashboard permissions.
  - All model permissions are split cleanly by domain (**Database** vs. **Infrastructure**) so each team only sees what applies to them.

---

## 13. Common Questions & Troubleshooting

- **I don't see a sidebar menu or tab (e.g., Database Dashboard or Staging).**  
  Your account lacks the `view_*` permission for that domain (`view_databasedashboard`, `view_infrastructuredashboard`, `view_databaseincident`, `view_infrastructureincident`, etc.). Ask an admin to grant it in Django Admin.
- **Why can't I edit an incident or maintenance record I created earlier?**  
  Creators without `change_*` permission can only edit or delete their own records within **5 minutes** of creation. Users with `change_*` permission for that domain (or admins) can edit anytime.
- **Why does an Infrastructure alert show `< 15m` or `[POTENTIAL NETWORK INTERMITTENCE]` in Staging?**  
  Short telemetry drops under 15 minutes are flagged as potential network intermittence so you can verify before promoting them as outages (and they do not page/bombard alert channels).
- **Why did a Proxmox VM show `Provisioned` for OS Disk earlier?**  
  Proxmox's hypervisor exporter only reports allocated virtual disk size. For VMs with OS/DB agents (such as `NickleDB` / `nickledbnew` and `ODKX` / `ccis-vm`), DIMS automatically enriches the VM row and popup with inside-OS disk usage.
- **A backup shows `FAILED` — where do I see why?**  
  Click the red **`FAILED`** badge or error text in the **Outcome** column on **Monitoring → Backups** to view and copy the full failure reason.
