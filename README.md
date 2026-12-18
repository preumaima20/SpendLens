# SpendLens Backend (FastAPI + Postgres, Vercel-ready)

## Deploy on Vercel (5 steps)
1. Push this folder to a GitHub repo.
2. Vercel -> **Add New Project** -> import the repo (no build settings needed).
3. In the project: **Storage -> Create -> Neon (Postgres)** -> connect. This auto-adds `DATABASE_URL`.
4. (Optional, for real AI) add env vars `ANTHROPIC_API_KEY`. Without it, chat/insights/sentence-parsing use built-in rules and receipt scanning returns 503.
5. Deploy. Tables are created automatically on the first request. Check `https://<your-app>.vercel.app/api/health` and `/docs`.

Env vars: see `.env.example` (`DATABASE_URL`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `API_KEY`, `CORS_ORIGINS`).
CORS already allows `https://ahsanaiengineer.github.io`.

> SQLite won't work on Vercel (read-only, ephemeral filesystem) - that's why this uses Postgres.

## Endpoints (all under `/api`)
| Screen | Method & path |
|---|---|
| Health / lists | `GET /health`, `GET /meta` |
| Settings | `GET/PUT /settings` |
| Dashboard | `GET /dashboard?months=6` |
| Income & Expenses | `GET /transactions?type=income\|expense&search=&limit=`, `POST /transactions`, `PUT/DELETE /transactions/{id}` |
| Budgets | `GET /budgets`, `PUT /budgets` (set/update category), `DELETE /budgets/{category}` |
| Cash Flow | `GET /cashflow?months=6` |
| Udhaar | `GET /udhaar`, `POST /udhaar`, `PATCH /udhaar/{id}/paid`, `DELETE /udhaar/{id}` |
| Reports | `GET /reports/summary`, `/reports/forecast`, `/reports/export.csv`, `/reports/report.pdf` |
| AI Assistant | `POST /ai/chat` `{message}` |
| AI Insights | `POST /ai/insights` |
| Add entry from sentence | `POST /ai/parse-entry` `{text, save}` |
| Receipt Scanner | `POST /receipt/scan` (multipart `file`, JPG/PNG, max 4MB) |

Transaction body: `{description, amount, type: "income"|"expense", category, payment_method, date?}`
Udhaar body: `{customer, phone?, amount, due_date}`

Notes: udhaar "Overdue" is computed from `due_date`; marking paid counts toward "Collected" but does not auto-create an income entry.

## Run locally
```
pip install -r requirements.txt uvicorn
export DATABASE_URL=postgresql://...
uvicorn api.index:app --reload
```
Tests: `pytest tests` (needs a Postgres at the URL in `tests/test_api.py`).
