"""Offline guard checks. No database or settings required."""

from types import SimpleNamespace

import pytest

from scripts.ops import upgrade_existing as runner


@pytest.mark.parametrize("markers", [[], ["0190", "0191"], ["0189"], ["baseline_0191"]])
def test_refuse_ambiguous_or_foreign_graph(markers):
    with pytest.raises(runner.Refusal):
        runner.revision(SimpleNamespace(scalars=lambda _: markers))


@pytest.mark.parametrize("platform", ["VK", "Telegram"])
def test_only_label_prefix_changes(platform):
    before = {1: f"Поиск {platform}: дизайн", 2: "manual"}
    assert runner.verify_labels(before, {1: "Поиск по фразам: дизайн", 2: "manual"}) == 1
    assert runner.verify_labels(before, before) == 0


@pytest.mark.parametrize("after", [{}, {1: "Поиск по фразам: цвет"}, {1: None}, {2: "Поиск по фразам: дизайн"}])
def test_invalid_changes_refused(after):
    with pytest.raises(runner.Refusal):
        runner.verify_labels({1: "Поиск VK: дизайн"}, after)


def test_mismatched_data_refused_before_commit(monkeypatch):
    cfg = SimpleNamespace(attributes={})
    conn = object()
    markers = iter(["0190", "0191"])
    monkeypatch.setattr(runner, "revision", lambda c: next(markers))
    calls = []
    monkeypatch.setattr(
        runner.command, "upgrade", lambda config, target: calls.append((config.attributes["connection"], target))
    )
    monkeypatch.setattr(runner, "snapshot", lambda *_: ({"task_notes": (8, b"changed")}, {}))
    with pytest.raises(runner.Refusal):
        runner.upgrade(conn, cfg, ({"task_notes": (8, b"original")}, {}), [])
    assert calls == [(conn, "0191")]


def test_lock_refuses_concurrent_runner():
    class Busy:
        def exec_driver_sql(self, query):
            assert "LOCK TABLE" not in query

        def scalar(self, query):
            return False

    with pytest.raises(runner.Refusal):
        runner.lock(Busy(), [])


def test_exact_apply_flag_required(monkeypatch):
    monkeypatch.setattr("sys.argv", ["upgrade", "--app", "target"])
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
