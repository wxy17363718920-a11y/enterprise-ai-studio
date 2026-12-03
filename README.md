# 企业级 Multi-Agent 多模态营销物料与短视频分镜生成平台 (enterprise-ai-studio)

基于 **LangGraph Multi-Agent + 通义千问/通义万相多模态 + FastAPI SSE + SQLite 积分计费闭环** 构建的商业化 AI 内容生产工作台。

## 多智能体反思闭环架构

```mermaid
flowchart LR
    IN[商品卖点与目标平台] --> P[PlannerAgent 策划洞察]
    P --> C[CreatorAgent 文案 + 4镜短视频分镜 + 生图Prompt]
    C --> R{ComplianceReviewerAgent 广告法规则质检}
    R -->|命中极限词且修订<3次| C
    R -->|审查通过| V[VisualDesignerAgent 通义万相/FLUX/SVG三级容错生图]
    V --> OUT[SSE 实时推演 + 历史落库 + Markdown 交付导出]
```

## 核心亮点
- **Multi-Agent 反思闭环**：LangGraph 条件循环边结合确定性《广告法》违禁词引擎，不合规自动打回重写并控制最大重试次数防死循环。
- **多模态与高可用交付**：输出合规正文、4 镜头短视频分镜脚本（含视频 Prompt）与主视觉海报；支持三级生图兜底与并发信号量保护。
- **商业化计费与安全防线**：多用户 scrypt 加密注册登录、SQLite BEGIN IMMEDIATE 原子积分扣费（失败自动退分）、爱发电 Webhook 二次验真与卡密兑换。

## 快速启动
```bash
cp .env.example .env
./run.sh
```
- Web 工作台：http://127.0.0.1:8002 | 健康探针：GET /health
- 单元测试：PYTHONPATH=. python3 -m pytest -v
