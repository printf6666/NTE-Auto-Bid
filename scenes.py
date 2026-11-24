# -*- coding: utf-8 -*-
"""场景流程：启动 → 竞拍回合 → 结算 → 循环下一局

阶段状态机（state.phase）：
  boot      脚本启动，等待 startup_wait 后点开始匹配（首局不购买道具）
  awaiting  等 OCR 识别到「竞拍第N回合」（超时重试点开始匹配，超过次数致命退出）
  playing   竞拍中：检测跳过（结算）与回合变化，回合变化触发当回合动作
  cooldown  结算完成，等待 cooldown_wait 后购买道具（第2局起）→ 开始匹配

结算时先 OCR 检查「出售」按钮（regions.sell_check）：识别不到=他人拍下，直接退出；
识别到=本局拍下，按最终估价决定是否点红键，再两下出售并退出。

worker 不为空时（GUI 运行）：除日志外还会上报阶段/回合/结算进度，并在动作前插入
可中断的暂停点。

mode：normal 普通模式 | giant 巨物模式（第2回合用特殊鉴定仪器再读一次估价，
>800万则本局切换高价公式）| supreme 至尊模式（第2回合用九格均价仪器，坐标同超级
鉴定仪器，用后等 avg_wait 秒在 regions.avg_check 读九格均价，严格>30万则本局切换
高价公式；第3回合用至尊鉴定仪器，坐标同特殊鉴定仪器）。

出价序列：点 actions.出价 打开出价面板 → 面板内立即 OCR 读估价（仅第1/3/5回合，
巨物模式第2回合用特殊仪器后同样要读）→ 算价 → 点数字/数字万 → 点确认出价
（>200万再点「出价过高继续」）。

出价口径（config.bid）：
  估价 ≤ low_base（默认30万）或完全读不出来 → low_base + 每轮 randint(1,5) 万累计
  估价 > low_base                            → 估价 × multiplier + 同一份累计加价
  估价 > 800万                               → 本局切高价公式（high_base + 每回合随机加价）
累计加价两种口径共用，保证回合间出价单调递增。
"""
import logging
import os
import random
import re
import sys
import time

import bid as bid_mod

log = logging.getLogger("yihuan")

_ROUND_RE = re.compile(r"第\s*([0-9])")
_ESTIMATE_RE = re.compile(r"[^0-9]")
# 九格/二格均价句子：容忍「为」被 OCR 认错，只认「价值」后紧邻的数字串
_AVG_VALUE_RE = re.compile(r"价值[^0-9]{0,3}([0-9,，。]+)")


def parse_round(text):
    """从「竞拍第N回合」提取回合数，容忍 OCR 断字/多字"""
    match = _ROUND_RE.search(text or "")
    return int(match.group(1)) if match else None


def parse_estimate(text):
    """估价区域文本 → 整数（去除千分位逗号等非数字字符）"""
    digits = _ESTIMATE_RE.sub("", text or "")
    if not digits or len(digits) > 9:
        return None
    return int(digits)


def parse_avg_value(text):
    """从均价句子提取数值：定位「价值为」再取其后数字，避免区域里
    邻居卡片（如「随机展示6件藏品」）的数字混入计算。"""
    match = _AVG_VALUE_RE.search(text or "")
    if not match:
        return None
    digits = _ESTIMATE_RE.sub("", match.group(1))
    if not digits or len(digits) > 9:
        return None
    return int(digits)


class Flow:
    def __init__(self, config, state, ocr, runner, capturer, control=None, worker=None,
                 mode="normal"):
        self.config = config
        self.state = state
        self.ocr = ocr
        self.runner = runner
        self.capturer = capturer
        self.control = control
        self.worker = worker
        self.mode = mode or "normal"
        self.regions = config["regions"]
        self.actions = config["actions"]
        self.loop = config["loop"]
        self.bid_config = config["bid"]

    # ---------- 暂停点与进度上报 ----------
    def checkpoint(self):
        if self.worker is not None:
            self.worker.check_interrupt()

    def report(self, method, *args):
        if self.worker is not None:
            getattr(self.worker, method)(*args)

    def notify_phase(self):
        if self.worker is not None:
            if self.control is not None:
                self.control.drain()  # 丢弃过期的停止/继续命令，避免误触发
            self.worker.on_phase(self.state.phase, self.state)

    # ---------- OCR 辅助 ----------
    def read_round(self):
        return self.ocr.read(self.capturer.grab_region(self.regions["round"]))

    def skip_appeared(self):
        return "跳过" in self.ocr.read(self.capturer.grab_region(self.regions["skip"]))

    def sell_appeared(self):
        """结算画面检查「出售」二字：识别到=本局拍下，识别不到=他人拍下

        默认只查 1 次（sell_check_times），点完跳过等 1 秒就读，没拍到马上退出；
        若出现把拍下误判成他人拍下的情况，把 config 里 sell_check_times 调大即可。
        """
        region = self.regions.get("sell_check")
        if not region:
            self.runner.fail("config.regions.sell_check 坐标缺失")
        times = int(self.loop.get("sell_check_times", 1))
        delay = float(self.loop.get("sell_check_delay", 1.0))
        for attempt in range(1, times + 1):
            self.checkpoint()
            text = self.ocr.read(self.capturer.grab_region(region))
            if "出售" in text:
                log.info("[结算] 识别到「出售」%r（第 %d/%d 次）→ 本局拍下", text, attempt, times)
                return True
            log.info("[结算] 未识别到「出售」%r（第 %d/%d 次）", text, attempt, times)
            if attempt < times:
                if self.runner.dry_run:
                    continue
                if self.worker is not None:
                    self.worker.sleep(delay)
                else:
                    time.sleep(delay)
        return False

    def read_number(self, region, label, changed_from=None, force_upscale=False,
                    save_miss=None, parser=parse_estimate):
        """识别区域文本并解析为整数（带重试），label 用于日志。

        changed_from 非空时：读到与该值相同的结果视为画面尚未变化（第3回合角色
        技能会变更估价），继续重试直到值不同；重试用尽返回最后读到的值（回退）。
        force_upscale：无视高度阈值强制放大（小字区域识别不稳时用）。
        save_miss：全部失败后把最后一张截图存到 logs/ 供排查（传文件名前缀）。
        parser：文本 → 数值的解析函数（均价区域用 parse_avg_value 容忍干扰文本）。
        """
        times = int(self.loop.get("estimate_retry_times", 5))
        delay = float(self.loop.get("estimate_retry_delay", 1.0))
        last = None
        last_image = None
        for attempt in range(1, times + 1):
            self.checkpoint()
            image = self.capturer.grab_region(region)
            text = self.ocr.read(image, force_upscale=force_upscale)
            value = parser(text)
            if value is not None:
                if changed_from is None or value != changed_from:
                    log.info("[%s] 识别 %r → %d（第 %d/%d 次）", label, text, value, attempt, times)
                    return value
                last = value
                log.info("[%s] 识别 %r → %d 与上回合相同，等变化后重读（第 %d/%d 次）",
                         label, text, value, attempt, times)
            else:
                log.info("[%s] 识别失败 %r（第 %d/%d 次）", label, text, attempt, times)
            last_image = image
            if attempt < times:
                if self.runner.dry_run:
                    continue
                if self.worker is not None:
                    self.worker.sleep(delay)
                else:
                    time.sleep(delay)
        if changed_from is not None and last is not None:
            log.info("[%s] 未见估价变化，按最后读数 %d 继续", label, last)
        if save_miss and last_image is not None:
            self._save_miss_image(save_miss, last_image)
        return last

    def _save_miss_image(self, name, image):
        """识别失败时把识别框截图存到 logs/。cv2.imwrite 在 Windows 上写不了
        含中文的路径（静默失败返回 False），必须 imencode 后用 numpy tofile 落盘。"""
        try:
            import cv2
            directory = self._log_dir()
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, f"{name}_{time.strftime('%H%M%S')}.png")
            ok, encoded = cv2.imencode(".png", image)
            if ok and encoded.tofile(str(path)):
                log.info("[%s] 已保存失败截图：%s", name, path)
            else:
                log.info("[%s] 失败截图写入磁盘失败", name)
        except Exception as error:  # noqa: BLE001
            log.info("[%s] 保存失败截图出错：%s", name, error)

    @staticmethod
    def _log_dir():
        """logs 目录：源码运行在脚本目录，打包运行在 exe 目录（与 log_store 一致）"""
        if getattr(sys, "frozen", False):
            base = os.path.dirname(sys.executable)
        else:
            base = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(base, "logs")

    def read_estimate(self):
        return self.read_number(self.regions["estimate"], "估价")

    # ---------- 主入口 ----------
    def tick(self):
        """每轮驱动一次状态机；各阶段按需截取所需识别框（冷却期零截图）"""
        phase = self.state.phase
        if phase == "boot":
            self.on_boot()
        elif phase == "awaiting":
            self.on_awaiting()
        elif phase == "playing":
            self.on_playing()
        elif phase == "cooldown":
            self.on_cooldown()

    # ---------- 启动 ----------
    def on_boot(self):
        wait = float(self.loop.get("startup_wait", 10.0))
        log.info("[启动] 等待 %.0f 秒后点开始匹配（首局不购买道具）", wait)
        self.runner.wait(wait, "启动")
        self.checkpoint()
        self.start_match()
        self.state.phase = "awaiting"
        self.state.match_started_at = time.time()
        self.notify_phase()

    def start_match(self):
        steps = self.actions.get("开始匹配")
        if not steps:
            self.runner.fail("config.actions.开始匹配 坐标缺失")
        self.runner.run("开始匹配", steps)

    # ---------- 等待进入竞拍 ----------
    def on_awaiting(self):
        state = self.state
        timeout = float(self.loop.get("auction_entry_timeout", 120.0))
        if state.match_started_at and time.time() - state.match_started_at > timeout:
            state.entry_failures += 1
            max_retries = int(self.loop.get("auction_entry_retries", 3))
            if state.entry_failures > max_retries:
                self.runner.fail(f"开始匹配后 {timeout:.0f} 秒未识别到竞拍回合，重试 {max_retries} 次仍失败")
            log.info("[等待竞拍] 超时，重试点开始匹配（%d/%d）", state.entry_failures, max_retries)
            self.checkpoint()
            self.start_match()
            state.match_started_at = time.time()
            return
        round_number = parse_round(self.read_round())
        if round_number is None:
            return
        state.phase = "playing"
        if round_number != 1:
            log.info("[竞拍] 未识别到第1回合，从第 %d 回合开始处理", round_number)
        self.notify_phase()
        self.handle_round(round_number)

    # ---------- 竞拍中 ----------
    def on_playing(self):
        state = self.state
        if state.current_round is not None and self.skip_appeared():
            self.settlement()
            return
        round_number = parse_round(self.read_round())
        if round_number is None:
            return
        current = state.current_round
        if current is None:
            self.handle_round(round_number)
            return
        if round_number == current:
            return
        if round_number < current:
            return  # 回合文本回退：忽略（疑似误识别）
        if round_number > current + 1:
            log.info("[竞拍] 回合跳变 %d → %d，中间回合已跳过", current, round_number)
        self.handle_round(round_number)

    # ---------- 回合动作 ----------
    def handle_round(self, round_number):
        state = self.state
        state.current_round = round_number
        self.report("on_round", round_number, state)
        wait = float(self.loop.get("round_wait", 10.0))
        log.info("[回合] 第 %d 回合开始，等待 %.0f 秒", round_number, wait)
        self.runner.wait(wait, f"第{round_number}回合")
        self.checkpoint()
        if self.skip_appeared():  # 等待期间有人秒掉
            self.settlement()
            return
        # 使用超级鉴定仪器（第一回合；若漏识别第1回合则在首个识别到的回合补用）
        if not state.instrument_used:
            steps = self.actions.get("使用仪器")
            if not steps:
                self.runner.fail("config.actions.使用仪器 坐标缺失")
            log.info("[回合] 使用超级鉴定仪器")
            self.runner.run("使用仪器", steps)
            state.instrument_used = True
            self.runner.wait(float(self.loop.get("item_wait", 10.0)), "使用仪器后")
            self.checkpoint()
            if self.skip_appeared():
                self.settlement()
                return
        # 模式专属回合动作（巨物/至尊的第2/3回合道具与检查）；返回 False 表示已进结算
        if not self.apply_mode_round(round_number):
            return
        # 点出价按钮打开面板 → 面板内读估价 → 输数字 → 确认出价
        self.submit_bid(round_number)

    # ---------- 模式专属回合动作 ----------
    def apply_mode_round(self, round_number):
        """模式专属回合动作；返回 False 表示本局已进结算"""
        if self.mode == "giant" and round_number == 2:
            return self._giant_round(round_number)
        if self.mode == "supreme" and round_number in (2, 3):
            return self._supreme_round(round_number)
        return True

    def _use_item(self, action_key, label, wait_key, wait_default):
        steps = self.actions.get(action_key)
        if not steps:
            self.runner.fail(f"config.actions.{action_key} 坐标缺失")
        log.info("[回合] %s", label)
        self.runner.run(label, steps)
        self.runner.wait(float(self.loop.get(wait_key, wait_default)), f"{label}后")
        self.checkpoint()

    def _skip_or_alive(self):
        """有人秒掉则进结算并返回 False"""
        if self.skip_appeared():
            self.settlement()
            return False
        return True

    def _giant_round(self, round_number):
        """巨物：第2回合用特殊鉴定仪器展示所占格数最多的藏品。

        展示后的新估价在出价面板打开时统一读取（_should_read_estimate 已含本回合）。
        """
        self._use_item("使用特殊仪器", "巨物模式：使用特殊鉴定仪器", "item_wait", 10.0)
        return self._skip_or_alive()

    def _avg_price_round(self, round_number, action_key, label, price_label):
        """均价类仪器回合（坐标同超级鉴定仪器）：用后等 avg_wait 秒读 avg_check 均价，
        严格大于 avg_switch_threshold 则本局切换高价公式；均价不写入 state.estimate"""
        self._use_item(action_key, label, "avg_wait", 4.0)
        if not self._skip_or_alive():
            return False
        region = self.regions.get("avg_check")
        if not region:
            self.runner.fail("config.regions.avg_check 坐标缺失")
        value = self.read_number(region, price_label, force_upscale=True,
                                 save_miss="九格均价", parser=parse_avg_value)
        if value is None:
            log.info("[%s] %s识别失败，保持常规公式", label, price_label)
            return True
        threshold = int(self.bid_config.get("avg_switch_threshold", 300000))
        if value > threshold and self.state.high_i is None:
            self.state.high_i = round_number
            log.info("[高价] 第 %d 回合%s %d > %d，高价公式本局永久生效",
                     round_number, price_label, value, threshold)
        else:
            log.info("[%s] %s %d ≤ %d，保持常规公式", label, price_label, value, threshold)
        return True

    def _supreme_round(self, round_number):
        """至尊：第2回合九格均价仪器（坐标同超级鉴定仪器），第3回合至尊鉴定仪器（坐标同特殊鉴定仪器）"""
        if round_number == 2:
            return self._avg_price_round(round_number, "使用仪器",
                                         "至尊模式：使用九格均价仪器", "九格均价")
        self._use_item("使用特殊仪器", "至尊模式：使用至尊鉴定仪器", "item_wait", 10.0)
        return self._skip_or_alive()

    def compute_bid(self, round_number):
        state = self.state
        if state.high_i is not None:
            # 高价公式：每回合随机加 high_step_min~max 万并累计，保证回合间涨幅恰在区间内；
            # 漏识别的回合按步数差额补抽（与旧固定步长的跳变行为一致）
            lo_wan = int(self.bid_config.get("high_step_min", 4620000)) // 10000
            hi_wan = max(lo_wan, int(self.bid_config.get("high_step_max", 4970000)) // 10000)
            steps = max(0, round_number - state.high_i - state.high_draws)
            step_wan = sum(random.randint(lo_wan, hi_wan) for _ in range(steps))
            state.high_draws += steps
            state.high_bonus += step_wan * 10000
            log.info("[高价] 第 %d 回合随机加价 %d 万，累计加价 %d 万（基准 %d 万）",
                     round_number, step_wan, state.high_bonus // 10000,
                     int(self.bid_config.get("high_base", 8890000)) // 10000)
            return bid_mod.compute_bid(round_number, None, state.high_i, self.bid_config,
                                       high_bonus=state.high_bonus)
        estimate = state.estimate
        if estimate is None:
            fake = int(self.bid_config.get("fake_estimate", 0) or 0)
            if fake > 0:
                log.info("[出价] 估价缺失，使用 fake_estimate=%d 验证公式", fake)
                estimate = fake
        # 每轮随机加价 bonus_wan_min~max 万并累计（防止固定加价被看穿）；
        # 低价分支与乘倍数分支共用同一份累计值，保证回合间出价单调递增
        lo = int(self.bid_config.get("bonus_wan_min", 1))
        hi = int(self.bid_config.get("bonus_wan_max", 5))
        increment = random.randint(lo, hi) * 10000
        state.bid_bonus += increment
        # 估价过低或读不出来：以 low_base（默认 30 万）为基数继续加价，
        # 不乘倍数——低价藏品乘 1.1 只有十几万，容易被对手随手压过
        low_base = int(self.bid_config.get("low_base", 300000) or 0)
        if low_base > 0 and (estimate is None or estimate <= low_base):
            value = int(bid_mod.ceil_to_wan(low_base + state.bid_bonus))
            log.info("[出价] 第 %d 回合估价%s，按低价基数 %d 万 + 本轮 %d 万（累计 %d 万）= %d",
                     round_number,
                     "读不出" if estimate is None else " %d 过低" % estimate,
                     low_base // 10000, increment // 10000,
                     state.bid_bonus // 10000, value)
            return value
        if estimate is None:
            log.info("[出价] 第 %d 回合无估价且低价基数已关闭（low_base=0），本回合不出价",
                     round_number)
            return None
        log.info("[出价] 第 %d 回合估价 %d，本轮随机加价 %d 万，累计加价 %d 万",
                 round_number, estimate, increment // 10000, state.bid_bonus // 10000)
        return bid_mod.compute_bid(round_number, estimate, None, self.bid_config,
                                   bonus=state.bid_bonus)

    def _should_read_estimate(self, round_number):
        """哪些回合要在出价面板打开后读估价。

        估价只在第 1/3/5 回合变化（第3回合角色技能换藏品）；
        巨物模式第2回合用特殊仪器展示后估价也会变，同样要读。
        """
        if round_number in (1, 3, 5):
            return True
        return self.mode == "giant" and round_number == 2

    def read_estimate_in_panel(self, round_number):
        """出价面板打开后立即读估价，> 800 万则本局切换高价公式。

        第3回合角色技能展示八件藏品、估价必定变化：读到与上回合相同的值视为
        技能未生效，间隔重读直到值变化（重试间隔即等待时间）。
        识别失败时沿用上回合估价——面板已经打开，不能当没这回事；
        连上回合估价都没有（只可能是第 1 回合）时保持 None，由 compute_bid
        按 bid.low_base（默认 30 万）加价出价，不会空过。
        """
        state = self.state
        changed_from = state.estimate if (round_number == 3 and state.estimate is not None) else None
        value = self.read_number(self.regions["estimate"], "估价", changed_from=changed_from)
        if value is None:
            if state.estimate is not None:
                log.info("[估价] 第 %d 回合识别失败，沿用上回合估价 %d", round_number, state.estimate)
            else:
                log.info("[估价] 第 %d 回合识别失败且没有上回合估价，按低价基数出价", round_number)
            return
        state.estimate = value
        if value > bid_mod.HIGH_THRESHOLD and state.high_i is None:
            state.high_i = round_number
            log.info("[高价] 第 %d 回合估价 %d > %d，高价公式本局永久生效",
                     round_number, value, bid_mod.HIGH_THRESHOLD)

    def submit_bid(self, round_number):
        """点出价按钮 → 面板内读估价 → 输数字 → 确认出价（>200万再点继续）"""
        state = self.state
        open_steps = list(self.actions.get("出价") or [])
        if not open_steps:
            self.runner.fail("config.actions.出价 坐标缺失")
        log.info("[出价] 第 %d 回合点击出价按钮，打开出价面板", round_number)
        self.runner.run(f"第{round_number}回合打开出价", open_steps)
        self.checkpoint()
        if self._should_read_estimate(round_number):
            self.read_estimate_in_panel(round_number)
        self.checkpoint()
        bid_value = self.compute_bid(round_number)
        if bid_value is None:
            log.info("[出价] 第 %d 回合无有效估价，本回合不出价（面板已打开，下回合重新点）",
                     round_number)
            return
        self.report("on_bid", round_number, bid_value, state)
        digits = bid_mod.bid_digits(bid_value)
        log.info("[出价] 第 %d 回合 出价 %d → 输入 %s 万", round_number, bid_value, digits)
        steps = []
        for digit in digits:
            group = self.actions.get(f"数字{digit}")
            if not group:
                self.runner.fail(f"config.actions.数字{digit} 坐标缺失")
            steps.extend(group)
        if not self.actions.get("数字万"):
            self.runner.fail("config.actions.数字万 坐标缺失")
        steps.extend(self.actions["数字万"])
        if not self.actions.get("确认出价"):
            self.runner.fail("config.actions.确认出价 坐标缺失")
        steps.extend(self.actions["确认出价"])
        # 出价超过阈值（不含等于）时游戏弹「本次出价过高是否继续」二次确认
        threshold = bid_mod.CONFIRM_POPUP_THRESHOLD
        if bid_value > threshold:
            popup_steps = self.actions.get("出价过高继续")
            if not popup_steps:
                self.runner.fail("config.actions.出价过高继续 坐标缺失")
            log.info("[出价] %d > %d，弹二次确认，点继续", bid_value, threshold)
            steps.extend(popup_steps)
        self.runner.run(f"第{round_number}回合出价", steps)

    # ---------- 结算 ----------
    def settlement(self):
        state = self.state
        sell_wait = float(self.loop.get("sell_wait", 2.0))
        log.info("[结算] 竞拍结束（第 %d 局）", state.cycle)
        self.checkpoint()
        skip_steps = list(self.actions.get("跳过") or [])
        if not skip_steps:
            self.runner.fail("config.actions.跳过 坐标缺失")
        # 动作自带 1 秒等待：点完跳过等 1 秒即检查，没拍到马上退出
        self.runner.run("结算-跳过", skip_steps)
        self.checkpoint()
        # 结算画面检查「出售」按钮：识别到=本局拍下，识别不到=他人拍下
        won = self.sell_appeared()
        self.report("on_settle", won, state)
        if not won:
            # 他人拍下：本局没有可出售的藏品，直接退出
            log.info("[结算] 本局他人拍下，直接退出")
            exit_steps = self.actions.get("退出")
            if not exit_steps:
                self.runner.fail("config.actions.退出 坐标缺失")
            self.runner.run("结算-他人拍下", exit_steps)
            self._enter_cooldown()
            return
        # 本局拍下：结算画面读最终估价（文本框位置/格式与回合中相同）
        threshold = int(self.bid_config.get("sell_red_threshold", 5120000))
        final_estimate = self.read_estimate()
        if final_estimate is not None:
            over_threshold = final_estimate > threshold
            log.info("[结算] 最终估价 %d，红键阈值 %d → %s",
                     final_estimate, threshold, "不点红键" if over_threshold else "点红键")
        else:
            # OCR 失败回退：用本局最近一次估价判断
            fallback = state.estimate
            over_threshold = (fallback is not None and fallback > threshold) or state.high_i is not None
            log.info("[结算] 最终估价识别失败，回退估价=%s high_i=%s → %s",
                     fallback, state.high_i, "不点红键" if over_threshold else "点红键")
        steps = []
        if not over_threshold:
            # 最终估价≤红键阈值：出售前先点红色按键(2448,1156)
            red_steps = self.actions.get("出售红色按键")
            if not red_steps:
                self.runner.fail("config.actions.出售红色按键 坐标缺失")
            steps.extend(red_steps)
        # 两种情况都点两下出售：第一下触发出售，隔 sell_wait 第二下关闭出售后的「按任意键继续」弹窗
        sell_steps = self.actions.get("一键出售")
        if not sell_steps:
            self.runner.fail("config.actions.一键出售 坐标缺失")
        steps.extend(sell_steps)
        steps.append({"wait": sell_wait})
        sell_pos = [s for s in sell_steps if isinstance(s, list)]
        if not sell_pos:
            self.runner.fail("config.actions.一键出售 坐标缺失")
        steps.append(list(sell_pos[0]))
        steps.append({"wait": 0.5})
        exit_steps = self.actions.get("退出")
        if not exit_steps:
            self.runner.fail("config.actions.退出 坐标缺失")
        steps.extend(exit_steps)
        self.runner.run("结算-出售", steps)
        self._enter_cooldown()

    def _enter_cooldown(self):
        state = self.state
        state.reset_game()
        state.cycle += 1
        cooldown_wait = float(self.loop.get("cooldown_wait", 10.0))
        state.phase = "cooldown"
        state.cooldown_until = time.time() + cooldown_wait
        log.info("[结算] 完成，等待 %.0f 秒后进入下一局", cooldown_wait)
        self.notify_phase()

    def on_cooldown(self):
        if time.time() < self.state.cooldown_until:
            return
        self.checkpoint()
        # 第2局起每局先补道具（首局在 boot 阶段直接匹配）
        buy_steps = self.actions.get("购买道具")
        if not buy_steps:
            self.runner.fail("config.actions.购买道具 坐标缺失")
        log.info("[主界面] 购买道具")
        self.runner.run("购买道具", buy_steps)
        self.checkpoint()
        self.state.entry_failures = 0
        self.start_match()
        self.state.phase = "awaiting"
        self.state.match_started_at = time.time()
        self.notify_phase()
