"""Version-local entry point for the existing research and execution commands."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parent


def _research_paths() -> tuple[Path, str]:
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    relative = Path(config["paths"]["research_dir"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("paths.research_dir must stay inside the version directory")
    directory = (ROOT / relative).resolve()
    if not directory.is_dir() or not directory.is_relative_to(ROOT):
        raise ValueError("configured research directory is missing or outside the version directory")
    research_config = Path(config["paths"]["research_config"])
    if research_config.is_absolute() or ".." in research_config.parts:
        raise ValueError("paths.research_config must stay inside the research directory")
    if not (directory / research_config).is_file():
        raise FileNotFoundError(directory / research_config)
    return directory, str(research_config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="dashboard", choices=(
        "dashboard", "backtest", "download", "paper", "observe", "demo",
        "research", "paper-hourly", "position"))
    args, forwarded = parser.parse_known_args(argv)
    if forwarded[:1] == ["--"]:
        forwarded = forwarded[1:]

    if args.command == "dashboard":
        if forwarded:
            parser.error("dashboard does not accept trading options")
        from dashboard.launcher import open_dashboard

        try:
            print(open_dashboard())
        except (OSError, RuntimeError) as exc:
            print(f"看板启动失败：{exc}", file=sys.stderr)
            return 1
        return 0
    if args.command in {"backtest", "download"}:
        research, research_config = _research_paths()
        if "--config" not in forwarded and not any(item.startswith("--config=") for item in forwarded):
            forwarded = ["--config", research_config, *forwarded]
        module = "backtest.run_backtest" if args.command == "backtest" else "backtest.fetch_market_data"
        command = [sys.executable, "-B", "-m", module, *forwarded]
        cwd = research
    elif args.command == "research":
        research = ROOT / "factor_research"
        if not (research / "main.py").is_file():
            raise FileNotFoundError(research / "main.py")
        if "--config" not in forwarded and not any(item.startswith("--config=") for item in forwarded):
            forwarded = ["--config", "configs/smoke.yaml", *forwarded]
        command = [sys.executable, "-B", "main.py", *forwarded]
        cwd = research
    elif args.command == "paper-hourly":
        research = ROOT / "factor_research"
        command = [sys.executable, "-B", "hourly_paper.py", *forwarded]
        cwd = research
    elif args.command == "position":
        engine = ROOT / "position_engine"
        if not (engine / "pme" / "__main__.py").is_file():
            raise FileNotFoundError(engine / "pme" / "__main__.py")
        command = [sys.executable, "-B", "-m", "pme", *forwarded]
        cwd = engine
    elif args.command == "paper":
        command = [sys.executable, "-B", "-m", "bot", *forwarded]
        cwd = ROOT
    else:
        if any(item == "--mode" or item.startswith("--mode=") for item in forwarded):
            parser.error("the observe/demo command already selects the mode")
        command = [sys.executable, "-B", "-m", "execution.demo_runner", "--mode", args.command, *forwarded]
        cwd = ROOT

    if args.command == "backtest":
        completed = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
        sys.stdout.write(completed.stdout)
        sys.stderr.write(completed.stderr)
        if completed.returncode == 0:
            results = research / "backtest" / "results"
            results.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            (results / f"backtest_{stamp}.txt").write_text(completed.stdout, encoding="utf-8")
        return completed.returncode
    return subprocess.call(command, cwd=cwd)


if __name__ == "__main__":
    raise SystemExit(main())
