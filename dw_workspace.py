def install_workspace(app, db, Document, require_auth, fail, audit, resolve_download_user=None):
    """Additive company workspace layer.

    Existing personal documents keep their original ownership and routes.
    A document only becomes visible to a company workspace after an explicit link
    created by a workspace member.
    """
    import datetime as dt
    import json
    import uuid
    from pathlib import Path

    from flask import jsonify, request, send_file
    from sqlalchemy import text

    from dw_filesafety import make_download_token, safe_mimetype

    def now():
        return dt.datetime.utcnow()

    def row_dict(row):
        return dict(row) if row else None

    def clean(value, limit=255):
        return str(value or '').strip()[:limit]

    def role_for(workspace_id, user_id):
        row = db.session.execute(text("""
            SELECT role, status
              FROM dw_workspace_members
             WHERE workspace_id = :w
               AND user_id = :u
             LIMIT 1
        """), {'w': workspace_id, 'u': user_id}).mappings().first()
        if not row or row['status'] != 'active':
            return None
        return row['role']

    def require_member(workspace_id):
        role = role_for(workspace_id, request.user.id)
        if not role:
            return None, fail('Workspace não encontrado ou sem acesso.', 404)
        return role, None

    def require_admin(workspace_id):
        role, error = require_member(workspace_id)
        if error:
            return None, error
        if role not in {'owner', 'admin'}:
            return None, fail('Apenas administradores podem alterar a equipe.', 403)
        return role, None

    def workspace_payload(row):
        return {
            'id': row['id'],
            'name': row['name'],
            'ownerUserId': row['owner_user_id'],
            'role': row.get('role'),
            'createdAt': row['created_at'].isoformat() + 'Z' if row.get('created_at') else None,
        }

    with app.app_context():
        ddl = [
            """
            CREATE TABLE IF NOT EXISTS dw_workspaces (
                id VARCHAR(36) PRIMARY KEY,
                name VARCHAR(180) NOT NULL,
                owner_user_id VARCHAR(36) NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dw_workspace_members (
                workspace_id VARCHAR(36) NOT NULL,
                user_id VARCHAR(36) NOT NULL,
                role VARCHAR(40) NOT NULL DEFAULT 'member',
                status VARCHAR(40) NOT NULL DEFAULT 'active',
                created_at TIMESTAMP NOT NULL,
                PRIMARY KEY (workspace_id, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dw_projects (
                id VARCHAR(36) PRIMARY KEY,
                workspace_id VARCHAR(36) NOT NULL,
                name VARCHAR(180) NOT NULL,
                code VARCHAR(80),
                status VARCHAR(40) NOT NULL DEFAULT 'active',
                created_at TIMESTAMP NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dw_workspace_documents (
                workspace_id VARCHAR(36) NOT NULL,
                document_id VARCHAR(36) NOT NULL,
                uploader_user_id VARCHAR(36) NOT NULL,
                person_name VARCHAR(255),
                person_ref VARCHAR(160),
                client_name VARCHAR(255),
                project_id VARCHAR(36),
                mission_label VARCHAR(255),
                context_confidence VARCHAR(32),
                context_status VARCHAR(40) NOT NULL DEFAULT 'needs_review',
                metadata_json TEXT,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (workspace_id, document_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_dw_members_user ON dw_workspace_members(user_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_dw_projects_workspace ON dw_projects(workspace_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_dw_workspace_docs_workspace ON dw_workspace_documents(workspace_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dw_workspace_docs_project ON dw_workspace_documents(workspace_id, project_id)",
            "CREATE INDEX IF NOT EXISTS idx_dw_workspace_docs_uploader ON dw_workspace_documents(workspace_id, uploader_user_id)",
        ]
        for statement in ddl:
            db.session.execute(text(statement))
        db.session.commit()

    @app.get('/api/workspaces')
    @require_auth
    def list_workspaces():
        rows = db.session.execute(text("""
            SELECT w.id, w.name, w.owner_user_id, w.created_at, m.role
              FROM dw_workspaces w
              JOIN dw_workspace_members m ON m.workspace_id = w.id
             WHERE m.user_id = :u
               AND m.status = 'active'
             ORDER BY w.created_at DESC
        """), {'u': request.user.id}).mappings().all()
        return jsonify({'success': True, 'workspaces': [workspace_payload(r) for r in rows]})

    @app.post('/api/workspaces')
    @require_auth
    def create_workspace():
        body = request.get_json(silent=True) or {}
        name = clean(body.get('name'), 180)
        if not name:
            return fail('Informe o nome da empresa ou equipe.', 400)
        import dw_plans
        dw_plans.require_feature(request.user.id, 'workspace')

        workspace_id = str(uuid.uuid4())
        created_at = now()
        db.session.execute(text("""
            INSERT INTO dw_workspaces (id, name, owner_user_id, created_at)
            VALUES (:id, :name, :owner, :created)
        """), {'id': workspace_id, 'name': name, 'owner': request.user.id, 'created': created_at})
        db.session.execute(text("""
            INSERT INTO dw_workspace_members (workspace_id, user_id, role, status, created_at)
            VALUES (:w, :u, 'owner', 'active', :created)
        """), {'w': workspace_id, 'u': request.user.id, 'created': created_at})
        db.session.commit()
        audit('workspace.create', request.user.id, 'workspace', workspace_id, {'name': name})
        return jsonify({
            'success': True,
            'workspace': {
                'id': workspace_id,
                'name': name,
                'ownerUserId': request.user.id,
                'role': 'owner',
                'createdAt': created_at.isoformat() + 'Z',
            },
        }), 201

    @app.get('/api/workspaces/<workspace_id>/members')
    @require_auth
    def list_workspace_members(workspace_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        rows = db.session.execute(text("""
            SELECT m.user_id, m.role, m.status, m.created_at, u.name, u.email
              FROM dw_workspace_members m
              JOIN users u ON u.id = m.user_id
             WHERE m.workspace_id = :w
             ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 WHEN 'manager' THEN 2 ELSE 3 END,
                      u.name
        """), {'w': workspace_id}).mappings().all()
        return jsonify({
            'success': True,
            'members': [{
                'userId': r['user_id'],
                'name': r['name'],
                'email': r['email'],
                'role': r['role'],
                'status': r['status'],
                'createdAt': r['created_at'].isoformat() + 'Z' if r['created_at'] else None,
            } for r in rows],
        })

    @app.post('/api/workspaces/<workspace_id>/members')
    @require_auth
    def add_workspace_member(workspace_id):
        _, error = require_admin(workspace_id)
        if error:
            return error
        body = request.get_json(silent=True) or {}
        email = clean(body.get('email'), 255).lower()
        role = clean(body.get('role') or 'member', 40).lower()
        if role not in {'admin', 'manager', 'member'}:
            return fail('Perfil inválido.', 400)
        if not email:
            return fail('Informe o e-mail do usuário.', 400)

        user = db.session.execute(text("""
            SELECT id, name, email FROM users WHERE LOWER(email) = :email LIMIT 1
        """), {'email': email}).mappings().first()
        if not user:
            return fail('Esse usuário ainda precisa criar uma conta no DocWallet.', 404)

        import dw_plans
        owner = db.session.execute(text('SELECT owner_user_id FROM dw_workspaces WHERE id = :w'), {'w': workspace_id}).first()
        if owner:
            dw_plans.check_seat(owner[0], user['id'])

        existing = db.session.execute(text("""
            SELECT role FROM dw_workspace_members WHERE workspace_id = :w AND user_id = :u
        """), {'w': workspace_id, 'u': user['id']}).mappings().first()
        if existing:
            db.session.execute(text("""
                UPDATE dw_workspace_members
                   SET role = :role, status = 'active'
                 WHERE workspace_id = :w AND user_id = :u
            """), {'role': role, 'w': workspace_id, 'u': user['id']})
        else:
            db.session.execute(text("""
                INSERT INTO dw_workspace_members (workspace_id, user_id, role, status, created_at)
                VALUES (:w, :u, :role, 'active', :created)
            """), {'w': workspace_id, 'u': user['id'], 'role': role, 'created': now()})
        db.session.commit()
        audit('workspace.member.upsert', request.user.id, 'workspace', workspace_id, {'member_user_id': user['id'], 'role': role})
        return jsonify({'success': True, 'member': {'userId': user['id'], 'name': user['name'], 'email': user['email'], 'role': role}})

    @app.get('/api/workspaces/<workspace_id>/projects')
    @require_auth
    def list_projects(workspace_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        rows = db.session.execute(text("""
            SELECT id, name, code, status, created_at
              FROM dw_projects
             WHERE workspace_id = :w
             ORDER BY status, name
        """), {'w': workspace_id}).mappings().all()
        return jsonify({'success': True, 'projects': [{
            'id': r['id'],
            'name': r['name'],
            'code': r['code'],
            'status': r['status'],
            'createdAt': r['created_at'].isoformat() + 'Z' if r['created_at'] else None,
        } for r in rows]})

    @app.post('/api/workspaces/<workspace_id>/projects')
    @require_auth
    def create_project(workspace_id):
        role, error = require_member(workspace_id)
        if error:
            return error
        if role not in {'owner', 'admin', 'manager'}:
            return fail('Seu perfil não pode criar projetos.', 403)
        body = request.get_json(silent=True) or {}
        name = clean(body.get('name'), 180)
        code = clean(body.get('code'), 80) or None
        if not name:
            return fail('Informe o nome do projeto, missão ou atendimento.', 400)
        project_id = str(uuid.uuid4())
        created_at = now()
        db.session.execute(text("""
            INSERT INTO dw_projects (id, workspace_id, name, code, status, created_at)
            VALUES (:id, :w, :name, :code, 'active', :created)
        """), {'id': project_id, 'w': workspace_id, 'name': name, 'code': code, 'created': created_at})
        db.session.commit()
        audit('workspace.project.create', request.user.id, 'project', project_id, {'workspace_id': workspace_id, 'name': name})
        return jsonify({'success': True, 'project': {'id': project_id, 'name': name, 'code': code, 'status': 'active'}}), 201

    @app.post('/api/workspaces/<workspace_id>/documents/<document_id>')
    @require_auth
    def link_workspace_document(workspace_id, document_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        document = Document.query.filter_by(id=document_id, user_id=request.user.id).first()
        if not document:
            return fail('Você só pode enviar para a equipe um documento da sua própria conta.', 404)

        body = request.get_json(silent=True) or {}
        project_id = clean(body.get('projectId'), 36) or None
        if project_id:
            project = db.session.execute(text("""
                SELECT id FROM dw_projects WHERE id = :p AND workspace_id = :w LIMIT 1
            """), {'p': project_id, 'w': workspace_id}).first()
            if not project:
                return fail('Projeto não pertence a este workspace.', 400)

        existing = db.session.execute(text("""
            SELECT document_id FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d
        """), {'w': workspace_id, 'd': document_id}).first()

        payload = {
            'person_name': clean(body.get('personName')) or None,
            'person_ref': clean(body.get('personRef'), 160) or None,
            'client_name': clean(body.get('clientName')) or None,
            'project_id': project_id,
            'mission_label': clean(body.get('missionLabel')) or None,
            'confidence': clean(body.get('contextConfidence'), 32) or None,
            'status': clean(body.get('contextStatus') or 'needs_review', 40),
            'metadata': json.dumps(body.get('metadata') or {}, ensure_ascii=False),
        }
        if existing:
            db.session.execute(text("""
                UPDATE dw_workspace_documents
                   SET person_name = :person_name,
                       person_ref = :person_ref,
                       client_name = :client_name,
                       project_id = :project_id,
                       mission_label = :mission_label,
                       context_confidence = :confidence,
                       context_status = :status,
                       metadata_json = :metadata,
                       updated_at = :updated
                 WHERE workspace_id = :w AND document_id = :d
            """), {**payload, 'updated': now(), 'w': workspace_id, 'd': document_id})
        else:
            created = now()
            db.session.execute(text("""
                INSERT INTO dw_workspace_documents (
                    workspace_id, document_id, uploader_user_id, person_name, person_ref,
                    client_name, project_id, mission_label, context_confidence,
                    context_status, metadata_json, created_at, updated_at
                ) VALUES (
                    :w, :d, :u, :person_name, :person_ref, :client_name, :project_id,
                    :mission_label, :confidence, :status, :metadata, :created, :updated
                )
            """), {**payload, 'w': workspace_id, 'd': document_id, 'u': request.user.id, 'created': created, 'updated': created})
        db.session.commit()
        audit('workspace.document.link', request.user.id, 'document', document_id, {'workspace_id': workspace_id, 'project_id': project_id})
        return jsonify({'success': True, 'documentId': document_id, 'workspaceId': workspace_id})

    @app.patch('/api/workspaces/<workspace_id>/documents/<document_id>/context')
    @require_auth
    def update_workspace_document_context(workspace_id, document_id):
        role, error = require_member(workspace_id)
        if error:
            return error
        row = db.session.execute(text("""
            SELECT uploader_user_id FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d LIMIT 1
        """), {'w': workspace_id, 'd': document_id}).mappings().first()
        if not row:
            return fail('Documento não encontrado neste workspace.', 404)
        if row['uploader_user_id'] != request.user.id and role not in {'owner', 'admin', 'manager'}:
            return fail('Seu perfil não pode alterar o contexto deste documento.', 403)

        body = request.get_json(silent=True) or {}
        project_id = clean(body.get('projectId'), 36) or None
        if project_id:
            project = db.session.execute(text("""
                SELECT id FROM dw_projects WHERE id = :p AND workspace_id = :w LIMIT 1
            """), {'p': project_id, 'w': workspace_id}).first()
            if not project:
                return fail('Projeto não pertence a este workspace.', 400)

        db.session.execute(text("""
            UPDATE dw_workspace_documents
               SET person_name = :person_name,
                   person_ref = :person_ref,
                   client_name = :client_name,
                   project_id = :project_id,
                   mission_label = :mission_label,
                   context_confidence = :confidence,
                   context_status = 'confirmed',
                   updated_at = :updated
             WHERE workspace_id = :w AND document_id = :d
        """), {
            'person_name': clean(body.get('personName')) or None,
            'person_ref': clean(body.get('personRef'), 160) or None,
            'client_name': clean(body.get('clientName')) or None,
            'project_id': project_id,
            'mission_label': clean(body.get('missionLabel')) or None,
            'confidence': clean(body.get('contextConfidence') or '1.0', 32),
            'updated': now(),
            'w': workspace_id,
            'd': document_id,
        })
        db.session.commit()
        audit('workspace.document.context.confirm', request.user.id, 'document', document_id, {'workspace_id': workspace_id, 'project_id': project_id})
        return jsonify({'success': True})

    @app.get('/api/workspaces/<workspace_id>/documents/<document_id>/suggest-context')
    @require_auth
    def suggest_workspace_document_context(workspace_id, document_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        linked = db.session.execute(text("""
            SELECT document_id FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d LIMIT 1
        """), {'w': workspace_id, 'd': document_id}).first()
        if not linked:
            return fail('Documento não encontrado neste workspace.', 404)

        document = db.session.execute(text("""
            SELECT name FROM documents WHERE id = :d LIMIT 1
        """), {'d': document_id}).mappings().first()
        party = None
        intel = None
        try:
            party = db.session.execute(text("""
                SELECT name, identifier, confidence
                  FROM document_party
                 WHERE document_id = :d
                 ORDER BY confidence DESC, created_at ASC
                 LIMIT 1
            """), {'d': document_id}).mappings().first()
            intel = db.session.execute(text("""
                SELECT title, summary, confidence
                  FROM document_intelligence
                 WHERE document_id = :d AND is_current = TRUE
                 ORDER BY updated_at DESC
                 LIMIT 1
            """), {'d': document_id}).mappings().first()
        except Exception:
            db.session.rollback()

        haystack = ' '.join([
            clean(document['name'] if document else '', 500),
            clean(intel['title'] if intel else '', 500),
            clean(intel['summary'] if intel else '', 2000),
        ]).lower()

        projects = db.session.execute(text("""
            SELECT id, name, code FROM dw_projects
             WHERE workspace_id = :w AND status = 'active'
             ORDER BY name
        """), {'w': workspace_id}).mappings().all()
        project_match = None
        for project in projects:
            candidates = [project['name'], project['code']]
            if any(value and str(value).lower() in haystack for value in candidates):
                project_match = project
                break

        confidence = 0.0
        if party and party['confidence'] is not None:
            confidence = max(confidence, float(party['confidence']))
        if project_match:
            confidence = max(confidence, 0.85)
        if intel and intel['confidence'] is not None:
            confidence = max(confidence, min(float(intel['confidence']), 0.95))

        return jsonify({
            'success': True,
            'suggestion': {
                'personName': party['name'] if party else None,
                'personRef': party['identifier'] if party else None,
                'projectId': project_match['id'] if project_match else None,
                'projectName': project_match['name'] if project_match else None,
                'missionLabel': None,
                'confidence': round(confidence, 3),
                'requiresConfirmation': confidence < 0.9 or not party or not project_match,
            },
        })

    @app.get('/api/workspaces/<workspace_id>/documents')
    @require_auth
    def list_workspace_documents(workspace_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        rows = db.session.execute(text("""
            SELECT d.id, d.name, d.doc_type, d.category, d.file_type, d.file_size,
                   d.file_hash, d.created_at, wd.person_name, wd.person_ref,
                   wd.client_name, wd.project_id, wd.mission_label,
                   wd.context_confidence, wd.context_status, wd.uploader_user_id,
                   u.name AS uploader_name, u.email AS uploader_email,
                   p.name AS project_name, p.code AS project_code
              FROM dw_workspace_documents wd
              JOIN documents d ON d.id = wd.document_id
              JOIN users u ON u.id = wd.uploader_user_id
              LEFT JOIN dw_projects p ON p.id = wd.project_id
             WHERE wd.workspace_id = :w
             ORDER BY wd.created_at DESC
             LIMIT 500
        """), {'w': workspace_id}).mappings().all()

        output = []
        for r in rows:
            summary = None
            document_type = None
            try:
                intel = db.session.execute(text("""
                    SELECT summary, document_type
                      FROM document_intelligence
                     WHERE document_id = :d AND is_current = TRUE
                     ORDER BY updated_at DESC
                     LIMIT 1
                """), {'d': r['id']}).mappings().first()
                if intel:
                    summary = intel['summary']
                    document_type = intel['document_type']
            except Exception:
                db.session.rollback()
            output.append({
                'id': r['id'],
                'name': r['name'],
                'type': r['doc_type'],
                'intelligenceType': document_type,
                'category': r['category'],
                'fileType': r['file_type'],
                'fileSize': r['file_size'],
                'fileHash': r['file_hash'],
                'createdAt': r['created_at'].isoformat() + 'Z' if r['created_at'] else None,
                'summary': summary,
                'personName': r['person_name'],
                'personRef': r['person_ref'],
                'clientName': r['client_name'],
                'missionLabel': r['mission_label'],
                'contextConfidence': r['context_confidence'],
                'contextStatus': r['context_status'],
                'uploader': {
                    'userId': r['uploader_user_id'],
                    'name': r['uploader_name'],
                    'email': r['uploader_email'],
                },
                'project': ({
                    'id': r['project_id'],
                    'name': r['project_name'],
                    'code': r['project_code'],
                } if r['project_id'] else None),
                'downloadUrl': f"/api/workspaces/{workspace_id}/documents/{r['id']}/download",
                # Vale só para este arquivo, para este membro, e expira.
                'fileUrl': f"/api/workspaces/{workspace_id}/documents/{r['id']}/download?dt="
                + make_download_token(request.user.id, f"ws:{workspace_id}:doc:{r['id']}"),
            })
        return jsonify({'success': True, 'documents': output})

    def _download_workspace_document(workspace_id, document_id):
        _, error = require_member(workspace_id)
        if error:
            return error
        row = db.session.execute(text("""
            SELECT d.file_path, d.original_filename, d.file_type
              FROM dw_workspace_documents wd
              JOIN documents d ON d.id = wd.document_id
             WHERE wd.workspace_id = :w AND wd.document_id = :d
             LIMIT 1
        """), {'w': workspace_id, 'd': document_id}).mappings().first()
        if not row:
            return fail('Documento não encontrado neste workspace.', 404)
        path = Path(row['file_path'])
        if not path.exists():
            return fail('Arquivo não encontrado no storage.', 404)
        return send_file(path, as_attachment=True, download_name=row['original_filename'], mimetype=safe_mimetype(path.name))

    @app.post('/api/workspaces/<workspace_id>/documents/<document_id>/download-link')
    @require_auth
    def workspace_document_download_link(workspace_id, document_id):
        """Link temporário (só este arquivo) para abrir sem pôr a sessão na URL."""
        _, error = require_member(workspace_id)
        if error:
            return error
        row = db.session.execute(text("""
            SELECT 1 FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d
             LIMIT 1
        """), {'w': workspace_id, 'd': document_id}).first()
        if not row:
            return fail('Documento não encontrado neste workspace.', 404)
        token = make_download_token(request.user.id, f"ws:{workspace_id}:doc:{document_id}")
        return jsonify({'success': True, 'url': f"/api/workspaces/{workspace_id}/documents/{document_id}/download?dt={token}"})

    if resolve_download_user is None:
        @app.get('/api/workspaces/<workspace_id>/documents/<document_id>/download')
        @require_auth
        def download_workspace_document(workspace_id, document_id):
            return _download_workspace_document(workspace_id, document_id)
    else:
        @app.get('/api/workspaces/<workspace_id>/documents/<document_id>/download')
        def download_workspace_document(workspace_id, document_id):
            user = resolve_download_user(f"ws:{workspace_id}:doc:{document_id}")
            if not user:
                return fail('Token inválido ou ausente.', 401)
            request.user = user
            return _download_workspace_document(workspace_id, document_id)

    @app.delete('/api/workspaces/<workspace_id>/documents/<document_id>')
    @require_auth
    def unlink_workspace_document(workspace_id, document_id):
        role, error = require_member(workspace_id)
        if error:
            return error
        row = db.session.execute(text("""
            SELECT uploader_user_id FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d LIMIT 1
        """), {'w': workspace_id, 'd': document_id}).mappings().first()
        if not row:
            return fail('Documento não encontrado neste workspace.', 404)
        if row['uploader_user_id'] != request.user.id and role not in {'owner', 'admin', 'manager'}:
            return fail('Seu perfil não pode remover este vínculo.', 403)
        db.session.execute(text("""
            DELETE FROM dw_workspace_documents WHERE workspace_id = :w AND document_id = :d
        """), {'w': workspace_id, 'd': document_id})
        db.session.commit()
        audit('workspace.document.unlink', request.user.id, 'document', document_id, {'workspace_id': workspace_id})
        return jsonify({'success': True})

    @app.get('/api/workspaces/<workspace_id>/dashboard')
    @require_auth
    def workspace_dashboard(workspace_id):
        role, error = require_member(workspace_id)
        if error:
            return error

        metrics = db.session.execute(text("""
            SELECT
              (SELECT COUNT(*) FROM dw_workspace_members WHERE workspace_id = :w AND status = 'active') AS members,
              (SELECT COUNT(*) FROM dw_projects WHERE workspace_id = :w AND status = 'active') AS projects,
              (SELECT COUNT(*) FROM dw_workspace_documents WHERE workspace_id = :w) AS documents,
              (SELECT COUNT(*) FROM dw_workspace_documents WHERE workspace_id = :w AND created_at >= :since) AS documents_7d,
              (SELECT COUNT(*) FROM dw_workspace_documents
                WHERE workspace_id = :w
                  AND (context_status <> 'confirmed' OR (person_name IS NULL AND project_id IS NULL))) AS needs_context
        """), {'w': workspace_id, 'since': now() - dt.timedelta(days=7)}).mappings().first()

        by_member = db.session.execute(text("""
            SELECT u.id, u.name, u.email, m.role, COUNT(wd.document_id) AS documents,
                   SUM(CASE WHEN wd.context_status <> 'confirmed' THEN 1 ELSE 0 END) AS needs_review
              FROM dw_workspace_members m
              JOIN users u ON u.id = m.user_id
              LEFT JOIN dw_workspace_documents wd
                ON wd.workspace_id = m.workspace_id AND wd.uploader_user_id = m.user_id
             WHERE m.workspace_id = :w AND m.status = 'active'
             GROUP BY u.id, u.name, u.email, m.role
             ORDER BY documents DESC, u.name
        """), {'w': workspace_id}).mappings().all()

        by_project = db.session.execute(text("""
            SELECT p.id, p.name, p.code, COUNT(wd.document_id) AS documents,
                   SUM(CASE WHEN wd.context_status <> 'confirmed' THEN 1 ELSE 0 END) AS needs_review
              FROM dw_projects p
              LEFT JOIN dw_workspace_documents wd
                ON wd.workspace_id = p.workspace_id AND wd.project_id = p.id
             WHERE p.workspace_id = :w AND p.status = 'active'
             GROUP BY p.id, p.name, p.code
             ORDER BY documents DESC, p.name
        """), {'w': workspace_id}).mappings().all()

        return jsonify({
            'success': True,
            'role': role,
            'metrics': {
                'members': int(metrics['members'] or 0),
                'projects': int(metrics['projects'] or 0),
                'documents': int(metrics['documents'] or 0),
                'documents7d': int(metrics['documents_7d'] or 0),
                'needsContext': int(metrics['needs_context'] or 0),
            },
            'byMember': [{
                'userId': r['id'],
                'name': r['name'],
                'email': r['email'],
                'role': r['role'],
                'documents': int(r['documents'] or 0),
                'needsReview': int(r['needs_review'] or 0),
            } for r in by_member],
            'byProject': [{
                'projectId': r['id'],
                'name': r['name'],
                'code': r['code'],
                'documents': int(r['documents'] or 0),
                'needsReview': int(r['needs_review'] or 0),
            } for r in by_project],
        })

    print('DocWallet Workspaces installed.')
