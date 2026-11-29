"""电量采集服务：后台轮询、失败退避、状态广播。"""
from __future__ import annotations

import threading
import time

from .cache import seen
from .config import AUDIT, DEVICES
from .history import history
from .model import Reading
from .providers import build_providers

# 休眠 / 待探测状态的固定重试间隔（秒）
SLEEP_RETRY = 300

# 刚启动的这段时间里，还没读到过的设备催得勤一些（秒）：
# 开机自启时设备还在上电/枚举，键鼠也没被碰过，第一轮几乎必然失败。
# 如果直接按 5 分钟 / 30 分钟的节奏退避，用户开机后要盯着「上次读数」等很久。
WARMUP_SECONDS = 180
WARMUP_RETRY = 15
FIRST_POLL_DELAY = 2.5

# 一轮之间不可能掉这么多点（30 分钟最多掉几个点）。超了就复读一次确认，
# 是空帧/错帧就沿用旧值 —— 否则一次读错就会弹「电量 0%」的假警报。
DROP_SUSPECT = 40


class BatteryService:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._providers = build_providers(cfg)
        self._lock = threading.Lock()
        self._readings: dict[str, Reading] = {
            d["key"]: self._seed(d) for d in DEVICES
        }
        self._fails: dict[str, int] = {d["key"]: 0 for d in DEVICES}
        self._next_due: dict[str, float] = {d["key"]: 0.0 for d in DEVICES}
        self._seen_ok: set[str] = set()     # 本次运行里成功读到过电量的设备
        self._last_pct: dict[str, int] = {}  # 最近一次确认过的电量，用于识别突降
        self._last_seen: dict[str, float] = {}
        # 从缓存带入上次已知电量：开机第一轮最容易读到空帧，有旧值才能比对出异常
        for key, reading in self._readings.items():
            if reading.percent is not None and reading.seen_at > 0:
                self._last_pct[key] = int(reading.percent)
                self._last_seen[key] = reading.seen_at
        self._started_at: float = time.time()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_update: float = 0.0
        self.on_update = None  # 由 UI 注入

    # ---------- 对外 ----------
    @property
    def interval(self) -> int:
        return max(30, int(self.cfg.get("poll_interval") or 60))

    def snapshot(self) -> list[Reading]:
        with self._lock:
            return [self._readings[d["key"]] for d in DEVICES]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="battery-poll", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh_now(self) -> None:
        for key in self._next_due:
            self._next_due[key] = 0.0
        self._wake.set()

    def refresh_device(self, key: str) -> None:
        """只让某台设备立刻重读，其余保持原排程。"""
        if key in self._next_due:
            self._next_due[key] = 0.0
        self._wake.set()

    def set_interval(self, seconds: int) -> None:
        """改轮询间隔：已排到更远未来的设备提前到「现在」，立即按新节奏生效。"""
        self.cfg["poll_interval"] = max(30, int(seconds))
        now = time.time()
        for key, due in self._next_due.items():
            if due > now + self.interval:
                self._next_due[key] = now
        self._wake.set()


    # ---------- 内部 ----------
    @staticmethod
    def _seed(dev: dict) -> Reading:
        """启动时的初始读数：有缓存就先用上次读到的电量顶上。

        刚开机键鼠还在休眠、耳机没开机，一条也读不到；显示「上次读数 · N 小时前」
        比一片「离线」有用得多。charging 故意留空 —— 旧值不能当成现在还在充。
        """
        reading = Reading(key=dev["key"], name=dev["name"], short=dev["short"],
                          status="offline", detail="尚未读取",
                          charged_days=history.days_since(dev["key"]))
        cached = seen.get(dev["key"])
        if cached:
            reading.percent = cached["percent"]
            reading.seen_at = cached["ts"]
            reading.detail = "上次读数"
        return reading

    def _next_wait(self) -> float:
        """下一轮唤醒前要等多久：取最近到期设备的剩余时间，上限一个正常间隔。"""
        now = time.time()
        dues = [t - now for t in self._next_due.values() if t > now]
        if not dues:
            return float(self.interval)
        return max(1.0, min(float(self.interval), min(dues)))

    def _loop(self) -> None:
        # 开机自启时设备和 HID 栈都还在就位中，等两秒再读第一轮，
        # 免得第一轮必然失败、然后进退避节奏
        if self._stop.wait(FIRST_POLL_DELAY):
            return
        self.poll_once()
        while not self._stop.is_set():
            self._wake.wait(self._next_wait())
            self._wake.clear()
            if self._stop.is_set():
                break
            self.poll_once()

    def _next_delay(self, key: str, status: str, now: float) -> float:
        """这台设备下次隔多久再试。"""
        if status == "ok":
            return float(self.interval)
        # 预热期只针对「本次运行还没读到过」的设备：已经正常工作的按原节奏走
        if key not in self._seen_ok and now - self._started_at < WARMUP_SECONDS:
            return float(WARMUP_RETRY)
        if status in ("sleep", "pending", "offline"):
            # offline 也给 5 分钟：耳机没开机是常态，枚举一次几乎不花时间，
            # 开完机打开耳机不该等半小时才被认出来
            return float(SLEEP_RETRY)
        # 真异常才指数退避，最多 3 倍间隔，避免对故障设备反复开句柄
        factor = min(2 ** min(self._fails.get(key, 1) - 1, 2), 3)
        return float(self.interval * factor)

    def _poll_quiet(self, provider) -> Reading:
        """再读一次，异常一律折成 error，不影响主流程。"""
        try:
            return provider.poll()
        except Exception as exc:  # noqa: BLE001
            return Reading(key=provider.dev["key"], name=provider.dev["name"],
                           short=provider.dev["short"], status="error",
                           detail=str(exc)[:80])

    def _guard_drop(self, provider, reading: Reading) -> Reading:
        """设备不可能一轮掉 40 个点：多半是空帧/错帧，复读一次再定。"""
        key = provider.dev["key"]
        prev_pct = self._last_pct.get(key)
        if (reading.status != "ok" or reading.percent is None or prev_pct is None
                or prev_pct < 20 or reading.percent > prev_pct - DROP_SUSPECT):
            return reading

        again = self._poll_quiet(provider)
        if (again.status == "ok" and again.percent is not None
                and again.percent <= prev_pct - DROP_SUSPECT):
            return again      # 两次都这么低，认了

        AUDIT.write("NOTE", f"{key} 电量 {prev_pct}% -> {reading.percent}% 判为异常读数，沿用旧值")
        return Reading(key=key, name=provider.dev["name"], short=provider.dev["short"],
                       status="sleep", detail="读数异常，已忽略", percent=prev_pct,
                       seen_at=self._last_seen.get(key, 0.0),
                       charged_days=reading.charged_days)

    def poll_once(self) -> None:
        now = time.time()
        for provider in self._providers:
            key = provider.dev["key"]
            if self._next_due.get(key, 0) > now:
                continue
            reading = self._poll_quiet(provider)
            reading = self._guard_drop(provider, reading)

            if reading.status == "ok":
                self._fails[key] = 0
                self._seen_ok.add(key)
                self._last_pct[key] = reading.percent
                self._last_seen[key] = now
            elif reading.status in ("sleep", "pending", "offline"):
                # 休眠（键鼠睡着）、待探测（耳机没开机）、离线（接收器不在）
                # 都是「现在读不到」，不是故障，不能指数退避
                self._fails[key] = 0
            else:
                self._fails[key] = self._fails.get(key, 0) + 1
            self._next_due[key] = now + self._next_delay(key, reading.status, now)

            # 顺手记一笔充电日期，用于「N 天前充过」；同一天只落盘一次
            if reading.status == "ok" and reading.charging:
                history.note_charging(key)
            reading.charged_days = history.days_since(key)

            if reading.status == "ok":
                reading.seen_at = now
                seen.remember(key, reading.percent, reading.charging, now)

            with self._lock:
                prev = self._readings.get(key)
                # 休眠/离线时保留上次电量用于「上次 xx%」，但状态照实标注
                if reading.status != "ok" and prev is not None and prev.percent is not None:
                    reading.percent = prev.percent
                    reading.seen_at = prev.seen_at or prev.updated
                self._readings[key] = reading

            time.sleep(0.25)  # 设备之间错峰，避免同时打满 USB

        self.last_update = time.time()
        cb = self.on_update
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass
