"""
MediStock: Cloud-Based Medical Inventory Management and Automated Stock Monitoring System.

Backend: Single-file Flask application integrating Amazon DynamoDB, Amazon SNS,
AWS IAM role-based authentication (via Boto3 default credential provider chain),
and a persistent Local Demo Mode stored in instance/demo_data.json.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import secrets
import tempfile
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# 1. Configuration & Logging
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("medistock")


def _load_or_create_session_secret() -> str:
    """Return SECRET_KEY from environment or a persisted local dev secret."""
    env_secret = os.environ.get("SECRET_KEY")
    if env_secret:
        return env_secret
    secret_path = INSTANCE_DIR / ".flask_secret"
    try:
        if secret_path.exists():
            val = secret_path.read_text(encoding="utf-8").strip()
            if len(val) >= 32:
                return val
        generated = secrets.token_hex(32)
        secret_path.write_text(generated, encoding="utf-8")
        try:
            os.chmod(secret_path, 0o600)
        except OSError:
            pass
        return generated
    except OSError:
        return secrets.token_hex(32)


class Config:
    """Non-secret application and AWS integration settings."""

    APP_NAME = "MediStock"
    APP_SUBTITLE = "Hospital Medical Inventory & Automated Stock Monitoring"
    SECRET_KEY = _load_or_create_session_secret()
    MEDISTOCK_MODE = os.environ.get("MEDISTOCK_MODE", "auto").strip().lower()
    AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1").strip()
    SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "").strip()
    EXPIRY_WARNING_DAYS = max(1, int(os.environ.get("EXPIRY_WARNING_DAYS", "30")))
    CRITICAL_RATIO = float(os.environ.get("CRITICAL_RATIO", "0.4"))
    LOCAL_DATA_FILE = Path(
        os.environ.get("LOCAL_DATA_FILE", str(INSTANCE_DIR / "demo_data.json"))
    )

    TABLES = {
        "medicines": os.environ.get("DYNAMODB_TABLE_MEDICINES", "medistock_medicines"),
        "movements": os.environ.get("DYNAMODB_TABLE_MOVEMENTS", "medistock_movements"),
        "alerts": os.environ.get("DYNAMODB_TABLE_ALERTS", "medistock_alerts"),
        "suppliers": os.environ.get("DYNAMODB_TABLE_SUPPLIERS", "medistock_suppliers"),
        "reorders": os.environ.get("DYNAMODB_TABLE_REORDERS", "medistock_reorders"),
        "users": os.environ.get("DYNAMODB_TABLE_USERS", "medistock_users"),
        "notifications": os.environ.get(
            "DYNAMODB_TABLE_NOTIFICATIONS", "medistock_notifications"
        ),
    }

    CATEGORIES = [
        "Analgesics",
        "Antibiotics",
        "Cardiovascular",
        "Diabetes & Endocrine",
        "Emergency & Critical Care",
        "Gastrointestinal",
        "IV Fluids & Electrolytes",
        "Respiratory",
        "Vaccines & Biologics",
        "Antiseptics & Wound Care",
    ]

    STORAGE_CONDITIONS = [
        "Room Temp (15-25°C)",
        "Refrigerated (2-8°C)",
        "Controlled Vault",
        "Cool Dry (<20°C)",
    ]

    UNITS = [
        "Vials",
        "Tablets",
        "Capsules",
        "Ampoules",
        "Bags (500mL)",
        "Bags (1000mL)",
        "Bottles",
        "Inhalers",
        "Prefilled Syringes",
        "Boxes",
    ]

    DEPARTMENTS = [
        "Central Pharmacy",
        "Emergency Department (ER)",
        "Intensive Care Unit (ICU)",
        "General Medicine Ward",
        "Surgical & OT",
        "Pediatrics Ward",
        "Cardiology Wing",
        "Outpatient Clinic (OPD)",
    ]

    VALID_ROLES = {"admin", "pharmacist", "nurse"}


# ---------------------------------------------------------------------------
# 2. Utility & Validation Helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today_iso() -> str:
    return date.today().isoformat()


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_dynamodb_value(obj: Any) -> Any:
    """Recursively convert floats to Decimal for DynamoDB compatibility."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return Decimal(str(round(obj, 4)))
    if isinstance(obj, dict):
        return {k: to_dynamodb_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_dynamodb_value(v) for v in obj]
    return obj


def from_dynamodb_value(obj: Any) -> Any:
    """Recursively convert DynamoDB Decimal values back to int/float for JSON."""
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    if isinstance(obj, dict):
        return {k: from_dynamodb_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [from_dynamodb_value(v) for v in obj]
    return obj


def csv_safe_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection characters in CSV exports."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def compute_medicine_status(
    med: dict[str, Any],
    warning_days: int | None = None,
) -> dict[str, Any]:
    """Attach derived stock & expiry status metadata to a medicine record."""
    if warning_days is None:
        warning_days = Config.EXPIRY_WARNING_DAYS

    qty = safe_int(med.get("quantity", 0))
    reorder_level = max(0, safe_int(med.get("reorder_level", 0)))
    unit_price = safe_float(med.get("unit_price", 0.0))

    if qty <= 0:
        stock_status = "OUT_OF_STOCK"
        stock_label = "Out of Stock"
    elif reorder_level > 0 and qty <= max(1, int(reorder_level * Config.CRITICAL_RATIO)):
        stock_status = "CRITICAL"
        stock_label = "Critical Stock"
    elif qty <= reorder_level:
        stock_status = "LOW_STOCK"
        stock_label = "Low Stock"
    else:
        stock_status = "IN_STOCK"
        stock_label = "In Stock"

    exp_date = parse_iso_date(med.get("expiry_date"))
    days_to_expiry: int | None = None
    expiry_status = "VALID"
    expiry_label = "Valid"
    if exp_date:
        days_to_expiry = (exp_date - date.today()).days
        if days_to_expiry < 0:
            expiry_status = "EXPIRED"
            expiry_label = "Expired"
        elif days_to_expiry <= warning_days:
            expiry_status = "EXPIRING_SOON"
            expiry_label = f"Expires in {days_to_expiry}d"
        elif days_to_expiry <= 90:
            expiry_status = "EXPIRING_QUARTER"
            expiry_label = f"Expires in {days_to_expiry}d"

    enriched = dict(med)
    enriched["quantity"] = qty
    enriched["reorder_level"] = reorder_level
    enriched["unit_price"] = round(unit_price, 2)
    enriched["stock_value"] = round(qty * unit_price, 2)
    enriched["stock_status"] = stock_status
    enriched["stock_label"] = stock_label
    enriched["days_to_expiry"] = days_to_expiry
    enriched["expiry_status"] = expiry_status
    enriched["expiry_label"] = expiry_label
    enriched["needs_attention"] = stock_status in (
        "OUT_OF_STOCK",
        "CRITICAL",
        "LOW_STOCK",
    ) or expiry_status in ("EXPIRED", "EXPIRING_SOON")
    return enriched


def validate_medicine_payload(data: dict[str, Any], partial: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize a medicine creation or update payload."""
    errors: list[str] = []
    cleaned: dict[str, Any] = {}

    required_fields = ["name", "sku", "category", "unit", "quantity", "reorder_level", "unit_price", "expiry_date"]
    if not partial:
        for field in required_fields:
            if field not in data or data[field] in (None, ""):
                errors.append(f"Field '{field}' is required.")

    str_fields = [
        ("name", 120),
        ("generic_name", 120),
        ("sku", 40),
        ("category", 60),
        ("manufacturer", 100),
        ("supplier_id", 64),
        ("supplier_name", 100),
        ("batch_number", 48),
        ("unit", 32),
        ("storage_condition", 60),
        ("location", 60),
        ("notes", 400),
    ]
    for field, max_len in str_fields:
        if field in data and data[field] is not None:
            val = str(data[field]).strip()
            if len(val) > max_len:
                errors.append(f"Field '{field}' must be at most {max_len} characters.")
            cleaned[field] = val

    if "sku" in cleaned and cleaned["sku"]:
        cleaned["sku"] = cleaned["sku"].upper()

    if "quantity" in data and data["quantity"] not in (None, ""):
        try:
            qty = int(data["quantity"])
            if qty < 0 or qty > 1_000_000:
                errors.append("Quantity must be between 0 and 1,000,000.")
            else:
                cleaned["quantity"] = qty
        except (TypeError, ValueError):
            errors.append("Quantity must be a whole number.")

    if "reorder_level" in data and data["reorder_level"] not in (None, ""):
        try:
            rl = int(data["reorder_level"])
            if rl < 0 or rl > 500_000:
                errors.append("Reorder level must be between 0 and 500,000.")
            else:
                cleaned["reorder_level"] = rl
        except (TypeError, ValueError):
            errors.append("Reorder level must be a whole number.")

    if "max_stock" in data and data["max_stock"] not in (None, ""):
        try:
            ms = int(data["max_stock"])
            if ms < 0 or ms > 2_000_000:
                errors.append("Max stock must be between 0 and 2,000,000.")
            else:
                cleaned["max_stock"] = ms
        except (TypeError, ValueError):
            errors.append("Max stock must be a whole number.")

    if "unit_price" in data and data["unit_price"] not in (None, ""):
        try:
            price = float(data["unit_price"])
            if price < 0 or price > 1_000_000:
                errors.append("Unit price must be between 0 and 1,000,000.")
            else:
                cleaned["unit_price"] = round(price, 2)
        except (TypeError, ValueError):
            errors.append("Unit price must be a valid number.")

    if "expiry_date" in data and data["expiry_date"] not in (None, ""):
        parsed = parse_iso_date(data["expiry_date"])
        if not parsed:
            errors.append("Expiry date must be in YYYY-MM-DD format.")
        else:
            cleaned["expiry_date"] = parsed.isoformat()

    if "prescription_required" in data:
        val = data["prescription_required"]
        cleaned["prescription_required"] = (
            val if isinstance(val, bool) else str(val).lower() in ("true", "1", "yes", "on")
        )

    return cleaned, errors


# ---------------------------------------------------------------------------
# 3. Seed Data Generator (Hospital Pharmacy Domain)
# ---------------------------------------------------------------------------


def build_initial_seed_data() -> dict[str, list[dict[str, Any]]]:
    """Generate realistic MediStock hospital pharmacy sample records."""
    today = date.today()
    now_iso = utc_now_iso()

    def rel_date(days: int) -> str:
        return (today + timedelta(days=days)).isoformat()

    def rel_ts(days_ago: int, hour: int, minute: int = 15) -> str:
        dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
        return dt.replace(hour=hour, minute=minute, second=0, microsecond=0).isoformat()

    suppliers = [
        {
            "supplier_id": "SUP-1001",
            "name": "Apex Pharma Distributors",
            "contact_person": "Dr. Kavita Rao",
            "email": "orders@apexpharma.example.com",
            "phone": "+91-80-4012-7700",
            "lead_time_days": 3,
            "address": "Plot 42, Pharma Park, Bengaluru",
            "status": "Active",
            "rating": 4.8,
            "created_at": rel_ts(90, 9),
        },
        {
            "supplier_id": "SUP-1002",
            "name": "MedLine BioSupply Pvt Ltd",
            "contact_person": "Rohan Deshmukh",
            "email": "supply@medlinebio.example.com",
            "phone": "+91-22-6740-1890",
            "lead_time_days": 5,
            "address": "B-14 Life Sciences Zone, Mumbai",
            "status": "Active",
            "rating": 4.6,
            "created_at": rel_ts(80, 10),
        },
        {
            "supplier_id": "SUP-1003",
            "name": "CureWell ColdChain Logistics",
            "contact_person": "Ananya Menon",
            "email": "coldchain@curewell.example.com",
            "phone": "+91-44-2981-5520",
            "lead_time_days": 2,
            "address": "Unit 7, Healthcare Hub, Chennai",
            "status": "Active",
            "rating": 4.9,
            "created_at": rel_ts(75, 11),
        },
        {
            "supplier_id": "SUP-1004",
            "name": "SteriCare IV Solutions",
            "contact_person": "Vikram Nair",
            "email": "dispatch@stericare.example.com",
            "phone": "+91-40-6632-4410",
            "lead_time_days": 4,
            "address": "Genome Valley Road, Hyderabad",
            "status": "Active",
            "rating": 4.5,
            "created_at": rel_ts(60, 14),
        },
        {
            "supplier_id": "SUP-1005",
            "name": "Zenith Generics & Surgical",
            "contact_person": "Priya Kulkarni",
            "email": "orders@zenithgenerics.example.com",
            "phone": "+91-20-2567-8890",
            "lead_time_days": 6,
            "address": "Sector 9, Industrial Estate, Pune",
            "status": "Active",
            "rating": 4.3,
            "created_at": rel_ts(50, 16),
        },
    ]

    medicines = [
        {
            "medicine_id": "MED-001",
            "sku": "AMX-500-CAP",
            "name": "Amoxicillin 500mg",
            "generic_name": "Amoxicillin Trihydrate",
            "category": "Antibiotics",
            "manufacturer": "Apex Labs",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "batch_number": "AMX26-084A",
            "unit": "Capsules",
            "quantity": 640,
            "reorder_level": 200,
            "max_stock": 1200,
            "unit_price": 0.45,
            "expiry_date": rel_date(290),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack A1 · Bin 04",
            "prescription_required": True,
            "notes": "Broad-spectrum beta-lactam antibiotic.",
            "created_at": rel_ts(45, 9),
            "updated_at": rel_ts(1, 10),
        },
        {
            "medicine_id": "MED-002",
            "sku": "INS-GLR-100",
            "name": "Insulin Glargine 100 IU/mL",
            "generic_name": "Insulin Glargine",
            "category": "Diabetes & Endocrine",
            "manufacturer": "BioCare",
            "supplier_id": "SUP-1003",
            "supplier_name": "CureWell ColdChain Logistics",
            "batch_number": "ING26-112C",
            "unit": "Prefilled Syringes",
            "quantity": 18,
            "reorder_level": 50,
            "max_stock": 180,
            "unit_price": 18.50,
            "expiry_date": rel_date(145),
            "storage_condition": "Refrigerated (2-8°C)",
            "location": "Cold Unit 2 · Shelf B",
            "prescription_required": True,
            "notes": "Maintain unbroken 2-8°C cold chain.",
            "created_at": rel_ts(40, 11),
            "updated_at": rel_ts(1, 15),
        },
        {
            "medicine_id": "MED-003",
            "sku": "EPI-1MG-AMP",
            "name": "Epinephrine 1mg/mL",
            "generic_name": "Adrenaline",
            "category": "Emergency & Critical Care",
            "manufacturer": "MedLine Bio",
            "supplier_id": "SUP-1002",
            "supplier_name": "MedLine BioSupply Pvt Ltd",
            "batch_number": "EPI26-009K",
            "unit": "Ampoules",
            "quantity": 14,
            "reorder_level": 40,
            "max_stock": 150,
            "unit_price": 4.75,
            "expiry_date": rel_date(19),
            "storage_condition": "Cool Dry (<20°C)",
            "location": "Crash Cart Central · C1",
            "prescription_required": True,
            "notes": "High-alert emergency resuscitation medication.",
            "created_at": rel_ts(38, 8),
            "updated_at": rel_ts(0, 7),
        },
        {
            "medicine_id": "MED-004",
            "sku": "PCM-500-TAB",
            "name": "Paracetamol 500mg",
            "generic_name": "Acetaminophen",
            "category": "Analgesics",
            "manufacturer": "Zenith Generics",
            "supplier_id": "SUP-1005",
            "supplier_name": "Zenith Generics & Surgical",
            "batch_number": "PCM26-441M",
            "unit": "Tablets",
            "quantity": 1850,
            "reorder_level": 500,
            "max_stock": 3000,
            "unit_price": 0.12,
            "expiry_date": rel_date(410),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack A2 · Bin 01",
            "prescription_required": False,
            "notes": "Standard antipyretic and analgesic stock.",
            "created_at": rel_ts(60, 10),
            "updated_at": rel_ts(2, 11),
        },
        {
            "medicine_id": "MED-005",
            "sku": "NS-09-500ML",
            "name": "Normal Saline 0.9% (500mL)",
            "generic_name": "Sodium Chloride 0.9% IV",
            "category": "IV Fluids & Electrolytes",
            "manufacturer": "SteriCare",
            "supplier_id": "SUP-1004",
            "supplier_name": "SteriCare IV Solutions",
            "batch_number": "NS26-773B",
            "unit": "Bags (500mL)",
            "quantity": 82,
            "reorder_level": 120,
            "max_stock": 500,
            "unit_price": 2.40,
            "expiry_date": rel_date(240),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Bay D1 · Floor Pallet 2",
            "prescription_required": False,
            "notes": "Sterile isotonic intravenous infusion.",
            "created_at": rel_ts(55, 13),
            "updated_at": rel_ts(1, 9),
        },
        {
            "medicine_id": "MED-006",
            "sku": "CEF-1G-VIAL",
            "name": "Ceftriaxone 1g IV",
            "generic_name": "Ceftriaxone Sodium",
            "category": "Antibiotics",
            "manufacturer": "Apex Labs",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "batch_number": "CEF26-218D",
            "unit": "Vials",
            "quantity": 0,
            "reorder_level": 60,
            "max_stock": 300,
            "unit_price": 6.20,
            "expiry_date": rel_date(210),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack B1 · Bin 03",
            "prescription_required": True,
            "notes": "Urgent restock required for ICU & ER.",
            "created_at": rel_ts(35, 12),
            "updated_at": rel_ts(0, 6),
        },
        {
            "medicine_id": "MED-007",
            "sku": "SAL-100-INH",
            "name": "Salbutamol Inhaler 100mcg",
            "generic_name": "Albuterol Sulfate HFA",
            "category": "Respiratory",
            "manufacturer": "MedLine Bio",
            "supplier_id": "SUP-1002",
            "supplier_name": "MedLine BioSupply Pvt Ltd",
            "batch_number": "SAL26-305R",
            "unit": "Inhalers",
            "quantity": 74,
            "reorder_level": 35,
            "max_stock": 150,
            "unit_price": 5.80,
            "expiry_date": rel_date(11),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack C3 · Bin 02",
            "prescription_required": True,
            "notes": "Pressurized metered-dose bronchodilator.",
            "created_at": rel_ts(42, 14),
            "updated_at": rel_ts(3, 16),
        },
        {
            "medicine_id": "MED-008",
            "sku": "HEP-5000-VL",
            "name": "Heparin Sodium 5000 IU/mL",
            "generic_name": "Unfractionated Heparin",
            "category": "Cardiovascular",
            "manufacturer": "BioCare",
            "supplier_id": "SUP-1003",
            "supplier_name": "CureWell ColdChain Logistics",
            "batch_number": "HEP26-091F",
            "unit": "Vials",
            "quantity": 95,
            "reorder_level": 40,
            "max_stock": 200,
            "unit_price": 11.40,
            "expiry_date": rel_date(175),
            "storage_condition": "Refrigerated (2-8°C)",
            "location": "Cold Unit 1 · Shelf A",
            "prescription_required": True,
            "notes": "High-alert anticoagulant. Double-check dose.",
            "created_at": rel_ts(48, 10),
            "updated_at": rel_ts(2, 8),
        },
        {
            "medicine_id": "MED-009",
            "sku": "MOR-10MG-AM",
            "name": "Morphine Sulfate 10mg/mL",
            "generic_name": "Morphine Sulfate",
            "category": "Analgesics",
            "manufacturer": "MedLine Bio",
            "supplier_id": "SUP-1002",
            "supplier_name": "MedLine BioSupply Pvt Ltd",
            "batch_number": "MOR26-014V",
            "unit": "Ampoules",
            "quantity": 28,
            "reorder_level": 30,
            "max_stock": 100,
            "unit_price": 8.90,
            "expiry_date": rel_date(260),
            "storage_condition": "Controlled Vault",
            "location": "Vault S1 · Drawer 02",
            "prescription_required": True,
            "notes": "Schedule II controlled opioid. Dual signature required.",
            "created_at": rel_ts(30, 9),
            "updated_at": rel_ts(1, 14),
        },
        {
            "medicine_id": "MED-010",
            "sku": "PAN-40-IV",
            "name": "Pantoprazole 40mg IV",
            "generic_name": "Pantoprazole Sodium",
            "category": "Gastrointestinal",
            "manufacturer": "Zenith Generics",
            "supplier_id": "SUP-1005",
            "supplier_name": "Zenith Generics & Surgical",
            "batch_number": "PAN26-508P",
            "unit": "Vials",
            "quantity": 240,
            "reorder_level": 80,
            "max_stock": 400,
            "unit_price": 3.10,
            "expiry_date": rel_date(320),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack A4 · Bin 07",
            "prescription_required": True,
            "notes": "Proton pump inhibitor for inpatient use.",
            "created_at": rel_ts(52, 11),
            "updated_at": rel_ts(4, 10),
        },
        {
            "medicine_id": "MED-011",
            "sku": "TET-VAC-05",
            "name": "Tetanus Toxoid Vaccine 0.5mL",
            "generic_name": "Adsorbed Tetanus Toxoid",
            "category": "Vaccines & Biologics",
            "manufacturer": "BioCare",
            "supplier_id": "SUP-1003",
            "supplier_name": "CureWell ColdChain Logistics",
            "batch_number": "TTV25-882Z",
            "unit": "Vials",
            "quantity": 22,
            "reorder_level": 35,
            "max_stock": 120,
            "unit_price": 7.50,
            "expiry_date": rel_date(-6),
            "storage_condition": "Refrigerated (2-8°C)",
            "location": "Cold Unit 3 · Quarantine",
            "prescription_required": True,
            "notes": "Expired batch quarantined — schedule write-off.",
            "created_at": rel_ts(120, 10),
            "updated_at": rel_ts(0, 8),
        },
        {
            "medicine_id": "MED-012",
            "sku": "ATR-500-MCG",
            "name": "Atropine Sulfate 0.6mg/mL",
            "generic_name": "Atropine Sulfate",
            "category": "Emergency & Critical Care",
            "manufacturer": "Apex Labs",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "batch_number": "ATR26-149E",
            "unit": "Ampoules",
            "quantity": 115,
            "reorder_level": 40,
            "max_stock": 200,
            "unit_price": 1.95,
            "expiry_date": rel_date(24),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Crash Cart Central · C2",
            "prescription_required": True,
            "notes": "Anticholinergic for bradycardia management.",
            "created_at": rel_ts(33, 15),
            "updated_at": rel_ts(2, 17),
        },
        {
            "medicine_id": "MED-013",
            "sku": "RL-1000-IV",
            "name": "Ringer's Lactate (1000mL)",
            "generic_name": "Lactated Ringer's Solution",
            "category": "IV Fluids & Electrolytes",
            "manufacturer": "SteriCare",
            "supplier_id": "SUP-1004",
            "supplier_name": "SteriCare IV Solutions",
            "batch_number": "RL26-662S",
            "unit": "Bags (1000mL)",
            "quantity": 310,
            "reorder_level": 100,
            "max_stock": 500,
            "unit_price": 3.25,
            "expiry_date": rel_date(380),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Bay D2 · Floor Pallet 1",
            "prescription_required": False,
            "notes": "Fluid resuscitation electrolyte solution.",
            "created_at": rel_ts(44, 12),
            "updated_at": rel_ts(1, 12),
        },
        {
            "medicine_id": "MED-014",
            "sku": "ATO-20-TAB",
            "name": "Atorvastatin 20mg",
            "generic_name": "Atorvastatin Calcium",
            "category": "Cardiovascular",
            "manufacturer": "Zenith Generics",
            "supplier_id": "SUP-1005",
            "supplier_name": "Zenith Generics & Surgical",
            "batch_number": "ATO26-390L",
            "unit": "Tablets",
            "quantity": 920,
            "reorder_level": 250,
            "max_stock": 1500,
            "unit_price": 0.38,
            "expiry_date": rel_date(455),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack C1 · Bin 05",
            "prescription_required": True,
            "notes": "Lipid-lowering statin therapy.",
            "created_at": rel_ts(58, 9),
            "updated_at": rel_ts(3, 14),
        },
        {
            "medicine_id": "MED-015",
            "sku": "CHG-02-500ML",
            "name": "Chlorhexidine Gluconate 2%",
            "generic_name": "Chlorhexidine Antiseptic",
            "category": "Antiseptics & Wound Care",
            "manufacturer": "SteriCare",
            "supplier_id": "SUP-1004",
            "supplier_name": "SteriCare IV Solutions",
            "batch_number": "CHG26-411W",
            "unit": "Bottles",
            "quantity": 165,
            "reorder_level": 60,
            "max_stock": 300,
            "unit_price": 4.90,
            "expiry_date": rel_date(340),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack E1 · Bin 02",
            "prescription_required": False,
            "notes": "Pre-operative skin antisepsis solution.",
            "created_at": rel_ts(47, 11),
            "updated_at": rel_ts(4, 15),
        },
        {
            "medicine_id": "MED-016",
            "sku": "MET-500-TAB",
            "name": "Metformin 500mg ER",
            "generic_name": "Metformin Hydrochloride",
            "category": "Diabetes & Endocrine",
            "manufacturer": "Apex Labs",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "batch_number": "MET26-227H",
            "unit": "Tablets",
            "quantity": 480,
            "reorder_level": 200,
            "max_stock": 1200,
            "unit_price": 0.22,
            "expiry_date": rel_date(68),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Rack C2 · Bin 03",
            "prescription_required": True,
            "notes": "First-line glycemic control medication.",
            "created_at": rel_ts(62, 13),
            "updated_at": rel_ts(2, 10),
        },
    ]

    def mv(
        med_id: str,
        med_name: str,
        sku: str,
        mtype: str,
        qty_change: int,
        before: int,
        after: int,
        dept: str,
        user: str,
        days_ago: int,
        hour: int,
        reason: str,
    ) -> dict[str, Any]:
        ts = rel_ts(days_ago, hour)
        return {
            "medicine_id": med_id,
            "timestamp_id": f"{ts}#{uuid.uuid4().hex[:8]}",
            "medicine_name": med_name,
            "sku": sku,
            "movement_type": mtype,
            "quantity_change": qty_change,
            "previous_quantity": before,
            "new_quantity": after,
            "department": dept,
            "performed_by": user,
            "reason": reason,
            "created_at": ts,
        }

    movements = [
        mv("MED-004", "Paracetamol 500mg", "PCM-500-TAB", "RESTOCK", 500, 1350, 1850, "Central Pharmacy", "pharmacist", 6, 9, "Scheduled supplier delivery PO-2026-081"),
        mv("MED-001", "Amoxicillin 500mg", "AMX-500-CAP", "DISPENSE", -60, 700, 640, "General Medicine Ward", "nurse", 6, 14, "Routine inpatient antibiotic round"),
        mv("MED-005", "Normal Saline 0.9% (500mL)", "NS-09-500ML", "DISPENSE", -48, 130, 82, "Emergency Department (ER)", "nurse", 5, 11, "Trauma & hydration replenishment"),
        mv("MED-013", "Ringer's Lactate (1000mL)", "RL-1000-IV", "RESTOCK", 120, 190, 310, "Central Pharmacy", "pharmacist", 5, 15, "SteriCare replenishment batch RL26-662S"),
        mv("MED-002", "Insulin Glargine 100 IU/mL", "INS-GLR-100", "DISPENSE", -12, 30, 18, "Outpatient Clinic (OPD)", "pharmacist", 4, 10, "Endocrine clinic daily allocation"),
        mv("MED-014", "Atorvastatin 20mg", "ATO-20-TAB", "DISPENSE", -90, 1010, 920, "Cardiology Wing", "nurse", 4, 16, "Ward cabinet refill"),
        mv("MED-006", "Ceftriaxone 1g IV", "CEF-1G-VIAL", "DISPENSE", -25, 25, 0, "Intensive Care Unit (ICU)", "pharmacist", 3, 8, "Emergency sepsis protocol"),
        mv("MED-015", "Chlorhexidine Gluconate 2%", "CHG-02-500ML", "RESTOCK", 60, 105, 165, "Surgical & OT", "pharmacist", 3, 13, "Pre-op prep restock"),
        mv("MED-008", "Heparin Sodium 5000 IU/mL", "HEP-5000-VL", "DISPENSE", -15, 110, 95, "Cardiology Wing", "pharmacist", 2, 11, "Cath lab requisition"),
        mv("MED-010", "Pantoprazole 40mg IV", "PAN-40-IV", "RESTOCK", 100, 140, 240, "Central Pharmacy", "admin", 2, 14, "Monthly stock top-up"),
        mv("MED-009", "Morphine Sulfate 10mg/mL", "MOR-10MG-AM", "DISPENSE", -8, 36, 28, "Surgical & OT", "pharmacist", 2, 17, "Post-op analgesia (dual verified)"),
        mv("MED-003", "Epinephrine 1mg/mL", "EPI-1MG-AMP", "DISPENSE", -6, 20, 14, "Emergency Department (ER)", "nurse", 1, 9, "Crash cart seal replacement"),
        mv("MED-007", "Salbutamol Inhaler 100mcg", "SAL-100-INH", "DISPENSE", -10, 84, 74, "Pediatrics Ward", "nurse", 1, 13, "Asthma care stock transfer"),
        mv("MED-016", "Metformin 500mg ER", "MET-500-TAB", "RESTOCK", 200, 280, 480, "Central Pharmacy", "pharmacist", 1, 15, "Refill order PO-2026-086"),
        mv("MED-012", "Atropine Sulfate 0.6mg/mL", "ATR-500-MCG", "ADJUSTMENT", -5, 120, 115, "Central Pharmacy", "admin", 0, 7, "Physical cycle count variance adjustment"),
    ]

    reorders = [
        {
            "reorder_id": "PO-2026-091",
            "medicine_id": "MED-006",
            "medicine_name": "Ceftriaxone 1g IV",
            "sku": "CEF-1G-VIAL",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "quantity_ordered": 200,
            "unit_price": 6.20,
            "estimated_total": 1240.00,
            "priority": "URGENT",
            "status": "APPROVED",
            "requested_by": "pharmacist",
            "notes": "Stock depleted — expedited courier requested.",
            "created_at": rel_ts(0, 6),
            "updated_at": rel_ts(0, 7),
        },
        {
            "reorder_id": "PO-2026-092",
            "medicine_id": "MED-002",
            "medicine_name": "Insulin Glargine 100 IU/mL",
            "sku": "INS-GLR-100",
            "supplier_id": "SUP-1003",
            "supplier_name": "CureWell ColdChain Logistics",
            "quantity_ordered": 120,
            "unit_price": 18.50,
            "estimated_total": 2220.00,
            "priority": "HIGH",
            "status": "PENDING",
            "requested_by": "pharmacist",
            "notes": "Cold-chain transport crate confirmation required.",
            "created_at": rel_ts(1, 15),
            "updated_at": rel_ts(1, 15),
        },
        {
            "reorder_id": "PO-2026-086",
            "medicine_id": "MED-016",
            "medicine_name": "Metformin 500mg ER",
            "sku": "MET-500-TAB",
            "supplier_id": "SUP-1001",
            "supplier_name": "Apex Pharma Distributors",
            "quantity_ordered": 200,
            "unit_price": 0.22,
            "estimated_total": 44.00,
            "priority": "NORMAL",
            "status": "RECEIVED",
            "requested_by": "nurse",
            "notes": "Received and stocked in Rack C2.",
            "created_at": rel_ts(4, 10),
            "updated_at": rel_ts(1, 15),
        },
    ]

    users = [
        {
            "username": "admin",
            "full_name": "Dr. Arjun Mehta",
            "email": "arjun.mehta@medistock.hospital",
            "role": "admin",
            "department": "Hospital Pharmacy Administration",
            "active": True,
            "password_hash": generate_password_hash("admin123"),
            "created_at": now_iso,
        },
        {
            "username": "pharmacist",
            "full_name": "Sneha Iyer, PharmD",
            "email": "sneha.iyer@medistock.hospital",
            "role": "pharmacist",
            "department": "Central Pharmacy",
            "active": True,
            "password_hash": generate_password_hash("pharma123"),
            "created_at": now_iso,
        },
        {
            "username": "nurse",
            "full_name": "Meera Sharma, RN",
            "email": "meera.sharma@medistock.hospital",
            "role": "nurse",
            "department": "Emergency Department (ER)",
            "active": True,
            "password_hash": generate_password_hash("nurse123"),
            "created_at": now_iso,
        },
    ]

    return {
        "medicines": medicines,
        "movements": movements,
        "alerts": [],
        "suppliers": suppliers,
        "reorders": reorders,
        "users": users,
        "notifications": [],
    }


# ---------------------------------------------------------------------------
# 4. Storage Layer (Local Demo JSON Store & Amazon DynamoDB Store)
# ---------------------------------------------------------------------------


class LocalJSONStore:
    """Thread-safe persistent JSON data store inside instance/ for Local Demo Mode."""

    mode = "LOCAL_DEMO"

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            seed = build_initial_seed_data()
            self._write_all(seed)
            logger.info("Initialized Local Demo Mode store at %s", self.path)
        else:
            # Ensure all expected collections exist when upgrading schema
            data = self._read_all()
            changed = False
            for key in (
                "medicines",
                "movements",
                "alerts",
                "suppliers",
                "reorders",
                "users",
                "notifications",
            ):
                if key not in data or not isinstance(data[key], list):
                    data[key] = []
                    changed = True
            if changed:
                self._write_all(data)

    def _read_all(self) -> dict[str, list[dict[str, Any]]]:
        try:
            with self.path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Failed reading %s: %s — recreating seed store", self.path, exc)
            seed = build_initial_seed_data()
            self._write_all(seed)
            return seed

    def _write_all(self, data: dict[str, list[dict[str, Any]]]) -> None:
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(data, tmp_file, indent=2, default=str)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def list_items(self, collection: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._read_all().get(collection, [])]

    def get_item(self, collection: str, key: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            for item in self._read_all().get(collection, []):
                if all(item.get(k) == v for k, v in key.items()):
                    return dict(item)
            return None

    def put_item(self, collection: str, key_fields: tuple[str, ...], item: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_all()
            bucket = data.setdefault(collection, [])
            replaced = False
            for idx, existing in enumerate(bucket):
                if all(existing.get(k) == item.get(k) for k in key_fields):
                    bucket[idx] = dict(item)
                    replaced = True
                    break
            if not replaced:
                bucket.append(dict(item))
            self._write_all(data)
            return dict(item)

    def delete_item(self, collection: str, key: dict[str, Any]) -> bool:
        with self._lock:
            data = self._read_all()
            bucket = data.get(collection, [])
            new_bucket = [
                item for item in bucket if not all(item.get(k) == v for k, v in key.items())
            ]
            if len(new_bucket) == len(bucket):
                return False
            data[collection] = new_bucket
            self._write_all(data)
            return True

    def query_by_pk(self, collection: str, pk_name: str, pk_value: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(item)
                for item in self._read_all().get(collection, [])
                if item.get(pk_name) == pk_value
            ]

    def health_check(self) -> dict[str, Any]:
        exists = self.path.exists()
        size = self.path.stat().st_size if exists else 0
        return {
            "backend": "Local JSON Store",
            "status": "healthy" if exists else "missing",
            "path": str(self.path.relative_to(BASE_DIR)) if self.path.is_relative_to(BASE_DIR) else str(self.path),
            "size_bytes": size,
            "tables": {k: len(self.list_items(k)) for k in Config.TABLES},
        }


class DynamoDBStore:
    """
    Amazon DynamoDB persistence layer using Boto3's default credential provider chain.
    Authenticates via attached EC2 IAM Instance Profile in production.
    Never uses hardcoded access keys or secret keys.
    """

    mode = "AWS"

    def __init__(self, region_name: str, tables: dict[str, str]):
        self.region_name = region_name
        self.table_names = tables
        self.dynamodb = boto3.resource("dynamodb", region_name=region_name)
        self.client = boto3.client("dynamodb", region_name=region_name)

    def _table(self, collection: str):
        return self.dynamodb.Table(self.table_names[collection])

    def verify_connectivity(self) -> tuple[bool, str]:
        try:
            self.client.describe_table(TableName=self.table_names["medicines"])
            return True, "Connected to Amazon DynamoDB"
        except (NoCredentialsError, ClientError, BotoCoreError) as exc:
            return False, str(exc)

    def list_items(self, collection: str) -> list[dict[str, Any]]:
        table = self._table(collection)
        items: list[dict[str, Any]] = []
        resp = table.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        return [from_dynamodb_value(item) for item in items]

    def get_item(self, collection: str, key: dict[str, Any]) -> dict[str, Any] | None:
        resp = self._table(collection).get_item(Key=key)
        item = resp.get("Item")
        return from_dynamodb_value(item) if item else None

    def put_item(self, collection: str, key_fields: tuple[str, ...], item: dict[str, Any]) -> dict[str, Any]:
        self._table(collection).put_item(Item=to_dynamodb_value(item))
        return dict(item)

    def delete_item(self, collection: str, key: dict[str, Any]) -> bool:
        self._table(collection).delete_item(Key=key)
        return True

    def query_by_pk(self, collection: str, pk_name: str, pk_value: str) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Key

        resp = self._table(collection).query(
            KeyConditionExpression=Key(pk_name).eq(pk_value)
        )
        return [from_dynamodb_value(item) for item in resp.get("Items", [])]

    def ensure_default_admin(self) -> None:
        """Create initial admin account in AWS DynamoDB if users table is empty."""
        try:
            existing = self.list_items("users")
            if not existing:
                seed_users = build_initial_seed_data()["users"]
                for usr in seed_users:
                    self.put_item("users", ("username",), usr)
                logger.info("Seeded default users into DynamoDB table %s", self.table_names["users"])
        except (ClientError, BotoCoreError, NoCredentialsError) as exc:
            logger.warning("Could not seed default DynamoDB users: %s", exc)

    def health_check(self) -> dict[str, Any]:
        statuses: dict[str, Any] = {}
        healthy = True
        for key, table_name in self.table_names.items():
            try:
                resp = self.client.describe_table(TableName=table_name)
                statuses[key] = {
                    "table_name": table_name,
                    "status": resp["Table"]["TableStatus"],
                    "item_count": resp["Table"].get("ItemCount", 0),
                }
            except (ClientError, BotoCoreError, NoCredentialsError) as exc:
                healthy = False
                statuses[key] = {
                    "table_name": table_name,
                    "status": "ERROR",
                    "error": str(exc),
                }
        return {
            "backend": "Amazon DynamoDB",
            "region": self.region_name,
            "status": "healthy" if healthy else "degraded",
            "tables": statuses,
        }


# ---------------------------------------------------------------------------
# 5. Amazon SNS Notification Service (with Local Simulation Mode)
# ---------------------------------------------------------------------------


class NotificationService:
    """Publishes project events to Amazon SNS in AWS mode, or simulates locally."""

    def __init__(self, store: LocalJSONStore | DynamoDBStore, mode: str):
        self.store = store
        self.mode = mode
        self.topic_arn = Config.SNS_TOPIC_ARN
        self.region_name = Config.AWS_REGION
        self._sns_client = None
        if self.mode == "AWS" and self.topic_arn:
            self._sns_client = boto3.client("sns", region_name=self.region_name)

    def publish(
        self,
        event_type: str,
        subject: str,
        message: str,
        severity: str = "INFO",
        medicine_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        notification_id = f"NTF-{uuid.uuid4().hex[:10].upper()}"
        payload = {
            "event_type": event_type,
            "severity": severity,
            "subject": subject,
            "message": message,
            "medicine_id": medicine_id or "",
            "timestamp": now,
            "source": "MediStock",
            "metadata": metadata or {},
        }

        status = "SIMULATED"
        message_id = f"sim-{uuid.uuid4()}"
        target_arn = self.topic_arn or f"arn:aws:sns:{self.region_name}:local-demo:medistock-alerts"
        error_detail = ""

        if self.mode == "AWS" and self._sns_client and self.topic_arn:
            try:
                resp = self._sns_client.publish(
                    TopicArn=self.topic_arn,
                    Subject=subject[:98],
                    Message=f"{message}\n\nEvent: {event_type}\nSeverity: {severity}\nTimestamp: {now}",
                    MessageAttributes={
                        "EventType": {"DataType": "String", "StringValue": event_type},
                        "Severity": {"DataType": "String", "StringValue": severity},
                    },
                )
                message_id = resp.get("MessageId", message_id)
                status = "DELIVERED"
                logger.info("SNS notification delivered: %s (%s)", message_id, event_type)
            except (ClientError, BotoCoreError, NoCredentialsError) as exc:
                status = "FAILED"
                error_detail = str(exc)
                logger.error("SNS publish failed for %s: %s", event_type, exc)
        else:
            logger.info(
                "[SNS SIMULATED] %s | %s | %s | %s",
                event_type,
                severity,
                subject,
                message,
            )

        record = {
            "notification_id": notification_id,
            "message_id": message_id,
            "event_type": event_type,
            "severity": severity,
            "subject": subject,
            "message": message,
            "medicine_id": medicine_id or "",
            "topic_arn": target_arn,
            "status": status,
            "error": error_detail,
            "payload": payload,
            "created_at": now,
        }
        try:
            self.store.put_item("notifications", ("notification_id",), record)
        except Exception as exc:
            logger.error("Failed persisting notification log %s: %s", notification_id, exc)
        return record


# ---------------------------------------------------------------------------
# 6. Runtime Mode Initialization
# ---------------------------------------------------------------------------


def initialize_backend() -> tuple[LocalJSONStore | DynamoDBStore, str]:
    """
    Choose AWS DynamoDB or Local Demo JSON store based on MEDISTOCK_MODE.
    - 'local': always LocalJSONStore.
    - 'aws': always DynamoDBStore (strictly fails loudly if unreachable).
    - 'auto': try DynamoDB only when SNS_TOPIC_ARN or DYNAMODB_TABLE_MEDICINES env is set
              and AWS credentials/table are reachable; otherwise fall back to LocalJSONStore.
    """
    requested = Config.MEDISTOCK_MODE
    if requested == "local":
        logger.info("Running in explicit LOCAL_DEMO mode.")
        return LocalJSONStore(Config.LOCAL_DATA_FILE), ""

    if requested == "aws":
        ddb = DynamoDBStore(Config.AWS_REGION, Config.TABLES)
        ok, msg = ddb.verify_connectivity()
        if ok:
            ddb.ensure_default_admin()
            logger.info("Running in AWS mode (region=%s).", Config.AWS_REGION)
            return ddb, ""
        logger.warning("MEDISTOCK_MODE=aws requested, but DynamoDB check returned: %s", msg)
        return ddb, msg

    # auto mode: check AWS only if user explicitly configured DynamoDB or SNS env vars
    explicit_aws_config = any(
        os.environ.get(var)
        for var in (
            "DYNAMODB_TABLE_MEDICINES",
            "SNS_TOPIC_ARN",
            "USE_AWS",
        )
    )
    if explicit_aws_config:
        try:
            ddb = DynamoDBStore(Config.AWS_REGION, Config.TABLES)
            ok, msg = ddb.verify_connectivity()
            if ok:
                ddb.ensure_default_admin()
                logger.info("Auto-detected AWS DynamoDB connection (region=%s).", Config.AWS_REGION)
                return ddb, ""
            logger.info("AWS unreachable in auto mode (%s); falling back to LOCAL_DEMO.", msg)
            return LocalJSONStore(Config.LOCAL_DATA_FILE), f"Fallback to Local Demo: {msg}"
        except Exception as exc:
            logger.info("AWS init failed in auto mode (%s); falling back to LOCAL_DEMO.", exc)
            return LocalJSONStore(Config.LOCAL_DATA_FILE), f"Fallback to Local Demo: {exc}"

    logger.info("No AWS tables configured; running in LOCAL_DEMO mode (persistent JSON).")
    return LocalJSONStore(Config.LOCAL_DATA_FILE), ""


store, init_warning = initialize_backend()
notifier = NotificationService(store, store.mode)


# ---------------------------------------------------------------------------
# 7. Automated Stock Monitoring Engine
# ---------------------------------------------------------------------------


def record_movement(
    med: dict[str, Any],
    movement_type: str,
    quantity_change: int,
    previous_quantity: int,
    new_quantity: int,
    department: str,
    performed_by: str,
    reason: str,
) -> dict[str, Any]:
    ts = utc_now_iso()
    entry = {
        "medicine_id": med["medicine_id"],
        "timestamp_id": f"{ts}#{uuid.uuid4().hex[:8]}",
        "medicine_name": med.get("name", ""),
        "sku": med.get("sku", ""),
        "movement_type": movement_type,
        "quantity_change": quantity_change,
        "previous_quantity": previous_quantity,
        "new_quantity": new_quantity,
        "department": department or "Central Pharmacy",
        "performed_by": performed_by,
        "reason": reason or "",
        "created_at": ts,
    }
    store.put_item("movements", ("medicine_id", "timestamp_id"), entry)
    return entry


def run_stock_monitor(trigger_source: str = "SCHEDULED_SCAN", notify: bool = True) -> dict[str, Any]:
    """
    Scan all medicines for low stock, out-of-stock, expiring-soon, and expired conditions.
    Creates/updates deduplicated alerts, auto-resolves recovered conditions, and triggers SNS.
    """
    medicines = [compute_medicine_status(m) for m in store.list_items("medicines")]
    existing_alerts = store.list_items("alerts")

    active_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for alert in existing_alerts:
        if alert.get("status") in ("ACTIVE", "ACKNOWLEDGED"):
            active_by_key[(alert.get("medicine_id", ""), alert.get("alert_type", ""))] = alert

    created_alerts: list[dict[str, Any]] = []
    resolved_alerts: list[dict[str, Any]] = []
    notifications_sent: list[dict[str, Any]] = []
    still_valid_keys: set[tuple[str, str]] = set()
    now = utc_now_iso()

    def ensure_alert(
        med: dict[str, Any],
        alert_type: str,
        severity: str,
        title: str,
        message: str,
    ) -> None:
        key = (med["medicine_id"], alert_type)
        still_valid_keys.add(key)
        existing = active_by_key.get(key)
        if existing:
            # Update message if quantity/days changed, without spamming SNS
            if existing.get("message") != message or existing.get("severity") != severity:
                existing["message"] = message
                existing["severity"] = severity
                existing["title"] = title
                existing["updated_at"] = now
                store.put_item("alerts", ("alert_id",), existing)
            return

        alert_record = {
            "alert_id": f"ALT-{uuid.uuid4().hex[:8].upper()}",
            "medicine_id": med["medicine_id"],
            "medicine_name": med["name"],
            "sku": med.get("sku", ""),
            "batch_number": med.get("batch_number", ""),
            "alert_type": alert_type,
            "severity": severity,
            "title": title,
            "message": message,
            "current_quantity": med["quantity"],
            "reorder_level": med["reorder_level"],
            "expiry_date": med.get("expiry_date", ""),
            "status": "ACTIVE",
            "trigger_source": trigger_source,
            "acknowledged_by": "",
            "resolved_by": "",
            "created_at": now,
            "updated_at": now,
        }
        store.put_item("alerts", ("alert_id",), alert_record)
        created_alerts.append(alert_record)

        if notify:
            ntf = notifier.publish(
                event_type=f"{alert_type}_ALERT",
                subject=f"[MediStock {severity}] {title}",
                message=message,
                severity=severity,
                medicine_id=med["medicine_id"],
                metadata={
                    "sku": med.get("sku"),
                    "quantity": med["quantity"],
                    "reorder_level": med["reorder_level"],
                    "expiry_date": med.get("expiry_date"),
                    "alert_id": alert_record["alert_id"],
                },
            )
            notifications_sent.append(ntf)

    for med in medicines:
        qty = med["quantity"]
        rl = med["reorder_level"]
        unit = med.get("unit", "units")
        name = med["name"]

        if med["stock_status"] == "OUT_OF_STOCK":
            ensure_alert(
                med,
                "OUT_OF_STOCK",
                "CRITICAL",
                f"Out of stock: {name}",
                f"{name} ({med['sku']}) has 0 {unit} remaining (reorder level: {rl}). Immediate replenishment required.",
            )
        elif med["stock_status"] in ("CRITICAL", "LOW_STOCK"):
            sev = "CRITICAL" if med["stock_status"] == "CRITICAL" else "WARNING"
            ensure_alert(
                med,
                "LOW_STOCK",
                sev,
                f"Low stock: {name}",
                f"{name} ({med['sku']}) is down to {qty} {unit}, below the reorder level of {rl} {unit}.",
            )

        if med["expiry_status"] == "EXPIRED":
            days_past = abs(med["days_to_expiry"] or 0)
            ensure_alert(
                med,
                "EXPIRED",
                "CRITICAL",
                f"Expired batch: {name}",
                f"Batch {med.get('batch_number') or 'N/A'} of {name} expired {days_past} day(s) ago ({med.get('expiry_date')}). Quarantine and write off immediately.",
            )
        elif med["expiry_status"] == "EXPIRING_SOON":
            days_left = med["days_to_expiry"] or 0
            sev = "CRITICAL" if days_left <= 7 else "WARNING"
            ensure_alert(
                med,
                "EXPIRING_SOON",
                sev,
                f"Expiring soon: {name}",
                f"Batch {med.get('batch_number') or 'N/A'} of {name} ({qty} {unit}) expires in {days_left} day(s) on {med.get('expiry_date')}. Prioritize FEFO dispensing.",
            )

    # Auto-resolve alerts whose condition no longer holds
    for key, alert in active_by_key.items():
        if key not in still_valid_keys:
            alert["status"] = "RESOLVED"
            alert["resolved_by"] = "system-monitor"
            alert["resolved_at"] = now
            alert["updated_at"] = now
            store.put_item("alerts", ("alert_id",), alert)
            resolved_alerts.append(alert)

    return {
        "scanned_medicines": len(medicines),
        "new_alerts": len(created_alerts),
        "auto_resolved": len(resolved_alerts),
        "notifications_sent": len(notifications_sent),
        "active_alerts": len(still_valid_keys),
        "timestamp": now,
        "mode": store.mode,
    }


def _bootstrap_initial_alerts() -> None:
    """Populate initial alerts and simulated SNS logs once on fresh local demo seed."""
    try:
        if store.mode == "LOCAL_DEMO" and not store.list_items("alerts"):
            run_stock_monitor(trigger_source="INITIAL_SEED", notify=True)
    except Exception as exc:
        logger.warning("Initial monitor seed skipped: %s", exc)


_bootstrap_initial_alerts()


# ---------------------------------------------------------------------------
# 8. Flask Application, Auth & RBAC
# ---------------------------------------------------------------------------

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["SECRET_KEY"] = Config.SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)


def current_user() -> dict[str, Any] | None:
    username = session.get("username")
    if not username:
        return None
    user = store.get_item("users", {"username": username})
    if not user or not user.get("active", True):
        session.clear()
        return None
    return {
        "username": user["username"],
        "full_name": user.get("full_name", user["username"]),
        "email": user.get("email", ""),
        "role": user.get("role", "nurse"),
        "department": user.get("department", ""),
    }


def login_required_api(fn: Callable) -> Callable:
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            return jsonify({"error": "Authentication required. Please sign in."}), 401
        return fn(*args, **kwargs)

    return wrapper


def roles_required_api(*allowed_roles: str) -> Callable:
    def decorator(fn: Callable) -> Callable:
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify({"error": "Authentication required. Please sign in."}), 401
            if user["role"] not in allowed_roles:
                return jsonify(
                    {
                        "error": f"Insufficient permissions. Required role: {', '.join(allowed_roles)}."
                    }
                ), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def login_required_page(fn: Callable) -> Callable:
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login_page", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


@app.context_processor
def inject_template_globals() -> dict[str, Any]:
    active_alerts_count = 0
    try:
        active_alerts_count = sum(
            1
            for a in store.list_items("alerts")
            if a.get("status") in ("ACTIVE", "ACKNOWLEDGED")
        )
    except Exception:
        pass
    return {
        "app_name": Config.APP_NAME,
        "app_subtitle": Config.APP_SUBTITLE,
        "runtime_mode": store.mode,
        "aws_region": Config.AWS_REGION,
        "active_alerts_count": active_alerts_count,
        "current_user": current_user(),
        "categories": Config.CATEGORIES,
        "storage_conditions": Config.STORAGE_CONDITIONS,
        "units": Config.UNITS,
        "departments": Config.DEPARTMENTS,
        "expiry_warning_days": Config.EXPIRY_WARNING_DAYS,
        "init_warning": init_warning,
    }


@app.errorhandler(404)
def handle_404(exc):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Endpoint not found."}), 404
    return render_template("login.html", error_message="Page not found."), 404


@app.errorhandler(500)
def handle_500(exc):
    logger.exception("Unhandled server error: %s", exc)
    if request.path.startswith("/api/"):
        return jsonify({"error": "Internal server error. Check server logs for details."}), 500
    return render_template("login.html", error_message="An unexpected error occurred."), 500


# ---------------------------------------------------------------------------
# 9. Frontend Page Routes
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    """Render authenticated dashboard, or public MediStock portal + sign-in on /."""
    user = current_user()
    if user:
        return render_template("index.html", active_page="dashboard")
    # Public portal snapshot (non-sensitive aggregated counts only)
    try:
        meds = [compute_medicine_status(m) for m in store.list_items("medicines")]
        portal_stats = {
            "total_skus": len(meds),
            "total_units": sum(m["quantity"] for m in meds),
            "low_stock": sum(1 for m in meds if m["stock_status"] in ("LOW_STOCK", "CRITICAL", "OUT_OF_STOCK")),
            "expiring_soon": sum(1 for m in meds if m["expiry_status"] in ("EXPIRING_SOON", "EXPIRED")),
        }
    except Exception:
        portal_stats = {"total_skus": 0, "total_units": 0, "low_stock": 0, "expiring_soon": 0}
    return render_template("login.html", portal_stats=portal_stats)


@app.route("/login")
def login_page():
    if current_user():
        return redirect(url_for("index"))
    try:
        meds = [compute_medicine_status(m) for m in store.list_items("medicines")]
        portal_stats = {
            "total_skus": len(meds),
            "total_units": sum(m["quantity"] for m in meds),
            "low_stock": sum(1 for m in meds if m["stock_status"] in ("LOW_STOCK", "CRITICAL", "OUT_OF_STOCK")),
            "expiring_soon": sum(1 for m in meds if m["expiry_status"] in ("EXPIRING_SOON", "EXPIRED")),
        }
    except Exception:
        portal_stats = {"total_skus": 0, "total_units": 0, "low_stock": 0, "expiring_soon": 0}
    return render_template("login.html", portal_stats=portal_stats)


@app.route("/inventory")
@login_required_page
def inventory_page():
    return render_template("inventory.html", active_page="inventory")


@app.route("/alerts")
@login_required_page
def alerts_page():
    return render_template("alerts.html", active_page="alerts")


@app.route("/movements")
@login_required_page
def movements_page():
    return render_template("movements.html", active_page="movements")


@app.route("/suppliers")
@login_required_page
def suppliers_page():
    return render_template("suppliers.html", active_page="suppliers")


@app.route("/reports")
@login_required_page
def reports_page():
    return render_template("reports.html", active_page="reports")


@app.route("/settings")
@login_required_page
def settings_page():
    return render_template("settings.html", active_page="settings")


# ---------------------------------------------------------------------------
# 10. REST API Endpoints — Health & Authentication
# ---------------------------------------------------------------------------


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify(
        {
            "status": "ok",
            "app": Config.APP_NAME,
            "mode": store.mode,
            "region": Config.AWS_REGION,
            "sns_configured": bool(Config.SNS_TOPIC_ARN),
            "timestamp": utc_now_iso(),
        }
    )


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))
    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    try:
        user = store.get_item("users", {"username": username})
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error during authentication: {exc}"}), 502

    if not user or not check_password_hash(user.get("password_hash", ""), password):
        return jsonify({"error": "Invalid username or password."}), 401
    if not user.get("active", True):
        return jsonify({"error": "Account is deactivated. Contact your administrator."}), 403

    session.permanent = True
    session["username"] = user["username"]
    return jsonify(
        {
            "message": "Signed in successfully.",
            "user": {
                "username": user["username"],
                "full_name": user.get("full_name", user["username"]),
                "email": user.get("email", ""),
                "role": user.get("role", "nurse"),
                "department": user.get("department", ""),
            },
        }
    )


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"message": "Signed out successfully."})


@app.route("/api/auth/me", methods=["GET"])
def api_me():
    user = current_user()
    if not user:
        return jsonify({"authenticated": False, "user": None}), 401
    return jsonify({"authenticated": True, "user": user})


# ---------------------------------------------------------------------------
# 11. REST API — Dashboard Analytics
# ---------------------------------------------------------------------------


@app.route("/api/dashboard", methods=["GET"])
@login_required_api
def api_dashboard():
    try:
        medicines = [compute_medicine_status(m) for m in store.list_items("medicines")]
        alerts = store.list_items("alerts")
        movements = store.list_items("movements")
        reorders = store.list_items("reorders")
        notifications = store.list_items("notifications")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"AWS service error: {exc}"}), 502

    total_skus = len(medicines)
    total_units = sum(m["quantity"] for m in medicines)
    total_value = round(sum(m["stock_value"] for m in medicines), 2)

    status_counts = {
        "IN_STOCK": 0,
        "LOW_STOCK": 0,
        "CRITICAL": 0,
        "OUT_OF_STOCK": 0,
    }
    expiry_counts = {
        "VALID": 0,
        "EXPIRING_QUARTER": 0,
        "EXPIRING_SOON": 0,
        "EXPIRED": 0,
    }
    category_map: dict[str, dict[str, Any]] = {}

    for m in medicines:
        status_counts[m["stock_status"]] = status_counts.get(m["stock_status"], 0) + 1
        expiry_counts[m["expiry_status"]] = expiry_counts.get(m["expiry_status"], 0) + 1
        cat = m.get("category") or "Uncategorized"
        entry = category_map.setdefault(cat, {"category": cat, "skus": 0, "units": 0, "value": 0.0, "low_stock": 0})
        entry["skus"] += 1
        entry["units"] += m["quantity"]
        entry["value"] = round(entry["value"] + m["stock_value"], 2)
        if m["stock_status"] != "IN_STOCK":
            entry["low_stock"] += 1

    categories_sorted = sorted(category_map.values(), key=lambda x: x["value"], reverse=True)

    active_alerts = sorted(
        [a for a in alerts if a.get("status") in ("ACTIVE", "ACKNOWLEDGED")],
        key=lambda x: (
            0 if x.get("severity") == "CRITICAL" else 1 if x.get("severity") == "WARNING" else 2,
            x.get("created_at", ""),
        ),
        reverse=False,
    )

    movements_sorted = sorted(movements, key=lambda x: x.get("created_at", ""), reverse=True)

    # Build 7-day movement trend (restock vs dispense units)
    today = date.today()
    trend_days: dict[str, dict[str, Any]] = {}
    for offset in range(6, -1, -1):
        d = today - timedelta(days=offset)
        iso = d.isoformat()
        trend_days[iso] = {
            "date": iso,
            "label": d.strftime("%b %d"),
            "restocked": 0,
            "dispensed": 0,
            "adjustments": 0,
        }
    for mv in movements:
        mv_date = str(mv.get("created_at", ""))[:10]
        if mv_date in trend_days:
            qty = abs(safe_int(mv.get("quantity_change", 0)))
            mt = mv.get("movement_type", "")
            if mt in ("RESTOCK", "RETURN"):
                trend_days[mv_date]["restocked"] += qty
            elif mt == "DISPENSE":
                trend_days[mv_date]["dispensed"] += qty
            else:
                trend_days[mv_date]["adjustments"] += qty

    pending_reorders = sum(1 for r in reorders if r.get("status") in ("PENDING", "APPROVED"))

    return jsonify(
        {
            "kpis": {
                "total_skus": total_skus,
                "total_units": total_units,
                "total_value": total_value,
                "active_alerts": len(active_alerts),
                "critical_alerts": sum(1 for a in active_alerts if a.get("severity") == "CRITICAL"),
                "low_stock_count": status_counts["LOW_STOCK"] + status_counts["CRITICAL"] + status_counts["OUT_OF_STOCK"],
                "out_of_stock_count": status_counts["OUT_OF_STOCK"],
                "expiring_soon_count": expiry_counts["EXPIRING_SOON"],
                "expired_count": expiry_counts["EXPIRED"],
                "pending_reorders": pending_reorders,
                "notifications_total": len(notifications),
            },
            "status_distribution": status_counts,
            "expiry_distribution": expiry_counts,
            "category_breakdown": categories_sorted,
            "movement_trend": list(trend_days.values()),
            "top_alerts": active_alerts[:6],
            "recent_movements": movements_sorted[:8],
            "attention_medicines": sorted(
                [m for m in medicines if m["needs_attention"]],
                key=lambda x: (
                    0 if x["stock_status"] == "OUT_OF_STOCK" else 1 if x["expiry_status"] == "EXPIRED" else 2 if x["stock_status"] == "CRITICAL" else 3,
                    x["days_to_expiry"] if x["days_to_expiry"] is not None else 9999,
                ),
            )[:8],
            "mode": store.mode,
            "region": Config.AWS_REGION,
        }
    )


# ---------------------------------------------------------------------------
# 12. REST API — Medicines CRUD & Stock Adjustments
# ---------------------------------------------------------------------------


@app.route("/api/medicines", methods=["GET"])
@login_required_api
def api_list_medicines():
    search = request.args.get("search", "").strip().lower()
    category = request.args.get("category", "").strip()
    status_filter = request.args.get("status", "").strip().upper()
    storage = request.args.get("storage", "").strip()
    sort_by = request.args.get("sort", "name").strip()
    sort_dir = request.args.get("dir", "asc").strip().lower()

    try:
        items = [compute_medicine_status(m) for m in store.list_items("medicines")]
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    if search:
        items = [
            m
            for m in items
            if search in m.get("name", "").lower()
            or search in m.get("generic_name", "").lower()
            or search in m.get("sku", "").lower()
            or search in m.get("batch_number", "").lower()
            or search in m.get("location", "").lower()
            or search in m.get("supplier_name", "").lower()
        ]
    if category:
        items = [m for m in items if m.get("category") == category]
    if storage:
        items = [m for m in items if m.get("storage_condition") == storage]
    if status_filter:
        if status_filter == "ATTENTION":
            items = [m for m in items if m["needs_attention"]]
        elif status_filter in ("EXPIRING_SOON", "EXPIRED", "VALID"):
            items = [m for m in items if m["expiry_status"] == status_filter]
        elif status_filter == "LOW_ANY":
            items = [m for m in items if m["stock_status"] in ("LOW_STOCK", "CRITICAL", "OUT_OF_STOCK")]
        else:
            items = [m for m in items if m["stock_status"] == status_filter]

    key_map = {
        "name": lambda x: x.get("name", "").lower(),
        "quantity": lambda x: x.get("quantity", 0),
        "expiry_date": lambda x: x.get("expiry_date") or "9999-12-31",
        "stock_value": lambda x: x.get("stock_value", 0),
        "unit_price": lambda x: x.get("unit_price", 0),
        "category": lambda x: x.get("category", "").lower(),
        "updated_at": lambda x: x.get("updated_at", ""),
    }
    items.sort(key=key_map.get(sort_by, key_map["name"]), reverse=(sort_dir == "desc"))

    return jsonify({"medicines": items, "count": len(items)})


@app.route("/api/medicines/<medicine_id>", methods=["GET"])
@login_required_api
def api_get_medicine(medicine_id: str):
    try:
        med = store.get_item("medicines", {"medicine_id": medicine_id})
        if not med:
            return jsonify({"error": "Medicine not found."}), 404
        movements = store.query_by_pk("movements", "medicine_id", medicine_id)
        movements.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"medicine": compute_medicine_status(med), "movements": movements[:25]})


@app.route("/api/medicines", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_create_medicine():
    data = request.get_json(silent=True) or {}
    cleaned, errors = validate_medicine_payload(data, partial=False)
    if errors:
        return jsonify({"error": "Validation failed.", "details": errors}), 400

    # Ensure unique SKU
    try:
        existing = store.list_items("medicines")
        if any(m.get("sku", "").upper() == cleaned["sku"] for m in existing):
            return jsonify({"error": f"A medicine with SKU '{cleaned['sku']}' already exists."}), 409

        # Resolve supplier name from supplier_id if provided
        if cleaned.get("supplier_id") and not cleaned.get("supplier_name"):
            sup = store.get_item("suppliers", {"supplier_id": cleaned["supplier_id"]})
            if sup:
                cleaned["supplier_name"] = sup["name"]

        now = utc_now_iso()
        med_id = f"MED-{uuid.uuid4().hex[:6].upper()}"
        record = {
            "medicine_id": med_id,
            "generic_name": "",
            "manufacturer": "",
            "supplier_id": "",
            "supplier_name": "",
            "batch_number": f"B-{date.today().strftime('%y%m')}-{secrets.token_hex(2).upper()}",
            "max_stock": max(cleaned["reorder_level"] * 3, cleaned["quantity"]),
            "storage_condition": "Room Temp (15-25°C)",
            "location": "Central Pharmacy",
            "prescription_required": True,
            "notes": "",
            **cleaned,
            "created_at": now,
            "updated_at": now,
        }
        store.put_item("medicines", ("medicine_id",), record)

        user = current_user()
        if record["quantity"] > 0:
            record_movement(
                record,
                "RESTOCK",
                record["quantity"],
                0,
                record["quantity"],
                "Central Pharmacy",
                user["username"] if user else "system",
                "Initial inventory registration",
            )

        monitor_result = run_stock_monitor(trigger_source="MEDICINE_CREATED", notify=True)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return (
        jsonify(
            {
                "message": "Medicine added successfully.",
                "medicine": compute_medicine_status(record),
                "monitor": monitor_result,
            }
        ),
        201,
    )


@app.route("/api/medicines/<medicine_id>", methods=["PUT", "PATCH"])
@roles_required_api("admin", "pharmacist")
def api_update_medicine(medicine_id: str):
    data = request.get_json(silent=True) or {}
    cleaned, errors = validate_medicine_payload(data, partial=True)
    if errors:
        return jsonify({"error": "Validation failed.", "details": errors}), 400

    try:
        existing = store.get_item("medicines", {"medicine_id": medicine_id})
        if not existing:
            return jsonify({"error": "Medicine not found."}), 404

        if "sku" in cleaned and cleaned["sku"] != existing.get("sku"):
            all_meds = store.list_items("medicines")
            if any(
                m.get("medicine_id") != medicine_id and m.get("sku", "").upper() == cleaned["sku"]
                for m in all_meds
            ):
                return jsonify({"error": f"SKU '{cleaned['sku']}' is already assigned to another medicine."}), 409

        if "supplier_id" in cleaned and cleaned["supplier_id"]:
            sup = store.get_item("suppliers", {"supplier_id": cleaned["supplier_id"]})
            if sup:
                cleaned["supplier_name"] = sup["name"]

        prev_qty = safe_int(existing.get("quantity", 0))
        updated = {**existing, **cleaned, "updated_at": utc_now_iso()}
        store.put_item("medicines", ("medicine_id",), updated)

        new_qty = safe_int(updated.get("quantity", 0))
        if "quantity" in cleaned and new_qty != prev_qty:
            user = current_user()
            record_movement(
                updated,
                "ADJUSTMENT",
                new_qty - prev_qty,
                prev_qty,
                new_qty,
                "Central Pharmacy",
                user["username"] if user else "system",
                data.get("reason") or "Direct record quantity update",
            )

        monitor_result = run_stock_monitor(trigger_source="MEDICINE_UPDATED", notify=True)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return jsonify(
        {
            "message": "Medicine updated successfully.",
            "medicine": compute_medicine_status(updated),
            "monitor": monitor_result,
        }
    )


@app.route("/api/medicines/<medicine_id>", methods=["DELETE"])
@roles_required_api("admin", "pharmacist")
def api_delete_medicine(medicine_id: str):
    try:
        existing = store.get_item("medicines", {"medicine_id": medicine_id})
        if not existing:
            return jsonify({"error": "Medicine not found."}), 404
        store.delete_item("medicines", {"medicine_id": medicine_id})
        # Resolve any active alerts for deleted medicine
        now = utc_now_iso()
        user = current_user()
        for alert in store.list_items("alerts"):
            if alert.get("medicine_id") == medicine_id and alert.get("status") in ("ACTIVE", "ACKNOWLEDGED"):
                alert["status"] = "RESOLVED"
                alert["resolved_by"] = user["username"] if user else "system"
                alert["resolved_at"] = now
                alert["updated_at"] = now
                store.put_item("alerts", ("alert_id",), alert)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return jsonify({"message": f"Deleted {existing.get('name', medicine_id)}."})


@app.route("/api/medicines/<medicine_id>/adjust", methods=["POST"])
@roles_required_api("admin", "pharmacist", "nurse")
def api_adjust_stock(medicine_id: str):
    """Perform a tracked stock movement: RESTOCK, DISPENSE, RETURN, ADJUSTMENT, or EXPIRED_WRITEOFF."""
    user = current_user()
    data = request.get_json(silent=True) or {}
    movement_type = str(data.get("movement_type", "")).strip().upper()
    allowed_types = {"RESTOCK", "DISPENSE", "RETURN", "ADJUSTMENT", "EXPIRED_WRITEOFF"}
    if movement_type not in allowed_types:
        return jsonify({"error": f"Invalid movement_type. Allowed: {', '.join(sorted(allowed_types))}."}), 400

    # Nurses may only dispense or return stock
    if user and user["role"] == "nurse" and movement_type not in ("DISPENSE", "RETURN"):
        return jsonify({"error": "Ward staff / nurses may only dispense or return stock."}), 403

    try:
        amount = int(data.get("quantity", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Quantity must be a whole number."}), 400

    if movement_type != "ADJUSTMENT" and amount <= 0:
        return jsonify({"error": "Quantity must be greater than zero."}), 400
    if movement_type == "ADJUSTMENT" and amount == 0:
        return jsonify({"error": "Adjustment delta cannot be zero."}), 400

    department = str(data.get("department", "Central Pharmacy")).strip()[:80]
    reason = str(data.get("reason", "")).strip()[:240]
    new_batch = str(data.get("batch_number", "")).strip()[:48]
    new_expiry = str(data.get("expiry_date", "")).strip()

    try:
        med = store.get_item("medicines", {"medicine_id": medicine_id})
        if not med:
            return jsonify({"error": "Medicine not found."}), 404

        prev_qty = safe_int(med.get("quantity", 0))
        if movement_type in ("RESTOCK", "RETURN"):
            delta = amount
        elif movement_type in ("DISPENSE", "EXPIRED_WRITEOFF"):
            delta = -amount
        else:
            delta = amount

        new_qty = prev_qty + delta
        if new_qty < 0:
            return (
                jsonify(
                    {
                        "error": f"Insufficient stock. Available: {prev_qty} {med.get('unit', 'units')}, requested reduction: {abs(delta)}."
                    }
                ),
                400,
            )

        med["quantity"] = new_qty
        if movement_type == "RESTOCK":
            if new_batch:
                med["batch_number"] = new_batch
            if new_expiry:
                parsed = parse_iso_date(new_expiry)
                if not parsed:
                    return jsonify({"error": "Invalid expiry_date format (expected YYYY-MM-DD)."}), 400
                med["expiry_date"] = parsed.isoformat()

        med["updated_at"] = utc_now_iso()
        store.put_item("medicines", ("medicine_id",), med)

        movement = record_movement(
            med,
            movement_type,
            delta,
            prev_qty,
            new_qty,
            department,
            user["username"] if user else "system",
            reason or f"{movement_type.replace('_', ' ').title()} operation",
        )
        monitor_result = run_stock_monitor(trigger_source=f"STOCK_{movement_type}", notify=True)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return jsonify(
        {
            "message": f"Stock updated: {prev_qty} → {new_qty} {med.get('unit', 'units')}.",
            "medicine": compute_medicine_status(med),
            "movement": movement,
            "monitor": monitor_result,
        }
    )


# ---------------------------------------------------------------------------
# 13. REST API — Alerts, Automated Monitoring & SNS Notifications
# ---------------------------------------------------------------------------


@app.route("/api/alerts", methods=["GET"])
@login_required_api
def api_list_alerts():
    status_filter = request.args.get("status", "").strip().upper()
    severity_filter = request.args.get("severity", "").strip().upper()
    try:
        alerts = store.list_items("alerts")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    if status_filter == "OPEN":
        alerts = [a for a in alerts if a.get("status") in ("ACTIVE", "ACKNOWLEDGED")]
    elif status_filter:
        alerts = [a for a in alerts if a.get("status") == status_filter]
    if severity_filter:
        alerts = [a for a in alerts if a.get("severity") == severity_filter]

    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    stat_rank = {"ACTIVE": 0, "ACKNOWLEDGED": 1, "RESOLVED": 2}
    alerts.sort(
        key=lambda a: (
            stat_rank.get(a.get("status", ""), 9),
            sev_rank.get(a.get("severity", ""), 9),
            a.get("created_at", ""),
        )
    )
    return jsonify({"alerts": alerts, "count": len(alerts)})


@app.route("/api/alerts/<alert_id>/acknowledge", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_acknowledge_alert(alert_id: str):
    try:
        alert = store.get_item("alerts", {"alert_id": alert_id})
        if not alert:
            return jsonify({"error": "Alert not found."}), 404
        user = current_user()
        alert["status"] = "ACKNOWLEDGED"
        alert["acknowledged_by"] = user["username"] if user else "system"
        alert["updated_at"] = utc_now_iso()
        store.put_item("alerts", ("alert_id",), alert)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": "Alert acknowledged.", "alert": alert})


@app.route("/api/alerts/<alert_id>/resolve", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_resolve_alert(alert_id: str):
    try:
        alert = store.get_item("alerts", {"alert_id": alert_id})
        if not alert:
            return jsonify({"error": "Alert not found."}), 404
        user = current_user()
        now = utc_now_iso()
        alert["status"] = "RESOLVED"
        alert["resolved_by"] = user["username"] if user else "system"
        alert["resolved_at"] = now
        alert["updated_at"] = now
        store.put_item("alerts", ("alert_id",), alert)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": "Alert marked as resolved.", "alert": alert})


@app.route("/api/monitor/run", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_run_monitor():
    try:
        result = run_stock_monitor(trigger_source="MANUAL_SCAN", notify=True)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Monitor scan failed: {exc}"}), 502
    return jsonify({"message": "Automated stock monitor completed.", "result": result})


@app.route("/api/notifications", methods=["GET"])
@login_required_api
def api_list_notifications():
    try:
        items = store.list_items("notifications")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify({"notifications": items[:100], "count": len(items), "mode": store.mode})


@app.route("/api/notifications/test", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_test_notification():
    data = request.get_json(silent=True) or {}
    user = current_user()
    msg = str(
        data.get("message")
        or f"Test stock monitoring alert triggered by {user['username'] if user else 'admin'}."
    ).strip()[:300]
    record = notifier.publish(
        event_type="TEST_NOTIFICATION",
        subject="[MediStock TEST] SNS Alert Channel Verification",
        message=msg,
        severity="INFO",
        metadata={"triggered_by": user["username"] if user else "system"},
    )
    status_code = 200 if record["status"] in ("SIMULATED", "DELIVERED") else 502
    return (
        jsonify(
            {
                "message": (
                    "SNS notification published to AWS."
                    if record["status"] == "DELIVERED"
                    else "SNS notification simulated locally (Local Demo Mode)."
                    if record["status"] == "SIMULATED"
                    else f"SNS publish failed: {record['error']}"
                ),
                "notification": record,
            }
        ),
        status_code,
    )


# ---------------------------------------------------------------------------
# 14. REST API — Movements & Reorder Requests
# ---------------------------------------------------------------------------


@app.route("/api/movements", methods=["GET"])
@login_required_api
def api_list_movements():
    mtype = request.args.get("type", "").strip().upper()
    search = request.args.get("search", "").strip().lower()
    medicine_id = request.args.get("medicine_id", "").strip()
    try:
        items = (
            store.query_by_pk("movements", "medicine_id", medicine_id)
            if medicine_id
            else store.list_items("movements")
        )
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    if mtype:
        items = [m for m in items if m.get("movement_type") == mtype]
    if search:
        items = [
            m
            for m in items
            if search in m.get("medicine_name", "").lower()
            or search in m.get("sku", "").lower()
            or search in m.get("department", "").lower()
            or search in m.get("performed_by", "").lower()
            or search in m.get("reason", "").lower()
        ]
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify({"movements": items[:250], "count": len(items)})


@app.route("/api/reorders", methods=["GET"])
@login_required_api
def api_list_reorders():
    status_filter = request.args.get("status", "").strip().upper()
    try:
        items = store.list_items("reorders")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    if status_filter:
        items = [r for r in items if r.get("status") == status_filter]
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify({"reorders": items, "count": len(items)})


@app.route("/api/reorders", methods=["POST"])
@login_required_api
def api_create_reorder():
    data = request.get_json(silent=True) or {}
    medicine_id = str(data.get("medicine_id", "")).strip()
    priority = str(data.get("priority", "NORMAL")).strip().upper()
    if priority not in ("NORMAL", "HIGH", "URGENT"):
        priority = "NORMAL"
    try:
        qty = int(data.get("quantity_ordered", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Quantity ordered must be a whole number."}), 400
    if not medicine_id or qty <= 0:
        return jsonify({"error": "Medicine and positive quantity_ordered are required."}), 400

    try:
        med = store.get_item("medicines", {"medicine_id": medicine_id})
        if not med:
            return jsonify({"error": "Medicine not found."}), 404
        user = current_user()
        now = utc_now_iso()
        reorder_id = f"PO-{date.today().year}-{secrets.randbelow(900) + 100}-{uuid.uuid4().hex[:3].upper()}"
        unit_price = safe_float(med.get("unit_price", 0))
        record = {
            "reorder_id": reorder_id,
            "medicine_id": med["medicine_id"],
            "medicine_name": med["name"],
            "sku": med.get("sku", ""),
            "supplier_id": data.get("supplier_id") or med.get("supplier_id", ""),
            "supplier_name": data.get("supplier_name") or med.get("supplier_name", ""),
            "quantity_ordered": qty,
            "unit_price": round(unit_price, 2),
            "estimated_total": round(qty * unit_price, 2),
            "priority": priority,
            "status": "PENDING",
            "requested_by": user["username"] if user else "system",
            "notes": str(data.get("notes", "")).strip()[:300],
            "created_at": now,
            "updated_at": now,
        }
        store.put_item("reorders", ("reorder_id",), record)

        notifier.publish(
            event_type="REORDER_SUBMITTED",
            subject=f"[MediStock {priority}] Reorder Submitted: {med['name']}",
            message=f"Purchase order {reorder_id} created for {qty} {med.get('unit', 'units')} of {med['name']} ({med['sku']}) from {record['supplier_name'] or 'supplier'}.",
            severity="WARNING" if priority == "URGENT" else "INFO",
            medicine_id=med["medicine_id"],
            metadata={"reorder_id": reorder_id, "quantity": qty},
        )
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return jsonify({"message": "Reorder request submitted.", "reorder": record}), 201


@app.route("/api/reorders/<reorder_id>/status", methods=["PATCH"])
@roles_required_api("admin", "pharmacist")
def api_update_reorder_status(reorder_id: str):
    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status", "")).strip().upper()
    if new_status not in ("PENDING", "APPROVED", "CANCELLED"):
        return jsonify({"error": "Invalid status transition. Use APPROVED, CANCELLED, or use /receive endpoint."}), 400
    try:
        record = store.get_item("reorders", {"reorder_id": reorder_id})
        if not record:
            return jsonify({"error": "Reorder not found."}), 404
        if record.get("status") == "RECEIVED":
            return jsonify({"error": "Received orders cannot be modified."}), 400
        record["status"] = new_status
        record["updated_at"] = utc_now_iso()
        store.put_item("reorders", ("reorder_id",), record)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": f"Reorder marked as {new_status}.", "reorder": record})


@app.route("/api/reorders/<reorder_id>/receive", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_receive_reorder(reorder_id: str):
    data = request.get_json(silent=True) or {}
    user = current_user()
    try:
        order = store.get_item("reorders", {"reorder_id": reorder_id})
        if not order:
            return jsonify({"error": "Reorder not found."}), 404
        if order.get("status") in ("RECEIVED", "CANCELLED"):
            return jsonify({"error": f"Order is already {order['status']}."}), 400

        med = store.get_item("medicines", {"medicine_id": order["medicine_id"]})
        if not med:
            return jsonify({"error": "Linked medicine no longer exists."}), 404

        qty_received = safe_int(data.get("quantity_received") or order["quantity_ordered"])
        if qty_received <= 0:
            return jsonify({"error": "Received quantity must be positive."}), 400

        prev_qty = safe_int(med.get("quantity", 0))
        new_qty = prev_qty + qty_received
        med["quantity"] = new_qty
        if data.get("batch_number"):
            med["batch_number"] = str(data["batch_number"]).strip()[:48]
        if data.get("expiry_date"):
            parsed = parse_iso_date(data["expiry_date"])
            if not parsed:
                return jsonify({"error": "Invalid expiry_date format."}), 400
            med["expiry_date"] = parsed.isoformat()

        now = utc_now_iso()
        med["updated_at"] = now
        store.put_item("medicines", ("medicine_id",), med)

        order["status"] = "RECEIVED"
        order["received_quantity"] = qty_received
        order["received_by"] = user["username"] if user else "system"
        order["updated_at"] = now
        store.put_item("reorders", ("reorder_id",), order)

        record_movement(
            med,
            "RESTOCK",
            qty_received,
            prev_qty,
            new_qty,
            "Central Pharmacy",
            user["username"] if user else "system",
            f"Received purchase order {reorder_id}",
        )
        monitor_result = run_stock_monitor(trigger_source="REORDER_RECEIVED", notify=True)
        notifier.publish(
            event_type="REORDER_RECEIVED",
            subject=f"[MediStock] Stock Received: {med['name']} ({reorder_id})",
            message=f"Received {qty_received} {med.get('unit', 'units')} of {med['name']}. Stock updated from {prev_qty} to {new_qty}.",
            severity="INFO",
            medicine_id=med["medicine_id"],
            metadata={"reorder_id": reorder_id, "new_quantity": new_qty},
        )
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    return jsonify(
        {
            "message": f"Order {reorder_id} received. Stock updated to {new_qty}.",
            "reorder": order,
            "medicine": compute_medicine_status(med),
            "monitor": monitor_result,
        }
    )


# ---------------------------------------------------------------------------
# 15. REST API — Suppliers Directory CRUD
# ---------------------------------------------------------------------------


@app.route("/api/suppliers", methods=["GET"])
@login_required_api
def api_list_suppliers():
    try:
        suppliers = store.list_items("suppliers")
        medicines = store.list_items("medicines")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    med_counts: dict[str, int] = {}
    for m in medicines:
        sid = m.get("supplier_id", "")
        if sid:
            med_counts[sid] = med_counts.get(sid, 0) + 1

    for s in suppliers:
        s["linked_medicines"] = med_counts.get(s["supplier_id"], 0)

    suppliers.sort(key=lambda x: x.get("name", "").lower())
    return jsonify({"suppliers": suppliers, "count": len(suppliers)})


@app.route("/api/suppliers", methods=["POST"])
@roles_required_api("admin", "pharmacist")
def api_create_supplier():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"error": "Supplier name is required."}), 400
    supplier = {
        "supplier_id": f"SUP-{secrets.randbelow(8999) + 1000}",
        "name": name[:120],
        "contact_person": str(data.get("contact_person", "")).strip()[:80],
        "email": str(data.get("email", "")).strip()[:120],
        "phone": str(data.get("phone", "")).strip()[:40],
        "lead_time_days": max(1, safe_int(data.get("lead_time_days", 3), 3)),
        "address": str(data.get("address", "")).strip()[:200],
        "status": "Active" if data.get("status", "Active") == "Active" else "Inactive",
        "rating": min(5.0, max(1.0, round(safe_float(data.get("rating", 4.5), 4.5), 1))),
        "created_at": utc_now_iso(),
    }
    try:
        store.put_item("suppliers", ("supplier_id",), supplier)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": "Supplier added.", "supplier": supplier}), 201


@app.route("/api/suppliers/<supplier_id>", methods=["PUT", "PATCH"])
@roles_required_api("admin", "pharmacist")
def api_update_supplier(supplier_id: str):
    data = request.get_json(silent=True) or {}
    try:
        existing = store.get_item("suppliers", {"supplier_id": supplier_id})
        if not existing:
            return jsonify({"error": "Supplier not found."}), 404
        for field in ("name", "contact_person", "email", "phone", "address", "status"):
            if field in data and data[field] is not None:
                existing[field] = str(data[field]).strip()[:200]
        if "lead_time_days" in data:
            existing["lead_time_days"] = max(1, safe_int(data["lead_time_days"], 3))
        if "rating" in data:
            existing["rating"] = min(5.0, max(1.0, round(safe_float(data["rating"], 4.5), 1)))
        store.put_item("suppliers", ("supplier_id",), existing)
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": "Supplier updated.", "supplier": existing})


@app.route("/api/suppliers/<supplier_id>", methods=["DELETE"])
@roles_required_api("admin", "pharmacist")
def api_delete_supplier(supplier_id: str):
    try:
        existing = store.get_item("suppliers", {"supplier_id": supplier_id})
        if not existing:
            return jsonify({"error": "Supplier not found."}), 404
        store.delete_item("suppliers", {"supplier_id": supplier_id})
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502
    return jsonify({"message": f"Deleted supplier {existing.get('name', supplier_id)}."})


# ---------------------------------------------------------------------------
# 16. REST API — Reports & CSV Exports
# ---------------------------------------------------------------------------


@app.route("/api/reports/summary", methods=["GET"])
@login_required_api
def api_reports_summary():
    try:
        medicines = [compute_medicine_status(m) for m in store.list_items("medicines")]
        movements = store.list_items("movements")
    except (ClientError, BotoCoreError, NoCredentialsError) as exc:
        return jsonify({"error": f"Database error: {exc}"}), 502

    expiry_buckets = {
        "expired": [],
        "days_0_7": [],
        "days_8_30": [],
        "days_31_90": [],
        "over_90": [],
    }
    replenishment_cost = 0.0
    replenishment_items = []
    for m in medicines:
        d = m["days_to_expiry"]
        if d is None or d > 90:
            expiry_buckets["over_90"].append(m)
        elif d < 0:
            expiry_buckets["expired"].append(m)
        elif d <= 7:
            expiry_buckets["days_0_7"].append(m)
        elif d <= 30:
            expiry_buckets["days_8_30"].append(m)
        else:
            expiry_buckets["days_31_90"].append(m)

        if m["stock_status"] in ("LOW_STOCK", "CRITICAL", "OUT_OF_STOCK"):
            target = max(safe_int(m.get("max_stock"), 0), m["reorder_level"] * 2)
            deficit = max(0, target - m["quantity"])
            est_cost = round(deficit * m["unit_price"], 2)
            replenishment_cost += est_cost
            replenishment_items.append(
                {
                    "medicine_id": m["medicine_id"],
                    "name": m["name"],
                    "sku": m["sku"],
                    "supplier_name": m.get("supplier_name", ""),
                    "quantity": m["quantity"],
                    "reorder_level": m["reorder_level"],
                    "suggested_order": deficit,
                    "unit_price": m["unit_price"],
                    "estimated_cost": est_cost,
                    "stock_status": m["stock_status"],
                }
            )

    dispensed_totals: dict[str, dict[str, Any]] = {}
    for mv in movements:
        if mv.get("movement_type") == "DISPENSE":
            mid = mv.get("medicine_id", "")
            rec = dispensed_totals.setdefault(
                mid,
                {
                    "medicine_id": mid,
                    "medicine_name": mv.get("medicine_name", ""),
                    "sku": mv.get("sku", ""),
                    "units_dispensed": 0,
                    "events": 0,
                },
            )
            rec["units_dispensed"] += abs(safe_int(mv.get("quantity_change", 0)))
            rec["events"] += 1

    top_dispensed = sorted(dispensed_totals.values(), key=lambda x: x["units_dispensed"], reverse=True)[:8]
    cat_summary: dict[str, dict[str, Any]] = {}
    for m in medicines:
        cat = m.get("category") or "Other"
        c = cat_summary.setdefault(cat, {"category": cat, "skus": 0, "units": 0, "value": 0.0, "at_risk": 0})
        c["skus"] += 1
        c["units"] += m["quantity"]
        c["value"] = round(c["value"] + m["stock_value"], 2)
        if m["needs_attention"]:
            c["at_risk"] += 1

    return jsonify(
        {
            "total_valuation": round(sum(m["stock_value"] for m in medicines), 2),
            "replenishment_cost": round(replenishment_cost, 2),
            "expired_value": round(sum(m["stock_value"] for m in expiry_buckets["expired"]), 2),
            "expiring_30_value": round(
                sum(m["stock_value"] for m in expiry_buckets["days_0_7"] + expiry_buckets["days_8_30"]), 2
            ),
            "expiry_buckets": {k: len(v) for k, v in expiry_buckets.items()},
            "expiry_items": sorted(
                expiry_buckets["expired"] + expiry_buckets["days_0_7"] + expiry_buckets["days_8_30"] + expiry_buckets["days_31_90"],
                key=lambda x: x["days_to_expiry"] if x["days_to_expiry"] is not None else 9999,
            ),
            "replenishment_items": sorted(replenishment_items, key=lambda x: x["estimated_cost"], reverse=True),
            "top_dispensed": top_dispensed,
            "category_summary": sorted(cat_summary.values(), key=lambda x: x["value"], reverse=True),
        }
    )


@app.route("/api/reports/export/<kind>", methods=["GET"])
@login_required_api
def api_export_csv(kind: str):
    output = io.StringIO()
    writer = csv.writer(output)
    filename = f"medistock_{kind}_{today_iso()}.csv"

    if kind == "inventory":
        writer.writerow([
            "Medicine ID", "SKU", "Name", "Generic Name", "Category", "Batch",
            "Quantity", "Unit", "Reorder Level", "Unit Price", "Total Value",
            "Stock Status", "Expiry Date", "Expiry Status", "Storage", "Location", "Supplier",
        ])
        for m in [compute_medicine_status(x) for x in store.list_items("medicines")]:
            writer.writerow([
                csv_safe_cell(m.get("medicine_id")), csv_safe_cell(m.get("sku")),
                csv_safe_cell(m.get("name")), csv_safe_cell(m.get("generic_name")),
                csv_safe_cell(m.get("category")), csv_safe_cell(m.get("batch_number")),
                m["quantity"], csv_safe_cell(m.get("unit")), m["reorder_level"],
                m["unit_price"], m["stock_value"], m["stock_status"],
                csv_safe_cell(m.get("expiry_date")), m["expiry_status"],
                csv_safe_cell(m.get("storage_condition")), csv_safe_cell(m.get("location")),
                csv_safe_cell(m.get("supplier_name")),
            ])
    elif kind == "reorder":
        writer.writerow([
            "Medicine ID", "SKU", "Name", "Status", "Current Stock",
            "Reorder Level", "Suggested Order", "Unit Price", "Estimated Cost", "Supplier",
        ])
        for m in [compute_medicine_status(x) for x in store.list_items("medicines")]:
            if m["stock_status"] in ("LOW_STOCK", "CRITICAL", "OUT_OF_STOCK"):
                target = max(safe_int(m.get("max_stock"), 0), m["reorder_level"] * 2)
                deficit = max(0, target - m["quantity"])
                writer.writerow([
                    csv_safe_cell(m.get("medicine_id")), csv_safe_cell(m.get("sku")),
                    csv_safe_cell(m.get("name")), m["stock_status"], m["quantity"],
                    m["reorder_level"], deficit, m["unit_price"],
                    round(deficit * m["unit_price"], 2), csv_safe_cell(m.get("supplier_name")),
                ])
    elif kind == "movements":
        writer.writerow([
            "Timestamp", "Medicine ID", "SKU", "Medicine Name", "Type",
            "Quantity Change", "Previous Qty", "New Qty", "Department", "Performed By", "Reason",
        ])
        rows = sorted(store.list_items("movements"), key=lambda x: x.get("created_at", ""), reverse=True)
        for mv in rows:
            writer.writerow([
                csv_safe_cell(mv.get("created_at")), csv_safe_cell(mv.get("medicine_id")),
                csv_safe_cell(mv.get("sku")), csv_safe_cell(mv.get("medicine_name")),
                csv_safe_cell(mv.get("movement_type")), mv.get("quantity_change"),
                mv.get("previous_quantity"), mv.get("new_quantity"),
                csv_safe_cell(mv.get("department")), csv_safe_cell(mv.get("performed_by")),
                csv_safe_cell(mv.get("reason")),
            ])
    else:
        return jsonify({"error": "Unknown export type. Use inventory, reorder, or movements."}), 400

    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# 17. REST API — System AWS Status & User Management (Admin)
# ---------------------------------------------------------------------------


@app.route("/api/system/status", methods=["GET"])
@login_required_api
def api_system_status():
    iam_status = "Not checked (Local Demo Mode)"
    if store.mode == "AWS":
        try:
            sts = boto3.client("sts", region_name=Config.AWS_REGION)
            ident = sts.get_caller_identity()
            iam_status = f"Authenticated ({ident.get('Arn', 'IAM Role')})"
        except (ClientError, BotoCoreError, NoCredentialsError) as exc:
            iam_status = f"Credential error: {exc}"
    else:
        iam_status = "Ready for EC2 IAM Instance Profile (default Boto3 credential chain)"

    return jsonify(
        {
            "mode": store.mode,
            "requested_mode": Config.MEDISTOCK_MODE,
            "aws_region": Config.AWS_REGION,
            "sns_topic_arn": Config.SNS_TOPIC_ARN or "(Simulated locally — set SNS_TOPIC_ARN for live AWS SNS)",
            "sns_mode": "AWS SNS Live" if (store.mode == "AWS" and Config.SNS_TOPIC_ARN) else "Local Simulation",
            "expiry_warning_days": Config.EXPIRY_WARNING_DAYS,
            "iam_status": iam_status,
            "storage": store.health_check(),
            "table_names": Config.TABLES,
            "warning": init_warning,
            "checked_at": utc_now_iso(),
        }
    )


@app.route("/api/users", methods=["GET"])
@roles_required_api("admin")
def api_list_users():
    users = store.list_items("users")
    safe_users = [
        {
            "username": u["username"],
            "full_name": u.get("full_name", u["username"]),
            "email": u.get("email", ""),
            "role": u.get("role", "nurse"),
            "department": u.get("department", ""),
            "active": bool(u.get("active", True)),
            "created_at": u.get("created_at", ""),
        }
        for u in users
    ]
    safe_users.sort(key=lambda x: x["username"])
    return jsonify({"users": safe_users})


@app.route("/api/users", methods=["POST"])
@roles_required_api("admin")
def api_create_user():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))
    role = str(data.get("role", "nurse")).strip().lower()
    if not username or len(username) < 3 or not username.replace("_", "").replace(".", "").isalnum():
        return jsonify({"error": "Username must be at least 3 alphanumeric characters."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if role not in Config.VALID_ROLES:
        return jsonify({"error": "Role must be admin, pharmacist, or nurse."}), 400
    if store.get_item("users", {"username": username}):
        return jsonify({"error": f"Username '{username}' already exists."}), 409

    user_record = {
        "username": username,
        "full_name": str(data.get("full_name", username)).strip()[:80],
        "email": str(data.get("email", "")).strip()[:120],
        "role": role,
        "department": str(data.get("department", "Central Pharmacy")).strip()[:80],
        "active": True,
        "password_hash": generate_password_hash(password),
        "created_at": utc_now_iso(),
    }
    store.put_item("users", ("username",), user_record)
    return (
        jsonify(
            {
                "message": f"User '{username}' created.",
                "user": {k: v for k, v in user_record.items() if k != "password_hash"},
            }
        ),
        201,
    )


@app.route("/api/users/<username>", methods=["PATCH"])
@roles_required_api("admin")
def api_update_user(username: str):
    data = request.get_json(silent=True) or {}
    existing = store.get_item("users", {"username": username})
    if not existing:
        return jsonify({"error": "User not found."}), 404
    me = current_user()
    if "active" in data:
        if me and me["username"] == username and not data["active"]:
            return jsonify({"error": "You cannot deactivate your own admin account."}), 400
        existing["active"] = bool(data["active"])
    if "role" in data:
        role = str(data["role"]).strip().lower()
        if role not in Config.VALID_ROLES:
            return jsonify({"error": "Invalid role."}), 400
        existing["role"] = role
    if "full_name" in data:
        existing["full_name"] = str(data["full_name"]).strip()[:80]
    if "department" in data:
        existing["department"] = str(data["department"]).strip()[:80]
    if data.get("password"):
        if len(str(data["password"])) < 6:
            return jsonify({"error": "Password must be at least 6 characters."}), 400
        existing["password_hash"] = generate_password_hash(str(data["password"]))

    store.put_item("users", ("username",), existing)
    return jsonify(
        {
            "message": f"User '{username}' updated.",
            "user": {k: v for k, v in existing.items() if k != "password_hash"},
        }
    )


# ---------------------------------------------------------------------------
# 18. Entrypoint
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    logger.info("Starting %s in %s mode on http://%s:%d", Config.APP_NAME, store.mode, host, port)
    app.run(host=host, port=port, debug=debug)
