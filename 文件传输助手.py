"""文件传输助手 — 入口启动脚本。

同一局域网或跨网公网下的电脑与手机，均可通过本程序及浏览器互传文字、图片、文件与文件夹。
核心模块已按职责拆分至同目录 `file_helper/` 包内，便于维护与独立调试。
"""

# 调试开关：改为 True（或命令行加 --debug，或在软件底部状态栏右键开启）即可记录详细传输日志到同目录「调试日志.log」
DEBUG = False

from file_helper.config import set_debug
from file_helper.desktop_ui import main

if __name__ == "__main__":
    if DEBUG:
        set_debug(True)
    main()

