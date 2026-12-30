# P12-T12 file workspace form routing

**ACCEPTED** on 2026-12-30 for `5104dd42af5ae4d10e7917c37dbfc9bc71eb9422`, reviewed against `af87553b5796962022625fcbb2262bac70588aee`. Independent review used the owner-authorized Sol high route after the configured free-pi, Perch and OpenCode routes were unavailable.

- [Workspace template](../../../app/web/templates/web/file_workspace.html) renders the five POST targets for original, consent, preview, result and forget under the canonical workspace path. [The route module](../../../app/web/file_workspace.py) takes both path identifiers from validated request integers and reuses the workspace path for the consent and forget redirects. [Web router registration](../../../app/web/__init__.py) and [application mounting](../../../app/main.py) confirm the `/web` prefix.
- [The ASGI regression](../../../tests/unit_services/test_p12_t12_file_actions.py) submits the five targets read from the rendered HTML with synthetic storage and content boundaries. It verifies the tenant, actor, connection and object scope for file actions, the connection-level consent scope, the 403 for invalid CSRF, attachment headers, preview denial after a consent revision change, and both 303 workspace destinations. The routing diff leaves the access gates, validation and content limits in the existing handlers and services.
- The read pilot remains `IN_PROGRESS` in [the task card](../../tasks/p12-t12.md). Live bounded attachment, download-host verification and sanitized failure checks remain pending. Provider write and runtime activation decisions are outside this review. Integrated at aaf532f95081e39d67a834af7ccc7d9ddaf39d7d. Rollback is a scoped revert of the routing and regression changes.

## Checks

Sol ran the focused suite from `../social-p12-t12-pilot`:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests ../social-media-ai/.venv/bin/python -m pytest tests/unit_services/test_p12_t12_file_actions.py --noconftest -p no:cacheprovider -o addopts='' -q
```

- Red on `10f74e66a0d34ede112bb82b345a62f6ebd74d37`, exit 1, 19 passed and 1 failed. The test found the workspace page in place of the original attachment POST target.
- Green on `5104dd42af5ae4d10e7917c37dbfc9bc71eb9422`, exit 0, 20 passed. The focused suite uses synthetic fixtures and does not access PostgreSQL or the live provider.
- Independent review verified the candidate HEAD and ran `git diff --check af87553b5 5104dd42a`, exit 0.
