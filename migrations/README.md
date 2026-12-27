# Migration directory

Start with the [deployment guide](../docs/platform/DEPLOYMENT.md#test-server-quick-start)
to choose between a fresh installation and a supported upgrade. The two
sections of [alembic.ini](../alembic.ini) use the same release graph.

| Path | Consumer |
| --- | --- |
| `current/*.py` | The release graph: `baseline_0191` followed by numbered revisions. Keep the whole chain, not just the head. |
| `current/baseline_0191.sql` and `current/baseline_0191_reference.json` | Frozen schema and seed data, integrity-checked by the baseline revision. |
| `env.py` and `script.py.mako` | Alembic execution and revision generation. |
| `task_note_threads.py` | Upgrade and downgrade implementation for revision `0001`. |
| `bridges/search_labels_0191.py` | The [existing database upgrade tool](../scripts/ops/upgrade_existing.py) and the historical 0191 test revision. |
| `bridges/p22t96_ownership.py` | Historical revision 0176 and ownership rehearsal tests. |
| `bridges/action_audit_0118.py` | Retained Q-14 bridge and rehearsal tools. These target `0117 → baseline_0118`; they are not a supported upgrade path from the current checkout. |

[Historical fixtures](../tests/fixtures/historical/) are not in the release
graph and must not be used to upgrade a deployed database. For an older marker,
follow the [documented upgrade procedure](../docs/platform/DEPLOYMENT.md#upgrade-an-existing-database).
Do not remove or move a helper just because Alembic does not list it as a
revision: check release imports, operator scripts and historical fixtures first.
