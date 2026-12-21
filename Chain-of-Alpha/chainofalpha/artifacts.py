"""研究记录不写入 NaN、Infinity 或模型访问凭据。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np


def clean(value):
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def save_json(path: Path, content) -> None:
    encoded = json.dumps(clean(content), ensure_ascii=False, allow_nan=False, indent=2)
    path.write_text(encoded + "\n", encoding="utf-8")
