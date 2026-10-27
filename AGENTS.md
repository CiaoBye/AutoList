# AutoList 协作规范

## 沟通与范围

- 默认使用简体中文沟通。
- 修改前先明确目标、影响范围、文件清单与验收方式。
- 采用最小必要改动，不做无关重构，不随意增加依赖。
- 不在源码、日志、文档或测试输出中写入 API Key、密码、Cookie、Token 等敏感信息。

## 版本与更新日志

- 功能更新、问题修复或可交付界面调整，每次递增 `0.01`，例如 `1.47` → `1.48`。
- 版本号需同步：`app/config.py` 的 `APP_VERSION`、`frontend/package.json` 与 `package-lock.json`（写作 `1.48.0`）、`README.md` 当前版本。`compose.yml` 使用 `latest` 标签，CI 发布时从 `APP_VERSION` 读取版本号，同时推送版本标签与 `latest`。
- 每次版本更新必须同步写入 `CHANGELOG.md`，说明新增、调整、修复和验证结果；README 只描述当前行为，不记录历史版本。

## 架构与界面

- 界面源码在 `frontend/`（Preact + Vite + TypeScript），构建到 `app/static/ui/`，不入库。
- 页面：藏馆 `#/`（只做总览）、书目 `#/films[/:id]`、遴选 `#/pick`、在途 `#/downloads`（只读 Transmission）、补全 `#/complete`（不在一级导航，从书目进入；系列 / 导演里缺的影片）、馆志 `#/timeline`、馆务 `#/settings[/:section]`（不带分区是概览）；一级、二级菜单名统一两个字，均为 hash 路由，必须支持直接访问、刷新恢复以及浏览器前进和后退。
- 影片状态只在服务端计算（`app/services/films.py`），前端不自行推断。
- 前端读取的接口在 `app/responses.py` 声明返回格式（路由写 `response_model`）；前端接口类型只在 `frontend/src/types.ts` 引用生成的类型，不手写字段。改动返回格式后运行 `.venv/bin/python scripts/export_openapi.py` 更新 `frontend/openapi.json`，前端构建会据此重新生成类型。
- 站点接入集中在 `app/sites/`：新增或修正站点优先改站点档案；修改解析逻辑必须用 `tests/fixtures/sites/` 的真实页面回归，新增样本前清除 passkey、签名、用户编号与用户名等账号信息。
- 后台任务统一经 `app/tasks.py` 启动与取消（`SEARCH` / `RECOGNITION` / `LIBRARY` / `AUTOMATION`），不另建运行登记表；外部请求统一经 `app/outbound.py` 的 `safe_request`；新增查询放到 `app/queries/<领域>.py`，路由里不直接写 SQL。
- 数据库结构或数据变更在 `app/migrations.py` 的 `MIGRATIONS` 末尾追加更大编号的步骤，并在 `tests/test_migrations.py` 补测试；新增列写进 `ADDED_COLUMNS`，不要在启动流程里加每次都执行的整理代码。
- 字号、圆角、控件高度、动效时长与缓动只用 `tokens.css` 里的变量（`--fs-*`、`--radius-*`、`--space-*`、`--control-h*`、`--dur-*`、`--ease`），样式里不写裸的字号、圆角与间距数值（间距只用 4 / 8 / 12 / 16 / 20 / 24 / 32 / 48，0、1、2px 的细微调整除外）；所有动效写在 `styles/motion.css` 且放在 `prefers-reduced-motion: no-preference` 里。
- 主题有四套：`paper`（宣纸朱砂）、`jade`（青绿山水）、`lacquer`（玄漆描金）、`darkroom`（暗房红灯），只切换 `frontend/src/tokens.css` 中的变量；其他样式文件不写 `[data-theme` 选择器。主题不只是配色：标题字体、圆角、海报边框与装裱、书架线、徽标样式、馆藏号前缀、页面底纹、缺藏位线条也都是主题变量，组件只引用变量；新增装饰必须关掉后页面依然完整。
- 样式按页面放在 `frontend/src/styles/`（外壳、通用组件与各页面各一个文件，页面的窄屏规则写在该页文件里），由 `app.css` 按固定顺序引入；新增文件要加到 `app.css` 的引入列表。
- 桌面端与移动端都要检查导航、弹窗、空状态和横向溢出。
- 密钥只允许在服务端处理，前端接口仅返回是否已配置；密钥输入留空表示保留原值，清除需显式发送 `clear_<字段>: true`。例外：站点的 Cookie、API Key、RSS 地址（内网自用，使用者明确要求）在站点编辑弹窗里经 `GET /api/sites/{id}/secrets` 按需读取并明文显示，站点列表等其他接口仍只返回是否已配置，该接口不缓存。

## 验证与部署

- 修改 Python 后运行 `python3 -m compileall -q app`、`.venv/bin/ruff check .`（开发依赖见 `requirements-dev.txt`，规则见 `ruff.toml`）与 `.venv/bin/python -m unittest discover -s tests`。
- 测试按领域放在 `tests/test_<领域>.py`（app、security、settings、playlists、recognition、search、sites、submission、tasks、migrations、films），直接从业务模块导入；需要临时数据目录的用例继承 `tests/support.py` 的 `IsolatedAppTestCase`，不要在测试里自建隔离样板。
- 修改前端后在 `frontend/` 运行 `npm run build`（含 `tsc --noEmit` 类型检查与 Vite 构建）；改动页面或路由后再运行 `npm run test:e2e`（Playwright 冒烟测试，本机可设 `PW_CHANNEL=chrome`；新增页面要加进 `frontend/e2e/smoke.spec.ts` 的路由列表）。
- 完成前运行 `git diff --check`。
- 至少验证健康检查、设置脱敏、TMDB / Emby / Transmission / MoviePilot 连接和现有数据完整性。
- 下载只经 MoviePilot 提交到 Transmission，由其写入 `MOVIEPILOT` 与站点名标签，供 MoviePilot 接管整理；AutoList 不直连 Transmission 添加任务；对 Transmission 唯一的写操作是同步时删除“已被新资源取代的停滞旧任务”（`app/services/sync.py`），其余只读。
- 界面更新必须用浏览器在 1440、1024、768、375px 下检查全部页面，并确认控制台无错误。
- **新版本默认部署**：每次递增版本并通过上述验证后，直接执行 `bash scripts/deploy-fnos.sh` 部署到飞牛，无需再征求同意；验证未通过时不部署。
- `scripts/deploy-fnos.sh` 部署前会在容器内用 SQLite 备份接口备份数据库（`/data/playlist-autodown.db.bak-<被替换的版本>-<日期>`，权限 `600`），备份失败即中止；部署后确认健康检查、版本号、设置脱敏、各服务连接与数据完整性，并用浏览器检查线上页面。
- Docker 部署只运行一个 AutoList 容器；完成后只保留当前 AutoList 业务镜像（核对悬空镜像的 Cmd 含 `app.main:app` 后再删除）。
- 数据目录和 `.env` 不进入构建上下文，不覆盖远端持久化数据；未经用户同意不修改生产数据。

## 文档

- 仓库只保留 `README.md`（项目简介、功能、快速开始，保持精简）、`CHANGELOG.md`（版本记录）、`AGENTS.md`（协作规范）与 `CONTEXT.md`（领域术语），不新增审计报告、路线图或原型等历史文档；README 用到的界面截图放在 `docs/screenshots/`（用公开影片数据，不得出现站点名、地址、账号或下载记录）；过时内容直接删除或改写。
- 规格、票据、测试与界面文案使用 `CONTEXT.md` 中的术语；新概念先补充到 `CONTEXT.md`，不要悄悄创造同义词。
- 需求规格与实现票据保存在本地 `.scratch/<feature-slug>/`（`spec.md` 与 `issues/<NN>-<slug>.md`，顶部保留 `Status:` 行），不入库，完成后删除。
