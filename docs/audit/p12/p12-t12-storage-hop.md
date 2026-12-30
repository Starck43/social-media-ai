# P12-T12 — bounded storage hop ACCEPTED 2026-12-30

[Card](../../tasks/p12-t12.md). GPT-6.2 Sol high independently accepted 0bc4b7a7f720225567232d0013148dc4c92bbe42 against 5a3d8abaa after free-pi suspension, Perch unavailable and auditor quota exhaustion. Direct fast-forward verified. Only downloader 302 responses may select the fixed storage authority. Separate pinned TLS request without OAuth, cookies or Referer. No second hop. Metadata and authority must still match. Direct limit 25 seconds, queue cap 10 seconds.

Direct Sol after tester route configuration mismatch. At 9b6df8d0c the actions module alone had 46 passes and nine failures (eight new hop checks and one stale grant_group fixture). At 8027afbfb the following returned 154 passes, zero skips, exit 0. Final test formatting preserved AST. Black and isort 120 and git diff --check passed.

```sh
PYTHONDONTWRITEBYTECODE=1 SECRET_KEY=offline-test-placeholder-1234567890 POSTGRES_URL=postgresql+asyncpg://localhost/offline PYTHONPATH=.:tests ../social-media-ai/.venv/bin/python -m pytest --noconftest -p no:cacheprovider -o addopts='' -q --tb=short tests/unit_services/test_p8_t34_download_target.py tests/unit_services/test_p12_t12_file_actions.py tests/unit_services/test_p8_t34_yandex_tls.py tests/unit_services/test_p8_t34_yandex_network.py
PYTHONPATH=. ../social-media-ai/.venv/bin/python -B .agents/tmp/p12_t12_synthetic_read.py
```

Second command on accepted SHA, exit 0. Owner-approved synthetic object only. SELECT guard, owner and sole name checks, size and SHA-256 preflight, metadata and download link 200, downloader 302, storage and subsequent metadata 200, exact payload and reauthorization passed. The old probe label storage_redirect_refused describes a host suffix check on seeing 302, not the handling outcome. No secrets, signed URLs or payload retained here. No data modifications or flag changes. This does not verify queued reads, writes or browser activation.
