import csv
import io
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

from bot import _RECEIPT_DIGITS, _RECEIPT_LIMIT, receipt_amount_toman


def currency_words(image_bytes):
    tsv = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", "fas+eng", "--psm", "11", "tsv"],
        input=image_bytes, capture_output=True, check=True, timeout=5,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    ).stdout.decode("utf-8", errors="replace")
    for word in csv.DictReader(io.StringIO(tsv), delimiter="\t"):
        unit = re.sub(r"[\W_]", "", (word["text"] or "").translate(_RECEIPT_DIGITS)).lower()
        if unit in {"ریال", "تومان", "irr", "irt", "rial", "rials", "toman", "tomans"} and float(word["conf"]) >= 50:
            yield unit, tuple(int(word[key]) for key in ("left", "top", "width", "height"))


def digit_templates(font_path):
    font = ImageFont.truetype(str(font_path), 62)
    templates = []
    for glyph in "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩0123456789":
        canvas = Image.new("L", (96, 96))
        ImageDraw.Draw(canvas).text((4, 4), glyph, font=font, fill=255)
        bounds = canvas.getbbox()
        if bounds:
            mask = np.asarray(canvas.crop(bounds)) > 127
            templates.append((str(int(glyph)), cv2.resize(mask.astype("float32"), (24, 32))))
    return templates


def read_grouped_digits(area, threshold, templates):
    mask = (area > threshold).astype("uint8")
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    components = sorted((index for index in range(1, count) if stats[index, 4] >= 14),
                        key=lambda index: stats[index, 0])
    if not 5 <= len(components) <= 19:
        return ""
    median_width = np.median([stats[index, 2] for index in components])
    result = []
    for index in components:
        x, y, width, height, _ = stats[index]
        if width < median_width * 0.63:
            result.append(",")
            continue
        if x == 0 or x + width == area.shape[1] or y == 0 or y + height == area.shape[0]:
            return ""
        glyph = cv2.resize((labels[y:y+height, x:x+width] == index).astype("float32"), (24, 32))
        scores = {}
        for digit, template in templates:
            error = float(np.mean(np.abs(glyph - template)))
            scores[digit] = min(error, scores.get(digit, 1.0))
        best, second = sorted(scores, key=scores.get)[:2]
        if scores[best] > 0.26 or scores[second] - scores[best] < 0.035:
            return ""
        result.append(best)
    digits = "".join(result)
    return digits if re.fullmatch(r"[1-9][0-9]{0,2}(?:,[0-9]{3}){1,4}", digits) else ""


def read_dark_receipt(gray):
    font = Path(__file__).resolve().parent / ".receipt-ocr" / "Vazirmatn-Bold.ttf"
    if not font.is_file():
        return None
    inverted = cv2.threshold(255 - gray, 90, 255, cv2.THRESH_BINARY)[1]
    encoded, image = cv2.imencode(".png", inverted)
    if not encoded:
        return None
    units = list(currency_words(image.tobytes()))[:4]
    if not units:
        return None
    templates = digit_templates(font)
    amounts = set()
    for unit, (left, top, width, height) in units:
        right = left + width
        area = gray[max(0, top - height // 2):top + height,
                    right + max(2, height // 8):right + height * 6]
        if area.size == 0:
            continue
        readings = Counter(read_grouped_digits(area, threshold, templates) for threshold in (165, 175, 190))
        for digits, votes in readings.items():
            if digits and votes >= 2:
                value = receipt_amount_toman(f"{digits} {unit}")
                if value is not None and value >= 1000 and value == int(value):
                    amounts.add(value)
    return next(iter(amounts)) if len(amounts) == 1 else None


def read_amount(engine, image_bytes):
    image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return None
    result = engine(image, use_cls=False, text_score=0.8)
    amount = receipt_amount_toman("\n".join(result.txts or []))
    if amount is not None and amount >= 1000 and amount == int(amount):
        return amount

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    image_height, image_width = gray.shape
    votes = Counter()
    for unit, (left, top, width, height) in list(currency_words(image_bytes))[:4]:
        right = left + width
        for x_start, x_end in (
            (right + int(0.15 * height), right + int(4.4 * height)),
            (left - int(4.4 * height), left - int(0.15 * height)),
        ):
            x_start, x_end = max(0, x_start), min(image_width, x_end)
            if x_start >= x_end:
                continue
            for start, end, threshold in ((-1, 0.75, 75), (-0.1 * height, 0.9, 130), (-0.15 * height, 1, 75)):
                area = gray[max(0, top + int(start)):min(image_height, top + int(end * height)),
                            x_start:x_end]
                if area.size == 0:
                    continue
                cleaned = cv2.threshold(area, threshold, 255, cv2.THRESH_BINARY)[1]
                cleaned = cv2.copyMakeBorder(cleaned, 4, 4, 5, 5, cv2.BORDER_CONSTANT, value=255)
                detected = engine(cv2.cvtColor(cleaned, cv2.COLOR_GRAY2BGR),
                                  use_det=False, use_cls=False, text_score=0.6)
                for raw in detected.txts or []:
                    digits = raw.translate(_RECEIPT_DIGITS).strip()
                    if not re.fullmatch(r"[0-9]{1,3}(?:[,٬،][0-9]{3}){1,4}|[0-9]{4,15}", digits):
                        continue
                    value = receipt_amount_toman(f"{digits} {unit}")
                    if value is not None and value >= 1000 and value == int(value):
                        votes[value] += 1
    candidates = votes.most_common(2)
    if candidates and candidates[0][1] >= 2 and (len(candidates) == 1 or candidates[0][1] > candidates[1][1]):
        return candidates[0][0]
    if candidates:
        return None
    return read_dark_receipt(gray)


if __name__ == "__main__":
    cv2.setNumThreads(1)
    engine = RapidOCR(params={
        "Rec.lang_type": LangRec.ARABIC,
        "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_type": ModelType.MOBILE,
        "Global.log_level": "error",
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })
    if "--warmup" not in sys.argv:
        image_bytes = sys.stdin.buffer.read(_RECEIPT_LIMIT + 1)
        amount = read_amount(engine, image_bytes) if len(image_bytes) <= _RECEIPT_LIMIT else None
        if amount is not None:
            print(int(amount))
