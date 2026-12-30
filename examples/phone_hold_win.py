#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows-only: 按 0 发送 右Alt+空格 开始，挂机敲空格 结束（TeleFlow IVR 钩子专用）。

与 ``phone_ctrl_keys.py`` 的 tap 模式（Ctrl+D）不同，本脚本面向“热键开关”式
语音工具（豆包输入法）：

  * ``hold``    — 由 ``ivr_digit_hook["0"]`` 触发：按下右 Alt → 敲一次空格 →
                 抬起右 Alt。一次完整的 右Alt+Space 组合键，**不保持任何按键**
                 （热键开关式工具在 keydown 即触发，之后由工具自行维持状态）。
  * ``release`` — 由 ``on_hook_cmd`` 触发，仅当 ``last_digit == "0"``：敲一次
                 空格结束语音输入。无免责说明、不按 Enter。
  * ``cancel``  — 星/井（* / #）取消：敲空格结束 + ESC 取消录音。

注入保真度：右 Alt 的真实键盘事件是带扩展位的 E0 38（``KEYEVENTF_EXTENDEDKEY``
+ 扫描码 0x38）。裸 ``keybd_event(VK_RMENU, 0, 0, 0)`` 虽然会置位全局键状态
（GetAsyncKeyState 可见），但豆包的键盘钩子按扩展位/扫描码过滤时会忽略它——
手动敲有效、注入无效。因此统一走 ``SendInput`` 并携带真实扫描码，事件间隔
也放大到接近手速的 50–60ms。

状态文件 ``%TEMP%\\teleflow_hold.lock`` 用于去重：重复 hold 会跳过；release
即使无记录也会发送空格兜底。日志同步追加到 ``%TEMP%\\teleflow_hold.log``——
TeleFlow 的 ``SubprocessHookRunner`` 会吞掉子进程 stdout，该文件是唯一留存的
证据。

仅支持 Windows（``sys.platform == "win32"``），在其它平台直接退出 3。

Wiring 示例（写入 ``~/.config/teleflow/config.json`` 或通过设置界面）：

    {
      "ivr_digit_hook": {
        "0": "python \"C:\\\\path\\\\to\\\\examples\\\\phone_hold_win.py\" hold --call-id {call_id}"
      },
      "on_hook_cmd": "python \"C:\\\\path\\\\to\\\\examples\\\\phone_hold_win.py\" release --last-digit {last_digit} --call-id {call_id}",
      "off_hook_cmd": ""
    }

手动兜底（误触发时）::

    python examples/phone_hold_win.py release --last-digit 0
    del %TEMP%\\teleflow_hold.lock
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

if sys.platform != "win32":
    print("[phone_hold_win] 仅支持 Windows (win32)，当前平台: " + sys.platform, file=sys.stderr)
    raise SystemExit(3)

import ctypes  # noqa: E402  — 仅 Windows 分支

user32 = ctypes.windll.user32

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

VK_RMENU = 0xA5    # Right Alt（右 Alt）
VK_SPACE = 0x20    # Space
VK_ESCAPE = 0x1B   # ESC

SCAN_RMENU = 0x38  # 右 Alt 与左 Alt 同扫描码，靠扩展位区分
SCAN_SPACE = 0x39
SCAN_ESCAPE = 0x01

HOLD_MARK = Path(tempfile.gettempdir()) / "teleflow_hold.lock"
HOLD_LOG = Path(tempfile.gettempdir()) / "teleflow_hold.log"


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUTUNION(ctypes.Union):
    # 联合体必须以最大的成员（MOUSEINPUT）对齐，否则 sizeof(INPUT) 与
    # Windows 期望不一致，SendInput 校验 cbSize 失败并静默返回 0。
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


def _send_key(vk: int, scan: int, flags: int) -> None:
    """注入一个键盘事件；vk+scan 同时携带，钩子无论读哪个字段都拿到真值。"""
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _log(msg: str) -> None:
    """Print and append to a durable log: TeleFlow's hook runner captures
    and discards child stdout, so the file is the only surviving evidence."""
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with HOLD_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _tap(vk: int, scan: int, label: str, extended: bool = False) -> None:
    """注入一次完整的按键敲击（DOWN + 接近手速的间隔 + UP）。"""
    base = KEYEVENTF_EXTENDEDKEY if extended else 0
    _send_key(vk, scan, base)
    time.sleep(0.05)
    _send_key(vk, scan, base | KEYEVENTF_KEYUP)
    _log(f">>> {label} 已敲击")


def _hold() -> None:
    """发送一次 右Alt+空格 组合键：右Alt(带扩展位)↓ → 敲空格 → 右Alt↑。"""
    if HOLD_MARK.exists():
        _log(">>> 右Alt+空格 已发送过（hold 记录仍在），跳过重复 hold")
        return
    _send_key(VK_RMENU, SCAN_RMENU, KEYEVENTF_EXTENDEDKEY)
    time.sleep(0.06)
    alt_down = bool(user32.GetAsyncKeyState(VK_RMENU) & 0x8000)
    _send_key(VK_SPACE, SCAN_SPACE, 0)
    time.sleep(0.05)
    _send_key(VK_SPACE, SCAN_SPACE, KEYEVENTF_KEYUP)
    _log(">>> 空格 已敲击（右Alt 按住中）")
    time.sleep(0.05)
    _send_key(VK_RMENU, SCAN_RMENU, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)
    try:
        HOLD_MARK.write_text(str(time.time()), encoding="utf-8")
    except Exception:
        pass
    _log(f">>> 右Alt+空格 组合键已发送 (hold, 右Alt pressed={alt_down})")


def _release() -> None:
    """敲一次空格，结束语音输入。"""
    was_held = HOLD_MARK.exists()
    _tap(VK_SPACE, SCAN_SPACE, "空格")
    try:
        HOLD_MARK.unlink(missing_ok=True)
    except Exception:
        pass
    if was_held:
        _log(">>> 空格结束已发送 (release)")
    else:
        _log(">>> 空格结束已发送（无先前 hold 记录，兜底）")


def _release_cancel() -> None:
    """敲空格结束 + ESC（用于 * / # 取消录音，星=*、井=#）。"""
    was_held = HOLD_MARK.exists()
    _tap(VK_SPACE, SCAN_SPACE, "空格")
    time.sleep(0.15)
    _tap(VK_ESCAPE, SCAN_ESCAPE, "ESC（取消录音）")
    try:
        HOLD_MARK.unlink(missing_ok=True)
    except Exception:
        pass
    if was_held:
        _log(">>> 取消：空格+ESC 已发送 (cancel)")
    else:
        _log(">>> 取消：空格+ESC 已发送（无先前 hold 记录，兜底）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Windows-only: 按 0 发 右Alt+空格 开始，挂机敲空格 结束（星=*、井=# 取消）"
    )
    parser.add_argument(
        "action",
        choices=["hold", "release", "cancel"],
        help="hold=按 0 后发右Alt+空格；release=挂机敲空格结束；cancel=敲空格+ESC 取消",
    )
    parser.add_argument("--call-id", default="", help="可选 call_id，仅用于日志")
    parser.add_argument(
        "--last-digit",
        default="",
        help="release 时 TeleFlow 传入的最后 IVR 按键，仅 0 才结束",
    )
    args = parser.parse_args(argv)

    tag = f" call_id={args.call_id}" if args.call_id else ""
    _log(f"动作 {args.action}{tag}")

    if args.action == "hold":
        _hold()
    elif args.action == "cancel":
        _release_cancel()
    elif args.action == "release":
        if args.last_digit in ("#", "*"):
            _log(f"释放: last_digit={args.last_digit!r} 取消标记")
            _release_cancel()
            return 0
        if args.last_digit != "0":
            _log(f"释放: last_digit={args.last_digit!r} != 0，跳过")
            return 0
        _release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
