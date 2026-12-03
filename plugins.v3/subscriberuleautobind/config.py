"""SubscribeRuleAutoBind 配置模型。"""
from __future__ import annotations

from dataclasses import dataclass, field


def _as_bool(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on", "开", "是"):
        return True
    if text in ("false", "0", "no", "off", "关", "否"):
        return False
    return default


def _as_str(value, default: str) -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


@dataclass
class AutoBindConfig:
    """插件配置（全部为全局项，无任务概念）。"""

    enabled: bool = True
    # 电影 / 电视剧新建订阅默认绑的规则组名（须与设定里的规则组名一致）
    movie_rule_group: str = "电影"
    tv_rule_group: str = "电视剧"
    # 是否把新建订阅的洗版开关打开（best_version=1）
    enable_best_version: bool = True
    # 是否同时开全集洗版（best_version_full=1，仅电视剧；默认关）
    enable_best_version_full: bool = False
    # 兜底扫的 cron（宿主 get_service 注册）
    sweep_cron: str = "*/5 * * * *"
    # 兜底扫是否处理插件启用前就已存在、且未绑规则组的存量订阅
    bind_existing: bool = True

    @classmethod
    def from_dict(cls, data: dict | None) -> "AutoBindConfig":
        data = data or {}
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            movie_rule_group=_as_str(data.get("movie_rule_group"), "电影"),
            tv_rule_group=_as_str(data.get("tv_rule_group"), "电视剧"),
            enable_best_version=_as_bool(data.get("enable_best_version"), True),
            enable_best_version_full=_as_bool(
                data.get("enable_best_version_full"), False
            ),
            sweep_cron=_as_str(data.get("sweep_cron"), "*/5 * * * *"),
            bind_existing=_as_bool(data.get("bind_existing"), True),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "movie_rule_group": self.movie_rule_group,
            "tv_rule_group": self.tv_rule_group,
            "enable_best_version": self.enable_best_version,
            "enable_best_version_full": self.enable_best_version_full,
            "sweep_cron": self.sweep_cron,
            "bind_existing": self.bind_existing,
        }
