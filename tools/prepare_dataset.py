# -*- coding: utf-8 -*-
r"""把 assets 下带红/绿标注框的回放截图整理成 YOLO 数据集。

颜色约定（由用户确认）：
    红框 = enemy，正常可打的怪物
    绿框 = crawl，趴地/爬行等攻击无效状态，运行时跳过瞄准

处理流程：
    1. 从截图里提取红色、绿色矩形框并去重；
    2. 只把框线附近的有色像素 inpaint 掉，保留怪物本体和游戏 UI；
    3. 以屏幕中心裁 640x640（1024x768 下为 x 192-832、y 64-704），
       训练和实时瞄准使用同一视野；
    4. 按时间顺序最后 12 帧做验证集，其余做训练集；
    5. 输出 YOLO txt、data.yaml、复核拼图和统计信息。

用法（使用内置运行时即可）：
    C:\Users\libo\AppData\Local\CFMacro\runtime\python.exe tools\prepare_dataset.py
"""

import json
import shutil
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
OUT = ASSETS / "dataset"
CROP_SIZE = 640
MIN_VISIBLE_RATIO = 0.45
MIN_VISIBLE_SIDE = 16
VAL_FRAMES = 12

CLASS_NAMES = {0: "enemy", 1: "crawl"}
DRAW_COLORS = {0: (40, 40, 255), 1: (40, 220, 40)}  # BGR：红=enemy，绿=crawl


def color_masks(image):
    # OpenCV 读入为 BGR
    b = image[:, :, 0].astype(np.int16)
    g = image[:, :, 1].astype(np.int16)
    r = image[:, :, 2].astype(np.int16)
    red = ((r > 180) & (g < 70) & (b < 70)).astype(np.uint8)
    green = ((g > 170) & (r < 90) & (b < 90)).astype(np.uint8)
    return red, green


def _line_segments(mask, min_len=25):
    """提取长横线/竖线，并把相邻同 x 范围的横线合并成带粗细的线段。"""
    height, width = mask.shape
    horizontal = []
    vertical = []
    for y in range(height):
        idx = np.flatnonzero(mask[y])
        if len(idx) == 0:
            continue
        for run in np.split(idx, np.where(np.diff(idx) > 1)[0] + 1):
            if len(run) >= min_len:
                horizontal.append((y, int(run[0]), int(run[-1])))
    for x in range(width):
        idx = np.flatnonzero(mask[:, x])
        if len(idx) == 0:
            continue
        for run in np.split(idx, np.where(np.diff(idx) > 1)[0] + 1):
            if len(run) >= min_len:
                vertical.append((x, int(run[0]), int(run[-1])))

    def collapse(lines):
        merged = []
        for item in sorted(lines):
            for i, current in enumerate(merged):
                pos, start, end, thickness = current
                if abs(item[0] - (pos + thickness - 1)) <= 1 and \
                        abs(item[1] - start) <= 2 and abs(item[2] - end) <= 2:
                    merged[i] = (min(pos, item[0]), start, end, thickness + 1)
                    break
            else:
                merged.append((item[0], item[1], item[2], 1))
        return merged

    return collapse(horizontal), collapse(vertical)


def detect_rectangles(mask):
    """把长横线按上下配对成矩形，要求左右竖线基本完整，返回 [x,y,w,h,thickness]。"""
    horizontal, vertical = _line_segments(mask)
    candidates = []
    for i, (top, left, right, top_thickness) in enumerate(horizontal):
        for bottom, left2, right2, bottom_thickness in horizontal[i + 1:]:
            if abs(left - left2) > 4 or abs(right - right2) > 4:
                continue
            if not 24 <= bottom - top <= 520:
                continue
            has_left = any(
                abs(x - left) <= 4 and y1 <= top + 6 and y2 + t >= bottom - 6
                for x, y1, y2, t in vertical
            )
            has_right = any(
                abs(x - right) <= 4 and y1 <= top + 6 and y2 + t >= bottom - 6
                for x, y1, y2, t in vertical
            )
            if has_left and has_right:
                candidates.append([left, top, right - left, bottom - top,
                                   max(top_thickness, bottom_thickness, 1)])
            break

    unique = []
    for box in candidates:
        if not any(
            abs(box[0] - old[0]) < 10 and abs(box[1] - old[1]) < 10 and
            abs(box[2] - old[2]) < 12 and abs(box[3] - old[3]) < 12
            for old in unique
        ):
            unique.append(box)
    return unique


def extract_labels(image):
    """返回 [(class_id, [x,y,w,h,thickness]), ...]；绿框和红框分开处理。"""
    red, green = color_masks(image)
    labels = []
    for box in detect_rectangles(red):
        labels.append((0, box))
    for box in detect_rectangles(green):
        labels.append((1, box))
    return labels, red, green


def paint_overlay_mask(shape, labels, red_mask, green_mask):
    """只遮盖矩形框线附近的有色像素，避免把怪物身上的红色/绿色特效一起抹掉。"""
    mask = np.zeros(shape[:2], np.uint8)
    for class_id, (x, y, w, h, thickness) in labels:
        band = max(3, int(thickness) + 3)
        colored = red_mask if class_id == 0 else green_mask
        band_mask = np.zeros(shape[:2], np.uint8)
        x1, y1 = max(0, x - band), max(0, y - band)
        x2, y2 = min(shape[1] - 1, x + w + band), min(shape[0] - 1, y + h + band)
        cv2.rectangle(band_mask, (x1, y1), (x2, y2), 255, -1)
        cv2.rectangle(band_mask, (x + band, y + band),
                      (x + w - band, y + h - band), 0, -1)
        mask = cv2.bitwise_or(mask, cv2.bitwise_and(colored * 255, band_mask))
    if mask.any():
        mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=2)
    return mask


def clean_image(image, labels, red_mask, green_mask):
    mask = paint_overlay_mask(image.shape, labels, red_mask, green_mask)
    if not mask.any():
        return image.copy()
    return cv2.inpaint(image, mask, 3, cv2.INPAINT_TELEA)


def crop_and_clip(labels, size, crop_size):
    """按中心裁剪并把框转换到裁剪图坐标；返回 (class_id, x1,y1,x2,y2) 列表。"""
    height, width = size
    offset_x = max(0, (width - crop_size) // 2)
    offset_y = max(0, (height - crop_size) // 2)
    kept = []
    for class_id, (x, y, w, h, _thickness) in labels:
        x1, y1, x2, y2 = x, y, x + w, y + h
        cx1, cy1 = max(x1, offset_x), max(y1, offset_y)
        cx2, cy2 = min(x2, offset_x + crop_size), min(y2, offset_y + crop_size)
        if cx2 <= cx1 or cy2 <= cy1:
            continue
        visible_ratio = ((cx2 - cx1) * (cy2 - cy1)) / float(w * h)
        if visible_ratio < MIN_VISIBLE_RATIO:
            continue
        if cx2 - cx1 < MIN_VISIBLE_SIDE or cy2 - cy1 < MIN_VISIBLE_SIDE:
            continue
        kept.append((class_id, cx1 - offset_x, cy1 - offset_y,
                     cx2 - offset_x, cy2 - offset_y))
    return kept


def yolo_lines(boxes, crop_size):
    lines = []
    for class_id, x1, y1, x2, y2 in boxes:
        width = x2 - x1
        height = y2 - y1
        cx = (x1 + x2) / 2.0 / crop_size
        cy = (y1 + y2) / 2.0 / crop_size
        lines.append(f"{class_id} {cx:.6f} {cy:.6f} "
                     f"{width / crop_size:.6f} {height / crop_size:.6f}")
    return lines


def draw_preview(image, labels):
    canvas = image.copy()
    for class_id, (x, y, w, h, _thickness) in labels:
        color = DRAW_COLORS[class_id]
        cv2.rectangle(canvas, (x, y), (x + w, y + h), color, 2)
        cv2.putText(canvas, CLASS_NAMES[class_id], (x, max(14, y - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
    return canvas


def make_contact_sheets(pairs, preview_dir, columns=4, thumb_width=512):
    """pairs = [(path, labels), ...]；生成 4xN 的复核拼图。"""
    preview_dir.mkdir(parents=True, exist_ok=True)
    thumb_height = thumb_width * 3 // 4
    rows = []
    current = []
    for path, labels in pairs:
        image = cv2.imread(str(path))
        image = draw_preview(image, labels)
        image = cv2.resize(image, (thumb_width, thumb_height))
        cv2.putText(image, path.name, (6, 18), cv2.FONT_HERSHEY_SIMPLEX,
                    0.45, (255, 255, 255), 1, cv2.LINE_AA)
        current.append(image)
        if len(current) == columns:
            rows.append(current)
            current = []
    if current:
        while len(current) < columns:
            current.append(np.zeros((thumb_height, thumb_width, 3), np.uint8))
        rows.append(current)

    for index in range(0, len(rows), 4):
        group = rows[index:index + 4]
        sheet = np.vstack([np.hstack(row) for row in group])
        target = preview_dir / f"contact_{index // 4 + 1:02d}.jpg"
        cv2.imwrite(str(target), sheet, [cv2.IMWRITE_JPEG_QUALITY, 88])


def main():
    frames = sorted(ASSETS.glob("shot_*.png"))
    if not frames:
        raise SystemExit(f"没有在 {ASSETS} 找到 shot_*.png")

    for sub in ["src", "images/train", "images/val",
                "labels/train", "labels/val", "previews"]:
        target = OUT / sub
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)

    val_names = {path.name for path in frames[-VAL_FRAMES:]}
    stats = {
        "frames": len(frames),
        "train": len(frames) - len(val_names),
        "val": len(val_names),
        "enemy": 0,
        "crawl": 0,
        "kept_enemy": 0,
        "kept_crawl": 0,
        "dropped_crawl": [],
    }
    preview_pairs = []

    for path in frames:
        image = cv2.imread(str(path))
        if image is None:
            raise SystemExit(f"读取失败: {path}")
        labels, red_mask, green_mask = extract_labels(image)
        if not labels:
            raise SystemExit(f"没有检出任何标注框: {path}")
        for class_id, _box in labels:
            stats["enemy" if class_id == 0 else "crawl"] += 1

        cleaned = clean_image(image, labels, red_mask, green_mask)
        cv2.imwrite(str(OUT / "src" / path.name), cleaned)
        preview_pairs.append((OUT / "src" / path.name, labels))

        boxes = crop_and_clip(labels, image.shape[:2], CROP_SIZE)
        kept_classes = [class_id for class_id, *_ in boxes]
        crawl_total = sum(1 for class_id, _ in labels if class_id == 1)
        crawl_kept = kept_classes.count(1)
        if crawl_kept < crawl_total:
            stats["dropped_crawl"].append(
                {"file": path.name, "total": crawl_total, "kept": crawl_kept}
            )
        stats["kept_enemy"] += kept_classes.count(0)
        stats["kept_crawl"] += crawl_kept

        split = "val" if path.name in val_names else "train"
        crop = cleaned[
            (image.shape[0] - CROP_SIZE) // 2:(image.shape[0] + CROP_SIZE) // 2,
            (image.shape[1] - CROP_SIZE) // 2:(image.shape[1] + CROP_SIZE) // 2,
        ]
        cv2.imwrite(str(OUT / "images" / split / path.name), crop)
        lines = yolo_lines(boxes, CROP_SIZE)
        (OUT / "labels" / split / (path.stem + ".txt")).write_text(
            "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
        )

    yaml_path = OUT / "data.yaml"
    yaml_path.write_text(
        f"path: {OUT.as_posix()}\n"
        f"train: images/train\n"
        f"val: images/val\n"
        f"names:\n"
        f"  0: enemy\n"
        f"  1: crawl\n",
        encoding="utf-8",
    )

    make_contact_sheets(preview_pairs, OUT / "previews")
    (OUT / "summary.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"数据集已写入: {OUT}")


if __name__ == "__main__":
    main()
