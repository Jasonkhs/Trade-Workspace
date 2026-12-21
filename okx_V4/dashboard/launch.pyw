"""桌面快捷方式和项目入口使用相同的看板配置。"""
import ctypes

from launcher import open_dashboard

if __name__ == "__main__":
    try:
        open_dashboard()
    except (OSError, RuntimeError) as error:
        ctypes.windll.user32.MessageBoxW(None, str(error), "OKX 模拟交易看板", 0x10)
