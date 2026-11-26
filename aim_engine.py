# -*- coding: utf-8 -*-
r"""YOLOv8 自动瞄准运行时：中心区域截屏、推理、选靶、平滑和相对鼠标移动。

设计约束：
    - 只瞄准模型里的 enemy 类（0）；crawl 类（1）是趴地/爬行等无效状态，直接跳过；
    - 只发送相对鼠标移动，不碰键盘和开火键；
    - 游戏不在前台、窗口不可用或输入失败时自动暂停/停止；
    - 模型固定 640x640 输入，屏幕中心裁方形 ROI，训练与运行时视野一致。
"""

import ctypes
import ctypes.wintypes
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

INPUT_SIZE = 640
MOUSEEVENTF_MOVE = 0x0001
CLASS_ENEMY = 0
CLASS_CRAWL = 1


@dataclass
class AimSettings:
    conf: float = 0.35
    iou: float = 0.45
    gain_x: float = 1.0
    gain_y: float = 1.0
    smoothing: float = 0.5
    deadzone_px: int = 4
    max_step_px: int = 80
    aim_point: str = "chest"
    roi_size: int = 640
    threads: int = 0  # 0=自动（最多 6 线程）；实测 6 线程比 4 线程快约 25%
    min_box_px: int = 20


@dataclass
class Detection:
    class_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    score: float

    @property
    def width(self):
        return self.x2 - self.x1

    @property
    def height(self):
        return self.y2 - self.y1

    @property
    def area(self):
        return max(0.0, self.width) * max(0.0, self.height)

    @property
    def center(self):
        return (self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0

    def iou(self, other):
        x1 = max(self.x1, other.x1)
        y1 = max(self.y1, other.y1)
        x2 = min(self.x2, other.x2)
        y2 = min(self.y2, other.y2)
        if x2 <= x1 or y2 <= y1:
            return 0.0
        inter = (x2 - x1) * (y2 - y1)
        union = self.area + other.area - inter
        return inter / union if union > 0 else 0.0


@dataclass
class Target:
    detection: Detection
    anchor_x: float
    anchor_y: float


def aim_anchor(detection, aim_point="chest"):
    """返回瞄准点：胸口默认取框高的 30%，头部取 20%，x 取框中心。"""
    ratio = 0.20 if str(aim_point).lower() == "head" else 0.30
    x = (detection.x1 + detection.x2) / 2.0
    y = detection.y1 + detection.height * ratio
    return x, y


def nms_class_aware(boxes, scores, classes, iou_thres):
    """按类别分别做 NMS，返回保留索引。"""
    order = np.argsort(-np.asarray(scores))
    keep = []
    while order.size:
        index = int(order[0])
        keep.append(index)
        rest = order[1:]
        if not rest.size:
            break
        xx1 = np.maximum(boxes[rest, 0], boxes[index, 0])
        yy1 = np.maximum(boxes[rest, 1], boxes[index, 1])
        xx2 = np.minimum(boxes[rest, 2], boxes[index, 2])
        yy2 = np.minimum(boxes[rest, 3], boxes[index, 3])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        area_i = ((boxes[rest, 2] - boxes[rest, 0])
                  * (boxes[rest, 3] - boxes[rest, 1]))
        area_j = ((boxes[index, 2] - boxes[index, 0])
                  * (boxes[index, 3] - boxes[index, 1]))
        union = area_i + area_j - inter
        iou = np.where(union > 0, inter / np.maximum(union, 1e-6), 0.0)
        same_class = classes[rest] == classes[index]
        order = rest[~((iou > iou_thres) & same_class)]
    return keep


def decode_predictions(output, conf_thres=0.35, iou_thres=0.45,
                       input_size=INPUT_SIZE, max_det=30):
    """解析 YOLOv8 ONNX 原始输出，兼容 (1,C,N) 和 (1,N,C)。

    YOLOv8 无 objectness，通道为 4 个框 + 每类分数；框坐标通常是输入像素。
    """
    array = np.asarray(output)
    if array.ndim == 3:
        array = array[0]
    if array.ndim != 2:
        raise ValueError(f"无法识别的模型输出形状: {np.asarray(output).shape}")
    # 常见导出是 (1,4+类别数,锚点数)，也可能是 (1,锚点数,4+类别数)；锚点数总是多于通道数
    if array.shape[0] < array.shape[1]:
        array = array.T
    if array.shape[1] < 5:
        raise ValueError(f"模型输出通道不足: {array.shape}")

    boxes_xywh = array[:, :4]
    class_scores = array[:, 4:]
    class_ids = np.argmax(class_scores, axis=1)
    scores = class_scores[np.arange(class_scores.shape[0]), class_ids]
    mask = scores >= conf_thres
    if not np.any(mask):
        return []

    boxes_xywh = boxes_xywh[mask]
    scores = scores[mask]
    class_ids = class_ids[mask]
    if float(np.max(boxes_xywh)) <= 2.0:  # 兼容归一化输出
        boxes_xywh = boxes_xywh * input_size
    cx, cy, width, height = (boxes_xywh[:, i] for i in range(4))
    boxes = np.stack([cx - width / 2.0, cy - height / 2.0,
                      cx + width / 2.0, cy + height / 2.0], axis=1)
    boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, input_size)
    boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, input_size)
    valid = ((boxes[:, 2] - boxes[:, 0]) >= 2.0) & \
            ((boxes[:, 3] - boxes[:, 1]) >= 2.0)
    boxes, scores, class_ids = boxes[valid], scores[valid], class_ids[valid]

    keep = nms_class_aware(boxes, scores, class_ids, iou_thres)
    detections = []
    for index in keep[:max_det]:
        x1, y1, x2, y2 = boxes[index]
        detections.append(Detection(int(class_ids[index]), float(x1), float(y1),
                                    float(x2), float(y2), float(scores[index])))
    return detections


def find_overlay_crawl_boxes(frame, min_size=24):
    """提取画面中的纯绿色标记框（爬行/趴地状态，攻击无效）。

    现有截图里绿框是游戏/辅助工具直接画在画面上的，颜色很纯；
    模型对 crawl 类样本少、偶有漏判，这里用颜色再兜一层。
    画面里没有绿框时返回空列表，不影响正常瞄准。
    """
    blue, green, red = frame[:, :, 0], frame[:, :, 1], frame[:, :, 2]
    mask = ((green > 170) & (red < 90) & (blue < 90)).astype(np.uint8)
    if int(mask.sum()) < 40:
        return []
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        if width < min_size or height < min_size:
            continue
        if max(width, height) / float(min(width, height)) > 4.0:
            continue
        area = width * height
        if int(mask[y:y + height, x:x + width].sum()) < area * 0.04:
            continue  # 稀疏绿点/植被，不是矩形标记框
        boxes.append(Detection(CLASS_CRAWL, float(x), float(y),
                               float(x + width), float(y + height), 1.0))
    return boxes


class TargetSelector:
    """优先保持上一帧目标；没有重叠时选离准星最近的可打目标。"""

    def __init__(self, min_box_px=20, sticky_iou=0.20):
        self.min_box_px = min_box_px
        self.sticky_iou = sticky_iou
        self.previous = None

    def reset(self):
        self.previous = None

    def select(self, detections, crosshair, aim_point="chest", conf=0.35):
        crawl_boxes = [d for d in detections
                       if d.class_id == CLASS_CRAWL and d.score >= 0.25]
        candidates = []
        for det in detections:
            if det.class_id != CLASS_ENEMY or det.score < conf:
                continue
            if det.width < self.min_box_px or det.height < self.min_box_px:
                continue
            if any(det.iou(crawl) > 0.40 for crawl in crawl_boxes):
                continue
            candidates.append(det)

        if not candidates:
            self.previous = None
            return None

        chosen = None
        if self.previous is not None:
            best_iou = 0.0
            for det in candidates:
                overlap = det.iou(self.previous)
                if overlap > best_iou:
                    best_iou = overlap
                    chosen = det
            if best_iou < self.sticky_iou:
                chosen = None

        if chosen is None:
            def rank(det):
                ax, ay = aim_anchor(det, aim_point)
                distance = math.hypot(ax - crosshair[0], ay - crosshair[1])
                return distance, -det.area
            chosen = min(candidates, key=rank)

        self.previous = chosen
        ax, ay = aim_anchor(chosen, aim_point)
        return Target(chosen, ax, ay)


def compute_step(error_x, error_y, settings):
    """死区内不移动；按平滑系数和最大步长限制换算成鼠标计数。"""
    if abs(error_x) <= settings.deadzone_px and \
            abs(error_y) <= settings.deadzone_px:
        return 0, 0
    step_x = max(-settings.max_step_px,
                 min(settings.max_step_px, error_x * settings.smoothing))
    step_y = max(-settings.max_step_px,
                 min(settings.max_step_px, error_y * settings.smoothing))
    counts_x = int(round(step_x * settings.gain_x))
    counts_y = int(round(step_y * settings.gain_y))
    return counts_x, counts_y


class YoloV8Detector:
    def __init__(self, model_path, settings):
        self.settings = settings
        path = Path(model_path)
        if not path.is_file():
            raise FileNotFoundError(f"模型不存在: {path}")
        threads = int(settings.threads) if settings.threads > 0 else \
            min(6, os.cpu_count() or 4)
        cv2.setNumThreads(max(1, threads))
        self.net = cv2.dnn.readNetFromONNX(str(path))
        try:
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        except Exception:
            pass
        # 推理输入尺寸由模型决定（同一权重可导出 512/640 等），用空输入探测一次
        self.input_size = INPUT_SIZE
        self._probe_input_size()

    def _probe_input_size(self):
        for size in (INPUT_SIZE, 512, 768, 384, 896):
            try:
                self.net.setInput(np.zeros((1, 3, size, size), np.float32))
                self.net.forward()
                self.input_size = size
                return
            except Exception:
                continue
        raise RuntimeError("无法确定模型输入尺寸，请确认导出的是 YOLOv8 检测 ONNX")

    def infer(self, frame, conf=None):
        """返回图片原始坐标系下的检测框（大图会缩放到模型输入再换算回来）。"""
        size = self.input_size
        height, width = frame.shape[:2]
        scale_x = width / float(size)
        scale_y = height / float(size)
        if width != size or height != size:
            frame = cv2.resize(frame, (size, size),
                               interpolation=cv2.INTER_LINEAR)
        blob = cv2.dnn.blobFromImage(frame, 1.0 / 255.0, (size, size),
                                     swapRB=True, crop=False)
        self.net.setInput(blob)
        output = self.net.forward()
        detections = decode_predictions(
            output, self.settings.conf if conf is None else conf,
            self.settings.iou, size)
        if scale_x != 1.0 or scale_y != 1.0:
            for det in detections:
                det.x1 *= scale_x
                det.x2 *= scale_x
                det.y1 *= scale_y
                det.y2 *= scale_y
        return detections


class _MouseInput(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.wintypes.DWORD),
                ("dwFlags", ctypes.wintypes.DWORD),
                ("time", ctypes.wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", _MouseInput)]


class _Input(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.wintypes.DWORD), ("u", _InputUnion)]


def mouse_relative_move(dx, dy):
    """SendInput 相对移动；游戏锁定准星时必须用 MOUSEEVENTF_MOVE。"""
    if dx == 0 and dy == 0:
        return True
    packet = _Input(type=0, u=_InputUnion(
        mi=_MouseInput(int(dx), int(dy), 0, MOUSEEVENTF_MOVE, 0, None)))
    sent = ctypes.windll.user32.SendInput(
        1, ctypes.byref(packet), ctypes.sizeof(_Input))
    return sent == 1


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", ctypes.wintypes.DWORD),
                ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long),
                ("biPlanes", ctypes.wintypes.WORD),
                ("biBitCount", ctypes.wintypes.WORD),
                ("biCompression", ctypes.wintypes.DWORD),
                ("biSizeImage", ctypes.wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", ctypes.wintypes.DWORD),
                ("biClrImportant", ctypes.wintypes.DWORD)]


class _RgbQuad(ctypes.Structure):
    _fields_ = [("rgbBlue", ctypes.c_ubyte), ("rgbGreen", ctypes.c_ubyte),
                ("rgbRed", ctypes.c_ubyte), ("rgbReserved", ctypes.c_ubyte)]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader),
                ("bmiColors", _RgbQuad * 1)]


class GdiScreenCapture:
    """用 GDI BitBlt 从屏幕抓客户区，640x640 约几毫秒。"""

    def grab(self, left, top, width, height):
        if width <= 0 or height <= 0:
            return None
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        screen_dc = user32.GetDC(0)
        if not screen_dc:
            return None
        memory_dc = bitmap = old_obj = None
        try:
            memory_dc = gdi32.CreateCompatibleDC(screen_dc)
            bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
            old_obj = gdi32.SelectObject(memory_dc, bitmap)
            if not gdi32.BitBlt(memory_dc, 0, 0, width, height,
                                screen_dc, int(left), int(top), 0x00CC0020):
                return None
            info = _BitmapInfo()
            info.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
            info.bmiHeader.biWidth = width
            info.bmiHeader.biHeight = -height  # 负数表示自上而下
            info.bmiHeader.biPlanes = 1
            info.bmiHeader.biBitCount = 32
            info.bmiHeader.biCompression = 0  # BI_RGB
            buffer = ctypes.create_string_buffer(width * height * 4)
            copied = gdi32.GetDIBits(memory_dc, bitmap, 0, height,
                                     buffer, ctypes.byref(info), 0)
            if copied != height:
                return None
            image = np.frombuffer(buffer, np.uint8).reshape(
                height, width, 4)[:, :, :3]
            return image.copy()
        except Exception:
            return None
        finally:
            if memory_dc and old_obj:
                gdi32.SelectObject(memory_dc, old_obj)
            if bitmap:
                gdi32.DeleteObject(bitmap)
            if memory_dc:
                gdi32.DeleteDC(memory_dc)
            user32.ReleaseDC(0, screen_dc)


class AimEngine:
    def __init__(self, model_path, get_rect, is_active, log=None,
                 settings=None):
        self.model_path = Path(model_path)
        self.get_rect = get_rect
        self.is_active = is_active
        self.log = log or (lambda message: None)
        self.settings = settings or AimSettings()
        self._stop_event = threading.Event()
        self._thread = None
        self._selector = TargetSelector(min_box_px=self.settings.min_box_px)
        self._capture = GdiScreenCapture()
        self._fps = 0.0
        self._log_lock = threading.Lock()
        self._last_log_at = 0.0
        self.status = {
            "running": False,
            "model_loaded": False,
            "fps": 0.0,
            "latency_ms": 0.0,
            "detections": 0,
            "target": False,
            "message": "未启动",
            "error": "",
        }

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="aim-engine",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout=2.0):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._thread = None
        self.status["running"] = False
        self.status["message"] = "已停止"

    def _safe_log(self, message):
        with self._log_lock:
            try:
                self.log(message)
            except Exception:
                pass

    def _status(self, **updates):
        self.status.update(updates)

    def _run(self):
        self._status(running=True, message="加载模型中...")
        try:
            detector = YoloV8Detector(self.model_path, self.settings)
        except Exception as error:
            self._status(running=False, model_loaded=False,
                         error=str(error), message="模型加载失败")
            self._safe_log(f"[瞄准] 模型加载失败: {error}")
            return

        self._status(model_loaded=True, message="运行中")
        self._safe_log(f"[瞄准] 模型已加载: {self.model_path.name}，"
                       f"ROI {self.settings.roi_size}px，"
                       f"瞄准点 {'头部' if self.settings.aim_point == 'head' else '胸口'}")
        try:
            probe = np.zeros((detector.input_size, detector.input_size, 3),
                             np.uint8)
            detector.infer(probe)
        except Exception as error:
            self._safe_log(f"[瞄准] 预热失败，继续尝试: {error}")

        last_error = ""
        while not self._stop_event.is_set():
            if not self.is_active():
                if last_error != "paused":
                    self._safe_log("[瞄准] 游戏不在前台/窗口不可用，已暂停")
                    last_error = "paused"
                self._selector.reset()
                self._status(message="暂停：游戏不在前台", target=False,
                             detections=0)
                time.sleep(0.2)
                continue

            rect = self.get_rect()
            if not rect:
                if last_error != "no-rect":
                    self._safe_log("[瞄准] 没找到游戏客户区，已暂停")
                    last_error = "no-rect"
                time.sleep(0.2)
                continue
            if last_error in ("paused", "no-rect"):
                self._safe_log("[瞄准] 已恢复瞄准")
            last_error = ""

            left, top, client_width, client_height = rect
            roi = min(int(self.settings.roi_size), client_width, client_height)
            roi = max(64, roi)
            roi_left = left + (client_width - roi) // 2
            roi_top = top + (client_height - roi) // 2

            started = time.perf_counter()
            frame = self._capture.grab(roi_left, roi_top, roi, roi)
            if frame is None:
                if last_error != "capture":
                    self._safe_log("[瞄准] 截屏失败，检查是否窗口化/未遮挡")
                    last_error = "capture"
                time.sleep(0.2)
                continue

            try:
                detections = detector.infer(frame)
            except Exception as error:
                self._safe_log(f"[瞄准] 推理失败: {error}")
                self._status(error=str(error), message="推理失败")
                time.sleep(0.5)
                continue

            # 画面里若出现纯绿色标记框，直接当作爬行态，避免模型漏判
            overlay_crawl = find_overlay_crawl_boxes(frame)
            if overlay_crawl:
                detections = detections + overlay_crawl

            center = (roi / 2.0, roi / 2.0)
            target = self._selector.select(
                detections, center, self.settings.aim_point,
                self.settings.conf)
            if target is None:
                self._status(target=False, detections=len(detections),
                             message="未发现可打目标")
                self._sleep_rest(started, 0.02)
                continue

            # infer 返回的是 ROI 原始像素坐标，误差直接就是客户区像素
            error_x = target.anchor_x - center[0]
            error_y = target.anchor_y - center[1]
            counts_x, counts_y = compute_step(error_x, error_y, self.settings)
            moved = True
            if counts_x or counts_y:
                moved = mouse_relative_move(counts_x, counts_y)
            latency_ms = (time.perf_counter() - started) * 1000.0
            if not moved:
                self._status(error="SendInput 失败", message="鼠标输入失败")
                self._safe_log("[瞄准] SendInput 发送失败，停止瞄准")
                break

            instant_fps = 1000.0 / max(latency_ms, 0.1)
            self._fps = instant_fps if self._fps <= 0 else \
                self._fps * 0.8 + instant_fps * 0.2
            self._status(target=True, detections=len(detections),
                         latency_ms=latency_ms, fps=self._fps,
                         message="运行中", error="")
            self._maybe_log(len(detections), target, error_x, error_y,
                            latency_ms, counts_x, counts_y)
            self._sleep_rest(started, 0.01)

        self._status(running=False, target=False, message="已停止")
        self._safe_log("[瞄准] 已停止")

    def _sleep_rest(self, started, minimum):
        elapsed = time.perf_counter() - started
        time.sleep(max(minimum, 0.005 - elapsed))

    def _maybe_log(self, count, target, error_x, error_y, latency_ms,
                   counts_x, counts_y):
        now = time.time()
        if now - self._last_log_at < 2.0:
            return
        self._last_log_at = now
        cx, cy = target.detection.center
        self._safe_log(
            f"[瞄准] {self._fps:.1f}FPS 延迟{latency_ms:.0f}ms "
            f"检出{count} 目标({cx:.0f},{cy:.0f}) "
            f"误差({error_x:.0f},{error_y:.0f}) "
            f"移动({counts_x},{counts_y})")


def run_model_on_image(model_path, image_path, settings=None):
    """离线自测：对单张图跑模型并返回检测结果。"""
    settings = settings or AimSettings()
    detector = YoloV8Detector(model_path, settings)
    image = cv2.imread(str(image_path))
    if image is None:
        raise FileNotFoundError(image_path)
    if image.shape[0] != INPUT_SIZE or image.shape[1] != INPUT_SIZE:
        side = min(image.shape[:2])
        image = image[(image.shape[0] - side) // 2:(image.shape[0] + side) // 2,
                      (image.shape[1] - side) // 2:(image.shape[1] + side) // 2]
    return detector.infer(image)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="YOLOv8 瞄准模型离线自测")
    parser.add_argument("--model", default="assets/aim/yolov8n_aim.onnx")
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    found = run_model_on_image(args.model, args.image)
    for item in found:
        print(f"class={item.class_id} score={item.score:.3f} "
              f"box=({item.x1:.0f},{item.y1:.0f},{item.x2:.0f},{item.y2:.0f})")
    print(f"共 {len(found)} 个目标")
