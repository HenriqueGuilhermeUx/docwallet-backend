import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/docwallet-workspace-test.db")
os.environ.setdefault("UPLOAD_DIR", "/tmp/docwallet-workspace-uploads")
os.environ.setdefault("JWT_SECRET", "workspace-ci-secret")

from app import app, db  # noqa: E402


required_routes = {
    "/api/workspaces",
    "/api/workspaces/<workspace_id>/members",
    "/api/workspaces/<workspace_id>/projects",
    "/api/workspaces/<workspace_id>/documents",
    "/api/workspaces/<workspace_id>/documents/<document_id>",
    "/api/workspaces/<workspace_id>/documents/<document_id>/context",
    "/api/workspaces/<workspace_id>/documents/<document_id>/suggest-context",
    "/api/workspaces/<workspace_id>/documents/<document_id>/download",
    "/api/workspaces/<workspace_id>/documents/<document_id>/download-link",
    "/api/workspaces/<workspace_id>/dashboard",
}

rules = {rule.rule for rule in app.url_map.iter_rules()}
missing = sorted(required_routes - rules)
assert not missing, f"missing workspace routes: {missing}"

with app.app_context():
    table_names = {
        row[0]
        for row in db.session.execute(
            db.text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }

for table in {
    "dw_workspaces",
    "dw_workspace_members",
    "dw_projects",
    "dw_workspace_documents",
}:
    assert table in table_names, f"missing workspace table: {table}"

print("DocWallet workspace smoke: OK")
