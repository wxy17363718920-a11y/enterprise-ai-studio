import re
from dataclasses import dataclass


@dataclass
class AdComplianceResult:
    passed: bool
    score: int
    violations: list[str]
    feedback: str


class AdvertisingLawChecker:
    """确定性《广告法》违禁极限词审查规则引擎"""

    PROHIBITED_TERMS = [
        "第一", "唯一", "最棒", "最好", "最便宜", "全网最低", "绝对",
        "100%有效", "根治", "包治", "国家级", "世界级", "顶级", "史上最强", "零副作用",
    ]

    @classmethod
    def check(cls, text: str) -> AdComplianceResult:
        found = [term for term in cls.PROHIBITED_TERMS if re.search(re.escape(term), text, re.IGNORECASE)]
        if not found:
            return AdComplianceResult(True, 96, [], "未命中《广告法》极限违禁词，文案符合发布规范。")
        score = max(20, 90 - len(found) * 20)
        return AdComplianceResult(
            False,
            score,
            found,
            f"检测到涉嫌违反《广告法》的极限词汇：{', '.join(found)}。请替换为客观体验或实测数据表达，禁止使用绝对化用语。",
        )
