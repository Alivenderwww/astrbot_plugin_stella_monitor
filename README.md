# 星塔旅人更新监控 AstrBot 插件

监控《星塔旅人》各区服的：

1. **官方公告**（cn/global/jp/tw 的更新维护公告，只报没报过的）；
2. **启动器客户端版本**（各区服最新客户端版本，逆向启动器 API）；
3. **国服 Nova 远端资源热更**（★ 在本机客户端更新**之前**侦测服务器资源热更）。

第 3 项直接解密国服远端资源清单 `nova-static.yostar.cn/meta/win.html`（AES-128-CBC + protobuf，
详见主项目 `research/nova-hotupdate-findings-2026-07-23.md`），`HEAD` 比 ETag，变了才拉取+解密+与上次快照 diff，
按补丁归类报"替换 X / 纳入 Y"。无需在服务器安装游戏，无需鉴权/账号。解密纯 Python 内置（装 pycryptodome/cryptography 更快）。
目前仅国服已确认解密，其余区服待各自客户端 ClientConfig 提取密钥后支持。

## 命令

- `/stella_bind`：绑定当前 QQ 私聊/会话为推送目标
- `/stella_unbind`：取消绑定
- `/stella_status`：查看绑定状态、版本基线、远端热更基线、Nova key 是否已配置
- `/stella_check`：手动检查（**只读，不动基线**，不会影响给绑定会话的正常推送）
- `/stella_novakey <16字符key>`：设置国服 Nova 清单解密 key（持久化到状态）。留空则查看状态。**建议私聊 bot 设置。**

## 基线与推送的可靠性设计

- **检测与提交分离**：`_scan()` 只检测不动基线；只有在【推送成功】或【无订阅者】时才 `_commit()` 推进基线。
  → 若某轮推送全部失败，基线不前移，下一轮用**累积增量**重试，**不会漏报**。
- 版本增量始终是"上次已提交 → 当前"（如 1.6→1.7，不会退回报 1.5→1.7）；连续运行时逐次递进，中途宕机则下次给累积增量。
- Nova 热更 diff 基线是"上一次 win.html 快照"，报告里带 ETag 短标识（如 `F176E6→A1B2C3`）标明从哪一版到哪一版。

## Nova 解密 key 说明

Nova 远端热更的**内容明细**需要国服客户端烘焙的 AES key（16 字符）。三种配置途径（优先级从高到低）：
AstrBot 配置项 `nova_meta_key` > 命令 `/stella_novakey` > 环境变量 `STELLA_NOVA_META_KEY` / 插件目录下 `nova_key.local`。
**未配置也能用**——降级为纯 ETag 检测（报"服务器资源变了"，但列不出具体变更包）。key 不随仓库发布。

首次定时检查只建立基线（含 Nova 远端清单快照），不发送历史内容；后续发现新版本、更新维护公告或服务器资源热更才推送。

## 文件

- `main.py`：插件主体（AstrBot Star）
- `nova.py` / `launcher_api.py`：与主项目 `ssmon/` 同源（Nova 解密+diff；四区独立配置的启动器版本查询）
