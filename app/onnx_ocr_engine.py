from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import copy
import math
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, Callable, Iterable

import cv2
import numpy as np
import onnxruntime as ort
import pyclipper
import yaml


@dataclass(slots=True)
class DirectOcrResult:
    """Lightweight OCR result container matching PaddleX OCRResult.json contract."""

    res: dict[str, Any]

    @property
    def json(self) -> dict[str, Any]:
        return {"res": self.res}

    def get(self, key: str, default: Any = None) -> Any:
        return self.res.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.res[key]

    def __contains__(self, key: object) -> bool:
        return key in self.res


def _parse_scale_expr(raw: Any, default: float = 1.0 / 255.0) -> float:
    if raw is None:
        return default
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if "/" in text:
        parts = text.split("/", 1)
        try:
            num = float(parts[0].strip())
            den = float(parts[1].strip())
            if den != 0.0:
                return num / den
        except ValueError:
            pass
    try:
        return float(text)
    except ValueError:
        return default


def _load_yaml_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Model config inference.yml not found: {config_path}")
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid YAML structure in {config_path}")
    return data


def sorted_boxes(dt_polys: Iterable[np.ndarray]) -> list[np.ndarray]:
    """Sort quad boxes top-to-bottom, left-to-right with 10px Y tolerance."""
    polys_list = [np.asarray(box, dtype=np.int16) for box in dt_polys]
    num_boxes = len(polys_list)
    if num_boxes == 0:
        return []
    boxes = sorted(polys_list, key=lambda box: (float(box[0][1]), float(box[0][0])))
    for i in range(num_boxes - 1):
        for j in range(i, -1, -1):
            if abs(float(boxes[j + 1][0][1]) - float(boxes[j][0][1])) < 10.0 and (
                float(boxes[j + 1][0][0]) < float(boxes[j][0][0])
            ):
                boxes[j], boxes[j + 1] = boxes[j + 1], boxes[j]
            else:
                break
    return boxes


def _get_mini_boxes(contour: np.ndarray) -> tuple[list[np.ndarray], float]:
    bounding_box = cv2.minAreaRect(contour)
    points = sorted(list(cv2.boxPoints(bounding_box)), key=lambda pt: pt[0])

    if points[1][1] > points[0][1]:
        index_1, index_4 = 0, 1
    else:
        index_1, index_4 = 1, 0
    if points[3][1] > points[2][1]:
        index_2, index_3 = 2, 3
    else:
        index_2, index_3 = 3, 2

    box = [points[index_1], points[index_2], points[index_3], points[index_4]]
    return box, float(min(bounding_box[1]))


def get_rotate_crop_image(img: np.ndarray, points: np.ndarray) -> np.ndarray:
    """Crop minimum area rectangle from quad points and rotate tall vertical crops."""
    rect = cv2.minAreaRect(np.asarray(points, dtype=np.int32))
    box_pts = sorted(list(cv2.boxPoints(rect)), key=lambda pt: pt[0])

    if box_pts[1][1] > box_pts[0][1]:
        idx_a, idx_d = 0, 1
    else:
        idx_a, idx_d = 1, 0
    if box_pts[3][1] > box_pts[2][1]:
        idx_b, idx_c = 2, 3
    else:
        idx_b, idx_c = 3, 2

    ordered = np.float32([box_pts[idx_a], box_pts[idx_b], box_pts[idx_c], box_pts[idx_d]])
    crop_w = int(
        max(
            np.linalg.norm(ordered[0] - ordered[1]),
            np.linalg.norm(ordered[2] - ordered[3]),
        )
    )
    crop_h = int(
        max(
            np.linalg.norm(ordered[0] - ordered[3]),
            np.linalg.norm(ordered[1] - ordered[2]),
        )
    )
    if crop_w <= 0 or crop_h <= 0:
        return np.empty((0, 0, 3), dtype=img.dtype)

    pts_std = np.float32(
        [[0, 0], [crop_w, 0], [crop_w, crop_h], [0, crop_h]]
    )
    matrix = cv2.getPerspectiveTransform(ordered, pts_std)
    dst_img = cv2.warpPerspective(
        img,
        matrix,
        (crop_w, crop_h),
        borderMode=cv2.BORDER_REPLICATE,
        flags=cv2.INTER_CUBIC,
    )
    dst_h, dst_w = dst_img.shape[:2]
    if dst_w > 0 and (dst_h * 1.0 / dst_w) >= 1.5:
        dst_img = np.ascontiguousarray(np.rot90(dst_img))
    return dst_img


class DBPostProcess:
    """Differentiable Binarization post-processing matching PaddleX 3.7.2."""

    def __init__(
        self,
        thresh: float = 0.3,
        box_thresh: float = 0.6,
        max_candidates: int = 1000,
        unclip_ratio: float = 1.5,
        min_size: int = 3,
    ) -> None:
        self.thresh = float(thresh)
        self.box_thresh = float(box_thresh)
        self.max_candidates = int(max_candidates)
        self.unclip_ratio = float(unclip_ratio)
        self.min_size = int(min_size)

    @staticmethod
    def _box_score_fast(bitmap: np.ndarray, box: np.ndarray) -> float:
        h, w = bitmap.shape[:2]
        pts = box.copy()
        xmin = max(0, min(math.floor(float(pts[:, 0].min())), w - 1))
        xmax = max(0, min(math.ceil(float(pts[:, 0].max())), w - 1))
        ymin = max(0, min(math.floor(float(pts[:, 1].min())), h - 1))
        ymax = max(0, min(math.ceil(float(pts[:, 1].max())), h - 1))

        mask = np.zeros((ymax - ymin + 1, xmax - xmin + 1), dtype=np.uint8)
        pts[:, 0] = pts[:, 0] - xmin
        pts[:, 1] = pts[:, 1] - ymin
        cv2.fillPoly(mask, pts.reshape(1, -1, 2).astype(np.int32), 1)
        return float(cv2.mean(bitmap[ymin : ymax + 1, xmin : xmax + 1], mask)[0])

    @staticmethod
    def _unclip(box: np.ndarray, unclip_ratio: float) -> np.ndarray | None:
        area = float(cv2.contourArea(box))
        length = float(cv2.arcLength(box, True))
        if length <= 0.0 or area <= 0.0:
            return None
        distance = area * unclip_ratio / length
        offset = pyclipper.PyclipperOffset()
        offset.AddPath(box, pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
        paths = offset.Execute(distance)
        if not paths:
            return None
        if len(paths) == 1:
            return np.asarray(paths[0], dtype=np.float32)
        largest = max(paths, key=lambda p: abs(cv2.contourArea(np.asarray(p, dtype=np.float32))))
        return np.asarray(largest, dtype=np.float32)

    def __call__(
        self,
        pred_map: np.ndarray,
        dest_width: int,
        dest_height: int,
        *,
        thresh: float | None = None,
        box_thresh: float | None = None,
        unclip_ratio: float | None = None,
    ) -> tuple[list[np.ndarray], list[float]]:
        eff_thresh = self.thresh if thresh is None else float(thresh)
        eff_box_thresh = self.box_thresh if box_thresh is None else float(box_thresh)
        eff_unclip = self.unclip_ratio if unclip_ratio is None else float(unclip_ratio)

        bitmap = np.asarray(pred_map, dtype=np.float32)
        if bitmap.ndim == 4:
            bitmap = bitmap[0, 0]
        elif bitmap.ndim == 3:
            bitmap = bitmap[0]

        height, width = bitmap.shape[:2]
        width_scale = float(dest_width) / float(max(1, width))
        height_scale = float(dest_height) / float(max(1, height))

        segmentation = (bitmap > eff_thresh).astype(np.uint8) * 255
        contours_res = cv2.findContours(
            segmentation, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
        )
        contours = contours_res[0] if len(contours_res) == 2 else contours_res[1]

        boxes: list[np.ndarray] = []
        scores: list[float] = []
        for contour in contours[: self.max_candidates]:
            points_list, sside = _get_mini_boxes(contour)
            if sside < self.min_size:
                continue
            points = np.asarray(points_list, dtype=np.float32)
            score = self._box_score_fast(bitmap, points.reshape(-1, 2))
            if eff_box_thresh > score:
                continue

            expanded = self._unclip(points, eff_unclip)
            if expanded is None or len(expanded) == 0:
                continue
            box_list, sside = _get_mini_boxes(expanded.reshape(-1, 1, 2))
            if sside < self.min_size + 2:
                continue

            box = np.asarray(box_list, dtype=np.float32)
            for idx in range(box.shape[0]):
                box[idx, 0] = max(0, min(round(float(box[idx, 0]) * width_scale), dest_width))
                box[idx, 1] = max(0, min(round(float(box[idx, 1]) * height_scale), dest_height))
            boxes.append(box.astype(np.int16))
            scores.append(score)

        return boxes, scores


class CTCLabelDecode:
    """CTC greedy decoder loading character_dict from rec/inference.yml."""

    def __init__(
        self,
        character_dict: Iterable[str],
        *,
        use_space_char: bool = True,
    ) -> None:
        chars = [str(ch) for ch in character_dict]
        if use_space_char:
            chars.append(" ")
        self.character: list[str] = ["blank", *chars]

    def decode(
        self,
        preds: np.ndarray,
    ) -> tuple[list[str], list[float]]:
        logits = np.asarray(preds)
        if logits.ndim != 3:
            raise ValueError(f"Expected 3D CTC output [B, T, C], got shape {logits.shape}")
        preds_idx = logits.argmax(axis=-1)
        preds_prob = logits.max(axis=-1)
        vocab_len = len(self.character)

        texts: list[str] = []
        scores: list[float] = []
        for batch_idx in range(len(preds_idx)):
            row_idx = preds_idx[batch_idx]
            selection = np.ones(len(row_idx), dtype=bool)
            if len(row_idx) > 1:
                selection[1:] = row_idx[1:] != row_idx[:-1]
            selection &= row_idx != 0
            selection &= row_idx < vocab_len

            selected_ids = row_idx[selection]
            text = "".join(self.character[int(token_id)] for token_id in selected_ids)
            if len(selected_ids) > 0:
                mean_score = float(np.mean(preds_prob[batch_idx][selection]))
            else:
                mean_score = 0.0
            texts.append(text)
            scores.append(mean_score)
        return texts, scores


class DirectOnnxOcrEngine:
    """Direct ONNX Runtime runner for PP-OCRv5 det + rec without PaddleX/PaddleOCR."""

    def __init__(
        self,
        det_model_dir: str | Path,
        rec_model_dir: str | Path,
        *,
        cpu_threads: int = 1,
        memory_efficient_ocr: bool = False,
        rec_batch_size: int = 2,
        limit_side_len: int = 960,
        limit_type: str = "max",
        max_side_limit: int = 4000,
        min_rec_width: int | None = None,
        shrinkage_mode: str = "per_batch",
        rec_workers: int = 1,
    ) -> None:
        self.det_model_dir = Path(det_model_dir)
        self.rec_model_dir = Path(rec_model_dir)
        self.cpu_threads = max(1, int(cpu_threads or 1))
        self.memory_efficient_ocr = bool(memory_efficient_ocr)
        self.rec_batch_size = max(1, int(rec_batch_size or 2))
        self.limit_side_len = int(limit_side_len or 960)
        self.limit_type = str(limit_type or "max")
        self.max_side_limit = int(max_side_limit or 4000)
        self.min_rec_width = int(min_rec_width) if min_rec_width is not None else None
        self.shrinkage_mode = str(shrinkage_mode or "per_batch").strip().lower()
        self.rec_workers = max(1, min(4, int(rec_workers or 1)))
        self._thread_local_run_options = threading.local()
        self._predict_lock = threading.RLock()

        self.det_config = _load_yaml_config(self.det_model_dir / "inference.yml")
        self.rec_config = _load_yaml_config(self.rec_model_dir / "inference.yml")

        self._init_det_ops()
        self._init_rec_ops()

        self._run_options: ort.RunOptions | None = None
        if self.memory_efficient_ocr and self.shrinkage_mode != "off":
            run_opts = ort.RunOptions()
            run_opts.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
            self._run_options = run_opts

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = self.cpu_threads
        sess_opts.inter_op_num_threads = 1
        sess_opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        sess_opts.log_severity_level = 3
        sess_opts.enable_cpu_mem_arena = True
        sess_opts.enable_mem_pattern = not self.memory_efficient_ocr

        det_onnx = self.det_model_dir / "inference.onnx"
        rec_onnx = self.rec_model_dir / "inference.onnx"
        if not det_onnx.is_file():
            raise FileNotFoundError(f"Detection ONNX file missing: {det_onnx}")
        if not rec_onnx.is_file():
            raise FileNotFoundError(f"Recognition ONNX file missing: {rec_onnx}")

        self.det_session = ort.InferenceSession(
            str(det_onnx), sess_options=sess_opts, providers=["CPUExecutionProvider"]
        )
        self.rec_session = ort.InferenceSession(
            str(rec_onnx), sess_options=sess_opts, providers=["CPUExecutionProvider"]
        )
        self.det_input_name = self.det_session.get_inputs()[0].name
        self.rec_input_name = self.rec_session.get_inputs()[0].name

    def _init_det_ops(self) -> None:
        transforms = self.det_config.get("PreProcess", {}).get("transform_ops", []) or []
        norm_cfg: dict[str, Any] = {}
        decode_cfg: dict[str, Any] = {}
        for op in transforms:
            if not isinstance(op, dict):
                continue
            if "DecodeImage" in op and isinstance(op["DecodeImage"], dict):
                decode_cfg = op["DecodeImage"]
            if "NormalizeImage" in op and isinstance(op["NormalizeImage"], dict):
                norm_cfg = op["NormalizeImage"]

        self.det_img_mode = str(decode_cfg.get("img_mode", "BGR")).upper()
        self.det_norm_order = str(norm_cfg.get("order", "hwc")).lower()
        scale = _parse_scale_expr(norm_cfg.get("scale"), default=1.0 / 255.0)
        mean = [float(x) for x in (norm_cfg.get("mean") or [0.485, 0.456, 0.406])]
        std = [float(x) for x in (norm_cfg.get("std") or [0.229, 0.224, 0.225])]
        self._det_alpha = [np.float32(scale / std[i]) for i in range(3)]
        self._det_beta = [np.float32(-mean[i] / std[i]) for i in range(3)]

        post_cfg = self.det_config.get("PostProcess", {}) or {}
        self.db_postprocess = DBPostProcess(
            thresh=float(post_cfg.get("thresh", 0.3)),
            box_thresh=float(post_cfg.get("box_thresh", 0.6)),
            max_candidates=int(post_cfg.get("max_candidates", 1000)),
            unclip_ratio=float(post_cfg.get("unclip_ratio", 1.5)),
            min_size=3,
        )

    def _init_rec_ops(self) -> None:
        transforms = self.rec_config.get("PreProcess", {}).get("transform_ops", []) or []
        rec_shape = [3, 48, 320]
        decode_cfg: dict[str, Any] = {}
        for op in transforms:
            if not isinstance(op, dict):
                continue
            if "DecodeImage" in op and isinstance(op["DecodeImage"], dict):
                decode_cfg = op["DecodeImage"]
            if "RecResizeImg" in op and isinstance(op["RecResizeImg"], dict):
                raw_shape = op["RecResizeImg"].get("image_shape")
                if isinstance(raw_shape, (list, tuple)) and len(raw_shape) >= 3:
                    rec_shape = [int(raw_shape[0]), int(raw_shape[1]), int(raw_shape[2])]
        self.rec_img_mode = str(decode_cfg.get("img_mode", "BGR")).upper()
        self.rec_image_shape = (rec_shape[0], rec_shape[1], rec_shape[2])
        self.rec_max_img_w = 3200

        post_cfg = self.rec_config.get("PostProcess", {}) or {}
        char_dict = post_cfg.get("character_dict")
        if not isinstance(char_dict, list) or not char_dict:
            raise ValueError("Missing character_dict in recognition inference.yml")
        use_space = bool(post_cfg.get("use_space_char", True))
        self.ctc_decoder = CTCLabelDecode(char_dict, use_space_char=use_space)

    def _preprocess_det(self, image: np.ndarray) -> tuple[np.ndarray, int, int]:
        img = np.asarray(image)
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.ndim == 3 and img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        elif img.ndim == 3 and img.shape[2] == 1:
            img = cv2.cvtColor(img[:, :, 0], cv2.COLOR_GRAY2BGR)
        if self.det_img_mode == "RGB":
            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

        src_h, src_w = img.shape[:2]
        if (src_h + src_w) < 64:
            padded = np.zeros((max(32, src_h), max(32, src_w), 3), dtype=img.dtype)
            padded[:src_h, :src_w, :] = img
            img = padded
            src_h, src_w = img.shape[:2]

        h, w = img.shape[:2]
        if self.limit_type == "max":
            ratio = float(self.limit_side_len) / float(max(h, w)) if max(h, w) > self.limit_side_len else 1.0
        elif self.limit_type == "min":
            ratio = float(self.limit_side_len) / float(min(h, w)) if min(h, w) < self.limit_side_len else 1.0
        else:
            ratio = float(self.limit_side_len) / float(max(h, w))

        resize_h = int(h * ratio)
        resize_w = int(w * ratio)
        if max(resize_h, resize_w) > self.max_side_limit:
            lim_ratio = float(self.max_side_limit) / float(max(resize_h, resize_w))
            resize_h = int(resize_h * lim_ratio)
            resize_w = int(resize_w * lim_ratio)

        resize_h = max(int(round(resize_h / 32.0) * 32), 32)
        resize_w = max(int(round(resize_w / 32.0) * 32), 32)
        if resize_h != h or resize_w != w:
            img = cv2.resize(img, (resize_w, resize_h))

        norm = img.astype(np.float32, copy=True)
        for c in range(3):
            norm[:, :, c] = norm[:, :, c] * self._det_alpha[c] + self._det_beta[c]
        chw = np.transpose(norm, (2, 0, 1))
        batch = np.ascontiguousarray(chw[np.newaxis, ...], dtype=np.float32)
        return batch, src_h, src_w

    def _run_det(self, det_tensor: np.ndarray) -> np.ndarray:
        outputs = self.det_session.run(
            None,
            {self.det_input_name: det_tensor},
            run_options=self._run_options,
        )
        return outputs[0]

    def _preprocess_rec_batch(self, crops: list[np.ndarray]) -> np.ndarray:
        img_c, img_h, img_w_base = self.rec_image_shape
        eff_min_w = img_w_base if self.min_rec_width is None else max(32, min(img_w_base, self.min_rec_width))
        max_wh_ratio = float(eff_min_w) / float(img_h)
        for crop in crops:
            h, w = crop.shape[:2]
            max_wh_ratio = max(max_wh_ratio, float(w) / float(max(1, h)))

        batch_w = min(self.rec_max_img_w, int(img_h * max_wh_ratio))

        batch_tensor = np.zeros((len(crops), img_c, img_h, batch_w), dtype=np.float32)
        for idx, crop in enumerate(crops):
            img = crop
            if img.ndim == 2:
                img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            elif img.ndim == 3 and img.shape[2] == 4:
                img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
            if self.rec_img_mode == "RGB":
                img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

            h, w = img.shape[:2]
            ratio = float(w) / float(max(1, h))
            per_img_w = min(self.rec_max_img_w, max(eff_min_w, int(img_h * ratio)))
            resized_w = min(batch_w, per_img_w, max(1, int(math.ceil(img_h * ratio))))
            resized = cv2.resize(img, (resized_w, img_h))
            norm = resized.astype(np.float32).transpose((2, 0, 1)) / np.float32(255.0)
            norm -= np.float32(0.5)
            norm /= np.float32(0.5)
            batch_tensor[idx, :, :, :resized_w] = norm

        return np.ascontiguousarray(batch_tensor, dtype=np.float32)

    def _get_shrink_run_options(self) -> ort.RunOptions | None:
        if not (self.memory_efficient_ocr and self.shrinkage_mode != "off"):
            return None
        if self.rec_workers <= 1:
            return self._run_options
        opts = getattr(self._thread_local_run_options, "shrink_opts", None)
        if opts is None:
            opts = ort.RunOptions()
            opts.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
            self._thread_local_run_options.shrink_opts = opts
        return opts

    def _run_rec(self, rec_tensor: np.ndarray, *, shrink_arena: bool = True) -> np.ndarray:
        run_opts = self._get_shrink_run_options() if shrink_arena else None
        outputs = self.rec_session.run(
            None,
            {self.rec_input_name: rec_tensor},
            run_options=run_opts,
        )
        return outputs[0]

    def _predict_single(
        self,
        image: np.ndarray,
        *,
        text_det_thresh: float | None = None,
        text_det_box_thresh: float | None = None,
        text_det_unclip_ratio: float | None = None,
        text_rec_score_thresh: float | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> DirectOcrResult:
        if should_cancel is not None and should_cancel():
            raise InterruptedError("OCR interrupted")
        bgr = np.asarray(image)
        if bgr.ndim == 2:
            bgr = cv2.cvtColor(bgr, cv2.COLOR_GRAY2BGR)
        elif bgr.ndim == 3 and bgr.shape[2] == 1:
            bgr = cv2.cvtColor(bgr[:, :, 0], cv2.COLOR_GRAY2BGR)
        elif bgr.ndim == 3 and bgr.shape[2] == 4:
            bgr = cv2.cvtColor(bgr, cv2.COLOR_BGRA2BGR)

        det_tensor, src_h, src_w = self._preprocess_det(bgr)
        det_out = self._run_det(det_tensor)
        del det_tensor
        if should_cancel is not None and should_cancel():
            raise InterruptedError("OCR interrupted")

        raw_boxes, _det_scores = self.db_postprocess(
            det_out,
            src_w,
            src_h,
            thresh=text_det_thresh,
            box_thresh=text_det_box_thresh,
            unclip_ratio=text_det_unclip_ratio,
        )
        del det_out

        dt_polys = sorted_boxes(raw_boxes)
        crops: list[np.ndarray] = []
        valid_polys: list[np.ndarray] = []
        for poly in dt_polys:
            if should_cancel is not None and should_cancel():
                raise InterruptedError("OCR interrupted")
            crop = get_rotate_crop_image(bgr, copy.deepcopy(poly))
            if crop.size > 0 and crop.shape[0] > 0 and crop.shape[1] > 0:
                crops.append(crop)
                valid_polys.append(poly)
        del bgr

        score_thresh = 0.0 if text_rec_score_thresh is None else float(text_rec_score_thresh)
        rec_texts: list[str] = []
        rec_scores: list[float] = []
        rec_polys: list[list[list[int]]] = []
        rec_boxes: list[list[int]] = []

        if crops:
            indexed = sorted(
                enumerate(crops),
                key=lambda item: float(item[1].shape[1]) / float(max(1, item[1].shape[0])),
            )
            decoded_by_idx: dict[int, tuple[str, float]] = {}
            chunks = [
                indexed[start : start + self.rec_batch_size]
                for start in range(0, len(indexed), self.rec_batch_size)
            ]
            num_batches = len(chunks)

            def _run_rec_chunk(
                chunk: list[tuple[int, np.ndarray]], shrink_now: bool
            ) -> list[tuple[int, str, float]]:
                chunk_crops = [item[1] for item in chunk]
                rec_tensor = self._preprocess_rec_batch(chunk_crops)
                try:
                    rec_logits = self._run_rec(rec_tensor, shrink_arena=shrink_now)
                finally:
                    del rec_tensor
                try:
                    texts, scores = self.ctc_decoder.decode(rec_logits)
                finally:
                    del rec_logits
                return [
                    (orig_idx, text_val, float(score_val))
                    for (orig_idx, _crop), text_val, score_val in zip(chunk, texts, scores)
                ]

            if self.rec_workers <= 1 or num_batches <= 1:
                for batch_idx, chunk in enumerate(chunks):
                    if should_cancel is not None and should_cancel():
                        raise InterruptedError("OCR interrupted")
                    is_last = batch_idx == (num_batches - 1)
                    shrink_now = (
                        self.shrinkage_mode == "per_batch"
                        or (self.shrinkage_mode == "per_page" and is_last)
                    )
                    for orig_idx, text_val, score_val in _run_rec_chunk(chunk, shrink_now):
                        decoded_by_idx[orig_idx] = (text_val, score_val)
            else:
                next_idx = 0
                in_flight: set[Future[list[tuple[int, str, float]]]] = set()
                cancelled = False
                first_exc: BaseException | None = None
                with ThreadPoolExecutor(
                    max_workers=self.rec_workers, thread_name_prefix="onnx-rec"
                ) as executor:
                    while (
                        next_idx < num_batches and not cancelled and first_exc is None
                    ) or in_flight:
                        while (
                            not cancelled
                            and first_exc is None
                            and next_idx < num_batches
                            and len(in_flight) < self.rec_workers
                        ):
                            if should_cancel is not None and should_cancel():
                                cancelled = True
                                break
                            batch_idx = next_idx
                            next_idx += 1
                            is_last = batch_idx == (num_batches - 1)
                            shrink_now = (
                                self.shrinkage_mode == "per_batch"
                                or (self.shrinkage_mode == "per_page" and is_last)
                            )
                            in_flight.add(
                                executor.submit(_run_rec_chunk, chunks[batch_idx], shrink_now)
                            )
                        if not in_flight:
                            break
                        done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                        for fut in done:
                            try:
                                batch_res = fut.result()
                            except BaseException as exc:
                                if first_exc is None:
                                    first_exc = exc
                                continue
                            if not cancelled:
                                for orig_idx, text_val, score_val in batch_res:
                                    decoded_by_idx[orig_idx] = (text_val, score_val)
                        if not cancelled and should_cancel is not None and should_cancel():
                            cancelled = True
                if cancelled or (should_cancel is not None and should_cancel()):
                    raise InterruptedError("OCR interrupted")
                if first_exc is not None:
                    raise first_exc

            for idx, poly in enumerate(valid_polys):
                text_val, score_val = decoded_by_idx.get(idx, ("", 0.0))
                if score_val >= score_thresh:
                    rec_texts.append(text_val)
                    rec_scores.append(score_val)
                    poly_list = poly.astype(int).tolist()
                    rec_polys.append(poly_list)
                    xs = [pt[0] for pt in poly_list]
                    ys = [pt[1] for pt in poly_list]
                    rec_boxes.append([min(xs), min(ys), max(xs), max(ys)])

        payload = {
            "dt_polys": [poly.astype(int).tolist() for poly in valid_polys],
            "rec_texts": rec_texts,
            "rec_scores": rec_scores,
            "rec_polys": rec_polys,
            "rec_boxes": rec_boxes,
        }
        return DirectOcrResult(payload)

    def predict(
        self,
        input: np.ndarray | list[np.ndarray],
        *,
        text_det_thresh: float | None = None,
        text_det_box_thresh: float | None = None,
        text_det_unclip_ratio: float | None = None,
        text_rec_score_thresh: float | None = None,
        should_cancel: Callable[[], bool] | None = None,
        **_ignored_kwargs: Any,
    ) -> list[DirectOcrResult]:
        if isinstance(input, np.ndarray):
            images = [input]
        elif isinstance(input, (list, tuple)):
            images = list(input)
        else:
            images = [np.asarray(input)]

        lock = getattr(self, "_predict_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._predict_lock = lock
        with lock:
            return [
                self._predict_single(
                    img,
                    text_det_thresh=text_det_thresh,
                    text_det_box_thresh=text_det_box_thresh,
                    text_det_unclip_ratio=text_det_unclip_ratio,
                    text_rec_score_thresh=text_rec_score_thresh,
                    should_cancel=should_cancel,
                )
                for img in images
            ]
