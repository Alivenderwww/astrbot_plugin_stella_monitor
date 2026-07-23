# 星塔旅人更新监控 AstrBot 插件

监控《星塔旅人》各区服的：

1. **官方公告**；
2. **启动器客户端版本**；
3. **国服 Nova 远端资源热更**。

## 命令

- `/stella_bind`：绑定当前 QQ 私聊/会话为推送目标
- `/stella_unbind`：取消绑定
- `/stella_status`：查看绑定状态、检测间隔、版本基线、远端热更基线、Nova key 是否已配置
- `/stella_check`：手动查一次，只读
- `/stella_now`：立刻检测一次并推进
- `/stella_interval <分钟>`：设置检测间隔，无参数查看当前值
- `/stella_novakey <16字符key>`：设置国服 Nova 清单解密 key。留空则查看状态。

首次定时检查只建立基线，不发送历史内容；后续发现新版本、更新维护公告或服务器资源热更才推送。

## 文件

- `main.py`：插件主体（AstrBot Star）
- `nova.py` / `launcher_api.py`：与主项目 `ssmon/` 同源
