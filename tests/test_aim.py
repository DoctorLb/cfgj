"""自动瞄准核心逻辑的离线测试（不需要模型文件和游戏窗口）。

Run: python -m unittest tests.test_aim -v
"""
import unittest
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import cv2
import numpy as np

from aim_engine import (AimSettings, Detection, TargetSelector, aim_anchor,
                        compute_step, decode_predictions,
                        find_overlay_crawl_boxes, nms_class_aware)


def det(class_id, x1, y1, x2, y2, score=0.9):
    return Detection(class_id, x1, y1, x2, y2, score)


class DecodeTests(unittest.TestCase):
    def test_channels_first_output(self):
        # (1, 6, N)：通道为 cx,cy,w,h,enemy,crawl（真实模型 N=8400）
        output = np.zeros((1, 6, 100), np.float32)
        output[0, :, 0] = (320, 300, 80, 160, 0.9, 0.05)   # enemy 居中
        output[0, :, 1] = (100, 100, 40, 80, 0.1, 0.85)    # crawl
        output[0, :, 2] = (500, 500, 60, 120, 0.02, 0.01)  # 低于阈值
        found = decode_predictions(output, conf_thres=0.35, iou_thres=0.45)
        self.assertEqual(len(found), 2)
        enemy = next(d for d in found if d.class_id == 0)
        crawl = next(d for d in found if d.class_id == 1)
        self.assertAlmostEqual(enemy.x1, 280.0, places=3)
        self.assertAlmostEqual(enemy.y1, 220.0, places=3)
        self.assertAlmostEqual(enemy.x2, 360.0, places=3)
        self.assertAlmostEqual(enemy.y2, 380.0, places=3)
        self.assertAlmostEqual(enemy.score, 0.9, places=3)
        self.assertAlmostEqual(crawl.x1, 80.0, places=3)

    def test_anchors_first_output(self):
        # (1, N, 6)：转置后的输出也能解析
        output = np.zeros((1, 100, 6), np.float32)
        output[0, 0] = (320, 320, 100, 200, 0.8, 0.1)
        output[0, 1] = (200, 200, 50, 60, 0.9, 0.0)
        found = decode_predictions(output, conf_thres=0.35, iou_thres=0.45)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0].class_id, 0)

    def test_normalized_boxes(self):
        output = np.zeros((1, 6, 100), np.float32)
        output[0, :, 0] = (0.5, 0.5, 0.25, 0.5, 0.9, 0.0)
        found = decode_predictions(output, conf_thres=0.35, iou_thres=0.45)
        self.assertEqual(len(found), 1)
        self.assertAlmostEqual(found[0].x2 - found[0].x1, 160.0, places=3)
        self.assertAlmostEqual(found[0].y2 - found[0].y1, 320.0, places=3)

    def test_nms_is_class_aware(self):
        boxes = np.array([[0, 0, 100, 100],
                          [2, 2, 102, 102],
                          [0, 0, 100, 100]], np.float32)
        scores = np.array([0.9, 0.8, 0.7], np.float32)
        classes = np.array([0, 0, 1], np.float32)
        keep = nms_class_aware(boxes, scores, classes, 0.45)
        self.assertEqual(sorted(keep), [0, 2])


class AnchorTests(unittest.TestCase):
    def test_chest_and_head_ratio(self):
        box = det(0, 100, 100, 200, 300)  # 高 200
        chest = aim_anchor(box, "chest")
        head = aim_anchor(box, "head")
        self.assertAlmostEqual(chest[0], 150.0)
        self.assertAlmostEqual(chest[1], 160.0)  # 100 + 200*0.30
        self.assertAlmostEqual(head[1], 140.0)   # 100 + 200*0.20

    def test_unknown_point_falls_back_to_chest(self):
        box = det(0, 0, 0, 100, 100)
        self.assertAlmostEqual(aim_anchor(box, "waist")[1], 30.0)


class SelectorTests(unittest.TestCase):
    def setUp(self):
        self.selector = TargetSelector(min_box_px=20)
        self.crosshair = (320.0, 320.0)

    def test_skips_crawl_class(self):
        crawl = det(1, 300, 300, 360, 420)
        self.assertIsNone(self.selector.select([crawl], self.crosshair))

    def test_enemy_overlapping_crawl_is_suppressed(self):
        enemy = det(0, 300, 300, 360, 420, 0.9)
        crawl = det(1, 295, 295, 365, 425, 0.8)
        self.assertIsNone(self.selector.select([enemy, crawl], self.crosshair))

    def test_picks_nearest_to_crosshair(self):
        far = det(0, 500, 400, 560, 520, 0.9)
        near = det(0, 300, 300, 360, 420, 0.6)
        chosen = self.selector.select([far, near], self.crosshair)
        self.assertIs(chosen.detection, near)

    def test_sticky_keeps_previous_target(self):
        first = det(0, 300, 300, 360, 420, 0.9)
        self.selector.select([first], self.crosshair)
        moved = det(0, 305, 302, 365, 422, 0.85)  # 轻微抖动
        closer = det(0, 200, 200, 260, 320, 0.95)  # 新目标更近
        chosen = self.selector.select([moved, closer], self.crosshair)
        self.assertIs(chosen.detection, moved)

    def test_sticky_releases_when_target_gone(self):
        first = det(0, 300, 300, 360, 420, 0.9)
        self.selector.select([first], self.crosshair)
        other = det(0, 100, 100, 160, 220, 0.8)
        chosen = self.selector.select([other], self.crosshair)
        self.assertIs(chosen.detection, other)

    def test_tiny_boxes_ignored(self):
        tiny = det(0, 300, 300, 310, 315, 0.9)
        self.assertIsNone(self.selector.select([tiny], self.crosshair))

    def test_low_conf_enemy_ignored(self):
        weak = det(0, 300, 300, 360, 420, 0.2)
        self.assertIsNone(self.selector.select([weak], self.crosshair, conf=0.35))


class OverlayTests(unittest.TestCase):
    def test_green_rectangle_is_crawl(self):
        frame = np.zeros((640, 640, 3), np.uint8)
        cv2.rectangle(frame, (200, 300), (260, 380), (0, 255, 0), 2)
        boxes = find_overlay_crawl_boxes(frame)
        self.assertEqual(len(boxes), 1)
        box = boxes[0]
        self.assertEqual(box.class_id, 1)
        self.assertLessEqual(abs(box.x1 - 200), 4)
        self.assertLessEqual(abs(box.y1 - 300), 4)

    def test_no_green_returns_empty(self):
        frame = np.zeros((640, 640, 3), np.uint8)
        self.assertEqual(find_overlay_crawl_boxes(frame), [])

    def test_green_dot_too_small(self):
        frame = np.zeros((640, 640, 3), np.uint8)
        cv2.circle(frame, (320, 320), 3, (0, 255, 0), -1)
        self.assertEqual(find_overlay_crawl_boxes(frame), [])

    def test_enemy_inside_green_box_is_skipped(self):
        frame = np.zeros((640, 640, 3), np.uint8)
        cv2.rectangle(frame, (200, 300), (260, 380), (0, 255, 0), 2)
        overlay = find_overlay_crawl_boxes(frame)
        enemy = det(0, 205, 305, 255, 375, 0.9)
        selector = TargetSelector(min_box_px=20)
        self.assertIsNone(selector.select([enemy] + overlay, (320.0, 320.0)))


class StepTests(unittest.TestCase):
    def test_deadzone(self):
        settings = AimSettings(deadzone_px=4, smoothing=0.5, max_step_px=80)
        self.assertEqual(compute_step(3, -4, settings), (0, 0))
        self.assertEqual(compute_step(0, 0, settings), (0, 0))

    def test_smoothing_and_gain(self):
        settings = AimSettings(deadzone_px=2, smoothing=0.5,
                               max_step_px=80, gain_x=1.0, gain_y=2.0)
        self.assertEqual(compute_step(20, 10, settings), (10, 10))

    def test_max_step_clamp(self):
        settings = AimSettings(deadzone_px=2, smoothing=1.0,
                               max_step_px=30, gain_x=1.0, gain_y=1.0)
        self.assertEqual(compute_step(500, -500, settings), (30, -30))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    unittest.main(verbosity=2)
