# -*- coding: utf-8 -*-
"""AstrBot plugin for Stella Sora announcements and launcher versions."""

import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# 同目录模块（与主项目 ssmon 同源）。注入 sys.path 以兼容 AstrBot 的加载方式。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nova            # noqa: E402  Nova 远端热更清单解密 + diff
import launcher_api    # noqa: E402  四区独立配置的启动器版本查询

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


REGION_NAMES = {"cn": "国服", "global": "国际服", "jp": "日服", "tw": "台服"}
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
def _get_json(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def fetch_launcher(region):
    """查某区服最新客户端版本。四区 API 基址/salt/启动器版本各不同，见 launcher_api.py。"""
    return launcher_api.game_config(region)


def fetch_news(region, size):
    url = "%s/api/resource/news?type=latest&index=1&size=%d" % (NEWS_BASE[region], size)
    data = _get_json(url, {"Accept": "application/json", "User-Agent": "Mozilla/5.0 StellaSoraMonitor"})
    return ((data.get("data") or {}).get("rows") or [])


@register("astrbot_plugin_stella_monitor", "Alivender", "星塔旅人各区服更新监控（含 Nova 远端热更预更新侦测）", "0.5.0")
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
        # Nova 解密 key 优先级：AstrBot 配置 > 运行时命令(state) > 环境变量/本地文件(nova.py)。留空则降级为纯 ETag 检测。
        nova_key = (self.config.get("nova_meta_key") or self.state.get("nova_key") or "").strip()
        if nova_key:
            nova.set_meta_key("cn", nova_key)
        # 检测间隔：运行时命令 /stella_interval 设的值（state）覆盖配置默认。
        if self.state.get("interval_minutes"):
            self.interval_minutes = max(5, int(self.state["interval_minutes"]))
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._monitor_loop())

    def _load_state(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"bound_umos": [], "launcher": {}, "news": {}, "nova_etag": {}}

    def _save_state(self):
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _origin(event):
        return getattr(event, "unified_msg_origin", None)

    @staticmethod
    def _arg_after(event, cmd):
        """取命令后的参数字符串，兼容 message_str 含/不含命令前缀的各 AstrBot 版本。"""
        text = (getattr(event, "message_str", "") or "").strip()
        for pre in ("/" + cmd, cmd):
            if text.startswith(pre):
                return text[len(pre):].strip()
        return text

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

        def _ver(r):
            cv = self.state["launcher"].get(r, "未记录")
            rev = (self.state.get("nova_rev") or {}).get(r)
            return ("%s.%s" % (cv, rev)) if (rev and cv != "未记录") else cv
        versions = ["%s=%s" % (REGION_NAMES.get(r, r), _ver(r)) for r in self.regions]
        nova_regions = [REGION_NAMES.get(r, r) for r in self.regions
                        if nova.REGION_NOVA.get(r) and (self.state.get("nova_etag") or {}).get(r)]
        nova_line = ("\n远端热更基线：%s" % "、".join(nova_regions)) if nova_regions else ""
        nova_key = "已配置" if nova.has_key("cn") else "未配置（仅 ETag 检测，/stella_novakey 设置）"
        yield event.plain_result("星塔旅人监控\n当前会话已绑定：%s\n检测间隔：%d 分钟\n版本基线：%s%s\nNova 解密 key：%s"
                                 % (bound, self.interval_minutes, "，".join(versions), nova_line, nova_key))

    @filter.command("stella_check")
    async def stella_check(self, event: AstrMessageEvent):
        # 只读查询：不推进基线（否则会"偷走"定时循环给绑定会话的推送）。
        async with self._lock:
            result, _pending = await self._scan()
        yield event.plain_result(result or "检查完成：暂未发现新的版本、公告或服务器热更。")

    @filter.command("stella_novakey")
    async def stella_novakey(self, event: AstrMessageEvent):
        """设置国服 Nova 远端清单解密 key（16 字符）。建议私聊 bot 使用。无参数则查看当前状态。"""
        arg = self._arg_after(event, "stella_novakey")
        if not arg:
            status = "已配置" if nova.has_key("cn") else "未配置"
            yield event.plain_result("Nova 解密 key 当前：%s。\n用法：/stella_novakey <16字符key> 设置（设置后可解密远端清单、列出具体变更包）。" % status)
            return
        if len(arg) != 16:
            yield event.plain_result("key 应为 16 字符（AES-128），当前 %d 字符，请检查。" % len(arg))
            return
        nova.set_meta_key("cn", arg)
        self.state["nova_key"] = arg
        self._save_state()
        yield event.plain_result("已设置 Nova 解密 key，下次检测即可解密远端清单并列出变更明细。")

    @filter.command("stella_interval")
    async def stella_interval(self, event: AstrMessageEvent):
        """设置检测间隔（分钟，≥5）。无参数则查看当前值。运行时生效并持久化，覆盖面板配置默认值。"""
        arg = self._arg_after(event, "stella_interval")
        if not arg:
            yield event.plain_result("当前检测间隔：%d 分钟。\n用法：/stella_interval <分钟数，≥5>（下一轮起生效；想立刻检测用 /stella_now）。"
                                     % self.interval_minutes)
            return
        try:
            n = int(arg)
        except ValueError:
            yield event.plain_result("请给一个整数分钟数（≥5），例如 /stella_interval 15。")
            return
        n = max(5, n)
        self.interval_minutes = n
        self.state["interval_minutes"] = n
        self._save_state()
        yield event.plain_result("已设置检测间隔为 %d 分钟（下一轮起生效）。" % n)

    @filter.command("stella_now")
    async def stella_now(self, event: AstrMessageEvent):
        """立刻检测一次：扫描 → 推进基线 → 推送给绑定会话（不必等定时间隔）。"""
        async with self._lock:
            message, pending = await self._scan()
            await self._dispatch(message, pending, exclude=self._origin(event))
        yield event.plain_result(message or "已立即检测：暂无新的版本、公告或服务器热更。")

    async def _dispatch(self, message, pending, exclude=None):
        """把一轮检测结果推给绑定会话，推送成功（或无其他订阅者）才 _commit 推进基线。

        exclude：跳过该会话（用于 /stella_now：发起者已在命令回复里看到结果，避免重复推送）。
        """
        if not message:
            self._commit(pending)
            return
        targets = [o for o in self.state["bound_umos"] if o != exclude]
        delivered = False
        for origin in targets:
            try:
                await self.context.send_message(origin, MessageChain().message(message))
                delivered = True
            except Exception as exc:
                logger.warning("星塔旅人推送失败 %s: %s", origin, exc)
        if delivered or not targets:
            self._commit(pending)
        else:
            logger.warning("星塔旅人：本轮推送全部失败，基线不前移，下轮以累积增量重试。")

    async def _monitor_loop(self):
        """AstrBot 4.26.x 没有 scheduled_task 装饰器，使用插件后台任务兼容运行。

        检测与提交分离：先 _scan()（只读，不动基线），只有在【推送成功】或【无订阅者】时才 _commit()
        推进基线。若本轮推送全部失败，基线不前移，下一轮会用累积增量重试——避免漏报。
        """
        try:
            while True:
                await asyncio.sleep(self.interval_minutes * 60)
                async with self._lock:
                    message, pending = await self._scan()
                    await self._dispatch(message, pending)
        except asyncio.CancelledError:
            return

    async def _scan(self):
        """检测一轮，**只读**——不写基线、不落盘快照。返回 (播报消息, pending 待提交更新)。

        基线的推进由调用方在合适时机（推送成功后）用 _commit(pending) 完成。这样：
          - 手动 /stella_check 只 _scan 不 _commit → 不会"偷走"定时循环给绑定会话的推送；
          - 定时循环推送成功才 _commit → 发送失败不丢通知，下轮累积重试。
        """
        changes = []
        pending = {"launcher": {}, "news": {}, "nova_etag": {}, "nova_snap": {}, "nova_rev": {}}
        # 空状态代表首次检查。首次只记录当前状态，不把历史内容当成新更新。
        has_baseline = bool(self.state.get("launcher") or self.state.get("news"))
        for region in self.regions:
            if region not in REGION_NAMES:
                continue
            # L 线：客户端版本
            try:
                launcher = await asyncio.to_thread(fetch_launcher, region)
                version = launcher.get("game_latest_version")
                old = self.state["launcher"].get(region)
                if version and old and version != old:
                    changes.append("【%s】客户端版本：%s → %s" % (REGION_NAMES[region], old, version))
                if version:
                    pending["launcher"][region] = version
            except Exception as exc:
                logger.warning("星塔旅人 %s 启动器接口失败：%s", region, exc)
            # B 线：公告
            try:
                rows = await asyncio.to_thread(fetch_news, region, self.news_size)
                for row in rows:
                    title = (row.get("title") or "").strip()
                    if not title or not UPDATE_HINT.search(title):
                        continue
                    key = "%s:%s" % (region, row.get("id") or title)
                    if key not in self.state["news"] and key not in pending["news"]:
                        if has_baseline:
                            changes.append("【%s】%s%s" % (REGION_NAMES[region], title, ("\n" + row["link"]) if row.get("link") else ""))
                        pending["news"][key] = row.get("publishTime") or int(time.time() * 1000)
            except Exception as exc:
                logger.warning("星塔旅人 %s 公告接口失败：%s", region, exc)
            # C 线：Nova 远端资源热更（本机客户端更新之前侦测）。目前仅 cn 已确认解密。
            if nova.REGION_NOVA.get(region):
                try:
                    head = await asyncio.to_thread(nova.head_manifest, region)
                    etag = head.get("etag")
                    old_etag = (self.state.get("nova_etag") or {}).get(region)
                    if not nova.has_key(region):
                        # 未配置解密 key：纯 ETag 检测（能报"变了"，列不出明细）。
                        if etag and etag != old_etag:
                            if old_etag:
                                changes.append("【%s】服务器资源清单有变化（%s→%s，未配 Nova 解密 key，无法列明细）"
                                               % (REGION_NAMES[region], old_etag[:8], etag[:8]))
                            pending["nova_etag"][region] = etag
                    else:
                        snap = self.data_dir / ("nova_%s.pb" % region)
                        if etag and (etag != old_etag or not snap.exists()):
                            new_mani, plaintext, etag2 = await asyncio.to_thread(nova.get_manifest, region)
                            if snap.exists():
                                d = nova.diff_manifests(nova.parse_manifest(snap.read_bytes()), new_mani)
                                summary = nova.summarize(d)
                                if summary:
                                    cver = pending["launcher"].get(region) or self.state["launcher"].get(region) or "?"
                                    orev, nrev = d.get("res_rev", (0, 0))
                                    changes.append("【%s】服务器资源热更（本机更新前）：%s.%s → %s.%s\n%s"
                                                   % (REGION_NAMES[region], cver, orev, cver, nrev, summary))
                            pending["nova_etag"][region] = etag2
                            pending["nova_snap"][region] = plaintext
                            pending["nova_rev"][region] = new_mani.res_revision()
                except Exception as exc:
                    logger.warning("星塔旅人 %s Nova 资源接口失败：%s", region, exc)
        message = ("" if not changes else
                   "【星塔旅人更新提醒】\n" + "\n\n".join(changes[:12])
                   + "\n\n检测时间：" + datetime.now().strftime("%Y-%m-%d %H:%M"))
        return message, pending

    def _commit(self, pending):
        """把 _scan 产出的 pending 更新写入基线（含 Nova 快照落盘）。"""
        self.state["launcher"].update(pending["launcher"])
        self.state["news"].update(pending["news"])
        self.state.setdefault("nova_etag", {}).update(pending["nova_etag"])
        self.state.setdefault("nova_rev", {}).update(pending.get("nova_rev", {}))
        for region, plaintext in pending["nova_snap"].items():
            (self.data_dir / ("nova_%s.pb" % region)).write_bytes(plaintext)
        self._save_state()

    async def terminate(self):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._save_state()
