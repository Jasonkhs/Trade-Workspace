"""研究登记簿。目录是输出位置，不作为样本身份或审核授权。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from v5.data.contracts import canonical, digest, positive, stamp, instruments, text

REGISTRY_PATH = (
    Path(__file__).resolve().parents[2] / "runs" / "research-registry.sqlite3"
)
REVIEWERS = ("GPT", "DeepSeek", "GLM")
SCHEMA = """
CREATE TABLE IF NOT EXISTS research_protocols(
    study_id TEXT PRIMARY KEY, body TEXT NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_trials(
    number INTEGER PRIMARY KEY, study_id TEXT NOT NULL REFERENCES research_protocols,
    candidate TEXT, version TEXT, parent TEXT, formula_key TEXT NOT NULL, verdict TEXT NOT NULL,
    hard_drop INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_freezes(
    run_id TEXT PRIMARY KEY, contents TEXT NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_comparisons(
    run_id TEXT PRIMARY KEY REFERENCES research_freezes,
    frozen_hash TEXT NOT NULL, contents TEXT NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_conflicts(
    sequence INTEGER PRIMARY KEY, run_id TEXT, saved TEXT, requested TEXT, reason TEXT, body TEXT
);
CREATE TABLE IF NOT EXISTS research_access(
    sequence INTEGER PRIMARY KEY, run_id TEXT NOT NULL, dataset TEXT NOT NULL, product TEXT NOT NULL,
    start TEXT NOT NULL, end TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL,
    reason TEXT, frozen_hash TEXT, record TEXT NOT NULL
);
"""


class ResearchRegistry:
    """一个研究环境固定一份登记簿。测试应给出临时的独立登记簿文件。"""

    def __init__(self, path=None, *, read_only=False):
        self.path = Path(REGISTRY_PATH if path is None else path).resolve()
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError("未找到研究登记簿")
            with self.transaction() as db:
                requested = {"research_protocols", "research_freezes"}
                actual = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if not requested.issubset(actual):
                    raise ValueError("登记簿缺少立项或冻结表")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if tables and "research_protocols" not in tables:
                raise ValueError("拒绝向既有非登记簿数据库写入")
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        conn = (
            sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            if self.read_only
            else sqlite3.connect(self.path)
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if self.read_only:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN" if self.read_only else "BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _conflict(conn, run_id, saved, requested, reason, body):
        conn.execute(
            "INSERT INTO research_conflicts(run_id,saved,requested,reason,body) VALUES(?,?,?,?,?)",
            (run_id, saved, requested, reason, canonical(body)),
        )

    def register_protocol(self, study_id, protocol):
        text(study_id, "study_id")
        for name in (
            "hypothesis",
            "failure_condition",
            "frequency",
            "costs",
            "benchmark",
            "source_scope",
            "stop_rule",
            "version",
        ):
            text(protocol[name], name)
        positive(protocol["budget"], "budget")
        fingerprint = digest(protocol)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT fingerprint FROM research_protocols WHERE study_id=?",
                (study_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO research_protocols VALUES(?,?,?)",
                    (study_id, canonical(protocol), fingerprint),
                )
            elif row[0] != fingerprint:
                self._conflict(
                    conn, study_id, row[0], fingerprint, "PROTOCOL_CHANGED", protocol
                )
        if row and row[0] != fingerprint:
            raise ValueError("PROTOCOL_CHANGED 原立项已冻结，须另起版本")
        return fingerprint

    def record_trial(
        self,
        study_id,
        *,
        candidate,
        version,
        formula,
        direction,
        reviews,
        evidence,
        parent=None,
        hard_drop=False,
        simulation=False,
    ):
        """评审记录由外部提供。没有审查证据时禁止正式入库。"""
        for value in (candidate, version, formula):
            text(value, "candidate/version/formula")
        if type(direction) is not int or direction not in (-1, 1):
            raise ValueError("必须登记事前方向")
        if type(hard_drop) is not bool or type(simulation) is not bool:
            raise ValueError("试验标志须为布尔值")
        # 指纹忽略空白和候选名称，不运行公式文本。
        formula_key = digest("".join(formula.split()))
        with self.transaction() as conn:
            registered = conn.execute(
                "SELECT * FROM research_protocols WHERE study_id=?", (study_id,)
            ).fetchone()
            if registered is None:
                raise ValueError("试验前必须登记协议")
            protocol = json.loads(registered["body"])
            previous = conn.execute(
                "SELECT * FROM research_trials WHERE study_id=? ORDER BY number",
                (study_id,),
            ).fetchall()
            attempt = len(previous) + 1
            reasons = []
            if attempt > protocol["budget"]:
                reasons.append("TRIAL_BUDGET_EXHAUSTED")
            if any(p["version"] == version for p in previous):
                reasons.append("VERSION_ALREADY_USED")
            if any(
                p["hard_drop"] and p["formula_key"] == formula_key for p in previous
            ):
                reasons.append("DROPPED_FORMULA_RENAMED")
            if any(
                p["formula_key"] == formula_key
                and json.loads(p["body"])["direction"] != direction
                for p in previous
            ):
                reasons.append("POST_HOC_SIGN_CHANGE")
            if parent is not None:
                eligible = [
                    p
                    for p in previous
                    if p["version"] == parent
                    and p["verdict"] in ("accepted", "improve")
                    and not p["hard_drop"]
                ]
                if not eligible:
                    reasons.append("INELIGIBLE_PARENT")
            if hard_drop:
                reasons.append("HARD_DROP")
            if simulation:
                reasons.append("EXPLORATORY_ONLY")
            if not evidence:
                reasons.append("NO_NUMERICAL_EVIDENCE")
            decisions = []
            for reviewer in REVIEWERS:
                review = reviews.get(reviewer)
                if (
                    not isinstance(review, dict)
                    or not review.get("evidence")
                    or review.get("simulated") is not False
                ):
                    reasons.append(f"{reviewer}:MISSING_OR_SIMULATED")
                else:
                    outcome = review.get("verdict")
                    decisions.append(outcome)
                    if outcome != "accepted":
                        reasons.append(f"{reviewer}:{outcome}")
            if (
                hard_drop
                or "drop" in decisions
                or any(
                    r in reasons
                    for r in (
                        "TRIAL_BUDGET_EXHAUSTED",
                        "VERSION_ALREADY_USED",
                        "DROPPED_FORMULA_RENAMED",
                        "POST_HOC_SIGN_CHANGE",
                        "INELIGIBLE_PARENT",
                    )
                )
            ):
                verdict = "drop"
            elif not reasons:
                verdict = "accepted"
            elif (
                "improve" in decisions
                and len(decisions) == len(REVIEWERS)
                and not simulation
            ):
                verdict = "improve"
            else:
                verdict = "conditional"
            record = {
                "study_id": study_id,
                "protocol_hash": registered["fingerprint"],
                "attempt": attempt,
                "candidate": candidate,
                "version": version,
                "formula": formula,
                "direction": direction,
                "reviews": reviews,
                "evidence": evidence,
                "parent": parent,
                "simulation": simulation,
                "hard_drop": hard_drop,
                "verdict": verdict,
                "reasons": reasons,
            }
            conn.execute(
                """INSERT INTO research_trials(study_id,candidate,version,parent,formula_key,verdict,hard_drop,body)
                            VALUES(?,?,?,?,?,?,?,?)""",
                (
                    study_id,
                    candidate,
                    version,
                    parent,
                    formula_key,
                    verdict,
                    hard_drop,
                    canonical(record),
                ),
            )
        return record

    def trials(self, study_id):
        with self.transaction() as conn:
            return [
                json.loads(r[0])
                for r in conn.execute(
                    "SELECT body FROM research_trials WHERE study_id=? ORDER BY number",
                    (study_id,),
                )
            ]

    def freeze_signals(self, run_id, ids, sequence, versions):
        text(run_id, "run_id")
        products = instruments(ids)
        sequence = list(sequence)
        if not sequence or not isinstance(versions, dict) or not versions:
            raise ValueError("冻结清单缺信号或版本")
        previous = None
        for row in sequence:
            when = stamp(row["available_at"])
            if previous and when <= previous:
                raise ValueError("冻结时点必须严格递增")
            if row["instrument_ids"] != products:
                raise ValueError("冻结产品顺序不一致")
            text(row["input_hash"], "input_hash")
            previous = when
        body = {
            "run_id": run_id,
            "instrument_ids": products,
            "sequence": sequence,
            "versions": versions,
        }
        fingerprint = digest(body)
        with self.transaction() as conn:
            old = conn.execute(
                "SELECT fingerprint FROM research_freezes WHERE run_id=?", (run_id,)
            ).fetchone()
            if old is None:
                conn.execute(
                    "INSERT INTO research_freezes VALUES(?,?,?)",
                    (run_id, canonical(body), fingerprint),
                )
            elif old[0] != fingerprint:
                self._conflict(
                    conn, run_id, old[0], fingerprint, "FROZEN_CHANGED", body
                )
        if old and old[0] != fingerprint:
            raise ValueError("FROZEN_CHANGED 同键冻结版本冲突")
        return fingerprint

    def export_frozen_signals(self, run_id, *, ids=None, expected_hash=None):
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM research_freezes WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise ValueError("冻结序列不存在")
            data = json.loads(row["contents"])
            if (
                data.get("run_id") != run_id
                or digest(data) != row["fingerprint"]
                or (expected_hash is not None and row["fingerprint"] != expected_hash)
            ):
                raise ValueError("FROZEN_CHANGED 冻结内容已更改")
            if ids is not None and data["instrument_ids"] != instruments(ids):
                raise ValueError("冻结产品顺序不一致")
            return {**data, "fingerprint": row["fingerprint"]}

    def record_comparison(self, result):
        """单次独立对照一经落盘即绑定原始冻结，不能靠复制目录替换。"""
        run_id = text(result["run_id"], "run_id")
        frozen_hash = text(result["frozen_hash"], "frozen_hash")
        fingerprint = digest(result)
        with self.transaction() as conn:
            frozen = conn.execute(
                "SELECT * FROM research_freezes WHERE run_id=?", (run_id,)
            ).fetchone()
            if (
                not frozen
                or frozen["fingerprint"] != frozen_hash
                or digest(json.loads(frozen["contents"])) != frozen_hash
            ):
                raise ValueError("对照结果未绑定已核验的冻结序列")
            old = conn.execute(
                "SELECT fingerprint FROM research_comparisons WHERE run_id=?", (run_id,)
            ).fetchone()
            if old is None:
                conn.execute(
                    "INSERT INTO research_comparisons VALUES(?,?,?,?)",
                    (run_id, frozen_hash, canonical(result), fingerprint),
                )
            elif old[0] != fingerprint:
                self._conflict(
                    conn, run_id, old[0], fingerprint, "COMPARISON_CHANGED", result
                )
        if old and old[0] != fingerprint:
            raise ValueError("COMPARISON_CHANGED 同一运行已经有不同的独立结果")
        return fingerprint

    def export_comparison(self, run_id, *, expected_hash=None):
        """旧登记簿未登记原生逐笔时只返回缺失，不能凭目录文件自行补登。"""
        frozen = self.export_frozen_signals(run_id, expected_hash=expected_hash)
        with self.transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_comparisons'"
            ).fetchone():
                return None
            row = conn.execute(
                "SELECT * FROM research_comparisons WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            result = json.loads(row["contents"])
            if (
                not isinstance(result, dict)
                or digest(result) != row["fingerprint"]
                or result.get("run_id") != run_id
                or result.get("frozen_hash") != row["frozen_hash"]
                or row["frozen_hash"] != frozen["fingerprint"]
            ):
                raise ValueError("COMPARISON_CHANGED 独立结果或绑定版本已改变")
            return result

    def reserve_sample(
        self,
        run_id,
        *,
        dataset,
        product,
        start,
        end,
        phase,
        frozen_run=None,
        frozen_hash=None,
        reviewer=None,
        developer=None,
        authorization=None,
    ):
        """先登记再访问。此方法只检查元数据，真实终审入口保持关闭。"""
        text(run_id, "run_id")
        text(dataset, "dataset")
        instruments([product])
        start, end = stamp(start), stamp(end)
        if start >= end or phase not in ("development", "final"):
            raise ValueError("样本范围或阶段不合法")
        request = {
            "run_id": run_id,
            "dataset": dataset,
            "product": product,
            "start": start,
            "end": end,
            "phase": phase,
            "frozen_run": frozen_run,
            "frozen_hash": frozen_hash,
            "reviewer": reviewer,
            "developer": developer,
        }
        reasons = []
        with self.transaction() as conn:
            # 对同一 BTC 产品跨目录和重命名识别重叠，合成数据与归档分开。
            family = "synthetic" if dataset.startswith("synthetic:") else "archive"
            previous = conn.execute(
                """SELECT dataset FROM research_access WHERE product=? AND status='seen'
                      AND start<? AND end>? AND (?='final' OR phase='final')""",
                (product, end, start, phase),
            )
            if any(
                ("synthetic" if r[0].startswith("synthetic:") else "archive") == family
                for r in previous
            ):
                reasons.append("SAMPLE_ALREADY_SEEN")
            if phase == "final":
                if family != "synthetic":
                    reasons.append("REAL_FINAL_DISABLED")
                if not reviewer or not developer or reviewer == developer:
                    reasons.append("INDEPENDENT_REVIEW_REQUIRED")
                if (
                    not isinstance(authorization, dict)
                    or authorization.get("approved") is not True
                    or any(authorization.get(k) != v for k, v in request.items())
                ):
                    reasons.append("MISSING_BOUND_AUTHORIZATION")
                frozen = conn.execute(
                    "SELECT * FROM research_freezes WHERE run_id=?", (frozen_run,)
                ).fetchone()
                if (
                    not frozen
                    or frozen["fingerprint"] != frozen_hash
                    or digest(json.loads(frozen["contents"])) != frozen_hash
                ):
                    reasons.append("FROZEN_CHANGED")
                elif product not in json.loads(frozen["contents"])["instrument_ids"]:
                    reasons.append("PRODUCT_MISMATCH")
            state = "blocked" if reasons else "seen"
            conn.execute(
                """INSERT INTO research_access(run_id,dataset,product,start,end,phase,status,reason,frozen_hash,record)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    dataset,
                    product,
                    start,
                    end,
                    phase,
                    state,
                    canonical(reasons),
                    frozen_hash,
                    canonical(request),
                ),
            )
        if reasons:
            raise PermissionError(", ".join(reasons))
        return {**request, "status": state}

    def history(self):
        with self.transaction() as conn:
            return {
                "access": [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM research_access ORDER BY sequence"
                    )
                ],
                "conflicts": [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM research_conflicts ORDER BY sequence"
                    )
                ],
            }
