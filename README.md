# StyleLane — Cloud-Based Multi-Store Retail Inventory & Shipment System

A secure, scalable cloud-based retail inventory management web application built with **Python Flask**, **Boto3**, **Amazon DynamoDB**, **Amazon SNS**, **AWS IAM**, and **Amazon EC2**.

---

## Project Folder Structure

```text
stylelane_project/
├── app.py                  # Complete Flask backend, RBAC auth, and Boto3 AWS integrations
├── requirements.txt        # Python dependencies
├── .env.example            # Environment variable template
├── README.md               # AWS Console setup & EC2 deployment instructions
└── templates/              # All HTML files (CSS & JS included inline — no static/ folder)
    ├── base.html
    ├── login.html
    ├── dashboard.html
    ├── inventory.html
    ├── shipments.html
    ├── stores.html
    ├── alerts.html
    ├── users.html
    └── aws_guide.html
```

---

## 1. Custom Amazon DynamoDB Database Design

StyleLane uses **5 purpose-built DynamoDB tables**. Each table uses a single **String (`S`) Partition Key** for straightforward manual setup in the AWS Console and fast `GetItem` / `UpdateItem` operations via Boto3.

| # | Table Name | Partition Key | Key Type | Purpose |
|---|---|---|---|---|
| 1 | `StyleLane_Users` | `email` | `String` | Centralized role-based users (`admin`, `store_manager`, `warehouse_staff`), password hashes, store assignment |
| 2 | `StyleLane_Stores` | `store_id` | `String` | Multi-store directory (`STR-NYC-01`, `STR-LA-02`, etc.), store managers, addresses, status |
| 3 | `StyleLane_Inventory` | `inventory_id` | `String` | Per-store SKU stock levels (formatted as `<store_id>#<sku>`), reorder thresholds, pricing, shelf location |
| 4 | `StyleLane_Shipments` | `shipment_id` | `String` | Supplier shipment tracking (`Pending`, `In Transit`, `Delayed`, `Delivered`) with auto-restock on delivery |
| 5 | `StyleLane_Alerts` | `alert_id` | `String` | Automated low-stock/out-of-stock alerts, severity, SNS message IDs, and acknowledgment history |

### How to Create Each Table Manually in AWS Console

Repeat these steps in the **AWS Management Console** (ensure your selected region in the top-right matches `AWS_REGION` in `.env`, e.g., `us-east-1`):

1. Sign in to the AWS Console and open **Amazon DynamoDB**.
2. In the left navigation pane, click **Tables**, then click **Create table**.
3. Create **Table 1 — Users**:
   - **Table name**: `StyleLane_Users`
   - **Partition key**: `email` | Type: **String**
   - **Sort key**: *(Leave blank)*
   - **Table settings**: Select **Default settings** (or **Customize settings -> On-demand** capacity for free-tier/pay-per-request scaling).
   - Click **Create table**.
4. Create **Table 2 — Stores**:
   - **Table name**: `StyleLane_Stores`
   - **Partition key**: `store_id` | Type: **String**
   - Click **Create table**.
5. Create **Table 3 — Inventory**:
   - **Table name**: `StyleLane_Inventory`
   - **Partition key**: `inventory_id` | Type: **String**
   - Click **Create table**.
6. Create **Table 4 — Shipments**:
   - **Table name**: `StyleLane_Shipments`
   - **Partition key**: `shipment_id` | Type: **String**
   - Click **Create table**.
7. Create **Table 5 — Alerts**:
   - **Table name**: `StyleLane_Alerts`
   - **Partition key**: `alert_id` | Type: **String**
   - Click **Create table**.
8. Wait ~30 seconds until all 5 tables show Status = **Active**.

> **Note:** On first startup against empty AWS DynamoDB tables, `app.py` automatically seeds sample retail stores, products, shipments, and role-based user accounts if `StyleLane_Users` is empty so you can log in right away.

---

## 2. Amazon SNS Setup (Automated Restock Alerts)

1. Open **Amazon SNS** in the AWS Console (same region as DynamoDB).
2. Go to **Topics** -> **Create topic**.
3. Select **Standard** type.
4. Set **Name** to `StyleLane-Restock-Alerts` and click **Create topic**.
5. Copy the **Topic ARN** (e.g., `arn:aws:sns:us-east-1:123456789012:StyleLane-Restock-Alerts`) and set it as `SNS_TOPIC_ARN` in `.env`.
6. Click **Create subscription**:
   - **Protocol**: `Email`
   - **Endpoint**: Enter the store manager or operations email address.
   - Click **Create subscription**, then open that inbox and click **Confirm subscription** in the AWS confirmation email.

Whenever any product's stock falls to or below its `reorder_level`, `app.py` automatically calls `sns.publish(...)` and logs the SNS Message ID in `StyleLane_Alerts`.

---

## 3. AWS IAM Setup (Secure Role Administration)

Do **not** hardcode AWS access keys inside `app.py` or deploy `.env` secret keys to EC2. Instead, use an **IAM Role** attached to your EC2 instance (or a least-privilege IAM User for local development).

### Least-Privilege IAM Policy JSON (`StyleLaneEC2AppPolicy`)

1. Open **AWS IAM** -> **Policies** -> **Create policy** -> **JSON**.
2. Paste this policy (replace `<REGION>` and `<ACCOUNT_ID>` with your AWS region and 12-digit account ID):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "StyleLaneDynamoDBAccess",
      "Effect": "Allow",
      "Action": [
        "dynamodb:BatchGetItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:DeleteItem",
        "dynamodb:DescribeTable",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:Query",
        "dynamodb:Scan",
        "dynamodb:UpdateItem"
      ],
      "Resource": [
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/StyleLane_Users",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/StyleLane_Stores",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/StyleLane_Inventory",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/StyleLane_Shipments",
        "arn:aws:dynamodb:<REGION>:<ACCOUNT_ID>:table/StyleLane_Alerts"
      ]
    },
    {
      "Sid": "StyleLaneSNSPublishAndSubscribe",
      "Effect": "Allow",
      "Action": [
        "sns:GetTopicAttributes",
        "sns:ListSubscriptionsByTopic",
        "sns:Publish",
        "sns:Subscribe"
      ],
      "Resource": "arn:aws:sns:<REGION>:<ACCOUNT_ID>:StyleLane-Restock-Alerts"
    },
    {
      "Sid": "StyleLaneIdentityCheck",
      "Effect": "Allow",
      "Action": [
        "sts:GetCallerIdentity"
      ],
      "Resource": "*"
    }
  ]
}
```

3. Name the policy `StyleLaneEC2AppPolicy` and click **Create policy**.
4. Go to **IAM** -> **Roles** -> **Create role**:
   - **Trusted entity**: `AWS service` -> **EC2**
   - Attach `StyleLaneEC2AppPolicy`
   - Name the role `StyleLane-EC2-Inventory-Role`.

---

## 4. Amazon EC2 Deployment Guide

1. **Launch an EC2 Instance**:
   - AMI: **Amazon Linux 2023** or **Ubuntu 24.04 LTS** (`t3.micro` / `t2.micro`).
   - **IAM instance profile**: Select `StyleLane-EC2-Inventory-Role`.
   - **Security Group Inbound Rules**:
     - SSH (`22`) from your IP
     - HTTP (`80`) from `0.0.0.0/0` (for Nginx) or Custom TCP (`5000`) for direct testing
2. **SSH into EC2 and Install Dependencies**:

```bash
# Ubuntu / Debian
sudo apt update && sudo apt install -y python3 python3-pip python3-venv nginx

# Create app directory and virtual environment
cd /home/ubuntu/stylelane_project
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

3. **Configure Environment Variables**:

```bash
cp .env.example .env
# Edit .env: set APP_MODE=aws, AWS_REGION=us-east-1, SNS_TOPIC_ARN=arn:aws:sns:...
# Generate a strong secret key: python3 -c "import secrets; print(secrets.token_hex(32))"
```

4. **Run with Gunicorn**:

```bash
gunicorn --workers 3 --bind 0.0.0.0:5000 app:app
```

5. **Run Permanently with `systemd`** (`/etc/systemd/system/stylelane.service`):

```ini
[Unit]
Description=StyleLane Retail Inventory Flask App
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/stylelane_project
EnvironmentFile=/home/ubuntu/stylelane_project/.env
ExecStart=/home/ubuntu/stylelane_project/venv/bin/gunicorn --workers 3 --bind 127.0.0.1:5000 app:app
Restart=always

[Install]
WantedBy=multi-user.target
```

Enable and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable stylelane
sudo systemctl start stylelane
```

---

## 5. Quick Start Locally (Without AWS Account Required)

Out of the box (`APP_MODE=auto`), if AWS credentials or DynamoDB tables are not yet configured, StyleLane starts in **Local Demo Mode** using `stylelane_local_data.json` with the exact same DynamoDB item structure so you can test every feature immediately:

```bash
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000` in your browser.

### Pre-Seeded Role Accounts (Demo)

| Role | Email | Password | Permissions |
|---|---|---|---|
| **Admin** | `admin@stylelane.com` | `Admin@123` | All stores, users & RBAC, SNS/IAM/EC2 AWS diagnostics |
| **Store Manager (NYC)** | `nyc.manager@stylelane.com` | `Manager@123` | Manage NYC Flagship inventory, request restocks, view peer stores |
| **Store Manager (LA)** | `la.manager@stylelane.com` | `Manager@123` | Manage LA Melrose inventory, request restocks, view peer stores |
| **Warehouse Staff** | `warehouse@stylelane.com` | `Warehouse@123` | Update shipment transit status & confirm shelf deliveries |
