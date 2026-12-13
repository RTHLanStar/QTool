# QTool (QQDailyTool)

> Windows 本地 QQ 日常任务助手与 OneBot / NapCat 群社交工具箱（独立自用版）

[![License: Non-Commercial](https://img.shields.io/badge/License-Non--Commercial%20Self--Use-red.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20(3.14%20Recommended)-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)]()

> [!IMPORTANT]
> **许可声明**：本项目采用 **[禁止商用・仅限个人自用许可协议](./LICENSE)**。  
> **仅限个人学习、研究与个人账号日常自用，严禁任何形式的商业用途、收费分发、倒卖或用于商业营销/代挂服务。**

---

## 功能特性

### 1. 🎯 日常任务工作台（GUI + CLI）
- **本机快速登录与扫码**：支持复用本机已登录 QQ 客户端快速登录态及扫码登录，支持多账号切换。
- **空间与等级加速**：QQ 空间签到、日签卡打卡、私密说说发布与清理、动态点赞、空间互访、浏览、QQ 等级与每日加速进度实时查询。
- **音乐与会员福利**：QQ 音乐金币中心、波点音乐独立凭据打卡、会员福利社、VIP/超级会员/黄钻/腾讯视频日签等。
- **OneBot / NapCat 社交任务**：好友名片赞与自动回赞、好友续火/戳一戳、白名单群打卡、白名单加好友与官方机器人清理。
- **本地 OneBot 管理**：支持内置零下载 HTTP 桥接服务，以及一键部署/接管 NapCatQQ、LLOneBot、Lagrange。

### 2. 🧰 群与社交工具箱（独立 GUI 页面，基于 OneBot / NapCat）
- **🏷️ 批量改群昵称**：
  - 跨多个群批量修改自己当前的群名片；
  - 支持 **统一设置 / 变量模板（`{old_card}`、`{group_name}`、`{nickname}`、`{date}`）/ 查找替换（含正则）/ 清空恢复默认 / 表格内双击单行覆写**；
  - 实时预览修改前后对比、UTF-8 60 字节超限高亮告警、自动跳过未变化项、关键词/名片状态筛选、导入「群打卡白名单」、批量粘贴群号；
  - 支持 **Dry-Run 预演**、防风控随机间隔与分批冷却、**一键仅重试失败项**，以及 **修改前自动备份 & 一键回滚**。
- **📝 批量改好友备注**：
  - 复用同套规则引擎与实时预览（支持 `{old_remark}`、`{nickname}`、`{user_id}`、`{date}`），支持清空、查找替换、逐行覆写、失败重试与**修改前自动备份回滚**。
- **📤 群与好友数据导出（纯只读）**：
  - 一键导出「全部群列表（可选同步读取当前账号在各群的名片与角色）」、「全部好友列表」、「指定群全部成员名单（含群名片、角色、头衔、等级、加群与最后发言时间）」；
  - 支持导出 **CSV（UTF-8 BOM，Windows Excel 直接打开中文不乱码）** 与 **JSON**。
- **🚪 批量退群助手（严格防误退）**：
  - 永久禁止解散群（代码层强制 `is_dismiss=False`）；
  - 自动锁定并跳过「我是群主」的群；
  - 默认自动排除「群打卡白名单」中的群；
  - 执行前强制二次确认（列出待退群明细并校验输入群数或 `CONFIRM`），支持 Dry-Run 与保守间隔控制。
- **🟢 QQ 在线状态快捷切换**：
  - 一键切换 6 种基础状态（在线、Q我吧、离开、忙碌、请勿打扰、隐身）与 10 种趣味扩展状态（学习中、游戏中、摸鱼中、睡觉中、听歌中、工作中、干饭中、赶路中、信号弱、电池电量滑块），并支持自定义状态码。

---

## 安全与隐私设计

- **纯本地运行**：所有配置、状态与快照备份均保存在本地 `data/` 目录（已被 `.gitignore` 排除，不会提交到仓库）。
- **凭证严格脱敏**：日志文件、执行历史、OneBot 错误输出均自动剥离 `token`、`skey`、`p_skey`、`clientkey` 等敏感字段。
- **默认保守防风控**：支持 Dry-Run 预演、项间随机延迟、分批冷却、修改前自动快照回滚，所有群发/点赞/退群操作均遵循白名单或显式勾选。

---

## 快速开始

### 环境要求
- Windows 10 / 11
- Python 3.11+（推荐 **Python 3.14**，需包含标准库 `tkinter`）
- 依赖包：`requests`、`websocket-client`
- 如需使用工具箱全部能力（改群名片、改好友备注、成员导出、退群、在线状态、名片赞/续火），建议启用本地 **NapCatQQ / OneBot v11** 服务。

### 安装与启动

```powershell
# 1. 安装依赖
pip install requests websocket-client

# 2. 启动桌面界面（或直接双击根目录「一键启动.bat」）
python -X utf8 -m qqdaily
```

> 本地 OneBot 快速配置可双击根目录 `一键启动OneBot.bat`，或在软件「参数与定时 -> 本地 OneBot」中一键构建/接入。

### 常用 CLI 命令（日常任务）

```powershell
# 扫描本机已登录 QQ 账号
python -X utf8 -m qqdaily.cli scan

# 列出全部已注册任务
python -X utf8 -m qqdaily.cli tasks

# 预演执行指定任务
python -X utf8 -m qqdaily.cli run --tasks checkin,ti_signin --dry-run

# 查看今日任务状态
python -X utf8 -m qqdaily.cli status
```

---

## 目录结构

```text
QTool/
├─ LICENSE                  # 禁止商用・仅限个人自用许可协议
├─ README.md                # 项目说明文档
├─ DELIVERY.md              # 工程交付与详细模块说明
├─ 一键启动.bat             # Windows 一键启动桌面端脚本
├─ 一键启动OneBot.bat       # 本地 OneBot 一键部署与启动脚本
├─ qqdaily/
│  ├─ gui.py                # 主界面框架（双栏导航、任务工作台、设置与日志）
│  ├─ toolbox_ui.py         # 「群与社交工具箱」5 标签页 Tkinter UI
│  ├─ toolbox.py            # 工具箱核心业务层（规则引擎、批量执行、回滚、导出）
│  ├─ desktop_qq.py         # OneBot v11 / NapCat HTTP 协议封装与 UIA 通道
│  ├─ onebot_local.py       # 本地 OneBot 引擎管理与内置桥接服务
│  ├─ store.py              # 本地配置、按日状态与工具箱快照备份原子存储
│  ├─ runner.py             # 日常任务编排器
│  ├─ auth.py / sites.py    # 本机快速登录与域名站点配置
│  ├─ cli.py                # 命令行入口
│  └─ tasks/                # 各日常任务实现
└─ tests/                   # 离线单元测试
```

---

## 免责声明与许可证

- 本项目仅供个人学习、技术研究与个人日常自用，请遵守相关平台服务协议及所在地区法律法规，勿用于任何骚扰、刷量或违规用途。
- **许可证**：[禁止商用・仅限个人自用许可协议 (LICENSE)](./LICENSE) — **严禁用于任何商业用途**。
