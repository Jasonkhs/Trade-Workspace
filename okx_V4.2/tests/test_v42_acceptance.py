"""验证跨模块迁移和验收失败路径。"""

from pathlib import Path
import shutil

import pytest
from runtime import acceptance as qa


def test_migrate_runtime_on_copy(tmp_path):
    original = qa.verify_backup()
    path = tmp_path / "copy.sqlite3"
    shutil.copyfile(qa.BASE / "sealed" / "orders.sqlite3", path)
    result = qa.migrate_copy(path)
    assert result["backup_sha256"] == original == qa.verify_backup()
    assert "demo_loop_repeated_errors" in result["retained"]
    assert {"v42_intent", "v42_monitor", "v42_freeze_latches"} <= set(
        result["created_tables"]
    )


def test_refuse_existing_and_sealed(tmp_path):
    (tmp_path / "existing").touch()
    for path in (tmp_path, tmp_path / "sealed" / "test"):
        with pytest.raises(ValueError):
            qa.run(path)


def test_missing_evidence_fails_closed(tmp_path, monkeypatch):
    def missing(*args):
        raise FileNotFoundError("private")

    monkeypatch.setattr(qa, "scenario", missing)
    monkeypatch.setattr(qa.engine, "exercise_cycle", missing)
    assert not qa.collect(tmp_path)["passed"]
    assert not (tmp_path / "monitor.sqlite3").exists()
    assert "private" not in Path(tmp_path / "cycle.json").read_text(encoding="utf-8")
