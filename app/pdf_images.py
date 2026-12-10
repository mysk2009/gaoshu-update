# -*- coding: utf-8 -*-
"""Extract figure regions from text-layer PDFs and attach them by geometry."""
import argparse
import json
import math
import os
import re

import pymupdf

from app import paths


QUESTION_START_RE = re.compile(
    r"^\s*(?:(\d{1,3})\s*[.、．)]|[（(](\d{1,2})[）)])"
)
QID_RE = re.compile(r"\bGS\d{1,2}-\d{1,3}-\d{4}\b", re.I)
MIN_FIGURE_SIDE = 40.0
VECTOR_MERGE_GAP = 6.0
MAX_ASSIGN_GAP = 30.0
CROP_PADDING = 3.0
MAX_DRAWING_PAGE_SCALE = 1.5
FULL_PAGE_FILL_RATIO = 0.95
PURE_WHITE_FILL_RATIO = 0.60
PURE_WHITE_CHANNEL = 0.98
MAX_FIGURE_PAGE_RATIO = 0.80


def _bbox(value):
    if hasattr(value, "x0"):
        return (
            float(value.x0), float(value.y0),
            float(value.x1), float(value.y1),
        )
    return tuple(float(part) for part in value[:4])


def _rect_distance(left, right):
    lx0, ly0, lx1, ly1 = left
    rx0, ry0, rx1, ry1 = right
    gap_x = max(lx0 - rx1, rx0 - lx1, 0.0)
    gap_y = max(ly0 - ry1, ry0 - ly1, 0.0)
    return math.hypot(gap_x, gap_y)


def _union_rect(a, b):
    return (
        min(a[0], b[0]), min(a[1], b[1]),
        max(a[2], b[2]), max(a[3], b[3]),
    )


def _intersect_rect(left, right):
    rect = (
        max(left[0], right[0]), max(left[1], right[1]),
        min(left[2], right[2]), min(left[3], right[3]),
    )
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        return None
    return rect


def _rect_area(rect):
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


def _same_color(left, right):
    if left is None or right is None:
        return left is right
    try:
        if len(left) != len(right):
            return False
        return all(abs(float(a) - float(b)) <= 1e-3 for a, b in zip(left, right))
    except (TypeError, ValueError):
        return False


def _is_pure_white(fill):
    try:
        return len(fill) >= 3 and all(
            float(channel) >= PURE_WHITE_CHANNEL for channel in fill[:3]
        )
    except (TypeError, ValueError):
        return False


def _drawing_rect_in_page(drawing, page):
    """Drop oversized formula boxes and page-sized fill backgrounds."""
    rect = _bbox(drawing.get("rect") or drawing.get("bbox") or (0, 0, 0, 0))
    page_rect = _bbox(page.rect)
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    page_width = page_rect[2] - page_rect[0]
    page_height = page_rect[3] - page_rect[1]
    if width <= 0 or height <= 0:
        return None
    if (
        width > page_width * MAX_DRAWING_PAGE_SCALE
        or height > page_height * MAX_DRAWING_PAGE_SCALE
    ):
        return None
    clipped = _intersect_rect(rect, page_rect)
    if clipped is None:
        return None

    fill = drawing.get("fill")
    color = drawing.get("color")
    if fill:
        area_ratio = _rect_area(clipped) / max(1.0, _rect_area(page_rect))
        no_stroke = color is None or not color or _same_color(color, fill)
        if area_ratio >= FULL_PAGE_FILL_RATIO and no_stroke:
            return None
        if _is_pure_white(fill) and area_ratio >= PURE_WHITE_FILL_RATIO:
            return None
    return clipped


def _cluster_rects(rects, threshold=VECTOR_MERGE_GAP):
    if not rects:
        return []
    parent = list(range(len(rects)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for left_index in range(len(rects)):
        for right_index in range(left_index + 1, len(rects)):
            if _rect_distance(rects[left_index], rects[right_index]) <= threshold:
                union(left_index, right_index)

    groups = {}
    for index, rect in enumerate(rects):
        root = find(index)
        groups[root] = _union_rect(groups[root], rect) if root in groups else rect
    return list(groups.values())


def _is_figure_bbox(rect, page_width, page_height=None):
    x0, y0, x1, y1 = rect
    width, height = x1 - x0, y1 - y0
    if width <= MIN_FIGURE_SIDE or height <= MIN_FIGURE_SIDE:
        return False
    if page_height is not None:
        page_area = max(1.0, page_width * page_height)
        if width * height / page_area >= MAX_FIGURE_PAGE_RATIO:
            return False
    # Full-width rules are page furniture, not figures.
    if width >= page_width * 0.75 and height < 12:
        return False
    return True


def extract_page_images(page):
    """Return raster and clustered vector figure boxes on one page."""
    page_width = float(page.rect.width)
    page_height = float(page.rect.height)
    images = []
    seen = set()
    try:
        raster_info = page.get_image_info(xrefs=True)
    except Exception:
        raster_info = []
    for info in raster_info:
        rect = _bbox(info.get("bbox") or (0, 0, 0, 0))
        key = tuple(round(value, 3) for value in rect)
        if key in seen or not _is_figure_bbox(rect, page_width, page_height):
            continue
        seen.add(key)
        images.append({"bbox": rect, "kind": "raster"})

    vector_rects = []
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for drawing in drawings:
        rect = _drawing_rect_in_page(drawing, page)
        if rect is not None:
            vector_rects.append(rect)
    for rect in _cluster_rects(vector_rects):
        if not _is_figure_bbox(rect, page_width, page_height):
            continue
        key = ("vector",) + tuple(round(value, 3) for value in rect)
        if key in seen:
            continue
        seen.add(key)
        images.append({"bbox": rect, "kind": "vector"})
    return images


def _ocr_text_blocks(page):
    """扫描件没有文字层：用本地 OCR 的识别块顶替，保持同样的数据结构。"""
    from app import ocr as ocr_mod
    if not ocr_mod.available():
        return []
    try:
        result = ocr_mod.ocr_page(page, dpi=200)
    except Exception:
        return []
    blocks = []
    for item in result.get("blocks") or []:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        bbox = item.get("bbox") or [0, 0, 0, 0]
        blocks.append({
            "x0": float(bbox[0]), "y0": float(bbox[1]),
            "x1": float(bbox[2]), "y1": float(bbox[3]),
            "text": text,
        })
    return blocks


_MATH_WORDS = {
    "sin", "cos", "tan", "cot", "sec", "csc", "lim", "log", "ln", "exp",
    "max", "min", "arc", "sup", "inf", "dt", "dx", "dy", "dz", "du", "dv",
}


def _has_prose(text):
    """这块文字像不像人话（中文或英文句子），而不是公式碎片。"""
    value = str(text or "")
    if len(re.findall(r"[\u3400-\u9fff]", value)) >= 2:
        return True
    words = [word.lower() for word in re.findall(r"[A-Za-z]{2,}", value)]
    return len([word for word in words if word not in _MATH_WORDS]) >= 2


def _starts_question(text_blocks, index, lookahead=3, left_margin=None, tol=8.0):
    """判断这块“题号行”是不是新题开头。

    两条一起用：
    1) 版式：真题号顶在版心左边界（分式的分母、解答里的（1）（2）会缩进或居中）；
    2) 内容：后面一两块是人话，不是公式碎片。
    """
    block = text_blocks[index]
    if left_margin is not None and float(block.get("x0") or 0.0) - left_margin > tol:
        return False
    remainder = QUESTION_START_RE.sub("", str(block.get("text") or ""), count=1)
    if _has_prose(remainder):
        return True
    for following in text_blocks[index + 1: index + 1 + lookahead]:
        if _has_prose(following.get("text")):
            return True
    return False


def split_question_blocks(page, force_ocr=False, carry_number=None):
    """Split one page into vertical question intervals using text blocks.

    force_ocr=True 或该页没有文字层时，改用 OCR 的识别块（扫描件）。
    """
    text_blocks = []
    try:
        for block in page.get_text("blocks"):
            text = str(block[4] or "").strip()
            if not text:
                continue
            text_blocks.append({
                "x0": float(block[0]),
                "y0": float(block[1]),
                "x1": float(block[2]),
                "y1": float(block[3]),
                "text": text,
            })
    except Exception:
        text_blocks = []

    if force_ocr or not text_blocks:
        ocr_blocks = _ocr_text_blocks(page)
        if ocr_blocks:
            text_blocks = ocr_blocks

    text_blocks.sort(key=lambda item: (item["y0"], item["x0"]))

    starts = []
    # 上一页最后一题的题号：跨页续下来的页里“（1）（2）”这类小标号不能被当成题号
    last_number = int(carry_number or 0)
    left_margin = min((float(b.get("x0") or 0.0) for b in text_blocks), default=None)
    for index, block in enumerate(text_blocks):
        match = QUESTION_START_RE.match(block["text"])
        if not match:
            continue
        number = int(match.group(1) or match.group(2))
        if number <= last_number:
            continue
        # 解答里的分式会把分母单独排一行（“1/4”后面的 4、），不能当题号：
        # 真题号后面一两块一定是人话。
        if not _starts_question(text_blocks, index, left_margin=left_margin):
            continue
        starts.append({"number": number, "y0": block["y0"], "text": block["text"]})
        last_number = number

    if not starts:
        return [{
            "number": carry_number,
            "y0": 0.0,
            "y1": float(page.rect.height),
            "text": str(page.get_text("text") or ""),
            "_fallback": True,
        }]

    blocks = []
    for index, start in enumerate(starts):
        y1 = starts[index + 1]["y0"] if index + 1 < len(starts) else float(page.rect.height)
        body = [
            block["text"] for block in text_blocks
            if block["y0"] >= start["y0"] and block["y0"] < y1
        ]
        blocks.append({
            "number": start["number"],
            "y0": start["y0"],
            "y1": y1,
            "text": "\n".join(body),
        })
    return blocks


def extract_scan_figures(page, blocks=None, min_side=40.0, min_area=2000.0, step=4.0):
    """扫描件（整页一张位图）里按"文字之外的空白区"切出图形块。

    做法：把文字块 bbox 当作已占用区域（有文字层用文字层，没有就用 OCR 块），
    逐横条扫描出横向空白段，连续横条上水平重叠 >= 70% 的空白段合并成一个矩形；
    起点就要求宽度达到版心的 15%，避免把行间缝隙切成图。最后按 IoU 去重、按面积过滤。
    """
    width = float(page.rect.width)
    height = float(page.rect.height)
    min_width = max(float(min_side), 0.15 * width)

    raw_blocks = []
    try:
        raw_blocks = [b for b in page.get_text("blocks") if str(b[4] or "").strip()]
    except Exception:
        raw_blocks = []
    boxes = []
    if raw_blocks:
        for block in raw_blocks:
            boxes.append((float(block[0]) - 2.0, float(block[1]) - 1.5,
                          float(block[2]) + 2.0, float(block[3]) + 1.5))
    else:
        for block in _ocr_text_blocks(page):
            if not str(block.get("text") or "").strip():
                continue
            boxes.append((float(block["x0"]) - 2.0, float(block["y0"]) - 1.5,
                          float(block["x1"]) + 2.0, float(block["y1"]) + 1.5))
    if not boxes:
        return []

    # 版心：文字实际占据的横向范围。空白区只在版心内找，页边距一律不算图。
    left_edge = min(box[0] for box in boxes)
    right_edge = max(box[2] for box in boxes)
    if right_edge - left_edge < min_width:
        return []
    min_width = max(float(min_side), 0.15 * (right_edge - left_edge))

    def free_intervals(y, y_next):
        covered = []
        for x0, by0, x1, by1 in boxes:
            if by1 <= y or by0 >= y_next:
                continue
            covered.append((max(left_edge, x0), min(right_edge, x1)))
        covered.sort()
        gaps = []
        cursor = left_edge
        for x0, x1 in covered:
            if x0 - cursor >= min_width:
                gaps.append([cursor, x0])
            cursor = max(cursor, x1)
        if right_edge - cursor >= min_width:
            gaps.append([cursor, right_edge])
        return gaps

    active = []      # 正在生长的矩形 [x0, y0, x1, y1]
    finished = []
    y = 0.0
    while y < height - 1:
        y_next = min(height, y + step)
        current = free_intervals(y, y_next)
        used = set()
        still_active = []
        for rect in active:
            best_index, best_ratio = None, 0.0
            for index, (gx0, gx1) in enumerate(current):
                overlap = min(rect[2], gx1) - max(rect[0], gx0)
                if overlap <= 0:
                    continue
                ratio = overlap / max(1.0, rect[2] - rect[0])
                if ratio >= 0.7 and ratio > best_ratio:
                    best_ratio, best_index = ratio, index
            if best_index is None:
                finished.append(rect)
            else:
                rect[3] = y_next
                used.add(best_index)
                still_active.append(rect)
        for index, (gx0, gx1) in enumerate(current):
            if index in used:
                continue
            still_active.append([gx0, y, gx1, y_next])
        active = still_active
        y = y_next
    finished.extend(active)

    def text_above(y0, gap=80.0):
        return any(box[3] <= y0 and y0 - box[3] <= gap for box in boxes)

    def text_below(y1, gap=80.0):
        return any(box[1] >= y1 and box[1] - y1 <= gap for box in boxes)

    def covered_area(x0, y0, x1, y1):
        total = 0.0
        for bx0, by0, bx1, by1 in boxes:
            ix0, iy0 = max(x0, bx0), max(y0, by0)
            ix1, iy1 = min(x1, bx1), min(y1, by1)
            if ix1 > ix0 and iy1 > iy0:
                total += (ix1 - ix0) * (iy1 - iy0)
        return total

    # 墨迹密度：真图区域有笔画，页边/行间空白几乎没有墨。72dpi 灰度足够判断。
    gray = None
    scale = 1.0
    try:
        scale = 72.0 / 72.0
        pix = page.get_pixmap(dpi=72, colorspace=pymupdf.csGRAY, alpha=False)
        gray = (pix.samples, pix.width, pix.height)
    except Exception:
        gray = None

    def ink_ratio(x0, y0, x1, y1):
        if not gray:
            return 1.0
        samples, gw, gh = gray
        ix0, iy0 = max(0, int(x0 * scale)), max(0, int(y0 * scale))
        ix1, iy1 = min(gw, int(x1 * scale)), min(gh, int(y1 * scale))
        if ix1 <= ix0 or iy1 <= iy0:
            return 0.0
        dark = 0
        total = 0
        for yy in range(iy0, iy1, 2):
            row = yy * gw
            for xx in range(ix0, ix1, 2):
                total += 1
                if samples[row + xx] < 160:
                    dark += 1
        return (dark / total) if total else 0.0

    candidates = []
    for x0, y0, x1, y1 in finished:
        w, h = float(x1) - float(x0), float(y1) - float(y0)
        if w < min_width or h < float(min_side) or w * h < min_area:
            continue
        if h > 0.92 * height:
            continue
        # 页边距、跨页空白不算图：上下附近必须有文字
        if not text_above(y0) or not text_below(y1):
            continue
        if covered_area(x0, y0, x1, y1) > 0.05 * w * h:
            continue
        ratio = ink_ratio(x0, y0, x1, y1)
        if not (0.01 <= ratio <= 0.55):
            continue
        candidates.append([x0, y0, x1, y1])

    candidates.sort(key=lambda rect: (rect[2] - rect[0]) * (rect[3] - rect[1]), reverse=True)
    kept = []
    for rect in candidates:
        duplicate = False
        for other in kept:
            ix0, iy0 = max(rect[0], other[0]), max(rect[1], other[1])
            ix1, iy1 = min(rect[2], other[2]), min(rect[3], other[3])
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            inter = (ix1 - ix0) * (iy1 - iy0)
            union = ((rect[2] - rect[0]) * (rect[3] - rect[1])
                     + (other[2] - other[0]) * (other[3] - other[1]) - inter)
            if union > 0 and inter / union >= 0.5:
                duplicate = True
                break
        if not duplicate:
            kept.append(rect)
    kept.sort(key=lambda rect: (rect[1], rect[0]))
    return [{"bbox": [round(v, 2) for v in rect], "kind": "scan-region"} for rect in kept]


_LAYOUT_ENGINE = None
_LAYOUT_ERROR = None
LAYOUT_FIGURE_LABELS = ("figure", "figure_caption", "table", "table_caption")


def layout_available():
    """版面分析模型是否可用（rapid_layout，PP-Structure 的 CDLA 模型，本地跑）。"""
    return _layout_engine() is not None


def _layout_engine():
    global _LAYOUT_ENGINE, _LAYOUT_ERROR
    if _LAYOUT_ENGINE is not None or _LAYOUT_ERROR is not None:
        return _LAYOUT_ENGINE
    try:
        from rapid_layout import RapidLayout  # noqa: WPS433
        _LAYOUT_ENGINE = RapidLayout()
    except Exception as exc:  # pragma: no cover
        _LAYOUT_ERROR = str(exc)
    return _LAYOUT_ENGINE


def layout_figures(page, dpi=150):
    """扫描页的图形区：交给版面模型分出 figure/table 区域，坐标换算回 PDF 点。

    比"按空白区几何猜"可靠：模型直接给区域类别，公式块、题号、页眉页脚不会被当成图。
    模型不可用时返回 None，调用方回落到几何法或跳过配图。
    """
    engine = _layout_engine()
    if engine is None:
        return None
    try:
        import numpy as np  # noqa: WPS433
    except Exception:
        return None
    try:
        pix = page.get_pixmap(dpi=dpi)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        if pix.n == 4:
            img = img[:, :, :3]
        out = engine(img)
    except Exception:
        return None

    scale = 72.0 / float(dpi)
    results = []
    for box, name, score in zip(getattr(out, "boxes", []) or [],
                                getattr(out, "class_names", []) or [],
                                getattr(out, "scores", []) or []):
        label = str(name)
        if label not in LAYOUT_FIGURE_LABELS and label != "equation":
            continue
        if float(score) < 0.35:
            continue
        x0, y0, x1, y1 = [float(v) * scale for v in box]
        width, height = x1 - x0, y1 - y0
        if width < 40 or height < 30:
            continue
        # 模型会把图形区误判成 equation：只有"够大够厚"的 equation 才当图，
        # 行内公式的高度一般不到 20pt，这样不会把公式切进配图。
        if label == "equation" and (width * height < 2500 or height < 40):
            continue
        results.append({
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "kind": "layout-" + str(name),
            "score": round(float(score), 3),
        })
    # 同一块图被切成 figure 与 figure_caption 两个框时，去掉高度重叠的标题框
    deduped = []
    for item in sorted(results, key=lambda r: -(r["bbox"][2] - r["bbox"][0]) * (r["bbox"][3] - r["bbox"][1])):
        box_a = item["bbox"]
        duplicate = False
        for kept in deduped:
            box_b = kept["bbox"]
            ix0, iy0 = max(box_a[0], box_b[0]), max(box_a[1], box_b[1])
            ix1, iy1 = min(box_a[2], box_b[2]), min(box_a[3], box_b[3])
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            inter = (ix1 - ix0) * (iy1 - iy0)
            area_a = (box_a[2] - box_a[0]) * (box_a[3] - box_a[1])
            if inter / max(1.0, area_a) >= 0.6:
                duplicate = True
                break
        if not duplicate:
            deduped.append(item)
    deduped.sort(key=lambda r: (r["bbox"][1], r["bbox"][0]))
    return deduped


def _vertical_gap(block, bbox):
    _x0, image_y0, _x1, image_y1 = bbox
    if image_y1 < block["y0"]:
        return block["y0"] - image_y1
    if image_y0 > block["y1"]:
        return image_y0 - block["y1"]
    return 0.0


def assign_images(blocks, images):
    """Assign every source image to at most one nearest question block."""
    ordered = sorted(enumerate(blocks), key=lambda item: (item[1]["y0"], item[0]))
    assigned = []
    for image_index, image in enumerate(images):
        bbox = _bbox(image["bbox"])
        center_y = (bbox[1] + bbox[3]) / 2.0
        inside = [
            (block_index, block) for block_index, block in ordered
            if block["y0"] <= center_y <= block["y1"]
        ]
        chosen = None
        gap = None
        if inside:
            chosen = min(
                inside,
                key=lambda item: (
                    item[1]["y1"] - item[1]["y0"],
                    abs(center_y - (item[1]["y0"] + item[1]["y1"]) / 2.0),
                    item[0],
                ),
            )
            gap = 0.0
        else:
            candidates = []
            for block_index, block in ordered:
                candidate_gap = _vertical_gap(block, bbox)
                if candidate_gap <= MAX_ASSIGN_GAP:
                    midpoint_distance = abs(
                        center_y - (block["y0"] + block["y1"]) / 2.0
                    )
                    candidates.append((
                        candidate_gap, midpoint_distance, block_index, block,
                    ))
            if candidates:
                candidate_gap, _midpoint, block_index, block = min(candidates)
                if len([item for item in candidates if item[0] == candidate_gap]) == 1:
                    chosen = (block_index, block)
                    gap = candidate_gap
        assigned.append({
            **image,
            "bbox": bbox,
            "question_index": chosen[0] if chosen else None,
            "question_no": chosen[1]["number"] if chosen else None,
            "gap": round(gap, 3) if gap is not None else None,
            "source_index": image_index,
        })

    by_question = {}
    for image in assigned:
        if image["question_index"] is not None:
            by_question.setdefault(image["question_index"], []).append(image)
    for group in by_question.values():
        group.sort(key=lambda image: (image["bbox"][1], image["bbox"][0]))
        for figure_index, image in enumerate(group, 1):
            image["figure_index"] = figure_index
    return assigned


def _safe_name(value):
    return re.sub(r"[^0-9A-Za-z._-]+", "_", str(value or "q")).strip("._") or "q"


def crop_and_save(doc, pno, bbox, qid, idx, out_dir):
    """Crop one 300-dpi PNG and return a project-relative path."""
    page = doc[int(pno) - 1]
    x0, y0, x1, y1 = _bbox(bbox)
    page_area = page.rect.width * page.rect.height
    area_ratio = ((x1 - x0) * (y1 - y0)) / max(1.0, page_area)
    if area_ratio >= MAX_FIGURE_PAGE_RATIO:
        return None
    clip = pymupdf.Rect(
        max(page.rect.x0, x0 - CROP_PADDING),
        max(page.rect.y0, y0 - CROP_PADDING),
        min(page.rect.x1, x1 + CROP_PADDING),
        min(page.rect.y1, y1 + CROP_PADDING),
    )
    os.makedirs(out_dir, exist_ok=True)
    filename = "%s-p%d-fig%d.png" % (_safe_name(qid), int(pno), int(idx))
    target = os.path.join(out_dir, filename)
    pixmap = page.get_pixmap(clip=clip, dpi=300, alpha=False)
    pixmap.save(target)
    return os.path.relpath(target, paths.RES_DIR).replace(os.sep, "/")


def _qid_hint(block, page_no):
    match = QID_RE.search(block.get("text") or "")
    if match:
        return match.group(0)
    if block.get("number") is None:
        return "p%d" % page_no
    return "p%d-q%d" % (page_no, block["number"])


def plan_pdf_images(pdf_path, out_dir):
    """Build a deterministic crop plan without writing files."""
    planned = []
    carry_number = None
    with pymupdf.open(pdf_path) as doc:
        for page_index, page in enumerate(doc):
            page_no = page_index + 1
            raw_text = ""
            try:
                raw_text = str(page.get_text("text") or "").strip()
            except Exception:
                raw_text = ""
            is_scan = len(raw_text) < 20
            blocks = split_question_blocks(page, force_ocr=is_scan, carry_number=carry_number)
            page_numbers = [b["number"] for b in blocks if b.get("number")]
            if page_numbers:
                carry_number = page_numbers[-1]
            if is_scan:
                images = layout_figures(page)
                if images is None:
                    images = extract_scan_figures(page, blocks)
            else:
                images = extract_page_images(page)
            if len(blocks) == 1 and blocks[0].get("_fallback"):
                images = []
            for image in assign_images(blocks, images):
                if image["question_index"] is None:
                    gap = None
                    hint = "unassigned-p%d" % page_no
                else:
                    block = blocks[image["question_index"]]
                    gap = image["gap"]
                    hint = _qid_hint(block, page_no)
                figure_index = image.get("figure_index")
                if figure_index is None:
                    figure_index = image["source_index"] + 1
                filename = "%s-p%d-fig%d.png" % (
                    _safe_name(hint), page_no, figure_index,
                )
                target = os.path.join(out_dir, filename)
                planned.append({
                    "qid_hint": hint,
                    "page": page_no,
                    "scan": is_scan,
                    "bbox": [round(value, 3) for value in image["bbox"]],
                    "file": os.path.relpath(
                        target, paths.RES_DIR
                    ).replace(os.sep, "/"),
                    "gap": gap,
                    "_figure_index": figure_index,
                })
    return planned


def attach_images_to_entries(pdf_path, entries, out_dir=None):
    """Crop planned figures into ``data/images`` and attach paths to questions."""
    if not entries:
        return 0
    out_dir = out_dir or paths.IMAGES_DIR
    by_number = {}
    for entry in entries:
        question = entry.get("question") or {}
        number = entry.get("number", entry.get("line"))
        if number is not None:
            by_number.setdefault(str(number), []).append(entry)

    attached = 0
    carry_number = None
    with pymupdf.open(pdf_path) as doc:
        for page_index, page in enumerate(doc):
            page_no = page_index + 1
            blocks = split_question_blocks(page, carry_number=carry_number)
            seen_numbers = [b["number"] for b in blocks if b.get("number")]
            if seen_numbers:
                carry_number = seen_numbers[-1]
            if len(blocks) == 1 and blocks[0].get("_fallback"):
                images = []
            else:
                images = assign_images(blocks, extract_page_images(page))
            for image in images:
                if image["question_index"] is None:
                    continue
                block = blocks[image["question_index"]]
                number = str(block.get("number"))
                targets = by_number.get(number) or []
                if not targets:
                    continue
                entry = targets[0]
                question = entry.get("question") or {}
                qid = question.get("id") or "p%d-q%s" % (page_no, number)
                relative = crop_and_save(
                    doc, page_no, image["bbox"], qid,
                    image["figure_index"], out_dir,
                )
                if relative is None:
                    continue
                names = list(question.get("images") or [])
                filename = os.path.basename(relative)
                if filename not in names:
                    names.append(filename)
                question["images"] = names
                attached += 1
    return attached


def ocr_page(page, dpi=200):
    """扫描件的 OCR 入口：转给 app.ocr（RapidOCR/PP-OCR 本地模型）。

    返回 {'text': 全文, 'blocks': [{text, bbox(PDF 坐标), score}]}；
    引擎不可用时抛 RuntimeError，由调用方决定是否跳过该页。
    """
    from app import ocr as ocr_mod
    if not ocr_mod.available():
        raise RuntimeError("OCR 引擎不可用：%s" % (ocr_mod.engine_error() or "未安装 rapidocr-onnxruntime"))
    return ocr_mod.ocr_page(page, dpi=dpi)


def main(argv=None):
    parser = argparse.ArgumentParser(description="PDF 图像几何提取与题目配对")
    parser.add_argument("--pdf", required=True)
    parser.add_argument("--out", default=os.path.join("tmp", "imgcheck"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    plan = plan_pdf_images(args.pdf, args.out)
    rendered = []
    if not args.dry_run:
        with pymupdf.open(args.pdf) as doc:
            for item in plan:
                relative = crop_and_save(
                    doc, item["page"], item["bbox"], item["qid_hint"],
                    item["_figure_index"], args.out,
                )
                if relative is not None:
                    item["file"] = relative
                    rendered.append(item)
        plan = rendered
    clean = [{key: value for key, value in item.items() if not key.startswith("_")}
             for item in plan]
    print(json.dumps(clean, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
