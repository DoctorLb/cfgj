# -*- coding: utf-8 -*-
r"""CF 回放截图工具：游戏中播放回放时，每 N 秒（默认 2 秒）保存一张游戏画面到 assets/。

说明：
    CF 的 .cfn 回放文件是加密的按键/事件日志（不是视频），无法离线抽帧，
    只能让游戏客户端播放回放，再由本工具定时截取游戏窗口画面。

用法（游戏已启动、准备播放回放时运行）：

    C:\Users\libo\AppData\Local\CFMacro\runtime\python.exe capture_replay.py

常用参数：
    --interval 2       截图间隔（秒），默认 2
    --out assets       输出目录（相对本脚本所在目录），默认 assets
    --duration 0       自动停止时长（秒），0 表示一直截到手动停止
    --delay 3          启动后延迟几秒开始截图，留出切换到游戏的时间
    --region x,y,w,h   手动指定截图区域（默认自动定位 crossfire.exe 客户区）
    --start-key f8     开始方式：f8 = 按 F8 后开始；none = 窗口出现立即开始

开始与停止：进入回放并点播放后按 F8 开始截图；按 F9 停止，也可以 Ctrl+C 结束。
若希望游戏窗口一出现就自动开始（不按 F8），加参数 --start-key none。
截图命名：shot_<启动时间>_<序号>_t<已过秒数>.png，例如
    shot_20261126-211830_0001_t0000.0s.png
    shot_20261126-211830_0002_t0002.0s.png

注意：若截图全黑，说明游戏为独占全屏，请在游戏设置里切换为窗口化/无边框后再截。
"""

import argparse
import ctypes
import ctypes.wintypes
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

GAME_PROCESS = "crossfire.exe"
SCRIPT_DIR = Path(__file__).resolve().parent


class _WinRect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _enable_dpi_awareness():
    """按物理像素取窗口坐标，避免缩放后截图区域错位。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _process_image_name(pid):
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = ctypes.wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def find_game_window():
    """返回游戏主窗口句柄，找不到返回 None。优先可见、客户区最大的窗口。"""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    candidates = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _process_image_name(pid.value).lower() != GAME_PROCESS:
            return True
        rect = _WinRect()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width <= 0 or height <= 0:
            return True
        score = width * height
        if user32.IsIconic(hwnd):
            score *= 0.5
        candidates.append((score, hwnd))
        return True

    user32.EnumWindows(callback, 0)
    if candidates:
        return max(candidates)[1]
    return None


def game_client_rect():
    """返回游戏客户区 (left, top, width, height)；窗口不存在或已最小化时返回 None。"""
    hwnd = find_game_window()
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        return None
    rect = _WinRect()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return None
    origin = _WinPoint(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return None
    return (origin.x, origin.y, width, height)


def _parse_region(text):
    try:
        values = [int(v) for v in text.replace("，", ",").split(",")]
    except ValueError:
        values = []
    if len(values) != 4 or values[2] <= 0 or values[3] <= 0:
        raise argparse.ArgumentTypeError("region 格式应为 x,y,w,h，例如 0,0,1280,720")
    return tuple(values)


def _start_stop_hotkey(stop_event, start_event):
    """F8 开始截图、F9 停止；未安装 pynput 时退化为 Ctrl+C。"""
    try:
        from pynput import keyboard
    except Exception:
        print("提示：未安装 pynput，无法使用 F8/F9，请使用 Ctrl+C。")
        return None

    def on_press(key):
        if key == keyboard.Key.f8:
            start_event.set()
        elif key == keyboard.Key.f9:
            stop_event.set()
            return False

    listener = keyboard.Listener(on_press=on_press)
    listener.daemon = True
    listener.start()
    return listener


def _grab(rect):
    from PIL import ImageGrab
    left, top, width, height = rect
    return ImageGrab.grab(bbox=(left, top, left + width, top + height),
                          all_screens=True)


def _wait(stop_event, seconds):
    """可被停止事件打断的等待。"""
    end = time.monotonic() + seconds
    while not stop_event.is_set():
        remain = end - time.monotonic()
        if remain <= 0:
            return
        stop_event.wait(min(remain, 0.2))


def main():
    parser = argparse.ArgumentParser(
        description="CF 回放截图：游戏播放回放时每隔 N 秒截取一张游戏画面")
    parser.add_argument("--interval", type=float, default=2.0,
                        help="截图间隔（秒），默认 2")
    parser.add_argument("--out", default="assets",
                        help="输出目录（相对本脚本目录），默认 assets")
    parser.add_argument("--duration", type=float, default=0,
                        help="自动停止时长（秒），0 = 一直截到手动停止")
    parser.add_argument("--delay", type=float, default=3.0,
                        help="开始前延迟（秒），默认 3，方便切回游戏")
    parser.add_argument("--region", type=_parse_region, default=None,
                        help="手动截图区域 x,y,w,h；默认自动定位游戏客户区")
    parser.add_argument("--start-key", choices=("f8", "none"), default="f8",
                        help="f8 = 按 F8 后开始截图（默认，避免截到大厅）；"
                             "none = 游戏窗口一出现就立即开始")
    args = parser.parse_args()

    if args.interval < 0.2:
        parser.error("--interval 不能小于 0.2 秒")

    _enable_dpi_awareness()

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = SCRIPT_DIR / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    stop_event = threading.Event()
    start_event = threading.Event()
    if args.start_key == "none":
        start_event.set()
    _start_stop_hotkey(stop_event, start_event)

    run_stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    print(f"输出目录：{out_dir}")
    print(f"截图间隔：{args.interval:g} 秒；开始：F8；停止：F9 或 Ctrl+C")
    if start_event.is_set():
        print("已设置为游戏窗口出现后立即开始截图。")
    if args.delay > 0:
        print(f"{args.delay:g} 秒后开始监听，请切换到游戏并准备播放回放……")
        _wait(stop_event, args.delay)

    duration_start = time.monotonic()
    saved = 0
    warned_black = False
    warned_wait = 0.0
    warned_start = False
    last_shot = None
    capturing = False
    start = None
    next_at = None

    try:
        while not stop_event.is_set():
            if args.duration > 0 and time.monotonic() - duration_start >= args.duration:
                break

            if not capturing:
                if start_event.is_set():
                    capturing = True
                    start = time.monotonic()
                    next_at = start
                    print("开始截图……按 F9 停止。")
                else:
                    if not warned_start and game_client_rect() is not None:
                        warned_start = True
                        print("已找到游戏窗口。进入回放并点播放，然后按 F8 开始截图。")
                    stop_event.wait(0.2)
                    continue

            now = time.monotonic()
            if now < next_at:
                stop_event.wait(min(next_at - now, 0.2))
                continue

            rect = args.region or game_client_rect()
            if rect is None:
                if time.monotonic() - warned_wait >= 10.0:
                    print("未找到游戏窗口（crossfire.exe），等待中……（F9 或 Ctrl+C 退出）")
                    warned_wait = time.monotonic()
                stop_event.wait(0.5)
                continue

            try:
                image = _grab(rect)
            except Exception as exc:
                print(f"截图失败：{exc}")
                stop_event.wait(0.5)
                next_at = time.monotonic() + args.interval
                continue

            saved += 1
            elapsed = time.monotonic() - start
            name = f"shot_{run_stamp}_{saved:04d}_t{elapsed:06.1f}s.png"
            path = out_dir / name
            image.save(path, "PNG")
            last_shot = path
            print(f"[{saved:04d}] 已保存 {name}  ({rect[2]}x{rect[3]})")

            if not warned_black:
                try:
                    from PIL import ImageStat
                    if ImageStat.Stat(image.convert("L")).mean < 3:
                        warned_black = True
                        print("警告：截图画面接近全黑。若游戏为独占全屏，"
                              "请切换到窗口化/无边框模式后重试。")
                except Exception:
                    pass

            next_at += args.interval
            if next_at < time.monotonic():
                next_at = time.monotonic() + args.interval
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，结束截图。")
    finally:
        if stop_event.is_set():
            print("\n收到 F9，结束截图。")
        print(f"共保存 {saved} 张截图。")
        if last_shot is not None:
            print(f"最后一张：{last_shot}")

    if saved == 0:
        print("提示：一张都没截到。请确认截图时 crossfire.exe 正在运行，"
              "或用 --region x,y,w,h 手动指定区域。")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())