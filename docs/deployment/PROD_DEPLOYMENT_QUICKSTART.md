# DIMS Production Deployment Guide (Quick & Clear Runbook)

This is the step-by-step guide to deploy **DIMS (Database & Infrastructure Monitoring System)** from `nms360` (`192.168.35.38`) onto the dedicated production servers.

> **Important:** Keep **`nms360` (`/opt/Uptime_tracker` on `main`, port `90`)** untouched as your live fallback until **Step 6 (Cutover)**. All testing stays on `/opt/Uptime_tracker_test` (`uptime_tracker_test`, port `91`).

---

## Servers at a Glance

| Role | Hostname / IP | Port(s) | What Runs Here |
|---|---|---|---|
| **App Server** | `Nickel App` (`192.168.35.49`) | `80` / `443` | Nginx + Gunicorn + Django (`DIMS`) + Cron |
| **Database Server** | `Nickel DB` (`192.168.35.46`) | `3306` | MySQL 8.0 (`dba_tracker`) |
| **Legacy / Fallback** | `nms360` (`192.168.35.38`) | `90` | Frozen v1 (`main`) — keep running until cutover |
| **Prometheus** | `grafana.nms.go.ug` | `9090` | Metrics source for OLKVM, Proxmox & Ceph |

---

## Before You Start (On GitHub / Your PC)

Make sure `main` has the release code before deploying to Production (or deploy directly from `feature/infrastructure-prometheus` if `main` is still frozen):

```bash
git checkout main
git pull origin main
git merge --no-ff feature/infrastructure-prometheus
git push origin main
```

---

## Step 1 — Set Up the Database Server (`192.168.35.46`)

Run all commands in Step 1 on **`192.168.35.46`**.

1. **Install MySQL 8.0+ and firewall:**
   ```bash
   sudo apt update && sudo apt install -y mysql-server ufw
   sudo systemctl enable --now mysql
   ```

2. **Enable remote access, UTF-8, and stored functions** in `/etc/mysql/mysql.conf.d/mysqld.cnf`:
   ```ini
   [mysqld]
   bind-address = 0.0.0.0
   port = 3306
   character-set-server = utf8mb4
   collation-server = utf8mb4_unicode_ci
   log_bin_trust_function_creators = 1
   max_connections = 200
   ```
   Restart MySQL:
   ```bash
   sudo systemctl restart mysql
   ```

3. **Create the database and users** (`sudo mysql`):
   ```sql
   CREATE DATABASE IF NOT EXISTS dba_tracker
     CHARACTER SET utf8mb4
     COLLATE utf8mb4_unicode_ci;

   -- App user (only from Nickel App)
   CREATE USER IF NOT EXISTS 'dbtrac_app'@'192.168.35.49' IDENTIFIED BY '<APP_DB_PASSWORD>';
   GRANT ALL PRIVILEGES ON dba_tracker.* TO 'dbtrac_app'@'192.168.35.49' WITH GRANT OPTION;

   -- Read-only Excel / ODBC user (must exist BEFORE restoring views)
   CREATE USER IF NOT EXISTS 'excel_user'@'%' IDENTIFIED BY '<EXCEL_DB_PASSWORD>';
   GRANT SELECT, SHOW VIEW ON dba_tracker.* TO 'excel_user'@'%';

   FLUSH PRIVILEGES;
   ```

4. **Allow MySQL through the firewall** (only from App Server):
   ```bash
   sudo ufw allow from 192.168.35.49 to any port 3306 proto tcp
   sudo ufw allow 22/tcp
   sudo ufw --force enable
   ```

---

## Step 2 — Set Up the App Server (`192.168.35.49`)

Run all commands in Step 2 on **`192.168.35.49`**.

1. **Install Python 3.12, Nginx, and build tools:**
   ```bash
   sudo apt update
   sudo apt install -y python3.12 python3.12-venv python3-dev pkg-config default-libmysqlclient-dev build-essential git nginx curl
   ```

2. **Verify network reachability to DB and Prometheus:**
   ```bash
   nc -zv 192.168.35.46 3306
   curl -s "http://grafana.nms.go.ug:9090/api/v1/query?query=up" | head -c 200
   ```

3. **Clone the repository and install Python dependencies:**
   ```bash
   sudo mkdir -p /opt/Uptime_tracker
   sudo chown -R $USER:$USER /opt/Uptime_tracker
   git clone -b main https://github.com/AKamahunde/DBA_Uptime_tracker.git /opt/Uptime_tracker

   cd /opt/Uptime_tracker/backend
   python3.12 -m venv venv
   ./venv/bin/pip install --upgrade pip
   ./venv/bin/pip install -r requirements.txt
   ```

4. **Create `/opt/Uptime_tracker/backend/.env`:**
   ```ini
   DEBUG=False
   SECRET_KEY=<PASTE_50_CHAR_RANDOM_SECRET_KEY>
   ALLOWED_HOSTS=dbtrac.nms.go.ug,192.168.35.49,localhost,127.0.0.1

   DB_NAME=dba_tracker
   DB_USER=dbtrac_app
   DB_PASSWORD=<APP_DB_PASSWORD>
   DB_HOST=192.168.35.46
   DB_PORT=3306

   REPLICATION_API_KEY=uptimetracker_api_9f2c1d8e45x9
   PROMETHEUS_URL=http://grafana.nms.go.ug:9090
   DBTRAC_WEB_URL=http://dbtrac.nms.go.ug
   ```
   *(Generate a `SECRET_KEY` with: `./venv/bin/python -c "import secrets; print(secrets.token_urlsafe(50))"`)*.

---

## Step 3 — Copy Data & Upgrade Schema

1. **Dump `dba_tracker` from `nms360` (`192.168.35.38`)** and copy to `Nickel DB` (`192.168.35.46`):
   ```bash
   # On nms360 (192.168.35.38)
   sudo mysqldump --single-transaction --routines --triggers --events dba_tracker > /tmp/dba_tracker_preseed.sql
   scp /tmp/dba_tracker_preseed.sql <user>@192.168.35.46:/tmp/dba_tracker_preseed.sql
   ```

2. **Restore onto `Nickel DB` (`192.168.35.46`):**
   ```bash
   sudo mysql dba_tracker < /tmp/dba_tracker_preseed.sql
   ```

3. **Run Django migrations, RBAC sync, and static files on `Nickel App` (`192.168.35.49`):**
   ```bash
   cd /opt/Uptime_tracker/backend
   ./venv/bin/python manage.py migrate --noinput
   ./venv/bin/python manage.py setup_sysadmin_group
   ./venv/bin/python manage.py collectstatic --noinput
   ./venv/bin/python manage.py check --deploy
   ```

   > **If `migrate` stops with `Duplicate column` (e.g. `0019_serverhealth_node_and_3disks`)** because the dump came from an older untracked migration history, mark just that migration applied and continue:
   > ```bash
   > ./venv/bin/python manage.py migrate api 0019 --fake
   > ./venv/bin/python manage.py migrate --noinput
   > ./venv/bin/python manage.py setup_sysadmin_group
   > ```

4. **Apply SQL views on `Nickel DB` (`192.168.35.46`):**
   ```bash
   # From Nickel App (192.168.35.49):
   scp /opt/Uptime_tracker/create_views_and_permissions.sql <user>@192.168.35.46:/tmp/

   # On Nickel DB (192.168.35.46):
   sudo mysql dba_tracker < /tmp/create_views_and_permissions.sql
   ```

5. **Allow Nginx to read static files (`192.168.35.49`):**
   ```bash
   chmod 755 /opt /opt/Uptime_tracker /opt/Uptime_tracker/backend
   chmod -R a+rX /opt/Uptime_tracker/backend/staticfiles
   ```

---

## Step 4 — Start Gunicorn & Nginx (`192.168.35.49`)

1. **Create `/etc/systemd/system/uptime_tracker.service`:**
   ```ini
   [Unit]
   Description=DIMS Production Gunicorn Service
   After=network.target

   [Service]
   User=atimadmin
   Group=www-data
   WorkingDirectory=/opt/Uptime_tracker/backend
   EnvironmentFile=/opt/Uptime_tracker/backend/.env
   ExecStart=/opt/Uptime_tracker/backend/venv/bin/gunicorn \
     --workers 4 \
     --timeout 120 \
     --bind unix:/run/uptime_tracker/gunicorn.sock \
     dba_tracker.wsgi:application
   RuntimeDirectory=uptime_tracker
   Restart=always

   [Install]
   WantedBy=multi-user.target
   ```
   Enable and start:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now uptime_tracker
   sudo systemctl status uptime_tracker
   ```

2. **Configure Nginx** (`/etc/nginx/sites-available/dbtrac`) using `docs/deployment/nginx.conf`, link it, test, and reload:
   ```bash
   sudo ln -s /etc/nginx/sites-available/dbtrac /etc/nginx/sites-enabled/dbtrac
   sudo nginx -t
   sudo systemctl reload nginx
   ```

3. **Open HTTP/HTTPS firewall ports:**
   ```bash
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw allow 22/tcp
   sudo ufw --force enable
   ```

---

## Step 5 — Set Up Background Cron Jobs (`192.168.35.49`)

Open crontab (`crontab -e`) and add:

```cron
# Refresh Prometheus nodes, VMs, Ceph & outage scans every 5 minutes
*/5 * * * * cd /opt/Uptime_tracker/backend && ./venv/bin/python manage.py sync_prometheus_nodes >> /var/log/dims_prom_sync.log 2>&1

# System maintenance & alerts every 15 minutes
*/15 * * * * cd /opt/Uptime_tracker/backend && ./venv/bin/python manage.py run_system_maintenance >> /var/log/dims_maintenance.log 2>&1
```

---

## Step 6 — Cutover & Verify

1. **Test before changing DNS:** Open `http://192.168.35.49/login/` in your browser and verify login, Database Dashboard, Infrastructure Dashboard (OLKVM, Proxmox, Proxmox HQ, Proxmox DR, Ceph), and Admin permissions.
2. **Switch DNS:** Point `dbtrac.nms.go.ug` (`A` record) to `192.168.35.49`.
3. **Final data sync during cutover window:** Briefly stop `uptime_tracker` on old `nms360`, take one final `mysqldump`, restore onto `192.168.35.46`, run `migrate --noinput && setup_sysadmin_group`, and restart `uptime_tracker` on `192.168.35.49`.
4. **Update agents** (or wait for cutover) so agents post to `http://dbtrac.nms.go.ug/api/...`.

### Emergency Rollback
If anything breaks during cutover:
1. Point `dbtrac.nms.go.ug` DNS back to `192.168.35.38`.
2. On `nms360` (`192.168.35.38`), run `sudo systemctl start uptime_tracker`.

---

## Ongoing Updates (After Go-Live)

Whenever deploying a new release to `192.168.35.49`:

```bash
cd /opt/Uptime_tracker
git pull origin main
cd backend
./venv/bin/pip install -r requirements.txt
./venv/bin/python manage.py migrate --noinput
./venv/bin/python manage.py setup_sysadmin_group
./venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart uptime_tracker
```

> For full firewall matrices, MySQL/Nginx config templates, and per-agent sparse-checkout instructions, see [PRODUCTION_DEPLOYMENT_GUIDE.md](./PRODUCTION_DEPLOYMENT_GUIDE.md).
