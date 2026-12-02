from pathlib import Path

path = Path(__file__).resolve().parent / 'app.py'
text = path.read_text(encoding='utf-8')

snippet = """

# BEGIN_DW_DOCFLOW_INSTALL
from dw_docflow import install_docflow as _dw_install_docflow
_dw_install_docflow(app, db, Document, require_auth, error_response, audit)
# END_DW_DOCFLOW_INSTALL
"""

sign_bridge_snippet = """

# BEGIN_DW_DOCFLOW_SIGN_BRIDGE_INSTALL
from dw_docflow_sign_bridge import install_docflow_sign_bridge as _dw_install_docflow_sign_bridge
_dw_install_docflow_sign_bridge(app, db, require_auth, error_response, audit)
# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL
"""

workspace_snippet = """

# BEGIN_DW_WORKSPACE_INSTALL
from dw_workspace import install_workspace as _dw_install_workspace
_dw_install_workspace(app, db, Document, require_auth, error_response, audit)
# END_DW_WORKSPACE_INSTALL
"""



expense_snippet = """

# BEGIN_DW_EXPENSES_INSTALL
from dw_expenses import install_expenses as _dw_install_expenses
_dw_install_expenses(app, db, Document, require_auth, error_response, audit)
# END_DW_EXPENSES_INSTALL
"""

assistant_snippet = """

# BEGIN_DW_WHATSAPP_ASSISTANT_INSTALL
from dw_whatsapp_assistant import install_whatsapp_assistant as _dw_install_whatsapp_assistant
_dw_install_whatsapp_assistant(app, db, require_auth, error_response, audit, Contract, generate_contract_content)
# END_DW_WHATSAPP_ASSISTANT_INSTALL
"""

growth_snippet = """

# BEGIN_DW_GROWTH_INSTALL
from dw_growth import install_growth as _dw_install_growth
_dw_install_growth(app, db, Document, require_auth, error_response, audit)
# END_DW_GROWTH_INSTALL
"""

if 'BEGIN_DW_DOCFLOW_INSTALL' not in text:
    if 'BEGIN_DW_INTELLIGENCE_INSTALL' in text:
        text = text.replace('# END_DW_INTELLIGENCE_INSTALL\n', '# END_DW_INTELLIGENCE_INSTALL\n' + snippet + '\n')
    else:
        text = text.replace('\n\nif __name__ == "__main__":', snippet + '\n\nif __name__ == "__main__":')

if 'BEGIN_DW_DOCFLOW_SIGN_BRIDGE_INSTALL' not in text:
    if '# END_DW_DOCFLOW_INSTALL' in text:
        text = text.replace('# END_DW_DOCFLOW_INSTALL', '# END_DW_DOCFLOW_INSTALL' + sign_bridge_snippet)
    else:
        text = text.replace('\n\nif __name__ == "__main__":', sign_bridge_snippet + '\n\nif __name__ == "__main__":')

if 'BEGIN_DW_WORKSPACE_INSTALL' not in text:
    if '# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL' in text:
        text = text.replace('# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL', '# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL' + workspace_snippet)
    elif '# END_DW_DOCFLOW_INSTALL' in text:
        text = text.replace('# END_DW_DOCFLOW_INSTALL', '# END_DW_DOCFLOW_INSTALL' + workspace_snippet)
    else:
        text = text.replace('\n\nif __name__ == "__main__":', workspace_snippet + '\n\nif __name__ == "__main__":')

if 'BEGIN_DW_GROWTH_INSTALL' not in text:
    if '# END_DW_WORKSPACE_INSTALL' in text:
        text = text.replace('# END_DW_WORKSPACE_INSTALL', '# END_DW_WORKSPACE_INSTALL' + growth_snippet)
    elif '# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL' in text:
        text = text.replace('# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL', '# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL' + growth_snippet)
    else:
        text = text.replace('\n\nif __name__ == "__main__":', growth_snippet + '\n\nif __name__ == "__main__":')


if 'BEGIN_DW_EXPENSES_INSTALL' not in text:
    if '# END_DW_GROWTH_INSTALL' in text:
        text = text.replace('# END_DW_GROWTH_INSTALL', '# END_DW_GROWTH_INSTALL' + expense_snippet)
    elif '# END_DW_WORKSPACE_INSTALL' in text:
        text = text.replace('# END_DW_WORKSPACE_INSTALL', '# END_DW_WORKSPACE_INSTALL' + expense_snippet)
    else:
        text = text.replace('\n\nif __name__ == "__main__":', expense_snippet + '\n\nif __name__ == "__main__":')

if 'BEGIN_DW_WHATSAPP_ASSISTANT_INSTALL' not in text:
    if '# END_DW_EXPENSES_INSTALL' in text:
        text = text.replace('# END_DW_EXPENSES_INSTALL', '# END_DW_EXPENSES_INSTALL' + assistant_snippet)
    elif '# END_DW_GROWTH_INSTALL' in text:
        text = text.replace('# END_DW_GROWTH_INSTALL', '# END_DW_GROWTH_INSTALL' + assistant_snippet)
    else:
        text = text.replace('\n\nif __name__ == "__main__":', assistant_snippet + '\n\nif __name__ == "__main__":')

path.write_text(text, encoding='utf-8')
print('DocFlow patch applied.')
