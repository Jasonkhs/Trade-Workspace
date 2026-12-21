"""只向临时回环服务发送合成提案，不调用任何外部模型。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pandas as pd
import pytest

from chainofalpha import providers
from chainofalpha.config import Config
from chainofalpha.mining import mine
from chainofalpha.providers import ChatModel, Replay
from chainofalpha.research import run


def proposal(expression):
    return {
        "factor_name": "示例",
        "factor_expression": expression,
        "description": "本地测试",
        "reason": "验证评分来自本地计算",
    }


@pytest.fixture
def api_environment(monkeypatch):
    # 仅替换接口模块看到的环境，既不读取也不覆盖机器上可能存在的密钥。
    environment = {"COA_API_KEY": "fake-test-token"}
    monkeypatch.setattr(providers, "os", SimpleNamespace(environ=environment))
    return environment


@pytest.fixture
def local_service(api_environment):
    received = []
    replies = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, dict(self.headers.items()), body))
            status, content = replies.pop(0)
            payload = {"choices": [{"message": {"content": content}}]}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_address[1]
        api_environment["COA_API_URL"] = f"http://127.0.0.1:{port}/v1/chat/completions"
        thread = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
        )
        thread.start()
        try:
            yield received, replies
        finally:
            server.shutdown()
            thread.join(timeout=5)


def run_miniature(provider, output, budget):
    index = pd.bdate_range("2019-01-01", periods=4)
    close = pd.DataFrame(
        [[20.1, 50, 150.4]] * 4, index=index, columns=["甲股", "乙股", "丙股"]
    )
    returns = pd.DataFrame(
        [[1, 2, 3], [2, 1, 3]] * 2, index=index, columns=close.columns
    )
    return mine(
        {"close": close},
        returns / 100,
        Config(budget=budget, max_steps=1),
        provider,
        output,
    )


def test_chat_messages_and_local_scoring(local_service, api_environment, tmp_path):
    received, replies = local_service
    seed = proposal("Sub(0,$close)")
    seed.update(accepted=True, metrics={"rank_ic": 999})
    for obj in [seed, proposal("$close"), proposal("Div($close,2)")]:
        replies.append((200, json.dumps(obj, ensure_ascii=False)))
    model = ChatModel(Config(provider="openai"), allow_api=True)
    rows = run_miniature(model, tmp_path, budget=3)
    assert len(received) == 3
    assert [row["accepted"] for row in rows] == [False, True, False]
    assert rows[0]["metrics"]["rank_ic"] == pytest.approx(-0.75)
    payloads = []
    token = api_environment["COA_API_KEY"]
    for path, headers, request in received:
        assert path == "/v1/chat/completions"
        assert headers["Authorization"] == "Bearer " + token
        assert request["temperature"] == 1
        assert request["response_format"]["type"] == "json_object"
        payloads.append(json.loads(request["messages"][-1]["content"]))
        encoded = json.dumps(request, ensure_ascii=False)
        for private in ("甲股", "150.4", "2019-01-01", token):
            assert private not in encoded
    assert payloads[0]["fields"] == ["$close"]
    assert payloads[0]["effective"] == payloads[0]["deprecated"] == []
    assert payloads[1]["seed"] == payloads[1]["current"] == rows[0]
    assert payloads[1]["optimization_history"] == [rows[0]]
    assert payloads[2]["effective"] == [rows[1]]
    assert payloads[2]["deprecated"] == [rows[0]]
    assert token not in (tmp_path / "history.jsonl").read_text(encoding="utf-8")


def test_invalid_replies_consume_attempts_and_http_failure_stops(
    local_service, api_environment, tmp_path
):
    received, replies = local_service
    secret = api_environment["COA_API_KEY"]
    replies.extend(
        [
            (200, "不是 JSON"),
            (200, json.dumps(proposal(f"Add($close, {secret})"))),
            (401, "鉴权失败 " + secret),
        ]
    )
    model = ChatModel(Config(provider="openai"), allow_api=True)
    with pytest.raises(RuntimeError, match="401") as error:
        run_miniature(model, tmp_path, budget=4)
    assert len(received) == 3
    log = (tmp_path / "history.jsonl").read_text(encoding="utf-8")
    assert secret not in str(error.value) + log
    rows = [json.loads(line) for line in log.splitlines()]
    assert len(rows) == 2 and all(not row["accepted"] for row in rows)


def test_api_requires_opt_in_and_refuses_nonlocal_plain_http(api_environment):
    cfg = Config(provider="openai")
    with pytest.raises(ValueError, match="allow-api"):
        ChatModel(cfg, allow_api=False)
    for url in (
        "http://example.invalid/chat",
        "https://user:pass@example.invalid/chat",
        "https://example.invalid/chat?token=bad",
    ):
        api_environment["COA_API_URL"] = url
        with pytest.raises(ValueError):
            ChatModel(cfg, allow_api=True)
    api_environment.clear()
    with pytest.raises(ValueError, match="COA_API_KEY"):
        ChatModel(cfg, allow_api=True)


def test_azure_header_and_endpoint_binding(local_service, api_environment, tmp_path):
    received, replies = local_service
    replies.append((200, json.dumps(proposal("$close"))))
    api_environment["COA_API_URL"] += "?api-version=v1"
    cfg = Config(
        train_start="2019-01-01",
        train_end="2019-01-03",
        valid_end="2019-01-08",
        test_end="2019-01-31",
        provider="openai",
        horizon=1,
        budget=1,
    )
    path = tmp_path / "market.csv"
    lines = ["date,symbol,open,high,low,close,volume"]
    for i, day in enumerate(pd.bdate_range(cfg.train_start, cfg.valid_end)):
        for j in range(3):
            value = 10 + i + j
            lines.append(f"{day:%Y-%m-%d},T{j},{value},{value},{value},{value},100")
    path.write_text("\n".join(lines), encoding="utf-8")
    first = tmp_path / "first"
    run(path, cfg, first, mine_only=True, allow_api=True)
    request_path, headers, _ = received[0]
    lower = {name.lower(): value for name, value in headers.items()}
    assert request_path == "/v1/chat/completions?api-version=v1"
    assert lower["api-key"] == api_environment["COA_API_KEY"]
    assert "authorization" not in lower
    manifest = (first / "manifest.json").read_text(encoding="utf-8")
    assert "endpoint_sha256" in manifest
    assert all(value not in manifest for value in api_environment.values())

    api_environment["COA_API_URL"] = api_environment["COA_API_URL"].replace(
        "?api-version=v1", "?api-version=v2"
    )
    with pytest.raises(ValueError):
        run(
            path,
            cfg,
            tmp_path / "other",
            mine_only=True,
            allow_api=True,
            resume_from=first,
        )
    assert len(received) == 1


def test_replay_rescores_and_rejects_missing_entries(tmp_path):
    path = tmp_path / "reply.jsonl"
    path.write_text(
        json.dumps({**proposal("Sub(0,$close)"), "accepted": True}) + "\n",
        encoding="utf-8",
    )
    result = run_miniature(Replay(path), tmp_path / "first", budget=1)
    assert not result[0]["accepted"]
    with pytest.raises(ValueError, match="budget"):
        run_miniature(Replay(path), tmp_path / "second", budget=2)


def test_resume_skips_already_recorded_requests_and_checks_chain(tmp_path):
    path = tmp_path / "reply.jsonl"
    first = {
        "stage": "generation",
        "id": 1,
        "seed_id": 1,
        "step": 0,
        **proposal("Sub(0,$close)"),
    }
    path.write_text(json.dumps(first) + "\n", encoding="utf-8")
    called = []

    def supply(context):
        called.append(context["id"])
        return proposal("$close")

    rows = run_miniature(
        Replay(path, continuation=supply), tmp_path / "first", budget=2
    )
    assert called == [2] and rows[1]["accepted"]
    first["stage"] = "optimization"
    path.write_text(json.dumps(first) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        run_miniature(Replay(path, continuation=supply), tmp_path / "other", budget=2)
    assert called == [2]
