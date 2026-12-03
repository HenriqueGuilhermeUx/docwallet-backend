"""Read-only commercial release preflight. Run in the DocWallet Render shell.
No app import, provider calls, customer identifiers, or database mutations.
"""
import json
import os
from sqlalchemy import create_engine, text

url = os.environ.get("DATABASE_URL", "")
if url.startswith("postgres://"):
    url = url.replace("postgres://", "postgresql://", 1)
if not url.startswith(("postgresql://", "postgresql+")):
    raise SystemExit("Expected configured PostgreSQL DATABASE_URL; no fallback.")
engine = create_engine(url, pool_pre_ping=True)
try:
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(text("""
                SELECT product_type, status, COUNT(*) AS total
                  FROM payment_intents
                 WHERE product_type IN ('pro','team','pro_monthly','team_monthly')
                 GROUP BY product_type, status ORDER BY product_type, status
            """)).mappings().all()
            result = conn.execute(text("""
                SELECT COUNT(*) AS paid_plan_intents,
                       COUNT(*) FILTER (WHERE s.provider_ref = p.id) AS matched_current_subscription,
                       COUNT(*) FILTER (WHERE s.provider_ref IS DISTINCT FROM p.id) AS requires_historical_review
                  FROM payment_intents p
                  LEFT JOIN dw_subscriptions s ON s.user_id = p.user_id
                 WHERE p.status = 'paid'
                   AND p.product_type IN ('pro','team','pro_monthly','team_monthly')
            """)).mappings().one()
            print(json.dumps({"plan_intents": [dict(row) for row in rows],
                              "history": dict(result)}, indent=2))
finally:
    engine.dispose()
