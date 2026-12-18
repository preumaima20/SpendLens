"""SpendLens backend - FastAPI on Vercel (serverless) + Postgres (Neon / Vercel Postgres).

Single entrypoint: Vercel picks up `app` from api/index.py.
"""
import base64
import csv
import io
import json
import os
import re
from urllib.parse import parse_qs, urlencode
from contextlib import contextmanager
from datetime import date, datetime

Date = date  # alias: model fields named `date` would otherwise shadow the type
from typing import Literal, Optional

import httpx
import psycopg
from fastapi import APIRouter, Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL")
    or os.getenv("POSTGRES_URL_NON_POOLING")
)
API_KEY = os.getenv("API_KEY")  # optional: if set, every /api call needs X-API-Key
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CORS_ORIGINS",
        "https://ahsanaiengineer.github.io,http://localhost:5500,http://127.0.0.1:5500,http://localhost:3000",
    ).split(",")
    if o.strip()
]

CATEGORIES = ["Sales", "Food", "Inventory", "Transport", "Bills", "Rent", "Salary", "Shopping", "Other"]
PAYMENTS = ["Cash", "JazzCash", "Easypaisa", "Bank"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    business_name TEXT NOT NULL DEFAULT 'My Business',
    currency TEXT NOT NULL DEFAULT 'PKR',
    monthly_budget NUMERIC(14,2) NOT NULL DEFAULT 50000
);
INSERT INTO settings (id) VALUES (1) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS transactions (
    id BIGSERIAL PRIMARY KEY,
    description TEXT NOT NULL,
    amount NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    type TEXT NOT NULL CHECK (type IN ('income','expense')),
    category TEXT NOT NULL DEFAULT 'Other',
    payment_method TEXT NOT NULL DEFAULT 'Cash',
    date DATE NOT NULL DEFAULT CURRENT_DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions (date DESC);

CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    limit_amount NUMERIC(14,2) NOT NULL CHECK (limit_amount >= 0)
);

CREATE TABLE IF NOT EXISTS udhaar (
    id BIGSERIAL PRIMARY KEY,
    customer TEXT NOT NULL,
    phone TEXT,
    amount NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    due_date DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','paid')),
    paid_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_schema_ready = False


@contextmanager
def db():
    """One short-lived connection per request (right for serverless)."""
    global _schema_ready
    if not DATABASE_URL:
        raise HTTPException(500, "DATABASE_URL is not set")
    with psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False) as conn:
        if not _schema_ready:
            conn.execute(SCHEMA)
            conn.commit()
            _schema_ready = True
        yield conn


def require_key(x_api_key: Optional[str] = Header(default=None)):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(401, "Invalid or missing X-API-Key")


app = FastAPI(title="SpendLens API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
class RestoreVercelPath:
    """Vercel rewrites every URL to /api/index and the app only sees that path.
    vercel.json passes the original path as ?__p=..., and we put it back here."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/index":
            qs = parse_qs(scope.get("query_string", b"").decode(), keep_blank_values=True)
            path = "/" + qs.pop("__p", [""])[0].lstrip("/")
            scope = dict(scope)
            scope["path"] = path
            scope["raw_path"] = path.encode()
            scope["query_string"] = urlencode(qs, doseq=True).encode()
        await self.inner(scope, receive, send)


app.add_middleware(RestoreVercelPath)

api = APIRouter(prefix="/api", dependencies=[Depends(require_key)])


@app.get("/")
def root():
    return {"name": "SpendLens API", "docs": "/docs", "health": "/api/health"}


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class SettingsIn(BaseModel):
    business_name: str = Field(min_length=1, max_length=120)
    currency: str = "PKR"
    monthly_budget: float = Field(ge=0)


class TransactionIn(BaseModel):
    description: str = Field(min_length=1, max_length=300)
    amount: float = Field(gt=0)
    type: Literal["income", "expense"]
    category: str = "Other"
    payment_method: str = "Cash"
    date: Optional[Date] = None


class BudgetIn(BaseModel):
    category: str = Field(min_length=1, max_length=60)
    limit_amount: float = Field(ge=0)


class UdhaarIn(BaseModel):
    customer: str = Field(min_length=1, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)
    amount: float = Field(gt=0)
    due_date: Date


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


class ParseIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    save: bool = False


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def f(v) -> float:
    return float(v or 0)


def clean_tx(r: dict) -> dict:
    r = dict(r)
    r["amount"] = f(r["amount"])
    r["date"] = r["date"].isoformat()
    r["created_at"] = r["created_at"].isoformat()
    return r


def clean_udhaar(r: dict) -> dict:
    r = dict(r)
    r["amount"] = f(r["amount"])
    r["due_date"] = r["due_date"].isoformat()
    r["created_at"] = r["created_at"].isoformat()
    r["paid_at"] = r["paid_at"].isoformat() if r.get("paid_at") else None
    if r["status"] == "paid":
        r["display_status"] = "Paid"
    elif date.fromisoformat(r["due_date"]) < date.today():
        r["display_status"] = "Overdue"
    else:
        r["display_status"] = "Pending"
    return r


def totals(conn) -> dict:
    r = conn.execute(
        """SELECT COALESCE(SUM(amount) FILTER (WHERE type='income'),0) AS income,
                  COALESCE(SUM(amount) FILTER (WHERE type='expense'),0) AS expense
           FROM transactions"""
    ).fetchone()
    income, expense = f(r["income"]), f(r["expense"])
    return {"income": income, "expense": expense, "net": income - expense, "cash_balance": income - expense}


def udhaar_stats(conn) -> dict:
    r = conn.execute(
        """SELECT COALESCE(SUM(amount) FILTER (WHERE status='pending'),0) AS outstanding,
                  COUNT(DISTINCT lower(customer)) FILTER (WHERE status='pending') AS customers,
                  COALESCE(SUM(amount) FILTER (WHERE status='pending' AND due_date < CURRENT_DATE),0) AS overdue,
                  COALESCE(SUM(amount) FILTER (WHERE status='paid'),0) AS collected
           FROM udhaar"""
    ).fetchone()
    return {
        "total_outstanding": f(r["outstanding"]),
        "customers": r["customers"],
        "overdue_amount": f(r["overdue"]),
        "collected": f(r["collected"]),
    }


def monthly_series(conn, months: int = 6) -> list:
    rows = conn.execute(
        """SELECT to_char(m,'Mon YYYY') AS label, to_char(m,'YYYY-MM') AS key,
                  COALESCE(SUM(t.amount) FILTER (WHERE t.type='income'),0) AS income,
                  COALESCE(SUM(t.amount) FILTER (WHERE t.type='expense'),0) AS expense
           FROM generate_series(date_trunc('month',CURRENT_DATE) - (interval '1 month') * (%s - 1),
                                date_trunc('month',CURRENT_DATE), interval '1 month') AS m
           LEFT JOIN transactions t ON date_trunc('month', t.date) = m
           GROUP BY m ORDER BY m""",
        (months,),
    ).fetchall()
    return [
        {"label": r["label"], "month": r["key"], "income": f(r["income"]), "expense": f(r["expense"]),
         "net": f(r["income"]) - f(r["expense"])}
        for r in rows
    ]


def month_spend_by_category(conn) -> dict:
    rows = conn.execute(
        """SELECT category, SUM(amount) AS spent FROM transactions
           WHERE type='expense' AND date_trunc('month',date)=date_trunc('month',CURRENT_DATE)
           GROUP BY category"""
    ).fetchall()
    return {r["category"]: f(r["spent"]) for r in rows}


def forecast(conn) -> dict:
    series = [m for m in monthly_series(conn, 6)]
    # use up to the last 3 months that actually have activity
    active = [m for m in series if m["income"] or m["expense"]][-3:]
    if not active:
        return {"estimate": 0.0, "based_on_months": 0, "note": "No data yet."}
    est = sum(m["net"] for m in active) / len(active)
    return {
        "estimate": round(est, 2),
        "based_on_months": len(active),
        "note": "Basic estimate (average net of recent months), not a guaranteed forecast.",
    }


def business_snapshot(conn) -> dict:
    s = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
    cur = monthly_series(conn, 1)[0]
    cats = month_spend_by_category(conn)
    return {
        "business_name": s["business_name"],
        "currency": s["currency"],
        "monthly_budget": f(s["monthly_budget"]),
        "all_time": totals(conn),
        "this_month": cur,
        "spend_by_category_this_month": cats,
        "udhaar": udhaar_stats(conn),
        "forecast": forecast(conn),
        "last_6_months": monthly_series(conn, 6),
    }


def rs(n: float) -> str:
    return f"Rs. {n:,.0f}"


# --------------------------------------------------------------------------- #
# Claude helper (optional - everything falls back to rules if no key)
# --------------------------------------------------------------------------- #
def claude(system: str, user_content, max_tokens: int = 700) -> Optional[str]:
    if not ANTHROPIC_API_KEY:
        return None
    try:
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": ANTHROPIC_MODEL,
                "max_tokens": max_tokens,
                "system": system,
                "messages": [{"role": "user", "content": user_content}],
            },
            timeout=25,
        )
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json()["content"])
    except Exception:
        return None


def extract_json(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Health + Settings
# --------------------------------------------------------------------------- #
@api.get("/health")
def health():
    with db() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "ai_enabled": bool(ANTHROPIC_API_KEY)}


@api.get("/meta")
def meta():
    return {"categories": CATEGORIES, "payment_methods": PAYMENTS, "types": ["income", "expense"]}


@api.get("/settings")
def get_settings():
    with db() as conn:
        s = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
    return {"business_name": s["business_name"], "currency": s["currency"], "monthly_budget": f(s["monthly_budget"])}


@api.put("/settings")
def put_settings(body: SettingsIn):
    with db() as conn:
        conn.execute(
            "UPDATE settings SET business_name=%s, currency=%s, monthly_budget=%s WHERE id=1",
            (body.business_name, body.currency, body.monthly_budget),
        )
        conn.commit()
    return body.model_dump()


# --------------------------------------------------------------------------- #
# Transactions (Income & Expenses)
# --------------------------------------------------------------------------- #
@api.get("/transactions")
def list_transactions(
    type: Optional[Literal["income", "expense"]] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    search: Optional[str] = None,
):
    where, params = [], []
    if type:
        where.append("type=%s"); params.append(type)
    if search:
        where.append("description ILIKE %s"); params.append(f"%{search}%")
    sql = "SELECT * FROM transactions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY date DESC, id DESC LIMIT %s OFFSET %s"
    with db() as conn:
        rows = conn.execute(sql, (*params, limit, offset)).fetchall()
    return [clean_tx(r) for r in rows]


@api.post("/transactions", status_code=201)
def create_transaction(t: TransactionIn):
    with db() as conn:
        r = conn.execute(
            """INSERT INTO transactions (description, amount, type, category, payment_method, date)
               VALUES (%s,%s,%s,%s,%s,COALESCE(%s, CURRENT_DATE)) RETURNING *""",
            (t.description, t.amount, t.type, t.category, t.payment_method, t.date),
        ).fetchone()
        conn.commit()
    return clean_tx(r)


@api.put("/transactions/{tx_id}")
def update_transaction(tx_id: int, t: TransactionIn):
    with db() as conn:
        r = conn.execute(
            """UPDATE transactions SET description=%s, amount=%s, type=%s, category=%s,
                      payment_method=%s, date=COALESCE(%s, date) WHERE id=%s RETURNING *""",
            (t.description, t.amount, t.type, t.category, t.payment_method, t.date, tx_id),
        ).fetchone()
        conn.commit()
    if not r:
        raise HTTPException(404, "Transaction not found")
    return clean_tx(r)


@api.delete("/transactions/{tx_id}", status_code=204)
def delete_transaction(tx_id: int):
    with db() as conn:
        n = conn.execute("DELETE FROM transactions WHERE id=%s", (tx_id,)).rowcount
        conn.commit()
    if not n:
        raise HTTPException(404, "Transaction not found")
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Budgets
# --------------------------------------------------------------------------- #
@api.get("/budgets")
def list_budgets():
    with db() as conn:
        rows = conn.execute("SELECT * FROM budgets ORDER BY category").fetchall()
        spent = month_spend_by_category(conn)
        monthly = f(conn.execute("SELECT monthly_budget FROM settings WHERE id=1").fetchone()["monthly_budget"])
    out = []
    for r in rows:
        limit, used = f(r["limit_amount"]), spent.get(r["category"], 0.0)
        out.append({
            "category": r["category"], "limit_amount": limit, "spent": used,
            "remaining": limit - used,
            "percent": round(used / limit * 100, 1) if limit else 0,
            "status": "over" if used > limit else ("warning" if limit and used / limit >= 0.8 else "ok"),
        })
    return {"monthly_budget": monthly, "categories": out}


@api.put("/budgets")
def set_budget(b: BudgetIn):
    """Create or update a category budget ('+ Set Budget')."""
    with db() as conn:
        conn.execute(
            """INSERT INTO budgets (category, limit_amount) VALUES (%s,%s)
               ON CONFLICT (category) DO UPDATE SET limit_amount = EXCLUDED.limit_amount""",
            (b.category, b.limit_amount),
        )
        conn.commit()
    return b.model_dump()


@api.delete("/budgets/{category}", status_code=204)
def delete_budget(category: str):
    with db() as conn:
        conn.execute("DELETE FROM budgets WHERE category=%s", (category,))
        conn.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Udhaar tracker
# --------------------------------------------------------------------------- #
@api.get("/udhaar")
def list_udhaar():
    with db() as conn:
        rows = conn.execute("SELECT * FROM udhaar ORDER BY status DESC, due_date ASC, id DESC").fetchall()
        stats = udhaar_stats(conn)
    return {"stats": stats, "records": [clean_udhaar(r) for r in rows]}


@api.post("/udhaar", status_code=201)
def create_udhaar(u: UdhaarIn):
    with db() as conn:
        r = conn.execute(
            "INSERT INTO udhaar (customer, phone, amount, due_date) VALUES (%s,%s,%s,%s) RETURNING *",
            (u.customer, u.phone, u.amount, u.due_date),
        ).fetchone()
        conn.commit()
    return clean_udhaar(r)


@api.patch("/udhaar/{uid}/paid")
def mark_udhaar_paid(uid: int):
    with db() as conn:
        r = conn.execute(
            "UPDATE udhaar SET status='paid', paid_at=now() WHERE id=%s RETURNING *", (uid,)
        ).fetchone()
        conn.commit()
    if not r:
        raise HTTPException(404, "Udhaar record not found")
    return clean_udhaar(r)


@api.delete("/udhaar/{uid}", status_code=204)
def delete_udhaar(uid: int):
    with db() as conn:
        n = conn.execute("DELETE FROM udhaar WHERE id=%s", (uid,)).rowcount
        conn.commit()
    if not n:
        raise HTTPException(404, "Udhaar record not found")
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Dashboard + Cash flow
# --------------------------------------------------------------------------- #
@api.get("/dashboard")
def dashboard(months: int = Query(6, ge=1, le=24)):
    with db() as conn:
        t = totals(conn)
        s = conn.execute("SELECT monthly_budget FROM settings WHERE id=1").fetchone()
        series = monthly_series(conn, months)
        spent = sum(month_spend_by_category(conn).values())
        recent = conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC LIMIT 5").fetchall()
    budget = f(s["monthly_budget"])
    return {
        "cash_balance": t["cash_balance"],
        "total_income": t["income"],
        "total_expenses": t["expense"],
        "net_profit": t["net"],
        "cash_flow": series,
        "monthly_budget": {
            "budget": budget, "spent": spent,
            "percent": round(spent / budget * 100, 1) if budget else 0,
        },
        "recent_transactions": [clean_tx(r) for r in recent],
    }


@api.get("/cashflow")
def cashflow(months: int = Query(6, ge=1, le=24)):
    with db() as conn:
        t = totals(conn)
        u = udhaar_stats(conn)
        series = monthly_series(conn, months)
    return {
        "total_inflow": t["income"], "total_outflow": t["expense"], "net_cash_flow": t["net"],
        "outstanding_udhaar": u["total_outstanding"], "monthly": series,
    }


# --------------------------------------------------------------------------- #
# Reports & forecast
# --------------------------------------------------------------------------- #
@api.get("/reports/summary")
def report_summary(months: int = Query(6, ge=1, le=24)):
    with db() as conn:
        t = totals(conn)
        series = monthly_series(conn, months)
        by_cat = conn.execute(
            """SELECT type, category, SUM(amount) AS total FROM transactions
               GROUP BY type, category ORDER BY total DESC"""
        ).fetchall()
        fc = forecast(conn)
    return {
        "income": t["income"], "expenses": t["expense"], "net_profit": t["net"],
        "by_category": [{"type": r["type"], "category": r["category"], "total": f(r["total"])} for r in by_cat],
        "monthly": series, "forecast": fc,
    }


@api.get("/reports/forecast")
def report_forecast():
    with db() as conn:
        return forecast(conn)


@api.get("/reports/export.csv")
def export_csv():
    with db() as conn:
        rows = conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Description", "Type", "Category", "Payment", "Amount (PKR)"])
    for r in rows:
        w.writerow([r["date"].isoformat(), r["description"], r["type"], r["category"], r["payment_method"], f(r["amount"])])
    return Response(
        buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="spendlens-transactions.csv"'},
    )


@api.get("/reports/report.pdf")
def export_pdf():
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    with db() as conn:
        snap = business_snapshot(conn)
        recent = conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC LIMIT 25").fetchall()
        by_cat = conn.execute(
            "SELECT type, category, SUM(amount) AS total FROM transactions GROUP BY type, category ORDER BY type, total DESC"
        ).fetchall()

    ss = getSampleStyleSheet()
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, title="SpendLens Report")
    el = [
        Paragraph(f"{snap['business_name']} - Profit & Loss Report", ss["Title"]),
        Paragraph(f"Generated {datetime.now():%d %b %Y}", ss["Normal"]),
        Spacer(1, 14),
    ]

    def tbl(data, widths=None, head=colors.HexColor("#1f2937")):
        t = Table(data, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), head), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.lightgrey), ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
        ]))
        return t

    a = snap["all_time"]
    el += [tbl([["Metric", "Amount"], ["Total Income", rs(a["income"])], ["Total Expenses", rs(a["expense"])],
                ["Net Profit / Loss", rs(a["net"])], ["Outstanding Udhaar", rs(snap["udhaar"]["total_outstanding"])],
                ["Estimated next period", rs(snap["forecast"]["estimate"])]], [250, 180]), Spacer(1, 14)]
    el += [Paragraph("Monthly Summary", ss["Heading2"]),
           tbl([["Month", "Income", "Expenses", "Net"]] +
               [[m["label"], rs(m["income"]), rs(m["expense"]), rs(m["net"])] for m in snap["last_6_months"]]),
           Spacer(1, 14)]
    if by_cat:
        el += [Paragraph("By Category", ss["Heading2"]),
               tbl([["Type", "Category", "Total"]] + [[r["type"].title(), r["category"], rs(f(r["total"]))] for r in by_cat]),
               Spacer(1, 14)]
    if recent:
        el += [Paragraph("Recent Transactions", ss["Heading2"]),
               tbl([["Date", "Details", "Type", "Amount"]] +
                   [[r["date"].isoformat(), r["description"][:40], r["type"].title(), rs(f(r["amount"]))] for r in recent])]
    doc.build(el)
    return Response(out.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="spendlens-report.pdf"'})


# --------------------------------------------------------------------------- #
# AI: assistant, insights, sentence -> entry, receipt scanner
# --------------------------------------------------------------------------- #
def rule_based_answer(msg: str, snap: dict) -> str:
    m = msg.lower()
    cur, a, ud = snap["this_month"], snap["all_time"], snap["udhaar"]
    if any(k in m for k in ["profit", "munafa", "nafa", "loss", "nuksan"]):
        return (f"Is mahine ka profit {rs(cur['net'])} hai (income {rs(cur['income'])}, expenses {rs(cur['expense'])}). "
                f"Overall net profit {rs(a['net'])} hai.")
    if any(k in m for k in ["expense", "kharch", "spend", "kharcha"]):
        top = sorted(snap["spend_by_category_this_month"].items(), key=lambda x: -x[1])[:3]
        extra = (" Sab se zyada kharcha: " + ", ".join(f"{c} ({rs(v)})" for c, v in top) + ".") if top else ""
        return f"Is mahine ke total expenses {rs(cur['expense'])} hain; overall {rs(a['expense'])}.{extra}"
    if any(k in m for k in ["udhaar", "udhar", "credit", "owe", "baqaya"]):
        return (f"Total udhaar baqi: {rs(ud['total_outstanding'])} ({ud['customers']} customers). "
                f"Overdue: {rs(ud['overdue_amount'])}. Ab tak wasool: {rs(ud['collected'])}.")
    if any(k in m for k in ["tip", "save", "bachat", "saving"]):
        tips = []
        if snap["monthly_budget"] and cur["expense"] > snap["monthly_budget"]:
            tips.append("Monthly budget cross ho chuka hai - non-essential kharche kam karein.")
        if ud["overdue_amount"]:
            tips.append(f"{rs(ud['overdue_amount'])} ka udhaar overdue hai - customers se wasooli karein.")
        top = sorted(snap["spend_by_category_this_month"].items(), key=lambda x: -x[1])[:1]
        if top:
            tips.append(f"Sab se bara kharcha {top[0][0]} hai ({rs(top[0][1])}) - suppliers se behtar rate lein.")
        return " ".join(tips) or "Abhi kaafi data nahi hai. Kuch transactions add karein, phir main tips dunga."
    if any(k in m for k in ["balance", "cash"]):
        return f"Aap ka cash balance {rs(a['net'])} hai."
    return ("Main income, expenses, profit, udhaar aur saving tips ke baare mein madad kar sakta hoon. "
            "Try: \"Is mahine ka profit kitna hai?\"")


@api.post("/ai/chat")
def ai_chat(body: ChatIn):
    with db() as conn:
        snap = business_snapshot(conn)
    sys = ("You are SpendLens Finance Assistant for a small Pakistani business. Answer in the same language the user "
           "uses (English or Roman Urdu), concisely, using ONLY the JSON data given. Amounts are in PKR (write 'Rs. 1,234'). "
           "If data is missing, say so. Never invent numbers.")
    text = claude(sys, f"Business data:\n{json.dumps(snap, default=str)}\n\nQuestion: {body.message}")
    return {"reply": text or rule_based_answer(body.message, snap), "source": "claude" if text else "rules"}


@api.post("/ai/insights")
def ai_insights():
    with db() as conn:
        snap = business_snapshot(conn)
        big = conn.execute(
            """SELECT description, amount, category, date FROM transactions WHERE type='expense'
               ORDER BY amount DESC LIMIT 5"""
        ).fetchall()
    insights = []
    cur = snap["this_month"]
    if cur["expense"] > cur["income"] and cur["expense"] > 0:
        insights.append({"level": "warning", "text": f"Is mahine expenses ({rs(cur['expense'])}) income ({rs(cur['income'])}) se zyada hain."})
    if snap["monthly_budget"] and cur["expense"] > 0.8 * snap["monthly_budget"]:
        insights.append({"level": "warning", "text": f"Monthly budget ka {cur['expense'] / snap['monthly_budget'] * 100:.0f}% use ho chuka hai."})
    if snap["udhaar"]["overdue_amount"]:
        insights.append({"level": "alert", "text": f"{rs(snap['udhaar']['overdue_amount'])} ka udhaar overdue hai."})
    cats = sorted(snap["spend_by_category_this_month"].items(), key=lambda x: -x[1])
    if cats and cur["expense"]:
        c, v = cats[0]
        insights.append({"level": "info", "text": f"Sab se bara kharcha {c}: {rs(v)} ({v / cur['expense'] * 100:.0f}% of expenses)."})
    if not insights:
        insights.append({"level": "ok", "text": "Sab theek lag raha hai. Aur data add karne se analysis behtar hoga."})
    sys = "You are a financial analyst for a small Pakistani business. Give 3-5 short, specific, actionable insights (unusual spending, savings opportunities). Use Roman Urdu mixed with English. Use only the data given."
    summary = claude(sys, f"Data:\n{json.dumps(snap, default=str)}\nLargest expenses:\n{json.dumps([{**dict(b), 'amount': f(b['amount']), 'date': str(b['date'])} for b in big])}")
    return {"insights": insights, "summary": summary, "source": "claude" if summary else "rules"}


CATEGORY_HINTS = {
    "Food": ["khana", "food", "lunch", "dinner", "chai", "tea", "biryani", "restaurant"],
    "Transport": ["petrol", "fuel", "rickshaw", "uber", "careem", "transport", "bus", "kiraya"],
    "Bills": ["bill", "electricity", "bijli", "gas", "internet", "wifi", "phone"],
    "Rent": ["rent", "kiraya dukan"],
    "Salary": ["salary", "tankhwah", "wages"],
    "Inventory": ["stock", "inventory", "maal", "supplier", "purchase"],
    "Shopping": ["shopping", "kapray", "bought"],
    "Sales": ["sale", "sold", "becha", "bikri", "payment received", "income"],
}


def rule_based_parse(text: str) -> dict:
    t = text.lower()
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)(?:\s*(k|hazar|hazaar|thousand)\b)?", t)
    amount = 0.0
    if m:
        amount = float(m.group(1).replace(",", ""))
        if m.group(2):
            amount *= 1000
    is_income = any(k in t for k in ["sale", "sold", "becha", "bikri", "received", "mila", "income", "wasool"])
    category = "Sales" if is_income else "Other"
    for cat, kws in CATEGORY_HINTS.items():
        if cat != "Sales" and any(k in t for k in kws):
            category = cat
            break
    pay = next((p for p in PAYMENTS if re.search(rf"\b{p.lower()}\b", t)), "Cash")
    return {"description": text.strip()[:300], "amount": amount, "type": "income" if is_income else "expense",
            "category": category, "payment_method": pay, "date": date.today().isoformat()}


@api.post("/ai/parse-entry")
def ai_parse_entry(body: ParseIn):
    """'Aaj 2500 ka petrol dala JazzCash se' -> structured entry (optionally saved)."""
    sys = (f"Extract ONE business transaction from the user's sentence (English or Roman Urdu). Return ONLY JSON with keys: "
           f"description (string), amount (number, PKR), type ('income' or 'expense'), category (one of {CATEGORIES}), "
           f"payment_method (one of {PAYMENTS}), date (YYYY-MM-DD; today is {date.today().isoformat()}).")
    data = extract_json(claude(sys, body.text, max_tokens=300)) or rule_based_parse(body.text)
    try:
        entry = TransactionIn(
            description=str(data.get("description") or body.text)[:300],
            amount=float(data.get("amount") or 0),
            type=data.get("type") if data.get("type") in ("income", "expense") else "expense",
            category=data.get("category") if data.get("category") in CATEGORIES else "Other",
            payment_method=data.get("payment_method") if data.get("payment_method") in PAYMENTS else "Cash",
            date=date.fromisoformat(data["date"]) if data.get("date") else date.today(),
        )
    except Exception:
        raise HTTPException(422, "Could not understand an amount in that sentence")
    if body.save:
        return {"saved": True, "transaction": create_transaction(entry)}
    return {"saved": False, "draft": {**entry.model_dump(), "date": entry.date.isoformat()}}


@api.post("/receipt/scan")
async def scan_receipt(file: UploadFile = File(...)):
    """Receipt image -> extracted text + suggested entry. Uses Claude vision (Tesseract can't run on Vercel)."""
    if file.content_type not in ("image/jpeg", "image/png"):
        raise HTTPException(415, "Please upload a JPG or PNG image")
    raw = await file.read()
    if len(raw) > 4 * 1024 * 1024:  # Vercel request body limit is ~4.5MB
        raise HTTPException(413, "Image too large (max 4MB)")
    if not ANTHROPIC_API_KEY:
        raise HTTPException(503, "Receipt scanning needs ANTHROPIC_API_KEY on the server")
    sys = (f"Read this receipt. Return ONLY JSON: text (full transcribed text), merchant, total (number), "
           f"date (YYYY-MM-DD or null), category (one of {CATEGORIES}), payment_method (one of {PAYMENTS} or null).")
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": file.content_type, "data": base64.b64encode(raw).decode()}},
        {"type": "text", "text": "Extract the receipt details."},
    ]
    data = extract_json(claude(sys, content, max_tokens=900))
    if not data:
        raise HTTPException(502, "Could not read the receipt. Try a clearer photo.")
    return {
        "text": data.get("text", ""),
        "suggested_entry": {
            "description": f"Receipt - {data.get('merchant') or 'Unknown'}",
            "amount": data.get("total"), "type": "expense",
            "category": data.get("category") if data.get("category") in CATEGORIES else "Other",
            "payment_method": data.get("payment_method") if data.get("payment_method") in PAYMENTS else "Cash",
            "date": data.get("date") or date.today().isoformat(),
        },
    }


app.include_router(api)

