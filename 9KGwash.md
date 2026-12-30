# 9KGwash 项目约定

> 每次在本项目下新开会话优先读取本文件。功能说明见 `README.md`，完整部署/交接见 `HANDOVER.md`。

## 1. 现状速览

- 当前版本：`9.45.0`（定义于 `backend/app/__init__.py` 的 `BASE_VERSION`）
- 技术栈：Python 3.12 + Flask 3 + gunicorn（单 worker 多线程）+ Telethon/PySocks/segno（频道投稿 Userbot）+ ffmpeg/ffprobe（抽帧探测）+ RapidOCR（本地离线识图回退）；前端原生 HTML/CSS/JS，零 CDN、无构建步骤（`app.css` 末尾统一设计系统 token：6 档字号、34/28px 两档控件高度、胶囊开关、4 变体×3 尺寸按钮、深浅双主题变量）
- 镜像：`ghcr.io/peace2323/9kgwash:latest` / `sha-<commit7>` / `<version>`
- CI：`.github/workflows/build.yml`（先跑全部 39 套回归测试，全绿才构建推送多架构镜像）
- 线上宿主机：Unraid `192.168.6.2`，容器 `9KGwash`，端口 `5050 → 5000`，`/config` 挂载 `/mnt/system_cache/appdata/9KGwash/`

## 2. 目录与模块边界

```text
backend/app/
  __init__.py          BASE_VERSION、构建信息与 cache_key()
  factory.py           create_app()、启动横幅、拉起投递 watcher 与 LTX 调度
  config.py            主运行配置（/config/config.json）
  logging_setup.py     日志分类（all/wash/hound/dedup/deliver/ltx/submit/emby/system）
  routers/
    main.py            洗板/查重/猎犬/日志/进度/webhook 接口
    deliver_api.py     /api/deliver/* 文件投递接口
    ltx_api.py         /api/ltx/* 洗版接口 + 独立 Emby 刷新状态接口（GET/POST /api/ltx/refresh_emby）
    ltx_submit_api.py  /api/ltx/submit/* 频道投稿接口（审图队列、TG 登录、CD2 自检、JavDB 巡检）
  services/
    emby_cache.py      Emby 同步缓存（/config/emby_cache.json），与 LTX 洗版完全隔离
    ltx.py             LTX 洗版核心 + 独立 refresh_emby()（封面缓存 /config/emby_covers/，兼容旧 ltx_covers/）
    ltx_store.py       LTX 配置/状态（/config/ltx.json、ltx_state.json）+ cron 调度线程
    ltxlib_client.py   LTXLib（ltxlib.dpdns.org）兜底客户端：Cookie 有效期解析、阶段 A 轻量探测（仅已确认资源）、阶段 B 直连 ECDH+AES-GCM 加密领链与 CD2 离线提交
    ltx_submit_store.py / ltx_submit_pipeline.py   频道投稿配置/队列/熔断状态与单 Worker 调度
    tg_submitter.py    Telethon Userbot（扫码/手机/2FA 登录）与串行 Bot 状态机
    cd2_client.py      CloudDrive2 纯 Python gRPC-Web 客户端（离线提交/轮询/删除）
    frame_probe.py     本地挂载视频定位、ffprobe 4K/60帧/软字幕探测、ffmpeg 抽 4 帧与四角放大
    frame_inspector.py 频道投稿双引擎识图（OpenAI 兼容 VLM 优先 + 本地 RapidOCR 回退）
    javdb_crawler.py   JavDB 巡检（从第 1 页起、按最大获取链接数停止）、详情页 LTX ED2K 提取与 ED2K 自动优化（含 CF data-cfemail 还原）
    sehuatang_client.py 色花堂（98堂 / sehuatang.net）搜索客户端：自动过 `_safe` 年龄门、提取 formhash、按番号搜索并匹配标题文件大小一致的最新帖子
    deliver.py / deliver_store.py   文件投递规则组与监控线程
    washer.py / webhooks.py / library.py / meta_backup.py / fanhao.py / naming.py / cms.py / progress.py
  templates/index.html 唯一单页模板（8 个视图）
  static/js/app.js     主前端逻辑（hash 路由、原生 JS）
  static/js/ltx_submit.js  频道投稿审图墙与配置前端模块
  static/css/app.css   深浅双主题样式
backend/tests/         39 套独立回归脚本（test_*.py）
```

**核心隔离边界**：
- **Emby 刷新 vs LTX 洗版**：连接设置中的自动（`EMBY_REFRESH_CRON`）和手动刷新只同步 Emby 全部媒体库影片与 `/config/emby_covers/` 海报缓存，使用独立 `_refresh_lock` / `_refresh_job` / `#emby#` 日志分类；**不依赖 LTX `LIBRARIES`、不调用 `judge_item`/avdb、不写 `ltx_state.json`、不触发 `progress("ltx")`**。LTX 仅单向复用封面缓存。
- **配置与敏感信息**：运行配置与凭据全在 `XIBAN_CONFIG_DIR`（默认 `/config`），严禁提交进公开仓库。

## 3. 构建、测试与部署命令

```powershell
# 本地启动（不碰真实挂载、不起后台线程）
cd backend
$env:PYTHONPATH = (Get-Location).Path
$env:XIBAN_CONFIG_DIR = 'D:\tmp\9kg-cfg'
$env:XIBAN_DISABLE_WATCHER = '1'
$env:XIBAN_DISABLE_LTX_SCHEDULER = '1'
python -m app

# 跑单套测试（必须在 backend/ 下用 -m）
cd backend
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONIOENCODING = 'utf-8'
python -m tests.test_ltx

# 前端语法检查（改 app.js 必跑）
node --check backend/app/static/js/app.js
```

- 跑全套测试：遍历 `backend/tests/test_*.py`，在 `backend/` 下逐个执行 `python -m tests.<套件名>`（`.venv/Scripts/python.exe`）。
- 发版流程：改代码 → 升 `backend/app/__init__.py` 的 `BASE_VERSION` → 更新测试（如 `test_ui_polish.py` 版本断言）→ 跑全套 39 套回归与 `node --check` → `git commit -F <utf8文件>` → `git push origin main` → 等 Actions `test` & `build` 全绿。
- Unraid 部署：直连 `ghcr.io` 拉 `latest` 易超时，必须拉不可变标签 `ghcr.io/peace2323/9kgwash:sha-<commit7>`，再 `docker tag` 为 `latest` 并停旧重建（`docker restart` 不会换镜像）。

## 4. 常见坑点

- **测试必须用 `python -m tests.<name>`**，直接 `python tests/xxx.py` 会因包导入失败。
- **PowerShell 5 坑**：`Out-File -Encoding utf8` 会写入 BOM（改用工具或 Python `encoding="utf-8"`）；`git commit -m "... /115open/ ..."` 会被当路径，必须用 `git commit -F <文件>`。
- **改前端必升 `BASE_VERSION`**：静态资源带 `?v={{ asset_ver }}`，不升版本浏览器会拿旧缓存；同步更新 `backend/tests/test_ui_polish.py` 中的 `BASE_VERSION == "..."` 精确断言。
- **固定断言红线**：
  - `test_progress.py` 强断言 `progress.KINDS == ("hound", "dedup", "ltx")` 且 HTML 恰有 **3 个** `class="progress"`，勿新增第 4 类进度条。
  - `test_log_category.py` 强断言日志分类列表精确为 `["all", "wash", "hound", "dedup", "deliver", "ltx", "submit", "emby", "system"]`。
- **`ltx_store.reset_store()` 只清内存**：测试切换场景需同时调 `ltx_store.clear_state()` 与 `emby_cache.reset_cache()`。
- **改 `index.html` 后**本地开发服务需重启进程才能刷新模板。
- **本机无头 Chrome 沙箱限制**：截图常报 crashpad 拒绝访问，前端验证以静态/DOM 断言与 `node --check` 为主。

## 5. 文档更新与跨会话接力规范

- **每次更新容器版本后**：同步更新根目录 `<项目名>.md`（即本项目的 `9KGwash.md`；仅保留目录约定、构建测试命令、常见坑点与最新版本号，保持精简）。
- **跨多会话的大型迭代**：每收尾一个阶段，把「已改文件 + 接口决策 + 下一步 TODO」写入项目根目录临时进度文件 `PLAN.md`（已在 `.gitignore` 中忽略，仅本地使用）；新会话第一句直接读 `PLAN.md` 接力。迭代彻底收尾后删除或归档 `PLAN.md`。
