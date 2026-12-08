import logging
import os
import cv2
import numpy as np
import torch
import einops
from PIL import Image

from core.saber.dbnet.model import TextDetection
from core.saber.dbnet.postprocess import SegDetectorRepresenter
from core.saber.dbnet.imgproc import resize_aspect_ratio, adjustResultCoordinates
from core.saber.data_types import TextLine, DetectionResult, TextBlock
from core.saber.utils import resource_path
from core.saber.detector_utils.textline_merge import merge_textlines
from core.saber.detector_utils.smart_sort import sort_blocks_by_reading_order

logger = logging.getLogger("SaberDetector")

# Constants
DEFAULT_MODEL_PATH = 'models/default/detect-20241225.ckpt'
DEFAULT_DETECT_SIZE = 1536
DEFAULT_TEXT_THRESHOLD = 0.5
DEFAULT_BOX_THRESHOLD = 0.7
DEFAULT_UNCLIP_RATIO = 2.2
RTDETR_MODEL_DIR = 'models/rtdetr_bubble'
RTDETR_HF_REPO = 'ogkalu/comic-text-and-bubble-detector'
RTDETR_THRESHOLD = 0.35
RTDETR_NMS_IOU = 0.55


def _box_iou(a, b) -> float:
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(area_a + area_b - inter)


def _nms_boxes(items, iou_thresh: float = RTDETR_NMS_IOU):
    """按置信度降序做 IoU 去重，items 为 [(box_xyxy, score, label), ...]。"""
    ordered = sorted(items, key=lambda x: x[1], reverse=True)
    kept = []
    for box, score, label in ordered:
        duplicate = False
        for kbox, _kscore, _klabel in kept:
            if _box_iou(box, kbox) >= iou_thresh:
                duplicate = True
                break
        if not duplicate:
            kept.append((box, score, label))
    return kept


class RtdetrDetector:
    """基于 RT-DETR (comic-text-and-bubble-detector) 的极速漫画气泡/自由文字检测器。"""

    def __init__(self, device=None, threshold: float = RTDETR_THRESHOLD):
        self.device = device or ('cuda' if torch.cuda.is_available() else 'cpu')
        self.threshold = threshold
        self.processor = None
        self.model = None

    def load_model(self):
        if self.model is not None:
            return
        from transformers import AutoImageProcessor, AutoModelForObjectDetection

        local_dir = resource_path(RTDETR_MODEL_DIR)
        source = local_dir if os.path.isdir(local_dir) and os.path.exists(
            os.path.join(local_dir, "config.json")
        ) else RTDETR_HF_REPO
        logger.info("Loading RT-DETR bubble detector from %s (device=%s)...", source, self.device)
        self.processor = AutoImageProcessor.from_pretrained(source)
        self.model = AutoModelForObjectDetection.from_pretrained(source)
        self.model.eval()
        self.model.to(self.device)

    def detect(self, image_input, expand_ratio=0, merge_lines=True):
        self.load_model()
        if isinstance(image_input, str):
            pil_img = Image.open(image_input).convert('RGB')
        elif isinstance(image_input, Image.Image):
            pil_img = image_input.convert('RGB')
        elif isinstance(image_input, np.ndarray):
            if len(image_input.shape) == 2:
                rgb = cv2.cvtColor(image_input, cv2.COLOR_GRAY2RGB)
            elif image_input.shape[2] == 4:
                rgb = cv2.cvtColor(image_input, cv2.COLOR_BGRA2RGB)
            else:
                rgb = cv2.cvtColor(image_input, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(rgb)
        else:
            raise ValueError("Unsupported image type")

        im_w, im_h = pil_img.size
        image_rgb = np.array(pil_img)

        inputs = self.processor(images=pil_img, return_tensors="pt")
        inputs = {k: v.to(self.device) for k, v in inputs.items()}

        with torch.inference_mode():
            if str(self.device).startswith('cuda'):
                with torch.amp.autocast('cuda', dtype=torch.float16):
                    outputs = self.model(**inputs)
            else:
                outputs = self.model(**inputs)

        target_sizes = torch.tensor([[im_h, im_w]], device=outputs.logits.device)
        result = self.processor.post_process_object_detection(
            outputs, target_sizes=target_sizes, threshold=self.threshold
        )[0]

        id2label = getattr(self.model.config, "id2label", {}) or {}
        candidates = []
        for score_t, label_t, box_t in zip(result["scores"], result["labels"], result["boxes"]):
            label_id = int(label_t.item())
            label_name = str(id2label.get(label_id, label_id))
            # 优先使用紧凑文字区域：text_bubble（气泡内文字）与 text_free（无边框自由文字）
            # 跳过纯 bubble 外框（避免与 text_bubble 重叠且外框太宽破坏气泡描边）
            if label_name == "bubble":
                continue
            x1, y1, x2, y2 = [int(round(v)) for v in box_t.tolist()]
            x1 = max(0, min(im_w, x1))
            y1 = max(0, min(im_h, y1))
            x2 = max(0, min(im_w, x2))
            y2 = max(0, min(im_h, y2))
            if (x2 - x1) < 6 or (y2 - y1) < 6:
                continue
            candidates.append(((x1, y1, x2, y2), float(score_t.item()), label_name))
        del inputs, outputs, target_sizes, result

        kept = _nms_boxes(candidates, iou_thresh=RTDETR_NMS_IOU)
        blocks = []
        raw_lines = []
        for (x1, y1, x2, y2), score, label_name in kept:
            pts = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
            line = TextLine(pts=pts, confidence=score)
            raw_lines.append(line)
            block = TextBlock(lines=[line], prob=score, label=label_name)
            blocks.append(block)

        if blocks:
            blocks = sort_blocks_by_reading_order(blocks, img=image_rgb)
        return DetectionResult(blocks=blocks, mask=None, raw_lines=raw_lines)


class SaberDetector:
    def __init__(self, device=None):
        if device is None:
            self.device = 'cuda' if torch.cuda.is_available() else 'cpu'
        else:
            self.device = device
            
        self.model = None
        self.seg_rep = None
        self.model_path = DEFAULT_MODEL_PATH
        self._rtdetr = None

    def detect_with_plan(self, image_input, *, model_key='default', detect_size=None):
        """按设置路由到 DBNet（默认）或 RT-DETR 极速气泡检测器。"""
        if str(model_key or 'default').lower() == 'rtdetr':
            try:
                if self._rtdetr is None:
                    self._rtdetr = RtdetrDetector(device=self.device)
                return self._rtdetr.detect(image_input)
            except Exception as error:      # noqa: BLE001
                logger.warning("RT-DETR 检测器加载/推理失败，自动回退 DBNet: %s", error)
        return self.detect(image_input, detect_size=detect_size)
        
    def load_model(self):
        if self.model is not None:
            return

        abs_path = resource_path(self.model_path)
        if not os.path.exists(abs_path):
            raise FileNotFoundError(f"Model not found at {abs_path}. Please place it in models/default/")

        self.model = TextDetection(pretrained=False)
        sd = torch.load(abs_path, map_location='cpu')
        self.model.load_state_dict(sd['model'] if 'model' in sd else sd)
        self.model.eval()
        self.model.to(self.device)
        
        self.seg_rep = SegDetectorRepresenter(
            thresh=DEFAULT_TEXT_THRESHOLD,
            box_thresh=DEFAULT_BOX_THRESHOLD,
            unclip_ratio=DEFAULT_UNCLIP_RATIO
        )

    def detect(self, image_input, expand_ratio=0, merge_lines=True, detect_size=None):
        """
        Detect text regions in image.
        image_input: PIL Image or path str or numpy array (BGR or RGB)
        """
        self.load_model()
        target_size = max(512, min(3072, int(detect_size or DEFAULT_DETECT_SIZE)))
        
        # Standardize to BGR numpy array for processing
        if isinstance(image_input, str):
            image = cv2.imread(image_input) # BGR
            if image is None:
                raise ValueError(f"Failed to load image: {image_input}")
            image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB) # Keep RGB copy for sorting/merging if needed
        elif isinstance(image_input, Image.Image):
            image_rgb = np.array(image_input.convert('RGB'))
            image = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR)
        elif isinstance(image_input, np.ndarray):
            # Check channels
            if len(image_input.shape) == 2: # Gray
                image = cv2.cvtColor(image_input, cv2.COLOR_GRAY2BGR)
                image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            elif image_input.shape[2] == 4: # BGRA
                image = cv2.cvtColor(image_input, cv2.COLOR_BGRA2BGR)
                image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            else:
                # Assume BGR if coming from cv2 usage in this project
                image = image_input 
                image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        else:
            raise ValueError("Unsupported image type")
            
        im_h, im_w = image.shape[:2]
        
        # 1. Bilateral Filter (on BGR image)
        image_filtered = cv2.bilateralFilter(image, 17, 80, 80)
        
        # 2. Resize
        img_resized, ratio, _, pad_w, pad_h = resize_aspect_ratio(
            image_filtered,
            target_size,
            cv2.INTER_LINEAR,
            mag_ratio=1
        )
        img_resized_h, img_resized_w = img_resized.shape[:2]
        ratio_h = ratio_w = 1 / ratio
        
        # 3. To Tensor
        batch = einops.rearrange(
            img_resized.astype(np.float32) / 127.5 - 1.0,
            'h w c -> 1 c h w'
        )
        batch = torch.from_numpy(batch).to(self.device)
        
        # 4. Inference
        with torch.inference_mode():
            if str(self.device).startswith('cuda'):
                with torch.amp.autocast('cuda', dtype=torch.float16):
                    db_out, mask_out = self.model(batch)
            else:
                db_out, mask_out = self.model(batch)
            db_out = db_out.float().sigmoid().cpu().numpy()
            mask_out = mask_out.float().cpu().numpy()
        del batch
            
        # 5. Postprocess
        mask_squeezed = mask_out[0, 0, :, :]
        boxes, scores = self.seg_rep(
            None, db_out,
            height=img_resized_h,
            width=img_resized_w
        )
        boxes, scores = boxes[0], scores[0]
        
        textlines = []
        if boxes.size > 0:
            idx = boxes.reshape(boxes.shape[0], -1).sum(axis=1) > 0
            polys = boxes[idx].astype(np.float64)
            valid_scores = scores[idx]
            
            polys = adjustResultCoordinates(polys, ratio_w, ratio_h, ratio_net=1)
            polys = polys.astype(np.int32)
            
            for pts, score in zip(polys, valid_scores):
                if pts.shape[0] == 4:
                    textline = TextLine(pts=pts, confidence=float(score))
                    if textline.area > 16:
                        textlines.append(textline)
        
        # 6. Process Mask
        pad_h_half = pad_h // 2
        pad_w_half = pad_w // 2
        
        mask_cropped = mask_squeezed
        if pad_h_half > 0:
            mask_cropped = mask_cropped[:-pad_h_half, :]
        if pad_w_half > 0:
            mask_cropped = mask_cropped[:, :-pad_w_half]
            
        raw_mask = cv2.resize(mask_cropped, (im_w, im_h), interpolation=cv2.INTER_LINEAR)
        raw_mask = np.clip(raw_mask * 255, 0, 255).astype(np.uint8)
        
        # 7. Merge and Sort
        if merge_lines:
            img_gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            blocks = merge_textlines(textlines, im_w, im_h, img_gray=img_gray)
        else:
            blocks = [TextBlock(lines=[line]) for line in textlines]
            
        # Sort blocks
        blocks = sort_blocks_by_reading_order(blocks, img=image_rgb)
        
        return DetectionResult(blocks=blocks, mask=raw_mask, raw_lines=textlines)

def expand_coordinates(coords, image_width, image_height, expand_ratio=0, 
                       expand_top=0, expand_bottom=0, expand_left=0, expand_right=0):
    """
    Expand coordinates by ratio (global or directional).
    Ratios are in percentage (0-100).
    """
    if expand_ratio == 0 and expand_top == 0 and expand_bottom == 0 and expand_left == 0 and expand_right == 0:
        return coords
        
    expanded = []
    for x1, y1, x2, y2 in coords:
        width = x2 - x1
        height = y2 - y1
        
        if width <= 0 or height <= 0:
            expanded.append((x1, y1, x2, y2))
            continue
            
        # Global expansion
        delta_w = int(width * expand_ratio / 100 / 2) # Divide by 2 because it's applied to both sides
        delta_h = int(height * expand_ratio / 100 / 2)
        
        # Directional expansion
        d_top = int(height * expand_top / 100)
        d_bottom = int(height * expand_bottom / 100)
        d_left = int(width * expand_left / 100)
        d_right = int(width * expand_right / 100)
        
        new_x1 = max(0, x1 - delta_w - d_left)
        new_y1 = max(0, y1 - delta_h - d_top)
        new_x2 = min(image_width, x2 + delta_w + d_right)
        new_y2 = min(image_height, y2 + delta_h + d_bottom)
        
        expanded.append((new_x1, new_y1, new_x2, new_y2))
    return expanded

# Singleton instance
detector = SaberDetector()
