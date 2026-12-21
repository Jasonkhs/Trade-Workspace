"""纯历史 replay 同一检查点续播。核验未消费的检查点，首轮完整对账后仅接受后续新小时。"""

from __future__ import annotations

import hashlib
import json
import platform
from pathlib import Path

from .common import Rejection, Wire, digest, require, time
from .economics import protection_problems
from .ledger import Ledger

REQUIRED = {
    "manifest.json",
    "venue-checkpoint.json",
    "trading.sqlite3",
    "market.sqlite3",
    "events.jsonl",
}
ARCHIVE = {"archive.sqlite3", "archive-source.json", "archive-signals.json"}


def _hash(path: Path) -> str:
    require(
        not path.is_symlink()
        and not path.is_junction()
        and path.is_file()
        and path.stat().st_nlink == 1,
        "checkpoint.file",
    )
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_runtime(manifest):
    root = Path(__file__).resolve().parents[2]
    sources = [root / "run.py", *sorted((root / "v5").rglob("*.py"))]
    versions = {path.relative_to(root).as_posix(): _hash(path) for path in sources}
    require(
        manifest["python"] == platform.python_version()
        and manifest["sources"] == versions
        and manifest["code_commit"] == digest(versions),
        "checkpoint.runtime",
    )


def _valid_evidence(ledger: Ledger):
    store = ledger.store
    root = store.path.parent
    require(
        store.mode == "replay"
        and store.scope["environment"] == "offline"
        and store.scope["account_id"] == "sim-A"
        and store.restart
        and store.opening_digest,
        "checkpoint.scope",
    )
    require(
        not store.get("checkpoint_consumed") and store.pending_checkpoint is None,
        "checkpoint.reused",
    )
    require(
        not root.drive.startswith("\\\\")
        and not any(p.is_symlink() or p.is_junction() for p in (root, *root.parents)),
        "checkpoint.directory",
    )
    require(
        store.audit()[-1]["fingerprint"] == store.recovery_cursor,
        "checkpoint.writer_changed",
    )
    for name in ("resume.json", "pause.json", "manifest.json"):
        _hash(root / name)
    saved = json.loads((root / "pause.json").read_bytes())
    resume = json.loads((root / "resume.json").read_bytes())
    manifest = json.loads((root / "manifest.json").read_bytes())
    fingerprint = saved.pop("fingerprint")
    require(
        digest(saved) == fingerprint
        and saved["status"] == "paused"
        and resume["checkpoint_sha256"] == _hash(root / "pause.json")
        and saved["next_step"] == resume["next_step"]
        and saved["next_step"] > 0,
        "checkpoint.reference",
    )
    required = REQUIRED | (ARCHIVE if "archive" in manifest["scenario"] else set())
    require(set(saved["files"]) == required, "checkpoint.file_list")
    for name in required:
        actual = (
            store.opening_digest if name == "trading.sqlite3" else _hash(root / name)
        )
        require(saved["files"][name] == actual, "checkpoint.changed")
    inputs = digest({k: manifest[k] for k in ("scenario", "mode", "fault", "limits")})
    scope = {**store.scope, "input_fingerprint": inputs, "version": "5.0.0"}
    require(
        manifest["mode"] == "replay"
        and manifest["limits"]["synthetic"] is True
        and manifest["limits"]["environment"] == "offline",
        "checkpoint.mode",
    )
    for row in (saved, resume, manifest):
        require(
            all(row[key] == value for key, value in scope.items()),
            "checkpoint.identity",
        )
    _check_runtime(manifest)
    stream = (root / "events.jsonl").read_bytes().splitlines()
    require(len(stream) == saved["event_count"] and stream, "checkpoint.cursor")
    previous = "0" * 64
    for i, line in enumerate(stream, 1):
        event = json.loads(line)
        event_hash = event.pop("fingerprint")
        require(
            event["event_id"] == f"R{i:06d}"
            and all(event[k] == v for k, v in scope.items())
            and event["previous_hash"] == previous
            and digest(event) == event_hash,
            "checkpoint.events",
        )
        previous = event_hash
    require(
        previous == saved["last_event_hash"] and event["kind"] == "pause",
        "checkpoint.tail",
    )
    venue = json.loads((root / "venue-checkpoint.json").read_bytes())
    state = venue["state"]
    require(
        venue["sha256"] == digest(state)
        and state["manifest_id"] == manifest["venue_manifest_id"]
        and state["scope"] == store.scope
        and state["now"] == event["at"],
        "checkpoint.venue",
    )
    require(ledger.balances and ledger.fact_rows("fill"), "checkpoint.empty")
    last = store.db.execute(
        "SELECT at,result FROM reconciliations ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    require(
        last and time(last["at"]) == time(state["now"]),
        "checkpoint.reconciliation_clock",
    )
    original = json.loads(last["result"])
    require(
        original["reconciliation_id"] == saved["checkpoint_reconciliation_id"]
        and original["status"] == saved["checkpoint_reconciliation_status"],
        "checkpoint.reconciliation",
    )
    return {
        "checkpoint": fingerprint,
        "previous_event": previous,
        "input_fingerprint": inputs,
        "next_step": saved["next_step"],
        "at": state["now"],
        "prior_reconciliation": original["reconciliation_id"],
        "prior_status": original["status"],
        "protection_waiting": bool(state["protection_waiting"]),
    }


def _blockers(ledger: Ledger, proof: Wire) -> list[str]:
    issues = []
    if ledger.store.locks():
        issues.append("persistent_freeze")
    if proof["prior_status"] != "matched" or ledger.store.get("ambiguous"):
        issues.append("checkpoint.unmatched")
    if ledger.db.execute(
        """SELECT 1 FROM dispatch WHERE phase IN ('possible','registered','unknown')
           OR cancel_phase IN ('possible','unknown') LIMIT 1"""
    ).fetchone():
        issues.append("checkpoint.unknown_order")
    if proof["protection_waiting"] or protection_problems(
        ledger.store.get("protection", []), ledger.balances
    ):
        issues.append("checkpoint.protection")
    return issues


def verify_checkpoint(ledger: Ledger) -> Wire:
    store = ledger.store
    with store.transaction():
        try:
            proof = _valid_evidence(ledger)
        except Rejection:
            raise
        except (
            OSError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OverflowError,
        ):
            raise Rejection("checkpoint.invalid") from None
        reasons = _blockers(ledger, proof)
        status = "blocked" if reasons else "pending"
        store.set("checkpoint_consumed", proof["checkpoint"])
        store.record(
            "checkpoint_verified",
            proof["at"],
            {**proof, "status": status, "reasons": reasons},
        )
    if not reasons:
        store.pending_checkpoint = proof
    return {"status": status, "reasons": reasons}


def confirm_checkpoint(ledger: Ledger, result: Wire, at: str) -> bool:
    """在同一对账事务内登记结果，绝不删除锁，不给任何曾经签发的订单补发权限。"""
    store = ledger.store
    proof = store.pending_checkpoint
    if proof is None:
        return False
    reasons = _blockers(ledger, proof)
    if (
        time(at) != time(proof["at"])
        or result["status"] != "matched"
        or result["differences"]
    ):
        reasons.append("checkpoint.recheck")
    if result["reconciliation_id"] != proof["prior_reconciliation"]:
        reasons.append("checkpoint.account_changed")
    if (
        store.mode != "replay"
        or store.get("checkpoint_consumed") != proof["checkpoint"]
    ):
        reasons.append("checkpoint.binding")
    if not reasons:
        store.set("replay_resume_after", at)
        store.db.execute("UPDATE approvals SET revoked=1")
    store.record(
        "checkpoint_continuation",
        at,
        {
            "checkpoint": proof["checkpoint"],
            "reconciliation_id": result["reconciliation_id"],
            "status": "blocked" if reasons else "replay_only",
            "reasons": reasons,
        },
    )
    return not reasons
