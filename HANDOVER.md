# 交接说明（HANDOVER）

> 给接手这个项目的下一位（人或 AI 助手）。先读 `README.md` 了解功能，再读本文了解**怎么改、怎么测、怎么发、别踩什么坑**。

## 0. 现状一览

| 项目 | 值 |
| --- | --- |
| 仓库 | https://github.com/PeACE2323/9KGwash （public，分支 `main`） |
| 当前版本 | `9.28.2`（`backend/app/__init__.py` 的 `BASE_VERSION`） |
| 技术栈 | Python 3.12 + Flask 3 + gunicorn（单 worker、8 线程）；前端原生 HTML/CSS/JS，无 CDN、无构建步骤 |
| 镜像 | `ghcr.io/peace2323/9kgwash:latest`（另有 `sha-<commit7>`、`<version>`） |
| 线上 | Unraid `192.168.6.2`，容器名 `9KGwash`，`5050 → 5000` |
| 测试 | `backend/tests/test_*.py` 共 36 套、1852 项断言 |
| CI | `.github/workflows/build.yml`：先跑 36 套测试，全绿才构建并推送镜像 |

版本号会显示在页面右下角和 `/healthz`，形如 `v9.28.2+3e99fb4 · 2026-12-15`。

## 1. 五分钟上手

```bash
git clone https://github.com/PeACE2323/9KGwash.git
cd 9KGwash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt        # Windows
# .venv/bin/pip install -r requirements.txt          # Linux / macOS

cd backend
python -m tests.test_ltx                             # 单套（必须用 -m）
```

跑全套：对 `backend/tests/test_*.py` 逐个执行 `python -m tests.<套件名>`，环境需要：

| 变量 | 作用 |
| --- | --- |
| `PYTHONPATH=<仓库>/backend` | 让 `import app` 能找到 |
| `PYTHONIOENCODING=utf-8` | Windows 控制台中文不乱码 |
| `XIBAN_TEST_TMP=<每套一个独立目录>` | 可选，测试临时目录；不设则用 `backend/tests/_tmp_<套件名>`（已 gitignore） |

本地起服务（不碰真实挂载）：

```powershell
cd backend
$env:PYTHONPATH = (Get-Location).Path
$env:XIBAN_CONFIG_DIR = 'D:\tmp\9kg-cfg'      # 别用 /config
$env:XIBAN_DISABLE_WATCHER = '1'              # 不起投递监控线程
$env:XIBAN_DISABLE_LTX_SCHEDULER = '1'        # 不起 LTX 定时线程
python -m app                                 # http://127.0.0.1:5000
```

## 2. 目录结构

```
backend/
  app/
    __init__.py        版本号 + 构建信息（XIBAN_BUILD_COMMIT / XIBAN_BUILD_TIME）+ cache_key()
    __main__.py        python -m app 入口（PORT 环境变量，默认 5000）
    factory.py         create_app()：蓝图注册、启动横幅、watcher / LTX 调度
    config.py          运行配置（/config/config.json）默认值、归一化、原子读写、路径解析
    logging_setup.py   日志分类（CATEGORY_LABELS + _CATEGORY_TAG_RE）
    routers/
      main.py          /api/status、/api/logs、/api/weight、/api/config、/api/progress、
                       /api/scan_duplicates、/api/scan_empty_folders、/webhook、/emby_webhook …
      deliver_api.py   /api/deliver/*（配置、运行、浏览、预览）
      ltx_api.py       /api/ltx/*（配置、自检、媒体库、扫描、候选、批量下载、状态）
    services/
      fanhao.py        番号识别 + 权重
      naming.py        改名、标记插入、欧美日期、番号裁剪
      washer.py        洗板（决斗、删除、扩展名同权豁免）
      webhooks.py      CD2 入库 / Emby 删除回调、DB 转发
      library.py       查重扫描、空壳目录扫描（空间猎犬）
      meta_backup.py   元数据备份与还原
      deliver.py       文件投递引擎（规则组、链式改名、裁剪）
      deliver_store.py 投递配置持久化 + 监控线程
      ltx.py           LTX 洗版核心（Emby 判据 → avdb 搜源 → 提交下载）
      ltx_store.py     LTX 配置 / 状态持久化 + cron 调度
      progress.py      三类扫描的内存进度登记表
      cms.py           CMS 唤醒（10 秒防抖）
      fs.py / history.py
    templates/index.html   单页（8 个视图：overview / hound / dedup / deliver / ltx / washcfg / config / logs）
    static/js/app.js       全部前端逻辑（hash 路由、无框架）
    static/css/app.css     深色 + 浅色两套主题
  tests/               36 套测试（每套一个独立脚本，自断言、打印「通过 N / 失败 M」）
legacy/                原始 xiban_server.py（对照用，不参与运行）
```

## 3. 架构要点

- **请求链路**：`factory.create_app()` → `config.init_config()` → `setup_logging()` → 注册 `main` / `deliver_api` / `ltx_api` 三个蓝图 → 启动投递 watcher 与 LTX 调度线程（可用 `XIBAN_DISABLE_WATCHER` / `XIBAN_DISABLE_LTX_SCHEDULER` 关掉）。
- **配置存放**（全在 `XIBAN_CONFIG_DIR`，默认 `/config`）：
  - `config.json` 运行配置（路径、权重、webhook 等）
  - `deliver.json` 投递规则组
  - `ltx.json` / `ltx_state.json` LTX 配置与扫描状态
  - `wash_history.json` 洗板记录
  - 全部**原子写**（tmp + fsync + `os.replace`），损坏文件会备份成 `*.broken-<ts>`。
- **日志分类**：`wash / hound / dedup / deliver / ltx / emby / system`。新增分类要同时改 `logging_setup.py` 的 `CATEGORY_LABELS` 和 `_CATEGORY_TAG_RE`（两处）。
- **静态资源缓存**：模板里 CSS/JS 带 `?v={{ asset_ver }}`（`cache_key()` = 版本号 + commit）。**改了前端必须升版本号**，否则浏览器拿旧缓存。
- **前端**：`index.html` 是唯一模板，`app.js` 里 `switchView(name)` 切 `.view`，`VIEW_META` 存标题；没有打包步骤，改完 `node --check app.js` 即可。

## 4. 版本与发布流程（约定）

1. 改代码。
2. `backend/app/__init__.py` 把 `BASE_VERSION` 升一位（修 bug 升 patch，新功能升 minor）。
3. 写/改测试（`backend/tests/test_<主题>.py`），并在 `.github/workflows/build.yml` 的 `test` job 里加一个 step（照抄现有格式，`working-directory: backend`）。
4. 跑全套回归，必须 0 失败。
5. `git commit`（message 用 `-F <utf8 文件>`，避免 PowerShell 引号与 BOM 问题）。
6. `git push origin main`。
7. 等 Actions 的 `test` 与 `build` 两个 job 都 success。
8. 部署（见下）。

## 5. 部署（Unraid）

宿主 `192.168.6.2`，容器 `9KGwash`。**该机器直连 ghcr.io 拉 `latest` 会 `TLS handshake timeout`**，所以用不可变 tag：

```bash
docker pull -q ghcr.io/peace2323/9kgwash:sha-<commit7>
docker run --rm --entrypoint python ghcr.io/peace2323/9kgwash:sha-<commit7> \
  -c "import app;print(app.version_full())"        # 先确认版本
docker tag ghcr.io/peace2323/9kgwash:sha-<commit7> ghcr.io/peace2323/9kgwash:latest
docker stop 9KGwash
docker rename 9KGwash 9KGwash_prev
docker run -d --name 9KGwash --restart unless-stopped \
  -p 5050:5000 \
  -e TZ=Asia/Shanghai -e HOST_OS=Unraid -e HOST_HOSTNAME=Tower -e HOST_CONTAINERNAME=9KGwash \
  -v /mnt/user/Media/CloudDrive/9KG/:/media:rw \
  -v /mnt/user/CloudDrive/:/clouddrive:rw,slave \
  -v /mnt/system_cache/appdata/9KGwash/:/config:rw \
  --label net.unraid.docker.managed=dockerman \
  --label net.unraid.docker.icon=http://192.168.6.2:50560/uploads/b69f5f30-8a52-407f-8c84-191b2f7caab4.png \
  --label 'net.unraid.docker.webui=http://[IP]:[PORT:5050]' \
  ghcr.io/peace2323/9kgwash:latest
# 等十几秒，确认 healthy
curl -s http://192.168.6.2:5050/healthz
docker rm 9KGwash_prev && docker image prune -f
```

- **`docker restart` 不会换镜像**，必须停掉旧容器后重建。
- 回滚：`docker pull ...:sha-<旧commit7>` 再走一遍上面的步骤。
- 容器内 `/config` = 宿主 `/mnt/system_cache/appdata/9KGwash/`，**所有运行配置和密钥都在这里**，不在仓库里。

### 备份 / 迁移线上状态

```bash
docker stop 9KGwash
tar czf /boot/config/plugins/9kgwash-config-$(date +%F).tar.gz -C /mnt/system_cache/appdata 9KGwash
docker start 9KGwash
```

`config.json` 里有 Emby API Key、avdb Token / 账号、DB webhook、STRM webhook；`ltx.json` 里有 avdb 凭据。**这些一律不要提交进公开仓库。**

## 6. 领域规则速查（改之前先看）

- **番号识别** `fanhao.parse_fanhao_info()`：带连字符优先、无连字符兜底；分部号 `MDSR-0006-2` 是独立一部（1~2 位且后面不能跟字母数字，`-4K`/`-1080p` 不算）。
- **权重**：`WEIGHT_ORDER` 可含内置 `UC/C/U/NORMAL` + 自定义 `custom:<id>`，靠前权重高；同一文件命中多个档位取最高。洗板只删低权重；**同权重不同扩展名豁免**（`washer._is_same_weight_other_ext`）。
- **欧美番号**：`naming.find_western()` / `complete_western_date()` / `western_date_forms()`；日期两种写法 `YYYY.MM.DD` 与 `YY.MM.DD`（删除通知要两种都发）。
- **文件投递** `deliver.py`：`GROUPS[*].children[*]`，跨组链式改名（`resolve_matches_by_group`），组级开关 `keep_fanhao_only` / `strip_before_fanhao`，`WESTERN_DATE_COMPLETE`，兜底组。日志必须给出完整落地路径。
- **元数据备份** `meta_backup.py`：洗板后还原海报；备份目录嵌在元数据根里时，扫描会跳过它。
- **LTX 洗版** `ltx.py` + `ltx_store.py`：Emby 判据（path / tags / avdb 三级）→ avdb 搜资源（`website` 枚举 `ltx`/`ltxjav`/`ftav`，`section` 是板块名）→ 手动下载 / 批量下载；页面筛选简化为 6 个标签（`全部`/`可补`/`暂无资源`/`已提交`/`提交失败`/`已是 LTX`），单个「扫描」按钮按当前选中标签扫描；每个媒体库一条 `cron_none`（暂无资源扫描，到点仅扫「暂无资源」更新状态不自动下载）；`dry_run` 不算已提交。
- **进度条** `progress.py`：内存登记表，`/api/progress`，前端 800ms 轮询，运行中最多显示 99%。

## 7. 已知坑

| 坑 | 处理 |
| --- | --- |
| 测试必须 `python -m tests.<name>` | 直接 `python tests/xxx.py` 相对导入会失败 |
| Windows PowerShell 5 `Out-File -Encoding utf8` 写 BOM | 用 Python 写文件（`encoding="utf-8", newline="\n"`） |
| `git commit -m "... /115open/ ..."` 被 PowerShell 当路径 | 用 `git commit -F <文件>` |
| 改 `index.html` 后开发服务器模板不更新 | 重启进程 |
| 前端没有 `--sans` 变量 | 只有 `--mono`，字体继承自 body |
| `ltx_store.reset_store()` 只清内存 | 还要 `ltx_store.clear_state()`，否则 `load_state()` 会把旧状态读回来 |
| 跑冒烟测试时别起后台线程 | 设 `XIBAN_DISABLE_WATCHER=1`、`XIBAN_DISABLE_LTX_SCHEDULER=1` |
| `select` 被系统样式覆盖 | 已 `appearance:none` + 自定义箭头 + `padding-right:32px`，改样式别丢 |
| 页面静态资源被缓存 | 改了前端一定要升 `BASE_VERSION`（`?v=` 跟着变） |
| 浏览器截图（无头 Chrome）在受限沙箱里起不来 | 本机曾报 crashpad `OpenProcess 拒绝访问`；测试只能靠静态/DOM 断言 |

## 8. 交接清单（给项目所有者）

要完整无损地把项目交给下一位，需要提供：

1. **仓库访问**：GitHub 账号 `PeACE2323` 的访问权（public 仓库可读；推送需要 PAT 或账号凭据）。
2. **Unraid 访问**：`192.168.6.2` 的 SSH（root）—— 用于换镜像、看容器日志、备份 `/config`。
3. **线上配置备份**：按第 5 节的 `tar` 命令备份 `/mnt/system_cache/appdata/9KGwash/`（内含 Emby Key、avdb 凭据、投递规则组、LTX 状态）。
4. **只在本机的辅助脚本**：`../.dev/` 下有开发时用过的探测/回归脚本（`run_all.py` 等），**没有进仓库**，可按需一并拷走或忽略。
5. 本地 `.venv` 不需要拷贝，新环境重建即可（`requirements.txt` 只有 flask / requests 等少数依赖）。

交接时最该先跑的一条命令：`cd backend && python -m tests.test_e2e`（端到端 116 项），绿了说明环境没问题。
