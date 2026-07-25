# -*- coding: utf-8 -*-
"""启动器 API 客户端 —— 直接查各区服的最新客户端版本，无需抓包、无需等自己更新。

来源：逆向各区服 Electron 启动器 app.asar。鉴权算法逐字扒自 @launcher/utils 的 getAuthHeader：

    head = { game_tag, time: floor(now/1000), version }        # version = 启动器 app 版本
    sign = md5( JSON.stringify(head) + data + salt )           # data = 请求体（GET 为 ""）
    Authorization = JSON.stringify({ head, sign })

★ 各区服不是共用一套常量：API 基址 / 启动器版本 / salt / game_tag 都不同，必须按区取。
   实测自各区 1.x-setup.exe 里的 resources/app.asar（getAuthHeader 调用处硬编码）：

   区服    API 基址                                   启动器版本  salt                              game_tag
   国服    launcher-api.yostar.net                    1.3.0       872550AD59A235662C5B7D5F88CEBE4B  StellaSora_CN
   国际服  api-launcher-en.yo-star.com                1.6.0       DE7108E9B2842FD460F4777702727869  StellaSora_EN
   日服    api-launcher-jp.yo-star.com                1.6.0       DE7108E9B2842FD460F4777702727869  StellaSora_JP
   台服    api-launcher-tw.stargazer-games.com        1.6.0       DE7108E9B2842FD460F4777702727869  StellaSora_TW
   韩服    api-launcher-kr.yo-star.com                1.6.0*      DE7108E9B2842FD460F4777702727869  StellaSora_KR

   （海外四区共用一套 yo-star salt；国服单独一套 yostar.net。base/salt/tag 均一手扒自各区
    <区>_Gamelauncher/resources/app.asar 的 getAuthHeader 调用处。
    *韩服 version 为海外占位：其 app.asar 未干净暴露启动器 app 版本，而服务器不校验 version，用海外值。）

★ 关于 version 字段：实测服务器**只校验 sign（从 head 自算，自洽）+ salt，不校验 version 的具体值**
   （国服用 `9.9.9` / `banana` 均返回 200，只有空串失败）。故这里的版本号只是取自各区启动器的占位值，
   **不随启动器滚动而失效**，也不需要跟着更新——保留真实值仅为稳妥。base/salt/tag 才是关键项。

端点（GET，带 Authorization 头）：
    /api/launcher/game/config          ★ game_latest_version + game_latest_file_path + decompression_size
    /api/launcher/base/config          启动器背景/公告
    /api/launcher/operations/resource  横幅/新闻
"""
import hashlib
import json
import time
import urllib.request

# 各区服独立配置（逆向自各自启动器 app.asar）。
REGION_API = {
    'cn': {
        'base': 'https://launcher-api.yostar.net',
        'salt': '872550AD59A235662C5B7D5F88CEBE4B',
        'version': '1.3.0',
        'tag': 'StellaSora_CN',
    },
    'global': {
        'base': 'https://api-launcher-en.yo-star.com',
        'salt': 'DE7108E9B2842FD460F4777702727869',
        'version': '1.6.0',
        'tag': 'StellaSora_EN',
    },
    'jp': {
        'base': 'https://api-launcher-jp.yo-star.com',
        'salt': 'DE7108E9B2842FD460F4777702727869',
        'version': '1.6.0',
        'tag': 'StellaSora_JP',
    },
    'tw': {
        'base': 'https://api-launcher-tw.stargazer-games.com',
        'salt': 'DE7108E9B2842FD460F4777702727869',
        'version': '1.6.0',
        'tag': 'StellaSora_TW',
    },
    'kr': {
        'base': 'https://api-launcher-kr.yo-star.com',
        'salt': 'DE7108E9B2842FD460F4777702727869',
        'version': '1.6.0',   # 海外占位（version 不被服务器校验）；base/salt/tag 一手扒自 KR app.asar
        'tag': 'StellaSora_KR',
    },
}

# 各区服的 game_tag（供显示；由 REGION_API 派生，保持向后兼容）。
REGION_GAME_TAG = {r: c['tag'] for r, c in REGION_API.items()}

# 整包下载 CDN（仅国服；整包供全新安装，增量更新走 manifest 差分）。
DOWNLOAD_CDN = 'https://game-launcher-ss-cn.yostar.net'


def _auth_header(cfg, data=''):
    head = {'game_tag': cfg['tag'], 'time': int(time.time()), 'version': cfg['version']}
    head_str = json.dumps(head, separators=(',', ':'), ensure_ascii=False)
    sign = hashlib.md5((head_str + data + cfg['salt']).encode('utf-8')).hexdigest()
    return json.dumps({'head': head, 'sign': sign}, separators=(',', ':'), ensure_ascii=False)


def _get(region, path, timeout=20):
    cfg = REGION_API.get(region)
    if not cfg:
        raise ValueError('未知区服：%s（支持 %s）' % (region, '/'.join(REGION_API)))
    req = urllib.request.Request(cfg['base'] + path, headers={
        'User-Agent': 'BestHTTP',
        'Content-Type': 'application/json;charset=UTF-8',
        'Authorization': _auth_header(cfg, ''),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def game_config(region, timeout=20):
    """返回某区服的游戏版本配置 dict（game_latest_version 等），失败抛异常。"""
    j = _get(region, '/api/launcher/game/config', timeout)
    if j.get('code') != 200:
        raise RuntimeError('game/config code=%s msg=%s region=%s' % (j.get('code'), j.get('msg'), region))
    return j.get('data') or {}


def latest_version(region, timeout=20):
    """便捷：只取 game_latest_version 字符串。"""
    return (game_config(region, timeout) or {}).get('game_latest_version')


def download_url(file_path):
    """把 game_latest_file_path 拼成完整下载 URL（整包，仅国服 CDN）。"""
    return DOWNLOAD_CDN + '/' + file_path.lstrip('/')
