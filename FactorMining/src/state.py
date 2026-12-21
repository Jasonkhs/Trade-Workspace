"""兼容已有状态文件，逐窗预记预算，整轮提交时可恢复未完成的写入。"""

import json
import os
import re
import tempfile
import time
from pathlib import Path


def write_json(path: Path, obj) -> None:
    """同目录先写临时文件再原子替换，避免中断留下半份 JSON。"""
    text = json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    Path(handle.name).replace(path)


class State:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.lib_p, self.drop_p = root / "library.json", root / "dropped.json"
        self.cnt_p, self.log_p = root / "counters.json", root / "iterations.jsonl"
        self.chain_p = root / "chains.json"
        self.checkpoint_p = root / "checkpoint.json"
        if self.checkpoint_p.exists():
            self._publish(self._load(self.checkpoint_p, None))
        self.library = self._load(self.lib_p, [])
        self.dropped = self._load(self.drop_p, [])
        self.chains = self._load(self.chain_p, [])
        self.counters = self._load(
            self.cnt_p, {"n_tried": 0, "round": 0, "no_progress": 0, "feedback": []}
        )

    @staticmethod
    def _load(p: Path, default):
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def save_progress(self):
        """本轮未结案的提案和审查保存在 counters.pending，不进入后续提案上下文。"""
        write_json(self.cnt_p, self.counters)

    def reserve(self, candidate: str, window: int, limit: int) -> None:
        """先保留一次试验名额。中途退出也不退回可能已使用的名额。"""
        if self.counters["n_tried"] >= limit:
            raise RuntimeError("累计试验预算已耗尽")
        self.counters["n_tried"] += 1
        self.counters["in_flight"] = {"id": candidate, "window": window}
        if not self.counters.get("pending"):
            # 兼容公开的单因子 evaluate 接口，独立评估同样留证且占用累计预算。
            self.counters.setdefault("standalone_trials", []).append(
                {"round": self.counters["round"], **self.counters["in_flight"]}
            )
        self.save_progress()

    def _publish(self, snapshot: dict):
        for path in (self.lib_p, self.drop_p, self.chain_p, self.cnt_p):
            write_json(path, snapshot[path.name])
        if snapshot.get("iteration"):
            self.log(snapshot["iteration"])
        self.checkpoint_p.unlink()

    def save(self, iteration: dict | None = None):
        # 文件之间没有原子改名操作。恢复时重复发布同一份快照，按轮次去重。
        snapshot = {
            self.lib_p.name: self.library,
            self.drop_p.name: self.dropped,
            self.chain_p.name: self.chains,
            self.cnt_p.name: self.counters,
            "iteration": iteration,
        }
        write_json(self.checkpoint_p, snapshot)
        self._publish(snapshot)

    def log(self, record: dict):
        history = self.log_p.read_text(encoding="utf-8") if self.log_p.exists() else ""
        if history and "round" in record:
            last = json.loads(history.splitlines()[-1])
            if last.get("round") == record["round"]:
                return
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **record}
        path = self.log_p.with_suffix(".jsonl.tmp")
        line = json.dumps(record, ensure_ascii=False, allow_nan=False)
        path.write_text(history + line + "\n", encoding="utf-8")
        path.replace(self.log_p)

    def names(self) -> set:
        return {
            e["name"]
            for group in (self.library, self.dropped, self.chains)
            for e in group
        }

    def unique_name(self, raw: str, reserved=()) -> str:
        base = re.sub(r"[^0-9A-Za-z_]", "_", str(raw)).strip("_") or "factor"
        name, k = base, 2
        used = self.names() | set(reserved)
        while name in used:
            name, k = f"{base}_v{k}", k + 1
        return name

    def accepted_count(self) -> int:
        return len(self.library)

    @staticmethod
    def dropped_entry(prop: dict, stage: str, reasons: list, rnd: int):
        return {
            "name": prop["name"],
            "category": prop.get("category"),
            "formula": prop.get("formula"),
            "stage": stage,
            "reasons": reasons[:4],
            "round": rnd,
            **{key: prop[key] for key in ("id", "root_id", "mock") if key in prop},
        }

    def add_dropped(self, prop: dict, stage: str, reasons: list, rnd: int):
        self.dropped.append(self.dropped_entry(prop, stage, reasons, rnd))

    def prompt_summary(self) -> dict:
        # 模型自由文本、验证集细节均留在本地。只传代码产生的反馈标签。
        keys = ("name", "category", "logic", "formula", "direction", "window", "status")
        lib = [{k: e.get(k) for k in keys} for e in self.library]
        dropped = [
            {
                **{k: d.get(k) for k in ("name", "category", "formula", "stage")},
                "reasons": [d.get("feedback_label", "该分支已停止，勿重复")],
            }
            for d in self.dropped[-60:]
        ]
        return {"existing_factors": lib, "dropped_factors": dropped}

    def recent_rounds(self, k: int = 5) -> list:
        if not self.log_p.exists():
            return []
        lines = self.log_p.read_text(encoding="utf-8").strip().splitlines()[-k:]
        return [json.loads(x) for x in lines]
