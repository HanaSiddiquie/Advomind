// frontend/src/services/ocrApi.js
import { auth } from "../firebase";

const BASE_URL = process.env.REACT_APP_API_URL || "http://127.0.0.1:5000";

// engine: "tesseract" (default) | "gemini" | "local" (our own model)
export async function extractFileText(fileId, forceOcr = false, engine = "tesseract") {
  const user = auth.currentUser;
  if (!user) throw new Error("Not signed in");

  const idToken = await user.getIdToken();

  const res = await fetch(`${BASE_URL}/ocr/process-file`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "ngrok-skip-browser-warning": "true",
      Authorization: `Bearer ${idToken}`,
    },
    body: JSON.stringify({ fileId, forceOcr, engine }),
  });

  const data = await res.json().catch(() => ({}));

  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }

  return data;
}