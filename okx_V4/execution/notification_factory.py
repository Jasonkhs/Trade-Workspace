"""Optional Telegram adapter for CLI and execution integrations."""


def configured_telegram_notifier():
    from monitoring.telegram_notifier import TelegramNotifier

    notifier = TelegramNotifier.from_env()
    if not notifier.configured:
        raise SystemExit("Telegram token/chat ID missing in .env")
    return notifier
