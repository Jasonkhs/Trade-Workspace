"""预览或发送一条 Telegram 测试订单通知，不访问交易所。"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from execution.notification_factory import configured_telegram_notifier


def build_test_order_message() -> str:
    """生成明确标识为测试的订单消息，不包含真实成交信息。"""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        "【订单通知测试｜未向 OKX 下单】\n"
        f"时间：{timestamp}\n"
        "标的：BTC-USDT-SWAP\n"
        "方向：买入\n"
        "数量：0.01 张（示例）\n"
        "状态：仅验证 Telegram 消息投递，无真实订单"
    )


def main(argv: list[str] | None = None) -> int:
    """默认预览；仅在显式指定 --send 时发送一次消息。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="向配置的 Telegram 聊天发送一条测试消息")
    args = parser.parse_args(argv)
    message = build_test_order_message()
    if not args.send:
        print(message)
        print("预览完成；添加 --send 才会发送。")
        return 0

    notifier = configured_telegram_notifier()
    if not notifier.send(message):
        print("Telegram 测试消息发送失败；请检查机器人配置与网络。")
        return 1
    print("Telegram 测试消息发送成功。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
