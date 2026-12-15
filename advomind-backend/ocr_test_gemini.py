# advomind-backend/ocr_test_gemini.py
# Usage:  python ocr_test_gemini.py "path\to\waqalat-nama.pdf"
import os, sys, io, base64, time, mimetypes, requests
from dotenv import load_dotenv
from PIL import Image
import pymupdf

load_dotenv(override=True)
KEY = (os.environ.get("GEMINI_API_KEY") or "").strip().strip('"').strip("'")
MODELS = [m.strip() for m in os.environ.get("GEMINI_MODELS", "gemini-flash-latest").split(",") if m.strip()]
BASE = "https://generativelanguage.googleapis.com/v1beta/models"
PROMPT = ("Transcribe all the text in this image exactly as written, in its original language and script. "
          "Urdu must stay in Urdu script. Do not translate, summarize, explain or add comments. "
          "Keep the line breaks. If a word is unreadable, write [unclear].")

if not KEY:
    sys.exit("GEMINI_API_KEY is not set in .env")
path = sys.argv[1]

# 1) Load the page as an image
if path.lower().endswith(".pdf"):
    img = Image.open(io.BytesIO(pymupdf.open(path)[0].get_pixmap(dpi=200).tobytes("png")))
else:
    img = Image.open(path)
img = img.convert("RGB")

# 2) Shrink to a small JPEG (fast upload, still readable)
img.thumbnail((1800, 1800))
buf = io.BytesIO()
img.save(buf, "JPEG", quality=85)
data = buf.getvalue()
print(f"Image: {img.size[0]}x{img.size[1]}, {len(data)/1024:.0f} KB (JPEG)")

def call(model, parts, timeout):
    return requests.post(f"{BASE}/{model}:generateContent", headers={"x-goog-api-key": KEY},
                         json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0}},
                         timeout=timeout)

# 3) Quick text-only check: is the key + network OK?
print("\nChecking connection to Gemini...")
try:
    t0 = time.time()
    r = call(MODELS[0], [{"text": "Reply with the single word: ok"}], 30)
    print(f"  {MODELS[0]}: HTTP {r.status_code} in {time.time()-t0:.1f}s")
    if not r.ok:
        print("  ", r.text[:300])
except Exception as e:
    print("  Could not reach Gemini:", type(e).__name__, "- check your internet / VPN / firewall.")
    sys.exit(1)

# 4) Transcribe, trying each model in turn
img_part = {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(data).decode()}}
for m in MODELS:
    print(f"\n=== {m} ===")
    t0 = time.time()
    try:
        r = call(m, [{"text": PROMPT}, img_part], 180)
    except Exception as e:
        print(f"  failed after {time.time()-t0:.0f}s: {type(e).__name__}")
        continue
    print(f"  HTTP {r.status_code}, {time.time()-t0:.0f}s")
    if r.ok:
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            print("".join(p.get("text", "") for p in parts))
        except Exception:
            print("  Unexpected reply:", r.text[:400])
        break
    print("  ", r.text[:300])