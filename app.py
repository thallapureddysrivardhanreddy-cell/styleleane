"""
StyleLane — Cloud-Based Multi-Store Retail Inventory & Shipment Management System
Backend built with Python Flask & AWS Boto3 (DynamoDB, SNS, IAM/STS, EC2 support).
"""

import json
import os
import re
import secrets
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps
from xml.sax.saxutils import escape as xml_escape

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# Load optional .env configuration file
load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32))

# ---------------------------------------------------------------------------
# AWS & Application Configuration
# ---------------------------------------------------------------------------
APP_MODE = os.environ.get("APP_MODE", "auto").strip().lower()  # auto | aws | local
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1").strip()
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "").strip()
DEFAULT_ALERT_EMAIL = os.environ.get(
    "SNS_ALERT_EMAIL", "thallapureddysrivardhanreddy@gmail.com"
).strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")

TABLES = {
    "users": os.environ.get("DDB_USERS_TABLE", "StyleLane_Users").strip(),
    "stores": os.environ.get("DDB_STORES_TABLE", "StyleLane_Stores").strip(),
    "inventory": os.environ.get("DDB_INVENTORY_TABLE", "StyleLane_Inventory").strip(),
    "shipments": os.environ.get("DDB_SHIPMENTS_TABLE", "StyleLane_Shipments").strip(),
    "alerts": os.environ.get("DDB_ALERTS_TABLE", "StyleLane_Alerts").strip(),
}

TABLE_KEY_SCHEMA = {
    "users": ("email", "String"),
    "stores": ("store_id", "String"),
    "inventory": ("inventory_id", "String"),
    "shipments": ("shipment_id", "String"),
    "alerts": ("alert_id", "String"),
}

LOCAL_DB_FILE = os.path.join(BASE_DIR, "stylelane_local_data.json")

ROLE_LABELS = {
    "admin": "Administrator",
    "store_manager": "Store Manager",
    "warehouse_staff": "Warehouse Staff",
}

SHIPMENT_STATUSES = ["Pending", "In Transit", "Delayed", "Delivered", "Cancelled"]


# ---------------------------------------------------------------------------
# Data Type Helpers (DynamoDB Decimal <-> Python int/float)
# ---------------------------------------------------------------------------
def utc_now_iso():
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def to_dynamodb_safe(obj):
    """Convert floats recursively into Decimal for DynamoDB compatibility."""
    if isinstance(obj, float):
        return Decimal(str(round(obj, 2)))
    if isinstance(obj, dict):
        return {k: to_dynamodb_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_dynamodb_safe(v) for v in obj]
    return obj


def from_dynamodb_safe(obj):
    """Convert DynamoDB Decimal values back to Python int or float."""
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    if isinstance(obj, dict):
        return {k: from_dynamodb_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [from_dynamodb_safe(v) for v in obj]
    return obj


def is_real_sns_arn(arn):
    """Check whether SNS_TOPIC_ARN is configured with a real non-placeholder ARN."""
    return bool(arn and arn.startswith("arn:aws:sns:") and "123456789012" not in arn)


def sanitize_image_url(raw_url, sku, category="Apparel"):
    """Validate optional custom image URL or compact data URI; fall back to built-in SVG route."""
    fallback = f"/product-image/{sku}?category={category}"
    url = (raw_url or "").strip()
    if not url:
        return fallback
    if url.startswith("/product-image/"):
        return url
    if re.match(r"^https?://[^\s<>'\"]{3,}$", url, re.IGNORECASE):
        return url[:1000]
    if re.match(
        r"^data:image/(png|jpeg|jpg|webp|gif|svg\+xml);base64,[A-Za-z0-9+/=]+$",
        url,
        re.IGNORECASE,
    ) and len(url) <= 220000:
        return url
    return fallback


def resolve_item_image(item):
    """Return a usable image URL for any inventory item, even pre-existing records."""
    sku = item.get("sku", "SKU-SL-000")
    cat = item.get("category", "Apparel")
    return sanitize_image_url(item.get("image_url", ""), sku, cat)


def render_product_svg(sku, category="Apparel", name=""):
    """Generate a studio-styled SVG product illustration without requiring a static/ folder."""
    sku_clean = re.sub(r"[^A-Z0-9\-]", "", (sku or "SKU").upper())[:18] or "SKU"
    cat_key = (category or "Apparel").strip().lower()

    palettes = {
        "SKU-SL-101": ("#1e293b", "#4f46e5", "#d6c3a5", "#b89f7d", "blazer"),
        "SKU-SL-102": ("#1c1917", "#b45309", "#c89b6e", "#9a6b3f", "trench"),
        "SKU-SL-103": ("#0f172a", "#0284c7", "#3b5998", "#1e3a8a", "denim"),
        "SKU-SL-104": ("#1e1b18", "#d97706", "#6b3f28", "#432415", "bag"),
        "SKU-SL-105": ("#132a2e", "#10b981", "#f1ece1", "#d6cfc2", "shirt"),
        "SKU-SL-106": ("#271913", "#f43f5e", "#92400e", "#451a03", "glasses"),
        "SKU-SL-107": ("#18181b", "#8b5cf6", "#4b5563", "#374151", "knit"),
    }

    if sku_clean in palettes:
        bg1, accent, main_col, shade_col, shape = palettes[sku_clean]
    elif "outer" in cat_key or "coat" in cat_key or "blazer" in cat_key or "jacket" in cat_key:
        bg1, accent, main_col, shade_col, shape = ("#1e293b", "#6366f1", "#cbd5e1", "#94a3b8", "blazer")
    elif "denim" in cat_key or "pant" in cat_key or "jean" in cat_key:
        bg1, accent, main_col, shade_col, shape = ("#0f172a", "#38bdf8", "#3b5998", "#1e3a8a", "denim")
    elif "bag" in cat_key or "accessor" in cat_key:
        bg1, accent, main_col, shade_col, shape = ("#1f1726", "#f43f5e", "#9a5b3c", "#6b3b24", "bag")
    elif "knit" in cat_key or "sweater" in cat_key:
        bg1, accent, main_col, shade_col, shape = ("#18181b", "#a855f7", "#64748b", "#475569", "knit")
    else:
        bg1, accent, main_col, shade_col, shape = ("#0f1f2e", "#34d399", "#e2e8f0", "#cbd5e1", "shirt")

    if shape == "blazer":
        art = f"""
        <path d="M95 66 L128 54 L144 74 L160 54 L193 66 L212 152 L184 158 L175 98 L175 186 L113 186 L113 98 L104 158 L76 152 Z" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5" stroke-linejoin="round"/>
        <polygon points="128,54 144,106 118,96" fill="{shade_col}"/>
        <polygon points="160,54 144,106 170,96" fill="{shade_col}"/>
        <line x1="144" y1="106" x2="144" y2="186" stroke="{shade_col}" stroke-width="2"/>
        <circle cx="151" cy="126" r="3" fill="#334155"/><circle cx="151" cy="146" r="3" fill="#334155"/>
        <rect x="154" y="96" width="16" height="5" rx="2" fill="{accent}"/>
        """
    elif shape == "trench":
        art = f"""
        <path d="M98 58 L128 48 L144 64 L160 48 L190 58 L210 172 L182 175 L172 104 L178 192 L110 192 L116 104 L106 175 L78 172 Z" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5" stroke-linejoin="round"/>
        <rect x="114" y="122" width="60" height="8" rx="3" fill="{shade_col}"/>
        <rect x="139" y="120" width="10" height="12" rx="2" fill="#451a03"/>
        <circle cx="134" cy="88" r="2.8" fill="#451a03"/><circle cx="154" cy="88" r="2.8" fill="#451a03"/>
        <circle cx="134" cy="106" r="2.8" fill="#451a03"/><circle cx="154" cy="106" r="2.8" fill="#451a03"/>
        """
    elif shape == "denim":
        art = f"""
        <path d="M104 54 L184 54 L190 188 L156 190 L144 108 L132 190 L98 188 Z" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5" stroke-linejoin="round"/>
        <line x1="104" y1="68" x2="184" y2="68" stroke="#f59e0b" stroke-width="2" stroke-dasharray="4 3"/>
        <line x1="144" y1="68" x2="144" y2="108" stroke="#f59e0b" stroke-width="2"/>
        <path d="M106 86 Q124 88 126 70" fill="none" stroke="#f59e0b" stroke-width="2"/>
        <path d="M182 86 Q164 88 162 70" fill="none" stroke="#f59e0b" stroke-width="2"/>
        <rect x="98" y="178" width="34" height="10" rx="2" fill="{shade_col}"/>
        <rect x="156" y="178" width="34" height="10" rx="2" fill="{shade_col}"/>
        """
    elif shape == "bag":
        art = f"""
        <path d="M116 92 C116 54 172 54 172 92" fill="none" stroke="{shade_col}" stroke-width="6" stroke-linecap="round"/>
        <rect x="86" y="92" width="116" height="88" rx="16" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5"/>
        <path d="M86 112 Q144 148 202 112 L202 96 Q202 92 194 92 L94 92 Q86 92 86 96 Z" fill="{shade_col}"/>
        <rect x="137" y="124" width="14" height="18" rx="4" fill="#fbbf24"/>
        """
    elif shape == "glasses":
        art = f"""
        <path d="M64 114 L92 94 L112 94" fill="none" stroke="{shade_col}" stroke-width="5" stroke-linecap="round"/>
        <path d="M224 114 L196 94 L176 94" fill="none" stroke="{shade_col}" stroke-width="5" stroke-linecap="round"/>
        <rect x="74" y="102" width="58" height="44" rx="14" fill="#1e1b18" stroke="{main_col}" stroke-width="6"/>
        <rect x="156" y="102" width="58" height="44" rx="14" fill="#1e1b18" stroke="{main_col}" stroke-width="6"/>
        <path d="M132 116 Q144 108 156 116" fill="none" stroke="{main_col}" stroke-width="6" stroke-linecap="round"/>
        <line x1="86" y1="112" x2="104" y2="134" stroke="rgba(255,255,255,0.35)" stroke-width="4" stroke-linecap="round"/>
        <line x1="168" y1="112" x2="186" y2="134" stroke="rgba(255,255,255,0.35)" stroke-width="4" stroke-linecap="round"/>
        """
    elif shape == "knit":
        art = f"""
        <path d="M96 68 L126 56 Q144 70 162 56 L192 68 L214 146 L186 152 L176 102 L176 184 L112 184 L112 102 L102 152 L74 146 Z" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5" stroke-linejoin="round"/>
        <path d="M124 57 Q144 74 164 57" fill="none" stroke="{accent}" stroke-width="4"/>
        <rect x="112" y="172" width="64" height="12" rx="3" fill="{shade_col}"/>
        """
    else:
        art = f"""
        <path d="M94 68 L128 54 L144 72 L160 54 L194 68 L214 120 L186 130 L176 104 L176 184 L112 184 L112 104 L102 130 L74 120 Z" fill="{main_col}" stroke="{shade_col}" stroke-width="2.5" stroke-linejoin="round"/>
        <polygon points="128,54 144,84 120,76" fill="{shade_col}"/>
        <polygon points="160,54 144,84 168,76" fill="{shade_col}"/>
        <circle cx="144" cy="100" r="2.6" fill="#64748b"/><circle cx="144" cy="122" r="2.6" fill="#64748b"/><circle cx="144" cy="144" r="2.6" fill="#64748b"/>
        """

    label = xml_escape((name or category or sku_clean)[:26])
    sku_xml = xml_escape(sku_clean)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 288 240" width="288" height="240">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0b1120"/>
      <stop offset="100%" stop-color="{bg1}"/>
    </linearGradient>
    <radialGradient id="glow" cx="50%" cy="45%" r="55%">
      <stop offset="0%" stop-color="{accent}" stop-opacity="0.34"/>
      <stop offset="100%" stop-color="{accent}" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="288" height="240" rx="18" fill="url(#bg)"/>
  <circle cx="144" cy="112" r="102" fill="url(#glow)"/>
  <ellipse cx="144" cy="198" rx="68" ry="10" fill="rgba(0,0,0,0.45)"/>
  {art}
  <rect x="14" y="14" width="102" height="22" rx="11" fill="rgba(15,23,42,0.78)" stroke="rgba(255,255,255,0.16)"/>
  <text x="65" y="29" text-anchor="middle" fill="#e2e8f0" font-family="system-ui, sans-serif" font-size="10.5" font-weight="700">{sku_xml}</text>
  <text x="144" y="224" text-anchor="middle" fill="#cbd5e1" font-family="system-ui, sans-serif" font-size="11" font-weight="600">{label}</text>
</svg>"""


# ---------------------------------------------------------------------------
# Unified Storage & AWS Client Layer (DynamoDB + Local Demo Fallback)
# ---------------------------------------------------------------------------
class StyleLaneBackend:
    """Manages connections to Amazon DynamoDB, Amazon SNS, and Local Demo Storage."""

    def __init__(self):
        self.mode = "local"
        self.status_reason = "Initializing..."
        self.dynamodb_resource = None
        self.dynamodb_client = None
        self.sns_client = None
        self.sts_client = None
        self.aws_identity = None
        self._initialize()

    def _build_boto_clients(self, fast_probe=False):
        timeout_cfg = (
            BotoConfig(connect_timeout=2, read_timeout=2, retries={"max_attempts": 1})
            if fast_probe
            else BotoConfig(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})
        )
        session_boto = boto3.Session(region_name=AWS_REGION)
        self.dynamodb_resource = session_boto.resource("dynamodb", config=timeout_cfg)
        self.dynamodb_client = session_boto.client("dynamodb", config=timeout_cfg)
        self.sns_client = session_boto.client("sns", config=timeout_cfg)
        self.sts_client = session_boto.client("sts", config=timeout_cfg)

    def _initialize(self):
        if APP_MODE == "local":
            self.mode = "local"
            self.status_reason = "APP_MODE=local configured — running with local JSON persistence."
            return

        is_strict_aws = APP_MODE == "aws"
        has_aws_config = any(
            [
                os.environ.get("AWS_ACCESS_KEY_ID"),
                os.environ.get("AWS_PROFILE"),
                os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE"),
                os.environ.get("RUNNING_ON_EC2", "").lower() == "true",
                os.path.exists(os.path.expanduser("~/.aws/credentials")),
                os.path.exists(os.path.expanduser("~/.aws/config")),
                os.path.exists("/sys/hypervisor/uuid"),
            ]
        )
        if not is_strict_aws and not has_aws_config:
            self.mode = "local"
            self.status_reason = (
                "No local AWS credentials or EC2 IAM profile detected — running in fast Local Demo Mode."
            )
            return

        try:
            self._build_boto_clients(fast_probe=not is_strict_aws)
            identity = self.sts_client.get_caller_identity()
            self.aws_identity = {
                "account": identity.get("Account"),
                "arn": identity.get("Arn"),
                "user_id": identity.get("UserId"),
            }
            # Verify all 5 required DynamoDB tables are active
            for table_name in TABLES.values():
                self.dynamodb_client.describe_table(TableName=table_name)
            self.mode = "aws"
            self.status_reason = f"Connected to Amazon DynamoDB ({AWS_REGION}) via IAM identity."
        except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
            if is_strict_aws:
                raise RuntimeError(
                    f"APP_MODE=aws failed to connect to AWS services in {AWS_REGION}: {exc}"
                ) from exc
            self.mode = "local"
            self.status_reason = (
                "AWS credentials or DynamoDB tables not detected — running in Local Demo Mode "
                f"({type(exc).__name__})."
            )

    def reload_from_env(self):
        """Reload .env settings and re-probe AWS STS, DynamoDB, and SNS."""
        global APP_MODE, AWS_REGION, SNS_TOPIC_ARN, DEFAULT_ALERT_EMAIL
        load_dotenv(ENV_FILE, override=True)
        APP_MODE = os.environ.get("APP_MODE", "auto").strip().lower()
        AWS_REGION = os.environ.get("AWS_REGION", "us-east-1").strip()
        SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "").strip()
        DEFAULT_ALERT_EMAIL = os.environ.get(
            "SNS_ALERT_EMAIL", "thallapureddysrivardhanreddy@gmail.com"
        ).strip()
        for key, env_key, default_name in (
            ("users", "DDB_USERS_TABLE", "StyleLane_Users"),
            ("stores", "DDB_STORES_TABLE", "StyleLane_Stores"),
            ("inventory", "DDB_INVENTORY_TABLE", "StyleLane_Inventory"),
            ("shipments", "DDB_SHIPMENTS_TABLE", "StyleLane_Shipments"),
            ("alerts", "DDB_ALERTS_TABLE", "StyleLane_Alerts"),
        ):
            TABLES[key] = os.environ.get(env_key, default_name).strip()

        self.mode = "local"
        self.aws_identity = None
        self.dynamodb_resource = None
        self.dynamodb_client = None
        self.sns_client = None
        self.sts_client = None
        self._initialize()

    def verify_live_aws(self):
        """Actively test STS credentials, DynamoDB tables, and SNS topic status."""
        report = {
            "ok": False,
            "sts_ok": False,
            "identity": None,
            "missing_tables": [],
            "sns_ok": False,
            "error": "",
        }
        try:
            self._build_boto_clients(fast_probe=False)
            ident = self.sts_client.get_caller_identity()
            report["sts_ok"] = True
            report["identity"] = {
                "account": ident.get("Account"),
                "arn": ident.get("Arn"),
                "user_id": ident.get("UserId"),
            }
            self.aws_identity = report["identity"]
        except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
            report["error"] = f"AWS IAM/STS check failed: {exc}"
            return report

        for table_name in TABLES.values():
            try:
                self.dynamodb_client.describe_table(TableName=table_name)
            except ClientError:
                report["missing_tables"].append(table_name)

        if is_real_sns_arn(SNS_TOPIC_ARN):
            try:
                self.sns_client.get_topic_attributes(TopicArn=SNS_TOPIC_ARN)
                report["sns_ok"] = True
            except ClientError:
                report["sns_ok"] = False

        if not report["missing_tables"]:
            self.mode = "aws"
            self.status_reason = f"Verified connection to Amazon DynamoDB ({AWS_REGION}) via IAM identity."
            report["ok"] = True
        else:
            report["error"] = (
                "IAM credentials work, but missing DynamoDB tables: "
                + ", ".join(report["missing_tables"])
            )
        return report

    def provision_aws_resources(self, alert_email=""):
        """Create missing StyleLane DynamoDB tables, SNS topic, and email subscription."""
        global SNS_TOPIC_ARN
        self._build_boto_clients(fast_probe=False)
        ident = self.sts_client.get_caller_identity()
        self.aws_identity = {
            "account": ident.get("Account"),
            "arn": ident.get("Arn"),
            "user_id": ident.get("UserId"),
        }

        created_tables = []
        for key, table_name in TABLES.items():
            pk_name, _ = TABLE_KEY_SCHEMA[key]
            try:
                self.dynamodb_client.describe_table(TableName=table_name)
            except ClientError as exc:
                if exc.response["Error"].get("Code") != "ResourceNotFoundException":
                    raise
                self.dynamodb_client.create_table(
                    TableName=table_name,
                    KeySchema=[{"AttributeName": pk_name, "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": pk_name, "AttributeType": "S"}],
                    BillingMode="PAY_PER_REQUEST",
                )
                created_tables.append(table_name)

        for table_name in created_tables:
            waiter = self.dynamodb_client.get_waiter("table_exists")
            waiter.wait(TableName=table_name, WaiterConfig={"Delay": 2, "MaxAttempts": 20})

        if not is_real_sns_arn(SNS_TOPIC_ARN):
            topic_resp = self.sns_client.create_topic(Name="StyleLane-Restock-Alerts")
            SNS_TOPIC_ARN = topic_resp["TopicArn"]
            os.environ["SNS_TOPIC_ARN"] = SNS_TOPIC_ARN
            save_env_values({"SNS_TOPIC_ARN": SNS_TOPIC_ARN, "APP_MODE": "aws"})

        sub_msg = ""
        if alert_email and "@" in alert_email:
            self.sns_client.subscribe(TopicArn=SNS_TOPIC_ARN, Protocol="email", Endpoint=alert_email)
            sub_msg = f" Subscribed {alert_email} (confirm via Gmail inbox)."

        self.mode = "aws"
        self.status_reason = f"Connected to Amazon DynamoDB ({AWS_REGION}) via IAM identity."
        seed_initial_data()
        return {
            "created_tables": created_tables,
            "topic_arn": SNS_TOPIC_ARN,
            "sub_msg": sub_msg,
        }

    def _load_local_db(self):
        if not os.path.exists(LOCAL_DB_FILE):
            return {key: {} for key in TABLES}
        try:
            with open(LOCAL_DB_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for key in TABLES:
                data.setdefault(key, {})
            return data
        except (json.JSONDecodeError, OSError):
            return {key: {} for key in TABLES}

    def _save_local_db(self, data):
        with open(LOCAL_DB_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)

    def scan_items(self, table_key):
        if self.mode == "aws":
            table = self.dynamodb_resource.Table(TABLES[table_key])
            items = []
            response = table.scan()
            items.extend(response.get("Items", []))
            while "LastEvaluatedKey" in response:
                response = table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
                items.extend(response.get("Items", []))
            return [from_dynamodb_safe(item) for item in items]

        data = self._load_local_db()
        return list(data[table_key].values())

    def get_item(self, table_key, pk_value):
        pk_name = TABLE_KEY_SCHEMA[table_key][0]
        if self.mode == "aws":
            table = self.dynamodb_resource.Table(TABLES[table_key])
            response = table.get_item(Key={pk_name: pk_value})
            item = response.get("Item")
            return from_dynamodb_safe(item) if item else None

        data = self._load_local_db()
        return data[table_key].get(pk_value)

    def put_item(self, table_key, item):
        pk_name = TABLE_KEY_SCHEMA[table_key][0]
        if self.mode == "aws":
            table = self.dynamodb_resource.Table(TABLES[table_key])
            table.put_item(Item=to_dynamodb_safe(item))
            return item

        data = self._load_local_db()
        data[table_key][item[pk_name]] = item
        self._save_local_db(data)
        return item

    def delete_item(self, table_key, pk_value):
        pk_name = TABLE_KEY_SCHEMA[table_key][0]
        if self.mode == "aws":
            table = self.dynamodb_resource.Table(TABLES[table_key])
            table.delete_item(Key={pk_name: pk_value})
            return

        data = self._load_local_db()
        data[table_key].pop(pk_value, None)
        self._save_local_db(data)

    def publish_sns(self, subject, message):
        """Publish an automated restock or shipment alert via Amazon SNS."""
        if self.mode == "aws" and is_real_sns_arn(SNS_TOPIC_ARN):
            try:
                response = self.sns_client.publish(
                    TopicArn=SNS_TOPIC_ARN,
                    Subject=subject[:100],
                    Message=message,
                )
                return {
                    "sns_status": "SENT",
                    "sns_message_id": response.get("MessageId", ""),
                    "channel": "Amazon SNS",
                }
            except (ClientError, BotoCoreError) as exc:
                return {
                    "sns_status": "FAILED",
                    "sns_message_id": f"err-{uuid.uuid4().hex[:8]}",
                    "channel": f"Amazon SNS Error: {exc}",
                }

        return {
            "sns_status": "LOCAL_SIMULATED",
            "sns_message_id": f"sim-sns-{uuid.uuid4().hex[:10]}",
            "channel": "Local SNS Simulator (set SNS_TOPIC_ARN in AWS mode for live email/SMS)",
        }

    def get_diagnostics(self):
        """Inspect live AWS IAM/STS, DynamoDB, SNS, and EC2 environment status."""
        table_statuses = []
        for key, table_name in TABLES.items():
            pk_name, pk_type = TABLE_KEY_SCHEMA[key]
            local_count = len(self.scan_items(key)) if self.mode == "local" else None
            info = {
                "key": key,
                "table_name": table_name,
                "partition_key": pk_name,
                "key_type": pk_type,
                "status": "LOCAL_JSON" if self.mode == "local" else "UNKNOWN",
                "item_count": local_count if local_count is not None else 0,
            }
            if self.mode == "aws" and self.dynamodb_client:
                try:
                    desc = self.dynamodb_client.describe_table(TableName=table_name)["Table"]
                    info["status"] = desc.get("TableStatus", "ACTIVE")
                    info["item_count"] = desc.get("ItemCount", 0)
                except ClientError as exc:
                    info["status"] = exc.response["Error"].get("Code", "ERROR")
            table_statuses.append(info)

        sns_info = {
            "topic_arn": SNS_TOPIC_ARN or "Not configured",
            "is_configured": is_real_sns_arn(SNS_TOPIC_ARN),
            "subscriptions": [],
            "status": "Simulated (Local Mode)" if self.mode == "local" else "Not Configured",
        }
        if self.mode == "aws" and is_real_sns_arn(SNS_TOPIC_ARN) and self.sns_client:
            try:
                self.sns_client.get_topic_attributes(TopicArn=SNS_TOPIC_ARN)
                subs = self.sns_client.list_subscriptions_by_topic(TopicArn=SNS_TOPIC_ARN)
                sns_info["subscriptions"] = subs.get("Subscriptions", [])
                sns_info["status"] = "ACTIVE"
            except ClientError as exc:
                sns_info["status"] = f"Error: {exc.response['Error'].get('Code', 'Unknown')}"

        is_ec2 = os.environ.get("RUNNING_ON_EC2", "").lower() == "true" or os.path.exists(
            "/sys/hypervisor/uuid"
        )
        return {
            "mode": self.mode,
            "region": AWS_REGION,
            "status_reason": self.status_reason,
            "identity": self.aws_identity,
            "tables": table_statuses,
            "sns": sns_info,
            "ec2_detected": is_ec2,
        }


def save_env_values(updates):
    """Create or update key=value entries in the local .env file (git-ignored)."""
    lines = []
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()

    remaining = dict(updates)
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)

    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")

    with open(ENV_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(new_lines) + "\n")


db = StyleLaneBackend()


# ---------------------------------------------------------------------------
# Seed Data Initialization (Runs Only When Stores/Users Tables Are Empty)
# ---------------------------------------------------------------------------
def seed_initial_data():
    """Populate initial demo stores, users, inventory, shipments, and alerts if empty."""
    existing_users = db.scan_items("users")
    if existing_users:
        return

    now = utc_now_iso()

    stores = [
        {
            "store_id": "STR-NYC-01",
            "store_name": "StyleLane Fifth Ave Flagship",
            "city": "New York",
            "state": "NY",
            "address": "645 Fifth Avenue, Manhattan, NY 10022",
            "manager_email": "nyc.manager@stylelane.com",
            "manager_name": "Maya Lin",
            "phone": "+1 (212) 555-0148",
            "status": "operational",
            "created_at": now,
        },
        {
            "store_id": "STR-LA-02",
            "store_name": "StyleLane Melrose Boutique",
            "city": "Los Angeles",
            "state": "CA",
            "address": "8420 Melrose Ave, West Hollywood, CA 90069",
            "manager_email": "la.manager@stylelane.com",
            "manager_name": "Devon Brooks",
            "phone": "+1 (310) 555-0192",
            "status": "operational",
            "created_at": now,
        },
        {
            "store_id": "STR-CHI-03",
            "store_name": "StyleLane Magnificent Mile",
            "city": "Chicago",
            "state": "IL",
            "address": "700 N Michigan Ave, Chicago, IL 60611",
            "manager_email": "chi.manager@stylelane.com",
            "manager_name": "Priya Nair",
            "phone": "+1 (312) 555-0174",
            "status": "operational",
            "created_at": now,
        },
        {
            "store_id": "STR-MIA-04",
            "store_name": "StyleLane Brickell Plaza",
            "city": "Miami",
            "state": "FL",
            "address": "701 S Miami Ave, Miami, FL 33131",
            "manager_email": "nyc.manager@stylelane.com",
            "manager_name": "Maya Lin",
            "phone": "+1 (305) 555-0136",
            "status": "operational",
            "created_at": now,
        },
    ]
    for store in stores:
        db.put_item("stores", store)

    users = [
        {
            "email": "admin@stylelane.com",
            "user_id": "USR-001",
            "full_name": "Elena Vance",
            "password_hash": generate_password_hash("Admin@123"),
            "role": "admin",
            "assigned_store_id": "ALL",
            "status": "active",
            "created_at": now,
        },
        {
            "email": "nyc.manager@stylelane.com",
            "user_id": "USR-002",
            "full_name": "Maya Lin",
            "password_hash": generate_password_hash("Manager@123"),
            "role": "store_manager",
            "assigned_store_id": "STR-NYC-01",
            "status": "active",
            "created_at": now,
        },
        {
            "email": "la.manager@stylelane.com",
            "user_id": "USR-003",
            "full_name": "Devon Brooks",
            "password_hash": generate_password_hash("Manager@123"),
            "role": "store_manager",
            "assigned_store_id": "STR-LA-02",
            "status": "active",
            "created_at": now,
        },
        {
            "email": "warehouse@stylelane.com",
            "user_id": "USR-004",
            "full_name": "Carlos Mendez",
            "password_hash": generate_password_hash("Warehouse@123"),
            "role": "warehouse_staff",
            "assigned_store_id": "ALL",
            "status": "active",
            "created_at": now,
        },
    ]
    for user in users:
        db.put_item("users", user)

    store_names = {s["store_id"]: s["store_name"] for s in stores}
    sample_inventory = [
        ("STR-NYC-01", "SKU-SL-101", "Tailored Linen Blazer", "Outerwear", "StyleLane Studio", "M / Sand", 34, 12, 189.00, "Nordic Textile Group", "Aisle A-02"),
        ("STR-NYC-01", "SKU-SL-102", "Organic Cotton Trench Coat", "Outerwear", "StyleLane Studio", "L / Camel", 6, 10, 245.00, "Atelier Outerwear Co.", "Aisle A-04"),
        ("STR-NYC-01", "SKU-SL-103", "Selvedge Slim Denim", "Denim", "Vanguard Loom", "32 / Indigo", 0, 15, 138.00, "Pacific Denim Works", "Aisle B-01"),
        ("STR-NYC-01", "SKU-SL-104", "Italian Leather Crossbody", "Accessories", "Milano Craft", "One Size / Espresso", 22, 8, 210.00, "Milano Leathercraft", "Display C-01"),
        ("STR-LA-02", "SKU-SL-101", "Tailored Linen Blazer", "Outerwear", "StyleLane Studio", "M / Sand", 9, 10, 189.00, "Nordic Textile Group", "Rack L-03"),
        ("STR-LA-02", "SKU-SL-103", "Selvedge Slim Denim", "Denim", "Vanguard Loom", "32 / Indigo", 41, 15, 138.00, "Pacific Denim Works", "Rack L-07"),
        ("STR-LA-02", "SKU-SL-105", "Silk Resort Camp Shirt", "Tops", "Solstice Line", "M / Ivory", 28, 10, 115.00, "Solstice Apparel Ltd", "Rack L-02"),
        ("STR-LA-02", "SKU-SL-106", "Polarized Acetate Sunglasses", "Accessories", "Optik Lab", "One Size / Tortoise", 4, 8, 145.00, "Optik Lab Eyewear", "Case D-01"),
        ("STR-CHI-03", "SKU-SL-102", "Organic Cotton Trench Coat", "Outerwear", "StyleLane Studio", "L / Camel", 19, 10, 245.00, "Atelier Outerwear Co.", "Zone M-01"),
        ("STR-CHI-03", "SKU-SL-107", "Merino Ribbed Crewneck", "Knitwear", "Nordic Wool", "M / Charcoal", 7, 12, 128.00, "Nordic Textile Group", "Zone M-05"),
        ("STR-MIA-04", "SKU-SL-105", "Silk Resort Camp Shirt", "Tops", "Solstice Line", "M / Ivory", 46, 12, 115.00, "Solstice Apparel Ltd", "Bay B-02"),
        ("STR-MIA-04", "SKU-SL-104", "Italian Leather Crossbody", "Accessories", "Milano Craft", "One Size / Espresso", 0, 6, 210.00, "Milano Leathercraft", "Bay B-08"),
    ]

    for store_id, sku, name, cat, brand, variant, qty, reorder, price, supplier, shelf in sample_inventory:
        inv_id = f"{store_id}#{sku}"
        db.put_item(
            "inventory",
            {
                "inventory_id": inv_id,
                "store_id": store_id,
                "store_name": store_names[store_id],
                "sku": sku,
                "product_name": name,
                "category": cat,
                "brand": brand,
                "variant": variant,
                "quantity": qty,
                "reorder_level": reorder,
                "unit_price": price,
                "supplier": supplier,
                "shelf_location": shelf,
                "image_url": f"/product-image/{sku}?category={cat}",
                "stock_status": compute_stock_status(qty, reorder),
                "last_updated": now,
                "updated_by": "system-seed",
            },
        )

    shipments = [
        {
            "shipment_id": "SHP-2026-1001",
            "store_id": "STR-NYC-01",
            "store_name": store_names["STR-NYC-01"],
            "sku": "SKU-SL-103",
            "product_name": "Selvedge Slim Denim",
            "quantity_ordered": 30,
            "supplier": "Pacific Denim Works",
            "carrier": "FedEx Priority Freight",
            "tracking_number": "FX-9841-2204",
            "expected_delivery": "2026-12-18",
            "status": "In Transit",
            "created_by": "nyc.manager@stylelane.com",
            "created_at": now,
            "delivered_at": "",
        },
        {
            "shipment_id": "SHP-2026-1002",
            "store_id": "STR-NYC-01",
            "store_name": store_names["STR-NYC-01"],
            "sku": "SKU-SL-102",
            "product_name": "Organic Cotton Trench Coat",
            "quantity_ordered": 20,
            "supplier": "Atelier Outerwear Co.",
            "carrier": "UPS Supply Chain",
            "tracking_number": "1Z999AA101234",
            "expected_delivery": "2026-12-19",
            "status": "Pending",
            "created_by": "nyc.manager@stylelane.com",
            "created_at": now,
            "delivered_at": "",
        },
        {
            "shipment_id": "SHP-2026-1003",
            "store_id": "STR-LA-02",
            "store_name": store_names["STR-LA-02"],
            "sku": "SKU-SL-106",
            "product_name": "Polarized Acetate Sunglasses",
            "quantity_ordered": 25,
            "supplier": "Optik Lab Eyewear",
            "carrier": "DHL Express",
            "tracking_number": "DHL-55210088",
            "expected_delivery": "2026-12-17",
            "status": "Delayed",
            "created_by": "la.manager@stylelane.com",
            "created_at": now,
            "delivered_at": "",
        },
        {
            "shipment_id": "SHP-2026-1004",
            "store_id": "STR-MIA-04",
            "store_name": store_names["STR-MIA-04"],
            "sku": "SKU-SL-105",
            "product_name": "Silk Resort Camp Shirt",
            "quantity_ordered": 35,
            "supplier": "Solstice Apparel Ltd",
            "carrier": "FedEx Ground",
            "tracking_number": "FX-7712-9031",
            "expected_delivery": "2026-12-15",
            "status": "Delivered",
            "created_by": "admin@stylelane.com",
            "created_at": now,
            "delivered_at": now,
        },
    ]
    for shp in shipments:
        db.put_item("shipments", shp)

    alerts = [
        {
            "alert_id": "ALT-SEED-001",
            "inventory_id": "STR-NYC-01#SKU-SL-103",
            "store_id": "STR-NYC-01",
            "store_name": store_names["STR-NYC-01"],
            "sku": "SKU-SL-103",
            "product_name": "Selvedge Slim Denim",
            "current_qty": 0,
            "reorder_level": 15,
            "severity": "CRITICAL",
            "sns_message_id": "sim-sns-seed001",
            "sns_status": "LOCAL_SIMULATED",
            "message": "[CRITICAL] StyleLane Fifth Ave Flagship: Selvedge Slim Denim (SKU-SL-103) is OUT OF STOCK (0 units left, reorder threshold: 15).",
            "acknowledged": False,
            "acknowledged_by": "",
            "created_at": now,
        },
        {
            "alert_id": "ALT-SEED-002",
            "inventory_id": "STR-MIA-04#SKU-SL-104",
            "store_id": "STR-MIA-04",
            "store_name": store_names["STR-MIA-04"],
            "sku": "SKU-SL-104",
            "product_name": "Italian Leather Crossbody",
            "current_qty": 0,
            "reorder_level": 6,
            "severity": "CRITICAL",
            "sns_message_id": "sim-sns-seed002",
            "sns_status": "LOCAL_SIMULATED",
            "message": "[CRITICAL] StyleLane Brickell Plaza: Italian Leather Crossbody (SKU-SL-104) is OUT OF STOCK (0 units left, reorder threshold: 6).",
            "acknowledged": False,
            "acknowledged_by": "",
            "created_at": now,
        },
        {
            "alert_id": "ALT-SEED-003",
            "inventory_id": "STR-NYC-01#SKU-SL-102",
            "store_id": "STR-NYC-01",
            "store_name": store_names["STR-NYC-01"],
            "sku": "SKU-SL-102",
            "product_name": "Organic Cotton Trench Coat",
            "current_qty": 6,
            "reorder_level": 10,
            "severity": "WARNING",
            "sns_message_id": "sim-sns-seed003",
            "sns_status": "LOCAL_SIMULATED",
            "message": "[WARNING] StyleLane Fifth Ave Flagship: Organic Cotton Trench Coat (SKU-SL-102) dropped to 6 units (threshold: 10).",
            "acknowledged": False,
            "acknowledged_by": "",
            "created_at": now,
        },
        {
            "alert_id": "ALT-SEED-004",
            "inventory_id": "STR-LA-02#SKU-SL-106",
            "store_id": "STR-LA-02",
            "store_name": store_names["STR-LA-02"],
            "sku": "SKU-SL-106",
            "product_name": "Polarized Acetate Sunglasses",
            "current_qty": 4,
            "reorder_level": 8,
            "severity": "WARNING",
            "sns_message_id": "sim-sns-seed004",
            "sns_status": "LOCAL_SIMULATED",
            "message": "[WARNING] StyleLane Melrose Boutique: Polarized Acetate Sunglasses (SKU-SL-106) dropped to 4 units (threshold: 8).",
            "acknowledged": False,
            "acknowledged_by": "",
            "created_at": now,
        },
    ]
    for alert in alerts:
        db.put_item("alerts", alert)


# ---------------------------------------------------------------------------
# Business Logic: Stock Evaluation, SNS Triggers & RBAC Helpers
# ---------------------------------------------------------------------------
def compute_stock_status(quantity, reorder_level):
    """Determine shelf status label from quantity and reorder threshold."""
    if quantity <= 0:
        return "Out of Stock"
    if quantity <= reorder_level:
        return "Low Stock"
    return "In Stock"


def trigger_restock_alert_if_needed(item, actor_email):
    """Automatically publish an Amazon SNS alert and log in DynamoDB if stock is low/empty."""
    qty = int(item["quantity"])
    reorder = int(item["reorder_level"])

    if qty > reorder:
        # Resolve any open alerts for this SKU at this store now that shelf stock is healthy
        for existing in db.scan_items("alerts"):
            if existing.get("inventory_id") == item["inventory_id"] and not existing.get("acknowledged"):
                existing["acknowledged"] = True
                existing["severity"] = "RESOLVED"
                existing["acknowledged_by"] = f"auto-resolved ({actor_email})"
                db.put_item("alerts", existing)
        return None

    severity = "CRITICAL" if qty <= 0 else "WARNING"
    state_phrase = "is OUT OF STOCK" if qty <= 0 else f"dropped to {qty} units"
    subject = f"[StyleLane {severity}] Restock Needed: {item['product_name']} ({item['store_id']})"
    message = (
        f"[{severity}] {item['store_name']} ({item['store_id']}): "
        f"{item['product_name']} ({item['sku']}) {state_phrase} "
        f"(reorder threshold: {reorder}). Triggered by {actor_email} at {utc_now_iso()}."
    )

    sns_result = db.publish_sns(subject, message)
    alert_record = {
        "alert_id": f"ALT-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:5].upper()}",
        "inventory_id": item["inventory_id"],
        "store_id": item["store_id"],
        "store_name": item["store_name"],
        "sku": item["sku"],
        "product_name": item["product_name"],
        "current_qty": qty,
        "reorder_level": reorder,
        "severity": severity,
        "sns_message_id": sns_result["sns_message_id"],
        "sns_status": sns_result["sns_status"],
        "message": message,
        "acknowledged": False,
        "acknowledged_by": "",
        "created_at": utc_now_iso(),
    }
    db.put_item("alerts", alert_record)
    return alert_record


def get_current_user():
    """Return active logged-in user record from session or None."""
    email = session.get("user_email")
    if not email:
        return None
    user = db.get_item("users", email)
    if not user or user.get("status") != "active":
        session.clear()
        return None
    return user


def can_manage_store(user, store_id):
    """Check whether user has write permissions for a specific retail store."""
    if not user:
        return False
    if user["role"] == "admin":
        return True
    if user["role"] == "store_manager":
        return user.get("assigned_store_id") == store_id
    return False


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not get_current_user():
            flash("Please sign in to access StyleLane Inventory Cloud.", "warning")
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)

    return wrapped


def role_required(*allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user:
                flash("Please sign in first.", "warning")
                return redirect(url_for("login"))
            if user.get("role") not in allowed_roles:
                flash("Access denied: your role does not have permission for this action.", "error")
                return redirect(url_for("dashboard"))
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


@app.context_processor
def inject_global_context():
    """Expose current user, mode badge, and unread alert count to all templates."""
    user = get_current_user()
    unread_alerts = 0
    if user:
        alerts = db.scan_items("alerts")
        unread_alerts = sum(
            1
            for a in alerts
            if not a.get("acknowledged")
            and (user["role"] != "store_manager" or a.get("store_id") == user.get("assigned_store_id"))
        )
    return {
        "current_user": user,
        "role_labels": ROLE_LABELS,
        "app_mode": db.mode,
        "aws_region": AWS_REGION,
        "unread_alert_count": unread_alerts,
    }


# ---------------------------------------------------------------------------
# Authentication Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    if get_current_user():
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = db.get_item("users", email)

        if not user or not check_password_hash(user["password_hash"], password):
            flash("Invalid email or password. Please verify your credentials.", "error")
            return render_template("login.html")

        if user.get("status") != "active":
            flash("This account is deactivated. Contact your StyleLane Administrator.", "error")
            return render_template("login.html")

        session["user_email"] = user["email"]
        flash(f"Welcome back, {user['full_name']} ({ROLE_LABELS.get(user['role'], user['role'])}).", "success")
        return redirect(url_for("dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been signed out securely.", "info")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    stores = sorted(db.scan_items("stores"), key=lambda s: s["store_id"])
    inventory = db.scan_items("inventory")
    shipments = sorted(db.scan_items("shipments"), key=lambda s: s.get("created_at", ""), reverse=True)
    alerts = sorted(db.scan_items("alerts"), key=lambda a: a.get("created_at", ""), reverse=True)

    user = get_current_user()
    scoped_store_id = user.get("assigned_store_id") if user["role"] == "store_manager" else None

    total_units = sum(int(i["quantity"]) for i in inventory)
    total_value = sum(int(i["quantity"]) * float(i["unit_price"]) for i in inventory)
    low_or_out = [i for i in inventory if i["stock_status"] in ("Low Stock", "Out of Stock")]
    active_shipments = [s for s in shipments if s["status"] in ("Pending", "In Transit", "Delayed")]
    open_alerts = [a for a in alerts if not a.get("acknowledged")]

    sku_image_map = {}
    for i in inventory:
        i["image_url"] = resolve_item_image(i)
        sku_image_map.setdefault(i["sku"], i["image_url"])
    for shp in active_shipments:
        shp["image_url"] = sku_image_map.get(shp["sku"], f"/product-image/{shp['sku']}")

    # Per-store health summary for the multi-store visibility chart
    store_health = []
    for st in stores:
        st_items = [i for i in inventory if i["store_id"] == st["store_id"]]
        in_cnt = sum(1 for i in st_items if i["stock_status"] == "In Stock")
        low_cnt = sum(1 for i in st_items if i["stock_status"] == "Low Stock")
        out_cnt = sum(1 for i in st_items if i["stock_status"] == "Out of Stock")
        units = sum(int(i["quantity"]) for i in st_items)
        val = sum(int(i["quantity"]) * float(i["unit_price"]) for i in st_items)
        store_health.append(
            {
                "store_id": st["store_id"],
                "store_name": st["store_name"],
                "city": st["city"],
                "total_skus": len(st_items),
                "total_units": units,
                "valuation": val,
                "in_stock": in_cnt,
                "low_stock": low_cnt,
                "out_of_stock": out_cnt,
                "is_user_store": st["store_id"] == scoped_store_id,
            }
        )

    return render_template(
        "dashboard.html",
        kpis={
            "total_skus": len(inventory),
            "total_units": total_units,
            "total_value": total_value,
            "low_stock_count": len(low_or_out),
            "active_shipments_count": len(active_shipments),
            "open_alerts_count": len(open_alerts),
            "stores_count": len(stores),
        },
        store_health=store_health,
        low_stock_items=sorted(low_or_out, key=lambda i: int(i["quantity"]))[:6],
        recent_alerts=alerts[:5],
        active_shipments=active_shipments[:5],
        all_inventory=sorted(inventory, key=lambda i: (i["store_id"], i["sku"])),
    )


# ---------------------------------------------------------------------------
# Multi-Store Inventory Management
# ---------------------------------------------------------------------------
@app.route("/inventory")
@login_required
def inventory():
    user = get_current_user()
    stores = sorted(db.scan_items("stores"), key=lambda s: s["store_id"])
    items = db.scan_items("inventory")

    selected_store = request.args.get("store_id", "ALL")
    selected_status = request.args.get("status", "ALL")
    selected_category = request.args.get("category", "ALL")

    categories = sorted({i["category"] for i in items})

    filtered = items
    if selected_store != "ALL":
        filtered = [i for i in filtered if i["store_id"] == selected_store]
    if selected_status != "ALL":
        filtered = [i for i in filtered if i["stock_status"] == selected_status]
    if selected_category != "ALL":
        filtered = [i for i in filtered if i["category"] == selected_category]

    filtered = sorted(filtered, key=lambda i: (i["store_id"], i["sku"]))

    # Annotate edit permission and resolved product image per item
    for item in filtered:
        item["can_edit"] = can_manage_store(user, item["store_id"])
        item["image_url"] = resolve_item_image(item)

    # Multi-store SKU comparison summary
    sku_matrix = {}
    for item in items:
        img = resolve_item_image(item)
        entry = sku_matrix.setdefault(
            item["sku"],
            {
                "sku": item["sku"],
                "product_name": item["product_name"],
                "image_url": img,
                "stores": {},
                "total_qty": 0,
            },
        )
        entry["stores"][item["store_id"]] = {
            "qty": int(item["quantity"]),
            "status": item["stock_status"],
        }
        entry["total_qty"] += int(item["quantity"])

    return render_template(
        "inventory.html",
        items=filtered,
        stores=stores,
        categories=categories,
        selected_store=selected_store,
        selected_status=selected_status,
        selected_category=selected_category,
        sku_matrix=sorted(sku_matrix.values(), key=lambda x: x["sku"]),
    )


@app.route("/inventory/add", methods=["POST"])
@role_required("admin", "store_manager")
def add_inventory_item():
    user = get_current_user()
    store_id = request.form.get("store_id", "").strip()
    sku = request.form.get("sku", "").strip().upper()
    product_name = request.form.get("product_name", "").strip()
    category = request.form.get("category", "Apparel").strip()
    brand = request.form.get("brand", "StyleLane Studio").strip()
    variant = request.form.get("variant", "Standard").strip()
    supplier = request.form.get("supplier", "Primary Supplier").strip()
    shelf_location = request.form.get("shelf_location", "Main Floor").strip()
    image_url = sanitize_image_url(request.form.get("image_url", ""), sku, category)

    if not can_manage_store(user, store_id):
        flash("You can only add products to your assigned store.", "error")
        return redirect(url_for("inventory"))

    store = db.get_item("stores", store_id)
    if not store or not sku or not product_name:
        flash("Store, SKU, and Product Name are required.", "error")
        return redirect(url_for("inventory"))

    try:
        quantity = max(0, int(request.form.get("quantity", 0)))
        reorder_level = max(1, int(request.form.get("reorder_level", 10)))
        unit_price = max(0.0, float(request.form.get("unit_price", 0)))
    except ValueError:
        flash("Quantity, reorder level, and unit price must be valid numbers.", "error")
        return redirect(url_for("inventory"))

    inventory_id = f"{store_id}#{sku}"
    if db.get_item("inventory", inventory_id):
        flash(f"{sku} already exists in {store['store_name']}. Use Adjust Stock instead.", "warning")
        return redirect(url_for("inventory"))

    item = {
        "inventory_id": inventory_id,
        "store_id": store_id,
        "store_name": store["store_name"],
        "sku": sku,
        "product_name": product_name,
        "category": category,
        "brand": brand,
        "variant": variant,
        "quantity": quantity,
        "reorder_level": reorder_level,
        "unit_price": round(unit_price, 2),
        "supplier": supplier,
        "shelf_location": shelf_location,
        "image_url": image_url,
        "stock_status": compute_stock_status(quantity, reorder_level),
        "last_updated": utc_now_iso(),
        "updated_by": user["email"],
    }
    db.put_item("inventory", item)
    alert = trigger_restock_alert_if_needed(item, user["email"])

    msg = f"Added {product_name} ({sku}) to {store['store_name']}."
    if alert:
        msg += f" Low-stock SNS alert triggered ({alert['sns_status']})."
    flash(msg, "success")
    return redirect(url_for("inventory"))


@app.route("/inventory/adjust", methods=["POST"])
@role_required("admin", "store_manager")
def adjust_inventory_stock():
    user = get_current_user()
    inventory_id = request.form.get("inventory_id", "").strip()
    item = db.get_item("inventory", inventory_id)
    if not item:
        flash("Inventory item not found.", "error")
        return redirect(url_for("inventory"))

    if not can_manage_store(user, item["store_id"]):
        flash("Access denied: you can only modify stock at your assigned store.", "error")
        return redirect(url_for("inventory"))

    mode = request.form.get("adjust_mode", "delta")
    try:
        amount = int(request.form.get("amount", 0))
    except ValueError:
        flash("Please enter a valid integer stock quantity.", "error")
        return redirect(url_for("inventory"))

    old_qty = int(item["quantity"])
    if mode == "set":
        new_qty = max(0, amount)
    elif mode == "sale":
        new_qty = max(0, old_qty - abs(amount))
    else:
        new_qty = max(0, old_qty + amount)

    item["quantity"] = new_qty
    item["stock_status"] = compute_stock_status(new_qty, int(item["reorder_level"]))
    item["last_updated"] = utc_now_iso()
    item["updated_by"] = user["email"]
    db.put_item("inventory", item)

    alert = trigger_restock_alert_if_needed(item, user["email"])
    if alert:
        flash(
            f"Stock updated ({old_qty} -> {new_qty}). Automated {alert['severity']} alert published via {alert['sns_status']}!",
            "warning",
        )
    else:
        flash(f"Updated {item['product_name']} stock at {item['store_id']}: {old_qty} -> {new_qty} units.", "success")

    next_page = request.form.get("next", "inventory")
    return redirect(url_for(next_page if next_page in ("dashboard", "inventory") else "inventory"))


@app.route("/inventory/update", methods=["POST"])
@role_required("admin", "store_manager")
def update_inventory_details():
    user = get_current_user()
    inventory_id = request.form.get("inventory_id", "").strip()
    item = db.get_item("inventory", inventory_id)
    if not item:
        flash("Inventory item not found.", "error")
        return redirect(url_for("inventory"))

    if not can_manage_store(user, item["store_id"]):
        flash("Access denied: you can only edit items in your assigned store.", "error")
        return redirect(url_for("inventory"))

    try:
        reorder_level = max(1, int(request.form.get("reorder_level", item["reorder_level"])))
        unit_price = max(0.0, float(request.form.get("unit_price", item["unit_price"])))
    except ValueError:
        flash("Invalid price or reorder threshold.", "error")
        return redirect(url_for("inventory"))

    item["reorder_level"] = reorder_level
    item["unit_price"] = round(unit_price, 2)
    item["shelf_location"] = request.form.get("shelf_location", item["shelf_location"]).strip()
    item["supplier"] = request.form.get("supplier", item["supplier"]).strip()
    raw_image = request.form.get("image_url", None)
    if raw_image is not None:
        item["image_url"] = sanitize_image_url(raw_image, item["sku"], item.get("category", "Apparel"))
    item["stock_status"] = compute_stock_status(int(item["quantity"]), reorder_level)
    item["last_updated"] = utc_now_iso()
    item["updated_by"] = user["email"]
    db.put_item("inventory", item)
    trigger_restock_alert_if_needed(item, user["email"])

    flash(f"Updated product settings for {item['product_name']} ({item['sku']}).", "success")
    return redirect(url_for("inventory"))


@app.route("/inventory/delete", methods=["POST"])
@role_required("admin", "store_manager")
def delete_inventory_item():
    user = get_current_user()
    inventory_id = request.form.get("inventory_id", "").strip()
    item = db.get_item("inventory", inventory_id)
    if not item:
        flash("Item not found.", "error")
        return redirect(url_for("inventory"))

    if not can_manage_store(user, item["store_id"]):
        flash("Access denied for this store.", "error")
        return redirect(url_for("inventory"))

    db.delete_item("inventory", inventory_id)
    flash(f"Removed {item['product_name']} ({item['sku']}) from {item['store_name']}.", "info")
    return redirect(url_for("inventory"))


# ---------------------------------------------------------------------------
# Shipment Tracking & Automated Shelf Replenishment
# ---------------------------------------------------------------------------
@app.route("/shipments")
@login_required
def shipments():
    user = get_current_user()
    stores = sorted(db.scan_items("stores"), key=lambda s: s["store_id"])
    inventory_items = sorted(db.scan_items("inventory"), key=lambda i: (i["store_id"], i["sku"]))
    all_shipments = sorted(db.scan_items("shipments"), key=lambda s: s.get("created_at", ""), reverse=True)

    status_filter = request.args.get("status", "ALL")
    if status_filter != "ALL":
        filtered_shipments = [s for s in all_shipments if s["status"] == status_filter]
    else:
        filtered_shipments = all_shipments

    sku_image_map = {}
    for inv in inventory_items:
        sku_image_map.setdefault(inv["sku"], resolve_item_image(inv))
    for shp in filtered_shipments:
        shp["image_url"] = sku_image_map.get(shp["sku"], f"/product-image/{shp['sku']}")

    prefill_store = request.args.get("store_id", "")
    prefill_sku = request.args.get("sku", "")

    return render_template(
        "shipments.html",
        shipments=filtered_shipments,
        stores=stores,
        inventory_items=inventory_items,
        statuses=SHIPMENT_STATUSES,
        status_filter=status_filter,
        prefill_store=prefill_store,
        prefill_sku=prefill_sku,
        can_create_shipment=user["role"] in ("admin", "store_manager", "warehouse_staff"),
        can_update_transit=user["role"] in ("admin", "warehouse_staff"),
    )


@app.route("/shipments/add", methods=["POST"])
@role_required("admin", "store_manager", "warehouse_staff")
def add_shipment():
    user = get_current_user()
    store_id = request.form.get("store_id", "").strip()
    sku = request.form.get("sku", "").strip().upper()
    product_name = request.form.get("product_name", "").strip()
    supplier = request.form.get("supplier", "Primary Distribution Center").strip()
    carrier = request.form.get("carrier", "FedEx Freight").strip()
    tracking_number = request.form.get("tracking_number", "").strip() or f"TRK-{uuid.uuid4().hex[:8].upper()}"
    expected_delivery = request.form.get("expected_delivery", "").strip()

    if user["role"] == "store_manager" and user.get("assigned_store_id") != store_id:
        flash("Store Managers can only request restock shipments for their assigned store.", "error")
        return redirect(url_for("shipments"))

    store = db.get_item("stores", store_id)
    if not store or not sku:
        flash("Valid store and SKU are required.", "error")
        return redirect(url_for("shipments"))

    # Auto-lookup product name/supplier from store inventory if omitted
    inv_item = db.get_item("inventory", f"{store_id}#{sku}")
    if inv_item:
        product_name = product_name or inv_item["product_name"]
        supplier = supplier or inv_item["supplier"]

    if not product_name:
        flash("Product name is required for a new SKU shipment.", "error")
        return redirect(url_for("shipments"))

    try:
        qty_ordered = max(1, int(request.form.get("quantity_ordered", 10)))
    except ValueError:
        flash("Quantity ordered must be a positive integer.", "error")
        return redirect(url_for("shipments"))

    shipment_id = f"SHP-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
    shipment = {
        "shipment_id": shipment_id,
        "store_id": store_id,
        "store_name": store["store_name"],
        "sku": sku,
        "product_name": product_name,
        "quantity_ordered": qty_ordered,
        "supplier": supplier,
        "carrier": carrier,
        "tracking_number": tracking_number,
        "expected_delivery": expected_delivery or "TBD",
        "status": "Pending",
        "created_by": user["email"],
        "created_at": utc_now_iso(),
        "delivered_at": "",
    }
    db.put_item("shipments", shipment)
    flash(f"Created restock shipment {shipment_id} ({qty_ordered}x {product_name}) for {store['store_name']}.", "success")
    return redirect(url_for("shipments"))


@app.route("/shipments/update-status", methods=["POST"])
@role_required("admin", "warehouse_staff", "store_manager")
def update_shipment_status():
    user = get_current_user()
    shipment_id = request.form.get("shipment_id", "").strip()
    new_status = request.form.get("status", "").strip()

    shipment = db.get_item("shipments", shipment_id)
    if not shipment or new_status not in SHIPMENT_STATUSES:
        flash("Invalid shipment or status.", "error")
        return redirect(url_for("shipments"))

    if user["role"] == "store_manager":
        if user.get("assigned_store_id") != shipment["store_id"] or new_status != "Delivered":
            flash("Store Managers may only confirm receipt (Delivered) for their own store.", "error")
            return redirect(url_for("shipments"))

    previous_status = shipment["status"]
    if previous_status == "Delivered" and new_status == "Delivered":
        flash("Shipment was already marked as Delivered and restocked.", "info")
        return redirect(url_for("shipments"))

    shipment["status"] = new_status
    if new_status == "Delivered":
        shipment["delivered_at"] = utc_now_iso()

        # Automatically replenish store inventory on delivery
        inv_id = f"{shipment['store_id']}#{shipment['sku']}"
        inv_item = db.get_item("inventory", inv_id)
        added_qty = int(shipment["quantity_ordered"])
        if inv_item:
            inv_item["quantity"] = int(inv_item["quantity"]) + added_qty
            inv_item["stock_status"] = compute_stock_status(inv_item["quantity"], int(inv_item["reorder_level"]))
            inv_item["last_updated"] = utc_now_iso()
            inv_item["updated_by"] = user["email"]
            db.put_item("inventory", inv_item)
            trigger_restock_alert_if_needed(inv_item, user["email"])
        else:
            new_item = {
                "inventory_id": inv_id,
                "store_id": shipment["store_id"],
                "store_name": shipment["store_name"],
                "sku": shipment["sku"],
                "product_name": shipment["product_name"],
                "category": "Apparel",
                "brand": "StyleLane Studio",
                "variant": "Standard",
                "quantity": added_qty,
                "reorder_level": 10,
                "unit_price": 120.00,
                "supplier": shipment["supplier"],
                "shelf_location": "Receiving Bay",
                "image_url": f"/product-image/{shipment['sku']}?category=Apparel",
                "stock_status": compute_stock_status(added_qty, 10),
                "last_updated": utc_now_iso(),
                "updated_by": user["email"],
            }
            db.put_item("inventory", new_item)

        sns_res = db.publish_sns(
            f"[StyleLane Restocked] {shipment['product_name']} delivered to {shipment['store_id']}",
            (
                f"Shipment {shipment['shipment_id']} delivered {added_qty} units of "
                f"{shipment['product_name']} ({shipment['sku']}) to {shipment['store_name']}. "
                f"Confirmed by {user['email']}."
            ),
        )
        db.put_item("shipments", shipment)
        flash(
            f"Shipment {shipment_id} delivered! Added +{added_qty} units to {shipment['store_name']} shelf inventory ({sns_res['sns_status']}).",
            "success",
        )
        return redirect(url_for("shipments"))

    db.put_item("shipments", shipment)
    flash(f"Shipment {shipment_id} status updated to {new_status}.", "success")
    return redirect(url_for("shipments"))


# ---------------------------------------------------------------------------
# Multi-Store Directory
# ---------------------------------------------------------------------------
@app.route("/stores")
@login_required
def stores():
    all_stores = sorted(db.scan_items("stores"), key=lambda s: s["store_id"])
    inventory = db.scan_items("inventory")
    shipments = db.scan_items("shipments")
    alerts = db.scan_items("alerts")

    enriched = []
    for st in all_stores:
        st_inv = [i for i in inventory if i["store_id"] == st["store_id"]]
        st_shp = [s for s in shipments if s["store_id"] == st["store_id"] and s["status"] != "Delivered"]
        st_alt = [a for a in alerts if a["store_id"] == st["store_id"] and not a.get("acknowledged")]
        enriched.append(
            {
                **st,
                "sku_count": len(st_inv),
                "total_units": sum(int(i["quantity"]) for i in st_inv),
                "valuation": sum(int(i["quantity"]) * float(i["unit_price"]) for i in st_inv),
                "low_count": sum(1 for i in st_inv if i["stock_status"] != "In Stock"),
                "active_shipments": len(st_shp),
                "open_alerts": len(st_alt),
            }
        )

    return render_template("stores.html", stores=enriched)


@app.route("/stores/add", methods=["POST"])
@role_required("admin")
def add_store():
    store_id = request.form.get("store_id", "").strip().upper()
    store_name = request.form.get("store_name", "").strip()
    city = request.form.get("city", "").strip()
    state = request.form.get("state", "").strip().upper()
    address = request.form.get("address", "").strip()
    manager_name = request.form.get("manager_name", "").strip()
    manager_email = request.form.get("manager_email", "").strip().lower()
    phone = request.form.get("phone", "").strip()

    if not store_id or not store_name or not city:
        flash("Store ID, Store Name, and City are required.", "error")
        return redirect(url_for("stores"))

    if db.get_item("stores", store_id):
        flash(f"Store ID {store_id} already exists.", "warning")
        return redirect(url_for("stores"))

    db.put_item(
        "stores",
        {
            "store_id": store_id,
            "store_name": store_name,
            "city": city,
            "state": state,
            "address": address,
            "manager_name": manager_name or "Unassigned",
            "manager_email": manager_email,
            "phone": phone,
            "status": "operational",
            "created_at": utc_now_iso(),
        },
    )
    flash(f"Registered new retail location: {store_name} ({store_id}).", "success")
    return redirect(url_for("stores"))


# ---------------------------------------------------------------------------
# Automated SNS Restock Alerts
# ---------------------------------------------------------------------------
@app.route("/alerts")
@login_required
def alerts():
    user = get_current_user()
    all_alerts = sorted(db.scan_items("alerts"), key=lambda a: a.get("created_at", ""), reverse=True)
    severity_filter = request.args.get("severity", "ALL")

    if severity_filter != "ALL":
        filtered = [a for a in all_alerts if a["severity"] == severity_filter]
    else:
        filtered = all_alerts

    inventory_items = db.scan_items("inventory")
    sku_image_map = {}
    for inv in inventory_items:
        sku_image_map.setdefault(inv["sku"], resolve_item_image(inv))

    for a in filtered:
        a["can_ack"] = user["role"] == "admin" or (
            user["role"] == "store_manager" and a["store_id"] == user.get("assigned_store_id")
        )
        a["image_url"] = (
            "" if a.get("sku") == "SNS-TEST" else sku_image_map.get(a.get("sku", ""), f"/product-image/{a.get('sku', 'SKU')}")
        )

    return render_template(
        "alerts.html",
        alerts=filtered,
        severity_filter=severity_filter,
        sns_topic_arn=SNS_TOPIC_ARN,
        is_sns_configured=is_real_sns_arn(SNS_TOPIC_ARN),
    )


@app.route("/alerts/acknowledge", methods=["POST"])
@role_required("admin", "store_manager")
def acknowledge_alert():
    user = get_current_user()
    alert_id = request.form.get("alert_id", "").strip()
    alert = db.get_item("alerts", alert_id)
    if not alert:
        flash("Alert not found.", "error")
        return redirect(url_for("alerts"))

    if user["role"] == "store_manager" and alert["store_id"] != user.get("assigned_store_id"):
        flash("You can only acknowledge alerts for your assigned store.", "error")
        return redirect(url_for("alerts"))

    alert["acknowledged"] = True
    alert["acknowledged_by"] = user["email"]
    db.put_item("alerts", alert)
    flash(f"Alert {alert_id} acknowledged.", "success")
    return redirect(url_for("alerts"))


@app.route("/alerts/test-sns", methods=["POST"])
@role_required("admin")
def test_sns_broadcast():
    user = get_current_user()
    custom_msg = request.form.get("message", "").strip() or (
        f"Test automated retail inventory alert triggered by {user['email']} at {utc_now_iso()}."
    )
    subject = "StyleLane Cloud Inventory — Manual SNS Test Alert"
    result = db.publish_sns(subject, custom_msg)

    db.put_item(
        "alerts",
        {
            "alert_id": f"ALT-TEST-{uuid.uuid4().hex[:6].upper()}",
            "inventory_id": "SYSTEM#SNS-TEST",
            "store_id": "ALL",
            "store_name": "All StyleLane Stores",
            "sku": "SNS-TEST",
            "product_name": "SNS Notification Check",
            "current_qty": 0,
            "reorder_level": 0,
            "severity": "INFO",
            "sns_message_id": result["sns_message_id"],
            "sns_status": result["sns_status"],
            "message": custom_msg,
            "acknowledged": True,
            "acknowledged_by": user["email"],
            "created_at": utc_now_iso(),
        },
    )
    flash(f"SNS broadcast executed ({result['sns_status']}) — Message ID: {result['sns_message_id']}", "info")
    next_page = request.form.get("next", "alerts")
    return redirect(url_for("aws_status" if next_page == "aws_status" else "alerts"))


# ---------------------------------------------------------------------------
# Centralized Role-Based User Administration (Admin Only)
# ---------------------------------------------------------------------------
@app.route("/users")
@role_required("admin")
def users():
    all_users = sorted(db.scan_items("users"), key=lambda u: u.get("user_id", u["email"]))
    all_stores = sorted(db.scan_items("stores"), key=lambda s: s["store_id"])
    store_map = {s["store_id"]: s["store_name"] for s in all_stores}
    return render_template("users.html", users=all_users, stores=all_stores, store_map=store_map)


@app.route("/users/add", methods=["POST"])
@role_required("admin")
def add_user():
    email = request.form.get("email", "").strip().lower()
    full_name = request.form.get("full_name", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "store_manager").strip()
    assigned_store_id = request.form.get("assigned_store_id", "ALL").strip()

    if not email or not full_name or len(password) < 6:
        flash("Email, full name, and a password of at least 6 characters are required.", "error")
        return redirect(url_for("users"))

    if role not in ROLE_LABELS:
        flash("Invalid role selected.", "error")
        return redirect(url_for("users"))

    if db.get_item("users", email):
        flash(f"User with email {email} already exists.", "warning")
        return redirect(url_for("users"))

    if role != "store_manager":
        assigned_store_id = "ALL"

    new_user = {
        "email": email,
        "user_id": f"USR-{uuid.uuid4().hex[:6].upper()}",
        "full_name": full_name,
        "password_hash": generate_password_hash(password),
        "role": role,
        "assigned_store_id": assigned_store_id,
        "status": "active",
        "created_at": utc_now_iso(),
    }
    db.put_item("users", new_user)
    flash(f"Created {ROLE_LABELS[role]} account for {full_name} ({email}).", "success")
    return redirect(url_for("users"))


@app.route("/users/update-role", methods=["POST"])
@role_required("admin")
def update_user_role():
    actor = get_current_user()
    target_email = request.form.get("email", "").strip().lower()
    role = request.form.get("role", "").strip()
    assigned_store_id = request.form.get("assigned_store_id", "ALL").strip()
    status = request.form.get("status", "active").strip()

    target = db.get_item("users", target_email)
    if not target or role not in ROLE_LABELS or status not in ("active", "inactive"):
        flash("Invalid user or role update parameters.", "error")
        return redirect(url_for("users"))

    if target_email == actor["email"] and (role != "admin" or status != "active"):
        flash("Safety check: you cannot demote or deactivate your own active Admin account.", "warning")
        return redirect(url_for("users"))

    target["role"] = role
    target["assigned_store_id"] = assigned_store_id if role == "store_manager" else "ALL"
    target["status"] = status
    db.put_item("users", target)
    flash(f"Updated permissions for {target['full_name']} -> {ROLE_LABELS[role]} ({status}).", "success")
    return redirect(url_for("users"))


# ---------------------------------------------------------------------------
# AWS Cloud Diagnostics, DynamoDB Guide, SNS Subscription & EC2 Support
# ---------------------------------------------------------------------------
@app.route("/aws-status")
@role_required("admin")
def aws_status():
    diagnostics = db.get_diagnostics()
    return render_template(
        "aws_guide.html",
        diag=diagnostics,
        default_alert_email=DEFAULT_ALERT_EMAIL,
    )


@app.route("/aws-status/verify", methods=["POST"])
@role_required("admin")
def verify_aws_status():
    db.reload_from_env()
    report = db.verify_live_aws()
    if report["ok"]:
        flash(
            f"AWS Verified! Connected to account {report['identity']['account']} ({AWS_REGION}), "
            f"all 5 DynamoDB tables ACTIVE, SNS {'ready' if report['sns_ok'] else 'topic not configured yet'}.",
            "success",
        )
    elif report["sts_ok"]:
        flash(report["error"], "warning")
    else:
        flash(
            report["error"] or "AWS credentials not found. Add IAM keys below or attach an EC2 IAM Role.",
            "error",
        )
    return redirect(url_for("aws_status"))


@app.route("/aws-status/connect-env", methods=["POST"])
@role_required("admin")
def connect_aws_env():
    access_key = request.form.get("aws_access_key_id", "").strip()
    secret_key = request.form.get("aws_secret_access_key", "").strip()
    region = request.form.get("aws_region", "us-east-1").strip() or "us-east-1"
    alert_email = request.form.get("alert_email", DEFAULT_ALERT_EMAIL).strip()
    sns_arn = request.form.get("sns_topic_arn", "").strip()

    updates = {
        "APP_MODE": "auto",
        "AWS_REGION": region,
        "SNS_ALERT_EMAIL": alert_email or DEFAULT_ALERT_EMAIL,
    }
    if access_key and secret_key:
        updates["AWS_ACCESS_KEY_ID"] = access_key
        updates["AWS_SECRET_ACCESS_KEY"] = secret_key
    if sns_arn:
        updates["SNS_TOPIC_ARN"] = sns_arn

    save_env_values(updates)
    db.reload_from_env()
    report = db.verify_live_aws()

    if report["ok"]:
        flash(
            f"Connected & verified AWS account {report['identity']['account']} in {region}! "
            "All 5 DynamoDB tables are ACTIVE.",
            "success",
        )
    elif report["sts_ok"]:
        flash(
            f"AWS IAM credentials verified (Account {report['identity']['account']})! "
            "Click 'Provision Tables & SNS' to create any missing DynamoDB tables and subscribe your Gmail.",
            "info",
        )
    else:
        flash(
            f"Saved settings to .env, but AWS authentication failed: {report['error']}",
            "error",
        )
    return redirect(url_for("aws_status"))


@app.route("/aws-status/provision", methods=["POST"])
@role_required("admin")
def provision_aws_stack():
    alert_email = request.form.get("alert_email", DEFAULT_ALERT_EMAIL).strip()
    try:
        res = db.provision_aws_resources(alert_email=alert_email)
        created_count = len(res["created_tables"])
        msg = (
            f"AWS Provisioned! Created {created_count} DynamoDB table(s), "
            f"SNS Topic ready ({res['topic_arn']}).{res['sub_msg']}"
        )
        flash(msg, "success")
    except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
        flash(f"Provisioning failed: {exc}", "error")
    return redirect(url_for("aws_status"))


@app.route("/product-image/<sku>")
def product_image(sku):
    """Serve clean studio-styled SVG product artwork with zero static/ directory."""
    category = request.args.get("category", "Apparel")
    name = request.args.get("name", "")
    svg_xml = render_product_svg(sku, category=category, name=name)
    return Response(
        svg_xml,
        mimetype="image/svg+xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.route("/aws-status/subscribe-sns", methods=["POST"])
@role_required("admin")
def subscribe_sns_email():
    email = request.form.get("endpoint", "").strip()
    if not email or "@" not in email:
        flash("Please provide a valid email address for SNS subscription.", "error")
        return redirect(url_for("aws_status"))

    if db.mode != "aws" or not is_real_sns_arn(SNS_TOPIC_ARN):
        flash(
            f"Local Demo Mode: In AWS mode, '{email}' would be subscribed to {SNS_TOPIC_ARN or 'your SNS Topic'}.",
            "info",
        )
        return redirect(url_for("aws_status"))

    try:
        db.sns_client.subscribe(TopicArn=SNS_TOPIC_ARN, Protocol="email", Endpoint=email)
        flash(f"Subscription request sent to {email}. Ask the recipient to confirm via AWS email.", "success")
    except (ClientError, BotoCoreError) as exc:
        flash(f"Failed to subscribe {email} to SNS: {exc}", "error")

    return redirect(url_for("aws_status"))


@app.route("/favicon.ico")
def favicon():
    """Avoid 404 console noise for browser favicon requests."""
    return "", 204


@app.route("/api/health")
def api_health():
    """Health check endpoint for Amazon EC2 / ALB target groups."""
    return jsonify(
        {
            "service": "StyleLane Retail Inventory Cloud",
            "status": "healthy",
            "mode": db.mode,
            "aws_region": AWS_REGION,
            "timestamp": utc_now_iso(),
        }
    )


# Seed initial dataset cleanly at startup if empty
seed_initial_data()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug)
