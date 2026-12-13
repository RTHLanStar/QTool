"""QQDailyTool 桌面端主入口。"""

from __future__ import annotations

from .gui import QQDailyApp


def main() -> None:
    app = QQDailyApp()
    app.run()


if __name__ == "__main__":
    main()
