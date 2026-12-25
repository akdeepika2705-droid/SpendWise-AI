import base64
import csv
import io
import os
import re
from collections import defaultdict
import requests

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "pdf", "txt", "csv"}

CATEGORY_KEYWORDS = {
    "Groceries": [
        "grocery", "groceries", "supermarket", "dmart", "bigbasket",
        "vegetables", "milk", "rice", "kirana",
    ],
    "Eating out": [
        "restaurant", "cafe", "coffee", "zomato", "swiggy",
        "dining", "lunch", "dinner", "bakery", "pizza",
    ],
    "Personal care": [
        "salon", "pharmacy", "chemist", "shampoo", "serum",
        "soap", "skincare", "cosmetic", "clinic",
    ],
    "Unplanned shopping": [
        "mall", "fashion", "clothes", "shoes", "amazon",
        "flipkart", "myntra", "accessories",
    ],
    "Utilities & Bills": [
        "electricity", "eb bill", "tneb", "water", "broadband",
        "wifi", "recharge", "gas", "rent",
    ],
    "Transport": [
        "uber", "ola", "metro", "bus", "petrol",
        "fuel", "irctc", "auto", "parking",
    ],
}

RECURRING_KEYWORDS = [
    "subscription", "netflix", "spotify", "rent", "emi", "insurance",
    "wifi", "broadband", "electricity", "tneb", "recharge", "plan",
]


def allowed_document(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _categorize_text(label: str) -> str:
    low = label.lower()
    for category, words in CATEGORY_KEYWORDS.items():
        if any(w in low for w in words):
            return category
    return "General"


def _is_recurring(label: str) -> bool:
    low = label.lower()
    return any(w in low for w in RECURRING_KEYWORDS)


def _parse_amount(raw: str) -> float:
    cleaned = re.sub(r"[^\d.]", "", str(raw or ""))
    if not cleaned:
        return 0.0
    try:
        val = float(cleaned)
        return val if val > 0 else 0.0
    except ValueError:
        return 0.0


def _extract_lines_from_bytes(filename: str, raw_bytes: bytes) -> list[dict]:
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    items: list[dict] = []

    if ext == "csv":
        text = raw_bytes.decode("utf-8-sig", errors="ignore")
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            norm = {
                k.strip().lower(): (v or "").strip()
                for k, v in row.items()
                if k is not None
            }
            title = (
                norm.get("title")
                or norm.get("item")
                or norm.get("description")
                or norm.get("merchant")
                or norm.get("name")
                or norm.get("label")
            )
            amt_raw = (
                norm.get("amount")
                or norm.get("price")
                or norm.get("total")
                or norm.get("cost")
                or norm.get("value")
                or norm.get("inr")
                or norm.get("rs")
                or ""
            )
            amount = _parse_amount(amt_raw)
            if title and amount > 0:
                cat = norm.get("category") or _categorize_text(title)
                items.append({
                    "title": title,
                    "category": cat,
                    "amount": round(amount, 2),
                    "recurring": _is_recurring(f"{title} {cat}"),
                })
        if items:
            return items

    text = raw_bytes.decode("utf-8-sig", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.search(
            r"(.+?)[\s,:\-–]+(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d{1,2})?)$",
            line,
            re.I,
        )
        if match:
            title = match.group(1).strip(" -•*,")
            amount = _parse_amount(match.group(2))
            if title and amount > 0:
                cat = _categorize_text(title)
                items.append({
                    "title": title,
                    "category": cat,
                    "amount": round(amount, 2),
                    "recurring": _is_recurring(title),
                })

    if not items:
        base_title = (
            filename.rsplit(".", 1)[0]
            .replace("_", " ")
            .replace("-", " ")
            .strip()
            or "Uploaded Bill"
        )
        items.append({
            "title": base_title.title(),
            "category": _categorize_text(base_title),
            "amount": 0.0,
            "recurring": _is_recurring(base_title),
        })
    return items


def _call_sarvam_document_ai(filename: str, mime_type: str, raw_bytes: bytes) -> list[dict] | None:
    api_key = os.getenv("SARVAM_API_KEY", "").strip()
    doc_url = os.getenv("SARVAM_DOC_AI_URL", "").strip()
    if not api_key or not doc_url:
        return None

    try:
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        resp = requests.post(
            doc_url,
            headers={
                "api-subscription-key": api_key,
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "filename": filename,
                "mime_type": mime_type or "application/octet-stream",
                "document_base64": encoded,
            },
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()

        raw_items = payload.get("items") or payload.get("transactions") or []
        parsed: list[dict] = []
        for entry in raw_items:
            title = str(
                entry.get("title")
                or entry.get("item")
                or entry.get("description")
                or ""
            ).strip()
            amount = _parse_amount(entry.get("amount") or entry.get("price") or 0.0)
            if title and amount > 0:
                cat = str(entry.get("category") or _categorize_text(title)).strip()
                parsed.append({
                    "title": title,
                    "category": cat,
                    "amount": round(amount, 2),
                    "recurring": bool(entry.get("recurring", _is_recurring(f"{title} {cat}"))),
                })
        return parsed or None
    except Exception as err:
        print(f"[DocAI fallback] {type(err).__name__}: {err}")
        return None


def analyze_document(filename: str, mime_type: str, raw_bytes: bytes) -> dict:
    ai_items = _call_sarvam_document_ai(filename, mime_type, raw_bytes)
    if ai_items is not None:
        items = ai_items
        source = "sarvam_document_ai"
    else:
        items = _extract_lines_from_bytes(filename, raw_bytes)
        source = "local_document_parser"

    category_totals: dict[str, float] = defaultdict(float)
    recurring_items: list[dict] = []
    total_spend = 0.0

    for item in items:
        amt = float(item["amount"])
        category_totals[item["category"]] += amt
        total_spend += amt
        if item["recurring"]:
            recurring_items.append(item)

    leakage_categories = {"Eating out", "Unplanned shopping"}
    leakage_total = round(
        sum(v for k, v in category_totals.items() if k in leakage_categories), 2
    )

    highlights: list[str] = []
    if leakage_total > 0:
        highlights.append(
            f"Eating out and unplanned shopping account for ₹{leakage_total:,.0f}."
        )
    if recurring_items:
        rec_total = sum(x["amount"] for x in recurring_items)
        highlights.append(
            f"Detected {len(recurring_items)} recurring/bill item(s) totaling ₹{rec_total:,.0f}."
        )
    if category_totals:
        top_cat, top_amt = max(category_totals.items(), key=lambda x: x[1])
        highlights.append(f"Highest category: {top_cat} (₹{top_amt:,.0f}).")

    return {
        "filename": filename,
        "source": source,
        "items": items,
        "category_breakdown": [
            {"category": k, "amount": round(v, 2)}
            for k, v in sorted(category_totals.items(), key=lambda x: x[1], reverse=True)
        ],
        "recurring_items": recurring_items,
        "leakage_total": leakage_total,
        "total_rend": round(total_spend, 2),
        "total_spend": round(total_spend, 2),
        "highlights": highlights,
    }