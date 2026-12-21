"""统一模型接口。正式模型只由显式授权的编排器初始化，离线替身不读取凭据。"""

import json
import math
import os
import time
from pathlib import Path

from .mock_proposals import propose


def _unique_keys(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError(f"JSON 字段重复 {key}")
        obj[key] = value
    return obj


def _number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("JSON 不允许非有限数字")
    return value


def extract_json(text: str):
    obj = json.loads(
        text,
        object_pairs_hook=_unique_keys,
        parse_constant=_number,
        parse_float=_number,
    )
    if not isinstance(obj, dict):
        raise ValueError("模型响应必须是 JSON 对象")
    return obj


def _record(path, role, model, payload, response, *, mock):
    item = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "role": role,
        "model": model,
        "mock": mock,
        "user": payload,
        "response": response,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")


class LLMClient:
    def __init__(self, role: str, spec: dict, log_path: Path):
        from openai import OpenAI

        key = os.environ.get(spec["api_key_env"])
        if not key:
            raise RuntimeError(f"缺少环境变量 {spec['api_key_env']}（角色 {role}）")
        self.role, self.spec, self.log_path = role, spec, log_path
        self.client = OpenAI(
            api_key=key, base_url=spec.get("base_url"), timeout=spec.get("timeout", 300)
        )

    def _call(self, messages: list) -> str:
        kw = {"model": self.spec["model"], "messages": messages}
        if self.spec.get("temperature") is not None:
            kw["temperature"] = self.spec["temperature"]
        for attempt in range(3):
            try:
                response = self.client.chat.completions.create(**kw)
                return response.choices[0].message.content or ""
            except Exception as error:
                if attempt == 2:
                    # 不能把可能含请求头、密钥的第三方异常原文打印或写入日志。
                    raise RuntimeError(
                        f"{self.role} 调用失败 {type(error).__name__}"
                    ) from None
                time.sleep(2**attempt * 2)

    def chat_json(self, system: str, payload: dict, retries: int = 2) -> dict:
        user = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        for attempt in range(retries + 1):
            text = self._call(msgs)
            _record(
                self.log_path, self.role, self.spec["model"], payload, text, mock=False
            )
            try:
                return extract_json(text)
            except (ValueError, RecursionError) as error:
                if attempt == retries:
                    raise RuntimeError(
                        f"{self.role} 输出无法解析为有效 JSON"
                    ) from error
                msgs += [
                    {"role": "assistant", "content": text},
                    {
                        "role": "user",
                        "content": "请只输出指定 JSON 对象，不要代码围栏或其他文字。",
                    },
                ]


class MockClient:
    """固定顺序的离线演练，审查结论不能替代独立模型审计。"""

    def __init__(self, role: str, log_path: Path):
        self.role, self.log_path = role, log_path

    def _record(self, payload: dict, response: dict) -> dict:
        _record(self.log_path, self.role, "mock", payload, response, mock=True)
        return response

    def chat_json(self, system: str, payload: dict, retries: int = 0) -> dict:
        if self.role == "gpt":
            return self._record(payload, {"factors": propose(payload)})
        if self.role == "deepseek":
            prop = payload["factor_proposal"]
            verdict = payload["engine_report"]["code_verdict"]["verdict"]
            reason = "离线演练，沿用引擎结论，未执行真实审计"
            # 仅合成数据中已过硬闸门的第一版资金费率假设演练一次改写。
            if (
                payload.get("simulation_case") == "synthetic"
                and prop["name"] == "funding_mean"
                and verdict == "keep"
            ):
                verdict = "improve"
                reason = "合成数据演练，检查均值对异常结算的敏感性"
            return self._record(
                payload,
                {
                    "factor": prop["name"],
                    "code_audit": {"passed": True, "issues": []},
                    "verdict": verdict,
                    "reasons": [reason],
                    "improvement_tag": "robustness" if verdict == "improve" else None,
                    "improvement_suggestions": [],
                },
            )
        names = [c["factor_proposal"]["name"] for c in payload["candidates"]]
        reviews = [
            {
                "factor": name,
                "verdict": "pass" if i == 0 else "conditional",
                "critical_issues": ["离线演练，尚未核实极端行情下的流动性与容量"],
                "required_changes": ["复核流动性与最大冲击成本"] if i else [],
                "disagreements_with_evaluator": [],
            }
            for i, name in enumerate(names)
        ]
        return self._record(payload, {"reviews": reviews, "suggested_constraints": {}})


def get_client(role: str, cfg: dict, mock: bool, root: Path):
    (root / "logs").mkdir(parents=True, exist_ok=True)
    log_path = root / "logs" / "llm_calls.jsonl"
    if mock:
        return MockClient(role, log_path)
    return LLMClient(role, cfg["models"][role], log_path)
