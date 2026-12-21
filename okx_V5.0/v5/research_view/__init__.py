"""独立的本地开发报告。读已有证据，不执行策略、行情请求或对照程序。"""

from v5.replay.common import write_text_once

from .evidence import read_study
from .render import render_study


def build_study_report(directory):
    model = read_study(directory)
    filename = "study-compared.html" if model["later"] else "study.html"
    if model["later"] and model["comparison"]["verdict"] == "failed":
        filename = "study-comparison-error.html"
    target = model["directory"] / filename
    contents = render_study(model)
    if target.is_symlink():
        raise ValueError("研究报告目标不能为链接")
    if target.exists():
        if (
            not target.is_file()
            or target.stat().st_nlink != 1
            or target.read_bytes() != contents.encode("utf8")
        ):
            raise FileExistsError("同名文件已存在，未覆盖")
    else:
        write_text_once(target, contents)
    return target


__all__ = ["build_study_report"]
