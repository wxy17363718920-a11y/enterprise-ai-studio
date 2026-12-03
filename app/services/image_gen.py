import base64
import time
import uuid
from pathlib import Path
import httpx

from app.core.config import settings

GENERATED_DIR = Path("static/generated")


def _create_fallback_svg(run_id: str, title: str, prompt: str, note: str) -> str:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{run_id}_fallback.svg"
    safe_title = title.replace("&", "&amp;").replace("<", "&lt;")[:24]
    safe_prompt = prompt.replace("&", "&amp;").replace("<", "&lt;")[:70]
    safe_note = note.replace("&", "&amp;").replace("<", "&lt;")[:60]
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="768" height="1024" viewBox="0 0 768 1024">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#0f172a"/>
      <stop offset="100%" stop-color="#1e3a8a"/>
    </linearGradient>
  </defs>
  <rect width="768" height="1024" fill="url(#bg)"/>
  <circle cx="620" cy="180" r="140" fill="#3b82f6" opacity="0.25"/>
  <circle cx="150" cy="820" r="180" fill="#8b5cf6" opacity="0.22"/>
  <rect x="60" y="120" width="648" height="784" rx="28" fill="#ffffff" fill-opacity="0.08" stroke="#93c5fd" stroke-opacity="0.3"/>
  <text x="96" y="210" fill="#93c5fd" font-family="sans-serif" font-size="22" font-weight="bold">MULTI-AGENT VISUAL STUDIO</text>
  <text x="96" y="310" fill="#ffffff" font-family="sans-serif" font-size="44" font-weight="bold">{safe_title}</text>
  <text x="96" y="420" fill="#cbd5e1" font-family="sans-serif" font-size="20">Visual Prompt:</text>
  <text x="96" y="465" fill="#e2e8f0" font-family="sans-serif" font-size="18">{safe_prompt}...</text>
  <text x="96" y="830" fill="#fbbf24" font-family="sans-serif" font-size="16">Fallback Poster ({safe_note})</text>
</svg>"""
    (GENERATED_DIR / filename).write_text(svg, encoding="utf-8")
    return f"/static/generated/{filename}"


def _generate_via_dashscope_wanx(model_name: str, prompt: str, image_size: str, run_id: str) -> str | None:
    submit_url = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image/image-synthesis"
    dash_size = image_size.replace("x", "*")
    resp = httpx.post(
        submit_url,
        headers={
            "Authorization": f"Bearer {settings.IMAGE_API_KEY}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        },
        json={"model": model_name, "input": {"prompt": prompt}, "parameters": {"size": dash_size, "n": 1}},
        timeout=20.0,
    )
    resp.raise_for_status()
    task_id = resp.json().get("output", {}).get("task_id")
    if not task_id:
        return None

    task_url = f"https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}"
    for _ in range(30):
        time.sleep(1.5)
        tr = httpx.get(task_url, headers={"Authorization": f"Bearer {settings.IMAGE_API_KEY}"}, timeout=15.0)
        tr.raise_for_status()
        out = tr.json().get("output", {})
        status = out.get("task_status")
        if status == "SUCCEEDED":
            results = out.get("results", [])
            if results and results[0].get("url"):
                img_resp = httpx.get(results[0]["url"], timeout=30.0)
                img_resp.raise_for_status()
                filename = f"{run_id}_{uuid.uuid4().hex[:6]}.png"
                (GENERATED_DIR / filename).write_bytes(img_resp.content)
                return f"/static/generated/{filename}"
            return None
        if status in ("FAILED", "CANCELED"):
            raise RuntimeError(f"Wanx task {status}: {out.get('message', '')}")
    raise TimeoutError("Wanx 生图超时")


def generate_poster_image(prompt: str, product_name: str, run_id: str, image_size: str = "768x1024") -> dict:
    """优先调用阿里云百炼通义万相异步生图（或通用 /images/generations），异常时降级本地 SVG"""
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    if not settings.IMAGE_API_KEY:
        url = _create_fallback_svg(run_id, product_name, prompt, "未配置 IMAGE_API_KEY")
        return {"url": url, "model": "local_svg_fallback", "is_fallback": True}

    models_to_try = [settings.IMAGE_MODEL_NAME, settings.IMAGE_FALLBACK_MODEL]
    last_err = ""
    is_dashscope = "dashscope" in settings.IMAGE_BASE_URL

    for model_name in models_to_try:
        if not model_name:
            continue
        try:
            if is_dashscope:
                local_url = _generate_via_dashscope_wanx(model_name, prompt, image_size, run_id)
                if local_url:
                    return {"url": local_url, "model": model_name, "is_fallback": False}
            else:
                url_endpoint = f"{settings.IMAGE_BASE_URL.rstrip('/')}/images/generations"
                resp = httpx.post(
                    url_endpoint,
                    headers={"Authorization": f"Bearer {settings.IMAGE_API_KEY}", "Content-Type": "application/json"},
                    json={"model": model_name, "prompt": prompt, "image_size": image_size},
                    timeout=60.0,
                )
                resp.raise_for_status()
                data = resp.json()
                items = data.get("images") or data.get("data") or []
                if items:
                    first = items[0]
                    filename = f"{run_id}_{uuid.uuid4().hex[:6]}.png"
                    out_path = GENERATED_DIR / filename
                    if first.get("b64_json"):
                        out_path.write_bytes(base64.b64decode(first["b64_json"]))
                        return {"url": f"/static/generated/{filename}", "model": model_name, "is_fallback": False}
                    if first.get("url"):
                        img_resp = httpx.get(first["url"], timeout=30.0)
                        img_resp.raise_for_status()
                        out_path.write_bytes(img_resp.content)
                        return {"url": f"/static/generated/{filename}", "model": model_name, "is_fallback": False}
        except Exception as exc:
            last_err = str(exc)

    fallback_url = _create_fallback_svg(run_id, product_name, prompt, last_err[:40] or "API不可用")
    return {"url": fallback_url, "model": "local_svg_fallback", "is_fallback": True, "error": last_err}
