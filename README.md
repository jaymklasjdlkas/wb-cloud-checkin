# WorkBuddy 云端签到机器人

WorkBuddy「Buddy 加油站」云端自动任务脚本：**每日签到 + 派猫猫旅行 + 自动领取奖励**。
支持多账号、定时执行、失败自动重试、运行日志与状态上报、异常明确提示。
纯 Python 标准库，**零第三方依赖**，Python ≥ 3.8 即可运行。

> 本项目与「WorkBuddy签到助手」技能（totorosir）使用同一组官方接口，
> 采用其**通道 C（长效令牌自续期）**语义，专为云端无人值守场景设计：
> 不依赖客户端运行、不依赖本机登录态、不模拟 UI 点击。

---

## 一、目标应用与原理

| 项 | 说明 |
|---|---|
| 目标应用 | WorkBuddy 桌面客户端的「**Buddy 加油站**」（网页版无签到入口，本脚本直接调用官方接口） |
| 任务 1 · 每日签到 | 每日 +100 积分；脚本先查状态，已签自动跳过（幂等，绝不重复领取） |
| 任务 2 · 派猫猫旅行 | 派遣 Buddy（咖啡馆/商场店铺/健身房/古镇客栈，收益相同）→ 到达后领取 5-10 积分 → 再派遣。**先领后派**，遵守服务端每日派遣上限 |
| 鉴权方式 | **长效令牌（refresh token）** → 官方插件网关 `copilot.tencent.com/v2/plugin/auth/token/refresh` 换取接口令牌；轮换出的新令牌自动回写本地 `state/rt_store.json` 实现自续 |
| 接口域名 | 签到 `https://www.codebuddy.cn/v2/...`；旅行固定 `https://www.workbuddy.cn/activity/...`（不带 `/v2`，用错必 404——脚本已内置正确域名） |

---

## 二、部署平台怎么选

| 平台 | 费用 | 适合人群 | 特点 |
|---|---|---|---|
| **GitHub Actions（推荐）** | 免费 | 不想维护服务器的人 | 零成本、自带定时与日志；需**私有仓库** + Secrets 存令牌；cron 触发可能延迟数分钟 |
| **Docker / docker compose** | 需一台 VPS/NAS | 有服务器、想完全可控 | 常驻容器内置调度（`--loop`），`restart: unless-stopped` 自动拉起；日志落盘 |
| **系统 cron / 计划任务** | 需一台常开机器 | 已有 Linux 服务器或 Windows 机器 | 最轻量：`--once` 模式交给 cron 定时触发 |

> 三种方式用**同一份 config.json**，随时迁移。

---

## 三、准备工作：导出长效令牌（一次性，约 1 分钟）

在**已登录 WorkBuddy 客户端**的电脑上（Windows 可直接用「WorkBuddy签到助手」技能）：

```bash
# 方式 A：本机导出（推荐）
python rt_auth.py --export-rt          # 明文输出到终端，复制保存

# 方式 B：先保存到本机再查看
python rt_auth.py --export-rt --save   # 保存到 ~/.workbuddy/checkin-rt.json
cat ~/.workbuddy/checkin-rt.json       # 取 "rt" 字段值
```

- 长效令牌**等同账号钥匙**：只存私有仓库 / Secrets，勿发公开仓库、勿截图外传；
- 如需撤销，重新登录客户端即可让旧会话过期；
- **多账号**：每个账号在其客户端登录后各自导出一个令牌，在配置里以 `name` 区分。

---

## 四、配置文件

复制 `config.example.json` 为 `config.json`（或 `config/config.json`），核心字段：

| 字段 | 说明 |
|---|---|
| `accounts[].name` | 账号显示名，多账号不可重复 |
| `accounts[].refresh_token` | 上一步导出的长效令牌 |
| `accounts[].enabled` | `false` 跳过该账号 |
| `accounts[].checkin` / `travel` | 分别开关签到 / 旅行任务 |
| `accounts[].location` | 派遣地点 1-4，`null` 随机（四地点收益相同） |
| `schedule.mode` | `external`=由 cron/Actions 触发；`loop`=脚本常驻内置调度 |
| `schedule.run_times` | loop 模式每日执行时刻，默认 `["09:00","14:00","20:00"]`（多点执行可链式领旅行奖励；签到幂等、旅行受每日上限约束，多点执行是安全的） |
| `retry.max_attempts` / `backoff_seconds` | 失败重试次数与退避起点（仅网络/5xx/429 重试） |
| `notify.enabled` + `notify.channels` | 消息推送（钉钉/飞书/企业微信/PushPlus/邮件/Telegram/Bark 等 12 渠道），失败必推；成功推送二选一：`notify_on_success: true` 每次成功都推，`success_notify_on_action: true` 仅本轮有实际动作（签到领取/旅行领奖/派遣）才推。**微信个人号推送用 `wechat` 渠道（PushPlus）**：微信扫码登录 [pushplus.plus](https://www.pushplus.plus) 复制 token，并按站点提示关注其公众号以接收消息 |
| `storage.save_rotated_tokens` | 是否把轮换出的新令牌落盘（Actions 无缓存场景可关，原始令牌实测长期可用） |

环境变量注入（CI 推荐）：`WB_ACCOUNTS_JSON`＝账号数组 JSON，与配置文件按 `name` 合并；
`WB_CONFIG_PATH`＝配置文件路径。

### 常用命令

```bash
python wb_checkin_bot.py                 # 单轮执行（cron / Actions 用）
python wb_checkin_bot.py --check-only    # 只读巡检：验证令牌与接口连通，不领取不派遣
python wb_checkin_bot.py --loop          # 常驻调度（Docker 默认）
python wb_checkin_bot.py --account main  # 只跑某个账号
python wb_checkin_bot.py --no-travel     # 本轮只签到
python wb_checkin_bot.py --self-test     # 离线自检（不联网）
python wb_checkin_bot.py --init-config   # 生成配置模板
```

退出码：`0` 全部成功/跳过；`1` 有账号失败；`2` 配置错误。

---

## 五、部署方式 A：GitHub Actions（推荐）

1. 新建**私有仓库**，把本项目全部文件推上去（`config.json` 已被 `.gitignore` 排除）；
2. 仓库 **Settings → Secrets and variables → Actions**，二选一：
   - `WB_CONFIG`：整个 `config.json` 的内容（推荐，可含推送配置）；
   - `WB_ACCOUNTS_JSON`：`[{"name":"main","refresh_token":"eyJ..."}]`；
3. 工作流 `.github/workflows/checkin.yml` 已内置每日 **北京时间 09:15 / 14:15 / 20:15** 三次执行；
   可在 Actions 页面 **Run workflow** 手动触发验证；
4. 令牌轮换库通过 Actions Cache 尽力持久化；缓存被回收时自动回退原始令牌，不影响签到。

> 提醒：仓库 60 天无任何活动会暂停 schedule；保持私有仓库定期有提交即可。

## 六、部署方式 B：Docker（VPS / NAS）

```bash
mkdir config && cp config.example.json config/config.json   # 填入令牌
docker compose up -d
docker compose logs -f      # 观察首轮调度
```

容器以 `--loop` 常驻，按 `schedule.run_times`（容器时区 `TZ=Asia/Shanghai`）自动执行；
`state/`、`logs/` 挂载持久化，`restart: unless-stopped` 保证开机自启与异常拉起。

## 七、部署方式 C：系统 cron / Windows 计划任务

```bash
# Linux crontab：每天 09:10 执行（签到幂等，旅行受每日上限约束，多加几行也可）
10 9 * * * cd /opt/wb-cloud-checkin && /usr/bin/python3 wb_checkin_bot.py >> logs/cron.out 2>&1
```

Windows：任务计划程序 → 每天固定时间 → 程序 `python`，参数 `wb_checkin_bot.py`，
起始位置填项目目录。

---

## 八、运行日志与状态上报

| 位置 | 内容 |
|---|---|
| `logs/checkin_YYYYMMDD.log` | 按天滚动日志，自动清理 `log_keep_days` 天前的旧日志 |
| stdout（末尾 JSON） | 整轮机器可读汇总，便于 CI / 上游系统消费 |
| `state/last_run.json` | 最近一轮完整结果（overall / 每账号明细） |
| `state/history.jsonl` | 历史追加，超 `history_max_bytes` 自动轮转为 `.old` |
| 消息推送 | 失败必推、成功可选（12 渠道，凭据只存本地） |

每账号结果状态：`ok` / `partial`（仅旅行异常）/ `failed`（鉴权或签到失败）/
`disabled` / `config_error`。

## 九、异常提示与排错对照

| 现象（脚本提示） | 含义 | 处置 |
|---|---|---|
| `长效令牌刷新失败 code=...（长效令牌已失效…请重新导出）` | 服务端会话过期，令牌失效 | 在已登录客户端的电脑重新 `rt_auth.py --export-rt`，更新配置 |
| `接口返回 401 未授权` | 接口令牌无效 | 刷新刚成功仍 401 → 稍后重试；持续出现 → 重新导出令牌 |
| `疑似触发安全验证/风控（HTTP 403）` | 出口 IP/环境被风控（等同"验证码"类拦截） | 本机客户端登录并手动完成一次签到；更换云服务器地区 |
| `该账号尚未激活派猫猫旅行` | 账号没在客户端玩过旅行 | 在客户端 Buddy 加油站手动派遣一次即可 |
| `今日派遣次数已用完` | 服务端每日限额 | 正常现象，次日自动恢复，脚本不会多发请求 |
| `今日已签到（幂等跳过）` | code 10001 | 正常，非错误 |
| `网络请求失败…已重试 N 次` | 云端网络抖动 | 检查出口网络/DNS；重试参数可在 `retry` 调大 |
| `旅行接口不可用（已降级）` | 旅行只读接口异常 | 自动降级，不影响签到结论 |
| 旅行接口 404 | 域名/路径错误 | 本脚本已内置正确域名（workbuddy.cn、无 `/v2`），无需修改 |

## 十、安全须知

- 长效令牌＝账号钥匙：仅放 **Secrets / 私有 config.json**；本项目 `.gitignore` 已排除 `config.json`、`state/`、`logs/`；
- 所有输出（日志/JSON/推送）**不含令牌明文**，仅脱敏（`abcdef...6789`）；`state/rt_store.json` 在 POSIX 下设 0600 权限；
- 轮换语义：每次刷新返回新令牌，**旧令牌不会立即失效**——这既是容错兜底，也意味着泄露的旧令牌在会话过期前持续可用，务必妥善保管；
- 脚本仅访问 WorkBuddy 官方域（`workbuddy.cn` / `codebuddy.cn` / `copilot.tencent.com` 插件网关）与你自己配置的推送渠道，无任何第三方上报；请遵守 WorkBuddy 服务条款，仅用于个人账号日常任务。
