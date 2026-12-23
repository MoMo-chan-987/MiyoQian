# 原神实时便笺：原版米游签原理、接口协议与本次 fork 实现

> 面向想理解原理并继续维护本 fork 的用户。除特别说明外，本文描述的是本仓库 2026-12-23 的代码与实测结果；文中的账号名、昵称、UID、数值均为虚构示例，不含任何真实凭据。范围是国服《原神》的只读实时便笺（含首页预览、Web 端 `1034` 人工人机验证与 `serve --open-browser` 启动方式）；国际服（HoYoLAB）暂不支持。

**先给结论**

- 原版米游签把登录换票、设备身份、任务执行、Web 控制台、调度和推送分成独立层；实时便笺沿用同一套 V2 凭据、设备档案与 HTTP 客户端，新增 `tasks/daily_note.py`、`service/daily_note.py` 与 Web 人工验证接口。
- `dailyNote` 是 `api-takumi-record.mihoyo.com` 上的只读 GET，请求带 V2 Cookie、DS2 签名与服务端签发的 `device_fp`；角色列表来自 `getUserGameRolesByCookie?game_biz=hk4e_cn`。
- `5003`、`1034`、`-100` 分别属于设备/风控层、账号级人机验证、登录失效三类；`1034` 时 Web 便笺页会自动弹出米游社 Geetest，人工完成后换取短期 `x-rpc-challenge` 并自动重查；不自动打码、不绕过风控。
- 「洞天财瓮」是存放「洞天宝钱」的容器，接口的 `home_coin` 是其中宝钱的数量。上限与积攒速度随账号状态变化，必须取接口返回值，不能写死为旧文档里的 160/2400，也不能假设永远是实测时的 200/2000。
- Web 首页「签到」视图的账号面板下方有「便笺预览」，与便笺页共享同一份 `noteData`（不新增 API、进入便笺页不重复请求）；`serve --open-browser`（别名 `--open`）或 `run.bat` 会在服务实际监听后打开默认浏览器。

## 1. 原版米游签工作原理

原版米游签是一个带本地 Web 控制台的米游社签到工具：用米游社 App 扫码登录并保存 V2 凭据；按账号执行国服游戏社区签到、可选的云游戏签到、米游币社区任务与商品兑换；由常驻调度器每日执行，并通过多种渠道推送结果。下面按数据链路拆开，最后给出关键模块表。

### 1.1 登录：扫码 → stoken → V2 Cookie

国服账号的常规登录不需要手填 Cookie，流程实现于 `miyouqian/auth/login.py`：

1. Web 控制台或 `python main.py login` 调用 `QRLogin.fetch()`：`POST https://passport-api.mihoyo.com/account/ma-cn-passport/app/createQRLogin`，取得二维码 `url` 与 `ticket`。
2. `QRLogin.wait()` 每 2 秒轮询 `queryQRLoginStatus`，状态依次为 `Init` → `Scanned` → `Confirmed`；确认后返回 `stoken`（`v2_` 开头）、`mid` 与 `stuid`（来自 `user_info.aid`）。默认最多等 120 秒。
3. `PassportLogin.get_additional_tokens()` 用 stoken 调 `POST https://passport-api.mihoyo.com/account/ma-cn-session/app/exchange` 两次：`dst_token_type=2` 换 `ltoken_v2`（约 365 天），`dst_token_type=4` 换 `cookie_token_v2`（约 48 小时）；请求体带 `src_token.token_type=1` 与 `mid`，外层由 `crypto.ds_exchange()` 签名。
4. `core/cookies.py::build_cookie()` 把它们与 uid、mid 拼成网页 Cookie：`account_id_v2`、`account_mid_v2`、`cookie_token_v2`、`ltmid_v2`、`ltoken_v2`、`ltuid_v2`。正常登录只保存 V2 凭证，不再拼旧版 `ltuid`/`ltoken`。
5. `core/config.py::save_config()` 把 `cookie`、`stuid`、`stoken`、`mid` 拆到 `data/credentials.yaml`，`config.yaml` 只写账号名、区服等普通配置；运行时 `load_config()` 再把两者合并到 `config["accounts"]`。注意：这是明文 YAML，不是加密存储，`data/` 与 `logs/` 都要按敏感目录对待。

| 凭证 | 来源 | 用途与寿命 |
| --- | --- | --- |
| `stoken`（`v2_…`） | 扫码确认结果 | 换 `ltoken_v2` / `cookie_token_v2`；也用于米游币任务的 `stuid/stoken/mid` Cookie |
| `ltoken_v2` | exchange `dst_token_type=2` | 查询绑定角色、游戏战绩与 `dailyNote` 等；约 365 天 |
| `cookie_token_v2` | exchange `dst_token_type=4` | 游戏签到等；约 48 小时，过期更快 |
| `mid` / `stuid` | 扫码结果 | V2 凭证的配对标识；拼 Cookie 与 stoken Cookie |

`refresh_cookie_token()` 只在 `stoken` 以 `v2_` 开头且 uid、mid 可得时工作：重新 exchange 并重建整条 Cookie；v1 stoken 换不了 V2 凭证，只能重新扫码。`GameCheckin.run()` 每轮签到前会先刷新一次，因为 `cookie_token_v2` 只有 48 小时而角色查询可能仍放行；角色查询返回 `-100` 时也会刷新后重试。实时便笺在遇到登录类错误时复用同一刷新函数，只重试一次（见 §2.6）。Web 还支持短信验证码登录与登录 AIGIS 人机验证；便笺 `1034` 的 Geetest 弹窗复用同一前端组件，但由 game_record 的 create/verify 接口驱动（见 §2.7），与登录 AIGIS 是两条独立链路。

### 1.2 设备身份：device_id、device_fp 与真机导入

`miyouqian/core/device.py` 维护 `config.yaml` 里的 `device` 档案，所有带设备身份的请求共用它：

- **device_id**：首次运行用 `uuid.uuid4()` 生成并长期保存；请求头 `x-rpc-device_id` 用它。`reset_device()` 会换新 id 并作废旧 fp。
- **机型档案**：内置若干自洽的 Android 机型预设（品牌/型号/系统版本/API Level/SoC board），也可从真机抓包导入；`x-rpc-device_name`、`x-rpc-device_model`、`x-rpc-sys_version` 与 App WebView UA 都取自这里。项目不伪造传感器、电量等遥测，只有用户导入的 `ext_fields` 才原样发送。
- **device_fp**：调用 `POST https://public-data-api.mihoyo.com/device-fp/api/getFp` 申请。请求体包含 `device_id`（16 位十六进制的 Android ID 形态）、`seed_id`、`seed_time`（毫秒）、`platform: "2"`、随机种子 `device_fp`、`app_name: "bbs_cn"`、`ext_fields`（JSON 字符串）和 `bbs_device_id`（本地 `device_id`）。
- **成功判据**：`retcode == 0`、`data.code == "200"` 且返回的 `device_fp` 为 13 位十六进制。失败时 `data.device_fp` 可能只是回显种子，不能当指纹用。
- **来源**：`server`（getFp 签发）、`imported`（真机抓包）与 `legacy`（旧版随机串）；只有前两者算可信。没有可信指纹时请求干脆不带 `x-rpc-device_fp`，不会用随机串顶替。申请失败会重试 3 次并有 60 秒冷却，避免登录与任务连续白等。

### 1.3 DS 签名

`miyouqian/core/crypto.py` 实现多种 DS，共性是 `t`（秒级时间戳）、`r`（随机数）和一次 MD5；差异在 salt、`b`（body）与 `q`（query）。所有 salt 都是公开的客户端常量，集中在 `miyouqian/constants.py`，会随 App 版本变化，并不是用户凭据。

| 场景 | 函数 | MD5 输入 | 备注 |
| --- | --- | --- | --- |
| 游戏签到、角色发现、奖励查询 | `ds(web=True)` | `salt={BBS_WEB_SALT}&t={t}&r={r}` | `r` 为 6 位小写字母数字；`x-rpc-client_type=5`，配套 `BBS_VERSION=2.106.2` |
| 米游社 App 社区接口 | `ds(web=False)` | `salt={BBS_SALT}&t={t}&r={r}` | 配套 App 版本的 K2 salt |
| 社区签到 POST | `ds_x6(body=body)` | `salt={BBS_X6_SALT}&t={t}&r={r}&b={body}&q=` | `b` 必须是实际发送的 JSON 字符串 |
| 二维码、云游戏、换票 | `ds_x4` / `ds_exchange` | `salt=…&t=…&r=…&b=…&q=…` | 各自 salt；`b` 为实际 body，本仓库这些调用 `q` 均为空 |
| 实时便笺 GET / 1034 验证 create、verify | `ds_x4(query=query, body=body)` | `salt={4X}&t={t}&r={r}&b={body}&q={query}` | GET 时 body 为空；verify POST 时 `b` 等于实际发送的 JSON body，详见 §2.2、§2.7 |

DS 在构造每次请求时现算；`Verifier.send()` 在验证码重发时会重新调用请求构造函数，避免复用旧时间戳。DS 也依赖本机时钟，系统时间偏差过大会导致签名失败——Snap Genshin 的排障文档也把「本地设备时间不正确」列为实时便笺无数据的原因之一。

> **接口事实会变**：UIGF 最新文档注明原神战绩类接口当前可以不带 DS，只需有效 Cookie；但 OneDragon 2026-11 的实测链路与 genshin-resin-widget 仍带 DS2，本 fork 也是在带 DS2 的情况下实测 `retcode=0`。因此这里保留 DS2；若将来接口再次变化，先以实测为准，不要把当前组合当成永久协议保证。

### 1.4 游戏社区签到

`miyouqian/tasks/games.py::GameCheckin` 负责 `games.enabled` 中的国服游戏（原神、星穹铁道、绝区零、崩坏3、未定事件簿、崩坏学园2、星布谷地）：

- 每轮先刷新 Cookie；对每个游戏用 `getUserGameRolesByCookie?game_biz=<hk4e_cn 等>` 取绑定角色，先调 `info` 查 `is_sign`、`total_sign_day`、`first_bind`，未签到再 POST `sign`。路径为 `/event/luna/<signgame>/home|info|sign`，并带同名的 `x-rpc-signgame` 头；绝区零走 `act-nap-api`。旧的、不带游戏段的 `/event/luna/...` 正在灰度下线，部分账号会返回 `-500001`。
- 奖励列表从 `home` 的 `awards` 取，按 `total_sign_day` 取对应奖励文案；已签到不重复提交；`first_bind` 会提示先手动签到一次；配置黑名单的用户跳过。签到接口返回 `-5003` 表示**今日已签到**，不要和便笺的 `+5003` 混淆。
- 风控：`1034` 由 `core/verification.py::Verifier` 走 `createVerification → 打码 → verifyVerification → x-rpc-challenge 重发`（仅在启用验证码识别渠道时；这是 BBS 域链路，与便笺的 game_record 人工链不同）；签到响应内部的 `success=1`（v3）或 `is_risk=true`（v4）表示内嵌极验，按 v3 的 `gt/challenge` 或 v4 的 `geetest_v4/v4_info` 识别后带校验头重发。未启用打码则把这笔记为失败/跳过。
- 每个游戏之间按 `bbs.delay_seconds`（默认 1–3 秒）随机等待；单个角色异常只记失败，不中断其它角色与游戏。

### 1.5 米游币社区任务

`miyouqian/tasks/bbs.py::BbsTasks` 默认关闭，因为更容易触发验证码与风控：

- 任务状态：`GET https://bbs-api.miyoushe.com/apihub/wapi/getUserMissionsState?point_sn=myb`，读取 `can_get_points`、`already_received_points`、`total_points` 与 `states`；`mission_id` 58/59/60/61（或 `mission_key`）分别对应社区签到、看帖、点赞、分享。
- 智能模式（`bbs.smart_mode`）按 `states` 的 `happened_times`、`threshold`、`is_get_award` 计算还差几次；社区签到后会复查进度，若 `can_get_points` 归零就跳过后面的看帖、点赞、分享。手动模式按 `checkin/read/like/share` 开关与任务状态执行。
- 社区签到 `POST /apihub/app/api/signIn` 使用 `ds_x6(body)`，`1008` 表示今日已签到。看帖、点赞、分享走 App 请求头：`stuid/stoken/mid` 拼成的 Cookie、`crypto.ds(web=False)` 与设备信息；点赞后默认自动取消（`cancel_like`）。
- `1034` 同样由 `Verifier` 处理；这需要账号有 `stoken`。验证码渠道支持打码狗与自定义接口；未启用打码时 1034 只提示并跳过。间隔也由 `bbs.delay_seconds` 控制。

### 1.6 调度、推送与 Web 控制台

- **入口**：`main.py` 不带参数等价于 `serve`；带参数交给 `miyouqian/cli.py`（`init/login/run/serve/show/update`，本次新增 `note`）。`serve` 创建 `WebApp`，启动 `DailyScheduler`、`ExchangeScheduler`（商品兑换）和更新检查线程，用标准库 `ThreadingHTTPServer`（子类 `WebConsoleHTTPServer`）提供静态页面与 `/api/*`。`serve` 还支持 `--open-browser`（别名 `--open`）：服务绑定实际端口后由后台线程调用默认浏览器打开 `web_console_url(host, actual_port)`，失败只记日志。
- **启动脚本**：`run.bat` 现为受版本控制的 Windows 启动脚本（`uv run python main.py serve --open-browser` + `pause`，CRLF）；双击或桌面快捷方式指向它即可启动并自动打开浏览器，详见 §4.3。
- **每日调度**：`service/scheduler.py::DailyScheduler` 按 `schedule.time` 算下一次基准时间，到点后在 `jitter_minutes` 内随机延迟再执行；`run_on_start` 可启动即跑；`run_now()`（Web「立即执行」）拒绝并发；配置改动通过 `reload()` 重算。`run_fn` 就是 `WebApp.run_all()`。
- **任务编排**：`service/runner.py::run_tasks()` 遍历账号，按 `region` 分发国服/国际服；国服依次执行 `game_checkin`、`cloud_game_checkin`、`bbs_tasks`（开关在 `features`），单个阶段异常只记失败，不中断后面的阶段与账号。开启 `bbs_tasks` 时先确保有可信 `device_fp`；结束时 `save_config()` 落盘刷新后的 Cookie 与 fp。
- **推送**：`service/notifier.py::send_task_push()` 根据任务输出判断成败，`push.error_only` 为真时只在失败时发。支持 pushplus、Server酱 Max、Telegram、OneBot QQ、QQ 官方机器人、钉钉、飞书、企业微信、邮箱、Gotify、MeoW 等渠道，模板在 `miyouqian/templates/push/`。CLI `run` 与 Web 调度共用这一入口；**便笺查询不发送推送**。
- **Web 控制台**：`web.password` 存 SHA-256；登录会话 token 只在内存中，Cookie 名 `myq_token`（`HttpOnly; SameSite=Strict; Max-Age=604800`）。`need_auth` 为真时（未设密码，或监听非本机地址）`/api/*` 需登录；仅本机监听且已设密码时免登录。除 `/api/auth/*` 外都在认证之后处理；新增的 `GET /api/daily-note` 与两个 `POST /api/daily-note/verification/*` 也挂在这一层。前端首页（签到视图）内嵌便笺预览，与便笺页共享数据，见 §3.5。

### 1.7 关键模块表

| 文件 | 职责 |
| --- | --- |
| `main.py`、`miyouqian/cli.py` | 入口、参数解析与子命令（`init/login/run/serve/show/update`，新增 `note`；`serve` 支持 `--open-browser`/`--open`） |
| `miyouqian/auth/login.py` | 扫码/验证码登录、stoken 换票、`refresh_cookie_token()` |
| `miyouqian/core/crypto.py` | 各类 DS 的计算（DS1 形态、`ds_x4`/`ds_x6`、换票 DS） |
| `miyouqian/core/device.py` | 设备档案、getFp 申请与校验、真机导入、重置设备 |
| `miyouqian/core/verification.py` | 签到/米游币的 BBS 域 1034 验证链与 App 请求头（便笺的 game_record 人工链另在 `tasks/daily_note.py`） |
| `miyouqian/core/http.py` | httpx 封装：超时、连接/读重试、非 2xx 与 JSON 异常 |
| `miyouqian/tasks/games.py` | 游戏社区签到（角色、奖励、签到、内嵌风控） |
| `miyouqian/tasks/bbs.py` | 米游币任务状态、社区签到、看帖、点赞、分享 |
| `miyouqian/service/runner.py` | 按账号、阶段编排任务；参数 `--games-only`/`--bbs-only`/`--game` |
| `miyouqian/service/scheduler.py` | 每日调度、随机抖动、手动触发与状态 |
| `miyouqian/service/notifier.py` | 任务/兑换/更新推送与各渠道模板 |
| `miyouqian/tasks/daily_note.py`（新增） | dailyNote 请求、响应归一化、错误归类与中文提示、时长格式化；1034 的 `createVerification`/`verifyVerification` 请求 |
| `miyouqian/service/daily_note.py`（新增） | 多账号编排、确保 device_fp、按账号附加 challenge、汇总结果、CLI 文本输出 |
| `miyouqian/service/web.py` | Web 控制台服务、认证、API 路由、静态资源；本次新增便笺查询、人工验证任务（600s）与 challenge 缓存（300s）；`web_console_url()` / `open_browser_when_ready()` 实现 `--open-browser` |
| `miyouqian/webui/index.html`、`app.css`、`app.js` | 控制台页面；本次新增「便笺」标签、卡片视图、首页便笺预览与复用登录组件的 Geetest 弹窗 |
| `run.bat` | 受版本控制的 Windows 启动脚本：切到脚本目录、`uv run python main.py serve --open-browser`、`pause` |

## 2. 原神实时便笺接口协议

### 2.1 角色发现

角色列表沿用现有游戏签到链路（`tasks/games.py::_get_roles`），不要求便笺自己的 DS2：

- `GET https://api-takumi.mihoyo.com/binding/api/getUserGameRolesByCookie?game_biz=hk4e_cn`
- 请求头：`DS` 为 `crypto.ds(web=True)`（基于 `BBS_WEB_SALT` 的轻量 DS，不是 §2.2 的 4X DS2）、`x-rpc-client_type: 5`、`x-rpc-app_version: 2.106.2`、`x-rpc-signgame: hk4e`、`x-rpc-channel: miyousheluodi`、`Origin`/`Referer: https://act.mihoyo.com/`、`X-Requested-With: com.mihoyo.hyperion`、移动端 WebView UA、`Cookie`、`x-rpc-device_id`。这条请求**不要求** `x-rpc-device_fp`。
- 返回 `data.list[]`，每项含 `game_biz`、`game_uid`、`region`、`region_name`、`nickname`、`level` 等。本 fork 只保留 `game_biz == "hk4e_cn"`（字段缺失时保留）且 `region` 以 `cn_` 开头的角色；`uid = game_uid`，`server = region`。
- 没有原神绑定角色时不会返回空成功，而是在 `errors` 里给出 `stage: "roles"`、`message: "未找到原神绑定角色"`；其它错误同理放进 `errors`，HTTP 仍为 200。

> 公开资料里，UIGF 把同一端点记为 4X salt 的 DS2 + LToken；本 fork 沿用签到链路验证过的 BBS web salt 轻量 DS（`x-rpc-client_type=5` + `x-rpc-signgame`）。如果未来角色发现报 `-10001` 一类错误，先把现有游戏签到当作对照：签到链路能取得角色，说明登录与设备头正常，再核对 DS、salt 与 App 版本头，不必先怀疑便笺逻辑。

### 2.2 `dailyNote` 请求：头表与 DS2

```http
GET https://api-takumi-record.mihoyo.com/game_record/app/genshin/api/dailyNote?role_id=<UID>&server=<region>
```

`role_id` 为原神 UID 的字符串形式，`server` 为角色所属区服（如 `cn_gf01`，即角色列表的 `region`）。本仓库先按 key 排序并 URL 编码生成 query，再把同一串用于 URL 与 DS 的 `q`。

| 请求头 | 取值 / 来源 | 说明 |
| --- | --- | --- |
| `Cookie` | 账号的 V2 Cookie | 登录态；核心是 `ltoken_v2` 与 `ltmid_v2` 等，本 fork 的 V2 Cookie 完整键见 §1.1 |
| `DS` | `crypto.ds_x4(query=query)` | DS2，见下方伪代码；4X salt 为 `xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs` |
| `x-rpc-app_version` | `2.11.1` | 本 fork 与 4X salt 组合经实测可用；和游戏签到使用的 `2.106.2` 不是同一套 |
| `x-rpc-client_type` | `5` | DS2 对应的客户端类型 |
| `x-rpc-device_id` | `config.device.id` | 本地生成并长期保存的 UUID |
| `x-rpc-device_fp` | `config.device.fp` | 服务端 getFp 签发或真机导入；缺失时省略此头（接口会返回 5003） |
| `x-rpc-challenge` | 内存中的验证凭证 | 可选头；仅当 Web 已缓存该账号未过期的 challenge 时由 `DailyNoteQuery(challenge=…)` 附加，CLI 不发送；见 §2.7 |
| `x-rpc-platform` | `4` | 请求使用口径；getFp 注册体里的 `platform` 是 `2` |
| `Referer` | `https://webstatic.mihoyo.com/` | 与 `x-rpc-client_type=5` 的网页形态一致 |
| `User-Agent` | 桌面 Chrome UA | 本仓库常量 `GAME_RECORD_USER_AGENT`：Windows Chrome/131.0.0.0；OneDragon 实测同形态可用 |
| `Content-Type` | `application/json` | GET 无 body，保留用于与已验证请求一致 |

本 fork 没有发送 `Origin`、`X-Requested-With`、`x-rpc-device_name`、`x-rpc-device_model`：OneDragon 的实测路径不带这些头也能通过，UIGF 则把它们列为多数接口需要、少数接口可选。本 fork 采用已验证的少头组合；若遇到 `-10001`，可对照补充。请求前，服务层会先尝试确保 `device_fp`（见 §2.3）。`createVerification` / `verifyVerification` 沿用同一组设备、Cookie 与签名头，再增加 §2.7 的 challenge 请求头。

DS2 伪代码（与 `tasks/daily_note.py::build_note_query/build_note_headers`、`core/crypto.py::ds_x4` 对应；`t` 为 Unix 秒，`r` 为随机整数，`q` 必须与发出的 query 一致）：

```python
SALT_4X = "xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs"

def ds2(query: dict) -> str:
    t, r = int(time.time()), random.randint(100001, 200000)  # 避开 100000 -> 642367 特例
    q = "&".join(f"{quote(str(k), safe='')}={quote(str(v), safe='')}" for k, v in sorted(query.items()))
    b = ""                                                   # GET，body 为空
    digest = md5(f"salt={SALT_4X}&t={t}&r={r}&b={b}&q={q}".encode("utf-8")).hexdigest()
    return f"{t},{r},{digest}"                              # 放入 DS 请求头
```

典型 query 为 `role_id=100000001&server=cn_gf01`。`q` 必须与真正发出的 query 字符串一致；`t` 用当前 Unix 秒，`r` 的范围是 `[100001, 200000]`。UIGF 文档提到 `r=100000` 时要替换成 `642367`；直接取从 100001 起即可等价规避（本仓库 `ds_x4` 已采用该区间）。

### 2.3 设备指纹、5003 与 1034

**先确保指纹。** `service/daily_note.py::query_daily_notes()` 在查询任何国服账号前调用一次 `core.device.ensure_device_fp()`：已有来源为 `server` 或 `imported` 的 fp 就不会再发 getFp；没有则申请并写回 `config.device`（getFp 请求体与成功判据见 §1.2）。申请失败只记录提示并继续查询，此时请求不带 `x-rpc-device_fp`，很可能得到 5003。

**5003（设备校验/风控层拒绝）。** 本次实测中，缺少有效 `device_fp` 时接口返回 `5003`（`message` 常为空）。本 fork 把它单独归类为「设备校验未通过」，`hint` 是到 Web 控制台「设备信息」重新申请 `device_fp` 或稍后重试；不会把它当登录失效去刷新 Cookie，也不自动重试。需要注意公开证据显示的边界：genshin-resin-widget 的 README 与 `src/api.js` 记录 5003 出现在 DS 校验之前，故意写错/不带 DS 也得到同样的 5003，换 UA、client_type、指纹、device_id 格式都无法绕过，但同一 Cookie 的角色接口仍可返回 0；gsuid_core 的相关 issue 也显示 getFp 获得的指纹不保证立刻可用，而真机抓包指纹可能可用。因此，重新申请 fp 是值得先做的排查，但不承诺一定解决；若持续失败，应暂停刷新、稍后再试或换网络环境评估，而不是连续撞门。

**1034（账号级人机验证）。** UIGF 对 `api-takumi-record.mihoyo.com` 的说明是「请求遇到验证码」。genshin-resin-widget 把它描述为账号级人机验证，Snap Hutao 的讨论也提到获取便笺容易触发 1034；常见处置是在米游社 App 打开一次「我的角色 → 实时便笺」，或等待冷却（genshin-resin-widget 默认 30 分钟）。

本 fork 的 Web 便笺页对 1034 提供**人工验证优先**的处置：`DailyNoteQuery` 把被拒响应的 `x-trace-id` 记入 `errors[].trace_id`（仅风险码且响应带该头时）；前端看到 `stage=daily_note` 且 `retcode=1034` 后，通过 `POST /api/daily-note/verification/start` 申请 Geetest，人工完成后由 `POST .../complete` 换取 `x-rpc-challenge`、由服务端缓存并自动重查（详见 §2.7、§3.4）。取消、失败或过期时，错误卡提供「去验证」按钮；也可以去米游社 App 打开一次「实时便笺」兜底。CLI 不弹窗、不自动打码，只在 `hint` 与文本末尾提示 Web/App。一次自动重查后仍是 1034 会清掉该账号的 challenge 并回到错误状态，不自动循环；`5003`、`10035`、`10041` 不进入人工验证链。角色发现请求仍走既有 `Verifier`（若返回 1034 且配置了打码渠道会按原链尝试），它与便笺的 game_record 人工链是两回事。

`10035`、`10041` 与 `1034` 同属社区所观察到的极验/风控族（genshin.py 的 `GEETEST_RETCODES` 口径；该集合也含 5003，但本 fork 按实测把 5003 单列为设备错误）。本 fork 在便笺错误归类中也把它们并入「需要人机验证」的提示，但**只有 1034 会触发 Web 人工验证**；10035/10041 不自动验证、不自动重试，hint 仍只建议 App 兜底。它们同样不是客户端能保证绕过的。

### 2.4 响应字段与归一化

响应外层是 `{"retcode": int, "message": str, "data": {...}}`；`retcode == 0` 且 `data` 为对象才算成功。下表字段均在 `data` 下，第四列是「本 fork 归一化后的位置」（结构见 §3.4）：

| 响应字段 | 类型 | 含义 | 本 fork 映射 |
| --- | --- | --- | --- |
| `current_resin` | int | 当前原粹树脂 | `resin.current` |
| `max_resin` | int | 树脂上限 | `resin.max`；实测 200，旧资料有 160，必须取接口值 |
| `resin_recovery_time` | str（秒） | 距回满的剩余秒数；`"0"` 表示已满 | `resin.recovery_seconds`（int） |
| `current_home_coin` | int | 洞天财瓮中已存的洞天宝钱 | `home_coin.current`；缺失时回退 `current_home_currency` |
| `max_home_coin` | int | 洞天财瓮的存储上限 | `home_coin.max`；缺失时回退 `max_home_currency` |
| `home_coin_recovery_time` | str（秒） | 距洞天财瓮回满的剩余秒数；`"0"` 表示已满 | `home_coin.recovery_seconds`（int）；缺失时回退 `home_currency_recovery_time` |
| `finished_task_num`、`total_task_num`、`is_extra_task_reward_received` | int、int、bool | 旧式顶层：今日委托完成数、总数、额外奖励是否已领取 | `extra.commission.finished/total/extra_reward` |
| `daily_task.finished_num`、`daily_task.total_num`、`daily_task.is_extra_task_reward_received` | int、int、bool | 新式嵌套的同一组委托信息 | 存在时优先于顶层旧字段，映射到 `extra.commission` |
| `current_expedition_num`、`max_expedition_num` | int | 探索派遣进行数 / 上限 | `extra.expedition.current/max` |
| `remain_resin_discount_num`、`resin_discount_num_limit` | int | 周本树脂折扣剩余次数 / 上限 | `extra.weekly_boss_discount.remaining/limit` |
| `expeditions`、`transformer`、`daily_task.task_rewards`、`attendance_rewards`、`archon_quest_progress`、`calendar_url` 等 | — | 探索明细、质变仪、委托奖励、签到奖励、主线进度等 | 本次不展示，也不进入归一化结果 |

缺省与旧字段回退：`resin` 正常都会返回；若整组树脂字段缺失，归一化会得到 `null`（正常接口不应出现）。`home_coin` 在未开启尘歌壶或接口未返回相关字段时为 `null`，前端显示「暂未开启洞天」类占位。`extra` 始终是对象；其中数值缺失按 0、`extra_reward` 缺失按 `false`。回退字段（`current_home_currency` 等）是本 fork 为旧版本/旧字段保留的兼容读取，当前公开文档与实测主要使用 `*_home_coin` 命名。

### 2.5 回满时间语义与「洞天财瓮」命名

- `resin_recovery_time` 与 `home_coin_recovery_time` 是**查询时刻起、到回满还差的秒数**，不是恢复速率，也不是绝对时间戳。`0` 表示已满。归一化后 `recovery_seconds` 为整数秒；接口未给出该字段时保留 `null`（`full_at` 也为 `null`），不会用 0 冒充「已满」。
- `full_at = fetched_at + recovery_seconds`，均为 Unix 秒；`fetched_at` 是归一化该角色数据的本地时刻，`queried_at` 是本次查询结束时刻。服务器不推送后续变化；它是**一次查询一份快照**。前端用 `queried_at` 校正本地时间偏移后按 `full_at` 每秒重算倒计时；到点只改文案，不会自行增加 `current`，需刷新核实。
- **原粹树脂**每 8 分钟恢复 1 点（公开资料），但接口返回的剩余秒数包含不足 8 分钟的进度，直接使用即可，不要用 `(max-current)*480` 重算。
- **洞天财瓮 ≠ 另一种货币**：尘歌壶的「洞天财瓮」是容器，里面存放的是「洞天宝钱」；`current_home_coin` / `max_home_coin` 表示其中宝钱数量与容器存储上限。界面因此写作「洞天财瓮 120 / 2000（洞天宝钱）」，不要写成「洞天财瓮 120 / 2000 洞天财瓮」。
- 上限和速度随账号状态变化：洞天财钱的搜聚速度与洞天仙力有关，存储上限与信任等阶有关（公开资料中上限从 300 到 2400 不等；本次实测账号为 2000）。所以既不要写死 2400，也不要把 2000 当常量；一律使用 `max_home_coin` 与 `home_coin_recovery_time`。

### 2.6 错误码与重试策略

| `retcode` / 场景 | 含义 | 本 fork 的处理 |
| --- | --- | --- |
| `0` | 成功 | `data` 归一化；单个角色失败不影响其它角色 |
| `5003` | 设备校验未通过（缺/无效 device_fp，或设备/IP 层风控） | 归类为设备错误；提示重新申请 `device_fp` 或稍后重试；不自动重试，不进入人工验证链，不当作登录失效 |
| `1034` | 账号级人机验证 | Web 自动发起人工 Geetest；通过后缓存 `x-rpc-challenge` 并自动重查一次；取消/失败/过期 → 错误卡「去验证」，App 可兜底；CLI 提示 Web/App；不自动打码、不自动循环 |
| `10035`、`10041` | 同族极验/风控码 | 同样提示「需要人机验证」，但**不触发** Web 人工验证、不自动重试；hint 为 App 兜底 |
| `10306` | 安全验证票据无效或已过期（create/verify 阶段，`stage=verification`） | 提示重新点击「去验证」完成一次新的安全验证；不当作登录失效；原因与排查见 §2.7 |
| `-100`、`-111`、`10001` | 登录态/会话失效 | 先尝试用 stoken 刷新 Cookie；成功则原请求重试一次，仍失败提示重新扫码登录 |
| `-10001` | UIGF 记为 invalid request（缺/错请求头）；本 fork 也归入可能的会话错误 | 同上一行先尝试刷新一次；若仍失败，应检查设备头、UA、App 版本与 DS，而不只是重新登录 |
| `1008`、`-1` | 参数不匹配/参数错误（如 role_id 无效） | 按未知业务错误展示接口 message；对照角色列表、`role_id` 与 `server` |
| 其它非 0 | 未分类业务错误 | 保留 `retcode` 与接口 `message`，给出稍后重试/在 App 确认便笺可打开的提示 |
| HTTP 非 2xx、非 JSON、网络异常 | 传输层错误 | 不进入业务错误码分支；提示网络请求失败（`stage: daily_note` 或 `roles`） |

重试策略只有一条自动路径：`AUTH_RETCODES = {-100, -111, -10001, 10001}` 触发一次 `refresh_cookie_token()`，成功后重放原请求一次；每个查询对象最多刷新一次。`-10001` 的分类在公开资料中存在歧义（UIGF 算请求头错误，社区组件算登录错误），所以若刷新后仍是它，优先检查请求头/版本配套。`5003`、`10035`、`10041` **不会**被自动重试。`1034` 也不会被当作登录失效或自动重试：Web 人工验证通过后的一次自动重查由前端触发；若仍 1034，清缓存并停止（见 §2.7）。`createVerification`/`verifyVerification` 在业务层各只调用一次，不自动循环；其中 create 的 GET 仍受底层传输重试约束，verify 的 POST 不做读重试。待提交任务是一次性的，失败/过期后需点「去验证」重新发起。HTTP 层 `ApiClient` 对 GET 的读超时/连接中断最多补试 2 次（约 1.5s、3s 退避），连接层另有 transport 重试；这些只针对传输失败，不针对 JSON 里的非 0 `retcode`。

### 2.7 1034 人工人机验证链（Web）

Web 便笺页在收到 `1034` 时走 game_record 的人工验证链。它与派蒙工具箱（paimon-toolbox）、OneDragon 记录的验证链同一族：先 `createVerification` 申请 Geetest，由**用户本人**在浏览器完成滑块，再把结果交给 `verifyVerification` 换取 `x-rpc-challenge`，最后带该头重试 `dailyNote`。2026-12-23 在本机实测中，`createVerification` 返回 `retcode=0` 且为 **v3**（`gt` + `challenge`）。

> **2026-12-23 端到端实测（5897 隔离实例）**：首次便笺返回 1034 → 页面自动弹出验证并 `create` 成功（v3）→ 人工完成滑块 → `verify` 返回 challenge → 自动重查成功：原粹树脂 **48/200**、洞天财瓮 **150/2000**。约 10 秒后点击「刷新便笺」再次成功，未重新弹窗，说明 300s challenge 缓存生效；验证相关日志只记录阶段、账号名与结果摘要，没有记录 `gt`/`challenge`/`validate`。

**触发与 `trace_id`。** `DailyNoteQuery` 发 `dailyNote` 时会读取响应头 `x-trace-id`（兼容 `X-Trace-Id`）。若 `retcode` 属于 `RISK_RETCODES`（`1034`、`10035`、`10041`），就把该值写进错误对象的 `trace_id`；同时该角色错误还带 `server`（触发接口的 `region`）。`trace_id` 可能为空、不保证一定有；它只是请求追踪 ID，不是登录凭据。Web 前端仅对 `stage="daily_note"`、`retcode=1034` 的错误自动发起人工验证，并把它作为 `x-rpc-challenge_trace` 传给验证接口。

**第一步：`createVerification`（申请验证任务）。**

- `GET https://api-takumi-record.mihoyo.com/game_record/app/card/wapi/createVerification?is_high=true`
- 请求头在 §2.2 的 `dailyNote` 基础头（Cookie、DS2、设备头等，**不含** `x-rpc-challenge`）上增加：`x-rpc-challenge_path: /game_record/app/genshin/api/dailyNote`、`x-rpc-challenge_game: 2`、`x-rpc-page: /ys`；`trace_id` 非空时再加 `x-rpc-challenge_trace: <trace_id>`。`x-rpc-device_id`、`x-rpc-device_fp`、`x-rpc-platform` 照常携带。
- `DS` 是 4X salt 的 DS2：`q=is_high=true`，`b=""`；即 `md5("salt=…&t=…&r=…&b=&q=is_high=true")`。
- 成功后 `data` 是 Geetest 初始化参数：v3 形状含 `gt`、`challenge`、`new_captcha`、`success` 等；代码也兼容 v4 形状（`captcha_id`、`risk_type`、`use_v4`），并把传给前端的对象标为 `version: "v3" | "v4"`。本 fork 2026-12-23 实测拿到的是 v3。

**第二步：浏览器完成人工 Geetest。** 前端按需加载 `static.geetest.com` 的 v3/v4 脚本（`gt.0.4.9.js` 与 `v4/gt4.js`），复用登录 AIGIS 使用的 `showGeetestDialog()`：v3 用 `initGeetest`，v4 用 `initGeetest4`；成功后拿到包含 `geetest_challenge`、`geetest_validate`、`geetest_seccode` 的验证对象。弹窗标题为「米游社安全验证」，说明是「请完成安全验证，通过后将自动重新查询实时便笺」；点击关闭/取消会终止本次验证，不会自动重试。

**第三步：`verifyVerification`（提交三元组换 challenge）。**

- `POST https://api-takumi-record.mihoyo.com/game_record/app/card/wapi/verifyVerification`
- `Content-Type: application/json; charset=UTF-8`，body 是紧凑 JSON，且**只**用这三个键：`geetest_challenge`、`geetest_validate`、`geetest_seccode`（每个非空、≤2048 字符）。
- `DS` 必须对**实际发送的 body** 计算：`ds_x4(query="", body=body)`，即 `b` 与请求体逐字节一致；`q` 为空。请求头仍带 `x-rpc-challenge_path`、`x-rpc-challenge_game: 2`、`x-rpc-page: /ys`、同一个 `x-rpc-challenge_trace`、`Cookie` 与设备头；同样不带 `x-rpc-challenge`。
- 成功响应 `retcode=0` 且 `data.challenge` 非空。这个值就是后续 `dailyNote` 要带的 `x-rpc-challenge`；它不返回给浏览器，只保存在服务端内存里。

**第四步：带 challenge 重试与缓存。** Web 把 challenge 按账号名缓存 300 秒；下一次 `/api/daily-note` 自动把它放进 `dailyNote` 的 `x-rpc-challenge` 头。若成功，缓存继续保留到 TTL；若仍返回 `stage="daily_note"` 的风险码（`1034`/`10035`/`10041`），立即清除该账号缓存。前端在用户完成验证后自动重查一次（`loadDailyNote({autoVerify:false})`），此后无论结果如何都不自动再弹窗；仍为 1034 时显示错误卡与「去验证」，等用户手动刷新或点击「去验证」。`create`/`verify` 在业务层各只调用一次，不自动循环（传输层重试见 §2.6）。

**`10306` 等错误与排查。** `verifyVerification` 的 `10306` 在本 fork 中被归为「安全验证票据无效或已过期（10306）」，提示重新点击「去验证」完成一次新的验证，不当作登录失效。社区资料把这类失败归因于以下几类，可作为排查顺序（服务端真实校验规则没有公开文档）：

- **`x-rpc-challenge_path` 必须是相对路径**：不带域名与查询参数，且 create 与 verify 两步一致；本 fork 使用含 `/game_record` 的 `/game_record/app/genshin/api/dailyNote` 并实测通过。OneDragon 的参考实现会去掉 `/game_record` 前缀（如 `/app/genshin/api/...`）；paimon-toolbox 使用带 `/game_record` 的裸路由；yet-another-anime-game-launcher PR #103 记录传完整 URL 会得到 `10306`。
- **`x-rpc-challenge_game` 对应游戏**：原神为 `2`；PR #103 记录把星铁传成 `3` 也会 `10306`，不要猜。
- **verify body 用 `geetest_*` 字段名**：PR #103 记录传裸 `challenge`/`validate` 键即使用户已经完成滑块也会 `10306`；本 fork 只发送三个 `geetest_*` 键。
- **票据一次性/时效**：本 fork 的 pending 任务 600 秒过期，`complete` 一旦取出 id 就消费（即使之后的字段校验或网络调用失败，也不能复用该 id，需重新点「去验证」）；OneDragon 记录 create→verify 的有效窗口约 600 秒。重复提交、过期或换用旧 id 都会落到「过期或已使用」。
- **设备与指纹一致**：`start` 在缺少 `device_fp` 时直接拒绝；create、verify 与后续 dailyNote 读取当前同一份 `device` 档案，验证中途不单独刷新指纹。paimon-toolbox 的维护者也说明客户端会复用当前指纹，但服务端是否要求逐字段一致无法确认。

`5003`、`10035`、`10041` 与登录失效不会进入这条人工验证链；create/verify 自身返回的 5003、登录类或其它业务码，由 `make_api_error(stage="verification")` 转成中文错误并经 HTTP 400 返回（见 §3.4），不会自动刷新 Cookie 或自动重试。

## 3. 本次 fork 的改动设计

### 3.1 范围与不变量

本次只在 fork 中新增**只读**查询：读取国服《原神》每个绑定角色的原粹树脂、洞天财瓮（洞天宝钱）数量与回满时间，附每日委托、探索派遣、周本折扣。不执行任何游戏内写操作，不改变签到、云游戏、米游币与商品兑换的功能逻辑；不把便笺并入每日调度或推送。国际服账号不查询，返回说明性错误。凭据仍只经既有配置与设备管理流程读写。

在首次只读查询基础上，本次又给 Web 便笺页追加了 `1034` 人工人机验证：浏览器完成米游社下发的 Geetest，服务端换取并短期缓存 `x-rpc-challenge`，只用于同一账号后续只读便笺请求。验证任务与 challenge 只存在 WebApp 内存中，不写入游戏数据、配置或日志；CLI、每日调度与推送不参与人工验证（CLI 仅提示 Web/App 兜底）。

除便笺外，本 fork 另有一处仓库级适配：`core/updater.py` 把 Git 源码更新与提交链接的 `GITHUB_OWNER` 指向 `MoMo-chan-987`，并让更新归档允许 `docs` 目录；GHCR 预构建镜像仍来自上游 `Marchen-orz/miyouqian`，本 fork 未发布镜像。

### 3.2 新增模块与职责

| 模块 | 本次实现 |
| --- | --- |
| `miyouqian/tasks/daily_note.py`（新） | `DailyNoteQuery`：角色发现、逐角色请求 `dailyNote`（可带 `challenge`）、登录态刷新、单角色异常隔离。`normalize_note()` 产出一份角色快照；`make_api_error()` 把 retcode 归类为带 `stage/retcode/message/hint`（风险码可带 `trace_id`）的 `DailyNoteError`；`build_verification_headers()` / `create_note_verification()` / `verify_note_verification()` 实现 1034 人工验证的 DS2、challenge 头、v3/v4 判定与 `10306` 提示；`format_duration()` 生成中文时长；`build_note_query()` / `build_note_headers()` 保证 q 与实际 URL 一致并现算 DS。 |
| `miyouqian/service/daily_note.py`（新） | `query_daily_notes(config, account_name=None, emit=None, challenges=None)`：无账号时返回空结果；有国服账号时先确保 device_fp；逐账号处理国服、国际服与未登录账号；把 Web 缓存的 `challenges`（按账号名）传给 `DailyNoteQuery`，CLI 不传；汇总 `{ok, queried_at, accounts}`。`format_daily_notes_text()` 负责 CLI 文本格式（1034 提示改为 Web「去验证」/ 命令行 App 兜底）。查询期间刷新到的 Cookie 或 fp 直接写回传入的 `config`，由调用方落盘。 |
| `miyouqian/constants.py` | 新增 `GENSHIN_DAILY_NOTE_URL`、`GAME_RECORD_APP_VERSION=2.11.1`、`GAME_RECORD_REFERER`、`GAME_RECORD_USER_AGENT`、`GENSHIN_DAILY_NOTE_VERIFY_PATH`、`GAME_RECORD_CREATE_VERIFICATION_URL`、`GAME_RECORD_VERIFY_VERIFICATION_URL` 等常量；`core/crypto.py::ds_x4` 的 `r` 改为 `randint(100001, 200000)`，避开 100000 特例。 |
| `miyouqian/core/updater.py` | fork 级来源适配：Git 源码更新与提交链接走 `MoMo-chan-987/MiyoQian`，`ARCHIVE_ALLOWED_DIRS` 加入 `docs`；GHCR 镜像路径仍为上游 `Marchen-orz/miyouqian`，本 fork 未发布镜像。 |
| `miyouqian/cli.py` | 新增 `note` 子命令，别名 `daily-note`，支持 `--account`、`--json`；查询后总是 `save_config()`（即使失败，也可能已刷新 fp/Cookie）；输出文本或与 HTTP 同构的 JSON。`--json` 固定以 UTF-8 写出，Windows 重定向/管道给脚本时不会被转成 GBK。`serve` 新增 `--open-browser`（别名 `--open`），并把布尔值传入 `command_serve()` / `serve()`。 |
| `miyouqian/service/web.py` | `WebApp.daily_notes(account_name)`：在锁内复制配置后查询，日志组件为 `note`；取出未过期的 challenge 传给查询，并在带 challenge 仍命中 `daily_note` 风险码时清除该账号缓存；只把本次确实变化的 Cookie 与 fp 字段合并回 `self.config` 并保存，不整份覆盖用户其它配置。新增 `start_note_verification()` / `complete_note_verification()` 与两个 `POST /api/daily-note/verification/*` 路由；pending 记录 TTL 600s、challenge 缓存 TTL 300s，均在内存。`GET /api/daily-note` 沿用原有会话鉴权；`ValueError` 映射为 400，其余异常走原有 500。新增 `web_console_url(host, port)` 与 `open_browser_when_ready(url, emit, delay=0.35)`；`serve(..., open_browser=False)` 在实际端口监听后启动 daemon 线程，浏览器失败只记日志。`WebConsoleHTTPServer` 在 Windows 上关闭 `SO_REUSEADDR`（`allow_reuse_address = os.name != "nt"`），并让 `create_server()` 同时识别 Windows `10013/10048` 与 POSIX `EADDRINUSE/EACCES`，使端口已被另一个实例占用时真正顺延。 |
| `miyouqian/webui/index.html`、`app.css`、`app.js`（仍仅改这 3 个前端文件） | 顶部第三个「便笺」标签、`[data-view-panel="note"]`、操作区「刷新便笺」；自动加载、手动刷新、骨架屏、按账号/角色渲染卡片、错误卡片与空/整页失败状态；1034 时自动弹出/取消/去验证/完成自动重查，复用登录 Geetest 弹窗并兼容 v3/v4。本次在签到视图新增首页「便笺预览」（`details[data-panel="note-preview"]`、`#notePreview`），与便笺页共享 `noteData`/加载器/倒计时（详见 §3.5）。 |
| `run.bat`（受版本控制） | Windows 一键启动脚本（CRLF）：`@echo off`、`cd /d "%~dp0"`、`title MiyoQian`、`uv run python main.py serve --open-browser`、`pause`；`.gitignore` 不再忽略。 |
| `tests/test_daily_note.py`、`tests/test_note_qa.py`、`tests/test_note_verification.py`、`tests/test_note_verify_qa.py`、`tests/test_launcher.py`、`tests/test_preview_launcher_qa.py`、`README.md` | 离线测试共 **158** 个：`test_daily_note.py` 29 个（归一化、旧字段回退、DS2 向量、头、错误归类、刷新重试、服务层）；`test_note_qa.py` 46 个（独立 QA 的边界/契约用例，含 Windows `--json` 重定向 UTF-8 回归）；`test_note_verification.py` 21 个（create/verify 请求与 DS2、v3/v4、10306、trace/server、challenge 附加、pending/缓存 TTL、清缓存、不泄露 cookie 等）；`test_note_verify_qa.py` 27 个（独立 QA 的真实 HTTP 路由层等）；`test_launcher.py` 14 个（`web_console_url`、打开成功/False/异常、实际端口、CLI 别名与 `run.bat` 内容/未被忽略）；`test_preview_launcher_qa.py` 21 个（独立 QA 的首页预览静态契约、启动器非阻塞/daemon/参数转发与端口漂移真实 bind，含 Windows `SO_REUSEADDR` 与 POSIX `EADDRINUSE` 回归）。README 增加便笺、首页预览、人工验证、启动器与弹窗截图说明。 |

### 3.3 数据流

```text
启动（可选）：serve --open-browser → 服务实际监听 → 后台约 0.35s 后 webbrowser.open(web_console_url(host, actual_port))

页面首次加载：startApp → loadConfig → ensureNoteLoaded() → 首次 GET /api/daily-note → noteData（内存）
  ├─ 首页「便笺预览」（签到视图，共享 noteData；1034 只显示提示 +「去验证」，不自动弹窗）
  ├─ 进入便笺页：ensureNoteLoaded() 复用 noteData，不重复 GET；1034 时 maybeAutoVerifyNote() 才自动弹既有 Geetest
  └─ 预览「刷新」/ 便笺页「刷新便笺」/ 重试 → loadDailyNote() → 更新同一 noteData 与两处视图
        （顶部「刷新」与账号变更不会重查便笺；见 §3.5「预览的更新时机」）

CLI `python main.py note` / Web 上述刷新 → GET /api/daily-note[?account=…]
                         ▼
           service.query_daily_notes(config, account_name, challenges=…)
             ├─ 无账号且未指定 account → {ok:true, accounts:[]}（空状态，正常）
             ├─ 指定账号不存在 → ValueError（Web 400 / CLI 报错）
             ├─ 有国服账号 → ensure_device_fp() → 可能申请并写回 device.fp
             └─ 逐账号：国际服 / 未登录 → errors[stage=account]；否则 DailyNoteQuery.run()
                  ├─ GET getUserGameRolesByCookie?game_biz=hk4e_cn
                  │    └─ 过滤 hk4e_cn / cn_*；无角色 → errors[stage=roles]
                  └─ 每个角色 GET dailyNote?role_id=…&server=… [+ x-rpc-challenge]
                       ├─ retcode 0 → normalize_note() → roles[]
                       ├─ 登录类 → stoken 刷新 Cookie → 重试一次
                       ├─ 5003 / 10035 / 10041 / 其它 → errors[stage=daily_note]（带 uid、nickname、server）
                       └─ 1034 → errors 带 trace_id → Web 前端自动走人工验证链（下方）
                         ▼
        {ok, queried_at, accounts:[{name, region, region_label, roles[], errors[]}]}
             ├─ CLI：format_daily_notes_text() 或 --json（不弹窗；提示 Web/App 兜底）
             └─ Web：JSON 响应 → 更新 noteData → 首页预览与便笺页渲染；1034 时继续：

Web 1034 人工验证分支（仅浏览器前端触发；CLI / 调度 / 推送不参与）
  errors[stage=daily_note, retcode=1034, uid, server, trace_id]
    → POST /api/daily-note/verification/start {account, uid, server, trace_id}
      → createVerification（GET ?is_high=true；DS2 + device_fp + Cookie；challenge_path/game/trace/page）
        → 返回 captcha（实测 v3；兼容 v4）→ 浏览器加载 static.geetest.com 脚本并弹出 Geetest
          → 用户人工完成 → POST /api/daily-note/verification/complete {id, geetest_challenge, geetest_validate, geetest_seccode}
            → verifyVerification（POST；DS2 的 b = 实际 body；同 path/trace）→ 取 data.challenge
              → 按账号名缓存 challenge（300s）→ 前端自动 GET /api/daily-note
                → Web 附加 x-rpc-challenge → dailyNote
                     ├─ 成功 → roles[]（缓存保留至 TTL）
                     └─ 仍 1034/风险码 → 清除该账号 challenge；显示错误卡「去验证」；不自动循环
  取消 / 关闭 / 失败 / 过期 → 错误卡「去验证」；也可在米游社 App 打开一次「实时便笺」兜底
```

`queried_at` 是服务返回前的时间；每个角色的 `fetched_at` 是归一化该角色时的本地时间，二者可能相差几秒。错误项的 `stage` 有三个层次：`account`（账号级：未登录、国际服）、`roles`（角色发现失败或无原神角色）、`daily_note`（单个角色查询失败）；`daily_note` 阶段的错误带 `uid`、`nickname`、`server`，风险码（1034/10035/10041）且响应带 `x-trace-id` 时再带 `trace_id`；`account`/`roles` 阶段不带这些。`errors` 与 `roles` 可以同时非空：一个角色失败不影响其它角色。`stage="verification"` 只出现在内部 `DailyNoteError`；验证 API 失败以 HTTP 400 `{"ok": false, "error": "…"}` 返回，不进入 `accounts[].errors[]`。

### 3.4 HTTP 契约：便笺查询与人工验证 API

- **鉴权**：与其它 `/api/*` 相同——`need_auth` 为真时未登录返回 401 `{"ok": false, "error": "未登录"}`；只监听本机且已设置密码时按既有逻辑免登录。
- **参数**：可选 `?account=<账号名>`；省略或空串表示全部账号。查询参数非法（例如指定的账号不存在）返回 HTTP 400 `{"ok": false, "error": "未找到账号: …"}`。
- **成功**：HTTP 200，`{"ok": true, "queried_at": <Unix 秒>, "accounts": [...]}`。配置里没有任何账号且未指定 `account` 时也返回 200，`accounts` 为空数组。
- **错误**：未登录账号、无原神角色、1034、5003、国际服不支持等都在 `accounts[].errors[]` 中，HTTP 仍是 200；只有请求参数非法或未预期异常才是 400/500。响应中不含 Cookie、stoken、device_fp。`errors[]` 中 `stage="daily_note"` 且 `retcode=1034` 的项是前端自动发起人工验证的触发信号。
- **字段**：`accounts[].name/region/region_label`；`roles[]` 含 `uid/nickname/server/server_name/fetched_at/resin/home_coin/extra`；`errors[]` 含 `stage/message/hint`，角色级（`stage="daily_note"`）还有 `retcode/uid/nickname/server`；风险码且响应带 `x-trace-id` 时再带 `trace_id`（`server` 与 `trace_id` 是本次为人工验证新增的字段）。无 `retcode` 的异常类错误不带 `retcode`；`account`/`roles` 阶段通常不带 `uid/nickname/server/trace_id`。完整示例见 §4.2。
- **challenge 联动**：`GET /api/daily-note` 会取出该账号未过期的缓存 challenge 随 `dailyNote` 发送；若带上后仍返回 `stage="daily_note"` 的风险码（1034/10035/10041），则清除该账号缓存。缓存过期后不再发送；下一次请求通常会重新得到 1034（也可能先遇到 5003 等其它错误），需要时再走人工验证。

`WebApp.daily_notes()` 在查询前后记录 `note` 组件的日志（开始、角色进度、结果汇总），会进入 Web 日志面板与 `logs/miyouqian.log`；其中可能包含账号名、角色昵称与 UID，属于和既有签到日志同级的本地敏感信息。

**Web 人工验证 API 与内存状态（本次新增）**

`WebApp` 新增 `start_note_verification(account_name, uid="", server="", trace_id="")` 与 `complete_note_verification(payload)`，对应两个 `POST` 路由。它们与其它 `/api/*` 一样，在 `need_auth` 为真的模式下要求已登录（否则 401）；处理中抛出的 `ValueError` 由 `do_POST` 统一映射为 HTTP 400 `{"ok": false, "error": "…"}`。

**`POST /api/daily-note/verification/start`**（申请验证任务）

- 请求体（JSON）：`account` 必填；`uid`、`server`、`trace_id` 可选（来自 1034 错误）。`uid`/`server` 随 pending 记录保存，当前不参与校验/签名；`trace_id` 会写入 `x-rpc-challenge_trace`。`account` 必须存在于配置中、为 `cn` 区服、Cookie 非空且 `device.fp` 非空，否则 400。
- 随后同步调用 `createVerification`（约 20s 超时）；成功后生成一次性 `id = secrets.token_urlsafe(24)`，把 `{account, uid, server, trace_id, created_at, expires_monotonic}` 存入 `_note_verifications`，TTL 600s（`expires_at` 为创建时刻 +600 的 Unix 秒）。
- 成功 200 示例：`{"ok":true,"id":"<一次性任务 id>","expires_at":1798030800,"captcha":{"gt":"…","challenge":"…","new_captcha":1,"success":1,"version":"v3"}}`。`captcha` 由上游字段过滤而来（可能含 `gt`、`challenge`、`new_captcha`、`success`、`captcha_id`、`risk_type`、`use_v4`、`captcha_version`），并加 `version`（`v3`/`v4`）；不含 Cookie、stoken、device_fp。create 失败不会创建 pending。
- 失败 400：缺少账号、账号不存在、国际服账号、未登录、未申请 `device_fp`，或 create 返回业务错误（`message` 与 `hint` 拼入 `error`）。

**`POST /api/daily-note/verification/complete`**（提交滑块结果）

- 请求体：`id` 加 `geetest_challenge`、`geetest_validate`、`geetest_seccode`。`id` 缺失、过期或已使用 → 400。服务端先 `pop` pending（一次性消费），再用记录中的 `trace_id`、当前账号与设备调用 `verifyVerification`（约 20s 超时）。
- 成功 200：`{"ok": true, "verified": true, "account": "<账号名>", "expires_at": 1798030500}`（`expires_at` 为完成时刻 +300 的 Unix 秒）。**不返回 challenge 本体**；服务端把 `(challenge, monotonic+300)` 写入 `_note_challenges[账号名]`。
- 失败 400：字段缺失/为空/超过 2048 字符、verify 返回 `10306`（票据无效/过期）或其它业务错误、网络异常等。pending 已消费，因此失败后必须重新 `start`（前端点「去验证」）。

| 内存状态 | 键 → 值 | TTL | 说明 |
| --- | --- | --- | --- |
| `_note_verifications` | 一次性 `id` → `{account, uid, server, trace_id, created_at, expires_monotonic}` | 600s | `start` 创建、`complete` 消费；过期项在下次 start/complete 时清理 |
| `_note_challenges` | 账号名 → `(x-rpc-challenge, expires_monotonic)` | 300s | `complete` 写入；`daily_notes` 读取时过滤过期项，并在带 challenge 仍命中 `daily_note` 风险码时删除 |

两者都是单个 `WebApp` 进程的内存状态：重启即清空，不写 `config.yaml`、`data/credentials.yaml`、日志或磁盘，也不跨账号共享。`start`/`complete` 各自只走一次 create/verify 流程，不自动循环或再次 create（传输层重试见 §2.6）；验证通过后的一次自动重查由前端发起。

### 3.5 前端便笺页

本次在 `miyouqian/webui/` 把「便笺」加为第三个顶部标签（位于「签到」「兑换」之后），并调整三段滑块指示器与移动端布局；标签与面板带 `role="tab"`/`tabpanel`、`aria-controls`/`aria-labelledby` 关联。`[data-view-panel="note"]` 是视图容器，`[data-view-actions="note"]` 放「刷新便笺」按钮。首次打开 Web 控制台时，`startApp()` 在 `loadConfig()` 成功后调用 `ensureNoteLoaded()`，自动请求一次 `/api/daily-note`，结果存进首页预览与便笺页共享的 `noteData`；之后进入便笺页时因 `noteRequested` 已置位，不再重复 GET，离开再回来也不自动重查。重新请求只由用户操作触发：便笺页「刷新便笺」/错误重试/「去验证」、首页预览的「刷新」/「重试」/「去验证」，以及 1034 验证通过后的自动重查。若首次加载失败，`noteRequested` 仍为真，进入便笺页不会自动重试，需要点刷新/重试。加载中两处刷新按钮禁用并显示「查询中…」、骨架屏与 `aria-busy="true"`；请求本身失败时便笺页显示「便笺加载失败」整页错误（`role="alert"`）与「重试」按钮，401 会提示刷新页面重新登录。

页面顶部有概览（原神角色数/账号数、下次回满、最近查询时间、待处理提示数），由前端根据 `roles/errors` 汇总，不是接口额外字段。下方按 `accounts → roles` 渲染卡片：角色昵称、UID、区服名与所属账号；「原粹树脂」当前/上限、进度条、回满倒计时（蓝青）；「洞天财瓮」当前/上限、进度条、回满倒计时并带「洞天宝钱」标签（琥珀金）；`home_coin` 为 `null`（或上限缺失/为 0）时显示「暂未开启洞天」占位（`resin` 缺失另有「暂未获取到原粹树脂数据」占位）；补充展示今日委托（含额外奖励已领/未领）、探索派遣、周本折扣与「更新于 …」时刻（`fetched_at`）。

倒计时不是后台轮询：前端以 `queried_at` 校正本地时间偏移，每秒用 `full_at` 重算；到点只把文案改成「已到回满时间」并提示刷新核实，不会自行增加 `current` 数值。进度条带 `role="progressbar"`、`aria-valuemin=0`、`aria-valuemax`、`aria-valuenow` 与 `aria-valuetext`。每条错误卡片都以 `role="alert"` 呈现：按 `stage` 显示「账号提示 / 角色列表获取失败 / 实时便笺获取失败」标题、`nickname + UID`、错误码、`message`、`hint`；非 1034 错误带「重试」按钮，`stage="daily_note"` 且 `retcode=1034` 的错误带主按钮「去验证」（见下）。单个角色失败不会隐藏其它成功角色。无账号显示「还没有可查询的账号」（可前往账号管理）；无角色且无错误显示「暂无可查询的原神角色」空状态；有错误但无角色时显示错误卡片与说明。操作按钮可键盘触发，另用 `role="status"` 的隐藏区域播报加载与刷新结果。

**首页便笺预览（本次新增）。** 首页「签到」视图的账号面板正下方、任务配置上方新增 `<details class="panel note-preview-panel" data-panel="note-preview" open>`「便笺预览」（小字「原粹树脂与洞天财瓮」），内容容器为 `#notePreview`（`role="region"`、`aria-label="便笺预览"`、`aria-busy`）。它不新增 API，直接共享 `noteData`、`loadDailyNote()`、`noteResourceState()`、`noteFormatRemaining()`、`noteNow()` 与 `updateNoteLive()`。`startApp()` 在 `loadConfig()` 成功后调用 `ensureNoteLoaded()` 自动加载一次；进入便笺页复用同一份数据（不重复 GET）。面板沿用既有 `initPanelState()`：`data-panel="note-preview"` 的展开/折叠状态写入 `localStorage`（`miyouqian.panels`），刷新后保留。

预览按 `roles` 渲染紧凑角色列表：角色昵称、区服与账号、原粹树脂/洞天财瓮的当前值/上限、迷你进度条和回满倒计时；洞天财瓮带「洞天宝钱」标签，`home_coin` 无数据时显示「暂未开启洞天」（`resin` 无数据时显示「暂未获取到树脂数据」）。列表为 `role="list"`、`tabindex="0"`、`max-height: 336px` 可滚动（多角色时滚动、`role="listitem"`），并有 `focus-visible` 样式。底部显示「更新于 MM-DD HH:mm:ss」（取 `queried_at`，title 为完整日期）与「刷新」「查看完整便笺」按钮。状态：加载中显示「正在查询实时便笺…」+ 骨架屏并禁用刷新（`aria-busy="true"`）；整次请求失败显示 `role="alert"` 的「便笺加载失败」+ 错误文案 +「重试」；空账号显示「还没有可查询的账号」，无角色且无错误显示「暂无可查询的原神角色」（均 `role="status"`）；尚未加载时显示「便笺预览还没有加载」占位。动态昵称、账号名与错误文本都经既有 `escapeHtml()`/`escapeAttr()` 转义；加载/刷新结果用 `role="status"` 的 sr-only 区域播报；按钮均为原生 `button`，可键盘操作。

预览里的 `errors`：仅对 `stage="daily_note"` 且 `retcode=1034` 的目标显示 `role="alert"` 的「需要完成人机验证」卡。徽标按唯一账号数显示：多账号为「N 个账号」；同一账号多个角色为「M 个角色」并说明「该账号有 M 个角色需要完成米游社安全验证」；单角色为「1 个账号」。卡片带说明和主按钮「去验证」；其它错误显示 `role="alert"` 错误卡（单条为 `message` + `hint`；多条为「N 条查询提示」+ 首条 `message` 与「其余 … 请查看完整便笺」，并提供「查看完整便笺」）。部分成功时角色照常显示、错误同时展示；有错误但无角色时先显示「本次没有获取到角色数据，下面是查询提示。」再列错误。**首页本身不会自动弹验证**：`maybeAutoVerifyNote()` 只在 `activeView === "note"` 时运行；在首页停留时，预览自动加载或点「刷新」/「重试」只重新 GET `/api/daily-note`（若加载期间已经切到便笺页，完成后按便笺页规则可自动弹一次）。点预览的「去验证」会清空 `noteLastVerifySignature` 并 `switchView("note")`，由便笺页的 `maybeAutoVerifyNote()` 复用同一 `noteData` 弹出既有 Geetest，不会再发 `/api/daily-note`；弹窗完成后自动重查会同时刷新预览。

**预览的更新时机。** 预览不单独轮询，只在 `loadDailyNote()` 完成时更新：首次自动加载、预览自己的「刷新」/「重试」、便笺页「刷新便笺」/重试/「去验证」以及验证通过后的自动重查。顶部「刷新」（`refreshDashboard()` 只重载配置/状态并刷新账号余额）不会重查便笺；账号增删改/重新登录保存配置也不会自动重查预览——旧数据会保留到用户点预览「刷新」或进入便笺页手动刷新/触发验证。倒计时则每秒本地更新：`updateNoteLive()` 不再按视图跳过，`setInterval(updateNoteLive, 1000)` 会更新页面上所有 `data-note-until`（首页预览与便笺页都有），页面可见性变化时也会更新。

**1034 自动验证交互（本次新增）。** `loadDailyNote()` 成功后扫描 `accounts[].errors[]`，只收集 `stage="daily_note"`、`retcode=1034` 的项，按 `accountName|uid|1034` 生成 signature。`maybeAutoVerifyNote()` 只在便笺页当前可见、且存在与 `noteLastVerifySignature` 不同的目标时，对第一个目标调用 `startNoteVerification()`：`POST .../verification/start` → 按需加载 Geetest 脚本 → 弹出标题为「米游社安全验证」的弹窗（副标题说明完成后自动重查）→ 用户人工完成滑块 → 用验证对象 `POST .../verification/complete`（`id` + 三个 `geetest_*`）→ 成功后提示并 `loadDailyNote({autoVerify:false})` 自动重查。自动验证只在便笺页可见时触发：加载、`start` 或脚本加载在途时切走不会弹到其它页面（`start`/脚本 `await` 后再次检查 `activeView`）；切回便笺时若同一 1034 尚未验证，会自动弹一次。首页预览的 1034 只显示提示；点预览「去验证」切到便笺页后，由 `applyViewState()` 调用 `maybeAutoVerifyNote()` 复用同一 `noteData` 自动弹一次，不额外 GET。取消/关闭提示「已取消安全验证」，脚本加载或接口失败提示「安全验证失败：…」；这些情况都不会自动重弹。`noteVerifying` 防止同时发起多个验证；同一个 signature 的 1034 不会连续自动弹窗，只有手动刷新 / 普通重试把 `noteLastVerifySignature` 清空后，下一次加载才重新允许自动弹窗（预览的「去验证」会先清空该标记）。1034 错误卡的「去验证」按钮会按当前数据找到对应 account/uid 后再发起；若验证后仍 1034，自动重查使用 `autoVerify:false`，回到错误卡等待用户刷新或点「去验证」，不形成循环。脚本加载失败时 `loadScriptOnce()` 会移除失败的 `<script>` 且不缓存 rejection，恢复网络后点「去验证」可重新加载并弹窗，无需刷新页面；每次重试会新申请一个验证任务，旧的 pending 最多滞留到 600s TTL 后清理。

弹窗复用登录 AIGIS 使用的 `showGeetestDialog(data, {title, subtitle})`：v3 走 `initGeetest`，v4 走 `initGeetest4`，标题/副标题可传；进入验证时按需加载 `https://static.geetest.com/static/js/gt.0.4.9.js` 与 `https://static.geetest.com/v4/gt4.js`。弹窗带 `role="dialog"`、`aria-modal="true"`、`aria-labelledby`/`aria-describedby` 与 `tabindex="-1"`；打开时把焦点移到弹窗关闭按钮，把 `.shell` 设为 `inert` 与 `aria-hidden="true"`，Tab/Shift+Tab 圈定在弹窗内，点遮罩不关闭；Escape 与关闭按钮走同一条取消路径，不提交 complete。清理时恢复 `.shell` 与之前的焦点。常规便笺展示不引入外部资源；只有人工验证会访问 `static.geetest.com`，不新增 Python 依赖，也不改签到页与兑换页的既有逻辑。v3 是本次真实 account 实测通过的路径；v4 的弹窗初始化与前端分支仅做了形状兼容/模拟验证，真实 verify 字段与流程未实测（见 §5.1）。

### 3.6 取舍与未做的事

- 便笺**不是定时任务**：首页预览在打开页面时自动加载一次，之后只在用户刷新/重试/完成验证等交互时请求；不进入 `DailyScheduler`，不参与 `run_tasks()`，不发送推送，也不会定时重新请求接口（只有本地倒计时）；1034 验证通过后的自动重查也只属于当前页面这一次用户操作。这避免把只读查询变成持续打接口的监控。
- **只有人工过码，没有自动打码**：Web 把米游社下发的 Geetest 原样交给人完成，不接打码渠道、不模拟滑块；CLI 不弹窗；`5003`、`10035`、`10041` 不进入人工验证链，也不自动重试。
- **pending 与 challenge 不持久化**：只存在 `WebApp` 内存（600s / 300s），重启即清、不写配置/凭证/日志；challenge 只是短期验证凭证，不保证跨进程复用。仍然 1034 时清缓存并回到错误卡，不自动循环。
- **首页预览不是第二数据源**：它只是同一 `noteData` 的紧凑摘要，不新增 API、不单独轮询；首页不自动弹验证，预览的 1034 只给提示与「去验证」。顶部刷新、账号变更不会自动重查预览（见 §3.5），需要最新数据时手动点预览「刷新」。
- **启动器只是便利入口**：`--open-browser` / `--open` 默认关闭，不改变无参数行为；浏览器打开失败只记日志、不阻塞服务。`run.bat` 仅面向 Windows；其它平台可直接用 `serve --open-browser`。
- 不依赖固定的上限/速率计算回满时间；不把旧字段名硬编码为唯一来源；不虚构响应中缺少的恢复秒数。
- 不新增 Python/前端包依赖、不改数据库/存储格式；设备与凭据继续复用原有 `config.yaml`、`data/credentials.yaml`。

## 4. 使用方式

### 4.1 Web 控制台

1. 按 README 安装。以 `uv run python main.py`（无参数等价于 `serve`，默认不自动打开浏览器）启动，或 Windows 双击 `run.bat` / 直接运行 `python main.py serve --open-browser`（别名 `--open`，见 §4.3）；打开终端显示的地址或自动打开的地址（默认 `http://127.0.0.1:5890`，端口被占用时以实际端口为准）。
2. 在「账号」区域添加账号并完成扫码登录（或验证码登录）。便笺只查询已登录的国服账号；国际服账号会得到「暂不支持」说明。账号新增/修改/重新登录保存后，首页预览不会自动重查，需要点一次预览的「刷新」。
3. 首页「签到」视图的账号面板下方有「便笺预览」：打开页面后自动加载一次；按角色紧凑展示原粹树脂、洞天财瓮（洞天宝钱）的当前值/上限、迷你进度条与逐秒回满倒计时，支持「刷新」与「查看完整便笺」；角色较多时列表可滚动，面板展开/折叠会被记住。加载中显示骨架屏，整次请求失败可「重试」，没有账号/角色有对应空状态。
4. 点顶部 **便笺** 标签查看完整卡片（与预览共享同一份数据，进入时不重复请求）：顶部概览汇总角色数、下次回满与待处理提示；每张角色卡片展示原粹树脂、洞天财瓮（洞天宝钱）、补充进度与最近更新时间；需要最新数值时点右上角「刷新便笺」。
5. `1034` 的处理：首页预览只显示「需要完成人机验证」和「去验证」，**不会自动弹窗**；点「去验证」会切到便笺页并复用同一份数据自动弹出「米游社安全验证」，不额外发起查询。便笺页自身遇到 `1034` 会自动弹出验证：按提示人工完成滑块后自动重新查询；取消、关闭或失败时，点错误卡上的「去验证」可重新发起，也可以先在米游社 App 打开一次「实时便笺」兜底。验证弹窗需要浏览器能访问 `static.geetest.com`。若报 `5003`，先到「设备信息」重新申请 `device_fp` 或稍后重试，不要连续点刷新；报登录失效，重新扫码登录。
6. 没有配置账号、只配置了国际服账号或账号尚未登录时，页面按空状态或对应错误卡片展示，不显示虚假数值。

**预览更新时机提醒**：首页预览只随 `loadDailyNote()` 完成而更新（首次自动加载、预览「刷新」/「重试」、便笺页「刷新便笺」/重试、验证通过后的自动重查）。顶部「刷新」和账号增删改/重新登录不会自动重查预览，旧数据会保留到手动点预览「刷新」；预览不自动弹验证。详见 §3.5。

![米游社安全验证弹窗（实际截图，不含账号信息）](preview-verify.png)

上图是 2026-12-23 实测弹窗：标题「米游社安全验证」，正文说明完成后会自动重新查询；右上角关闭按钮即取消。完成滑块后页面会自动重查，无需手动刷新网页。

### 4.2 命令行

```powershell
# 查询全部账号（只读）
uv run python main.py note

# 只查询指定账号；或输出 JSON（与 GET /api/daily-note 同结构）
uv run python main.py note --account main
uv run python main.py note --json

# 等价别名；全局 -c/--config 需写在子命令之前
uv run python main.py -c .\config.yaml daily-note --account main
```

文本输出示例（数值与账号均为虚构）：

```text
原神实时便笺 · 2026-12-23 20:50:00

账号 main（国服）
  原神 旅行者（UID 100000001 · 天空岛）
    原粹树脂    43 / 200    约 20 小时 51 分钟后回满
    洞天财瓮    120 / 2000（洞天宝钱）    约 2 天 14 小时后回满
    今日委托 4/4（额外奖励已领取） · 探索派遣 5/5 · 周本折扣 1/3

提示：只读查询，不会修改游戏数据。若遇到人机验证（1034），可在 Web 便笺页点击「去验证」完成人工安全验证；命令行模式请先在米游社 App 打开一次「实时便笺」后重试。
```

错误项在文本中显示为 `!` 行和「提示：」行；`--json` 时**只输出 JSON**（UTF-8 编码，Windows 重定向/管道给脚本也可直接读取；不混入提示语），即 §3.4 的结构，例如：

```json
{
  "ok": true, "queried_at": 1798030200,
  "accounts": [{
    "name": "main", "region": "cn", "region_label": "国服",
    "roles": [{
      "uid": "100000001", "nickname": "旅行者",
      "server": "cn_gf01", "server_name": "天空岛", "fetched_at": 1798030200,
      "resin": { "current": 43, "max": 200, "recovery_seconds": 75077, "full_at": 1798105277 },
      "home_coin": { "current": 120, "max": 2000, "recovery_seconds": 223337, "full_at": 1798253537 },
      "extra": {
        "commission": { "finished": 4, "total": 4, "extra_reward": true },
        "expedition": { "current": 5, "max": 5 },
        "weekly_boss_discount": { "remaining": 1, "limit": 3 }
      }
    }],
    "errors": []
  }]
}
```

一个角色级错误的形状如下（`retcode` 可能缺失，例如网络异常）：`{"stage": "daily_note", "retcode": 1034, "uid": "100000002", "nickname": "小号", "server": "cn_gf01", "trace_id": "trace:example:0:1", "message": "米游社要求完成人机验证（1034）", "hint": "可在 Web 控制台的便笺页点击「去验证」完成人工安全验证；也可以先在米游社 App 打开一次「实时便笺」后重试。"}`。`server` 随 `stage="daily_note"` 的错误出现；`trace_id` 只在风险码（1034/10035/10041）且 `dailyNote` 响应带 `x-trace-id` 时出现，可能是空/缺席。`stage` 为 `account` 时通常没有 `uid`/`nickname`/`server`/`retcode`；`roles` 阶段通常有 `retcode` 而无 `uid`/`nickname`（异常类错误也可能没有 `retcode`）。

CLI 不提供人工弹窗：`note` 的 1034 错误 `hint` 和文本末尾都会指向 Web 便笺页「去验证」与米游社 App 兜底；`--json` 里的 `server`/`trace_id` 也是给 Web 前端/脚本定位验证目标用的，CLI 自己不会发起验证。Web 的自动验证流程见 §4.1 与 §2.7。

**退出码（最终规则）**：没有配置任何账号（空状态）→ `0`；配置了账号且任意角色成功 → `0`；配置了账号却没有任何可展示角色（全部查询失败、无原神角色、未登录、仅国际服账号等）→ `1`。参数或配置加载异常（含指定账号不存在）也返回 `1`。`note` 不写 `logs/miyouqian.log`、不触发推送；查询中获得的 `device_fp` 与刷新后的 Cookie 会用 `save_config()` 保存（即使查询失败）。

### 4.3 启动脚本与自动打开浏览器

`serve` 新增 `--open-browser`（别名 `--open`），默认关闭；不传时行为与原来一致。它可与 `--host`/`--port` 同用，也可由 `run.bat` 或桌面快捷方式调用：

```powershell
uv run python main.py serve --open-browser
uv run python main.py serve --open --port 5891
```

- **实际地址规则**：`web_console_url(host, actual_port)` 中，`host` 为空、`0.0.0.0`、`::` 或 `[::]` 时回落到 `127.0.0.1`；含冒号的 IPv6 会补成 `[host]`；其它地址原样使用。端口用 `create_server()` 实际监听的 `actual_port`：例如 5890 被占用而顺延到 5894 时，日志与浏览器打开的都是 `http://127.0.0.1:5894`。
- **端口占用与 Windows 处理**：`create_server()` 使用 `WebConsoleHTTPServer` 子类；Windows 上 `allow_reuse_address = False`，避免两个实例同时绑定同一端口（Python 默认的 `SO_REUSEADDR` 在 Windows 上会允许双绑，导致第二次双击 `run.bat` 打开旧实例）。POSIX 保留地址复用。占用时 `bind` 抛出的 Windows `10013/10048` 或 POSIX `EADDRINUSE/EACCES` 都会继续尝试 `port..port+29`。修复后真实 Windows 验证：已有一个 MiyoQian 实例占用 5897 时，新 `serve --open-browser --port 5897` 日志报「端口 5897 被占用，已切换到 5898」，mock 浏览器收到 `http://127.0.0.1:5898` 且 HTTP 200；普通 socket 占用 5931 → 5932 的集成测试也保持通过；Windows 下占用者为另一个 `ThreadingHTTPServer` 的回归用例通过。
- **打开时机与失败处理**：`serve()` 在 `create_server()` 成功绑定并 `app.start()` 之后，仅在 `open_browser=True` 时调用 `open_browser_when_ready(url, emit=…, delay=0.35)`：daemon 线程延迟约 0.35s 调 `webbrowser.open(url, new=2, autoraise=True)`。返回 `False` 时记「未能自动打开浏览器，请手动访问 …」；抛异常时记「自动打开浏览器失败: …；请手动访问 …」。两种情况都不阻塞/不停止 Web 服务。
- **`run.bat`**：现为受版本控制的 Windows 启动脚本（`.gitignore` 已移除 `run.bat`），CRLF；内容为 `@echo off`、`cd /d "%~dp0"`、`title MiyoQian`、`uv run python main.py serve --open-browser`、`pause`。双击即可启动；`cd /d "%~dp0"` 让它从脚本所在目录运行，因此不依赖当前工作目录。
- **桌面快捷方式**：只需把 `TargetPath` 指向 `run.bat` 的完整路径（现有 `MiyoQian.bat.lnk` 已是如此），不需要额外参数；也可以在 `run.bat` 上右键 →「发送到」→「桌面快捷方式」。「起始位置」不是必需，脚本会自行切换目录。
- **验证**：2026-12-23 实测真实 `serve` 在 5899 端口启动后，mock 的 `webbrowser.open` 收到 `http://127.0.0.1:5899`，访问该地址返回 HTTP 200；`tests/test_launcher.py` 的 14 个离线用例覆盖 URL 规则、打开成功/False/异常、实际端口、`--open-browser`/`--open` 解析与 `run.bat` 内容/未被忽略；独立 QA 的 `tests/test_preview_launcher_qa.py` 21 例与真实子进程集成 7/7 覆盖普通占用、Windows `SO_REUSEADDR` 占用、`0.0.0.0`、浏览器失败、无参数不打开等（端口漂移缺陷修复后全部通过）。

### 4.4 排错速查

| 现象 | 优先检查 |
| --- | --- |
| `5003` | 设备信息中 `device_fp` 是否来自服务器/真机导入；重新申请 fp，稍后再试；不要连续刷新；仍失败则停止并等待（可能是设备/IP 层风控） |
| `1034` | Web 便笺页会自动弹出「米游社安全验证」；人工完成滑块后自动重查。取消/失败点「去验证」；无 Web 时用米游社 App 打开一次「实时便笺」兜底；不要循环重试 |
| `10306` / 验证失败 | 点「去验证」重新发起（pending 已消费，旧 id 不能复用）；核对 `x-rpc-challenge_path` 是否为相对路径且 create/verify 一致、`x-rpc-challenge_game=2`、verify body 是否用 `geetest_*`；见 §2.7 |
| 验证弹窗打不开 / 脚本加载失败 | 检查浏览器能否访问 `static.geetest.com`；恢复网络后点「去验证」重新加载脚本（失败脚本不缓存），或刷新页面/换浏览器；也可先用 App 打开实时便笺兜底 |
| `-100`/`-111`/`10001` 或提示登录失效 | 程序已尝试 stoken 刷新；仍失败请重新扫码登录（v1 stoken 无法刷新） |
| `-10001` 刷新后仍出现 | 检查 `x-rpc-app_version`/DS salt 配套、`User-Agent`、`Referer`、设备头；先用签到链路验证请求头 |
| `home_coin` 为 `null` | 账号未开启尘歌壶，或该账号/接口未返回家园字段；属于正常占位 |
| 首页预览不更新 / 仍显示旧账号 | 预览只在 `loadDailyNote()` 后更新；点预览「刷新」（或进便笺页「刷新便笺」）。顶部「刷新」、账号增删改/重新登录不会自动重查预览 |
| `run.bat` 未自动打开浏览器 | 确认通过 `run.bat` 或 `serve --open-browser`/`--open` 启动；看终端日志中的实际 URL 并手动访问；浏览器失败不影响服务 |
| Web 打不开/401 | 看终端实际端口；非本机监听或未设密码时按 README 完成 Web 登录/设密码 |

## 5. 限制、风控与隐私

### 5.1 数据与可用性限制

- 便笺是快照，不是实时推送；数据来自米游社战绩接口，可能比游戏内延迟。回满时间以 `recovery_seconds` 与本地时钟换算，系统时间不准会让倒计时与 DS 都不可靠。
- 上限与积攒速度随账号状态变化；旧资料中的 `max_resin=160`、`max_home_coin=2400` 或本次实测的 200/2000 都只能作为观察值，不能变成硬编码假设。
- 接口、App 版本、salt 与风控策略都是米哈游可随时调整的外部事实；本 fork 的测试与文档只能描述 2026-12-23 的观察，不保证长期可用。UIGF 的「Genshin 战绩接口可不带 DS」与新实测带 DS2 并行存在，正说明这类事实会变。
- Web 人工验证要求浏览器能访问 `static.geetest.com` 加载 Geetest 脚本；脚本被网络、代理或扩展拦截时会加载失败（失败脚本不缓存，恢复网络后点「去验证」可重试），也可改用米游社 App 打开一次「实时便笺」兜底。CLI 始终不提供人工弹窗。
- 本次实测 `createVerification` 返回 v3（`gt` + `challenge`），完整人工验证、verify 与重查均通过；v4 的初始化字段/`initGeetest4` 分支只做了形状兼容与模拟验证，若服务端改为 v4 且返回 `lot_number`/`captcha_output`/`pass_token`/`gen_time` 而非 `geetest_*` 三元组，当前 `complete` 字段映射不一定适用，需要再按实测适配。
- `pending` 600s 与 challenge 缓存 300s 是本 fork 的本地 TTL；米游社服务端票据/凭证的实际有效期未公开。challenge 提前失效时，下一次请求若再次命中 1034（或其它 risk 码）会清缓存并需要重新验证；不要把它理解为可长期免验证。
- 首页便笺预览不是独立数据源，也不轮询：它只随 `loadDailyNote()` 更新；顶部「刷新」、账号增删改/重新登录不会自动重查预览，旧数据可能保留到手动点预览「刷新」；首页不会自动弹 1034 验证。`--open-browser` 只是尝试调用系统默认浏览器，失败只记日志、不影响服务可访问；`run.bat` 仅面向 Windows。
- 本次只覆盖国服原神；国际服、星铁/绝区零便笺、把便笺加入自动签到或推送都不在范围内。

### 5.2 风控边界（不承诺绕过）

- `1034` 是账号级人机验证，`5003` 是设备/风控层拒绝；人工完成一次 Geetest 只是响应米游社本次下发的验证挑战，不代表解除账号风控，也不保证之后不再出现 1034 或 5003。公开社区经验只能作为排查顺序，不构成绕过承诺。
- 便笺请求对 5003、10035、10041 不自动重试，也不进入人工验证链；1034 仅由用户人工完成一次 Geetest 后自动重查一次，仍 1034 则清缓存并停止。角色发现若返回 1034 且账号已开启打码渠道，会沿用既有 `Verifier` 尝试。登录失效只刷新一次。这是为避免连续撞门加重风控记录。请低频、手动使用，不要把它当轮询监控；遇到风控先按提示在 App 内操作或等待。
- 设备指纹取自 getFp 或用户自己的真机抓包；项目不生成虚假传感器/电量遥测，也不承诺「换设备/换 IP」能解除风控。因使用自动化工具产生的账号风控、数据丢失或其它后果由使用者自行承担（同 README 免责声明）。

### 5.3 隐私与凭据

- `data/credentials.yaml` 保存 `cookie`、`stoken`、`mid`、`stuid`；`config.yaml` 保存 `device.id`、`device.fp` 等设备标识；`logs/` 与 Web 日志可能包含账号名、角色昵称、UID。以上都应视为敏感数据：不要提交、不要发到群里或 issue，不要公开分享截图与请求抓包。仓库 `.gitignore` 已忽略 `config.yaml`、`data/`、`logs/`；`run.bat` 已不再被忽略（受版本控制），脚本本身不含凭据或账号信息。
- 本次新增的 `/api/daily-note` 响应只包含展示所需的账号名/角色/数值/错误（错误可带 `server` 与请求追踪 `trace_id`），不返回 Cookie、stoken、device_fp。两个验证接口只返回完成滑块所需的 captcha 字段或状态，同样不含 Cookie、stoken、device_fp。设备信息与既有配置 API 的行为没有变化；Web 控制台在非本机监听时必须设置密码，请勿把它暴露给不可信网络。仅本机访问时也要注意同一台机器上的其他用户与浏览器扩展。
- Web 人工验证数据：`pending` 与 `challenge` 只存在 `WebApp` 内存（600s / 300s），不写 `config.yaml`、`data/credentials.yaml`、日志或磁盘；日志只记录触发、任务创建、完成/失败等阶段、账号名与错误摘要，不记录 `gt`、`challenge`、`validate`、`seccode` 或缓存的 `x-rpc-challenge`。`/verification/start` 返回的 `gt`/`challenge` 等是完成滑块所必需的一次性挑战参数；`/verification/complete` 不回传 challenge 本体，`x-rpc-challenge` 仅由服务端附加到后续 `dailyNote` 请求。验证时浏览器会按需加载 `static.geetest.com` 脚本；`trace_id` 是请求追踪 ID，不是登录凭据。
- 首页便笺预览复用同一份 `/api/daily-note` 数据，不新增接口/存储；预览里的昵称、账号名、错误文本均通过既有 `escapeHtml()`/`escapeAttr()` 转义。`--open-browser` 只把本机 Web 地址（如 `http://127.0.0.1:5890`）交给系统默认浏览器，不传递 Cookie、token 或 device_fp；`run.bat` 仅含启动命令，不包含凭据。
- 文档、示例与测试数据均为虚构（`main`、`旅行者`、`100000001` 等）；真实 UID 与昵称不应写进提交、文档或公开日志。排查问题时只保留脱敏后的 `retcode`、错误信息与请求阶段。
- 本项目的 MIT 协议只授予代码层面的权利，不改变 README 的免责声明：仅供学习与个人使用，请勿用于违反米哈游、米游社用户协议的场景。

## 6. 参考来源

**仓库内**

- [README.md](../README.md)（原版米游签功能、部署、首页便笺预览、人工验证、启动器与免责声明）；核心源码：[auth/login.py](../miyouqian/auth/login.py)、[core/crypto.py](../miyouqian/core/crypto.py)、[core/device.py](../miyouqian/core/device.py)、[core/cookies.py](../miyouqian/core/cookies.py)、[core/verification.py](../miyouqian/core/verification.py)、[core/http.py](../miyouqian/core/http.py)
- 任务与服务：[tasks/games.py](../miyouqian/tasks/games.py)、[tasks/bbs.py](../miyouqian/tasks/bbs.py)、[service/web.py](../miyouqian/service/web.py)、[service/runner.py](../miyouqian/service/runner.py)、[service/scheduler.py](../miyouqian/service/scheduler.py)、[service/notifier.py](../miyouqian/service/notifier.py)
- 本次新增：[tasks/daily_note.py](../miyouqian/tasks/daily_note.py)、[service/daily_note.py](../miyouqian/service/daily_note.py)、[tests/test_daily_note.py](../tests/test_daily_note.py)、[tests/test_note_qa.py](../tests/test_note_qa.py)、[tests/test_note_verification.py](../tests/test_note_verification.py)、[tests/test_note_verify_qa.py](../tests/test_note_verify_qa.py)、[tests/test_launcher.py](../tests/test_launcher.py)、[tests/test_preview_launcher_qa.py](../tests/test_preview_launcher_qa.py)、[run.bat](../run.bat)；文档配图：[preview-verify.png](preview-verify.png)

**协议与社区资料**（以下链接访问于 2026-12-23；接口行为与社区经验请结合实测判断）

- UIGF-org/mihoyo-api-collect：[鉴权（请求头、DS1/DS2）](https://github.com/UIGF-org/mihoyo-api-collect/blob/main/other/authentication.md)、[游戏账号信息：获取实时便笺信息](https://github.com/UIGF-org/mihoyo-api-collect/blob/main/hoyolab/user/game_account_info.md#genshin-dailynote)、[公共错误码](https://github.com/UIGF-org/mihoyo-api-collect/blob/main/other/error_code.md)
- [OneDragon-Anything/ZenlessZoneZero-OneDragon — miyoushe-api-flow.md（2026-11-03 实测；DS2、请求头、getFp、1034 验证链）](https://github.com/OneDragon-Anything/ZenlessZoneZero-OneDragon/blob/2bbf1338967bd88f535a72e588c9a84cae82e642/docs/develop/one_dragon/mys/miyoushe-api-flow.md)
- [nikolai1997/paimon-toolbox issue #2 — `x-rpc-challenge_path` 的格式与 deviceFingerprint 生命周期（2026-12-15/16 讨论）](https://github.com/nikolai1997/paimon-toolbox/issues/2)、[MXJinjing/yet-another-anime-game-launcher PR #103 — 相对路径、`10306`、`x-rpc-challenge_game=2` 与 `geetest_*` 字段（2026-12-15/16）](https://github.com/MXJinjing/yet-another-anime-game-launcher/pull/103)
- [kingsely666/genshin-resin-widget — README（1034/5003 风控说明）](https://github.com/kingsely666/genshin-resin-widget) 与 [src/api.js（字段回退与请求头）](https://github.com/kingsely666/genshin-resin-widget/blob/main/src/api.js)
- [thesadru/genshin.py — Genshin chronicle notes model（daily_task、字段名与恢复时间）](https://github.com/thesadru/genshin.py/blob/master/genshin/models/genshin/chronicle/notes.py)
- [Snap Genshin 文档 — 实时便笺无数据（权限、登录态、本机时间、网络）](https://snap-genshin-docs.pages.dev/documents/FAQ/DailyNote-no-data.html)
- [原神WIKI — 尘歌壶（洞天宝钱/洞天财瓮、信任等阶与洞天仙力）](https://wiki.biligame.com/ys/%E5%B0%98%E6%AD%8C%E5%A3%B6)
- [萌娘百科 — 原粹树脂（每 8 分钟 1 点与便笺说明）](https://zh.moegirl.org.cn/%E5%8E%9F%E7%B2%B9%E6%A0%91%E8%84%82)
- [Genshin-bots/gsuid_core issue #61（getFp 指纹与 5003）](https://github.com/Genshin-bots/gsuid_core/issues/61)、[issue #57（5003 与真实设备信息）](https://github.com/Genshin-bots/gsuid_core/issues/57)
- [Snap.Hutao.Remastered issue #32（实时便笺 DS2 与 1034 讨论）](https://github.com/SnapHutaoRemasteringProject/Snap.Hutao.Remastered/issues/32)、[Womsxd/MihoyoBBSTools — setting.py（社区公开的 salt 与请求头参考）](https://github.com/Womsxd/MihoyoBBSTools/blob/master/setting.py)
- 上游与 fork：[Marchen-orz/MiyoQian](https://github.com/Marchen-orz/MiyoQian)、[MoMo-chan-987/MiyoQian](https://github.com/MoMo-chan-987/MiyoQian)
