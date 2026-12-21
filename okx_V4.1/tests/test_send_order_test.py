"""测试订单通知入口的预览与显式发送边界。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from monitoring import send_order_test


def test_preview_does_not_create_notifier(monkeypatch, capsys):
    def unexpected_notifier():
        raise AssertionError("preview must not access Telegram configuration")

    monkeypatch.setattr(send_order_test, "configured_telegram_notifier", unexpected_notifier)

    assert send_order_test.main([]) == 0
    output = capsys.readouterr().out
    assert "未向 OKX 下单" in output
    assert "添加 --send 才会发送" in output


def test_send_posts_one_test_order_message(monkeypatch, capsys):
    messages = []

    class FakeNotifier:
        def send(self, message):
            messages.append(message)
            return True

    monkeypatch.setattr(send_order_test, "configured_telegram_notifier", FakeNotifier)

    assert send_order_test.main(["--send"]) == 0
    assert len(messages) == 1
    assert "BTC-USDT-SWAP" in messages[0]
    assert "仅验证 Telegram 消息投递" in messages[0]
    assert "发送成功" in capsys.readouterr().out


def test_send_failure_returns_nonzero(monkeypatch, capsys):
    class FakeNotifier:
        def send(self, message):
            return False

    monkeypatch.setattr(send_order_test, "configured_telegram_notifier", FakeNotifier)

    assert send_order_test.main(["--send"]) == 1
    assert "发送失败" in capsys.readouterr().out
