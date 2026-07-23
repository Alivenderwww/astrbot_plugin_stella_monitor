# -*- coding: utf-8 -*-
"""AstrBot plugin for Stella Sora announcements and launcher versions."""

import asyncio
import hashlib
import json
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


REGION_NAMES = {"cn": "国服", "global": "国际服", "jp": "日服", "tw": "台服"}
REGION_TAGS = {
    "cn": "StellaSora_CN",
    "global": "StellaSora_EN",
    "jp": "StellaSora_JP",
    "tw": "StellaSora_TW",
}
NEWS_BASE = {
    "cn": "https://stellasora.yostar.cn",
    "global": "https://stellasora.global",
    "jp": "https://stellasora.jp",
    "tw": "https://stellasora.stargazer-games.com",
}
UPDATE_HINT = re.compile(
    r"维护更新|更新说明|版本更新|停机维护|メンテナンス|アップデート|update|maintenance|patch|version",
    re.I,
)
API_BASE = "https://launcher-api.yostar.net"
SALT = "872550AD59A235662C5B7D5F88CEBE4B"
LAUNCHER_VERSION = "1.3.0"


def _get_json(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _auth_header(game_tag):
    head = {"game_tag": game_tag, "time": int(time.time()), "version": LAUNCHER_VERSION}
    raw = json.dumps(head, separators=(",", ":"), ensure_ascii=False)
    sign = hashlib.md5((raw + SALT).encode("utf-8")).hexdigest()
    return json.dumps({"head": head, "sign": sign}, separators=(",", ":"), ensure_ascii=False)


def fetch_launcher(region):
    tag = REGION_TAGS[region]
    data = _get_json(
        API_BASE + "/api/launcher/game/config",
        {
            "User-Agent": "BestHTTP",
            "Content-Type": "application/json;charset=UTF-8",
            "Authorization": _auth_header(tag),
        },
    )
    if data.get("code") != 200:
        raise RuntimeError("code=%s msg=%s" % (data.get("code"), data.get("msg")))
    return data.get("data") or {}


def fetch_news(region, size):
    url = "%s/api/resource/news?type=latest&index=1&size=%d" % (NEWS_BASE[region], size)
    data = _get_json(url, {"Accept": "application/json", "User-Agent": "Mozilla/5.0 StellaSoraMonitor"})
    return ((data.get("data") or {}).get("rows") or [])


@register("astrbot_plugin_stella_monitor", "Alivender", "星塔旅人各区服更新监控", "0.1.1")
class StellaMonitor(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.regions = self.config.get("regions") or list(REGION_NAMES)
        self.interval_minutes = max(5, int(self.config.get("interval_minutes", 30)))
        self.news_size = max(1, min(30, int(self.config.get("news_size", 10))))
        # AstrBot 官方提供的插件数据目录，避免把运行状态写回插件代码目录。
        self.data_dir = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_stella_monitor"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.state = self._load_state()
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._monitor_loop())

    def _load_state(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"bound_umos": [], "launcher": {}, "news": {}}

    def _save_state(self):
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _origin(event):
        return getattr(event, "unified_msg_origin", None)

    @filter.command("stella_bind")
    async def stella_bind(self, event: AstrMessageEvent):
        origin = self._origin(event)
        if not origin:
            yield event.plain_result("无法识别当前会话来源。")
            return
        if origin not in self.state["bound_umos"]:
            self.state["bound_umos"].append(origin)
            self._save_state()
        yield event.plain_result("已绑定当前会话。后续星塔旅人更新将推送到这里。")

    @filter.command("stella_unbind")
    async def stella_unbind(self, event: AstrMessageEvent):
        origin = self._origin(event)
        self.state["bound_umos"] = [x for x in self.state["bound_umos"] if x != origin]
        self._save_state()
        yield event.plain_result("已取消当前会话的星塔旅人推送。")

    @filter.command("stella_status")
    async def stella_status(self, event: AstrMessageEvent):
        bound = "是" if self._origin(event) in self.state["bound_umos"] else "否"
        versions = ["%s=%s" % (REGION_NAMES.get(r, r), self.state["launcher"].get(r, "未记录")) for r in self.regions]
        yield event.plain_result("星塔旅人监控\n当前会话已绑定：%s\n版本基线：%s" % (bound, "，".join(versions)))

    @filter.command("stella_check")
    async def stella_check(self, event: AstrMessageEvent):
        result = await self._check_once(update_baseline=True)
        yield event.plain_result(result or "检查完成：已更新基线，暂未发现新的版本或更新公告。")

    async def _monitor_loop(self):
        """AstrBot 4.26.x 没有 scheduled_task 装饰器，使用插件后台任务兼容运行。"""
        try:
            while True:
                await asyncio.sleep(self.interval_minutes * 60)
                async with self._lock:
                    result = await self._check_once(update_baseline=True)
                if not result:
                    continue
                for origin in list(self.state["bound_umos"]):
                    try:
                        await self.context.send_message(origin, MessageChain().message(result))
                    except Exception as exc:
                        logger.warning("星塔旅人推送失败 %s: %s", origin, exc)
        except asyncio.CancelledError:
            return

    async def _check_once(self, update_baseline):
        changes = []
        # 空状态代表首次检查。首次只记录当前版本/公告，不能把历史内容当成新更新。
        has_baseline = bool(self.state.get("launcher") or self.state.get("news"))
        for region in self.regions:
            if region not in REGION_NAMES:
                continue
            try:
                launcher = await asyncio.to_thread(fetch_launcher, region)
                version = launcher.get("game_latest_version")
                old = self.state["launcher"].get(region)
                if version and old and version != old:
                    changes.append("【%s】客户端版本：%s → %s" % (REGION_NAMES[region], old, version))
                if version and update_baseline:
                    self.state["launcher"][region] = version
            except Exception as exc:
                logger.warning("星塔旅人 %s 启动器接口失败：%s", region, exc)
            try:
                rows = await asyncio.to_thread(fetch_news, region, self.news_size)
                for row in rows:
                    title = (row.get("title") or "").strip()
                    if not title or not UPDATE_HINT.search(title):
                        continue
                    key = "%s:%s" % (region, row.get("id") or title)
                    if key not in self.state["news"]:
                        if has_baseline:
                            changes.append("【%s】%s%s" % (REGION_NAMES[region], title, ("\n" + row["link"]) if row.get("link") else ""))
                        if update_baseline:
                            self.state["news"][key] = row.get("publishTime") or int(time.time() * 1000)
            except Exception as exc:
                logger.warning("星塔旅人 %s 公告接口失败：%s", region, exc)
        if update_baseline:
            self._save_state()
        if not changes:
            return ""
        return "【星塔旅人更新提醒】\n" + "\n\n".join(changes[:12]) + "\n\n检测时间：" + datetime.now().strftime("%Y-%m-%d %H:%M")

    async def terminate(self):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._save_state()
