"""SubscribeRuleAutoBind 核心补绑逻辑（与宿主解耦，可单测）。

规则组字段名不写死：真机版本与 main 分支的 Subscribe 模型不一致
（main 里没有 rule_group / best_version_full 列，真机 UI 却有且可持久化），
所以运行时按候选名在真实订阅对象上探测（hasattr），命中哪个用哪个；
一个都命中不了时记一条日志列出该对象实际的全部字段名，并只处理洗版开关。
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("SubscribeRuleAutoBind")

# 订阅记录上「优先级规则组」的候选字段名（按可能性排序，运行时探测）。
RULE_GROUP_CANDIDATES = (
    "rule_groups",
    "rule_group",
    "filter_rule_groups",
    "filter_groups",
    "priority_rule_groups",
    "priority_rules",
    "subscribe_rule_groups",
    "filter_rule_group",
)

# 探测缓存：同一宿主所有订阅是同一模型，字段名只需探一次。
_detected_attr: str | None = None
_detection_done: bool = False

# 订阅类型（Subscribe.type 存中文值）
_MOVIE = "电影"
_TV = "电视剧"


def _detect_rule_group_attr(sub: Any) -> str | None:
    """在真实订阅对象上探测规则组字段名；结果缓存。"""
    global _detected_attr, _detection_done
    if _detection_done:
        return _detected_attr
    _detection_done = True
    for candidate in RULE_GROUP_CANDIDATES:
        try:
            if hasattr(sub, candidate):
                _detected_attr = candidate
                logger.info("[SubscribeRuleAutoBind] 规则组字段确认为 %s",
                            candidate)
                return candidate
        except Exception:
            continue
    try:
        attrs = sorted(
            name for name in vars(sub).keys()
            if not name.startswith("_"))
    except Exception:
        attrs = []
    logger.warning(
        "[SubscribeRuleAutoBind] 订阅对象上未找到规则组字段（候选 %s），"
        "实际字段：%s；本次只处理洗版开关",
        list(RULE_GROUP_CANDIDATES), attrs)
    return None


def reset_detection():
    """单测用：清掉探测缓存。"""
    global _detected_attr, _detection_done
    _detected_attr = None
    _detection_done = False


def _normalize_groups(value: Any) -> list[str]:
    """把规则组字段值归一化为名字列表。支持 list / 逗号串 / JSON 串。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(v).strip() for v in parsed if str(v).strip()]
        except (ValueError, TypeError):
            pass
        return [part.strip() for part in text.split(",") if part.strip()]
    return []


def _encode_groups(groups: list[str], existing_value: Any):
    """按字段现有值的形态回写：字符串字段回逗号串，其它回 list。"""
    if isinstance(existing_value, str):
        return ",".join(groups)
    return list(groups)


def get_bound_groups(sub: Any) -> list[str]:
    """读订阅已绑的规则组（字段未探到时返回空，即视为未绑）。"""
    attr = _detect_rule_group_attr(sub)
    if not attr:
        return []
    try:
        return _normalize_groups(getattr(sub, attr, None))
    except Exception:
        return []


def desired_group(config: Any, sub_type: str) -> str:
    """按订阅类型取应绑的规则组名；其它类型返回空。"""
    if sub_type == _MOVIE:
        return (config.movie_rule_group or "").strip()
    if sub_type == _TV:
        return (config.tv_rule_group or "").strip()
    return ""


def bind_one(subscribe_oper: Any, config: Any, sid: int):
    """补绑一个订阅。返回 (changed, reason)，永不抛错。"""
    try:
        sub = subscribe_oper.get(sid)
    except Exception as exc:
        logger.warning("[SubscribeRuleAutoBind] 读取订阅 %s 失败: %s", sid, exc)
        return False, "读取订阅失败"
    if sub is None:
        logger.warning("[SubscribeRuleAutoBind] 订阅 %s 不存在", sid)
        return False, "订阅不存在"

    name = getattr(sub, "name", "") or ""
    sub_type = getattr(sub, "type", "") or ""
    label = "%s(%s)" % (name, sid)

    if sub_type not in (_MOVIE, _TV):
        logger.info("[SubscribeRuleAutoBind] 跳过 %s：类型 %s 不处理", label, sub_type)
        return False, "非电影/电视剧，跳过"

    group = desired_group(config, sub_type)
    if not group:
        logger.info("[SubscribeRuleAutoBind] 跳过 %s：未配置 %s 规则组",
                    label, sub_type)
        return False, "未配置规则组，跳过"

    bound = get_bound_groups(sub)
    if bound:
        logger.info("[SubscribeRuleAutoBind] 跳过 %s：已有规则组 %s",
                    label, "、".join(bound))
        return False, "已有规则组，跳过"

    payload: dict[str, Any] = {}
    rule_attr = _detect_rule_group_attr(sub)
    if rule_attr:
        payload[rule_attr] = _encode_groups(
            [group], getattr(sub, rule_attr, None))
    else:
        logger.warning("[SubscribeRuleAutoBind] %s 未找到规则组字段，只处理洗版开关",
                       label)

    if getattr(config, "enable_best_version", True) \
            and not getattr(sub, "best_version", 0):
        payload["best_version"] = 1
    if getattr(config, "enable_best_version_full", False) \
            and sub_type == _TV \
            and hasattr(sub, "best_version_full") \
            and not getattr(sub, "best_version_full", 0):
        payload["best_version_full"] = 1

    if not payload:
        logger.info("[SubscribeRuleAutoBind] 跳过 %s：无须改动", label)
        return False, "无须改动"

    try:
        subscribe_oper.update(sid, payload)
    except Exception as exc:
        logger.warning("[SubscribeRuleAutoBind] 补绑 %s 失败: %s", label, exc)
        return False, "写入失败：%s" % exc

    logger.info("[SubscribeRuleAutoBind] 已补绑 %s：规则组=%s，写入=%s",
                label, group, payload)
    return True, "已补绑：规则组 %s" % group


def sweep_all(subscribe_oper: Any, config: Any, since: str | None = None):
    """兜底扫全部订阅并补绑。since 为 "%Y-%m-%d %H:%M:%S" 时，
    创建时间早于 since 的存量订阅跳过（bind_existing=False 时用）。
    返回 (bound, skipped, failed) 与明细。"""
    try:
        subscribes = subscribe_oper.list()
    except Exception as exc:
        logger.warning("[SubscribeRuleAutoBind] 列订阅失败: %s", exc)
        return 0, 0, 1, ["列订阅失败：%s" % exc]
    bound = skipped = failed = 0
    details: list[str] = []
    for sub in subscribes or []:
        sid = getattr(sub, "id", None)
        if sid is None:
            continue
        if since:
            date = getattr(sub, "date", "") or ""
            if date and date < since:
                skipped += 1
                continue
        changed, reason = bind_one(subscribe_oper, config, sid)
        name = getattr(sub, "name", "") or str(sid)
        if changed:
            bound += 1
            details.append("已补绑 %s：%s" % (name, reason))
        elif reason == "读取订阅失败" or reason.startswith("写入失败"):
            failed += 1
            details.append("失败 %s：%s" % (name, reason))
        else:
            skipped += 1
    return bound, skipped, failed, details
