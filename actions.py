# -*- coding: utf-8 -*-
"""动作执行：点击 / 等待 / 按键

- 顺序执行动作组的每一步
- 传入 worker 时：等待可被「停止」打断，并在每个点击前复查提权
坐标语义见 config._说明：动作组内 [x,y] 为点击中心点，{"wait": 秒} 为等待。
"""
import logging
import time

from window import elevation_error, focus_game_window

log = logging.getLogger("yihuan")


def describe(item):
    if isinstance(item, dict):
        if "wait" in item:
            return f"等待 {item['wait']} 秒"
        if "key" in item:
            return f"按键 {item['key']}"
    return f"点击 ({item[0]}, {item[1]})"


class ActionRunner:
    def __init__(self, config, mouse, worker=None):
        self.config = config
        self.mouse = mouse
        self.worker = worker
        self.action_gap = float(config["loop"].get("action_gap", 0.5))
        self.window_title = config.get("window", {}).get("title", "")

    def _sleep(self, seconds):
        """动作组内的短暂等待"""
        seconds = float(seconds)
        if seconds <= 0:
            return
        if self.worker is not None:
            self.worker.sleep(seconds)
        else:
            time.sleep(seconds)

    def wait(self, seconds, reason=""):
        """场景级等待（可被停止打断）"""
        seconds = float(seconds)
        if seconds <= 0:
            return
        if self.worker is not None:
            self.worker.sleep(seconds, reason)
        else:
            time.sleep(seconds)

    def run(self, group_name, steps):
        """执行一个动作序列（点击/等待/按键混合）"""
        if not steps:
            log.error("动作组「%s」为空", group_name)
            return
        error = elevation_error(self.window_title or "异环")
        if error:
            self.fail(error)
        focus_game_window(self.window_title)
        for item in steps:
            self._execute_one(item)

    def _execute_one(self, item):
        if isinstance(item, dict):
            if "wait" in item:
                self._sleep(float(item["wait"]))
            elif "key" in item:
                self.mouse.press_key(item["key"])
                self._sleep(self.action_gap)
            return
        if self.worker is not None:
            self.worker.require_elevation()
        self.mouse.click(item[0], item[1])
        self._sleep(self.action_gap)

    def fail(self, message):
        """致命错误：打印一行并退出"""
        log.error(message)
        raise SystemExit(1)
