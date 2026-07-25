# 星塔旅人更新监控 AstrBot 插件

按区服监控《星塔旅人》的：

1. **启动器客户端版本**；
2. **官方公告**；
3. **各服 Nova 远端资源热更**。

## 命令

服代码：`cn` 国服 · `tw` 台服 · `en` 国际服 · `jp` 日服 · `kr` 韩服 · `*` 全部。

- `/stella_bind <cn|tw|en|jp|kr|*>`：绑定当前会话为推送目标，选择推送哪个服。。
- `/stella_unbind <cn|tw|en|jp|kr|*>`：取消绑定。
- `/stella_check <cn|tw|en|jp|kr|*>`：立刻检测一次并推进基线，同时回显各服现状。
- `/stella_interval <分钟>`：设置检测间隔（≥5）。
- `/stella_novakey <cn|tw|en|jp|kr> <16字符key>`：设置某服 Nova 清单解密 key。建议私聊使用。

一个会话可只订阅某几个服。首次检测某服只建立基线、不发历史内容；之后该服有新版本/更新维护公告/资源热更才推送到绑定了该服的会话。

## AstrBot 配置面板

- `interval_minutes`：检测间隔（分钟，≥5）。仅作首次启动初始值；运行时用 `/stella_interval` 改。
- `news_size`：每服读取的最新公告数量。
- `nova_key_cn` / `nova_key_tw` / `nova_key_en` / `nova_key_jp` / `nova_key_kr`：各服 Nova 清单 AES 解密 16 字符 key。留空则该服仅指纹变化检测、不解密明细。