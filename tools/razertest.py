"""雷蛇多 PID 自检：插线（有线 PID）与 2.4G 接收器两条通道的取舍。

真机验证过：插线时接收器只回 0x04（未就绪），鼠标换成有线 PID 才答得上来。
这里用假 HID 复现三种现场，不碰真设备（真机验证见 tools/selftest.py）：

1. 只有接收器，且答得上        → ok，走接收器
2. 接收器 0x04 + 有线设备在答    → ok，落到有线通道（这就是「插线显示离线」的病根）
3. 只有接收器且 0x04           → sleep（不是 offline，等鼠标回来）
4. 一条通道都没有              → offline
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from btray import providers as providers_mod  # noqa: E402
from btray.config import DEVICES, DEFAULTS  # noqa: E402
from btray.providers import RazerProvider  # noqa: E402

fails: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if not cond:
        fails.append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))


def frame(status: int, level: int = 0, charging: int | None = None) -> bytes:
    buf = bytearray(91)
    buf[1] = status
    buf[2] = 0x1F
    buf[6] = 0x02
    buf[10] = charging if charging is not None else level
    crc = 0
    for idx in range(3, 89):
        crc ^= buf[idx]
    buf[89] = crc
    return bytes(buf)


class FakeHid:
    """path -> {(class, cmd): response}；没登记的返回空。"""

    table: dict[str, dict[tuple[int, int], bytes]] = {}
    opened: list[str] = []

    def __init__(self, path, tag):
        self.path = path

    def __enter__(self):
        FakeHid.opened.append(self.path)
        return self

    def __exit__(self, *exc):
        return False

    def query(self, report, cmd_class, cmd_id):
        return self.table.get(self.path, {}).get((cmd_class, cmd_id), b"")


def info(pid: int, iface: int = 0) -> dict:
    return {"product_id": pid, "interface_number": iface, "usage_page": 0x0001,
            "usage": 0x0002, "path": f"path-{pid:04X}"}


def run(devices: list[dict], table: dict) -> object:
    p = RazerProvider(DEVICES[1], dict(DEFAULTS))
    order = sorted(devices, key=lambda i: 0 if i["product_id"] == DEVICES[1]["pid"] else 1)
    FakeHid.table = table
    FakeHid.opened = []
    providers_mod.hid.enumerate = lambda vid, pid: (list(order) if pid == 0 else
                                                    [i for i in order if i["product_id"] == pid])
    providers_mod.ReadOnlyHid = FakeHid
    return p.poll()


def main() -> None:
    real_enumerate = providers_mod.hid.enumerate
    real_hid = providers_mod.ReadOnlyHid
    try:
        print("[1] 只有接收器")
        r = run([info(0x00B7)], {"path-00B7": {(0x07, 0x80): frame(0x02, level=0x9F),
                                              (0x07, 0x84): frame(0x02, charging=0x01)}})
        check("接收器独立工作", r.status == "ok" and r.percent == 62, f"{r.status} {r.percent}")
        check("充电状态取自 0x84", r.charging is True, f"charging={r.charging}")

        print("\n[2] 插线：接收器 0x04，有线设备在答")
        r = run([info(0x00B7), info(0x00B6)],
                {"path-00B7": {(0x07, 0x80): frame(0x04), (0x07, 0x84): frame(0x04)},
                 "path-00B6": {(0x07, 0x80): frame(0x02, level=0xA4),
                               (0x07, 0x84): frame(0x02, charging=0x01)}})
        check("落到有线通道读到电量", r.status == "ok" and r.percent == 64, f"{r.status} {r.percent}")
        check("有线模式也是充电中", r.charging is True, f"charging={r.charging}")
        check("先试接收器再试有线", FakeHid.opened == ["path-00B7", "path-00B6"], str(FakeHid.opened))

        print("\n[3] 只有接收器，鼠标不在（休眠/关机）")
        r = run([info(0x00B7)], {"path-00B7": {(0x07, 0x80): frame(0x04)}})
        check("按休眠处理并短间隔重试", r.status == "sleep", r.status)

        print("\n[4] 一条通道都没有")
        r = run([], {})
        check("按离线处理", r.status == "offline", r.status)

        print("\n[5] 有线设备不支持充电查询")
        r = run([info(0x00B6)], {"path-00B6": {(0x07, 0x80): frame(0x02, level=0xFF)}})
        check("读不到充电状态时为 None", r.status == "ok" and r.charging is None,
              f"{r.status} charging={r.charging}")
        check("255 换算成 100%", r.percent == 100, str(r.percent))

        print("\n[6] 空帧：状态成功但电量字节是 0")
        r = run([info(0x00B7)], {"path-00B7": {(0x07, 0x80): frame(0x02, level=0x00),
                                              (0x07, 0x84): frame(0x02, charging=0x01)}})
        check("0 不当成电量，判为未就绪", r.status == "sleep" and r.percent is None,
              f"{r.status} {r.percent}")
    finally:
        providers_mod.hid.enumerate = real_enumerate
        providers_mod.ReadOnlyHid = real_hid

    print("\n结果：" + ("全部通过" if not fails else f"{len(fails)} 项失败 -> {fails}"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
