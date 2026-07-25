# -*- coding: utf-8 -*-
"""AstrBot 插件：星塔旅人各区服更新监控（客户端版本 / 官方公告 / 国服等 Nova 远端热更）。"""

import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# AstrBot 重载插件时只清 data.plugins.<插件>.* 命名空间的模块，不清顶层同名模块。
# 不主动清除的话，插件重载后 import 会拿到【首次加载时缓存的旧版】nova/launcher_api（磁盘更新了也不生效）。
for _m in ("nova", "launcher_api"):
    sys.modules.pop(_m, None)
import nova            # noqa: E402
import launcher_api    # noqa: E402

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


REGIONS = ("cn", "tw", "global", "jp", "kr")
REGION_NAMES = {"cn": "国服", "tw": "台服", "global": "国际服", "jp": "日服", "kr": "韩服"}
CODE2REGION = {"cn": "cn", "tw": "tw", "en": "global", "jp": "jp", "kr": "kr"}   # en 对内为 global
NOVA_KEY_FIELD = {"cn": "nova_key_cn", "tw": "nova_key_tw", "global": "nova_key_en", "jp": "nova_key_jp", "kr": "nova_key_kr"}   # 配置字段名（key 单一存储，WebUI/命令共用）
NEWS_BASE = {
    "cn": "https://stellasora.yostar.cn",
    "global": "https://stellasora.global",
    "jp": "https://stellasora.jp",
    "tw": "https://stellasora.stargazer-games.com",
    "kr": "https://stellasora.kr",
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
    return launcher_api.game_config(region)


def fetch_news(region, size):
    url = "%s/api/resource/news?type=latest&index=1&size=%d" % (NEWS_BASE[region], size)
    data = _get_json(url, {"Accept": "application/json", "User-Agent": "Mozilla/5.0 StellaSoraMonitor"})
    return ((data.get("data") or {}).get("rows") or [])


@register("astrbot_plugin_stella_monitor", "Alivender", "星塔旅人各区服更新监控（含 Nova 远端热更预更新侦测）", "0.6.0")
class StellaMonitor(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.news_size = int(self.config["news_size"])
        self.data_dir = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_stella_monitor"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.state = self._load_state()
        self.interval_minutes = int(self.config["interval_minutes"])
        self._apply_nova_keys()
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._monitor_loop())

    def _load_state(self):
        st = {}
        if self.state_path.exists():
            try:
                st = json.loads(self.state_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                logger.warning("星塔旅人：state.json 解析失败，按全新状态处理。")
                st = {}
        for k in ("bindings", "launcher", "news", "nova_etag", "nova_rev"):
            st.setdefault(k, {})
        return st

    def _save_state(self):
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def _apply_nova_keys(self):
        # 每次检测前重装：WebUI 填的 key 无需重载插件即在下次检测生效。
        for region, field in NOVA_KEY_FIELD.items():
            k = (self.config.get(field) or "").strip()
            if k:
                nova.set_meta_key(region, k)

    @staticmethod
    def _origin(event):
        return getattr(event, "unified_msg_origin", None)

    @staticmethod
    def _arg_after(event, cmd):
        text = (getattr(event, "message_str", "") or "").strip()
        for pre in ("/" + cmd, cmd):
            if text.startswith(pre):
                return text[len(pre):].strip()
        return text

    def _parse_regions(self, arg, allow_star):
        a = (arg or "").strip().lower()
        codes = " / ".join(CODE2REGION)   # cn / tw / en / jp / kr（从映射派生，加区服不会漏）
        opts = codes + (" / *" if allow_star else "")
        if not a:
            return None, "请指定服务器：%s。" % opts
        if a == "*":
            if not allow_star:
                return None, "该命令需指定单个服务器：%s。" % codes
            return list(REGIONS), None
        if a in CODE2REGION:
            return [CODE2REGION[a]], None
        return None, "无法识别服务器 %r。可选：%s。" % (arg.strip(), opts)

    def _name(self, region):
        return REGION_NAMES[region]

    def _names(self, regions):
        return "、".join(self._name(r) for r in regions)

    def _version_str(self, region, live_version=None):
        ver = live_version or self.state["launcher"].get(region) or "未知"
        rev = self.state["nova_rev"].get(region)
        return "%s.%s" % (ver, rev) if (rev and ver != "未知") else ver

    @staticmethod
    def _fmt_ms(ms):
        try:
            return datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d")
        except (TypeError, ValueError, OSError):
            return "?"

    @staticmethod
    def _fmt_ts(sec):
        if not sec:
            return "从未"
        try:
            return datetime.fromtimestamp(int(sec)).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            return "?"

    @filter.command("stella_bind")
    async def stella_bind(self, event: AstrMessageEvent):
        """绑定推送目标。用法：/stella_bind <cn|tw|en|jp|kr|*>。"""
        origin = self._origin(event)
        if not origin:
            yield event.plain_result("无法识别当前会话来源。")
            return
        regions, err = self._parse_regions(self._arg_after(event, "stella_bind"), allow_star=True)
        if err:
            yield event.plain_result(err)
            return
        cur = set(self.state["bindings"].get(origin, []))
        cur.update(regions)
        self.state["bindings"][origin] = [r for r in REGIONS if r in cur]
        self._save_state()
        yield event.plain_result("已绑定推送：%s。" % self._names(self.state["bindings"][origin]))

    @filter.command("stella_unbind")
    async def stella_unbind(self, event: AstrMessageEvent):
        """取消绑定。用法：/stella_unbind <cn|tw|en|jp|kr|*>。"""
        origin = self._origin(event)
        regions, err = self._parse_regions(self._arg_after(event, "stella_unbind"), allow_star=True)
        if err:
            yield event.plain_result(err)
            return
        cur = set(self.state["bindings"].get(origin, []))
        cur.difference_update(regions)
        if cur:
            self.state["bindings"][origin] = [r for r in REGIONS if r in cur]
            self._save_state()
            yield event.plain_result("已取消推送：%s。仍在推送：%s。"
                                     % (self._names(regions), self._names(self.state["bindings"][origin])))
        else:
            self.state["bindings"].pop(origin, None)
            self._save_state()
            yield event.plain_result("已取消当前会话的全部星塔旅人推送。")

    @filter.command("stella_check")
    async def stella_check(self, event: AstrMessageEvent):
        """立刻检测一次并推进基线。用法：/stella_check <cn|tw|en|jp|kr|*>。"""
        regions, err = self._parse_regions(self._arg_after(event, "stella_check"), allow_star=True)
        if err:
            yield event.plain_result(err)
            return
        async with self._lock:
            region_changes, pending, snapshot = await self._scan(regions)
            self.state["last_check"] = int(time.time())
            self._commit(pending)
            await self._dispatch(region_changes, exclude=self._origin(event))
        yield event.plain_result(self._check_reply(regions, region_changes, snapshot))

    @filter.command("stella_interval")
    async def stella_interval(self, event: AstrMessageEvent):
        """设置检测间隔（分钟，≥5）。用法：/stella_interval <分钟>。"""
        arg = self._arg_after(event, "stella_interval")
        if not arg:
            yield event.plain_result("请给分钟数（≥5），例如 /stella_interval 15。当前 %d 分钟。" % self.interval_minutes)
            return
        try:
            n = int(arg)
        except ValueError:
            yield event.plain_result("分钟数必须是整数，例如 /stella_interval 15。")
            return
        if n < 5:
            yield event.plain_result("检测间隔不能小于 5 分钟。")
            return
        self.interval_minutes = n
        self.config["interval_minutes"] = n
        self.config.save_config()
        yield event.plain_result("已设置检测间隔为 %d 分钟（下一轮起生效）。" % n)

    @filter.command("stella_novakey")
    async def stella_novakey(self, event: AstrMessageEvent):
        """设置某服 Nova 清单解密 key。用法：/stella_novakey <cn|tw|en|jp|kr> <16字符key>。建议私聊。"""
        parts = self._arg_after(event, "stella_novakey").split()
        if len(parts) != 2:
            yield event.plain_result("用法：/stella_novakey <cn|tw|en|jp|kr> <16字符key>。")
            return
        regions, err = self._parse_regions(parts[0], allow_star=False)
        if err:
            yield event.plain_result(err)
            return
        region, key = regions[0], parts[1]
        if nova.REGION_NOVA.get(region) is None:
            yield event.plain_result("%s 暂无 Nova 远端清单接口，不接受 key。" % self._name(region))
            return
        if len(key) != 16:
            yield event.plain_result("key 应为 16 字符（AES-128），当前 %d 字符。" % len(key))
            return
        nova.set_meta_key(region, key)
        self.config[NOVA_KEY_FIELD[region]] = key   # 与 WebUI 同一存储，持久化
        self.config.save_config()
        yield event.plain_result("已设置 %s 的 Nova 解密 key，下次检测即可解密清单并列出明细。" % self._name(region))

    async def _dispatch(self, region_changes, exclude=None):
        for region, changes in region_changes.items():
            if not changes:
                continue
            message = self._format_changes(region, changes)
            targets = [o for o, regs in self.state["bindings"].items() if region in regs and o != exclude]
            for origin in targets:
                try:
                    await self.context.send_message(origin, MessageChain().message(message))
                except Exception as exc:
                    logger.warning("星塔旅人推送失败 %s: %s", origin, exc)

    def _format_changes(self, region, changes):
        return ("【星塔旅人 · %s 更新】\n" % self._name(region)
                + "\n\n".join(changes)
                + "\n\n检测时间：" + datetime.now().strftime("%Y-%m-%d %H:%M"))

    def _check_reply(self, regions, region_changes, snapshot):
        changed = [r for r in regions if region_changes.get(r)]
        lines = ["🔍 星塔旅人 · 已检测（%s）%s"
                 % (self._names(regions), "" if changed else "，暂无新变化")]
        if changed:
            lines.append("发现更新：")
            for r in changed:
                for c in region_changes[r]:
                    lines.append("· 【%s】%s" % (self._name(r), c.replace("\n", " ")))
        lines.append("各服现状：")
        for r in regions:
            s = snapshot.get(r, {})
            title, ts = s.get("news_title"), s.get("news_time")
            news = ("｜ 最新公告：%s（%s）" % (title, self._fmt_ms(ts))) if title else ""
            lines.append("· %s %s %s" % (self._name(r), self._version_str(r, s.get("version")), news))
        lines.append("上次检测：%s · 自动间隔：%d 分钟" % (self._fmt_ts(self.state.get("last_check")), self.interval_minutes))
        return "\n".join(lines)

    async def _monitor_loop(self):
        try:
            while True:
                await asyncio.sleep(self.interval_minutes * 60)
                async with self._lock:
                    region_changes, pending, _snap = await self._scan(list(REGIONS))
                    await self._dispatch(region_changes)
                    self.state["last_check"] = int(time.time())
                    self._commit(pending)
        except asyncio.CancelledError:
            return

    async def _scan(self, regions):
        region_changes = {}
        snapshot = {}
        pending = {"launcher": {}, "news": {}, "nova_etag": {}, "nova_snap": {}, "nova_rev": {}}
        for region in regions:
            changes = []
            snap = {}
            has_baseline = (region in self.state["launcher"]) or any(
                k.startswith(region + ":") for k in self.state["news"])
            try:
                launcher = await asyncio.to_thread(fetch_launcher, region)
                version = launcher.get("game_latest_version")
                old = self.state["launcher"].get(region)
                if version:
                    snap["version"] = version
                    pending["launcher"][region] = version
                    if old and version != old:
                        changes.append("客户端版本：%s → %s" % (old, version))
            except Exception as exc:
                logger.warning("星塔旅人 %s 启动器接口失败：%s", region, exc)
            try:
                rows = await asyncio.to_thread(fetch_news, region, self.news_size)
                if rows:
                    latest = max(rows, key=lambda x: x.get("publishTime") or 0)   # 接口置顶优先，按发布时间取真正最新
                    snap["news_title"] = (latest.get("title") or "").strip()
                    snap["news_time"] = latest.get("publishTime")
                for row in rows:
                    title = (row.get("title") or "").strip()
                    if not title or not UPDATE_HINT.search(title):
                        continue
                    key = "%s:%s" % (region, row.get("id") or title)
                    if key not in self.state["news"] and key not in pending["news"]:
                        if has_baseline:
                            changes.append("公告：%s%s" % (title, ("\n" + row["link"]) if row.get("link") else ""))
                        pending["news"][key] = row.get("publishTime") or int(time.time() * 1000)
            except Exception as exc:
                logger.warning("星塔旅人 %s 公告接口失败：%s", region, exc)
            if nova.REGION_NOVA.get(region) is not None:
                try:
                    head = await asyncio.to_thread(nova.head_manifest, region)
                    etag = head.get("fingerprint")
                    old_etag = self.state["nova_etag"].get(region)
                    if not nova.has_key(region):
                        snap["nova_note"] = "未配 key（仅指纹检测）"
                        if etag and etag != old_etag:
                            if old_etag:
                                changes.append("服务器资源清单有变化（%s→%s，未配 Nova key，无法列明细）"
                                               % (old_etag[:8], etag[:8]))
                            pending["nova_etag"][region] = etag
                    elif not etag:
                        snap["nova_note"] = "head 无指纹（crc64/etag 均空，len=%s）" % head.get("length")
                    else:
                        snap_pb = self.data_dir / ("nova_%s.pb" % region)
                        if etag != old_etag or not snap_pb.exists():
                            new_mani, plaintext, etag2 = await asyncio.to_thread(nova.get_manifest, region)
                            new_rev = new_mani.res_revision()
                            if snap_pb.exists():
                                d = nova.diff_manifests(nova.parse_manifest(snap_pb.read_bytes()), new_mani)
                                summary = nova.summarize(d)
                                if summary:
                                    cver = pending["launcher"].get(region) or self.state["launcher"].get(region) or "?"
                                    orev, nrev = d.get("res_rev", (0, 0))
                                    changes.append("服务器资源热更（本机更新前）：%s.%s → %s.%s\n%s"
                                                   % (cver, orev, cver, nrev, summary))
                            pending["nova_etag"][region] = etag2
                            pending["nova_snap"][region] = plaintext
                            pending["nova_rev"][region] = new_rev
                            snap["nova_note"] = "解密OK rev=%s" % new_rev
                        else:
                            snap["nova_note"] = "指纹未变，用基线 rev"
                except Exception as exc:
                    snap["nova_note"] = "err: %s: %s" % (type(exc).__name__, exc)
                    logger.warning("星塔旅人 %s Nova 资源接口失败：%s", region, exc)
            snapshot[region] = snap
            if changes:
                region_changes[region] = changes
        return region_changes, pending, snapshot

    def _commit(self, pending):
        self.state["launcher"].update(pending["launcher"])
        self.state["news"].update(pending["news"])
        self.state["nova_etag"].update(pending["nova_etag"])
        self.state["nova_rev"].update(pending["nova_rev"])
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
