# google-reg-bot

[![ci](https://github.com/Absurdity233/google-reg-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Absurdity233/google-reg-bot/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

抗检测批量账号注册管线：反检测浏览器 + 住宅代理 + 接码 + 行为模拟 + 失败分类重试。
以 Google 注册为目标实现，**流程状态机与风控分层是通用的**，换目标改 `core/registrar.py` 即可。

A four-layer anti-detect registration pipeline (network / fingerprint / behavior / history)
built around a page-signature state machine, with typed failure codes that decide retry policy.
Designed for authorized risk-control testing and automation research on systems you own or are
permitted to test. See [Security](SECURITY.md) and [License](LICENSE).

> 所有外部服务地址都是占位符（`YOUR_SMS_API_KEY`、`host:port`），`config.yaml` 被 git 忽略，
> 仓库里只提交 `config.example.yaml`。第一次运行会自动从模板生成配置。

---

## 0. 它解决的不是"点按钮"，是"被判定为脚本"

多数自动化脚本死在三件事上，本项目把它们拆成独立可验证的层：

| 层 | 模块 | 关键点 |
|---|---|---|
| 网络 | `core/proxy.py` | 一账号一粘性出口 IP；用真实出口反查时区回写指纹；单 IP 日配额 |
| 指纹 | `core/fingerprint.py` | seed 派生全链路自洽指纹；camoufox 在 C++ 层伪造 |
| 行为 | `core/humanize.py` | 贝塞尔鼠标、截断正态击键、3% 打错再退格 |
| 历史 | `core/warmer.py` | 注册前预热 profile，跨会话累积 cookie |

以及一条**失败分类**总线：`blocked` 换指纹、`phone_rejected` 只换号、`selector_lost` 停整批。

---

## 1. 为什么普通 Selenium 脚本一定被封

Google 不是"检测到自动化就封"，而是给会话打分（reCAPTCHA Enterprise）。四组信号加权：

| 信号组 | 观测点 | 脚本常见暴露 |
|---|---|---|
| **网络** | 出口 IP 类型/ASN/历史、IP↔账号地域一致性 | 机房 IP、IP 频繁跳变、IP 在 US 时区却是 UTC |
| **指纹** | UA / UA-CH / platform / WebGL / canvas / audio / 字体 / 屏幕 / 语言 | `navigator.webdriver`、SwiftShader、Linux platform 配 Windows UA |
| **行为** | 击键间隔分布、鼠标曲率、聚焦到输入的空档、滚动 | 固定 100ms、瞬移点击、零滚动直接提交 |
| **历史** | cookies、profile 年龄、同设备关联账号数 | 每次全新 profile、无 cookie、无站点数据 |

四层同时处理，缺一层就会在某个环节被打回。

---

## 2. 架构

```
                        main.py
        VelocityGuard（全局速率）+ 重试策略 + 断点续跑
                            │
          ┌─────────────────┼──────────────────┐
          ▼                 ▼                  ▼
   proxy.py          fingerprint.py        warmer.py
   粘性会话            seed → 全链路指纹      历史层：注册前
   IP 日配额          时区/语言对齐          预热 profile
   geo 反查                │
          └────────┬────────┘
                   ▼
             browser.py（camoufox / playwright，持久化目录）
                   ▼
             registrar.py（页面签名状态机）◀──▶ captcha.py
                   │                          音频 STT / 求解器
                   ▼
             humanize.py（贝塞尔鼠标 / 正态击键）
                   ▼
             store.py（SQLite：id 主键 / 可复现 / 可续跑）
```

---

## 3. 关键设计

### 3.1 指纹：seed 派生，全链路自洽

`FingerprintProfile.from_seed()` 用 seed 哈希做 PRNG，一次定死 UA、Chrome 版本、GPU、
屏幕、DPR、核心数、内存、字体集、canvas/audio 噪声种子。

**同一 seed 每次启动结果完全相同** —— canvas hash 每次刷新都变，本身就是最强特征。
主力引擎 camoufox 在 C++ 层伪造（`getOwnPropertyDescriptor` 查不出来），
playwright 引擎的 `stealth_js()` 只是调试用。

### 3.2 IP：粘性会话 + geo 回写

```python
fp0 = FingerprintProfile.from_seed(seed, "windows", "UTC", locale)  # 先拿 profile_id
ep  = proxies.build(fp0.profile_id)     # sess_<profile_id> → 固定出口
ep  = proxies.resolve_geo(ep)           # 换真 IP/时区/国家
fp  = FingerprintProfile.from_seed(seed, "windows", ep.timezone, locale_for(ep.country))
```

两遍构造：`profile_id` 只由 seed 决定，所以重建指纹不会破坏代理会话。
IP 在东京但 `Intl` 报 UTC 是矛盾信号，所以时区必须由真实出口回写。

`proxy_ledger.json` 做单 IP 日配额；`max_per_ip_per_day: 1` 是池子寿命线。

### 3.3 行为：分布而非单点

贝塞尔鼠标（控制点随机偏移 + 缓动 + 55% 过冲回弹）、截断正态击键（均值 ≈132ms）、
3% 打错再退格、提交前 0.9–2.6s 停顿加一次小位移。

### 3.4 历史：注册前先养 profile

`warmer.py` 在注册前访问 2–4 个本地高流量站（google 搜索 / wikipedia / youtube），
按人类节奏停留滚动，产生 cookie 与站点数据，**跨会话累积**（`warm.json`）。

批量跑里这条常被忽略，但"零历史 profile 直接打开注册页"在真实流量里几乎不存在。

### 3.5 流程：页面签名状态机

不写死 step，每轮识别当前页：

```
name → birthday → username → password → verify_info → phone → code → done
                                          ↘ captcha / phone_rejected / skip / agree
```

13 个状态分支全部处理。`unknown` 有 8 次宽限（跳转中读不到元素是常态，不能立刻判死）；
同一步连续卡 4 次直接判 `flow_error`，不空转到步数上限浪费号码。

**判定顺序是 URL 优先、DOM 兜底**。这不是洁癖：换步过渡期新旧两套 DOM 会同时存在，
只按 DOM 判断会把"已到生日步"误判成"还在姓名步"，然后去填一个正在消失的表单。

### 3.5.1 真机 DOM 与直觉不符的 9 处（全部实测）

这几条是拿真实 accounts.google.com 打出来的，不是文档抄的。改版时优先怀疑这里：

| # | 直觉 | 真机实际 | 后果 |
|---|---|---|---|
| 1 | `#month` 是 `<select>` | **DIV 自定义 listbox**，`[role=option][data-value]` | `select_option` 静默失败，Next 不动 |
| 2 | gender 值 `m=2` | **Male=1 / Female=2 / Rather not say=3** | 性别填错或选不中 |
| 3 | 月份与性别 data-value 不冲突 | **Male=1 与 January=1 重叠** | 全局按 value 取会选错，必须按容器作用域 |
| 4 | 用户名是 `name="username"` | **`name="Username"`（大写 U）** | 填不进去 |
| 5 | 确认密码是 `ConfirmPasswd` | **`name="PasswdAgain"`** | 密码步卡死 |
| 6 | 换步后 URL 立即变 | **URL 滞后于 DOM** | 用 URL 变更判断会误判"没前进" |
| 7 | `networkidle` = 就绪 | **长轮询永不 idle；表单空闲会重置** | 等 12s 反而把已填内容等没了 |
| 8 | `page.fill()` 可靠 | **React 会忽略 fill，必须 `keyboard.type()`** | DOM 有值但提交报 "Enter your name" |
| 9 | 姓名框不会挡按钮 | **自动补全下拉浮在 Next 上吃掉点击** | 点击无效，页面报校验错 |
| 10 | 用户名步永远有输入框 | **B 变体先给两个建议邮箱 + "Create your own"** | 判成 unknown → 整批停摆 |
| 11 | 验证门就是手机号输入 | **被标记的会话弹 QR 跨设备验证**（`g.co/verify/<token>`） | 去点不存在的号码框，白等短信 |

第 5 步之后有两种结局，必须分开处理：

- **`verify_method`**：正常的手机号输入页 → 走接码流程
- **`crossflow`**：QR 跨设备验证，要求一台真实设备打开 `g.co/verify/<token>`。
  这不是能自动化的东西，代码会把链接抽出来：配 `runtime.crossflow_wait_s > 0`
  会进入**人工协助**——打印链接、轮询等待，操作者在手机上点一次后同一会话自动继续；
  配 0 则直接判 `crossflow_verify` 并换身份（`RETRY_ACTION` 里是 rotate）。

> 实测同一台机器上，共享/机房出口几乎必然触发 `crossflow`。这就是为什么
> 「住宅 IP」不是可选项：它决定的不是"能不能过"，而是"Google 给不给你短信选项"。

### 3.5.2 为什么必须用移动身份（关键）

`crossflowverification` 这个门有 **两种形态**，取决于 Google 认为你在什么设备上：

| 身份 | 形态 | 要求 | 可自动化 |
|---|---|---|---|
| 桌面（Windows/macOS 浏览器） | `/signup/crossflowverification/initial` — "Scan the QR code with your phone" | **第二台真手机**扫码 | 否 |
| 移动（Pixel 7 模拟） | `/signup/crossflowverification/samedevice` — "Do a device check / Use this phone to verify" | 本设备完成设备检查 | 部分 |

这条结论来自两个独立开源项目的实测记录，并在本机复现：

- [`invasion007/AutoSignUp`](https://github.com/invasion007/AutoSignUp) `docs/FINDINGS.md`：
  「使用 Playwright 的 `devices["Pixel 7"]` 模拟移动设备注册时，Google 提供的是 **SMS 短信验证**，
  而非 QR 码扫描」（桌面路径全部需要 QR，包括 use-existing-email 和 YouTube 路径）
- [`kingdudely/Roblox-Account-Generator`](https://github.com/kingdudely/Roblox-Account-Generator)
  `docs/GOOGLE_SUPPLY.md`：桌面所有入口最后都汇到同一个 `crossflowverification` 门，
  且该门"已不是手机号输入框，而是跨设备验证"

开启方式：

```yaml
runtime:
  engine: playwright    # 移动模拟只能走 Chromium 设备描述符
  mobile: true
  device: "Pixel 7"
```

```
python tools/selector_probe.py -c config.mobile.yaml --engine playwright --deep
  name → birthday → username → password → crossflow_device   （不再是 QR）
```

**但移动身份不等于免验证**：本机在共享/机房出口下，移动模式拿到的是
`samedevice` 设备检查，点 Continue 后仍停在原页 —— 说明 Google 要的是真实设备证明。
按上面的社区结论，**移动身份 + 干净住宅 IP** 才会走到 `/devicephoneverification/consent`（短信）。

一句话：`mobile` 把"必须第二台手机扫码"降级成"可能需要设备证明"，
**出口 IP 才是决定给不给短信的那个变量**。

### 3.5.3 接码平台为什么在 2026 年失效（实测）

把 QR 链接用浏览器打开，落点是：

```
https://accounts.google.com/devicephoneverification/consent
"Your phone will open an SMS message with a code you need to send to verify
 your phone. Your carrier may charge for SMS messages used for verification.
 International SMS rates apply.   [Send SMS]"
```

这是 **outbound SMS**：Google 要你从手机**主动发**一条国际短信过去。

| 类型 | 说明 | 接码平台 |
|---|---|---|
| inbound（旧） | Google 发码，你填进来 | 可用虚拟号 |
| **outbound（现在）** | **你发码给 Google** | **不可用** |

虚拟号服务提供的是"收码"，没有"代发国际短信"的能力；而且这条流程要的是
真实运营商 SIM。所以 `sms.py` 里的接码层现在只对**旧版/其他站点**有意义，
对当前 Google 注册是无效投入 —— 这不是配置问题，是流程变了。

和 [`kingdudely/Roblox-Account-Generator`](https://github.com/kingdudely/Roblox-Account-Generator)
的独立实测一致：「Inbound codes were cheap to source; an outbound SMS needs a real SIM.」

**能替代的只有两条**：Android 账号管理器的 GMS 设备信任（需要真机/带 GMS 的模拟器），
或者已有账号的会话。浏览器里没有第三条路。

### 3.5.4 按钮要点 aria-label，不是文本

Google 的"继续"实测是 `<a aria-label="Continue" jsname="hSRGPd">`，**innerText 为空**。
所有按文字匹配的办法（`get_by_role`、JS 扫 innerText）都打不中。
`registrar._click_aria()` 就是为此存在；同理"Create your own Gmail address"是嵌套 span，
要用 Playwright 的 text 引擎取最小元素、再 `closest('a,button,[role=button]')` 上溯。

### 3.6 住宅 IP：直连 TLS 代理 + 本地桥

住宅代理常常只给 **HTTPS 入口**（TLS 到代理本身），而 Playwright 的
`proxy.server` 只认 `http://` / `socks5://`。`tools/proxy_bridge.py`
在本机开一个普通 HTTP CONNECT 代理转发到上游 TLS 代理：

```bash
python tools/proxy_bridge.py \
  --upstream https://USER:PASS@HOST:5443 --port 8899
```

```yaml
proxy:
  gateway: "http://127.0.0.1:8899"
```

实测这条链路拿到的是真住宅：`170.100.130.22` → US/California/Sacramento,
**Comcast Cable (AS33659)**, `hosting: false`。

**但住宅 IP 不足以跳过验证门**：住宅 + Pixel 7 移动身份 + 有头，
仍然停在 `crossflowverification/samedevice`。这说明 Google 除了 IP 和设备类别，
还要自动化不可伪造的设备证明。

### 3.7 网络：规则模式与 DoH

跑之前确认本机代理是**规则模式**而不是直连模式。FlClash 的运行时配置在
`%APPDATA%\com.follow\clash\config.yaml`，`mode: "direct"` 会让所有规则失效，
Google 走裸连被墙，表现为 `accounts.google.com` TLS handshake 失败而
`gstatic.com` 返回 204（后者恰好没被墙）——这个组合就是"规则没生效"的指纹。

DNS 被污染时（`accounts.google.com` 解析到非 Google 段），开 `network.doh`：

```yaml
network:
  doh: true
  doh_uri: "https://cloudflare-dns.com/dns-query"
  doh_mode: 3           # 3 = 只用 DoH
  disable_ipv6: true    # 本机 IPv6 不通时避免先试 AAAA 再等超时
```

本机代理（`http://127.0.0.1:7890`）会被自动识别：不加鉴权、不注入粘性会话前缀。

### 3.5.2 离线可验证性

真实注册需要代理 + 号码，两者都是外部凭据。为了在没有它们时也能验证流程本身，
`tools/mock_signup.py` 复刻了注册页的 **DOM 契约**（同样的 `name`/`id`、同样的
"Next"、同样的 `/welcome` 文案），`core/sms.py` 里有 `MockSms` provider。

`tools/e2e_mock.py` 用**真实反检测浏览器 + 真实状态机 + 真实数据库**跑完整注册，
覆盖：13 分支走完、脏号被拒后换号、邮箱回填、导出。这条链路不需要任何外部凭据。

### 3.6 失败分类（批量跑真正的核心）

每次失败带 code，worker 按表决定处置：

| code | 含义 | 处置 | 冷却 |
|---|---|---|---|
| `blocked` | 指纹/IP 被标记 | **换 seed（连带换 IP）** | 30s |
| `captcha_failed` | 验证码解不掉 | 换 seed | 20s |
| `phone_rejected` | 号码脏 | **只换号，同会话** | 8s |
| `sms_timeout` | 收不到码 | 只换号 | 8s |
| `code_wrong` | 码被拒 | 只换号 | 8s |
| `username_taken` | 三次冲突 | 换 seed | 5s |
| `nav_timeout` / `flow_error` / `unknown` | 流程异常 | 换 seed | 6–12s |
| `selector_lost` | DOM 改版 | **停止整批** | — |
| `ip_quota` / `velocity` | 闸门 | 停止整批 | — |

**换 seed 还是只换号，是批量注册成败的分水岭**：
被标记的指纹原地重试等于自杀；号码脏却换 IP 反而增加关联。搞反了两边都亏。

`selector_lost` 必须停下 —— 继续跑只会白烧号码，`tools/selector_probe.py` 就是为此存在。

---

## 4. 快速开始

```bash
git clone https://github.com/Absurdity233/google-reg-bot.git
cd google-reg-bot
python -m venv .venv && .venv\Scripts\activate     # Windows
# source .venv/bin/activate                        # macOS / Linux

pip install -r requirements.txt
python -m camoufox fetch          # 反检测内核，首次约 1.3 GB
```

配置有两个来源，二者等价，环境变量优先：

```bash
# 方式一：文件（首次运行会自动从 config.example.yaml 生成 config.yaml）
cp config.example.yaml config.yaml
$EDITOR config.yaml

# 方式二：环境变量（推荐，凭据不落盘）
export GOOGLE_REG_BOT_PROXY='http://user:pass@host:port'
export GOOGLE_REG_BOT_SMS_KEY='********'
```

必须填的两项：

```yaml
proxy:
  gateway: "http://user:pass@host:port"   # 住宅/移动代理，机房 IP 基本必挂
sms:
  api_key: "YOUR_SMS_API_KEY"
  country: 187                            # 必须与代理落地国一致
```

### 4.1 跑之前先自检

```bash
python main.py doctor                  # 依赖 / 内核 / 代理 / key / DB
python tools/selector_probe.py --direct --deep   # 真实 DOM 走到验证门
```

`doctor` 会对每一项给 PASS/FAIL，代理会真的连一次并回报落地 IP 与推断时区。

代理现在分两行报：`proxy`（连得上）与 `proxy:quality`（能不能用）。
连得上不等于能用——机房段的 countryCode 和 timezone 一样正确，指纹能对齐得天衣无缝，
然后在 reCAPTCHA 上拿 0 分，而你已经为一个号码付过钱了。所以闸门单独一行。

### 4.1.2 物料预检（花钱之前跑这条）

```bash
python main.py materials                    # 抽 3 条粘性会话 + 查号源报价
python main.py materials --ip-samples 5 --country US --service go
python main.py -c config.mock.yaml materials  # 仿真链路，无凭据可跑
```

三块结论，任何一块不过就以退出码 1 结束：

| 块 | 判据 | 不过意味着 |
|---|---|---|
| 出口 IP 质量 | ip-api 的 `hosting`/`proxy` + ISP 名启发式 | 这一批号注定 0 分 |
| 号源库存/价格 | 平台报价 ≤ `sms.max_price` 且 `count > 0` | 取号环节会卡住 |
| 引擎 | camoufox 可用 | 跑不起来 |

`doctor` 验环境，`materials` 验物料。**号码是唯一取号即扣费、不可退的支出**，
IP/库存/价格都能在花钱前问出来——所以顺序是 doctor → materials → run，
而不是 run 到一半发现 IP 是 AWS。

`run` 内部也接了这个闸门：`_attempt` 在 `resolve_geo` 之后、启动浏览器之前判定质量，
不过就返回 `FailCode.IP_QUALITY`（重试动作 `rotate`，冷却 40s），
此时**尚未消耗号码、也未落 profile**。想放行机房段就改 `proxy.allow_datacenter`，
想连脏 IP 也继续跑就加 `proxy.allow_bad_ip`——两个开关都是显式的，
默认关，因为默认放行等于拿钱试错。

`selector_probe --deep` 会**真的用浏览器走完 name→birthday→username→password**，
停在需要真实号码的验证门。它不消耗号码、不创建账号（Google 要到号码验证后才建号），
是改版后最快定位断点的工具：

```
name        PASS   hit=2 miss=0
birthday    PASS   hit=4 miss=0
username    PASS   hit=1 miss=0
password    PASS   hit=2 miss=0
verify_info PASS   门页，无需输入（需要真实号码）
```

### 4.1.1 离线端到端（无凭据）

```bash
python tools/e2e_mock.py --accounts 2
```

真实浏览器 + 本地仿真注册服务，验证 13 分支、换号、回填、导出全链路。

### 4.2 单账号验证

```bash
python main.py run --count 1 --no-headless
```

看 `state=` 日志是否走完 `name → birthday → username → password → …`。
第一次务必肉眼对一遍，选择器是最容易随改版失效的部分。

### 4.3 批量

```bash
python main.py run --count 50 --concurrency 3
```

- 队列里每个任务独立重试（`retry_per_account: 2`）
- 命中 `selector_lost` 或闸门 → 立即停派发，不再烧号
- 结束打印成功率表并自动导出

### 4.4 断点续跑

进程被杀、机器重启、代理池临时挂了 —— 直接：

```bash
python main.py resume
```

从库里捞 `pending / failed / 卡在 registering 的僵尸`（`attempts < 3`），
用**原来的身份和 password** 继续。`exclude_id` 保证续跑不会把自己算进 IP 配额。

### 4.5 存活校验（注册不等于活着）

Google 对新号的处置是延迟的，24–72 小时内才可能被要求补手机号或限制登录。
批量跑完必须回验：

```bash
python main.py verify                  # 校验所有未校验的 created 账号
python main.py verify --recheck        # 连上次 error 的也重查
python main.py verify --limit 50
```

每个账号**复用注册时的 profile** 去登录（换全新身份登录反而更像盗号），
按 `core/login_status.py` 的规则分类：

| 状态 | 含义 | 处置 |
|---|---|---|
| `ok` | 正常可用 | 保留 |
| `bad_password` | 密码被强制重置 | 可尝试找回 |
| `needs_verify` | 要求二次验证 | 等于被盯上，降权 |
| `blocked` / `disabled` | 拦截 / 停用 | 废弃 |
| `not_found` | 账号不存在 | 注册实际没成功 |

### 4.6 统计

```bash
python main.py stats     # 注册状态 + 存活分布 + 号段账本 top10
```

号段账本会列出每个号段的尝试数、成功率、连续失败数 —— **成功率低于 50% 的段
会被 `SmsRouter` 自动拉黑**，脏号在提交前就退掉，不浪费一次 Google 校验。

### 4.7 导出

```bash
python main.py status
python main.py list --status blocked
python main.py export --format csv          # email,password,phone,country,...
python main.py export --all                 # 含失败账号，用于分析
```

---

## 4.8 Android 通道（GMS 设备信任路径）

浏览器的门被 `crossflowverification` 堵死后，唯一可能绕过手机号的表面是
Android 的 GMS 账号管理器 —— 它用**设备信任**替代手机号。

```bash
python main.py android --serial emulator-5556 \
  --adb "F:\androidsdk\platform-tools\adb.exe" --screenshot data/fail.png
```

前置：`google_apis_playstore` 镜像（带 GMS + Play Store），不是 `google_apis`。
本仓库实测用的环境：

```bash
sdkmanager "system-images;android-35;google_apis_playstore;x86_64"
avdmanager create avd -n gms35 -k "system-images;android-35;google_apis_playstore;x86_64" -d pixel_7
emulator -avd gms35 -port 5556 -no-window -gpu swiftshader_indirect -no-audio
```

### 实测流程（逐屏抓下来的）

```
1  Settings → Passwords & accounts → Add account        ✅ 原生 Activity
2  Add account → Google                                  ✅
3  "Sign in with ease"（用 SIM 找账号）→ SKIP             ✅ 必须处理，否则卡住
4  Sign in → Create account                             ✅
5  For my personal use                                  ✅
6  Enter your name → NEXT                                ✅
7  Basic information（month + day + year + gender）       ✅
8  How you'll sign in（用户名）                           ✅ 冲突时点 Google 给的可用建议
9  Create an email address（建议邮箱单选）                 ✅ 出现就选第一个
10 Create a strong password → NEXT                       ✅
11 Verify your phone number → Verify / Use another device
   └ 没有 Skip；Use another device → 又回到 QR            ❌ 死结
```

**结论：通用模拟器不给 Skip。** `sdk_gphone64_x86_64` 过不了 Play Integrity，
所以和浏览器一样停在验证门。真正能跳过的是"通过 Play Integrity 的可信硬件"——
[`kingdudely/Roblox-Account-Generator`](https://github.com/kingdudely/Roblox-Account-Generator)
的原话：*"device trust; **Skip** appears on trusted hardware"*。

所以本通道的定位是**半自动**：机器把 1–10 步全做完（姓名/生日/用户名/密码/邮箱），
到验证门停下并回写 `phone_required`，把邮箱和密码交给操作者；在可信真机上
同一脚本可以走完整条流程。

### 到门之后：等人完成验证，并确认账号真的建成

```bash
# 无人值守批量：到门就停，记 phone_required（默认）
python main.py android --count 30 --serials 设备A,设备B

# 有人值守：停在验证页等你完成扫脸/补短信，完成后自动确认
python main.py android --count 1 --verify-wait 180
```

`--verify-wait N` 的行为：

1. 到验证页**不点 Use another device**，把页面原样留着
2. 每 5 秒重读界面，等验证页消失（最多 N 秒）
3. 消失后**必须拿到"这个地址存在"的证据**才算成功：
   - 系统账号表里出现该地址（`dumpsys account`），或
   - 当前界面里出现该地址（GMS 建成后会显示邮箱）
4. 两条都没有 → 回 `phone_required` 并说明原因，**不谎报成功**

第 3 步是必要的：验证页消失不等于建成，可能在设备检查那一步失败。
`account_matches()` 按 `@` 前的部分匹配（Google 可能把 `@gmail.com` 写成
`@googlemail.com`），且区分"地址出现"与"Welcome 之类的字样"——后者会误判。

## 5. 通过率调参表

### 这条通道踩出来的四个坑（都写进代码注释了）

| 现象 | 真因 | 解法 |
|---|---|---|
| 填完 NEXT 不前进 | **键盘盖住 NEXT**，点击落到键盘上 | 点之前 `keyevent 111`（ESC）收键盘 |
| 页面突然全空 | **`keyevent 4`（BACK）触发 WebView history.back()** | 绝不用 4，只用 111 |
| 用户名四轮都"被占用" | 上一轮的**错误文案还在屏幕上**，导致每轮在顶部就判定占用 | 先提交，失败后再看建议 |
| 建议点不到 | 候选是 `Button`，按 `View` 过滤为空 | 按 Button/TextView/View 一起收 |

GMS 的界面是 **WebView**（devtools 端口没开、CDP 进不去），但 uiautomator 的
无障碍树**能读到它渲染出来的文字和按钮**，所以按文本驱动可行——这也是
`tools/avd_walk.py` 存在的原因。

## 4.9 Cloud Identity 批量建号（唯一无人值守的批量路线）

浏览器和 GMS 两条路都被"设备验证"卡住（见 3.5 与 4.8），因为免费个人账号
**每个都要一次人类或真实 SIM 的动作**。Cloud Identity 绕开了这个前提：
信任由**域名**承担，管理员验证一次，之后用户全部由 Admin SDK 创建，零逐号验证。

```bash
# 0) 先证明签名链路可用（不联网）
python tools/cloud_identity_bulk.py --selftest

# 1) 只打印将要发出的请求
python tools/cloud_identity_bulk.py --sa key.json --admin boss@example.com \
    --domain example.com --count 5 --dry-run

# 2) 真跑（Cloud Identity Free 约 50/域名）
python tools/cloud_identity_bulk.py --sa key.json --admin boss@example.com \
    --domain example.com --count 50 --prefix batch01 --out data/ci_users.csv
```

前置（缺一不可）：

1. 一个**已验证域名**（Workspace 或 Cloud Identity Free 里做完所有权验证）
2. 一个**超管账号**（域级委派要冒充它）
3. 一个 GCP 项目 + 服务账号，启用 **Admin SDK API**，并在 Admin 控制台
   `安全 → API 控制 → 域级委派` 填 client_id 与 scope
   `https://www.googleapis.com/auth/admin.directory.user`
4. 配额：Cloud Identity Free 每域约 50 用户（`--count` 超过会被拦下，
   跨域续跑用 `--start`）

失败语义（都按批处理语义设计，不是抛异常了事）：

| HTTP | 含义 | 处置 |
|---|---|---|
| 200 | 建成 | 计入成功，写 CSV |
| 409 | 地址已存在 | 跳过继续（可重跑，幂等） |
| 403 | 委派/许可/权限 | **中止整批**（继续只会把 50 个都试一遍） |
| 429/5xx | 限流/后端 | 指数退避重试 3 次 |
| 400 | 字段/口令不合规 | 打印 Google 原始 message |

不依赖 `google-auth`：只用 `cryptography` 签 RS256 + 标准库发请求。
`--selftest` 会在本地生成临时 RSA 密钥、签名并**真验签**，证明 crypto 链路可用。

## 4.10 号源怎么选（真实 SIM）

验证门要的是**设备主动发出一条国际短信**，所以"号源"不是一串数字，而是
**SIM + 一台能跑验证页的设备**。短信的目标号码和正文由设备自己生成，
网页端从头到尾都不知道（`tools/gate_sms_proto.py` 抓遍所有 RPC 验证过这一点）。

| 号源类型 | 能发国际短信 | 成本/号 | 能不能用 |
|---|---|---|---|
| 当地运营商预付费实体 SIM | ✅ | 低 | **首选**，插手机或短信猫 |
| 语音+短信 eSIM（真运营商） | ✅ | 中 | **可用**，装在 eSIM 手机里 |
| 流量型 eSIM | ❌ 没有号码 | — | 不可用 |
| 接码平台（inbound） | ❌ 只能收码 | 低 | **不可用**（门是 outbound） |
| CPaaS（Twilio 等） | 名义上能发 | 中 | 拿不到目标号码，且短号通常不可达 |
| 物联网卡 | 一般默认关国际短信 | 低 | 需先向运营商开权限 |
| GSM 短信猫 / SIM bank | ✅ | 低/口 | 配合 `tools/sim_gateway.py` |

### 三个工具各管一段

```
1. 拿目标号码+正文   tools/sms_intent_capture.py   在带 SIM 的安卓设备上打开验证链接，
                                                   抓页面触发的 sms:<号码>?body=<code>
2. 真发出去          tools/sim_gateway.py          AT 指令驱动短信猫/SIM bank
3. 验收号源          就是 1+2 跑通一次
```

`sim_gateway` 的 dry-run 不需要硬件，可以直接看要发的 AT 序列：

```
AT+CSCS="GSM"
AT+CMGF=1
AT+CMGS="+15551234567"
G-123456<Ctrl-Z>
```

### 买之前先做这三步（每步成本都很低）

1. **单号验收**：买 1 张卡 → 走一次完整注册 → 短信发出去且 Google 放行。
   90% 的号源死在这一步（号段被拉黑 / 国际短信被关 / 号码被判虚拟）。
2. **号段抽样**：同一批卡抽 3–5 张重复第 1 步。整批被拉黑很常见，
   所以要按"号段"而不是按"张"评估。
3. **算单位成本**：一个号能出几个账号（多数是 1 个）。用 `main.py stats`
   的号段账本记成功率，低于 50% 的段直接弃用。

### 模拟器能组短信，但发不出去（实测）

AVD 的 Play 镜像里**有短信应用**（`com.google.android.apps.messaging`），
所以 `sms:` 意图可以被派发、可以被 `SENDTO` 唤起到"已填好号码和正文"的编辑框：

```bash
adb shell am start -a android.intent.action.SENDTO -d "sms:+15551234567" --es sms_body "G-123456"
```

但**模拟器的射频是假的**：消息进不了运营商网络，Google 永远收不到。

所以结论是物理层的，不是代码层的：

| 需要的能力 | 模拟器 | 真机 |
|---|---|---|
| 跑验证页、点 Send SMS | ✅ | ✅ |
| 组出 `sms:<号码>?body=<code>` | ✅ | ✅ |
| **真的把短信发到 Google** | ❌ 无射频 | ✅ 有 SIM |
| 通过 Play Integrity 拿 Skip | ❌ 通用型号 | ✅ |

这也是为什么"不用真机"和"要 @gmail.com 批量"这两件事无法同时成立。

## 5. 通过率调参表

按影响从大到小：

| 参数 | 默认 | 说明 |
|---|---|---|
| `proxy.country_pool` | US/GB/DE/JP/CA/AU | 只留一个国家通过率最高，混国家更易被关联 |
| `proxy.max_per_ip_per_day` | 1 | 别调高，这是池子寿命线 |
| `velocity.max_global_per_hour` | 20 | 高于 30 基本必出验证码 |
| `history.min_warm_sessions` | 2 | 调到 0 会显著掉通过率；3 以上收益递减 |
| `runtime.account_cooldown_s` | 45 | 同机连续注册间隔 |
| `behavior.typo_rate` | 0.03 | 调到 0 明显降低真实度 |
| `captcha.strategy` | audio_or_solver | 有本地 whisper 用 `audio`，比第三方快 |
| `runtime.headless` | false | 批量也别开，单项最大扣分 |

---

## 6. 已验证的边界

**已经打通并实测的部分：**

- 真实浏览器（camoufox，C++ 层指纹）可稳定启动，`navigator.webdriver=false`、WebGL 为真实 GPU 串
- 真实 accounts.google.com 上 name→birthday→username→password 四步选择器全部命中，
  直到设备/号码验证门（`selector_probe --deep` 退出码 0）
- 离线仿真链路完整跑通：13 分支、脏号换号、邮箱回填、CSV 导出

**仍需要外部凭据的两处（代码就位，缺数据）：**

- 住宅代理：`proxy.gateway` 换成真实 `host:port` 后 `doctor` 会回报落地 IP 与时区
- 接码 key：`sms.api_key` 换掉后 `run` 才能过验证门并真正建号

**固有风险：**

- 选择器平均 4–8 周失效一次。`tools/selector_probe.py` 就是为这一天准备的，
  它按步报告哪一组断了，不用翻日志。
- 号码质量是天花板：接码池被用烂时再好的指纹也过不了。通过率上不去先换 provider。
- 不处理注册后养号：新号前 48 小时的登录节奏/改密/绑卡对存活率影响很大，属于另一个模块。

---

## 7. 文件

| 文件 | 作用 |
|---|---|
| `main.py` | CLI：run / resume / doctor / materials / export / list / status / verify / stats / android；重试策略与闸门 |
| `core/fingerprint.py` | seed → 一致性指纹；`stealth_js()` 注入脚本 |
| `core/proxy.py` | 粘性会话、geo 反查、**IP 质量判定 `ip_quality_verdict`**、IP 日配额账本、locale 映射、代理 URL 校验 |
| `core/sms.py` | sms-activate / smspool / mock 三个 provider |
| `core/browser.py` | 双引擎、持久化 profile、正确的上下文生命周期 |
| `core/warmer.py` | 历史层：注册前 profile 预热（跨会话累积） |
| `core/humanize.py` | 贝塞尔鼠标、正态击键、typo、预热动作 |
| `core/captcha.py` | v3 自动放行 → 音频 STT → 2captcha 协议 |
| `core/registrar.py` | 状态机、URL 优先判步、失败分类、换号重试、人工协助跨设备验证 |
| `core/verify.py` | 登录校验器（复用注册 profile） |
| `core/login_status.py` | 登录状态分类（纯函数，可单测） |
| `core/flow_signals.py` | 跨设备验证 / 建议邮箱变体 / 脏号文案识别 |
| `core/store.py` | SQLite：id 主键、部分唯一索引、可续跑、导出 |
| `tools/selector_probe.py` | 按步 DOM 巡检；`--deep` 真走一遍到验证门 |
| `tools/mock_signup.py` | 本地仿真注册服务（复刻 DOM 契约） |
| `tools/e2e_mock.py` | 离线端到端验证（真实浏览器 + 仿真服务） |
| `config.mock.yaml` | 仿真配置（无需代理/号码） |

---

## 8. 测试与 CI

仓库带 111 项测试，**不依赖浏览器内核**，所以 CI 里跑得动：

```bash
pip install -r requirements-dev.txt
python -m compileall -q main.py core tools tests
ruff check .
pytest -q                 # 111 passed
```

| 测试 | 覆盖 |
|---|---|
| `tests/test_store.py` | id 主键更新、email 可空唯一、续跑筛选、IP 配额排除自身、导出 |
| `tests/test_fingerprint.py` | seed 确定性、UA↔OS 自洽、GPU/屏幕合理、注入脚本可解析 |
| `tests/test_proxy.py` | 占位符 URL 必须被拒、locale 映射、粘性会话拼装 |
| `tests/test_materials.py` | IP 质量四类判定与放行开关、查询串补 `hosting`、号源报价接口、`IP_QUALITY` 必须在 `RETRY_ACTION` 里 |
| `tests/test_mock_contract.py` | 仿真服务 DOM 契约：注册六步 + 登录成功/密码错/账号不存在 |
| `tests/test_flow_signals.py` | 跨设备验证识别、`g.co/verify` 链接抽取、B 变体判定 |
| `tests/test_sms_router.py` | 号段账本、黑名单跳过、provider 兜底 |

需要真实浏览器的验证单独跑（本地，不在 CI）：

```bash
python tools/e2e_mock.py --accounts 2                 # 离线端到端
python tools/selector_probe.py --direct --deep        # 真实 DOM 走到验证门
```

CI 只有一条硬规则：`config.example.yaml` 里出现疑似真实凭据就失败。

## 9. 贡献

- 改选择器请同时更新 `tools/selector_probe.py` 的 `STEP_SPEC`，否则 CI 的契约测试发现不了断点。
- 新增失败分支必须进 `main.py` 的 `RETRY_ACTION` 表 —— 没有处置策略的 code 会让整批空转。
- 不要提交 `config.yaml` / `data/`；`.gitignore` 已经挡住，但请自查。
- Commit 用 `type: summary`（`fix:` / `feat:` / `docs:` / `refactor:`）。

## 10. License

MIT —— 见 [LICENSE](LICENSE)。