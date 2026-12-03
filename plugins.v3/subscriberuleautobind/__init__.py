"""SubscribeRuleAutoBind: 新订阅自动绑洗版规则组插件 (MoviePilot V3)。

v0.1.0:
- 监听宿主 SubscribeAdded 事件：新建订阅后立即按类型补绑规则组
  （电影→「电影」，电视剧→「电视剧」），并按配置开洗版（best_version=1）
  与全集洗版（best_version_full=1，仅电视剧）。
- 宿主 get_service 注册兜底定时扫（默认每 5 分钟），补绑事件漏掉的
  （如插件停用期间新建的）与存量未绑订阅。
- 只填空、不覆盖：订阅已有规则组时跳过并记日志；其它类型（音乐等）跳过。
- 规则组字段名不写死：运行时在真实订阅对象上按候选名探测（binder.py），
  真机版本与源码分支不一致也不怕；探不到就只处理洗版开关并记日志。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

try:
    from app.schemas.types import EventType
except Exception:  # 无宿主环境（本地测试）时的最小替身
    class EventType:  # type: ignore
        """仅供本地导入/测试的替身，宿主里用真实枚举。"""

        PluginAction = "PluginAction"
        SubscribeAdded = "SubscribeAdded"

try:
    from app.sdk.events import Event, eventmanager
except Exception:  # 无宿主环境（本地测试）时的最小替身
    Event = None  # type: ignore
    eventmanager = None  # type: ignore

try:
    from app.sdk.plugin import _PluginBase
except Exception:  # 无宿主环境（本地测试）时的最小替身
    class _PluginBase:
        """仅供本地导入/测试的替身基类。"""

        _data_path_override = None
        chain = None

        def get_data_path(self):
            if self._data_path_override:
                return Path(self._data_path_override)
            return Path.cwd() / ".subscriberuleautobind_data"

        def update_config(self, config):
            self._saved_config = config
            return True

        def post_message(self, *args, **kwargs):
            return None

try:
    from app.sdk.logging import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("SubscribeRuleAutoBind")

try:
    from .binder import bind_one, get_bound_groups, sweep_all
    from .config import AutoBindConfig
except ImportError:  # 直接以顶层模块加载时
    from binder import bind_one, get_bound_groups, sweep_all
    from config import AutoBindConfig


class SubscribeRuleAutoBind(_PluginBase):
    """新建订阅自动绑洗版规则组插件主类。"""

    plugin_name = "订阅规则自动绑定"
    plugin_desc = "新建订阅后自动按类型绑优先级规则组（电影→电影，电视剧→电视剧）" \
        "并开洗版；另有定时兜底扫，补绑漏网与存量未绑订阅。只填空，不覆盖手动设置。"
    plugin_icon = "SubscribeRuleAutoBind.png"
    plugin_version = "0.1.0"
    plugin_author = "Hu"
    author_url = ""
    plugin_config_prefix = "subscriberuleautobind_"
    plugin_order = 60
    auth_level = 1

    _config: AutoBindConfig | None = None
    _oper = None
    _enabled_at: str | None = None
    _recent: list = []
    _last_sweep: dict | None = None

    # ---------- 生命周期 ----------

    def init_plugin(self, config: dict = None):
        self._config = AutoBindConfig.from_dict(config)
        self._enabled_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        self._recent = []
        self._last_sweep = None
        logger.info("[SubscribeRuleAutoBind] 插件已启用：电影组=%s，电视剧组=%s，"
                    "洗版=%s，全集洗版=%s，兜底扫=%s，含存量=%s",
                    self._config.movie_rule_group, self._config.tv_rule_group,
                    self._config.enable_best_version,
                    self._config.enable_best_version_full,
                    self._config.sweep_cron, self._config.bind_existing)

    def get_state(self) -> bool:
        return bool(self._config and self._config.enabled)

    def stop_service(self):
        pass

    # ---------- 宿主操作 ----------

    def _get_oper(self):
        """懒取 SubscribeOper（宿主内可用；本地测试返回 None）。"""
        if self._oper is not None:
            return self._oper
        try:
            from app.db.subscribe_oper import SubscribeOper
            self._oper = SubscribeOper()
        except Exception as exc:
            logger.warning("[SubscribeRuleAutoBind] 取 SubscribeOper 失败: %s", exc)
            self._oper = False
        return self._oper or None

    def _record(self, text: str):
        stamp = time.strftime("%H:%M:%S", time.localtime())
        self._recent.insert(0, "%s %s" % (stamp, text))
        del self._recent[20:]

    def _bind_new(self, sid: int):
        oper = self._get_oper()
        if oper is None:
            logger.warning("[SubscribeRuleAutoBind] 无 SubscribeOper，无法补绑订阅 %s", sid)
            return
        changed, reason = bind_one(oper, self._config, sid)
        if changed:
            self._record("订阅 %s：%s" % (sid, reason))

    def sweep_once(self):
        """兜底扫：由宿主 get_service 定时触发，也可由 /sweep_now 手动触发。"""
        if not self.get_state() or self._config is None:
            return {"bound": 0, "skipped": 0, "failed": 0, "details": ["插件未启用"]}
        oper = self._get_oper()
        if oper is None:
            return {"bound": 0, "skipped": 0, "failed": 1,
                    "details": ["无 SubscribeOper"]}
        since = None if self._config.bind_existing else self._enabled_at
        bound, skipped, failed, details = sweep_all(oper, self._config, since=since)
        result = {"bound": bound, "skipped": skipped, "failed": failed,
                  "details": details}
        self._last_sweep = result
        for line in details:
            self._record(line)
        logger.info("[SubscribeRuleAutoBind] 兜底扫完成：补绑 %d，跳过 %d，失败 %d",
                    bound, skipped, failed)
        return result

    # ---------- 新订阅事件 ----------

    def _handle_subscribe_added(self, event) -> None:
        if not self.get_state() or self._config is None:
            return
        data = getattr(event, "event_data", None) or {}
        sid = data.get("subscribe_id")
        if not sid:
            logger.warning("[SubscribeRuleAutoBind] SubscribeAdded 事件无 subscribe_id")
            return
        logger.info("[SubscribeRuleAutoBind] 新订阅 %s，开始补绑", sid)
        try:
            self._bind_new(int(sid))
        except Exception as exc:
            logger.warning("[SubscribeRuleAutoBind] 补绑订阅 %s 异常: %s", sid, exc)

    if eventmanager is not None:
        @eventmanager.register(EventType.SubscribeAdded)
        def subscribe_added(self, event: "Event") -> None:
            """宿主环境：按官方模式注册 SubscribeAdded 处理器。"""
            self._handle_subscribe_added(event)
    else:
        def subscribe_added(self, event) -> None:
            """本地测试环境：无宿主事件管理器时，方法仍可直接调用单测。"""
            self._handle_subscribe_added(event)

    # ---------- 定时服务 ----------

    def get_service(self) -> list[dict[str, Any]]:
        """兜底定时扫，由宿主调度器管理。"""
        if not self.get_state() or self._config is None:
            return []
        try:
            from apscheduler.triggers.cron import CronTrigger
            trigger = CronTrigger.from_crontab(self._config.sweep_cron)
        except Exception as exc:
            logger.warning("[SubscribeRuleAutoBind] sweep_cron %s 非法或调度器不可用"
                           " (%s)，兜底定时扫不注册（事件补绑仍可用）",
                           self._config.sweep_cron, exc)
            return []
        return [
            {
                "id": "SubscribeRuleAutoBind.Sweep",
                "name": "订阅规则自动绑定-兜底扫描",
                "trigger": trigger,
                "func": self.sweep_once,
                "kwargs": {},
            }
        ]

    # ---------- API ----------

    def get_api(self) -> list[dict[str, Any]]:
        return [
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "summary": "绑定状态",
                "description": "当前配置与最近补绑记录",
            },
            {
                "path": "/sweep_now",
                "endpoint": self.api_sweep_now,
                "methods": ["POST"],
                "summary": "立即兜底扫一次",
                "description": "立即扫描全部订阅并补绑未绑的",
            },
        ]

    def api_status(self):
        total = unbound = None
        oper = self._get_oper()
        if oper is not None:
            try:
                subs = oper.list() or []
                total = len(subs)
                unbound = 0
                for sub in subs:
                    if not get_bound_groups(sub):
                        unbound += 1
            except Exception as exc:
                logger.warning("[SubscribeRuleAutoBind] /status 统计失败: %s", exc)
        return {
            "enabled": self.get_state(),
            "config": self._config.to_dict() if self._config else {},
            "total_subscribes": total,
            "unbound_subscribes": unbound,
            "last_sweep": self._last_sweep,
            "recent": list(self._recent),
        }

    def api_sweep_now(self):
        return self.sweep_once()

    # ---------- 表单与页面 ----------

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return []

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        def switch(model, label, hint=""):
            props = {"model": model, "label": label}
            if hint:
                props["hint"] = hint
            return {"component": "VSwitch", "props": props}

        def text(model, label, hint="", placeholder=""):
            props = {"model": model, "label": label}
            if hint:
                props["hint"] = hint
            if placeholder:
                props["placeholder"] = placeholder
            return {"component": "VTextField", "props": props}

        def col(content, md=6):
            return {"component": "VCol",
                    "props": {"cols": 12, "md": md}, "content": [content]}

        def row(*cols):
            return {"component": "VRow", "content": list(cols)}

        def card(title, subtitle, *rows_):
            return {
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-4"},
                "content": [
                    {"component": "VCardTitle", "props": {"text": title}},
                    {"component": "VCardSubtitle", "props": {"text": subtitle}},
                    {"component": "VCardText", "content": list(rows_)},
                ],
            }

        def alert(text_):
            return {"component": "VAlert",
                    "props": {"type": "info", "variant": "tonal", "text": text_}}

        cfg = self._config.to_dict() if self._config else AutoBindConfig().to_dict()
        form = [
            card("订阅规则自动绑定",
                 "新建订阅后自动按类型绑规则组并开洗版；只填空，不覆盖你手动设过的。",
                 row(col(switch("enabled", "启用插件"))),
                 row(col(text("movie_rule_group", "电影订阅绑定的规则组",
                             "须与设定 → 优先级规则组里的名字一致", "电影")),
                     col(text("tv_rule_group", "电视剧订阅绑定的规则组",
                              "须与设定 → 优先级规则组里的名字一致", "电视剧"))),
                 row(col(switch("enable_best_version", "同时打开洗版",
                                "把订阅的洗版开关置为开，搜索时走洗版规则组")),
                     col(switch("enable_best_version_full", "同时打开全集洗版",
                                "仅电视剧：只下整季包；默认关"))),
                 row(col(switch("bind_existing", "兜底扫含存量订阅",
                                "关掉后兜底扫只处理插件启用后新建的订阅")),
                     col(text("sweep_cron", "兜底扫描 cron",
                              "事件漏掉时由定时扫补上", "*/5 * * * *"))),
                 row(col(alert("注意：规则组名字必须与设定里的优先级规则组完全一致，"
                               "否则绑定后搜索不到对应规则组。"), md=12)),
                 ),
        ]
        return form, cfg

    def get_page(self) -> list[dict]:
        if self._config is None:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal",
                              "text": "插件未启用或尚未初始化。"},
                }
            ]
        cfg = self._config
        overview = ("电影组 %s · 电视剧组 %s · 洗版 %s · 全集洗版 %s · 兜底扫 %s"
                    % (cfg.movie_rule_group, cfg.tv_rule_group,
                       "开" if cfg.enable_best_version else "关",
                       "开" if cfg.enable_best_version_full else "关",
                       cfg.sweep_cron))
        header = {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mb-4"},
            "content": [
                {"component": "VCardTitle", "props": {"text": "订阅规则自动绑定"}},
                {"component": "VCardSubtitle", "props": {"text": overview}},
            ],
        }
        items = []
        for line in self._recent:
            items.append({
                "component": "VListItem",
                "props": {"title": line},
            })
        if not items:
            items.append({
                "component": "VListItem",
                "props": {"title": "暂无补绑记录（新建订阅后这里会显示）。"},
            })
        return [header,
                {"component": "VList", "content": items}]
