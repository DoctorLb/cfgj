from PyQt5.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
                            QPushButton, QLabel, QTextEdit, QLineEdit,
                            QDoubleSpinBox, QComboBox)
from PyQt5.QtCore import pyqtSignal, QTimer
import sys
import json
import threading
import time
import ctypes
import ctypes.wintypes
import subprocess
from pathlib import Path
from pynput import keyboard
from pynput.keyboard import Key
import pyautogui

APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
# 便携版 Python（python313._pth）不会自动把脚本目录加入 sys.path，需手动补上才能导入同目录的 aim_engine
if not getattr(sys, "frozen", False) and str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

try:  # 多分辨率识别需要 OpenCV
    import cv2
    import numpy as np
except ImportError:
    cv2 = None
    np = None

try:  # 瞄准模块依赖 OpenCV，缺失时仍保留 F11 放卡
    from aim_engine import AimEngine, AimSettings
except Exception:  # pragma: no cover - 缺少 cv2/模型时走降级
    AimEngine = None
    AimSettings = None


def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        return False


GAME_PROCESS = "crossfire.exe"  # 游戏进程名
BUTTON_TEMPLATE_SIZE = (80, 20)  # 召唤Boss按钮模板尺寸
# 点击位置在游戏客户区中的相对位置（按 1024×768 客户区标定），
# 窗口移动或缩放后按当前客户区重新换算，不依赖绝对屏幕坐标。
DEFAULT_CARD_RATIO = (0.2695, 0.5013)  # 1星机械魔影卡片中心
DEFAULT_SUMMON_RATIO = (0.7676, 0.7409)  # “召唤Boss”按钮中心
POST_SUMMON_SECONDS = 5.0  # 召唤成功（面板关闭）后等待多久再按 E 开始下一轮
E_RETRY_ATTEMPTS = 30  # 单轮最多按 E 的次数，超过后自动停止循环
E_RETRY_WAIT = 1.0  # 每次按 E 后等待面板出现的时间（每秒按一次）
E_RETRY_GAP = 0.0  # 两次按 E 之间的额外间隔
E_RETRY_SETTLE = 0.6  # 按 E 后没识别到面板，先静默复查这么久再决定是否再按，避免关掉刚打开的面板
PANEL_MATCH_SCORE = 0.70  # 按钮模板相似度达到该值才判定召唤面板已打开
PANEL_WIDE_SEARCH_MIN = 0.50  # 相似度低于该值时不扩大搜索范围，省掉多余的模板匹配
PANEL_CLOSED_HITS = 3  # 连续多少帧识别不到按钮才判定面板关闭，避免单帧误判导致多按 E
# 自动瞄准默认值（F12 持续开启/关闭；爬行态 crawl 会被模型单独标出并跳过）
DEFAULT_AIM_MODEL = "assets/aim/yolov8n_aim.onnx"
DEFAULT_AIM_POINT = "chest"
DEFAULT_AIM_CONF = 0.35
DEFAULT_AIM_GAIN = 1.0
DEFAULT_AIM_SMOOTHING = 0.5
DEFAULT_AIM_DEADZONE = 4
DEFAULT_AIM_MAX_STEP = 80


def _enable_dpi_awareness():
    """按物理像素取窗口坐标，保证瞄准 ROI 与鼠标坐标一致。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class _WinRect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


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
        if not user32.IsWindowVisible(hwnd):  # 只接受真正显示中的游戏窗口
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
        if user32.IsIconic(hwnd):  # 最小化窗口优先级降低，由 focus_game_window 还原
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


def focus_game_window():
    """把游戏窗口切到前台，避免按键和点击落到其它窗口。"""
    hwnd = find_game_window()
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        foreground = user32.GetForegroundWindow()
        if foreground != hwnd:
            current_thread = user32.GetWindowThreadProcessId(foreground, None)
            target_thread = user32.GetWindowThreadProcessId(hwnd, None)
            attached = bool(current_thread and target_thread
                            and current_thread != target_thread
                            and user32.AttachThreadInput(current_thread, target_thread, True))
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(current_thread, target_thread, False)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def game_is_foreground():
    hwnd = find_game_window()
    if not hwnd:
        return False
    try:
        return ctypes.windll.user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


class MacroApp(QWidget):
    log_signal = pyqtSignal(str)
    capture_point_signal = pyqtSignal(str)
    f11_signal = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.Card_statistic = 0
        self.Card_statistic_ed = 0
        # 配置固定在脚本（或 exe）所在目录，避免从其它目录启动时读写到别处
        self.config_path = APP_DIR / "config.json"
        self.config = self.load_config()
        self.card_ratio = self.read_ratio("card_point_ratio", DEFAULT_CARD_RATIO)
        self.summon_ratio = self.read_ratio("summon_point_ratio", DEFAULT_SUMMON_RATIO)
        self.template_client_width = self.read_positive_int("button_template_client_width", 1024)
        self.custom_button_image = APP_DIR / "summon_button_custom.png"
        self._pressed_function_keys = set()
        self._consecutive_failures = 0
        self._e_attempts_exhausted = False
        self._image_status = {}
        self._last_panel_score = 0.0
        self._template_cache = None
        try:
            wait_seconds = float(self.config.get("post_summon_seconds", POST_SUMMON_SECONDS))
            if not 0 <= wait_seconds <= 60:
                raise ValueError("召唤后等待无效")
            self.post_summon_seconds = wait_seconds
        except (TypeError, ValueError):
            self.post_summon_seconds = POST_SUMMON_SECONDS
        self.aim_point = self.read_choice("aim_point", DEFAULT_AIM_POINT,
                                          ("chest", "head"))
        self.aim_conf = self.read_bounded_float(
            "aim_conf", DEFAULT_AIM_CONF, 0.05, 0.95)
        self.aim_gain_x = self.read_bounded_float(
            "aim_gain_x", DEFAULT_AIM_GAIN, 0.1, 5.0)
        self.aim_gain_y = self.read_bounded_float(
            "aim_gain_y", DEFAULT_AIM_GAIN, 0.1, 5.0)
        self.aim_smoothing = self.read_bounded_float(
            "aim_smoothing", DEFAULT_AIM_SMOOTHING, 0.05, 1.0)
        self.aim_deadzone = self.read_bounded_float(
            "aim_deadzone_px", DEFAULT_AIM_DEADZONE, 0, 50)
        self.aim_max_step = self.read_bounded_float(
            "aim_max_step_px", DEFAULT_AIM_MAX_STEP, 10, 300)
        model_setting = str(self.config.get("aim_model_path", DEFAULT_AIM_MODEL))
        model_path = Path(model_setting)
        if model_path.is_absolute():
            self.aim_model_path = model_path
        else:
            self.aim_model_path = APP_DIR / model_path
            if not self.aim_model_path.is_file():  # 单文件 EXE 里模型在解包目录
                bundled = Path(getattr(sys, "_MEIPASS", "")) / model_path
                if bundled.is_file():
                    self.aim_model_path = bundled
        self.run_event = threading.Event()
        self._auto_thread = None
        self._aim_engine = None
        self._aim_status_timer = None
        self._aim_last_status = ""
        self.init_ui()
        self.setup_signals()
        self.resize(640, 760)
        self.setWindowTitle("放卡挂机 + 自动瞄准")

    def init_ui(self):
        layout = QVBoxLayout()
        button_layout = QHBoxLayout()
        btn_restart = QPushButton("重启脚本", self)
        btn_restart.clicked.connect(self.restart_program)
        btn_restart.setStyleSheet("background-color: #ffcc00;")
        btn_save = QPushButton("保存配置", self)
        btn_save.clicked.connect(self.save_config)
        button_layout.addWidget(btn_restart)
        button_layout.addWidget(btn_save)
        layout.addLayout(button_layout)

        stat_layout = QHBoxLayout()
        stat_layout.addWidget(QLabel("F11循环次数："))
        self.Statistics = QLineEdit(self)
        self.Statistics.setPlaceholderText("请输入放卡数量")
        self.Statistics.setText("1000")
        stat_layout.addWidget(self.Statistics)
        layout.addLayout(stat_layout)

        wait_layout = QHBoxLayout()
        wait_layout.addWidget(QLabel("召唤成功后等待（秒）："))
        self.post_summon_delay = QDoubleSpinBox(self)
        self.post_summon_delay.setRange(0, 60)
        self.post_summon_delay.setDecimals(1)
        self.post_summon_delay.setSingleStep(0.5)
        self.post_summon_delay.setValue(self.post_summon_seconds)
        wait_layout.addWidget(self.post_summon_delay)
        wait_layout.addStretch()
        layout.addLayout(wait_layout)

        self.aim_status_label = QLabel("F12 自动瞄准：已关闭")
        self.aim_status_label.setStyleSheet("color: #666;")
        layout.addWidget(self.aim_status_label)

        aim_row = QHBoxLayout()
        aim_row.addWidget(QLabel("瞄准点："))
        self.aim_point_combo = QComboBox(self)
        self.aim_point_combo.addItem("胸口（默认）", "chest")
        self.aim_point_combo.addItem("头部", "head")
        self.aim_point_combo.setCurrentIndex(
            0 if self.aim_point == "chest" else 1)
        aim_row.addWidget(self.aim_point_combo)
        aim_row.addWidget(QLabel("置信度："))
        self.aim_conf_spin = QDoubleSpinBox(self)
        self.aim_conf_spin.setRange(0.05, 0.95)
        self.aim_conf_spin.setDecimals(2)
        self.aim_conf_spin.setSingleStep(0.05)
        self.aim_conf_spin.setValue(self.aim_conf)
        aim_row.addWidget(self.aim_conf_spin)
        aim_row.addWidget(QLabel("平滑："))
        self.aim_smoothing_spin = QDoubleSpinBox(self)
        self.aim_smoothing_spin.setRange(0.05, 1.0)
        self.aim_smoothing_spin.setDecimals(2)
        self.aim_smoothing_spin.setSingleStep(0.05)
        self.aim_smoothing_spin.setValue(self.aim_smoothing)
        aim_row.addWidget(self.aim_smoothing_spin)
        aim_row.addStretch()
        layout.addLayout(aim_row)

        aim_row2 = QHBoxLayout()
        aim_row2.addWidget(QLabel("增益X："))
        self.aim_gain_x_spin = QDoubleSpinBox(self)
        self.aim_gain_x_spin.setRange(0.1, 5.0)
        self.aim_gain_x_spin.setDecimals(2)
        self.aim_gain_x_spin.setSingleStep(0.05)
        self.aim_gain_x_spin.setValue(self.aim_gain_x)
        aim_row2.addWidget(self.aim_gain_x_spin)
        aim_row2.addWidget(QLabel("增益Y："))
        self.aim_gain_y_spin = QDoubleSpinBox(self)
        self.aim_gain_y_spin.setRange(0.1, 5.0)
        self.aim_gain_y_spin.setDecimals(2)
        self.aim_gain_y_spin.setSingleStep(0.05)
        self.aim_gain_y_spin.setValue(self.aim_gain_y)
        aim_row2.addWidget(self.aim_gain_y_spin)
        aim_row2.addWidget(QLabel("死区(px)："))
        self.aim_deadzone_spin = QDoubleSpinBox(self)
        self.aim_deadzone_spin.setRange(0, 50)
        self.aim_deadzone_spin.setDecimals(0)
        self.aim_deadzone_spin.setValue(self.aim_deadzone)
        aim_row2.addWidget(self.aim_deadzone_spin)
        aim_row2.addWidget(QLabel("最大步长(px)："))
        self.aim_max_step_spin = QDoubleSpinBox(self)
        self.aim_max_step_spin.setRange(10, 300)
        self.aim_max_step_spin.setDecimals(0)
        self.aim_max_step_spin.setValue(self.aim_max_step)
        aim_row2.addWidget(self.aim_max_step_spin)
        aim_row2.addStretch()
        layout.addLayout(aim_row2)

        self.custom_position_label = QLabel()
        self.custom_position_label.setWordWrap(True)
        capture_tip = QLabel("先手动按 E 打开面板：鼠标指向卡片中央按 F6，指向召唤Boss按钮中央按 F7（位置按游戏窗口比例保存）。")
        capture_tip.setWordWrap(True)
        layout.addWidget(capture_tip)
        layout.addWidget(self.custom_position_label)
        btn_reset_positions = QPushButton("清除记录的位置", self)
        btn_reset_positions.clicked.connect(self.reset_custom_positions)
        layout.addWidget(btn_reset_positions)
        self.update_custom_position_label()

        lbl_tip = QLabel(
            "•F11：面板未开先按 E（每次按完最多等 1 秒；没等到会先静默复查 0.6 秒再按，避免把刚打开的面板关掉；最多 30 次，仍失败自动停止循环）→ 点卡片 → 点召唤Boss → 面板关闭后等待设定秒数（默认 5 秒）立即开始下一轮；"
            "失败自动跳过重试；再按 F11 停止。\n"
            "•F12：持续自动瞄准开/关；只瞄模型判定的可打目标，趴地/爬行等无效状态自动跳过；F11 运行时会先停止瞄准。\n"
            "•F6 记录卡片中心，F7 记录“召唤Boss”按钮中心，取点需在面板打开且未自动运行时进行。\n"
            "启动前请关闭召唤面板，保持游戏在前台。")
        lbl_tip.setWordWrap(True)
        lbl_tip.setStyleSheet("color: #666;""font-family: 'SimSun';" "padding: 12px 0;")
        layout.addWidget(lbl_tip)

        layout.addWidget(QLabel("操作日志:"))
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log)
        self.setLayout(layout)

    def Value_Get(self):
        try:
            value = int(self.Statistics.text())
        except ValueError:
            value = 0
        return value

    def restart_program(self):
        self._pressed_function_keys.clear()
        self.run_event.clear()
        self.stop_aim("重启脚本，自动关闭瞄准")
        self.log_signal.emit("[系统] 正在重新获取键盘监听权限...")
        if getattr(self, "key_listener", None) is not None:
            self.key_listener.stop()
        self.setup_signals()
        self.log_signal.emit("[系统] 键盘监听已重新获取，重启完成")

    def setup_signals(self):
        self.log_signal.connect(self.log.append)
        self.capture_point_signal.connect(self.capture_custom_position)
        self.f11_signal.connect(self.handle_f11)
        self.key_listener = keyboard.Listener(
            on_press=self.on_key_press,
            on_release=self.on_key_release
        )
        self.key_listener.start()
        if self._aim_status_timer is None:
            self._aim_status_timer = QTimer(self)
            self._aim_status_timer.setInterval(500)
            self._aim_status_timer.timeout.connect(self.update_aim_status)
        self._aim_status_timer.start()

    def on_key_press(self, key):
        try:
            if key in (Key.f6, Key.f7, Key.f11, Key.f12):
                if key in self._pressed_function_keys:
                    return
                self._pressed_function_keys.add(key)
            if key == Key.f6:
                self.capture_point_signal.emit("card")
            elif key == Key.f7:
                self.capture_point_signal.emit("summon")
            elif key == Key.f11:
                self.f11_signal.emit()
            elif key == Key.f12:
                self.handle_f12()
        except Exception as e:
            self.log_signal.emit(f"[错误] 按键处理异常: {str(e)}")

    def on_key_release(self, key):
        self._pressed_function_keys.discard(key)

    def handle_f11(self):
        if self.run_event.is_set():
            self.stop_auto_cycle()
            return
        self.Card_statistic = self.Value_Get()
        self.Card_statistic_ed = 0
        self.start_auto_cycle()

    def handle_f12(self):
        if self.run_event.is_set():
            self.log_signal.emit("[瞄准] F11 放卡运行中，请先按 F11 停止再开启瞄准")
            return
        if self._aim_engine is not None and self._aim_engine.running:
            self.stop_aim("F12 关闭自动瞄准")
        else:
            self.start_aim()

    def start_aim(self):
        if AimEngine is None or AimSettings is None:
            self.log_signal.emit("[瞄准] 瞄准模块不可用（缺少 aim_engine.py 或 OpenCV）")
            return
        if not self.aim_model_path.is_file():
            self.log_signal.emit(f"[瞄准] 模型不存在: {self.aim_model_path}")
            return
        if find_game_window() is None:
            self.log_signal.emit("[瞄准] 未找到游戏窗口，请先进入游戏")
            return
        if self._aim_engine is not None:
            self._aim_engine.stop(0.5)
            self._aim_engine = None
        if not focus_game_window():
            self.log_signal.emit("[瞄准] 未能自动切到游戏前台；切回游戏后才会开始修正")
        settings = AimSettings(
            conf=self.aim_conf_spin.value(),
            gain_x=self.aim_gain_x_spin.value(),
            gain_y=self.aim_gain_y_spin.value(),
            smoothing=self.aim_smoothing_spin.value(),
            deadzone_px=int(round(self.aim_deadzone_spin.value())),
            max_step_px=int(round(self.aim_max_step_spin.value())),
            aim_point=self.aim_point_combo.currentData(),
        )
        self._aim_engine = AimEngine(
            self.aim_model_path,
            get_rect=game_client_rect,
            is_active=game_is_foreground,
            log=self.log_signal.emit,
            settings=settings,
        )
        self._aim_engine.start()
        self.log_signal.emit(
            f"[瞄准] F12 开启：{'头部' if settings.aim_point == 'head' else '胸口'}，"
            f"置信度{settings.conf:.2f}，增益X{settings.gain_x:.2f}/Y{settings.gain_y:.2f}，"
            f"平滑{settings.smoothing:.2f}，死区{settings.deadzone_px}px")

    def stop_aim(self, reason="关闭自动瞄准"):
        if self._aim_engine is None:
            return
        self._aim_engine.stop()
        self._aim_engine = None
        self._aim_last_status = ""
        self.update_aim_status()
        self.log_signal.emit(f"[瞄准] {reason}")

    def update_aim_status(self):
        if self._aim_engine is None:
            text, color = "F12 自动瞄准：已关闭", "#666"
        else:
            status = dict(self._aim_engine.status)
            error = status.get("error") or ""
            if error:
                text, color = f"F12 自动瞄准：错误 - {error}", "#c00"
            elif status.get("running") and not status.get("model_loaded"):
                text, color = "F12 自动瞄准：加载模型中...", "#c80"
            elif status.get("running"):
                target_text = "锁定目标" if status.get("target") else \
                    status.get("message", "运行中")
                text = (f"F12 自动瞄准：{status.get('fps', 0):.1f}FPS / "
                        f"{status.get('latency_ms', 0):.0f}ms / "
                        f"检出{status.get('detections', 0)} / {target_text}")
                color = "#080"
            else:
                text = f"F12 自动瞄准：已停止（{status.get('message', '')}）"
                color = "#666"
        if text != self._aim_last_status:
            self._aim_status_label.setText(text)
            self._aim_status_label.setStyleSheet(f"color: {color};")
            self._aim_last_status = text

    def start_auto_cycle(self):
        if self._auto_thread is not None and self._auto_thread.is_alive():
            self.log_signal.emit("[系统] 上一次循环正在结束，请稍后再按 F11")
            return
        if self.Card_statistic <= 0:
            self.log_signal.emit("[设置] F11循环次数必须大于 0")
            return
        if find_game_window() is None:
            self.log_signal.emit("[设置] 未找到游戏窗口，请先进入游戏再按 F11")
            return
        if not focus_game_window():
            self.log_signal.emit("[提示] 未能自动切回游戏窗口，请手动点一下游戏画面")
        time.sleep(0.3)
        rect = game_client_rect()
        if rect is None:
            self.log_signal.emit("[设置] 游戏窗口已最小化或不可用，请还原窗口后再按 F11")
            return
        if self._aim_engine is not None:
            self.stop_aim("F11 启动，自动关闭瞄准")
        self.run_event.set()
        self._consecutive_failures = 0
        template_size = ""
        if cv2 is not None and self.button_template_path() is not None:
            try:
                template = self._button_template()
                template_size = f"，按钮模板 {template.shape[1]}×{template.shape[0]}"
            except RuntimeError:
                template_size = "，按钮模板读取失败"
        self.log_signal.emit(
            f"[识别] 游戏客户区 {rect[2]}×{rect[3]}{template_size}"
            f"（基准宽 {self.template_client_width}）")
        self.log_signal.emit("[系统] F11循环启动：E → 卡片 → 召唤Boss；再次按 F11 停止")
        self._auto_thread = threading.Thread(target=self.auto_cycle_worker, daemon=True)
        self._auto_thread.start()

    def stop_auto_cycle(self):
        self.run_event.clear()
        self.log_signal.emit("[系统] 自动循环停止")

    def auto_cycle_worker(self):
        while self.run_event.is_set():
            try:
                if self.Card_statistic_ed >= self.Card_statistic:
                    self.log_signal.emit("[系统] 已完成设定的循环次数")
                    self.stop_auto_cycle()
                    return
                if not self.execute_f11_cycle():
                    return
            except Exception as e:
                self.log_signal.emit(f"[错误] 循环异常: {str(e)}")
                self.stop_auto_cycle()

    def execute_f11_cycle(self):
        if not self.run_event.is_set():
            return False
        if not game_is_foreground():
            if not focus_game_window():
                self.log_signal.emit("[提示] 游戏窗口不在前台且切换失败，请手动点一下游戏画面")
            time.sleep(0.15)
        self._e_attempts_exhausted = False
        if not self.open_summon_panel():
            if self._e_attempts_exhausted:
                self.log_signal.emit(
                    f"[系统] 已按 E {E_RETRY_ATTEMPTS} 次仍未打开召唤面板"
                    f"（最高相似度 {self._last_panel_score:.2f}），自动退出循环")
                self.log_signal.emit(
                    "[提示] 如果面板其实已经打开，说明按钮模板不匹配："
                    "请手动打开面板后按 F7 重新取点，再按 F11")
                self.stop_auto_cycle()
                return False
            self.note_failure("[识别] 多次按 E 仍未出现召唤面板，本轮跳过")
            return self.run_event.is_set()
        card = self.card_point()
        summon = self.summon_point()
        if card is None or summon is None:
            self.note_failure("[设置] 未找到游戏窗口，无法换算点击位置，本轮跳过")
            return self.run_event.is_set()
        self.safe_click(*card, "卡片")
        if not self.interruptible_sleep(0.3):
            return False
        if not self.summon_panel_visible():
            # 单帧没识别到不代表面板关了，隔一帧再确认，避免误跳过
            if not self.interruptible_sleep(0.2):
                return False
            if not self.summon_panel_visible():
                self.note_failure(
                    f"[识别] 选卡后未找到召唤Boss按钮"
                    f"（相似度 {self._last_panel_score:.2f}），本轮跳过")
                return self.run_event.is_set()
        self.safe_click(*summon, "召唤Boss")
        if not self.wait_for_panel_closed(3.0):
            if not self.run_event.is_set():
                return False
            self.note_failure("[识别] 已点击召唤Boss，但面板 3 秒内未关闭，本轮不计入")
            return True
        self._consecutive_failures = 0
        self.Card_statistic_ed += 1
        self.log_signal.emit(f"[操作] 已发送第 {self.Card_statistic_ed}/{self.Card_statistic} 轮：E → 卡片 → 召唤Boss，面板已关闭")
        self.log_signal.emit(f"[等待] 召唤成功，{self.post_summon_seconds:g} 秒后立即开始下一轮")
        return self.interruptible_sleep(self.post_summon_seconds)

    def open_summon_panel(self, attempts=E_RETRY_ATTEMPTS, wait=E_RETRY_WAIT, gap=E_RETRY_GAP):
        """确保召唤面板打开：按一次 E 等面板，没等到先静默复查，确认仍关闭才再按。"""
        self._e_attempts_exhausted = False
        if self.summon_panel_visible():
            return True
        for attempt in range(1, attempts + 1):
            if not self.run_event.is_set():
                return False
            if attempt > 1:
                # 上一轮按 E 后没识别到面板：先不按键，静默复查一小段。
                # 面板淡入/动画比 1 秒慢时，这能避免下一帧立刻再按 E 把刚打开的面板关掉。
                if not self.interruptible_sleep(E_RETRY_SETTLE):
                    return False
                if not self.run_event.is_set():
                    return False
                if self.summon_panel_visible():
                    return True
            pyautogui.press('e')
            self.log_signal.emit(
                f"[操作] 第 {attempt}/{attempts} 次按 E，等待召唤面板"
                f"（按前相似度 {self._last_panel_score:.2f}）")
            if self.wait_for_panel(wait):
                return True
            if attempt < attempts and gap > 0:
                self.log_signal.emit(f"[识别] 面板未出现，{gap:g} 秒后再次按 E")
                if not self.interruptible_sleep(gap):
                    return False
        self._e_attempts_exhausted = True
        return False

    def note_failure(self, message):
        """失败不终止循环：记录次数、短暂等待后继续下一轮。"""
        self._consecutive_failures = getattr(self, "_consecutive_failures", 0) + 1
        self.log_signal.emit(f"{message}（连续失败 {self._consecutive_failures} 次，继续重试）")
        if self._consecutive_failures % 5 == 0:
            self.log_signal.emit("[提示] 已连续失败 5 轮，请检查游戏画面；按 F11 可随时停止")
            self.interruptible_sleep(3.0)
        else:
            self.interruptible_sleep(1.0)

    def interruptible_sleep(self, duration):
        deadline = time.monotonic() + duration
        while True:
            if not self.run_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.05, remaining))

    def wait_for_panel(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.run_event.is_set():
                return False
            if self.summon_panel_visible():
                return True
            time.sleep(0.1)
        self.log_signal.emit(
            f"[识别] {timeout:g} 秒内未识别到召唤面板"
            f"（最高相似度 {self._last_panel_score:.2f}），请检查游戏画面和模板")
        return False

    def wait_for_panel_closed(self, timeout):
        """连续多帧识别不到按钮才认为面板关闭，避免单帧误判后被下一轮 E 关掉。"""
        deadline = time.monotonic() + timeout
        misses = 0
        while time.monotonic() < deadline:
            if not self.run_event.is_set():
                return False
            if self.summon_panel_visible():
                misses = 0
            else:
                misses += 1
                if misses >= PANEL_CLOSED_HITS:
                    return True
            time.sleep(0.1)
        return False

    def _ratio_to_screen(self, ratio):
        if ratio is None:
            return None
        rect = game_client_rect()
        if rect is None:
            return None
        left, top, width, height = rect
        return (int(round(left + ratio[0] * width)), int(round(top + ratio[1] * height)))

    def card_point(self):
        return self._ratio_to_screen(self.card_ratio)

    def summon_point(self):
        return self._ratio_to_screen(self.summon_ratio)

    def _template_scales(self, client_width, template_width):
        """按基准宽换算可能的缩放；常用的排前面，命中后立即返回，不用把所有缩放跑完。"""
        base = client_width / float(self.template_client_width or 1024)
        ordered = [base, 1.0]
        for factor in (0.92, 1.08, 0.84, 1.16, 0.76, 1.25, 1.35,
                       1.5, 1.65, 1.8, 0.65, 2.0, 2.2):
            ordered.append(base * factor)
        # 界面不随窗口等比例缩放时，固定像素尺寸也可能命中
        ordered.extend((0.9, 1.1, 0.8, 1.25, 1.5, 2.0))
        scales, seen = [], set()
        for scale in ordered:
            if not 0.4 <= scale <= 3.0:
                continue
            key = round(scale, 2)
            if key in seen or template_width * scale < 12:
                continue
            seen.add(key)
            scales.append(scale)
        return scales

    def _best_button_score(self, screen, template, client_width, min_score=0.0):
        height, width = template.shape[:2]
        best, best_scale = 0.0, 1.0
        for scale in self._template_scales(client_width, width):
            size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
            if size[0] > screen.shape[1] or size[1] > screen.shape[0]:
                continue
            resized = cv2.resize(template, size, interpolation=cv2.INTER_AREA)
            result = cv2.matchTemplate(screen, resized, cv2.TM_CCOEFF_NORMED)
            if not result.size:
                continue
            score = float(result.max())
            if score > best:
                best, best_scale = score, scale
            if min_score > 0 and best >= min_score:
                break
        return best, best_scale

    def button_template_path(self):
        """优先用程序目录的模板（F7 可覆盖），打包成单文件 EXE 时回退到内置资源。"""
        if self.custom_button_image.is_file():
            return self.custom_button_image
        bundled = Path(getattr(sys, "_MEIPASS", "")) / "summon_button_custom.png"
        return bundled if bundled.is_file() else None

    def _button_template(self):
        """按钮模板读一次就缓存，识别循环里不再每 0.1 秒读盘/解码 PNG。"""
        template_path = self.button_template_path()
        if template_path is None:
            raise RuntimeError(f"按钮模板不存在: {self.custom_button_image}，请先按 F7 记录召唤Boss位置")
        try:
            mtime = template_path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        key = (str(template_path), mtime)
        if self._template_cache is not None and self._template_cache[0] == key:
            return self._template_cache[1]
        template = cv2.imread(str(template_path), cv2.IMREAD_GRAYSCALE)
        if template is None:
            raise RuntimeError(f"无法读取按钮模板: {template_path}")
        self._template_cache = (key, template)
        return template

    def _panel_state(self):
        """返回 (面板是否打开, 最高相似度, 说明)；找不到窗口时相似度为 0。"""
        rect = game_client_rect()
        if rect is None:
            self.log_image_status("召唤面板", False, "未找到游戏窗口")
            return False, 0.0, "未找到游戏窗口"
        template = self._button_template()
        screen = cv2.cvtColor(np.array(pyautogui.screenshot(region=rect)), cv2.COLOR_RGB2GRAY)
        # 用同一份客户区尺寸换算按钮位置，避免截图后窗口移动导致裁剪区域错位
        x = int(round(self.summon_ratio[0] * rect[2]))
        y = int(round(self.summon_ratio[1] * rect[3]))
        # 只在按钮附近查找，避免把标题里的“召唤Boss”误判为按钮，也减少匹配开销
        area = screen[max(0, y - 120):min(rect[3], y + 120),
                      max(0, x - 260):min(rect[2], x + 260)]
        best, scale = self._best_button_score(area, template, rect[2], PANEL_MATCH_SCORE)
        detail = f"附近区域最高相似度 {best:.2f}（缩放 {scale:.2f}）"
        if PANEL_WIDE_SEARCH_MIN <= best < PANEL_MATCH_SCORE:
            # 分辨率/UI 缩放变化后按钮可能偏出原搜索框，扩大一圈再确认一次
            wide = screen[max(0, y - 170):min(rect[3], y + 170),
                          max(0, x - 360):min(rect[2], x + 360)]
            wide_best, wide_scale = self._best_button_score(
                wide, template, rect[2], PANEL_MATCH_SCORE)
            if wide_best > best:
                best = wide_best
                detail = f"扩大区域最高相似度 {best:.2f}（缩放 {wide_scale:.2f}）"
        found = best >= PANEL_MATCH_SCORE
        self._last_panel_score = best
        self.log_image_status("召唤面板", found, f"已匹配，{detail}" if found else detail)
        return found, best, detail

    def summon_panel_visible(self):
        if cv2 is None:
            raise RuntimeError("缺少 OpenCV，无法识别召唤面板；请安装 opencv-python")
        if self.button_template_path() is None:
            raise RuntimeError(f"按钮模板不存在: {self.custom_button_image}，请先按 F7 记录召唤Boss位置")
        return self._panel_state()[0]

    def log_image_status(self, name, found, detail):
        now = time.monotonic()
        previous = self._image_status.get(name)
        if previous is None or previous[0] != found or now - previous[1] >= 10:
            self.log_signal.emit(f"[识别] {name}: {detail}")
            self._image_status[name] = (found, now)

    def read_ratio(self, key, default):
        value = self.config.get(key)
        if (isinstance(value, (list, tuple)) and len(value) == 2
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1
                        for v in value)):
            return (float(value[0]), float(value[1]))
        return default

    def read_positive_int(self, key, default):
        value = self.config.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return default

    def read_choice(self, key, default, options):
        value = self.config.get(key)
        if isinstance(value, str) and value in options:
            return value
        return default

    def read_bounded_float(self, key, default, low, high):
        value = self.config.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and low <= value <= high):
            return float(value)
        return default

    def update_custom_position_label(self):
        rect = game_client_rect()
        if rect:
            window = f"游戏窗口 {rect[2]}×{rect[3]} @({rect[0]},{rect[1]})"
        elif find_game_window():
            window = "游戏窗口：已最小化，还原后可用"
        else:
            window = "游戏窗口：未找到（请先进入游戏）"
        card = self.card_point()
        summon = self.summon_point()
        self.custom_position_label.setText(
            f"{window}\n"
            f"卡片：比例({self.card_ratio[0]:.4f},{self.card_ratio[1]:.4f}) 当前屏幕 {card}\n"
            f"召唤Boss：比例({self.summon_ratio[0]:.4f},{self.summon_ratio[1]:.4f}) 当前屏幕 {summon}\n"
            "位置按游戏窗口比例保存，移动或缩放窗口后无需重新取点（界面布局不变时）。")

    def capture_custom_position(self, kind):
        if self.run_event.is_set():
            self.log_signal.emit("[设置] 请先按 F11 停止自动循环，再按 F6/F7 取点")
            return
        try:
            rect = game_client_rect()
            if rect is None:
                raise RuntimeError("未找到游戏窗口，请先进入游戏")
            x, y = map(int, pyautogui.position())
            left, top, width, height = rect
            if not (left <= x < left + width and top <= y < top + height):
                raise RuntimeError("请把鼠标放到游戏画面内再取点")
            ratio = (round((x - left) / float(width), 4), round((y - top) / float(height), 4))
            if kind == "card":
                self.card_ratio = ratio
                self.log_signal.emit(f"[设置] 已记录卡片位置 比例={ratio} 当前屏幕=({x},{y})")
            else:
                half_w, half_h = BUTTON_TEMPLATE_SIZE[0] // 2, BUTTON_TEMPLATE_SIZE[1] // 2
                if not (left <= x - half_w and x + half_w <= left + width
                        and top <= y - half_h and y + half_h <= top + height):
                    raise RuntimeError("召唤Boss按钮离游戏窗口边缘太近，请把鼠标放在按钮中央")
                button = pyautogui.screenshot(
                    region=(x - half_w, y - half_h, *BUTTON_TEMPLATE_SIZE))
                button.save(self.custom_button_image)
                self._template_cache = None  # F7 换了新模板，清掉旧缓存
                self.summon_ratio = ratio
                self.template_client_width = width
                self.log_signal.emit(f"[设置] 已记录召唤Boss位置 比例={ratio} 当前屏幕=({x},{y}) 并保存按钮图片")
            self.update_custom_position_label()
            self.save_config()
        except Exception as e:
            self.log_signal.emit(f"[错误] 取点失败: {e}")

    def reset_custom_positions(self):
        if self.run_event.is_set():
            self.log_signal.emit("[设置] 请先按 F11 停止自动循环，再清除自定义位置")
            return
        self.card_ratio = DEFAULT_CARD_RATIO
        self.summon_ratio = DEFAULT_SUMMON_RATIO
        self.template_client_width = 1024
        self.update_custom_position_label()
        self.save_config()

    def safe_click(self, x, y, label):
        try:
            pyautogui.moveTo(x, y, duration=0.01)
            pyautogui.click()
            self.log_signal.emit(f"[操作] 已发送点击 {label}({x},{y})")
        except Exception as e:
            self.log_signal.emit(f"[错误] 点击失败: {str(e)}")
            raise

    def save_config(self):
        wait_seconds = self.post_summon_delay.value()
        # 合并而不是整体覆盖，避免清掉旧版本写过的其它键
        merged = dict(self.config)
        merged.update({
            "post_summon_seconds": wait_seconds,
            "card_point_ratio": list(self.card_ratio),
            "summon_point_ratio": list(self.summon_ratio),
            "button_template_client_width": self.template_client_width,
            "aim_model_path": self.config.get("aim_model_path", DEFAULT_AIM_MODEL),
            "aim_point": self.aim_point_combo.currentData(),
            "aim_conf": self.aim_conf_spin.value(),
            "aim_gain_x": self.aim_gain_x_spin.value(),
            "aim_gain_y": self.aim_gain_y_spin.value(),
            "aim_smoothing": self.aim_smoothing_spin.value(),
            "aim_deadzone_px": int(round(self.aim_deadzone_spin.value())),
            "aim_max_step_px": int(round(self.aim_max_step_spin.value())),
        })
        self.config = merged
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2, ensure_ascii=False)
            self.post_summon_seconds = wait_seconds
            self.aim_point = self.aim_point_combo.currentData()
            self.aim_conf = self.aim_conf_spin.value()
            self.aim_gain_x = self.aim_gain_x_spin.value()
            self.aim_gain_y = self.aim_gain_y_spin.value()
            self.aim_smoothing = self.aim_smoothing_spin.value()
            self.aim_deadzone = self.aim_deadzone_spin.value()
            self.aim_max_step = self.aim_max_step_spin.value()
            self.log_signal.emit("[系统] 配置已保存")
            if self._aim_engine is not None:
                self.log_signal.emit("[瞄准] 参数修改需按 F12 重开瞄准后生效")
        except Exception as e:
            self.log_signal.emit(f"[错误] 保存失败: {str(e)}")

    def load_config(self):
        for encoding in ("utf-8-sig", "gbk"):
            try:
                with open(self.config_path, "r", encoding=encoding) as f:
                    config = json.load(f)
                return config if isinstance(config, dict) else {}
            except UnicodeError:
                continue
            except (OSError, ValueError):
                return {}
        return {}

    def closeEvent(self, event):
        self.run_event.clear()
        if self._aim_engine is not None:
            self._aim_engine.stop(0.5)
            self._aim_engine = None
        if self._aim_status_timer is not None:
            self._aim_status_timer.stop()
        if getattr(self, "key_listener", None) is not None:
            self.key_listener.stop()
        event.accept()


if __name__ == "__main__":
    _enable_dpi_awareness()  # 必须在 QApplication 之前，保证窗口/鼠标都用物理像素
    if not is_admin():
        # list2cmdline 会为含空格的路径正确加引号
        params = subprocess.list2cmdline(sys.argv)
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        sys.exit()
    app = QApplication(sys.argv)
    window = MacroApp()
    window.show()
    sys.exit(app.exec_())
