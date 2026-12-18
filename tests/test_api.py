import os
import sys
from datetime import date, timedelta

os.environ.setdefault("DATABASE_URL", "postgresql://pgt@localhost:5544/sl")
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))

from fastapi.testclient import TestClient  # noqa: E402

import index  # noqa: E402

c = TestClient(index.app)
today = date.today()


def test_flow():
    with index.db() as conn:
        conn.execute("TRUNCATE transactions, budgets, udhaar RESTART IDENTITY")
        conn.commit()
    assert c.get("/api/health").json()["status"] == "ok"
    assert c.get("/api/dashboard").json()["cash_balance"] == 0

    # settings
    r = c.put("/api/settings", json={"business_name": "Ali Store", "currency": "PKR", "monthly_budget": 50000})
    assert r.status_code == 200 and c.get("/api/settings").json()["business_name"] == "Ali Store"

    # transactions
    r = c.post("/api/transactions", json={"description": "Sale", "amount": 10000, "type": "income", "category": "Sales", "payment_method": "JazzCash"})
    assert r.status_code == 201
    tid = r.json()["id"]
    c.post("/api/transactions", json={"description": "Petrol", "amount": 2500, "type": "expense", "category": "Transport"})
    c.post("/api/transactions", json={"description": "Rent", "amount": 8000, "type": "expense", "category": "Rent", "date": str(today)})
    assert c.post("/api/transactions", json={"description": "x", "amount": -5, "type": "expense"}).status_code == 422
    assert len(c.get("/api/transactions?type=expense").json()) == 2
    assert len(c.get("/api/transactions?search=petr").json()) == 1
    assert c.put(f"/api/transactions/{tid}", json={"description": "Sale", "amount": 12000, "type": "income"}).json()["amount"] == 12000

    d = c.get("/api/dashboard").json()
    assert d["total_income"] == 12000 and d["total_expenses"] == 10500 and d["net_profit"] == 1500
    assert len(d["cash_flow"]) == 6 and d["monthly_budget"]["spent"] == 10500

    # budgets
    assert c.put("/api/budgets", json={"category": "Transport", "limit_amount": 2000}).status_code == 200
    b = c.get("/api/budgets").json()["categories"][0]
    assert b["spent"] == 2500 and b["status"] == "over"

    # udhaar
    u = c.post("/api/udhaar", json={"customer": "Bilal", "phone": "0300", "amount": 3000, "due_date": str(today - timedelta(days=2))}).json()
    c.post("/api/udhaar", json={"customer": "Sana", "amount": 1000, "due_date": str(today + timedelta(days=5))})
    ul = c.get("/api/udhaar").json()
    assert ul["stats"]["total_outstanding"] == 4000 and ul["stats"]["overdue_amount"] == 3000 and ul["stats"]["customers"] == 2
    assert c.patch(f"/api/udhaar/{u['id']}/paid").json()["display_status"] == "Paid"
    assert c.get("/api/udhaar").json()["stats"]["collected"] == 3000
    assert c.get("/api/cashflow").json()["outstanding_udhaar"] == 1000

    # reports
    assert c.get("/api/reports/summary").json()["net_profit"] == 1500
    assert c.get("/api/reports/forecast").json()["estimate"] == 1500
    csv_r = c.get("/api/reports/export.csv")
    assert csv_r.text.startswith("Date,Description") and "Petrol" in csv_r.text
    pdf = c.get("/api/reports/report.pdf")
    assert pdf.content[:4] == b"%PDF"

    # AI (rule fallback)
    assert "profit" in c.post("/api/ai/chat", json={"message": "Is mahine ka profit kitna hai?"}).json()["reply"].lower()
    assert c.post("/api/ai/insights").json()["insights"]
    p = c.post("/api/ai/parse-entry", json={"text": "aaj 2500 ka petrol dala jazzcash se"}).json()["draft"]
    assert p["amount"] == 2500 and p["category"] == "Transport" and p["payment_method"] == "JazzCash"
    assert c.post("/api/ai/parse-entry", json={"text": "bech diya 4k", "save": True}).json()["saved"] is True
    assert c.post("/api/receipt/scan", files={"file": ("r.png", b"x", "image/png")}).status_code == 503

    # deletes
    assert c.delete(f"/api/transactions/{tid}").status_code == 204
    assert c.delete(f"/api/transactions/{tid}").status_code == 404
    assert c.delete("/api/budgets/Transport").status_code == 204


def test_api_key():
    index.API_KEY = "secret"
    try:
        assert c.get("/api/health").status_code == 401
        assert c.get("/api/health", headers={"X-API-Key": "secret"}).status_code == 200
    finally:
        index.API_KEY = None
