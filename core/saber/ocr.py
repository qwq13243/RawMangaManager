import os
import logging
import manga_ocr
from manga_ocr.ocr import post_process as _mocr_post_process
from PIL import Image
import torch
from core.saber.utils import resource_path

logger = logging.getLogger("SaberOCR")

# Constants
DEFAULT_MANGA_OCR_PATH = 'models/manga_ocr'
DEFAULT_OCR_BATCH_SIZE = 16


class SaberOCR:
    def __init__(self, device=None):
        if device is None:
            self.device = 'cuda' if torch.cuda.is_available() else 'cpu'
        else:
            self.device = device

        self.model_path = DEFAULT_MANGA_OCR_PATH
        self.mocr = None

    def load_model(self):
        if self.mocr is not None:
            return

        abs_model_path = resource_path(self.model_path)
        logger.info(f"Loading MangaOCR model from {abs_model_path}")

        required_files = [
            "config.json",
            "preprocessor_config.json",
            "pytorch_model.bin",
            "special_tokens_map.json",
            "tokenizer_config.json",
            "vocab.txt",
        ]
        missing = [f for f in required_files if not os.path.exists(os.path.join(abs_model_path, f))]
        if missing:
            raise FileNotFoundError(f"MangaOCR model files missing: {missing} in {abs_model_path}")

        try:
            force_cpu = (self.device == 'cpu')

            self.mocr = manga_ocr.MangaOcr(
                pretrained_model_name_or_path=abs_model_path,
                force_cpu=force_cpu
            )
            self.mocr.model.eval()
            logger.info("MangaOCR loaded successfully (device=%s)", self.mocr.model.device)
        except Exception as e:
            logger.error(f"Failed to load MangaOCR: {e}")
            raise e

    @staticmethod
    def _to_pil_rgb(image):
        pil_image = image if isinstance(image, Image.Image) else Image.fromarray(image)
        return pil_image.convert("L").convert("RGB")

    def recognize(self, image):
        """
        Recognize text in a single image.
        image: PIL Image or numpy array
        """
        results = self.recognize_batch([image], batch_size=1)
        return results[0] if results else ""

    def recognize_batch(self, images, batch_size=DEFAULT_OCR_BATCH_SIZE):
        """批量识别整页多个气泡（GPU 下自动启用 FP16 加速，异常时回落逐条识别）。"""
        if not images:
            return []
        self.load_model()

        model = getattr(self.mocr, "model", None)
        processor = getattr(self.mocr, "processor", None)
        tokenizer = getattr(self.mocr, "tokenizer", None)
        if model is None or processor is None or tokenizer is None:
            return [self.mocr(img if isinstance(img, Image.Image) else Image.fromarray(img))
                    for img in images]

        device = model.device
        use_fp16 = (device.type == "cuda")
        step = max(1, int(batch_size or DEFAULT_OCR_BATCH_SIZE))
        outputs = []

        for start in range(0, len(images), step):
            chunk = images[start:start + step]
            pil_chunk = [self._to_pil_rgb(img) for img in chunk]
            try:
                pixel_values = processor(pil_chunk, return_tensors="pt").pixel_values.to(device)
                with torch.inference_mode():
                    if use_fp16:
                        with torch.amp.autocast("cuda", dtype=torch.float16):
                            token_ids = model.generate(pixel_values, max_length=300)
                    else:
                        token_ids = model.generate(pixel_values, max_length=300)
                decoded = tokenizer.batch_decode(token_ids.cpu(), skip_special_tokens=True)
                del pixel_values, token_ids
                outputs.extend(_mocr_post_process(text) for text in decoded)
            except Exception as err:      # noqa: BLE001  极少数异常时退回原逐条路径
                logger.warning("批量 OCR 失败，回退逐条识别: %s", err)
                for pil_img in pil_chunk:
                    outputs.append(self.mocr(pil_img))
        return outputs


# Singleton
ocr_engine = SaberOCR()
