# MediStock: Cloud-Based Medical Inventory Management and Automated Stock Monitoring System

A full-stack hospital pharmacy inventory platform built with **Python/Flask**, **Boto3**, **HTML5/CSS3/JavaScript**, and **AWS cloud services** (**Amazon DynamoDB**, **Amazon SNS**, **AWS IAM Roles & Instance Profiles**, and **Amazon EC2**).

---

## 1. Project Overview

**MediStock** centralizes hospital and clinic medicine inventory records, monitors stock thresholds and batch expiry dates in real time, enforces role-based staff access, records complete audit trails of stock movements, and automatically sends alerts when critical restocking or expiry conditions occur.

It runs cleanly in two cleanly separated modes:
- **Local Demo Mode (default when AWS tables are not configured):** Persists all records in `instance/demo_data.json` with realistic sample data and simulates Amazon SNS publishing with complete dispatch logging.
- **AWS Cloud Mode:** Persists all data in **Amazon DynamoDB**, publishes real notifications to **Amazon SNS**, and authenticates exclusively via **Boto3's default credential provider chain** (IAM Instance Profile on EC2).

---

## 2. Problem Statement

Traditional medicine inventory management in hospitals and healthcare facilities often depends on manual record-keeping and periodic stock verification, which leads to inaccurate inventory records, delayed stock updates, unnoticed expiry dates, and unexpected medicine shortages. Manually monitoring medicine quantities and identifying products requiring restocking is time-consuming and prone to human error.

MediStock replaces manual spreadsheets with a centralized, role-secured, AWS-integrated system that delivers real-time stock visibility, expiry tracking, audit trails, and automated low-stock notifications.

---

## 3. Key Features

- **Role-Based Access Control (RBAC):** Secure salted password hashing (`Werkzeug`) and HttpOnly session authentication supporting **Admin**, **Pharmacist**, and **Nurse / Ward Staff** roles.
- **Operations Dashboard:** Real-time KPI cards (Active SKUs, Total Units, Valuation, Low/Out of Stock, Active Alerts), 7-day restock vs. dispense SVG bar chart, stock health donut chart, category valuation bars, and priority attention queue.
- **Medicine Inventory CRUD:** Search, filter (category, status, storage condition), sort, add, edit, delete, batch/location/supplier tracking, prescription-required flag, and CSV export.
- **Tracked Stock Adjustments:** Dedicated workflows for **Restock**, **Dispense**, **Ward Return**, **Cycle Count Adjustment**, and **Expired Batch Write-off**, automatically logging before/after balances.
- **Automated Stock Monitoring Engine:** Scans every medicine batch for `OUT_OF_STOCK`, `CRITICAL`, `LOW_STOCK`, `EXPIRING_SOON` (configurable window, default 30 days), and `EXPIRED` conditions. Deduplicates active alerts, auto-resolves alerts after replenishment, and triggers SNS notifications.
- **Amazon SNS Alerting & Log:** Dispatches real SNS messages in AWS mode (or simulates locally in Demo Mode) and retains a searchable dispatch log with Message IDs and delivery statuses.
- **Reorder Requests (Purchase Orders):** Submit, approve, and receive supplier orders. Receiving a delivery automatically increments stock, logs a movement, resolves low-stock alerts, and sends an SNS confirmation.
- **Suppliers Directory:** Manage pharmaceutical distributors, contact info, ratings, lead times, and linked SKU counts.
- **Reports & Expiry Analytics:** Expiry horizon breakdown (Expired, 0–7d, 8–30d, 31–90d, >90d), replenishment cost estimate, top dispensed medicines, and formula-safe CSV exports (`inventory`, `reorder`, `movements`).
- **AWS & Access Console:** Live check of runtime mode, AWS region, DynamoDB table schemas/statuses, SNS configuration, IAM credential-chain readiness, and Admin user account management.

---

## 4. Technology Stack

| Layer | Technology |
| --- | --- |
| Backend | Python 3.12, Flask 3, Gunicorn |
| AWS SDK | Boto3, Botocore |
| Frontend | HTML5, Vanilla CSS3, Vanilla JavaScript (inline SVG icons & charts) |
| Database | Amazon DynamoDB (AWS Mode) / Persistent Atomic JSON Store (Local Demo Mode) |
| Notifications | Amazon SNS (AWS Mode) / Local Simulated SNS Log (Local Demo Mode) |
| Hosting | Amazon EC2 (Ubuntu / Amazon Linux) |
| Access Management | AWS IAM Roles & EC2 Instance Profiles (least privilege, zero hardcoded keys) |

---

## 5. Project Folder Structure

```text
.
├── app.py                   # Complete single-file Flask backend, storage layer, SNS & monitoring engine
├── requirements.txt         # Python dependencies
├── README.md                # Project, AWS setup & EC2 deployment documentation
├── .gitignore               # Ignores venv, .env, local demo runtime files
├── templates/
│   ├── base.html            # Authenticated shell (sidebar, topbar, modals, toasts)
│   ├── login.html           # Public portal snapshot & role-based sign-in screen
│   ├── index.html           # Operations dashboard
│   ├── inventory.html       # Medicine inventory CRUD table
│   ├── alerts.html          # Active alerts queue & SNS dispatch log
│   ├── movements.html       # Reorder requests (POs) & stock movement audit ledger
│   ├── suppliers.html       # Pharmaceutical suppliers directory
│   ├── reports.html         # Expiry horizon & replenishment analytics
│   └── settings.html        # AWS architecture health & Admin user management
├── static/
│   ├── css/
│   │   └── style.css        # Clinical light-theme design system
│   ├── js/
│   │   └── script.js        # API client, SVG charts, modals, CRUD controllers
│   └── images/
│       ├── medistock-logo.svg
│       └── pharmacy-hero.jpg
└── instance/
    └── demo_data.json       # Auto-generated persistent local demo database
```

---

## 6. Application Architecture

```mermaid
flowchart LR
    U[Hospital Staff Browser] -->|HTTPS / HTTP| N[Nginx Reverse Proxy]
    N --> G[Gunicorn + Flask app.py on EC2]
    G -->|Default Credential Chain / IAM Role| D[(Amazon DynamoDB)]
    G -->|Default Credential Chain / IAM Role| S[Amazon SNS Topic]
    S --> E[Email / SMS Subscribers]
    G -.->|Local Demo Mode Only| J[(instance/demo_data.json)]
```

---

## 7. DynamoDB Table Design

MediStock uses **7 DynamoDB tables** (on-demand `PAY_PER_REQUEST` billing recommended for low maintenance and automatic scaling):

| Logical Store | Default Table Name | Partition Key | Sort Key | Purpose |
| --- | --- | --- | --- | --- |
| `medicines` | `medistock_medicines` | `medicine_id` (`S`) | — | Medicine catalog, batch, stock, reorder threshold, expiry |
| `movements` | `medistock_movements` | `medicine_id` (`S`) | `timestamp_id` (`S`) | Immutable per-medicine audit ledger (`<ISO>#<uid>`) |
| `alerts` | `medistock_alerts` | `alert_id` (`S`) | — | Active, acknowledged, and resolved automated alerts |
| `suppliers` | `medistock_suppliers` | `supplier_id` (`S`) | — | Pharmaceutical distributors and lead times |
| `reorders` | `medistock_reorders` | `reorder_id` (`S`) | — | Purchase orders & replenishment tracking |
| `users` | `medistock_users` | `username` (`S`) | — | Staff accounts, roles, salted password hashes |
| `notifications` | `medistock_notifications` | `notification_id` (`S`) | — | SNS publish history and delivery metadata |

### AWS CLI Table Creation Commands

```bash
export AWS_REGION=ap-south-1

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_medicines \
  --attribute-definitions AttributeName=medicine_id,AttributeType=S \
  --key-schema AttributeName=medicine_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_movements \
  --attribute-definitions AttributeName=medicine_id,AttributeType=S AttributeName=timestamp_id,AttributeType=S \
  --key-schema AttributeName=medicine_id,KeyType=HASH AttributeName=timestamp_id,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_alerts \
  --attribute-definitions AttributeName=alert_id,AttributeType=S \
  --key-schema AttributeName=alert_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_suppliers \
  --attribute-definitions AttributeName=supplier_id,AttributeType=S \
  --key-schema AttributeName=supplier_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_reorders \
  --attribute-definitions AttributeName=reorder_id,AttributeType=S \
  --key-schema AttributeName=reorder_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_users \
  --attribute-definitions AttributeName=username,AttributeType=S \
  --key-schema AttributeName=username,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name medistock_notifications \
  --attribute-definitions AttributeName=notification_id,AttributeType=S \
  --key-schema AttributeName=notification_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST
```

---

## 8. IAM Role & Least-Privilege Policy

**Never hardcode AWS access keys or secret keys.** Attach an **IAM Role** via an **EC2 Instance Profile** using the following least-privilege policy (replace `<REGION>` and `<ACCOUNT_ID>`):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "MediStockDynamoDBAccess",
      "Effect": "Allow",
      "Action": [
        "dynamodb:DescribeTable",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
        "dynamodb:Scan"
      ],
      "Resource": [
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_medicines",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_movements",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_alerts",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_suppliers",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_reorders",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_users",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/medistock_notifications"
      ]
    },
    {
      "Sid": "MediStockSNSPublish",
      "Effect": "Allow",
      "Action": [
        "sns:Publish"
      ],
      "Resource": "arn:aws:sns:<REGION>:<ACCOUNT_ID>:medistock-stock-alerts"
    }
  ]
}
```

---

## 9. Amazon SNS Topic Configuration

```bash
export AWS_REGION=ap-south-1

# 1. Create the SNS topic
aws sns create-topic --region $AWS_REGION --name medistock-stock-alerts

# 2. Subscribe pharmacy manager email (confirm the subscription link in email)
aws sns subscribe --region $AWS_REGION \
  --topic-arn arn:aws:sns:<REGION>:<ACCOUNT_ID>:medistock-stock-alerts \
  --protocol email \
  --notification-endpoint pharmacy-alerts@example-hospital.org
```

Events published by MediStock:
- `OUT_OF_STOCK_ALERT` (`CRITICAL`)
- `LOW_STOCK_ALERT` (`WARNING` / `CRITICAL`)
- `EXPIRING_SOON_ALERT` (`WARNING` / `CRITICAL`)
- `EXPIRED_MEDICINE_ALERT` (`CRITICAL`)
- `REORDER_SUBMITTED` (`INFO` / `WARNING`)
- `REORDER_RECEIVED` (`INFO`)
- `TEST_NOTIFICATION` (`INFO`)

---

## 10. Environment Variable Configuration (Non-Secret)

| Variable | Default | Description |
| --- | --- | --- |
| `MEDISTOCK_MODE` | `auto` | `local`, `aws`, or `auto` |
| `AWS_REGION` | `ap-south-1` | Region for DynamoDB & SNS |
| `SNS_TOPIC_ARN` | *(empty)* | Full SNS Topic ARN for live alerts |
| `DYNAMODB_TABLE_MEDICINES` | `medistock_medicines` | Medicines table name |
| `DYNAMODB_TABLE_MOVEMENTS` | `medistock_movements` | Movements audit table name |
| `DYNAMODB_TABLE_ALERTS` | `medistock_alerts` | Alerts table name |
| `DYNAMODB_TABLE_SUPPLIERS` | `medistock_suppliers` | Suppliers table name |
| `DYNAMODB_TABLE_REORDERS` | `medistock_reorders` | Reorders table name |
| `DYNAMODB_TABLE_USERS` | `medistock_users` | Users table name |
| `DYNAMODB_TABLE_NOTIFICATIONS` | `medistock_notifications` | SNS notifications log table name |
| `EXPIRY_WARNING_DAYS` | `30` | Days before expiry to raise `EXPIRING_SOON` alerts |
| `SECRET_KEY` | *(auto-generated locally)* | Flask session signing key (always set in production) |
| `HOST` | `127.0.0.1` | Bind host (`0.0.0.0` behind Nginx on EC2) |
| `PORT` | `5000` | HTTP port |

---

## 11. Local Installation & Execution

```bash
# 1. Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Start MediStock in Local Demo Mode
python app.py
```

Open **http://127.0.0.1:5000** in your browser.

### Local Demo Accounts

| Role | Username | Password | Capabilities |
| --- | --- | --- | --- |
| Admin | `admin` | `admin123` | Full access including user management & AWS settings |
| Pharmacist | `pharmacist` | `pharma123` | Medicine CRUD, stock adjustments, reorders, alerts, suppliers |
| Nurse / Staff | `nurse` | `nurse123` | Read inventory, dispense/return stock, request reorders |

---

## 12. AWS EC2 Deployment Steps

1. **Launch an EC2 instance** (Ubuntu 24.04 LTS, `t3.small` or `t3.micro`).
2. **Attach the IAM Instance Profile** created in Section 8.
3. **Configure Security Group inbound rules:** Allow SSH (22 from your IP), HTTP (80), and HTTPS (443). Keep port 5000 internal to localhost.
4. **Install system packages and clone the project:**
   ```bash
   sudo apt update && sudo apt install -y python3-venv python3-pip nginx git
   cd /opt && sudo git clone <YOUR_REPO_URL> medistock
   sudo chown -R ubuntu:ubuntu /opt/medistock
   cd /opt/medistock
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
5. **Create `/opt/medistock/.env` (non-secret AWS config + Flask secret):**
   ```env
   MEDISTOCK_MODE=aws
   AWS_REGION=ap-south-1
   SNS_TOPIC_ARN=arn:aws:sns:<REGION>:<ACCOUNT_ID>:medistock-stock-alerts
   SECRET_KEY=<generate-with-python-secrets-token-hex-32>
   EXPIRY_WARNING_DAYS=30
   ```
6. **Create systemd service `/etc/systemd/system/medistock.service`:**
   ```ini
   [Unit]
   Description=MediStock Gunicorn Service
   After=network.target

   [Service]
   User=ubuntu
   WorkingDirectory=/opt/medistock
   EnvironmentFile=/opt/medistock/.env
   ExecStart=/opt/medistock/.venv/bin/gunicorn --workers 3 --bind 127.0.0.1:5000 app:app
   Restart=always

   [Install]
   WantedBy=multi-user.target
   ```
   Enable and start:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now medistock
   ```
7. **Configure Nginx reverse proxy** forwarding port 80 (or 443 with Certbot TLS) to `http://127.0.0.1:5000`.
8. **Optional scheduled stock monitoring cron** (triggers automated scan daily or hourly using an authenticated endpoint or local script).

---

## 13. Testing Instructions

```bash
# Check health endpoint
curl http://127.0.0.1:5000/api/health

# Confirm protected API rejects unauthenticated access (expects 401)
curl -i http://127.0.0.1:5000/api/medicines
```

Functional checks verified locally:
- All pages render cleanly (`/`, `/login`, `/inventory`, `/alerts`, `/movements`, `/suppliers`, `/reports`, `/settings`).
- Static CSS, JS, logo SVG, and hero image load cleanly.
- Role-based sign-in/sign-out and unauthorized rejection (`401` / `403`).
- Medicine CRUD, stock restock/dispense/adjustment, automatic alert generation & resolution.
- Reorder submission, approval, and receipt workflow.
- Local SNS simulation logging and persistence across server restarts.
- CSV exports (`inventory`, `reorder`, `movements`).

> **Note:** Real AWS DynamoDB and Amazon SNS API calls require attaching the IAM role and provisioning the tables/topic in your AWS account. They have **not** been executed against a live AWS account inside this local sandbox environment.

---

## 14. Screenshots

### 1. Role-Based Login Portal
![Role-Based Login Portal](screens_for_git/Screenshot%202026-12-23%20101013.png)

### 2. Operations Dashboard (KPIs & Charts)
![Operations Dashboard](screens_for_git/Screenshot%202026-12-23%20140544.png)

### 3. Priority Attention Queue & Active Alerts (Live on EC2)
![Priority Attention Queue and Active Alerts](screens_for_git/Screenshot%202026-12-23%20140608.png)

### 4. Medicine Inventory CRUD
![Medicine Inventory](screens_for_git/Screenshot%202026-12-23%20140749.png)

### 5. Alerts & Automated Monitoring
![Alerts and Automated Monitoring](screens_for_git/Screenshot%202026-12-23%20140824.png)

### 6. AWS EC2 Instance Summary
![AWS EC2 Instance Summary](screens_for_git/Screenshot%202026-12-23%20141630.png)

### 7. EC2 Instance Connect
![EC2 Instance Connect](screens_for_git/Screenshot%202026-12-23%20141810.png)
