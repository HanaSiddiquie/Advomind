# advomind-backend/ocr_vision.py
"""
Extra OCR engines that read a page IMAGE with an AI vision model:

    "gemini"  - Google Gemini (uses the same key/models as the case summarizer)
    "local"   - our own self-hosted model (Ollama, the same endpoint AdvoChat uses)

Tesseract (ocr_service.py) stays the default and is not touched. This module only
takes over the pages that need OCR; a PDF page with a real text layer is still read
exactly, and Word/text files are handed straight to ocr_service.

If the chosen engine fails for a page (network, quota, model offline) that page falls
back to Tesseract and a warning says so.

AI-read text can contain mistakes or even invented words, so every result carries a
warning and has no confidence score (a vision model can't measure one).
"""

import base64
import io
import os
import re

import pymupdf
import requests
from PIL import Image

import ocr_service

PROMPT = (
    "Transcribe all the text in this image exactly as written, in its original language and script. "
    "Urdu must stay in Urdu script. Do not translate, summarize, explain or add comments. "
    "Keep the line breaks. If a word is unreadable, write [unclear]."
)

ENGINE_NAMES = {"gemini": "Gemini", "local": "our own model"}

RENDER_DPI = 200
MAX_SIDE = 1800                                   # longest side of the image sent to the model
LOCAL_SPLIT = max(1, int(os.environ.get("OCR_LOCAL_SPLIT", "3") or 3))   # own model: read a page in N horizontal bands
MAX_PAGES = {
    "gemini": int(os.environ.get("OCR_GEMINI_MAX_PAGES", "10") or 10),
    "local": int(os.environ.get("OCR_LOCAL_MAX_PAGES", "4") or 4),       # the own model is slow
}


def _jpeg_b64(img):
    img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _clean(text):
    text = re.sub(r"</?(start|end)_of_image>", "", text or "")
    text = re.sub(r"^\s*```[a-zA-Z]*\s*\n", "", text)      # stray code fences
    text = re.sub(r"\n```\s*$", "", text)
    return text.strip()


def _bands(img, n):
    if n <= 1:
        return [img]
    w, h = img.size
    step = h // n
    return [img.crop((0, i * step, w, h if i == n - 1 else (i + 1) * step)) for i in range(n)]


# ---------- Gemini ----------
def _read_gemini(img):
    from ai_routes import GEMINI_API_KEY, GEMINI_MODELS, GEMINI_BASE
    if not GEMINI_API_KEY:
        raise ValueError("Gemini isn't configured on the server (GEMINI_API_KEY is missing).")
    body = {
        "contents": [{"parts": [
            {"text": PROMPT},
            {"inline_data": {"mime_type": "image/jpeg", "data": _jpeg_b64(img)}},
        ]}],
        "generationConfig": {"temperature": 0},
    }
    last = "no model answered"
    for model in GEMINI_MODELS:
        try:
            r = requests.post(f"{GEMINI_BASE}/{model}:generateContent",
                              headers={"x-goog-api-key": GEMINI_API_KEY}, json=body, timeout=(10, 120))
        except requests.RequestException as e:
            last = f"{type(e).__name__}"
            continue
        if not r.ok:
            last = f"HTTP {r.status_code}"
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = _clean("".join(p.get("text", "") for p in parts))
        except (KeyError, IndexError, ValueError, TypeError):
            last = "empty reply"
            continue
        if text:
            return text
        last = "empty reply"
    raise RuntimeError(f"Gemini could not read the page ({last})")


# ---------- our own model (Ollama) ----------
def _read_local(img):
    url = os.environ.get("LOCAL_LLM_URL", "").strip().rstrip("/")
    model = os.environ.get("LOCAL_LLM_MODEL", "gemma3:12b").strip()
    if not url:
        raise ValueError("The own model isn't configured on the server (LOCAL_LLM_URL is missing).")
    texts = []
    for band in _bands(img, LOCAL_SPLIT):
        body = {
            "model": model, "stream": False, "keep_alive": "60m",
            "options": {"temperature": 0, "num_ctx": int(os.environ.get("LOCAL_CTX", "8192") or 8192)},
            "messages": [{"role": "user", "content": PROMPT, "images": [_jpeg_b64(band)]}],
        }
        try:
            r = requests.post(f"{url}/api/chat", json=body, timeout=(8, 180))
        except requests.RequestException as e:
            raise RuntimeError(f"the own model is unreachable ({type(e).__name__})")
        if not r.ok:
            raise RuntimeError(f"the own model returned HTTP {r.status_code}")
        try:
            texts.append(_clean(r.json()["message"]["content"]))
        except (KeyError, ValueError, TypeError):
            raise RuntimeError("the own model returned an empty reply")
    return "\n".join(t for t in texts if t)


def _read_image(img, engine):
    return _read_gemini(img) if engine == "gemini" else _read_local(img)


# ---------- main entry ----------
def extract_text_vision(data, filename, engine, force_ocr=False):
    ext = os.path.splitext((filename or "").lower())[1]
    name = ENGINE_NAMES[engine]

    if ext == ".pdf":
        return _extract_pdf(data, engine, name, force_ocr)

    if ext in ocr_service.IMAGE_EXTENSIONS:
        warnings = []
        img = Image.open(io.BytesIO(data))
        try:
            text = _read_image(img, engine)
        except ValueError:
            raise
        except Exception as e:
            warnings.append(f"{name} failed ({e}), so Tesseract was used instead.")
            fallback = ocr_service.extract_text(data, filename, force_ocr=force_ocr)
            fallback.warnings = warnings + fallback.warnings
            return fallback
        return _finish(text, f"vision:{engine}", 1, name, warnings, False)

    # Word / plain text / unsupported types: nothing to OCR, same behaviour as before
    return ocr_service.extract_text(data, filename, force_ocr=force_ocr)


def _extract_pdf(data, engine, name, force_ocr):
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise ValueError("This PDF is password-protected - unlock it first and re-upload.")

        warnings = []
        total = doc.page_count
        pages = min(total, ocr_service.MAX_PAGES)
        vision_left = MAX_PAGES[engine]
        used_layer = used_vision = used_tess = False
        tess_confs = []
        langs = None
        chunks = []

        for i in range(pages):
            page = doc[i]
            layer = "" if force_ocr else page.get_text().strip()

            if not force_ocr and ocr_service._text_layer_is_usable(layer):
                chunks.append(f"--- Page {i + 1} ---\n{layer}")
                used_layer = True
                continue

            img = Image.open(io.BytesIO(page.get_pixmap(dpi=RENDER_DPI).tobytes("png")))
            text = None

            if vision_left > 0:
                try:
                    text = _read_image(img, engine)
                    vision_left -= 1
                    used_vision = True
                except ValueError:
                    raise
                except Exception as e:
                    warnings.append(f"Page {i + 1}: {name} failed ({e}), so Tesseract was used for it.")
                    vision_left = 0     # don't keep retrying a dead engine on every page
            else:
                if not any("page limit" in w for w in warnings):
                    warnings.append(f"{name} reads at most {MAX_PAGES[engine]} pages per run; "
                                    f"the remaining pages were read with Tesseract (page limit).")

            if text is None:
                if langs is None:
                    langs = ocr_service._effective_langs(warnings)
                res = ocr_service._ocr_pdf_page(page, langs)
                text = res.text
                tess_confs.extend(res.confs)
                used_tess = True

            chunks.append(f"--- Page {i + 1} ---\n{text}")

        full = "\n\n".join(chunks)
        truncated = total > ocr_service.MAX_PAGES
        if truncated:
            warnings.append(f"Only the first {ocr_service.MAX_PAGES} of {total} pages were processed.")

        if used_vision:
            method = f"vision:{engine}"
        elif used_tess:
            method = "tesseract"
        else:
            method = "text-layer"

        confidence = ocr_service._finish_confidence(tess_confs, warnings) if used_tess else None
        return _finish(full, method, pages, name, warnings, truncated, confidence, used_vision)
    finally:
        doc.close()


def _finish(text, method, pages, name, warnings, truncated, confidence=None, used_vision=True):
    if len(text) > ocr_service.MAX_STORED_CHARS:
        text = text[:ocr_service.MAX_STORED_CHARS]
        truncated = True
        warnings.append("Extracted text was cut off to fit the storage limit.")
    if used_vision:
        warnings.insert(0, f"This text was read by an AI model ({name}). It can contain mistakes or even "
                           f"invented words, especially with Urdu or handwriting. Check it against the original.")
    return ocr_service.ExtractionResult(
        text=text, method=method, pages=pages, truncated=truncated,
        confidence=confidence, warnings=warnings,
    )