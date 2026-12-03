import hashlib
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = "/tmp/docwallet-expense-test.db"
try:
    Path(DB_PATH).unlink()
except FileNotFoundError:
    pass

os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ["UPLOAD_DIR"] = "/tmp/docwallet-expense-uploads"
os.environ["JWT_SECRET"] = "expense-ci-secret"
os.environ["DOCUMENT_INTELLIGENCE_ENABLED"] = "true"
os.environ["DOCUMENT_INTELLIGENCE_PROVIDER"] = "internal"
os.environ["GUPSHUP_WEBHOOK_TOKEN"] = "expense-ci-webhook"
os.environ["GUPSHUP_APP_NAME"] = "DocWallet"
os.environ["GUPSHUP_BUSINESS_DISPLAY_NUMBER"] = "+5511999991111"
os.environ.pop("GUPSHUP_API_KEY", None)

from app import app, db, Document  # noqa: E402

client = app.test_client()

email = "expense-ci@example.com"
password = "expense-ci-password"
response = client.post("/api/auth/register", json={
    "name": "Funcionário CI",
    "email": email,
    "password": password,
})
assert response.status_code in (200, 201), response.get_data(as_text=True)
token = response.get_json()["token"]
headers = {"Authorization": "Bearer " + token}

workspace_response = client.post(
    "/api/workspaces",
    headers=headers,
    json={"name": "Empresa Viagens CI"},
)
assert workspace_response.status_code == 201, workspace_response.get_data(as_text=True)
workspace = workspace_response.get_json()["workspace"]
workspace_id = workspace["id"]

link = client.post("/api/inbox/whatsapp/link-code", headers=headers).get_json()
assert link["success"] is True
phone = "5511987654001"
link_payload = {
    "app": "DocWallet",
    "timestamp": 1796160000000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "expense-link-1",
        "source": phone,
        "type": "text",
        "payload": {"text": "VINCULAR " + link["code"]},
        "sender": {"phone": phone, "name": "Funcionário CI"},
    },
}
linked = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=expense-ci-webhook",
    json=link_payload,
)
assert linked.status_code == 200

expense_command = {
    "app": "DocWallet",
    "timestamp": 1796160001000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "expense-command-1",
        "source": phone,
        "type": "text",
        "payload": {"text": "DESPESA"},
        "sender": {"phone": phone, "name": "Funcionário CI"},
    },
}
command_response = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=expense-ci-webhook",
    json=expense_command,
)
assert command_response.status_code == 200

with app.app_context():
    user_id = db.session.execute(
        db.text("SELECT id FROM users WHERE email = :email"),
        {"email": email},
    ).scalar_one()

    flow = db.session.execute(db.text("""
        SELECT state, workspace_id
          FROM dw_whatsapp_flows
         WHERE user_id = :u
         ORDER BY updated_at DESC
         LIMIT 1
    """), {"u": user_id}).mappings().first()
    assert flow is not None
    assert flow["state"] == "capture"
    assert flow["workspace_id"] == workspace_id

    uploads = Path(os.environ["UPLOAD_DIR"]) / user_id
    uploads.mkdir(parents=True, exist_ok=True)
    receipt_path = uploads / "uber-ci.txt"
    receipt_bytes = b"Comprovante de viagem"
    receipt_path.write_bytes(receipt_bytes)

    document = Document(
        id=str(uuid.uuid4()),
        user_id=user_id,
        name="comprovante-uber.txt",
        original_filename="comprovante-uber.txt",
        stored_filename="uber-ci.txt",
        file_path=str(receipt_path),
        file_type="text/plain",
        file_size=len(receipt_bytes),
        file_hash=hashlib.sha256(receipt_bytes).hexdigest(),
        doc_type="other",
        category="other",
    )
    db.session.add(document)
    db.session.commit()

    ingest = app.extensions.get("docwallet_expense_ingest")
    assert ingest is not None
    result = ingest(
        document,
        user_id,
        "+" + phone,
        caption="DESPESA | Uber 38,90 | viagem SP | motivo visita cliente",
        provider="gupshup",
        external_id="expense-media-1",
    )
    assert result["captured"] is True
    assert result["amountCents"] == 3890
    assert result["category"] == "transporte"
    expense_id = result["expenseId"]

    linked_doc = db.session.execute(db.text("""
        SELECT metadata_json, context_status
          FROM dw_workspace_documents
         WHERE workspace_id = :w AND document_id = :d
    """), {"w": workspace_id, "d": document.id}).mappings().first()
    assert linked_doc is not None
    assert linked_doc["context_status"] == "confirmed"
    assert "whatsapp_expense" in (linked_doc["metadata_json"] or "")

workspace_expenses = client.get(
    f"/api/workspaces/{workspace_id}/expenses",
    headers=headers,
)
assert workspace_expenses.status_code == 200, workspace_expenses.get_data(as_text=True)
payload = workspace_expenses.get_json()
assert payload["summary"]["count"] == 1
assert payload["summary"]["totalCents"] == 3890
assert payload["expenses"][0]["id"] == expense_id
assert payload["expenses"][0]["tripLabel"] == "SP"
assert payload["expenses"][0]["purpose"] == "visita cliente"

approved = client.patch(
    f"/api/workspaces/{workspace_id}/expenses/{expense_id}",
    headers=headers,
    json={"status": "approved"},
)
assert approved.status_code == 200, approved.get_data(as_text=True)
assert approved.get_json()["expense"]["status"] == "approved"

mine = client.get("/api/expenses/mine", headers=headers)
assert mine.status_code == 200
assert mine.get_json()["expenses"][0]["id"] == expense_id

# Period reports: scope, exact grouping, currencies and status separation.
member_email = "expense-member-report-ci@example.com"
member_reg = client.post("/api/auth/register", json={"name": "Membro Relatório CI", "email": member_email, "password": password})
assert member_reg.status_code in (200, 201)
member_headers = {"Authorization": "Bearer " + member_reg.get_json()["token"]}
outsider_reg = client.post("/api/auth/register", json={"name": "Externo Relatório CI", "email": "expense-outsider-report-ci@example.com", "password": password})
assert outsider_reg.status_code in (200, 201)
outsider_headers = {"Authorization": "Bearer " + outsider_reg.get_json()["token"]}

with app.app_context():
    member_id = db.session.execute(db.text("SELECT id FROM users WHERE email = :e"), {"e": member_email}).scalar_one()
    db.session.execute(db.text("INSERT INTO dw_workspace_members (workspace_id,user_id,role,status,created_at) VALUES (:w,:u,'member','active',CURRENT_TIMESTAMP)"), {"w": workspace_id, "u": member_id})
    db.session.execute(db.text("UPDATE dw_expense_submissions SET expense_date = '2026-11-15' WHERE id = :id"), {"id": expense_id})
    for currency, amount, status, trip in [("BRL", 1000, "submitted", "SP"), ("USD", 2500, "needs_review", "NY"), ("BRL", None, "needs_review", "SP"), ("BRL", 500, "rejected", "SP")]:
        doc = Document(user_id=member_id, name="Teste relatório", original_filename="test.txt", stored_filename=uuid.uuid4().hex + ".txt", file_path="/tmp/synthetic-report", file_type="text/plain", file_hash="a"*64, file_size=0)
        db.session.add(doc)
        db.session.flush()
        db.session.execute(db.text("""
            INSERT INTO dw_expense_submissions (id,workspace_id,user_id,document_id,source,status,expense_date,amount_cents,currency,trip_label,created_at,updated_at)
            VALUES (:id,:w,:u,:d,'synthetic_ci',:s,'2026-11-15',:a,:c,:t,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
        """), {"id": str(uuid.uuid4()), "w": workspace_id, "u": member_id, "d": doc.id, "s": status, "a": amount, "c": currency, "t": trip})
    db.session.commit()

report_path = f"/api/workspaces/{workspace_id}/expenses/report?start=2026-11-01&end=2026-11-30"
report = client.get(report_path + "&groupBy=trip", headers=headers)
assert report.status_code == 200, report.get_data(as_text=True)
report = report.get_json()
totals = {item["currency"]: item for item in report["totalsByCurrency"]}
assert totals["BRL"]["receiptCount"] == 4
assert totals["BRL"]["approvedCents"] == 3890
assert totals["BRL"]["pendingCents"] == 1000
assert totals["BRL"]["rejectedCents"] == 500
assert totals["BRL"]["missingAmountCount"] == 1
assert totals["USD"]["pendingCents"] == 2500
assert len(report["groups"]) == 2
member_report = client.get(report_path + "&groupBy=employee", headers=member_headers)
assert member_report.status_code == 200, member_report.get_data(as_text=True)
assert all(row["groupKey"] == member_id for row in member_report.get_json()["groups"])
assert all(row["approvedCents"] == 0 for row in member_report.get_json()["totalsByCurrency"])
assert client.get(report_path, headers=outsider_headers).status_code == 404
assert client.get(report_path).status_code == 401
assert client.get(report_path + "&groupBy=invalid", headers=headers).status_code == 400
assert client.get(f"/api/workspaces/{workspace_id}/expenses/report?start=2024-01-01&end=2026-11-30", headers=headers).status_code == 400

# Explicit privacy regression: once expense mode is closed, an ordinary personal
# upload must NOT be shared with the company automatically.
handler = app.extensions.get("docwallet_expense_handle_text")
assert handler is not None
with app.app_context():
    handled = handler(user_id, "+" + phone, "SAIR", provider="gupshup")
    assert handled is True

    private_path = Path(os.environ["UPLOAD_DIR"]) / user_id / "private-ci.txt"
    private_bytes = b"arquivo pessoal"
    private_path.write_bytes(private_bytes)
    private_doc = Document(
        id=str(uuid.uuid4()),
        user_id=user_id,
        name="pessoal.txt",
        original_filename="pessoal.txt",
        stored_filename="private-ci.txt",
        file_path=str(private_path),
        file_type="text/plain",
        file_size=len(private_bytes),
        file_hash=hashlib.sha256(private_bytes).hexdigest(),
        doc_type="other",
        category="other",
    )
    db.session.add(private_doc)
    db.session.commit()
    result = app.extensions["docwallet_expense_ingest"](
        private_doc,
        user_id,
        "+" + phone,
        caption="",
        provider="gupshup",
        external_id="private-media-1",
    )
    assert result is None
    shared = db.session.execute(db.text("""
        SELECT 1 FROM dw_workspace_documents
         WHERE workspace_id = :w AND document_id = :d
    """), {"w": workspace_id, "d": private_doc.id}).first()
    assert shared is None

# OCR-enabled images stay reviewable; ambiguous totals must not become expenses
# with invented values. Mock the subprocess output; the engine itself has a
# separate synthetic real-OCR test. No external document provider is involved.
from PIL import Image
from unittest.mock import patch
from types import SimpleNamespace

with app.app_context(), patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true"}), patch("dw_local_ocr.shutil.which", return_value="/usr/bin/tesseract"):
    assert handler(user_id, "+" + phone, "DESPESA", provider="gupshup") is True
    for idx, ocr_text, expected in [
        (1, "RECIBO TESTE\nSUBTOTAL R$ 20,00\nTOTAL A PAGAR R$ 19,90\nTROCO R$ 0,10", 1990),
        (2, "RECIBO TESTE\nTOTAL R$ 10,00\nTOTAL GERAL R$ 12,00", None),
    ]:
        path = Path(os.environ["UPLOAD_DIR"]) / user_id / f"receipt-ocr-{idx}.png"
        Image.new("RGB", (400, 160), "white").save(path)
        data = path.read_bytes()
        image_doc = Document(user_id=user_id, name=f"recibo-ocr-{idx}.png",
            original_filename=path.name, stored_filename=path.name, file_path=str(path),
            file_type="image/png", file_size=len(data), file_hash=hashlib.sha256(data).hexdigest(),
            doc_type="other", category="other")
        db.session.add(image_doc)
        db.session.commit()
        with patch("dw_local_ocr.subprocess.run", return_value=SimpleNamespace(stdout=ocr_text.encode("utf-8"))):
            analysis = app.extensions["docwallet_analyze_document"](image_doc, user_id)
        assert analysis.status == "needs_review"
        result = app.extensions["docwallet_expense_ingest"](image_doc, user_id, "+" + phone, provider="gupshup", external_id=f"ocr-ci-{idx}")
        assert result["captured"] is True
        assert result["status"] == "needs_review"
        assert result["amountCents"] == expected, result
    assert handler(user_id, "+" + phone, "SAIR", provider="gupshup") is True

routes = {rule.rule for rule in app.url_map.iter_rules()}
for route in {
    "/api/expenses/mine",
    "/api/workspaces/<workspace_id>/expenses",
    "/api/workspaces/<workspace_id>/expenses/<expense_id>",
}:
    assert route in routes, f"missing route: {route}"

with app.app_context():
    tables = {
        row[0]
        for row in db.session.execute(
            db.text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }

for table in {"dw_whatsapp_flows", "dw_expense_submissions"}:
    assert table in tables, f"missing table: {table}"

# Exact-file duplicates are scoped to the authorized workspace and are advisory.
duplicate_member_email = "expense-duplicate-member-ci@example.com"
reg = client.post("/api/auth/register", json={"name": "Membro duplicidade CI", "email": duplicate_member_email, "password": password})
assert reg.status_code in (200, 201)
duplicate_member_headers = {"Authorization": "Bearer " + reg.get_json()["token"]}
reg_out = client.post("/api/auth/register", json={"name": "Externo duplicidade CI", "email": "expense-duplicate-outsider-ci@example.com", "password": password})
assert reg_out.status_code in (200, 201)
duplicate_out_headers = {"Authorization": "Bearer " + reg_out.get_json()["token"]}
other_workspace = client.post("/api/workspaces", headers=duplicate_out_headers, json={"name": "Outra empresa CI"})
assert other_workspace.status_code == 201
other_workspace_id = other_workspace.get_json()["workspace"]["id"]
same_hash = hashlib.sha256(b"synthetic-duplicate-test-receipt").hexdigest()
with app.app_context():
    dup_member_id = db.session.execute(db.text("SELECT id FROM users WHERE email = :e"), {"e": duplicate_member_email}).scalar_one()
    dup_out_id = db.session.execute(db.text("SELECT id FROM users WHERE email = :e"), {"e": "expense-duplicate-outsider-ci@example.com"}).scalar_one()
    db.session.execute(db.text("INSERT INTO dw_workspace_members (workspace_id,user_id,role,status,created_at) VALUES (:w,:u,'member','active',CURRENT_TIMESTAMP)"), {"w": workspace_id, "u": dup_member_id})
    duplicate_ids = []
    for owner, workspace, name, capture in [
        (user_id, workspace_id, "Duplicado A", True),
        (dup_member_id, workspace_id, "Duplicado B", True),
        (dup_out_id, other_workspace_id, "Outra empresa confidencial", True),
        (user_id, workspace_id, "Inbox pessoal confidencial", False),
    ]:
        doc = Document(user_id=owner, name=name, original_filename="dup.txt", stored_filename=uuid.uuid4().hex + ".txt",
            file_path="/tmp/synthetic-duplicate-only", file_type="text/plain", file_hash=same_hash, file_size=0)
        db.session.add(doc)
        db.session.flush()
        if capture:
            receipt_id = str(uuid.uuid4())
            db.session.execute(db.text("""
                INSERT INTO dw_expense_submissions (id,workspace_id,user_id,document_id,source,status,amount_cents,currency,created_at,updated_at)
                VALUES (:id,:w,:u,:d,'synthetic_ci','submitted',1000,'BRL',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """), {"id": receipt_id, "w": workspace, "u": owner, "d": doc.id})
            if workspace == workspace_id:
                duplicate_ids.append(receipt_id)
    db.session.commit()

duplicate_path = f"/api/workspaces/{workspace_id}/expenses/duplicates"
dup_response = client.get(duplicate_path, headers=headers)
assert dup_response.status_code == 200, dup_response.get_data(as_text=True)
dup_payload = dup_response.get_json()
assert dup_payload["reviewRequired"] is True
matched = next(g for g in dup_payload["groups"] if {r["expenseId"] for r in g["receipts"]} == set(duplicate_ids))
assert matched["matchCount"] == 2
assert all(r["status"] == "submitted" for r in matched["receipts"])
assert same_hash not in dup_response.get_data(as_text=True)
assert "confidencial" not in dup_response.get_data(as_text=True)
assert client.get(duplicate_path, headers=duplicate_member_headers).status_code == 403
assert client.get(duplicate_path, headers=duplicate_out_headers).status_code == 404
assert client.get(duplicate_path).status_code == 401
assert not client.get(f"/api/workspaces/{other_workspace_id}/expenses/duplicates", headers=duplicate_out_headers).get_json()["groups"]

# Advisory policies do not set default limits or change existing approval status.
policy_path = f"/api/workspaces/{workspace_id}/expenses/policies"
compliance_path = f"/api/workspaces/{workspace_id}/expenses/compliance"
limit_path = policy_path + "/transporte/BRL"
assert client.get(policy_path, headers=headers).get_json()["limits"] == []
assert client.get(compliance_path, headers=headers).get_json()["findings"] == []
assert client.get(policy_path).status_code == 401
assert client.get(policy_path, headers=duplicate_out_headers).status_code == 404
assert client.get(compliance_path, headers=duplicate_member_headers).status_code == 403
assert client.put(limit_path, headers=duplicate_member_headers, json={"maxReceiptCents": 1}).status_code == 403
for invalid in (True, -1, 0, 1.5, "200", 1000000001):
    assert client.put(limit_path, headers=headers, json={"maxReceiptCents": invalid}).status_code == 400
assert client.put(policy_path + "/invalid/BRL", headers=headers, json={"maxReceiptCents": 1}).status_code == 400
assert client.put(limit_path, headers=headers, json={"maxReceiptCents": 3000}).status_code == 200
assert client.get(policy_path, headers=headers).get_json()["limits"][0]["maxReceiptCents"] == 3000

# Create independent fixtures for a missing amount and a different currency.
with app.app_context():
    policy_ids = {}
    for key, ws, owner, currency, amount in [
        ("missing", workspace_id, user_id, "BRL", None),
        ("usd", workspace_id, user_id, "USD", 5000),
        ("external", other_workspace_id, dup_out_id, "BRL", 5000),
        ("equal", workspace_id, user_id, "BRL", 3000),
    ]:
        doc = Document(user_id=owner, name="Policy " + key, original_filename="policy.txt",
            stored_filename=uuid.uuid4().hex + ".txt", file_path="/tmp/synthetic-policy",
            file_type="text/plain", file_hash=hashlib.sha256(key.encode()).hexdigest(), file_size=0)
        db.session.add(doc)
        db.session.flush()
        policy_ids[key] = str(uuid.uuid4())
        db.session.execute(db.text("""
            INSERT INTO dw_expense_submissions
                (id,workspace_id,user_id,document_id,source,status,amount_cents,currency,category,created_at,updated_at)
            VALUES (:id,:w,:u,:d,'synthetic_ci','submitted',:a,:c,'transporte',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
        """), {"id": policy_ids[key], "w": ws, "u": owner, "d": doc.id, "a": amount, "c": currency})
    db.session.commit()

response = client.get(compliance_path, headers=headers)
assert response.status_code == 200, response.get_data(as_text=True)
findings = {r["expenseId"]: r for r in response.get_json()["findings"]}
assert findings[expense_id]["reason"] == "over_limit"
assert findings[expense_id]["status"] == "approved"
assert findings[policy_ids["missing"]]["reason"] == "missing_amount"
assert findings[policy_ids["missing"]]["amountCents"] is None
assert not any(policy_ids[k] in findings for k in ("usd", "external", "equal"))
assert client.get(f"/api/workspaces/{other_workspace_id}/expenses/policies", headers=duplicate_out_headers).get_json()["limits"] == []
with app.app_context():
    db.session.execute(db.text("UPDATE dw_workspace_members SET role='manager' WHERE workspace_id=:w AND user_id=:u"),
        {"w": workspace_id, "u": dup_member_id})
    db.session.commit()
assert client.get(compliance_path, headers=duplicate_member_headers).status_code == 200
assert client.put(limit_path, headers=duplicate_member_headers, json={"maxReceiptCents": 1}).status_code == 403
assert client.put(limit_path, headers=headers, json={"maxReceiptCents": 6000}).status_code == 200
assert expense_id not in {r["expenseId"] for r in client.get(compliance_path, headers=headers).get_json()["findings"]}
assert client.put(limit_path, headers=headers, json={"maxReceiptCents": None}).status_code == 200
assert client.get(compliance_path, headers=headers).get_json()["findings"] == []

# Trip budgets are independently scoped to the exact trip, currency and period.
budget_path = f"/api/workspaces/{workspace_id}/expenses/trip-budgets"
budget_data = {"tripLabel": "Viagem orçamento CI", "currency": "BRL",
               "start": "2026-11-01", "end": "2026-11-30", "budgetCents": 5000}
assert client.get(budget_path, headers=headers).get_json()["budgets"] == []
assert client.get(budget_path).status_code == 401
assert client.get(budget_path, headers=duplicate_out_headers).status_code == 404
assert client.put(budget_path, headers=duplicate_member_headers, json=budget_data).status_code == 403
for invalid in ({"start": "2026-11-31"}, {"end": "2027-12-01"}, {"budgetCents": True},
                {"budgetCents": 0}, {"tripLabel": " "}, {"currency": "BR"}):
    assert client.put(budget_path, headers=headers, json={**budget_data, **invalid}).status_code == 400
assert client.put(budget_path, headers=headers, json=budget_data).status_code == 200
empty = client.get(budget_path, headers=headers).get_json()["budgets"][0]
assert empty["receiptCount"] == 0 and empty["remainingKnownCents"] == 5000
with app.app_context():
    for idx, (ws, owner, trip, currency, date, status, amount) in enumerate([
        (workspace_id, user_id, budget_data["tripLabel"], "BRL", "2026-11-15", "approved", 3000),
        (workspace_id, dup_member_id, budget_data["tripLabel"], "BRL", "2026-11-16", "submitted", 2500),
        (workspace_id, user_id, budget_data["tripLabel"], "BRL", "2026-11-17", "needs_review", None),
        (workspace_id, user_id, budget_data["tripLabel"], "BRL", "2026-11-18", "rejected", 9000),
        (workspace_id, user_id, budget_data["tripLabel"], "USD", "2026-11-15", "approved", 9000),
        (workspace_id, user_id, budget_data["tripLabel"], "BRL", "2026-12-01", "approved", 9000),
        (workspace_id, user_id, "Outra viagem", "BRL", "2026-11-15", "approved", 9000),
        (other_workspace_id, dup_out_id, budget_data["tripLabel"], "BRL", "2026-11-15", "approved", 9000),
    ]):
        doc = Document(user_id=owner, name="Budget fixture", original_filename="budget.txt",
            stored_filename=uuid.uuid4().hex + ".txt", file_path="/tmp/synthetic-budget",
            file_type="text/plain", file_hash=hashlib.sha256(("budget-" + str(idx)).encode()).hexdigest(), file_size=0)
        db.session.add(doc)
        db.session.flush()
        db.session.execute(db.text("""
            INSERT INTO dw_expense_submissions
            (id,workspace_id,user_id,document_id,source,status,expense_date,amount_cents,currency,trip_label,created_at,updated_at)
            VALUES (:id,:w,:u,:d,'synthetic_ci',:status,:date,:amount,:currency,:trip,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
        """), {"id": str(uuid.uuid4()), "w": ws, "u": owner, "d": doc.id, "status": status,
               "date": date, "amount": amount, "currency": currency, "trip": trip})
    db.session.commit()
report = client.get(budget_path, headers=duplicate_member_headers)
assert report.status_code == 200, report.get_data(as_text=True)
item = report.get_json()["budgets"][0]
assert item["receiptCount"] == 4
assert item["start"] == budget_data["start"] and item["end"] == budget_data["end"]
assert item["approvedCents"] == 3000 and item["pendingCents"] == 2500
assert item["rejectedCents"] == 9000 and item["committedCents"] == 5500
assert item["remainingKnownCents"] == -500 and item["overBudget"] is True
assert item["missingAmountCount"] == 1 and item["incomplete"] is True
assert client.get(f"/api/workspaces/{other_workspace_id}/expenses/trip-budgets", headers=duplicate_out_headers).get_json()["budgets"] == []
assert client.put(budget_path, headers=headers, json={**budget_data, "budgetCents": 6000}).status_code == 200
updated = client.get(budget_path, headers=headers).get_json()["budgets"][0]
assert updated["remainingKnownCents"] == 500 and updated["overBudget"] is False and updated["incomplete"] is True
assert client.put(budget_path, headers=headers, json={**budget_data, "budgetCents": None}).status_code == 200
assert client.get(budget_path, headers=headers).get_json()["budgets"] == []

print("DocWallet WhatsApp expense receipts smoke: OK")
