# -*- coding: utf-8 -*-
"""离线 OCR：RapidOCR 封装，裁剪识别框 → 小字放大 → 拼接文本"""
import logging

import cv2

log = logging.getLogger("yihuan")


class OCREngine:
    def __init__(self, config):
        logging.getLogger("RapidOCR").setLevel(logging.ERROR)
        from rapidocr import RapidOCR
        # log_level=error：关闭模型加载/空检测等 INFO、WARNING 噪声，避免刷屏界面日志
        self.engine = RapidOCR(params={"Global.log_level": "error"})
        ocr_config = config.get("ocr", {})
        self.upscale_height = int(ocr_config.get("upscale_height", 40))
        self.upscale_scale = int(ocr_config.get("upscale_scale", 3))

    def read(self, image, region=None, force_upscale=False):
        """识别区域 [[x1,y1],[x2,y2]] 内的全部文本并拼接；region=None 时识别整图。
        force_upscale=True 时无视高度阈值强制放大（小字细字区域识别不稳时用）。"""
        if region is not None:
            (x1, y1), (x2, y2) = region
            height, width = image.shape[:2]
            x1, y1 = max(int(x1), 0), max(int(y1), 0)
            x2, y2 = min(int(x2), width), min(int(y2), height)
            if x2 <= x1 or y2 <= y1:
                return ""
            crop = image[y1:y2, x1:x2]
        else:
            crop = image
        if crop.shape[0] < self.upscale_height or force_upscale:
            crop = cv2.resize(crop, None, fx=self.upscale_scale, fy=self.upscale_scale,
                              interpolation=cv2.INTER_CUBIC)
        try:
            result = self.engine(crop)
        except Exception as error:
            log.error("OCR 识别失败: %s", error)
            return ""
        texts = getattr(result, "txts", None) or ()
        return "".join(str(text) for text in texts).replace(" ", "")
