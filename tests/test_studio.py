import uuid
from fastapi.testclient import TestClient

from app.agents.graph import route_after_compliance
from app.core.config import settings
from app.db.database import atomic_deduct_credits, create_user, generate_redeem_codes, init_db, redeem_code_for_user
from app.main import app
from app.services.ad_law_checker import AdvertisingLawChecker
from app.services.image_gen import _create_fallback_svg


def test_ad_law_blocks_prohibited_words():
    res = AdvertisingLawChecker.check("这款耳机全网第一，绝对最好用！")
    assert res.passed is False
    assert "第一" in res.violations


def test_ad_law_passes_clean_copy():
    res = AdvertisingLawChecker.check("这款降噪耳机实测降噪深度达48dB，通勤佩戴舒适。")
    assert res.passed is True


def test_reflection_loop_routing():
    assert route_after_compliance({"compliance_passed": False, "revision_count": 1}) == "creator"
    assert route_after_compliance({"compliance_passed": True, "revision_count": 1}) == "visual_designer"


def test_fallback_svg_poster_creation():
    url = _create_fallback_svg("TEST_RUN", "测试商品", "studio shot", "unit test")
    assert url.startswith("/static/generated/TEST_RUN")


def test_atomic_deduct_and_redeem_single_use():
    init_db()
    uname = f"u_{uuid.uuid4().hex[:6]}"
    ok, _ = create_user(uname, "pass1234")
    assert ok is True

    # 初始送 20 积分，连扣 4 次成功，第 5 次原子拦截防止负余额
    for idx in range(4):
        d_ok, _ = atomic_deduct_credits(uname, 5, "测试扣除", f"R{idx}")
        assert d_ok is True
    d_fail, bal = atomic_deduct_credits(uname, 5, "超额扣除", "R_FAIL")
    assert d_fail is False
    assert bal == 0

    # 卡密仅能核销一次
    code = generate_redeem_codes(100, 1)[0]
    r1, _, b1 = redeem_code_for_user(code, uname)
    r2, _, _ = redeem_code_for_user(code, uname)
    assert r1 is True and b1 == 100
    assert r2 is False


def test_ifdian_webhook_test_event_and_auth_guard():
    client = TestClient(app)
    assert client.get("/api/projects").status_code == 401
    secret = settings.IFDIAN_WEBHOOK_SECRET
    resp = client.post(
        f"/api/pay/webhook/ifdian/{secret}",
        json={"ec": 200, "em": "ok", "data": {"type": "order", "order": {"out_trade_no": "202106232138371083454010626"}}},
    )
    assert resp.status_code == 200
    assert resp.json()["ec"] == 200
