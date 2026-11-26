# -*- coding: utf-8 -*-
"""把 ONNX 检测结果画到 val/训练图片上，方便肉眼核对。

用法：
    python tools/preview_aim.py --model assets/aim/yolov8n_aim.onnx \
        --images assets/dataset/images/val --count 6

输出在 assets/aim/previews/，绿框=enemy，红框=crawl，黄点=瞄准点，十字=准星。
"""

import argparse
import sys
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aim_engine import (CLASS_ENEMY, AimSettings, TargetSelector,
                        YoloV8Detector)


def draw(image, detections, target, aim_point):
    canvas = image.copy()
    for det in detections:
        color = (0, 200, 0) if det.class_id == CLASS_ENEMY else (0, 0, 220)
        cv2.rectangle(canvas, (int(det.x1), int(det.y1)),
                      (int(det.x2), int(det.y2)), color, 2)
        label = ("enemy" if det.class_id == CLASS_ENEMY else "crawl") \
            + f" {det.score:.2f}"
        cv2.putText(canvas, label, (int(det.x1), max(12, int(det.y1) - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)
    cv2.drawMarker(canvas, (canvas.shape[1] // 2, canvas.shape[0] // 2),
                   (0, 220, 220), cv2.MARKER_CROSS, 18, 1)
    if target is not None:
        color = (0, 255, 255) if target.detection.class_id == CLASS_ENEMY \
            else (0, 0, 255)
        cv2.circle(canvas, (int(target.anchor_x), int(target.anchor_y)),
                   4, color, -1)
        cv2.putText(canvas, f"aim:{aim_point}",
                    (int(target.anchor_x) + 6, int(target.anchor_y) - 6),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)
    return canvas


def main():
    parser = argparse.ArgumentParser(description="绘制瞄准模型检测结果")
    parser.add_argument("--model", default="assets/aim/yolov8n_aim.onnx")
    parser.add_argument("--images", default="assets/dataset/images/val")
    parser.add_argument("--count", type=int, default=6)
    parser.add_argument("--conf", type=float, default=0.35)
    parser.add_argument("--aim-point", default="chest")
    parser.add_argument("--output", default="assets/aim/previews")
    args = parser.parse_args()

    model = Path(args.model)
    if not model.is_absolute():
        model = ROOT / model
    images_dir = Path(args.images)
    if not images_dir.is_absolute():
        images_dir = ROOT / images_dir
    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.mkdir(parents=True, exist_ok=True)

    detector = YoloV8Detector(model, AimSettings(conf=args.conf))
    files = sorted(images_dir.glob("*.png"))[:min(args.count, 50)]
    if not files:
        raise SystemExit(f"没有找到图片: {images_dir}")
    for index, path in enumerate(files, 1):
        image = cv2.imread(str(path))
        if image is None:
            continue
        detections = detector.infer(image)
        selector = TargetSelector(min_box_px=20)
        target = selector.select(
            detections, (image.shape[1] / 2.0, image.shape[0] / 2.0),
            args.aim_point, args.conf)
        canvas = draw(image, detections, target, args.aim_point)
        out_path = output / f"preview_{index:02d}_{path.stem[-6:]}.jpg"
        cv2.imwrite(str(out_path), canvas, [cv2.IMWRITE_JPEG_QUALITY, 90])
        anchor = "无" if target is None else \
            f"({target.anchor_x:.0f},{target.anchor_y:.0f})"
        print(f"{path.name}: 检出 {len(detections)} 个，瞄准点 {anchor} -> {out_path.name}")
    print(f"输出目录: {output}")


if __name__ == "__main__":
    main()
