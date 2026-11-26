# -*- coding: utf-8 -*-
"""离线评估瞄准 ONNX 模型：val 集精度/召回、选靶命中率、推理延迟。

用法（用训练环境或任意带 cv2+numpy 的 Python）：
    python tools/evaluate_aim.py --model assets/aim/yolov8n_aim.onnx

标签是 YOLO 格式（class cx cy w h，已归一化），类别 0=enemy，1=crawl。
本脚本只做离线评估，不能代替真机验收。
"""

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aim_engine import (CLASS_CRAWL, CLASS_ENEMY, INPUT_SIZE, AimSettings,
                        TargetSelector, YoloV8Detector)

CLASS_NAMES = {CLASS_ENEMY: "enemy", CLASS_CRAWL: "crawl"}


def load_gt(label_path, width, height):
    """读取 YOLO 标签，返回 [(class_id, (x1, y1, x2, y2)), ...]。"""
    boxes = []
    if not label_path.is_file():
        return boxes
    for line in label_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 5:
            continue
        cls, cx, cy, bw, bh = int(parts[0]), *map(float, parts[1:])
        boxes.append((cls, ((cx - bw / 2) * width, (cy - bh / 2) * height,
                            (cx + bw / 2) * width, (cy + bh / 2) * height)))
    return boxes


def iou(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area_a + area_b - inter)


def greedy_match(preds, gts, iou_thres=0.5):
    """同类贪心匹配，返回 (tp, fp, fn)。"""
    used = set()
    tp = fp = 0
    for det in sorted(preds, key=lambda d: -d.score):
        best_iou, best_index = 0.0, -1
        for index, (cls, box) in enumerate(gts):
            if index in used or cls != det.class_id:
                continue
            overlap = iou((det.x1, det.y1, det.x2, det.y2), box)
            if overlap > best_iou:
                best_iou, best_index = overlap, index
        if best_iou >= iou_thres and best_index >= 0:
            used.add(best_index)
            tp += 1
        else:
            fp += 1
    return tp, fp, len(gts) - len(used)


def evaluate_at(detector, images, conf, iou_thres=0.5, selector_conf=None):
    totals = {CLASS_ENEMY: [0, 0, 0], CLASS_CRAWL: [0, 0, 0]}
    selector_hits = selector_total = 0
    latencies = []
    for image_path, label_path in images:
        frame = cv2.imread(str(image_path))
        if frame is None:
            continue
        started = time.perf_counter()
        detections = detector.infer(frame, conf=conf)
        latencies.append((time.perf_counter() - started) * 1000.0)
        gts = load_gt(label_path, frame.shape[1], frame.shape[0])
        for class_id in (CLASS_ENEMY, CLASS_CRAWL):
            preds = [d for d in detections if d.class_id == class_id]
            tps, fps, fns = greedy_match(preds, [g for g in gts if g[0] == class_id],
                                         iou_thres)
            totals[class_id][0] += tps
            totals[class_id][1] += fps
            totals[class_id][2] += fns

        # 选靶：中心准星，检查选中框是否落在真值 enemy 上（crawl 不应被选中）
        enemy_gts = [g for g in gts if g[0] == CLASS_ENEMY]
        if enemy_gts:
            selector = TargetSelector(min_box_px=20)
            target = selector.select(
                detections, (INPUT_SIZE / 2.0, INPUT_SIZE / 2.0),
                "chest", conf if selector_conf is None else selector_conf)
            selector_total += 1
            if target is not None:
                chosen = (target.detection.x1, target.detection.y1,
                          target.detection.x2, target.detection.y2)
                if any(iou(chosen, box) >= 0.5 for _, box in enemy_gts):
                    selector_hits += 1
    return totals, selector_hits, selector_total, latencies


def main():
    parser = argparse.ArgumentParser(description="评估瞄准 ONNX 模型")
    parser.add_argument("--model", default="assets/aim/yolov8n_aim.onnx")
    parser.add_argument("--dataset", default="assets/dataset")
    parser.add_argument("--split", default="val")
    parser.add_argument("--conf", type=float, default=0.35)
    parser.add_argument("--output", default="assets/aim/eval_v0.json")
    args = parser.parse_args()

    model_path = Path(args.model)
    if not model_path.is_absolute():
        model_path = ROOT / model_path
    dataset = Path(args.dataset)
    if not dataset.is_absolute():
        dataset = ROOT / dataset
    image_dir = dataset / "images" / args.split
    label_dir = dataset / "labels" / args.split
    images = [(p, label_dir / (p.stem + ".txt"))
              for p in sorted(image_dir.glob("*.png"))]
    if not images:
        raise SystemExit(f"没有找到图片: {image_dir}")

    settings = AimSettings(conf=args.conf)
    detector = YoloV8Detector(model_path, settings)
    sweep = []
    for conf in (0.20, 0.25, 0.30, 0.35, 0.40, 0.50):
        totals, hits, total, latencies = evaluate_at(detector, images, conf)
        row = {"conf": conf}
        for class_id, name in CLASS_NAMES.items():
            tp, fp, fn = totals[class_id]
            precision = tp / (tp + fp) if tp + fp else None
            recall = tp / (tp + fn) if tp + fn else None
            row[name] = {"tp": tp, "fp": fp, "fn": fn,
                         "precision": precision, "recall": recall}
        row["selector_hit_rate"] = (hits / total) if total else None
        row["selector_samples"] = total
        row["latency_ms_mean"] = statistics.mean(latencies)
        row["latency_ms_p95"] = sorted(latencies)[max(
            0, int(len(latencies) * 0.95) - 1)]
        sweep.append(row)
        print(f"conf={conf:.2f} "
              f"enemy P/R={fmt(row['enemy']['precision'])}/{fmt(row['enemy']['recall'])} "
              f"crawl P/R={fmt(row['crawl']['precision'])}/{fmt(row['crawl']['recall'])} "
              f"选靶命中={fmt(row['selector_hit_rate'])} "
              f"延迟均值={row['latency_ms_mean']:.0f}ms")

    result = {
        "model": str(model_path),
        "split": args.split,
        "images": len(images),
        "iou_threshold": 0.5,
        "sweep": sweep,
        "note": "crawl 类只有训练集里 3 个样本，val 集没有 crawl，crawl 指标不具代表性",
    }
    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False),
                      encoding="utf-8")
    print(f"评估结果已写入 {output}")


def fmt(value):
    return "—" if value is None else f"{value:.2f}"


if __name__ == "__main__":
    main()
