# QQDailyTool 工程交付与使用手册（全量版）

> **项目目录**：`D:\NPD服务器数据\QQDailyTool`  
> **技术栈**：Python 3.14 + `tkinter` + `requests` + `websocket-client` + Microsoft Edge (CDP)  
> **合规与实现原则**：本项目完全独立实现，不复制任何第三方软件闭源逻辑，不使用破解或绕过授权手段，仅复用本机已登录 QQ 客户端提供的回环快速登录能力及各业务官方公开 Web/H5 接口；涉及敏感凭证严格脱敏，默认配置以账号安全与防风控为最高优先级。

---

## 一、全量交付总览

已完成 **P0 + P1 + P2 全部核心底座、18 项可运行日常任务（含 NapCatQQ 好友名片赞/自动回赞与好友续火/戳一戳）、1 项协议受限只读说明卡片、QQ 等级与加速查询、CLI 命令行、现代双栏桌面 GUI、根目录一键启动脚本及离线单元测试体系**，全部模块均经过独立接口探测、离线单元测试与真机安全实测核验。

### 1. 代码目录结构

```text
QQDailyTool/
├─ 一键启动.bat                     # Windows 一键启动脚本（自动探测 Python 与依赖，默认启动 GUI）
├─ 一键启动OneBot.bat               # 本地 OneBot v11 一键构建与启动脚本（内置零下载 / LLBot / Lagrange / 检测）
├─ DELIVERY.md                      # 本文档（项目全量交付与使用手册）
├─ data/                            # 运行时本地数据（config.json / state.json，不建议提交 git）
├─ qqdaily/
│  ├─ __init__.py                   # 包信息与版本号 (__version__ = "0.1.0")
│  ├─ __main__.py                   # `python -m qqdaily` 默认启动 GUI
│  ├─ main.py                       # GUI 启动入口 main()
│  ├─ cli.py                        # CLI 入口 (scan / tasks / level / run / delete-post / status / onebot)
│  ├─ gui.py                        # tkinter 双栏现代工作台 QQDailyApp（19 卡片 + 三选项卡参数区 + 本地 OneBot 弹窗）
│  ├─ desktop_qq.py                 # 本机 Windows QQ UIA 探测/自动化与 OneBot v11 HTTP 客户端 (发群消息/连通探测)
│  ├─ onebot_local.py               # 本地 OneBot v11 / NapCatQQ v4.18.42 一键构建、导入管理与内置零下载 HTTP 桥接服务
│  ├─ runner.py                     # 任务编排器 TaskRunner（按需登录、等级查询、浏览器复用、异常隔离）
│  ├─ auth.py                       # QuickLogin（支持 pt_3rd_aid）、login_qqmusic、g_tk(5381)、按域 Cookie 工具
│  ├─ sites.py                      # 各 QQ 业务站点 ptlogin / OAuth 参数配置 (qzone/vip/qun/ti/graph/video)
│  ├─ browser.py                    # Edge + CDP 生产封装 (EdgeCDPClient / CDPConnection)
│  ├─ store.py                      # 线程安全原子持久化 AppStore（通用/专有按日幂等、会话缓存、历史脱敏）
│  ├─ tasks/
│  │  ├─ __init__.py                # 全量 19 项任务注册表 ALL_TASKS / TASK_REGISTRY / get_task / list_tasks
│     ├─ base.py                    # BaseTask / TaskContext / TaskResult / parse_qzone_callback
│     ├─ qzone_checkin.py           # [P0] checkin         QQ 空间每日签到 (checkinv2)
│     ├─ qzone_publish.py           # [P0] publish         发说说(默认私密) + delete_post 清理
│     ├─ qzone_like.py              # [P0] like            空间好友动态点赞 (DOM + HTTP/UI 回退)
│     ├─ qq_level.py                # [P1] ti_signin       QQ 日签卡打卡 + fetch_qq_level 等级与加速查询
│     ├─ qq_music.py                # [P1] music           QQ 音乐金币中心任务 (签到/领奖/可选等级加速兑换)
│     ├─ qzone_visit.py             # [P2] qzone_visit     QQ 空间好友互访 (白名单/好友列表)
│     ├─ qzone_browse.py            # [P2] qzone_browse    QQ 空间好友动态浏览与 AI 盲盒签探测说明
│     ├─ bodian.py                  # [P2] bodian          波点音乐独立扫码/凭据登录与每日任务
│     ├─ welfare.py                 # [P2] welfare         QQ 会员福利社签到与等级战令福利刷新
│     ├─ vip_diamond.py             # [P2] vip_signin / yellow_diamond / tencent_video
│     ├─ big_vip.py                 # [P2] big_vip         QQ 大会员官网成长值任务(签到/访客/师徒/自动领奖)
│     ├─ pet_qzone.py               # [P2] pet             QQ 萌宠(Q崽)每日签到/领口粮/互动 + 空间花藤
│     ├─ qun_checkin.py             # [P2] qun_checkin     群打卡（NapCat 原生 `set_group_sign` 优先 + 群消息自定义打卡回退）
│     ├─ add_friend.py              # [P2] add_friend      官方机器人加删（筛选官方 QQ 机器人自动添加，加完 NapCat `delete_friend` / HTTP 双重守卫删除）
│     ├─ napcat_social.py           # [P2] card_like / friend_fire 名片赞/自动回赞 与 白名单好友续火/戳一戳
│     └─ placeholders.py            # [受限] miniapp 只读受限说明卡片
├─ tests/
│  ├─ test_core.py                  # P0 核心底座、注册表、CLI/GUI 冒烟测试
│  ├─ test_p1_p2_tasks.py           # P1/P2 全量扩展任务、底座、CLI/GUI 隔离离线单元测试
│  ├─ test_onebot_local.py          # 本地 OneBot 内置桥接服务、LLBot/Lagrange 构建器、CLI/GUI 离线单元测试
│  └─ test_napcat_features.py       # NapCatQQ 构建/导入、名片赞、续火、原生群打卡与安全删机器人单元测试
└─ scripts/                         # 早期调研探针与抓包样本（历史资产，供接口参考）
```

### 2. 核心底座模块说明

| 模块 | 核心类 / 函数 | 职责与关键能力 |
|---|---|---|
| `qqdaily/sites.py` | `SITES`, `get_site` | 维护 `qzone`、`vip`、`qun`、`ti`（`pt_aid="809041606", daid="338"`）、`graph`、`video`（OAuth `client_id="101483052"`）站点登录参数。 |
| `qqdaily/auth.py` | `QuickLogin`, `login_qqmusic`, `g_tk`, `get_cookie_value`, `cookie_header`, `build_session` | 扫描本机 `4300-4309` 端口并直连 `127.0.0.1` + `Host` 绕过系统代理/假 IP；`QuickLogin.jump/login` 支持自定义 `pt_3rd_aid`；`login_qqmusic()` 纯 Python 打通 `graph` OAuth `code` -> `QQConnectLogin.LoginServer.QQLogin`；`g_tk` 使用标准 `5381` 种子。 |
| `qqdaily/browser.py` | `EdgeCDPClient`, `CDPConnection`, `find_edge_binary`, `find_free_port` | 自动定位 Edge，动态分配空闲端口与隔离临时 profile 并在 `close()` 清理；事件有界队列缓冲防丢包；`navigate()` 兼容 `"interactive"` 状态以适配空间长连接页面。 |
| `qqdaily/desktop_qq.py` | `WindowsQQAutomator`, `send_onebot_group_msg`, `probe_onebot_http`, `DesktopQQUnavailableError` | 封装 OneBot v11 HTTP `POST /send_group_msg` 与 `GET /get_login_info` / `/get_status` 探测（回环地址自动绕过系统代理，严格 URL/群号/非空校验与 Bearer token 脱敏）与本机 Windows QQ 桌面 UIA 检查；无障碍树未开启时直接中止并给出 `--force-renderer-accessibility` 指引，绝不盲敲键盘。 |
| `qqdaily/onebot_local.py` | `LocalOneBotBridgeServer`, `setup_llbot`, `setup_lagrange`, `launch_external_onebot`, `sync_onebot_config` | 提供内置零下载 OneBot v11 HTTP 服务（`/get_status`、`/get_version_info`、`/get_login_info`、`/get_group_list`、`/send_group_msg`）与外置 `llbot` / `lagrange` 一键下载构建至纯英文目录 `%LOCALAPPDATA%\QQDailyTool\onebot`（含 Zip-Slip 安全校验、Token 鉴权与自动同步配置）。 |
| `qqdaily/store.py` | `AppStore`, `DEFAULT_CONFIG`, `today_str` | `RLock` + `.tmp` 原子写入 `data/config.json` 与 `data/state.json`；默认 `publish_visibility="private"`、`music_auto_exchange_level=False`、`add_friend_max_count=1`（硬约束 `[1, 3]`）、`add_friend_use_official_bots=True`、`add_friend_auto_delete_bot=True`、`add_friend_channel="desktop"`、`qun_checkin_groups=[]`、`qun_checkin_message="每日打卡"`、`qun_checkin_mode="auto"`；`_strip_sensitive_fields()` 自动剔除 `onebot_access_token`、`musickey`、`bodian_token` 等敏感凭据键。 |
| `qqdaily/runner.py` | `TaskRunner` | 统一编排登录、按需跳过非 `qzone` 任务的 `qzone` 阻塞登录（如 `bodian`、`music`、`ti_signin`、`vip_signin`、`tencent_video`、`qun_checkin`、`welfare`，以及纯桌面且未启用自动删好友的 `add_friend`）、单浏览器实例惰性复用与自动关闭、单任务异常隔离、`cancel_event` 取消信号与 `fetch_qq_level()` 实时等级查询委托。 |
| `qqdaily/cli.py` | `build_parser`, `main` | 提供 `scan`、`tasks`、`level`、`run`（含 `--all`、`--qun-message`、`--onebot-url`、`--onebot-token`、`--no-official-bots`、`--no-auto-delete-bot`、`--add-friend-channel` 等覆盖参数）、`onebot`（`status` / `serve` / `setup` / `launch`）、`delete-post`、`status`。 |
| `qqdaily/gui.py` | `QQDailyApp` | 现代双栏桌面工作台（深石板蓝侧边导航 + 高 DPI 适配 + `clam` 主题卡片）：「任务工作台」（仪表概览卡、分类筛选胶囊、可滚轮 3 列状态彩条卡片、底部实时动态条）、「参数与定时」（3 选项卡配置 + 波点扫码弹窗）、「运行日志」（暗色终端高亮度脱敏日志），内置 `root.after` 非阻塞每日定时与二次确认。 |

---

## 二、全量 19 项任务清单与实测边界诚实说明

`qqdaily/tasks/__init__.py` 共注册 **19 项任务**（**18 项已实现可运行任务** + **1 项协议受限只读卡片 `miniapp`**）。以下按真实环境测试结果如实分类说明，绝不夸大或伪造成功。

### 1. 已在真实环境 HTTP / CDP 完整跑通的任务（11 项）

| `key` | 阶段 | 名称 | 模块与类 | 实测验证链路与效果 |
|---|---|---|---|---|
| `checkin` | P0 | 📅 每日打卡（空间签到） | `qzone_checkin.py` (`QzoneCheckinTask`) | `POST h5.qzone.qq.com/checkinv2/index?cmd=signin`；校验 `ret==0 && data[0].Ret==0`，记录本月次数与好友排名，同日幂等跳过。 |
| `ti_signin` | P1 | 🗓️ QQ日签卡打卡 | `qq_level.py` (`TiDailySignTask`) | 手Q移动端 UA 优先 HTTP 调用 `ti.qq.com/hybrid-h5/api/json/daily_attendance/{SignInMainPage,SignIn}`（失败回退移动 Edge CDP）并联动 `qbox/trpc/SignIn`；实测成功触发 QQ 等级加速任务 `taskId="3"`（`去日签卡打一次卡+0.5天`）状态翻转为已完成。 |
| `publish` | P0 | 📝 发表说说 | `qzone_publish.py` (`QzonePublishTask`, `delete_post`) | 默认 `private`（`ugc_right=64` 仅自己可见）；HTTP 直连 `emotion_cgi_publish_v6` 优先、失败回退 Edge CDP（强制校验可见范围文案绝不降级公开）；配套 `delete_post()` HTTP/UI 清理。 |
| `like` | P0 | 👍 空间点赞 | `qzone_like.py` (`QzoneLikeTask`) | Edge CDP 提取空间首页非广告 `li.f-single` 动态，按上限与 `1.5~3.5s` 随机间隔优先 HTTP 直连 `internal_dolike_app`（失败回退浏览器点击），按日幂等去重。 |
| `qzone_visit` | P2 | 👣 空间互访 | `qzone_visit.py` (`QzoneVisitTask`) | 优先读取 `qzone_visit_targets` 白名单，未配置时从 `friend_show_qqfriends.cgi` 选取候选好友；通过 `user.qzone.qq.com/<target>` + `r.qzone.qq.com/cgi-bin/main_page_cgi` 完成真实访问，自动识别并顺延 `-4009` 权限受限好友，仅对成功访问 UIN 写入按日幂等。 |
| `music` | P1 | 🎵 QQ音乐任务 | `qq_music.py` (`QQMusicTask`) | 复用缓存 `music_session` 或通过 `auth.login_qqmusic()` 换票；以实测捕获的移动端 `comm`（`ct=23, platform="h5", mesh_devops="DevopsBase"`）规避 `retCode=100002`：校验 `GetLoginUserInfo`、执行 `ActCenterSignNewSvr.{GetSignInSummary,SignIn,AwardPrize}`（`ActID="Z25hHGi", ScenesID="2"`，失败回退移动 Edge CDP，实测成功领取签到金币）、查询每日任务并安全调用 `AwardTaskPrize`（若网关返回 `code=500031` 需要签名上下文则如实记录）；QQ 等级 0.5 天加速兑换默认严格关闭（仅 `music_auto_exchange_level=True` 且金币充足时执行）。 |
| `welfare` | P2 | 🎁 福利社 | `welfare.py` (`WelfareTask`) | 查询 `ti.qq.com/proxy/domain/club.vip.qq.com/mono/api/sign-in/getVipSignInInfo`（备选直连 `club.vip.qq.com`）与特权摘要；未签时通过手Q联动 `daily_attendance/SignIn`（及移动 CDP 回退）触发签到；同步刷新 QQ 等级战令福利 `act.qzone.qq.com/v2/vip/tx/trpc/qq-big-war-order/RefreshPlayScore` 与 `GetOneRank`。注：`vas_qqvip_benefit` 为手Q原生 Kuikly 页面，模块内如实说明。 |
| `vip_signin` | P2 | 👑 QQ会员签到 | `vip_diamond.py` (`VipSignTask`) | 使用 `vip` 登录态查询会员签到状态与特权，调用 `club.vip.qq.com/qqvip/api/vip-score/ExecAct`（`SubActId="63460_0ef7a815"`）领取每日会员积分（实测 `code=0` 成功，重复返回 `-4020` 自动幂等识别）。 |
| `big_vip` | P2 | 🔥 大会员成长任务 | `big_vip.py` (`BigVipTask`) | 对接 `h5.qzone.qq.com/v2/vip/dhy/trpc/taskcenter/{GetTaskInfos/TaskCenter,ExpressPrize/Express}`、`act.qzone.qq.com/v2/vip/tx/trpc/subact/ExecAct`（`SubActId` 为 `102920_9822d87a` 官网签到 / `102921_9d92dbdd` 师徒打卡 / `102872_eee28ac2` 分享官网）、`bvip_mentor/SearchIdentify` 与 `h5.qzone.qq.com/qzone/visitor?_wv=3`。实测官网签到与登录我的访客均已真实完成并调用 `ExpressPrize` 领到成长值（`state: 0→1→2`）；未绑定师徒或未配置分享接收者时安全跳过。 |
| `yellow_diamond` | P2 | 💎 黄钻签到 | `vip_diamond.py` (`YellowDiamondTask`) | 使用 `qzone` 登录态调用 `vip.qzone.qq.com/fcg-bin/v2/fcg_mobile_vip_site_checkin` 执行黄钻贵族每日签到（实测 `code=0` 返回成长值 `+2`，重复返回 `-10000/-10135` 自动幂等识别），附带只读查询成长基础信息。 |
| `pet` | P2 | 🐾 萌宠与花藤任务 | `pet_qzone.py` (`PetTask`) | **Q 崽部分（实测可用）**：`ti.qq.com/qbox/trpc/{GetUserInfo,GetSignInPage,SignIn,GetTaskList,AwardTask,Interact}`，实测签到领口粮、自动领任务口粮（如 `+60`）与每日互动均返回 `errcode=0`。<br>**花藤部分（平台已下架，诚实标记）**：见下表说明。 |

### 2. 存在官方平台限制或需用户显式前置配置的任务（5 项 + 花藤子项）

| `key` | 阶段 | 名称 | 限制/前置条件说明（实测核验） |
|---|---|---|---|
| `qzone_browse` | P2 | 👀 浏览动态与盲盒 | 已实现 Edge CDP 移动端 `h5.qzone.qq.com/mqzone/index` 与 PC 空间滚动浏览（目标 `>= 10` 条）。**平台限制**：实测腾讯等级 `task_id="36"`（浏览十条空间好友动态）及 `task_id="34"`（`h5.tu.qq.com` AI 盲盒签并发布至空间）均强依赖手 Q 原生上报/JSBridge 分享卡片，模块如实标注限制而不伪造加速结果。 |
| `tencent_video` | P2 | 🎬 腾讯视频会员打卡 | 已打通 `graph` OAuth（`client_id="101483052"`）换取 `.video.qq.com` 会话并查询 `payvip` / V 力值，对接现行官方 tRPC 接口 `TaskSystem/CheckIn`（旧版 `hierarchical_task_system` 已被服务端下线返回 `ret=-10`）。**平台限制**：若账号未绑定手机号或触发风控，服务端返回 `ret=-110009`，本任务如实返回 `failed` 与服务端提示，绝不伪造成功或毒化幂等。 |
| `pet`（花藤子项） | P2 | 🐾 QQ 空间花藤 | 腾讯官方已下架 `h5.qzone.qq.com/flower/index`（页面提示“该应用已下架”）。任务仅对仍响应的只读接口（`fcg_get_user_flowerinfo` / `fg_get_giftpkg`）做状态刷新；当 `iFlowerID == 0` 或返回 `-26000` 时如实标记 `app_offline_or_no_flower`，绝不伪造浇水/施肥成功。 |
| `qun_checkin` | P2 | 💬 群消息打卡 | **群打卡 Web 停服，已升级为白名单群发自定义消息**：旧版 `qun.qq.com` H5 打卡与 `qiandao/sign/{list,publish}` 接口已被官方停服或返回 `retcode=2`。现改为仅向 `qun_checkin_groups` 白名单群发送自定义消息（`qun_checkin_message`，默认 `"每日打卡"`，支持 `{date}` 占位符，默认白名单为空防误发工作群）。**双通道发送**：若配置了 `onebot_http_url` 则优先走 OneBot v11 HTTP `POST /send_group_msg`（支持 `--onebot-token` 且严格脱敏）；未配置则回退本机 Windows QQ 桌面端 UIA（发送前严格校验可交互控件，未启用 `--force-renderer-accessibility` 时明确报错中止，绝不盲敲回车）。 |
| `bodian` | P2 | 🎵 波点音乐 | 属于酷我体系（`bd-api.kuwo.cn`），不共享本机 QQ `430x` 快速登录。需用户在 GUI 弹窗扫码（`BodianAuthClient.create_qr_code` / `poll_qr_status`）或在配置中填写 `bodian_uid` + `bodian_token`；未登录时优雅返回 `skipped`。 |
| `add_friend` | P2 | 🤖 官方机器人加删 | **默认从官方 QQ 机器人筛选名单自动添加，并在添加后自动删除本次新增机器人**：<br>1. **内置筛选名单**（`OFFICIAL_QQ_BOTS`，共 12 个已验证官方/公开机器人，如 `Q群管家`、`小冰` 等），默认自动跳过已有好友与当日已处理目标；亦可在 `add_friend_whitelist` 中手动填写本人小号或公开机器人号。<br>2. **双通道执行**：默认走本机 Windows QQ 桌面端（`add_friend_channel="desktop"`，规避 Web 端 `friend_addfriend.cgi` 的 `-99997/-5011` 网页策略拦截）；支持切换 `web` 通道。<br>3. **删除好友双安全锁**：`add_friend_auto_delete_bot=True` 默认开启，但 `delete_bot_friend_http()`（调用官方 `friend_delete_qqfriend.cgi`）强制要求 **目标属于官方机器人号段 AND 目标属于本次新增集合** 才允许删除，绝不删除真人好友或原本就存在的好友/机器人。单日硬上限 `[1, 3]`，桌面无障碍树未就绪时中止且不毒化当日幂等。 |

### 3. 仍需移动端且纯 PC 无协议接口的只读受限卡片（1 项：`miniapp`；`card_like` 与 `friend_fire` 已通过 NapCat 解锁）

在 `qqdaily/tasks/placeholders.py` 中注册为 `implemented=False` 的只读卡片（GUI 置灰禁用，CLI `tasks` 明确归入 `[受限只读项]`），经本机只读抓包确认原因如下：

1. **`card_like`（👍 好友名片赞/回赞）**：实测 `club.vip.qq.com/visitor/index`、`ti.qq.com/hybrid-h5/api/json/profile/getLikeList` 返回 `404`，`ti.qq.com/like/index.html` 返回公益 404，`h5.vip.qq.com/p/mc/card/index` 仅跳转名片装扮商城。资料卡点赞/回赞仅限手Q/PC 客户端原生私有协议（`OidbSvc 0x7e5` / `VisitorSvc.ReqFavorite`），无官方 Web Cookie 写入接口。
2. **`friend_fire`（🔥 好友续火）**：实测旧版网页 QQ（`web2.qq.com` / `d1.web2.qq.com`）已彻底停服超时，`w.qq.com` 仅保留静态壳页（SmartQQ 已于 2019 年停止服务）。好友发消息仅存在于客户端原生加密长连接协议（NTQQ / 手Q），无法在纯 Web/Edge 环境下调用。
3. **`miniapp`（🎮 QQ小程序任务）**：实测 QQ 等级任务 `taskId="35"`（经典农场小游戏）跳转 `spk.qq.com` 在外部浏览器直接 302 至 `/sorry` 错误页，`m.q.qq.com` 提示“当前APP不支持打开QQ小程序”，`q.qq.com` 仅为开发者平台。QQ 小程序强依赖手Q原生 MiniApp 容器与客户端票据（`mqqapi://miniapp/...`），桌面 Edge 浏览器无法运行或上报进度。

---

## 三、快速上手与 CLI / GUI 使用指南

### 环境要求
- Windows + Python 3.14（`py -3.14`）
- 依赖包：`requests`、`websocket-client`、`tkinter`（内置）
- 本机安装 Microsoft Edge 且 QQ 客户端处于登录运行状态

### 1. CLI 命令行用法（PowerShell）

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:PYTHONPATH='D:\NPD服务器数据\QQDailyTool'

# 1. 运行全量离线单元测试（零网络、零写工作区 data/）
py -3.14 -X utf8 -m unittest discover -s tests -v

# 2. 扫描本机已登录 QQ 账号
py -3.14 -X utf8 -m qqdaily.cli scan

# 3. 列出全部 19 项任务（16 项可用 + 3 项受限只读项）
py -3.14 -X utf8 -m qqdaily.cli tasks

# 4. 实时查询 QQ 等级、排名、距升级天数与全部每日加速任务进度
py -3.14 -X utf8 -m qqdaily.cli level
py -3.14 -X utf8 -m qqdaily.cli level --uin <uin>

# 5. 查看今日全部 P0/P1/P2 任务状态与最近脱敏历史
py -3.14 -X utf8 -m qqdaily.cli status
py -3.14 -X utf8 -m qqdaily.cli status --uin <uin>

# 6. 预演执行（Dry-Run，不产生真实写入）
py -3.14 -X utf8 -m qqdaily.cli run --tasks checkin,ti_signin,publish,like,music --dry-run
py -3.14 -X utf8 -m qqdaily.cli run --all --dry-run

# 7. 执行日常任务及常用安全覆盖参数
py -3.14 -X utf8 -m qqdaily.cli run --tasks checkin,ti_signin,publish,like,music,welfare,vip_signin,yellow_diamond,pet
py -3.14 -X utf8 -m qqdaily.cli run --tasks qzone_visit --visit-targets <friend_uin1>,<friend_uin2> --max-visits 3
py -3.14 -X utf8 -m qqdaily.cli run --tasks qun_checkin --qun-groups <group_id1> --qun-message "每日打卡 {date}" --dry-run
py -3.14 -X utf8 -m qqdaily.cli run --tasks add_friend --dry-run
# 若需指定 OneBot HTTP 发群消息 / 关闭默认官方机器人或添加后自动删除：
py -3.14 -X utf8 -m qqdaily.cli run --tasks qun_checkin --qun-groups <group_id1> --onebot-url http://127.0.0.1:3000 --dry-run
py -3.14 -X utf8 -m qqdaily.cli run --tasks add_friend --no-official-bots --no-auto-delete-bot --whitelist <alt_or_bot_uin> --dry-run
# 显式开启 QQ 音乐金币自动兑换 0.5 天 QQ 等级加速（不传此开关默认严格关闭）
py -3.14 -X utf8 -m qqdaily.cli run --tasks music --auto-exchange-level

# 8. 清理指定或最近一条未删除的测试说说
py -3.14 -X utf8 -m qqdaily.cli delete-post --match-text "测试文案"

# 9. 本地 OneBot / NapCatQQ 一键启动 / 构建 / 导入 / 自动获取群列表 / 检测
py -3.14 -X utf8 -m qqdaily.cli onebot status
py -3.14 -X utf8 -m qqdaily.cli onebot fetch
py -3.14 -X utf8 -m qqdaily.cli onebot serve --port 3000
py -3.14 -X utf8 -m qqdaily.cli onebot setup --engine napcat --port 3000 --webui-port 6099
py -3.14 -X utf8 -m qqdaily.cli onebot setup --engine napcat --import-dir D:\path\to\NapCat --port 3000 --webui-port 6099
py -3.14 -X utf8 -m qqdaily.cli onebot launch --engine napcat
py -3.14 -X utf8 -m qqdaily.cli run --tasks card_like,friend_fire --onebot-url http://127.0.0.1:3000 --fire-targets <friend_uin> --dry-run
```

### 2. 桌面 GUI 使用指南

启动桌面应用：

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:PYTHONPATH='D:\NPD服务器数据\QQDailyTool'
py -3.14 -X utf8 -m qqdaily
```

GUI 采用现代双栏工作台布局（`1120x760`，支持 Windows 高 DPI 缩放与 `clam` 扁平样式，根目录提供 [一键启动.bat](file:///D:/NPD服务器数据/QQDailyTool/一键启动.bat)）：
1. **左侧深色导航栏**：展示品牌标识、三大视图切换（「任务工作台」「参数与定时」「运行日志」带动态行数徽章）及底部安全守则与今日拓展进度卡。
2. **顶部账号与等级栏**：状态连接胶囊、**OneBot 实时状态胶囊**（点击可管理内嵌/外置引擎）、本机 QQ 下拉选择、`扫描本机 QQ`、**`查询QQ等级与加速`** 与 **`获取OneBot/群`** 一键同步按钮。
3. **视图 1「任务工作台」**：
   - 顶部仪表概览卡：展示实时 QQ 等级加速摘要、今日任务汇总与醒目 `▶ 执行选中任务` / `■ 停止` / `Dry-Run` 控制；
   - 分类筛选胶囊（「全部任务」「空间与日签」「会员与福利」「音乐与互动」「受限只读」）与快捷勾选栏；
   - 可滚轮滚动的 **19 卡片 3 列现代网格**（18 项可用任务带阶段与状态彩色竖条；1 项受限卡片 `miniapp` 置灰不可选）+ 底部实时动态条。
4. **视图 2「参数与定时」**（`ttk.Notebook` 三选项卡）：
   - **选项卡 1「常用与空间」**：说说随机文案、可见范围（默认「仅自己可见（推荐默认）」）、清理今日测试说说按钮、点赞上限、无头模式、忽略今日幂等、每日定时（`root.after` 非阻塞调度）与保存设置。
   - **选项卡 2「互访/群/加好友/NapCat」**：空间互访白名单与上限、白名单群与**`一键获取群列表`**多选弹窗、**优先使用 NapCat 原生静音群打卡（失败回退群消息）**、自定义打卡消息（支持 `{date}`）、**好友名片赞/自动回赞与白名单好友续火（支持从 OneBot 好友列表点选）**、OneBot v11 HTTP 地址与掩码 Token、`检测连通` 与 **`本地 OneBot`** 一键构建/导入 NapCat 弹窗、`自动从官方QQ机器人筛选添加` 与 `添加后自动删除本次新增机器人` 开关、手动补充白名单、单日上限（硬封顶 1~3）与桌面无障碍模式提示。
   - **选项卡 3「音乐与波点」**：QQ 音乐自动兑换 0.5 天等级加速复选框（默认关闭）、波点音乐 `UID`、掩码 `Token`（`show="*"`）及 **`波点扫码登录`** 弹窗（后台生成扫码链接并轮询确认，安全落盘且日志零明文泄露）。
5. **视图 3「运行日志」**：深色代码终端风脱敏日志视图（按成功/跳过/失败着色），支持一键复制与清空；任务执行前仍保留二次确认弹窗。

### 3. 程序内嵌 OneBot 与「登录后一键获取」（最简推荐流程）

1. **开机/打开程序即自动内嵌运行 OneBot**：
   - 打开 [一键启动.bat](file:///D:/NPD服务器数据/QQDailyTool/一键启动.bat) 进入主界面后（默认开启 `onebot_auto_embed=True`），程序会自动探测本机是否已有外置 OneBot 运行；若没有，则**自动在后台嵌入启动内置 OneBot 服务**，顶部状态胶囊显示为 `OneBot 已嵌入`。
   - 关闭主界面窗口时会自动清理内嵌服务，无需另开黑框终端。
2. **登录 QQ 后点击「获取OneBot/群」一步到位**：
   - 保持本机 QQ 已登录（或外置 OneBot 扫码登录后），直接点击主界面右上角绿色的 **`获取OneBot/群`**（或「选项卡 2 -> **`一键获取群列表`**」）。
   - 工具会自动完成：**连接/绑定当前 QQ 账号 → 写入并保存 OneBot 地址与鉴权 → 拉取你的 QQ 群列表 → 弹出可搜索的多选群列表弹窗**；勾好要打卡的小群点「确认填入并保存」即可直接开始群消息打卡！
3. **推荐外置独立协议端 `NapCatQQ v4.18.42`（及 `LuckyLilliaBot` / `Lagrange.OneBot`）**：
   - 若需要完整支持 **群原生静音打卡 `set_group_sign`、好友名片赞/回赞 `card_like`、好友续火/戳一戳 `friend_fire` 与静默 `delete_friend`**，可双击 [一键启动OneBot.bat](file:///D:/NPD服务器数据/QQDailyTool/一键启动OneBot.bat) 选择 `[2] NapCatQQ v4.18.42` 或在 GUI「`本地 OneBot`」弹窗选择 `NapCatQQ` 一键下载构建（或导入本机已有 NapCat 目录），工具会自动生成 `onebot11.json` (HTTP `3000`) 与 `webui.json` (`6099`) 并安装至纯英文路径 `%LOCALAPPDATA%\QQDailyTool\onebot\napcat`。启动扫码后，同样直接点击 GUI 右上角 **`获取OneBot/群`**，程序会自动优先发现 NapCat 并同步端口、Token 与群列表。

### 4. 桌面 QQ 自动化前置条件（`qun_checkin` 桌面回退 & `add_friend` 桌面通道）

- **OneBot v11 HTTP 通道（最稳定，推荐用于 `qun_checkin`）**：若本机或局域网运行了兼容 OneBot v11 的服务（如 NapCat / Lagrange / LLOneBot），只需在 GUI「选项卡 2」或 CLI `--onebot-url` 填入 HTTP 地址（如 `http://127.0.0.1:3000`，可选 `--onebot-token`），即可静默直连发群消息，无需抢占键盘焦点。
- **本机 Windows QQNT 桌面通道**：QQ 9.9+（Electron 架构）默认关闭渲染进程无障碍树；当本工具检测到主窗口无可交互 UIA 控件时，会**主动报错中止并拒绝盲敲键盘**。如需使用桌面端自动发群消息或加机器人好友，请先彻底退出当前 QQ 后，通过带 `--force-renderer-accessibility` 参数的快捷方式重启 QQ：
  ```cmd
  "D:\soft\QQNT\QQ.exe" --force-renderer-accessibility
  ```
  执行期间请勿拖动鼠标或切换窗口，确保安全完成。

---

## 四、关键技术坑点与安全红线总结

1. **`g_tk` 初始种子必须为 `5381`**：原 `h = 0` 会导致 `checkinv2`、发/删说说、点赞及 `ti.qq.com` 多个接口返回 403/500；统一改为腾讯标准 `5381` 后全线恢复正常。
2. **绕过本机代理与假 IP DNS 劫持**：`QuickLogin._local_get()` 直连 `https://127.0.0.1:<port>` 并显式设置 `Host: localhost.ptlogin2.qq.com:<port>` 与 `proxies={"http": None, "https": None}`，避免 TUN/代理导致 `4300-4309` 端口超时。
3. **QQ 音乐金币中心 `retCode=100002` 根因与解决**：PC Web 参数 `ct=24` 会触发 `ActCenterSignNewSvr` 返回 `100002`；经移动模拟抓包确认使用 `ct=23, platform="h5", needNewCode=1, mesh_devops="DevopsBase"` 及真实活动 ID（签到 `ActID="Z25hHGi", ScenesID="2"`、任务 `actID="Z1NRf2o"`）即可在纯 HTTP 下稳定执行签到与签到领奖。
4. **Edge CDP 事件竞态防护**：调用 `eval_js()` 点击按钮期间到达的网络事件会缓存在 `browser.events` 中，等待网络响应时必须先扫描 `browser.events` 并精确过滤写入 URL（避免误匹配初加载只读查询接口）。
5. **失败绝不毒化按日幂等**：所有任务均仅在服务端明确返回成功（如 `signed_today=True`、`retcode==0`、实际访问成功）时写入当日幂等记录；网络失败、风控拦截或只读查询绝不写入已完成标记。
6. **严守隐私与脱敏底线**：
   - `AppStore` 的 `append_history()`、`record_task_done()`、CLI `status`/`level` 及 GUI 日志均对 `musickey`、`refresh_key`、`bodian_token`、`token`、`skey`、`p_skey`、`cookies`、`sign` 等敏感字段做彻底过滤或掩码；
   - 异常文本（如带 query `token=`/`sign=` 的网络异常）在抛出前即完成正则脱敏，确保绝不向日志、界面或历史记录泄露明文凭证；
   - 每次浏览器任务结束均在 `finally` / `with` 中关闭 Edge 进程并清理 `%TEMP%\qqdaily-edge-*` 临时目录。
