import asyncio
import hmac
import json
import sqlite3
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agents.graph import studio_graph
from app.core.config import settings
from app.db.database import (
    add_credits,
    atomic_deduct_credits,
    authenticate_user,
    create_user,
    generate_redeem_codes,
    get_credit_ledger,
    get_run,
    get_user_info,
    init_db,
    list_runs,
    redeem_code_for_user,
    save_run,
)
from app.services.ifdian_service import claim_ifdian_order_for_user, ingest_ifdian_webhook_order

app = FastAPI(title="Enterprise Multi-Agent Studio (Commercial Billing)", version="2.0.0")
GENERATED_DIR = Path("static/generated")
GENERATED_DIR.mkdir(parents=True, exist_ok=True)
init_db()

app.mount("/static", StaticFiles(directory="static"), name="static")

_studio_login_failures: dict[str, list[float]] = defaultdict(list)
_register_limits: dict[str, list[float]] = defaultdict(list)
_daily_gen_counts: dict[str, int] = defaultdict(int)
_gen_semaphore = asyncio.Semaphore(2)


class AuthRequest(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=4, max_length=64)


class GenerateRequest(BaseModel):
    product_name: str = Field(min_length=1, max_length=80)
    selling_points: str = Field(min_length=1, max_length=500)
    platform: str = Field(default="抖音短视频", max_length=32)
    simulate_violation: bool = False


class ClaimIffdianRequest(BaseModel):
    out_trade_no: str = Field(min_length=6, max_length=64)


class RedeemRequest(BaseModel):
    code: str = Field(min_length=4, max_length=64)


class CreateCodesRequest(BaseModel):
    credits: int = Field(default=100, ge=10, le=10000)
    count: int = Field(default=3, ge=1, le=20)


def _get_real_ip(request: Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _prune_old_images(max_keep: int = 100) -> None:
    files = sorted(
        [f for f in GENERATED_DIR.iterdir() if f.is_file() and f.name != ".gitkeep"],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    for old_f in files[max_keep:]:
        try:
            old_f.unlink()
        except Exception:
            pass


def _decode_jwt(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        if not payload.get("sub"):
            raise HTTPException(status_code=401, detail="无效 Token")
        return payload
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail=f"登录已过期或无效: {exc}")


def get_current_user(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user.get("role") != "ADMIN":
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return user


@app.middleware("http")
async def protect_studio_apis(request: Request, call_next):
    path = request.url.path
    public_api_prefixes = ("/api/auth/", "/api/pay/webhook/")
    if path.startswith("/api/") and not path.startswith(public_api_prefixes):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return JSONResponse(status_code=401, content={"detail": "请先登录后使用工作台"})
        try:
            payload = _decode_jwt(auth.removeprefix("Bearer ").strip())
            u = get_user_info(payload["sub"])
            if not u:
                return JSONResponse(status_code=401, content={"detail": "用户不存在或已注销"})
            request.state.user = u
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/health")
def health_check():
    db_ok = False
    try:
        conn = sqlite3.connect(settings.DB_PATH)
        conn.execute("SELECT 1").fetchone()
        conn.close()
        db_ok = True
    except Exception:
        pass
    return {"status": "healthy" if db_ok else "degraded", "sqlite": "ok" if db_ok else "error"}


@app.post("/api/auth/register")
def studio_register(req: AuthRequest, request: Request):
    ip = _get_real_ip(request)
    now = time.time()
    recent = [t for t in _register_limits[ip] if now - t < 3600]
    _register_limits[ip] = recent
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="当前 IP 注册过于频繁，请稍后再试")

    ok, msg = create_user(req.username.strip(), req.password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _register_limits[ip].append(now)

    u = get_user_info(req.username.strip())
    token = jwt.encode(
        {"sub": u["username"], "role": u["role"], "exp": datetime.now(timezone.utc) + timedelta(hours=24)},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    return {"access_token": token, "user": u, "message": f"注册成功，已赠送 {settings.NEW_USER_FREE_CREDITS} 体验积分！"}


@app.post("/api/auth/login")
def studio_login(req: AuthRequest, request: Request):
    ip = _get_real_ip(request)
    now = time.time()
    recent = [t for t in _studio_login_failures[ip] if now - t < 60]
    _studio_login_failures[ip] = recent
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请 60 秒后再试")

    u = authenticate_user(req.username.strip(), req.password)
    if not u:
        _studio_login_failures[ip].append(now)
        raise HTTPException(status_code=401, detail="账号或密码错误")

    _studio_login_failures.pop(ip, None)
    token = jwt.encode(
        {"sub": u["username"], "role": u["role"], "exp": datetime.now(timezone.utc) + timedelta(hours=24)},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    return {"access_token": token, "user": u}


@app.get("/api/billing/me")
def billing_me(user: dict = Depends(get_current_user)):
    return {
        "user": user,
        "cost_per_run": settings.GENERATE_COST_CREDITS,
        "ifdian_creator_url": settings.IFDIAN_CREATOR_URL,
        "ledger": get_credit_ledger(user["username"]),
    }


@app.post("/api/billing/claim-ifdian")
def claim_ifdian(req: ClaimIffdianRequest, user: dict = Depends(get_current_user)):
    ok, msg, new_bal = claim_ifdian_order_for_user(req.out_trade_no, user["username"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "credits": new_bal}


@app.post("/api/billing/redeem")
def redeem_code(req: RedeemRequest, user: dict = Depends(get_current_user)):
    ok, msg, new_bal = redeem_code_for_user(req.code, user["username"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "credits": new_bal}


@app.post("/api/admin/redeem-codes")
def admin_create_codes(req: CreateCodesRequest, _: dict = Depends(require_admin)):
    codes = generate_redeem_codes(req.credits, req.count)
    return {"codes": codes, "credits_each": req.credits}


@app.post("/api/pay/webhook/ifdian/{secret}")
async def ifdian_webhook(secret: str, request: Request):
    """爱发电官方 Webhook 接收入口（必须返回 {"ec": 200}）"""
    if not hmac.compare_digest(secret, settings.IFDIAN_WEBHOOK_SECRET):
        return JSONResponse(status_code=403, content={"ec": 403, "em": "forbidden"})
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"ec": 400, "em": "invalid json"})

    order_obj = body.get("data", {}).get("order")
    if not isinstance(order_obj, dict):
        return {"ec": 200, "em": "ok"}

    ok, msg = await asyncio.to_thread(ingest_ifdian_webhook_order, order_obj)
    if not ok:
        print(f"[IFDIAN_WEBHOOK_REJECT] {msg}")
        return JSONResponse(status_code=400, content={"ec": 400, "em": msg})
    return {"ec": 200, "em": "ok"}


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/api/projects")
def api_list_projects(user: dict = Depends(get_current_user)):
    return list_runs(user["username"], user["role"])


@app.get("/api/projects/{run_id}")
def api_get_project(run_id: str, user: dict = Depends(get_current_user)):
    data = get_run(run_id, user["username"], user["role"])
    if not data:
        raise HTTPException(status_code=404, detail="记录不存在或无权查看")
    return data


@app.post("/api/generate")
async def api_generate_stream(req: GenerateRequest, user: dict = Depends(get_current_user)):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _daily_gen_counts[today] >= 100:
        raise HTTPException(status_code=429, detail="今日工作台总生成配额已达上限")

    run_id = f"RUN_{uuid.uuid4().hex[:8].upper()}"
    cost = settings.GENERATE_COST_CREDITS
    ok, current_bal = await asyncio.to_thread(
        atomic_deduct_credits, user["username"], cost, f"Multi-Agent生成《{req.product_name[:20]}》", run_id
    )
    if not ok:
        raise HTTPException(status_code=402, detail=f"积分不足（需要 {cost} 积分，当前剩余 {current_bal} 积分），请先充值或使用兑换码")

    _daily_gen_counts[today] += 1
    init_state = {
        "run_id": run_id,
        "product_name": req.product_name.strip(),
        "selling_points": req.selling_points.strip(),
        "platform": req.platform,
        "simulate_violation": req.simulate_violation,
        "strategy_brief": {},
        "marketing_copy": "",
        "storyboard": [],
        "visual_prompt": "",
        "compliance_passed": False,
        "compliance_score": 0,
        "compliance_feedback": "",
        "revision_count": 0,
        "poster_url": "",
        "poster_model": "",
        "agent_logs": [],
    }

    async def event_stream():
        async with _gen_semaphore:
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()
            final_state = dict(init_state)

            def _worker():
                try:
                    for chunk in studio_graph.stream(init_state, stream_mode="updates"):
                        loop.call_soon_threadsafe(queue.put_nowait, ("update", chunk))
                except Exception as exc:
                    print(f"[STUDIO_ERROR] {exc}")
                    loop.call_soon_threadsafe(queue.put_nowait, ("error", "多智能体生成暂时繁忙，已自动退还积分"))
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, ("done", None))

            task = asyncio.create_task(asyncio.to_thread(_worker))

            while True:
                kind, payload = await queue.get()
                if kind == "done":
                    break
                if kind == "error":
                    new_bal = await asyncio.to_thread(add_credits, user["username"], cost, "生成异常自动全额退还", run_id)
                    yield f"data: {json.dumps({'event': 'error', 'message': payload, 'credits': new_bal}, ensure_ascii=False)}\n\n"
                    await task
                    return

                for node_name, output in payload.items():
                    if isinstance(output, dict):
                        final_state.update(output)
                    event_msg = {
                        "event": "node_update",
                        "node": node_name,
                        "logs": final_state.get("agent_logs", []),
                        "revision_count": final_state.get("revision_count", 0),
                    }
                    yield f"data: {json.dumps(event_msg, ensure_ascii=False)}\n\n"

            await task
            refunded = False
            if final_state.get("poster_model") == "local_svg_fallback":
                latest_bal = await asyncio.to_thread(add_credits, user["username"], cost, "生图接口异常退还积分(赠SVG兜底海报)", run_id)
                refunded = True
            else:
                info = await asyncio.to_thread(get_user_info, user["username"])
                latest_bal = info["credits"] if info else 0

            await asyncio.to_thread(save_run, run_id, req.product_name, req.platform, final_state, user["username"])
            await asyncio.to_thread(_prune_old_images, 100)
            yield f"data: {json.dumps({'event': 'complete', 'data': final_state, 'credits': latest_bal, 'refunded': refunded}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
