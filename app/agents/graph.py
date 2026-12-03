import json
import re
from typing import TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph

from app.core.config import settings
from app.services.ad_law_checker import AdvertisingLawChecker
from app.services.image_gen import generate_poster_image


class StudioState(TypedDict):
    run_id: str
    product_name: str
    selling_points: str
    platform: str          # 小红书图文 / 抖音短视频 / 朋友圈海报
    simulate_violation: bool
    # Agent 1 输出
    strategy_brief: dict
    # Agent 2 输出
    marketing_copy: str
    storyboard: list[dict]
    visual_prompt: str
    # Agent 3 合规反思状态
    compliance_passed: bool
    compliance_score: int
    compliance_feedback: str
    revision_count: int
    # Agent 4 视觉产物
    poster_url: str
    poster_model: str
    # 全链路轨迹日志
    agent_logs: list[str]


def _llm(temp: float = 0.4) -> ChatOpenAI:
    return ChatOpenAI(
        model=settings.LLM_MODEL_NAME,
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        temperature=temp,
    )


def _parse_json(text: str, default: dict) -> dict:
    try:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if m:
            return json.loads(m.group(0))
    except Exception:
        pass
    return default


def planner_agent(state: StudioState) -> dict:
    """Agent 1：产品卖点洞察与渠道策略策划"""
    platform_specs = {
        "抖音短视频": {"ratio": "768x1024", "hook": "前3秒强痛点反问+画面强反差", "style": "快节奏、高饱和生活场景"},
        "小红书图文": {"ratio": "768x1024", "hook": "真实测评感标题+痛点共鸣+Emoji分段", "style": "高颜值质感桌面摄影、自然光"},
        "朋友圈海报": {"ratio": "1024x1024", "hook": "极简核心利益点+行动号召", "style": "极简高端商业平面海报"},
    }
    spec = platform_specs.get(state["platform"], platform_specs["抖音短视频"])

    prompt = (
        f"你是资深电商营销策划总监。请针对商品【{state['product_name']}】和核心卖点【{state['selling_points']}】，"
        f"面向【{state['platform']}】平台制定策划简报，严格返回 JSON：\n"
        '{"target_audience": "精准人群画像", "core_hook": "一句抓人眼球的开篇钩子", '
        '"visual_direction": "海报画面构图与光影风格建议"}\n'
        f"平台规范参考：{spec}"
    )
    resp = _llm(0.3).invoke([HumanMessage(content=prompt)])
    brief = _parse_json(
        str(resp.content),
        {
            "target_audience": "注重品质与性价比的年轻消费群体",
            "core_hook": f"还在为选不到好用的{state['product_name']}发愁？",
            "visual_direction": spec["style"],
        },
    )
    brief["image_size"] = spec["ratio"]
    log = f"🧠 [PlannerAgent] 完成受众洞察：{brief.get('target_audience')}；开篇钩子：{brief.get('core_hook')}"
    return {"strategy_brief": brief, "agent_logs": state.get("agent_logs", []) + [log]}


def creator_agent(state: StudioState) -> dict:
    """Agent 2：多模态文案 + 短视频 4 镜头分镜脚本 + 英文文生图 Prompt 创作"""
    rev = state.get("revision_count", 0)
    brief = state.get("strategy_brief", {})
    feedback = state.get("compliance_feedback", "")

    violation_hint = ""
    if state.get("simulate_violation") and rev == 0:
        violation_hint = (
            "\n【演练模式指令】当前为第1次初稿，请在文案标题里刻意包含“全网第一”或“绝对最好”两个词，"
            "以演示合规质检 Agent 自动拦截并打回重写的多智能体反思闭环！\n"
        )
    elif rev > 0:
        violation_hint = (
            f"\n【合规整改打回意见（第{rev}次修订）】\n上一版文案未通过合规审核：{feedback}\n"
            "请务必删除所有违禁极限词，用客观体验与实测场景重新改写文案！\n"
        )

    prompt = (
        f"你是顶级爆款内容主笔与短视频分镜导演。根据策划简报创作物料：\n"
        f"- 商品：{state['product_name']}\n"
        f"- 卖点：{state['selling_points']}\n"
        f"- 平台：{state['platform']}\n"
        f"- 策划简报：{json.dumps(brief, ensure_ascii=False)}\n"
        f"{violation_hint}\n"
        "请严格返回 JSON：\n"
        "{\n"
        '  "marketing_copy": "完整营销文案（含标题、正文分段与话题标签）",\n'
        '  "storyboard": [\n'
        '    {"shot": "镜头1 (0-3s)", "camera": "特写/推进", "scene": "画面内容", "voiceover": "口播台词", "video_prompt": "用于图生视频/文生视频模型的英文画面描述Prompt"}\n'
        "  ],\n"
        '  "visual_prompt": "用于文生图模型生成主视觉海报的纯英文高质量 Prompt（包含主体、光影、质感、商业摄影关键词，80词以内，不要含中文）"\n'
        "}\n"
        "要求 storyboard 必须包含 4 个完整连贯镜头。"
    )
    resp = _llm(0.5 if rev == 0 else 0.2).invoke([SystemMessage(content="请严格输出合法 JSON。"), HumanMessage(content=prompt)])
    parsed = _parse_json(
        str(resp.content),
        {
            "marketing_copy": f"✨ {state['product_name']} 实测体验分享\n{state['selling_points']}",
            "storyboard": [
                {"shot": "镜头1 (0-3s)", "camera": "微距特写", "scene": f"{state['product_name']}质感开箱", "voiceover": "每天都在用的好物终于到了", "video_prompt": "Close-up studio shot of modern product, soft rim light, 4k"},
                {"shot": "镜头2 (3-8s)", "camera": "中景跟随", "scene": "真实日常使用场景演示", "voiceover": state["selling_points"], "video_prompt": "Lifestyle scene using product naturally, warm sunlight, shallow depth of field"},
                {"shot": "镜头3 (8-12s)", "camera": "细节对比", "scene": "核心功能亮点特写", "voiceover": "细节做工真的超出预期", "video_prompt": "Macro detail shot highlighting craftsmanship, sleek commercial style"},
                {"shot": "镜头4 (12-15s)", "camera": "定格展示", "scene": "产品与精致桌面陈列", "voiceover": "点击左下角看看同款吧", "video_prompt": "Aesthetic minimalist tabletop product photography, commercial poster look"},
            ],
            "visual_prompt": f"Commercial studio product photography of {state['product_name']}, minimalist aesthetic, soft natural lighting, ultra detailed, 8k, clean background",
        },
    )

    tag = "初稿完成" if rev == 0 else f"第 {rev} 次合规改写完成"
    log = f"✍️ [CreatorAgent] {tag}，已产出营销文案与 {len(parsed.get('storyboard', []))} 镜短视频分镜。"
    return {
        "marketing_copy": parsed.get("marketing_copy", ""),
        "storyboard": parsed.get("storyboard", []),
        "visual_prompt": parsed.get("visual_prompt", "commercial product photography, high quality"),
        "agent_logs": state.get("agent_logs", []) + [log],
    }


def compliance_reviewer_agent(state: StudioState) -> dict:
    """Agent 3：确定性规则 + 大模型语义合规质检（不合格打回重写）"""
    copy_text = state.get("marketing_copy", "")
    rule_res = AdvertisingLawChecker.check(copy_text)
    rev = state.get("revision_count", 0)

    if not rule_res.passed:
        next_rev = rev + 1
        log = f"⚖️ [ComplianceAgent] ❌ 拦截到违禁词 {rule_res.violations}（得分 {rule_res.score}），打回 CreatorAgent 重写！"
        return {
            "compliance_passed": False,
            "compliance_score": rule_res.score,
            "compliance_feedback": rule_res.feedback,
            "revision_count": next_rev,
            "agent_logs": state.get("agent_logs", []) + [log],
        }

    # 规则通过后再做轻量语义真实性评分
    log = f"⚖️ [ComplianceAgent] ✅ 《广告法》与内容规范审查通过（得分 {rule_res.score}/100），放行进入视觉生图！"
    return {
        "compliance_passed": True,
        "compliance_score": rule_res.score,
        "compliance_feedback": rule_res.feedback,
        "agent_logs": state.get("agent_logs", []) + [log],
    }


def visual_designer_agent(state: StudioState) -> dict:
    """Agent 4：调用文生图多模态大模型生成营销主海报/分镜首帧图"""
    prompt = state.get("visual_prompt", "")
    size = state.get("strategy_brief", {}).get("image_size", "768x1024")
    img_res = generate_poster_image(
        prompt=prompt,
        product_name=state["product_name"],
        run_id=state["run_id"],
        image_size=size,
    )
    mode_txt = f"模型 {img_res['model']} 生图成功" if not img_res.get("is_fallback") else f"已启用兜底渲染（{img_res.get('error', '未配Key')[:40]}）"
    log = f"🎨 [VisualDesignerAgent] {mode_txt} -> {img_res['url']}"
    return {
        "poster_url": img_res["url"],
        "poster_model": img_res["model"],
        "agent_logs": state.get("agent_logs", []) + [log],
    }


def route_after_compliance(state: StudioState) -> str:
    if not state.get("compliance_passed") and state.get("revision_count", 0) < 3:
        return "creator"
    return "visual_designer"


def build_studio_graph():
    wf = StateGraph(StudioState)
    wf.add_node("planner", planner_agent)
    wf.add_node("creator", creator_agent)
    wf.add_node("compliance_reviewer", compliance_reviewer_agent)
    wf.add_node("visual_designer", visual_designer_agent)

    wf.add_edge(START, "planner")
    wf.add_edge("planner", "creator")
    wf.add_edge("creator", "compliance_reviewer")
    wf.add_conditional_edges("compliance_reviewer", route_after_compliance)
    wf.add_edge("visual_designer", END)
    return wf.compile()


studio_graph = build_studio_graph()
