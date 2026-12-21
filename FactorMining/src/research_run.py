"""运行身份、数据切分和终审边界。输入指纹只覆盖实际加载的预热、训练与验证行。"""

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import yaml

from .research_ledger import validate_ledger
from .state import State, write_json

STRATEGIES = ("dual", "generation", "classic")
MAX_TRIALS = 300
PROTOCOL_VERSION = 1


def load_yaml(base: Path, override: Path | None = None) -> dict:
    cfg = yaml.safe_load(base.read_text(encoding="utf-8"))
    if override:
        changes = yaml.safe_load(override.read_text(encoding="utf-8"))
        if not isinstance(changes, dict):
            raise ValueError("配置文件必须是键值映射")
        for key, value in changes.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def validate_config(cfg: dict, strategy: str):
    if strategy not in STRATEGIES:
        raise ValueError(f"未知策略 {strategy}")
    loop = cfg["loop"]
    for key in (
        "factors_per_round",
        "max_windows",
        "patience",
        "target_accepted",
        "max_total_trials",
        "max_rounds",
        "exec_timeout_sec",
    ):
        if type(loop[key]) is not int or loop[key] < 1:
            raise ValueError(f"loop.{key} 必须为正整数")
    if loop["max_total_trials"] > MAX_TRIALS or loop["max_windows"] > 3:
        raise ValueError("研究协议最多 300 次试验，每个因子最多 3 个窗口")
    for key in ("optimize_per_round", "max_rewrites"):
        value = loop.get(key, 2)
        if type(value) is not int or value < 0:
            raise ValueError(f"loop.{key} 必须为非负整数")
    splits = cfg["splits"]
    previous = None
    for key in ("train", "valid", "test"):
        start, end = map(date.fromisoformat, splits[key])
        if start > end or (previous is not None and start <= previous):
            raise ValueError("训练、验证和测试区间必须有序且互不重叠")
        previous = end


def run_path(root: Path, requested, mock: bool, strategy: str) -> Path:
    default = root / "runs" / f"mock-{strategy}" if mock else root
    directory = (
        (root / requested).resolve() if requested is not None else default.resolve()
    )
    if mock and directory == root.resolve():
        raise ValueError("离线演练须使用项目根目录之外的独立运行目录")
    return directory


def check_unlocked(root: Path, directory: Path):
    for base in (root, directory):
        if (base / "state" / "test_used.lock").exists():
            raise SystemExit(
                "测试集已终审，禁止继续迭代或重复终审（state/test_used.lock）。"
            )


@contextmanager
def exclusive(directory: Path):
    """系统文件锁随进程退出释放。另一个实例不得使用过期计数同时写入。"""
    state = directory / "state"
    state.mkdir(parents=True, exist_ok=True)
    with (state / ".writer").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(f"运行目录已有任务写入 {directory}") from error
        yield


def panel_digest(data: dict) -> str:
    digest = hashlib.sha256()
    panels = dict(data)
    confirmed = getattr(data, "confirmed_trades", None)
    if confirmed is not None:
        panels["confirmed_trades"] = confirmed
    for field, panel in sorted(panels.items()):
        labels = [field, list(map(str, panel.index)), list(map(str, panel.columns))]
        digest.update(json.dumps(labels, ensure_ascii=False).encode("utf-8"))
        digest.update(panel.to_numpy(dtype="<f8", na_value=float("nan")).tobytes())
    return digest.hexdigest()


def describe_run(root: Path, cfg: dict, strategy: str, mock: bool, data: dict) -> dict:
    manifest = State._load(root / cfg["data"]["dir"] / "manifest.json", {})
    kind = manifest.get("kind", cfg["data"].get("kind", "custom"))
    close = data["close"]
    # 老版 make_synthetic 没有清单，币种全部为 COIN000 一类占位符。
    if all(re.fullmatch(r"COIN[0-9]{3,}", str(symbol)) for symbol in close.columns):
        kind = "synthetic"
    research_only = bool(
        cfg.get("research_only")
        or manifest.get("research_only")
        or kind in ("synthetic", "crypto_pilot")
    )
    # 凭据和模型配置原文不落盘。协议变动时要求停止续跑。
    protocol = json.dumps(cfg, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "protocol_sha256": hashlib.sha256(protocol.encode("utf-8")).hexdigest(),
        "input_sha256": panel_digest(data),
        "strategy": strategy,
        "mock": mock,
        "research_only": research_only,
        "kind": kind,
        "data_dir": str(cfg["data"]["dir"]),
        "fields": sorted(data),
        "first_bar": str(close.index[0]),
        "last_bar": str(close.index[-1]),
        "bars": len(close.index),
        "instruments": len(close.columns),
        "train": cfg["splits"]["train"],
        "valid": cfg["splits"]["valid"],
        "loop": cfg["loop"],
        "gates": cfg["gates"],
        "backtest": cfg["backtest"],
        "reviews": ["engine", "deepseek", "glm"],
    }


def _publish_registry(registry: Path, binding: dict) -> None:
    """同目录写完并关闭后再排他发布，避免写入中断留下空登记。"""
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=registry.parent,
        prefix=f".{registry.name}.",
        suffix=".tmp",
        delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(binding, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        # Windows 的 rename 拒绝已存在的目标。Unix 的 rename 会覆盖，须用硬链接。
        if os.name == "nt":
            os.rename(temporary, registry)
        else:
            os.link(temporary, registry)
    except FileExistsError as error:
        raise ValueError("正式研究登记已由其他进程建立，拒绝覆盖") from error
    finally:
        temporary.unlink(missing_ok=True)


def _check_registry(registry: Path, binding: dict) -> None:
    try:
        stored = json.loads(registry.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("研究登记为空或损坏，拒绝覆盖或重置预算") from error
    if (
        not isinstance(stored, dict)
        or stored.keys() != binding.keys()
        or not all(isinstance(v, str) and v.strip() for v in stored.values())
    ):
        raise ValueError("研究登记格式损坏，拒绝覆盖或重置预算")
    if stored != binding:
        raise ValueError("本项目的正式研究已绑定其他目录、输入或研究协议，无法重置预算")


def bind_run(
    root: Path, directory: Path, metadata: dict, *, existing_only=False
) -> State:
    """正式研究、不可终审的付费样例独立登记。模拟可另建目录做等预算对照。"""
    path = directory / "state" / "run.json"
    if path.exists():
        if State._load(path, None) != metadata:
            raise ValueError(
                "输入、策略、模型模式或研究协议与运行记录不一致，不得混用状态"
            )
    elif existing_only:
        raise ValueError("没有可核验的正式运行记录，禁止终审")
    elif (
        any(
            (path.parent / filename).exists()
            for filename in (
                "library.json",
                "counters.json",
                "dropped.json",
                "chains.json",
                "iterations.jsonl",
                "checkpoint.json",
            )
        )
        or (directory / "logs" / "llm_calls.jsonl").exists()
        or (directory / "reports" / "factor_library.md").exists()
    ):
        raise ValueError("发现旧研究状态，不能核实其输入与模式，拒绝覆盖")
    if not metadata["mock"]:
        name = "research_only_study.json" if metadata["research_only"] else "study.json"
        registry = root / "state" / name
        registry.parent.mkdir(parents=True, exist_ok=True)
        binding = {
            "run_dir": str(directory),
            "protocol": metadata["protocol_sha256"],
            "input": metadata["input_sha256"],
            "strategy": metadata["strategy"],
        }
        if registry.exists():
            # 已登记后首次写 run.json 前中断，只有空目录且身份完全一致才允许恢复。
            _check_registry(registry, binding)
        elif existing_only:
            raise ValueError("缺少正式研究登记，禁止终审")
        else:
            _publish_registry(registry, binding)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, metadata)
    state = State(path.parent)
    validate_ledger(state, metadata)
    if not state.cnt_p.exists():
        if (directory / "logs" / "llm_calls.jsonl").exists():
            raise ValueError("已有提案日志但累计计数器缺失，不能重置试验预算")
        # 在首个模型请求之前保存零计数，避免首轮中断后把遗失的计数误认为新实验。
        state.save_progress()
    return state
