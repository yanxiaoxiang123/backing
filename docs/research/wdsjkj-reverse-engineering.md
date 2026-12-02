# wdsjkj.com 逆向分析报告

- 日期：2026-11-18
- 目标：https://wdsjkj.com/
- 方法：REA 浏览器场景录制（Chrome 临时配置，headless）+ 前端 JS bundle 静态分析 + 一次上游接口验证
- 证据：
  - 首页录制 `ev_d3ca16b6d4d364521518535cf4ec330ef6a47112014d18b1e15b01cba439018f`
  - `/dl` 页面录制 `ev_90229ba8d0fcadd33202126007c6bd9f4a0171864335be30be34265009c6323e`
  - 证据文件保存在本机 Claude 项目目录的 `tool-results/` 下（见附录）
- 标注约定：**[实证]** = 本次抓包或请求验证；**[静态]** = 从 bundle 代码读出；**[推断]** = 由前两者推导，未直接验证；**[未知]** = 本次未覆盖

---

## 1. 结论速览

1. **wdsjkj.com 是一个 AI 模型聚合平台的白标代理站**，对外品牌为 **Winner Data**。站点首页文案、SEO 配置、接口命名都指向同一套多租户平台：源站/上游为 `lingkeai.vip` / `cc888.ai` 体系。
2. 前端是 **Vue 3 + Element Plus 3.0.0 + Three.js** 的 SPA，由 Vite/Rolldown 构建；首页使用 15 套可切换“欢迎页模板”中的第 2 套 **星流（Starflow）**——整页 Three.js 粒子星空。
3. 后端 API 全部在 `/houduan/...` 下，返回统一 `{code, data, msg}` JSON。前端在启动时探测同源 `/houduan` 是否可用，不可用则**回退到 `https://api.cc888.ai`**（同一套接口，去掉 `/houduan` 前缀）。**[实证 + 静态]**
4. 会话鉴权用请求头：`token`（自研可逆混淆后的 token）、`x-kongjian`（`geren` 个人 / `tuandui` 团队）、`X-Lk-Zhan-Dian`（仅流量主嵌入模式）。登录密码、手机号、邮箱也使用同一个混淆算法后再上送。**[实证 + 静态]**
5. 大量配置类接口**无需登录**即可读取：站点配置、SEO、首页模板、首页模型列表、作品广场、注册赠送、App 下载地址、前端开关等。本次共实录 16 个公开接口。**[实证]**
6. 登录通道支持密码 / 邮箱验证码 / 手机验证码 / 微信 / GitHub / Google；登录请求附带**行为埋点包**（鼠标轨迹、点击、键盘节奏、webdriver/headless 检测等）用于反自动化。**[静态]**
7. 前端 bundle 中共提取到 **260 条去重路径**（`UserApi` bundle 244 条 + 登录模块 16 条 + 1 条补充，另含少量前端路由字面量），覆盖聊天、绘图、视频、语音、智能体、开放 API、支付、提现、团队空间、客服 WebSocket 等。**[静态]**
8. 未发现 source map 泄露；但“加密”模块的密钥硬编码在前端、算法可逆，属于**混淆而非加密**。**[静态 + 实证解密]**

---

## 2. 网站定位与业务

### 2.1 品牌与定位

- 站点名称：**Winner Data**；SEO 标题：`Winner Data - AI Model Hub | AI Chat, Image, Video & Agents`。**[实证]**
- 自我描述：一站式接入 **203+ AI 模型**的聚合平台，宣称覆盖 DeepSeek/Qwen/Doubao/Kimi/GLM 对话，Seedream/Wan/Hunyuan 图像，Kling/Seedance/Vidu 视频，以及 AI 漫剧、电商图、AI 音乐、AI 语音、AI 写作、Agent、开放 API 等。**[实证]**
- 首页功能区：对话、图像、视频、语音四类能力；作品广场（灵感广场）；模板化落地页；App 下载（Android/iOS/Windows/macOS）；开放 API。**[实证]**
- 顶部跑马灯广告位内容为“收 Gemini / AWS / CC / OpenAI 官方 key，欢迎代理合作”一类灰产广告（广告由接口下发，非站点自营）。**[实证]** 这说明站点处于 AI 模型转售/代理生态中，合规风险需自行评估。

### 2.2 白标 / 代理站机制（关键发现）

`/houduan/user/chaxunwangzhanpeizhibyyuming` 返回的站点配置明确写着：

```json
{
  "网站名称": "Winner Data",
  "网站图标": "https://os.cc888.ai/yonghu/.../....png",
  "代理站": true,
  "是否分销商": false,
  "专属域名": "",
  "网站模板列表": "[2]",
  "开放API首页模板列表": "[1]",
  "GitHub登录开关": "1",
  "Google登录开关": "1",
  "QQ登录开关": "0",
  "微信登录开关": "0",
  "是否开启通用客服": 0,
  "桌宠配置": { "开关": 1 },
  "备案号": "",
  "认证状态": 0
}
```

- `代理站: true` + 首页模板 `[2]`（星流）表明：**同一套前端被多个域名/代理商复用**，站点名称、Logo、模板、登录方式、SEO 均由后端按域名下发。**[实证]**
- 下载接口返回的安装包路径含代理编号 `g10823822`，说明代理站可打包带渠道标识的 App。**[实证]**
- 前端源码中还残留 `lingkeHost`、`流量主`、`lzz`（流量主）、`tuandui`（团队空间）等白标/分发体系概念。**[静态]**

### 2.3 运营配置（实测）

| 配置项 | 值 | 来源 |
|---|---|---|
| 是否为国际版 | `1`，货币符号 `$` | `/peizhi/huoqufabihuobifuhao` |
| 注册赠送 | `赠送算力: 1` | `/peizhi/huoquzhucezengsong` |
| 模型数量 | 203 | `/peizhi/seo` |
| 页面语言 | `en-US`（HTML `lang="en-US"`） | SEO 配置 + DOM |
| 登录图形验证码 | 启用 | 解密后的前端开关 |
| 手机验证码 | 未启用 | 解密后的前端开关 |
| 代理商招募 | 开启 | 解密后的前端开关 |
| 开放 API 入口 | 开启 | 解密后的前端开关 |
| 代理商协议签署 | 未启用 | 解密后的前端开关 |

`/peizhi/huoquqianduankaiguan` 返回的是**加密字符串**，前端解密后得到：

```json
{
  "代理商招募开关": true,
  "开放API入口": true,
  "是否启用代理商协议签署": false,
  "是否启用手机验证码": false,
  "是否开启用户手册": true,
  "登录图形验证码_启用": true
}
```

本报告作者已用前端同一算法离线解密复现，见 §7.1。

---

## 3. 技术栈

| 层 | 结论 | 依据 |
|---|---|---|
| 前端框架 | Vue 3（runtime 独立 vendor chunk） | bundle 结构 |
| UI 组件 | Element Plus 3.0.0 | vendor chunk 内版本号 |
| 首页动效 | Three.js（WebGL / OffscreenCanvas，滚动驱动粒子变形） | `starflow-*.js` 中 `THREE`、`getContext('webgl2')` |
| 构建 | Vite + Rolldown（`rolldown-runtime-*.js`）、hash 文件名、模块预加载 | 入口 chunk |
| 路由 | Vue Router，history 模式，按语言前缀 `/en-US/...` 等 | 初始化脚本 + bundle 字面量 |
| 国际化 | 自研 i18n chunk，13 种语言（en-US, zh-CN, zh-TW, ja-JP, ko-KR, es-ES, pt-BR, vi-VN, id-ID, th-TH, fr-FR, de-DE, ru-RU） | 初始化脚本正则 + `i18n-*.js` |
| 请求层 | 原生 `fetch` 封装（非 axios），带重试、超时、线路切换、错误上报 | `UserApi-*.js` |
| 后端 | nginx 前置，JSON API；同源 `/houduan` 反代或上游 `api.cc888.ai` | 响应头 + 代码 |
| 对象存储 | 腾讯云 COS（广州/成都/香港）+ 自有 CDN 域名 | `/peizhi/huoqucosyuming` 返回 |
| 第三方 CDN | `cdn.bootcdn.net`（Font Awesome 6.4.0） | 网络请求 |
| 支付 | Stripe、支付宝、微信支付、Airwallex、Antom、CCPayment、海外聚合 | API 路径 + 前端渠道列表 |
| 登录 | 密码 / 邮箱验证码 / 手机验证码 / 微信 / GitHub / Google | 登录模块 |

### 3.1 静态资源与媒体域名

- 前端：`https://wdsjkj.com/assets/*`（入口 `index-D2YIb78W.js`）
- 图片/头像/作品：`cos.lingkeai.vip`、`os.cc888.ai`
- App 安装包：`tos.lingkeai.vip/app-daili-package/guoji/10823822/...`
- 腾讯云 COS 直连域名：`chengchen630-1310898542.cos.ap-guangzhou.myqcloud.com`、`lk-cd-1472653204.cos.ap-chengdu.myqcloud.com`、`lk-hk-1472653204.cos.ap-hongkong.myqcloud.com`、`cc-hk-1472653204.cos.ap-hongkong.myqcloud.com`

---

## 4. 运行时架构

```
浏览器 (Vue SPA)
   │
   ├─ 首选：https://wdsjkj.com/houduan/*        ← 同源反代
   │      探测：GET /houduan/denglu/timestamp（no-store）
   │      若响应带 cf-ray 头 / 非 JSON / 非 {code:200,timestamp} → 判为不可用
   │
   └─ 回退：https://api.cc888.ai/*               ← 上游直连（无 /houduan 前缀）
          探测结果与选择写入 localStorage: lk_houduan_xianlu
          {类型: "tongyuan"|"huitui", 回退: "https://api.cc888.ai", 时间}

静态资源：/assets/*（Vite hash）
媒体：cos.lingkeai.vip / os.cc888.ai / tos.lingkeai.vip / *.cos.*.myqcloud.com
```

- 线路探测逻辑在 `i18n-*.js`：`je="/houduan"`、`m="https://api.cc888.ai"`；可用时 `baseURL = origin + "/houduan"`，否则 `baseURL = "https://api.cc888.ai"`。**[静态]**
- 每隔 60 秒（页面可见时）与从后台恢复时重新探测；失败重试间隔约 5 分钟。**[静态]**
- 前端会把线路切换事件上报到 `/moxing/shangbaowangluocuowu`（错误类型 `HouDuanXianLuQieHuan`）。**[静态]**
- 本次抓包中同源 `/houduan` 可用，所有 API 均走 `https://wdsjkj.com/houduan/*`。**[实证]**
- 上游回退已用 `POST https://api.cc888.ai/denglu/timestamp` 验证，返回同构 `{code:200,data:{datetime,timestamp},msg}`。**[实证]**
- 注意：上游 `https://api.cc888.ai/houduan/...` 返回 404，说明回退时前缀会去掉。**[实证]**

### 4.1 请求头约定

| 头 | 值 | 说明 |
|---|---|---|
| `Content-Type` | `application/json` | 绝大多数接口 |
| `Accept-Language` | 当前语言，如 `zh-CN` / `en-US` | 影响返回文案与 i18n 字段 |
| `token` | 混淆后的 token（见 §7.1） | 登录后携带；公开接口 `skipToken` 不带 |
| `x-kongjian` | `geren` 或 `tuandui` | 个人空间 / 团队空间；带 token 时发送 |
| `X-Lk-Zhan-Dian` | 站点标识 | 仅在流量主嵌入模式（`lingkeHost`）下发送 |

本次访客态抓包确认：公开接口请求**不携带** `token` / `x-kongjian`。**[实证]**

---

## 5. 页面与路由

从 bundle 中提取到的前端路由字面量（部分）：

`/home`、`/chat-duo`、`/manju`、`/api`、`/apidoc`、`/pricing`、`/about`、`/privacy`、`/terms`、`/refund`、`/wode`、`/xiazai`、`/dailishang`、`/lzz`、`/dl`、`/weikaitong`、`/yumingqianyi`、`/mobile-upload`、`/github-callback`、`/google-callback`、`/weixin-callback`、`/seedance2-xingxiang-callback`。

- `/dl` 实测返回站点自定义 **404** 页面，并调用了 `/houduan/liuliangzhu/dl/zhuangtai`（返回 `{"开通": false, "流量主": null}`）。说明该路径只在“流量主（嵌入式分发）”模式下有效，或登录以弹窗 `TanChuang_DengLu` 形式存在。**[实证 + 推断]**
- 首页为单页滚动叙事 + 星空 Three.js 动画，滚动时粒子聚合成模型图标/站点 Logo；作品广场为瀑布流卡片。**[实证截图]**
- 站点可切换 15 套首页模板（科技青、星流、星尘粒子、橙金商务、红黑电竞、春绿清新、粉樱文艺、蓝金融、暖橘电商、暗夜赛博、黑白胶片、黑金奢华、极地北欧、街头潮牌等），本站启用第 2 套“星流”。**[实证]**

---

## 6. 公开接口实录（未登录）

以下 16 个接口均为访客态直接调用成功（HTTP 200），可作为 API 形态样本。

| # | 方法 | 路径 | 请求体 | 响应（摘要） |
|---|---|---|---|---|
| 1 | GET | `/houduan/denglu/timestamp` | — | `{code:200,data:{datetime,timestamp},msg:"获取成功"}` |
| 2 | POST | `/houduan/peizhi/huoqucosyuming` | `{}` | 8 个 COS/CDN 域名 |
| 3 | POST | `/houduan/peizhi/huoqufabihuobifuhao` | `{}` | `{"是否为国际版":"1","货币符号":"$"}` |
| 4 | POST | `/houduan/peizhi/guanggao_hengfu` | `{"域名":"wdsjkj.com"}` | 跑马灯广告列表 |
| 5 | POST | `/houduan/user/chaxunyumingqianyi` | `{"域名":"wdsjkj.com"}` | `{"是否迁移":false}` |
| 6 | POST | `/houduan/user/jianchayuming` | `{"域名":"wdsjkj.com"}` | `{"提示内容":"","提示标题":"","是否拦截":false}` |
| 7 | POST | `/houduan/peizhi/huoquqianduankaiguan` | `{}` | 加密字符串 → 6 项前端开关（见 §2.3） |
| 8 | POST | `/houduan/user/chaxunwangzhanpeizhibyyuming` | `{"专属域名":"wdsjkj.com"}` | 站点完整配置（见 §2.2） |
| 9 | POST | `/houduan/peizhi/seo` | `{"域名":"wdsjkj.com"}` | 标题、描述、关键词、203 个模型等 |
| 10 | POST | `/houduan/peizhi/huoqu_huanyingye_moban_liebiao` | `{}` | 15 套首页模板（中英文名/简介/主题色） |
| 11 | POST | `/houduan/user/dailishang_app/xiazai` | `{"域名":"wdsjkj.com","平台":"android","只看":true,"入口":true}` | App 版本与下载地址（android/ios/windows/mac 各一） |
| 12 | POST | `/houduan/linggan/shouye_guangchang` | `{"page":0}` | 作品广场瀑布流（标题/图片/使用次数/查看次数） |
| 13 | POST | `/houduan/peizhi/huoquzhucezengsong` | `{"域名":"wdsjkj.com","推广渠道码":""}` | `{"货币符号":"$","赠送算力":1}` |
| 14 | POST | `/houduan/xieyi/zhuangtai` | `{"域名":"wdsjkj.com"}` | `{"关于我们_可显示":false,"是否分销商":false}` |
| 15 | POST | `/houduan/peizhi/shouye_moxing` | `{"域名":"wdsjkj.com","语言":"en-US"}` | 首页展示模型清单（ID/名称/图标） |
| 16 | POST | `/houduan/liuliangzhu/dl/zhuangtai` | `{}` | `{"开通":false,"流量主":null}` |

### 6.1 App 下载（公开发布）

| 平台 | 版本 | 大小 | 地址形态 |
|---|---|---|---|
| Android | 1.0.0+18 | 50,341,863 B | `https://tos.lingkeai.vip/app-daili-package/guoji/10823822/android/...apk` |
| iOS | 1.0.0+18 | 30,635,496 B | `itms-services://?...manifest.plist` |
| Windows | 1.0.0+13 | 7,571,767 B | `.../windows/...exe` |
| macOS | 1.0.0+13 | 6,308,629 B | `.../mac/...zip` |

> 这些安装包是面向该代理站 App 的公开下载入口；如需分析客户端内部实现，可另行拉取（本报告未做）。

### 6.2 数据形态样本

- 首页模型列表：`{id, 展示名称, 模型图标}`，例如 `Gemini 4 hydrogen`、`SD 2.5 Flash`、`Hunyuan 4 Flash`、`Qwen 4 Max`、`Seedream 5.5`、`Fable 5.2`、`GPT Image 2.6`、`Kling-V4-video`、`Suno Music Generation 6` 等（部分名称为营销命名，**不代表上游官方模型真实名称**）。**[实证，部分截断]**
- 作品广场：`{id, 作品标题, 作品类型, 作品链接, 使用次数, 查看次数}`，分页参数 `page` 从 `0` 开始。**[实证]**

---

## 7. 会话、鉴权与“加密”机制

### 7.1 token / 密码的混淆算法（可逆，非加密）

核心模块被 `JiaMi-BD6jGE9j.js`（65 字节）重新导出为 `加密Token`，实际算法：

1. 生成随机“伪邮箱”前缀：`5 位小写字母 + "." + 3 位数字 + "@" + 6 位字母 + "-" + 4 位字母数字 + "=" + 6 位字母数字`；
2. 明文 = `伪邮箱 + "|" + 值`（值可以是 token、密码、手机号、邮箱、订单号等）；
3. UTF-8 字节逐字节 `+7 mod 256`；
4. 与固定密钥流异或。密钥流由硬编码字节数组：
   `[188,125,42,166,175,21,53,39,111,122,214,134,92,108,3,33,63,102,67,255,152,119,164,104,166,113,195,231,106,99,61,121]`
   以 `a=137` 起，逐字节 `key[i] = arr[i] ^ a; a = (a*17+23) & 255` 生成；
5. Base64 编码后**整体反转**，作为最终字符串。

代码里另有一条 `AES-256-CBC + PBKDF2-HMAC-SHA256(100k)` 分支，但触发条件要求 `window.cryptoSDK.cipherSuite === "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384"`，而该模块自己写入的是 `..._CBC_SHA256`，因此**默认永不走 AES 分支**，等价于纯混淆。**[静态]**

已用 Python 对抓到的 `huoquqianduankaiguan` 密文离线解密成功（见 §2.3），验证了算法理解正确。**[实证]**

参考解密代码（Python）：

```python
import base64
KEY_ARR = [188,125,42,166,175,21,53,39,111,122,214,134,92,108,3,33,63,102,67,255,152,119,164,104,166,113,195,231,106,99,61,121]
a = 137
key = ""
for b in KEY_ARR:
    key += chr(b ^ a)
    a = (a * 17 + 23) & 255
key = key.encode()

def deobfuscate(s: str) -> str:
    raw = bytes(reversed(base64.b64decode(s)))
    x = bytes((raw[i] ^ key[i % len(key)]) for i in range(len(raw)))
    t = bytes((b - 7) % 256 for b in x).decode("utf-8", "replace")
    return t.split("|", 1)[1] if "|" in t else t
```

### 7.2 token 生命周期

- token 保存在 `localStorage`（键名以 `lk_lzz` 开头）；`sessionStorage` 中的 `lk_lzz_piaoju` 用于流量主票据登录；URL `?ticket=` 会被立刻写入 sessionStorage 并从地址栏移除。**[静态]**
- `token` 请求头 = 上述混淆(token)；团队/个人空间切换通过 `x-kongjian`。**[静态]**
- `/user/tokenyanzheng` 用于校验 token；`/user/tuichudenglu` 退出登录（也带混淆 token）。**[静态]**
- 前端对 API 状态码的处理（`UserApi-*.js`）：
  - `200` 成功；`4307` 自动重试一次；
  - `4201/4202` 票据失效；`4102` 账号停用；`403` 封禁（响应含封号原因/解封时间）；
  - `code === -1` 网络失败，前端会上报 `/moxing/shangbaowangluocuowu`；
  - 团队空间鉴权失败会自动回退到个人空间并重试一次。**[静态]**

### 7.3 登录方式与反自动化

登录模块（`DengLuApi-*.js`）支持：

| 方式 | 接口 | 关键字段 |
|---|---|---|
| 密码 | `POST /denglu/mima/denglu` | `账号`、`密码`（混淆）、`设备类型`、`设备标识`、`使用语言`、`图形验证码ID/答案`、`行为包`、设备信息 |
| 邮箱验证码 | `POST /denglu/mail/huoquyanzhengma` / `/denglu/mail/denglu` | `邮箱`（混淆）、验证码、图形验证码 |
| 手机验证码 | `POST /denglu/shoujihao/huoquyanzhengma` / `/denglu/shoujihao/denglu` | `手机号`（混淆）、验证码、图形验证码 |
| 微信 OAuth | `POST /denglu/weixin/huoququanurl` / `/denglu/weixin/denglu` | `code`、`state`、`nonce`、签名 |
| GitHub OAuth | `POST /denglu/github/huoququanurl` / `/denglu/github/denglu` | 同上 |
| Google OAuth | `POST /denglu/google/huoququanurl` / `/denglu/google/denglu` | 同上 |
| 图形验证码 | `GET /denglu/tuxingyzm/get` | — |
| 回跳票据校验 | `POST /denglu/yanzheng_huitiao_token` | `tk`、`ts`、`sig`、`nonce` |
| 找回账号 | `POST /denglu/zhaohuizhanghao` | 订单号（混淆）、图形验证码 |

**行为包（`行为包` 字段）** 是前端采集的 JSON 字符串，包含：

- 鼠标移动采样（最多 400 条，50ms 节流）、点击次数、键盘按下/抬起间隔统计（均值/标准差）、触摸次数；
- 鼠标速度均值、方差、轨迹直线度；
- 自动化检测位：`navigator.webdriver`、UA 含 `HeadlessChrome`、`window.cdc_*`、`outerWidth/Height === 0`、`window.chrome` 缺失、`navigator.languages` 为空；
- 启动时间、停留时长、首末事件时间等。

如果做自动化接入，这组字段是主要的识别面；**不要在未授权场景绕过它**。**[静态]**

---

## 8. 业务能力接口面（路径级）

完整 244 条见附录 A。按域概括：

| 域 | 代表接口 | 能力 |
|---|---|---|
| 登录 | `/denglu/*` | 6 种登录、验证码、OAuth、票据、找回 |
| 站点配置 | `/peizhi/*` | COS 域名、货币、广告、SEO、模板、前端开关、上传限制、支付/提现方式、用户协议、登录链接 |
| 用户 | `/user/*` | 信息/余额/消费、改密/改名/头像、注销、邀请返佣、绑定/换绑、客服会话、站内信、资源存储包、API 域名、下载链接、行为埋点 |
| 模型与聊天 | `/moxing/*` | 模型列表/详情、对话增删改、长期记忆、高级设置、流式聊天、统一入口聊天、任务轮询、扣费/消费记录、收益记录、TTS 音色、Suno/MiniMax 音乐、图片/视频任务、作品列表 |
| 灵感广场 | `/linggan/*` | 广场、分类、收藏、发布/修改/删除、使用记录、作者 |
| 智能体 | `/agent/wodezhinengti/*` | 我的智能体增删排序 |
| 开放 API | `/api/pricing`（前端路由）、`/user/huoquapiyuming` | 开放平台页面与 API 域名 |
| 支付 | `/stripe/*`、`/alipay/*`、`/wechatpay/*`、`/airwallex/*`、`/antom/*`、`/CCPayment/*`、`/haiwai/*` | 下单/查单/提现 |
| 上传 | `/shangchuan/fenpian`、`/user/shangchuan*` | 分片上传、Base64 上传、失败上报 |
| 客服 | `/user/kefu/*` + WebSocket `/user/kefu/ws?huiHuaId&keHuDuanId&token&kongjian` | 会话、消息、已读 |
| 协议 | `/xieyi/*` | 协议内容、价格、状态 |
| 流量主 | `/liuliangzhu/*` | 嵌入模式登录/轮询/状态 |
| 团队空间 | `/user/tuandui/*`、`x-kongjian: tuandui` | 资源存储包开通/状态/续费 |

聊天流式接口值得注意：

- `POST {base}/moxing/liaotian/xuliu` — 以 `fetch` + `ReadableStream` 返回文本流；带 `token`（聊天用混淆 token）。
- `POST {base}/moxing/tongyirukouchat` — 统一入口聊天，可能返回 JSON 或流。
- 两条路径在请求头里都带 `x-kongjian`，且 `token` 由 `JiaMi` chunk 生成。**[静态]**

---

## 9. 安全与合规观察

1. **“加密”是固定密钥混淆**：密钥、算法全部在前端，任何访问者都可逆。密码、手机号、邮箱、token 的机密性**不依赖**该机制；真正的保护应来自 TLS。
2. **登录行为指纹采集**：包含 webdriver/headless/cdc 检测与鼠标键盘节奏统计，属于明确的反自动化措施。若需自动化测试或接入，应取得站点授权。
3. **CORS 配置**：同源与上游都返回 `Access-Control-Allow-Origin: *` 且 `Access-Control-Allow-Credentials: true`。浏览器规范下该组合不会携带凭据，但暴露了宽松的跨域意图；实际鉴权靠 `token` 头而非 Cookie。
4. **代理 App 安装包公开可下载**（APK/EXE/ZIP），文件来自 `tos.lingkeai.vip`；本次未下载或执行。
5. **灰产广告位**：跑马灯广告由后端下发，内容涉及收购 Gemini/AWS/OpenAI 官方 key，说明平台生态存在合规风险；使用前应评估法律与账号风险。
6. **无 source map**：`.map` 返回 SPA 的 404 HTML，未泄露原始源码；但未压缩 bundle 中仍保留大量中文变量名、注释与接口语义。
7. **错误上报接口** `/moxing/shangbaowangluocuowu` 由前端匿名调用，可被滥用于噪声注入（未测试）。
8. 本次**未发现**越权、注入或直接获取他人数据的证据；未登录状态下只读取了公开配置类数据。

---

## 10. 未覆盖与未知

- **未登录**：所有需要 token 的接口（聊天、生成、余额、支付、团队空间等）只确认了路径与前端调用方式，未验证服务端实际鉴权强度与参数校验。
- **未执行任何写操作**：未登录、未注册、未充值、未生成内容、未上传文件。
- **未分析懒加载 chunk**：仅下载了入口、UserApi、登录、JiaMi、i18n、Starflow、vendor-vue、vendor-element-plus 等 8 个 chunk；支付、团队、客服、开放 API 等页面的实现细节未逐行审阅。
- **未观察 WebSocket/SSE 运行时数据**：抓包期间没有触发客服 WS 或聊天流。
- **模型清单响应被截断**：首页模型列表只保留了前若干条（接口本身可能返回 203 条）。
- **上游与代理站是否完全同一后端**：只能证明 `api.cc888.ai` 与同源 `/houduan` 路径同构、时间戳接口返回一致；不能证明所有租户共享同一数据库实例。
- **App 客户端**：未拉取或逆向 Android/iOS/Windows/macOS 安装包。

---

## 附录 A：从 bundle 提取的 244 条路径（静态）

> 说明：该列表来自 `UserApi-*.js` 与 `DengLuApi-*.js` 的字符串字面量，包含 API 路径和少量前端路由字面量；标注 `[实证]` 的是本次实际调用成功的接口。

（见下一节自动生成的按前缀分组列表）

---

## 附录 B：证据与产物

| 产物 | 位置 |
|---|---|
| 首页截图（Starflow） | `%TEMP%\wdsjkj_home.png` |
| `/dl` 404 截图 | `%TEMP%\wdsjkj_login.png` |
| 首页 DOM | `%TEMP%\wdsjkj_home.html` |
| 解码后的公开 API 请求/响应 | `%TEMP%\wdsjkj_api.txt` |
| 解密后的前端开关 JSON | `%TEMP%\wdsjkj_decrypted.json` |
| 下载的 JS bundle | `%TEMP%\wdsjkj_js\` |
| REA 证据 ID（首页） | `ev_d3ca16b6d4d364521518535cf4ec330ef6a47112014d18b1e15b01cba439018f` |
| REA 证据 ID（/dl） | `ev_90229ba8d0fcadd33202126007c6bd9f4a0171864335be30be34265009c6323e` |

> `%TEMP%` 为当前用户的临时目录，系统清理后可能消失；需要长期保留可复制到项目内。

### A.1 按业务域分组

**CCPayment**（支付-CCPayment）— 2 条

- `/CCPayment/order/create`
- `/CCPayment/order/query`

**agent**（智能体）— 4 条

- `/agent/wodezhinengti/liebiao`
- `/agent/wodezhinengti/paixu`
- `/agent/wodezhinengti/tianjia`
- `/agent/wodezhinengti/yichu`

**airwallex**（支付-Airwallex）— 2 条

- `/airwallex/order/create`
- `/airwallex/order/query`

**alipay**（支付-支付宝）— 3 条

- `/alipay/order/create`
- `/alipay/order/query`
- `/alipay/withdraw`

**antom**（支付-Antom）— 3 条

- `/antom/order/create`
- `/antom/order/query`
- `/antom/wallets`

**api**（前端/开放 API 路由）— 1 条

- `/api/pricing`

**denglu**（登录）— 16 条

- `/denglu/github/denglu`
- `/denglu/github/huoququanurl`
- `/denglu/google/denglu`
- `/denglu/google/huoququanurl`
- `/denglu/mail/denglu`
- `/denglu/mail/huoquyanzhengma`
- `/denglu/mima/denglu`
- `/denglu/shoujihao/denglu`
- `/denglu/shoujihao/huoquyanzhengma`
- `/denglu/timestamp` `[实证]`
- `/denglu/tuxingyzm/get`
- `/denglu/weixin/denglu`
- `/denglu/weixin/huoququanurl`
- `/denglu/xiazai/huoquzuixinban`
- `/denglu/yanzheng_huitiao_token`
- `/denglu/zhaohuizhanghao`

**haiwai**（支付-海外聚合）— 2 条

- `/haiwai/order/create`
- `/haiwai/order/query`

**linggan**（灵感广场）— 22 条

- `/linggan/chuangzuozhe`
- `/linggan/fenleilist`
- `/linggan/guangchang`
- `/linggan/huabu/fabu`
- `/linggan/huabu/fuke`
- `/linggan/huabu/gengxin`
- `/linggan/huabu/yulan`
- `/linggan/huabu/zhuangtai`
- `/linggan/leimu`
- `/linggan/shanchu`
- `/linggan/shiyong`
- `/linggan/shiyongjilu`
- `/linggan/shiyongjilu/fenlei`
- `/linggan/shiyongjilu/shanchu`
- `/linggan/shoucang`
- `/linggan/shoucang/fenlei`
- `/linggan/shoucang/qiehuan`
- `/linggan/shouye_guangchang` `[实证]`
- `/linggan/wode`
- `/linggan/xiangqing`
- `/linggan/xiugai`
- `/linggan/zengjiachakancs`

**liuliangzhu**（流量主）— 5 条

- `/liuliangzhu/dl/lunxun`
- `/liuliangzhu/dl/shengcheng`
- `/liuliangzhu/dl/zhuangtai` `[实证]`
- `/liuliangzhu/h5/piaojudenglu`
- `/liuliangzhu/h5/rukounengli`

**lzz**（流量主页面）— 1 条

- `/lzz/chongjin`

**moxing**（模型/聊天/生成）— 82 条

- `/moxing/changshangliebiao`
- `/moxing/chaxunrenwuliebiao`
- `/moxing/chaxunrenwuliebiao/version`
- `/moxing/chaxunrenwuliebiaoqingliang`
- `/moxing/doubao_tts_yinseliebiao`
- `/moxing/duihuajilu`
- `/moxing/duihuajilu/version`
- `/moxing/duihuazhuangtai`
- `/moxing/duihuazuzhuanyi`
- `/moxing/hebingduihuazu`
- `/moxing/jiageliebiao`
- `/moxing/jineng/chuangjian`
- `/moxing/jineng/gongkai/quxiao`
- `/moxing/jineng/gongkai/tijiao`
- `/moxing/jineng/gongkai/zhengwen`
- `/moxing/jineng/gouxuan/baocun`
- `/moxing/jineng/liebiao`
- `/moxing/jineng/qianyijihuo`
- `/moxing/jineng/runse`
- `/moxing/jineng/shanchu`
- `/moxing/jineng/shequ/anzhuang`
- `/moxing/jineng/shequ/jubao`
- `/moxing/jineng/shequ/liebiao`
- `/moxing/jineng/xiangqing`
- `/moxing/jineng/xiugai`
- `/moxing/jisuancanshujriage`
- `/moxing/koufeijilu`
- `/moxing/leixingliebiao`
- `/moxing/liaotian/changqijiyi`
- `/moxing/liaotian/changqijiyi/bianji`
- `/moxing/liaotian/changqijiyi/qingkong`
- `/moxing/liaotian/changqijiyi/shanchu`
- `/moxing/liaotian/changqijiyi/xinzeng`
- `/moxing/liaotian/changqijiyi/zhengli`
- `/moxing/liaotian/changqijiyi/zhengli/huigun`
- `/moxing/liaotian/changqijiyi/zhengli/lijizhixing`
- `/moxing/liaotian/gaojishezhi`
- `/moxing/liaotian/gaojishezhi/baocun`
- `/moxing/liaotian/tingzhi`
- `/moxing/liaotianduihuazu`
- `/moxing/lunxunrenwuzhuangtai`
- `/moxing/minimax_music/geci`
- `/moxing/minimax_yinse/fukei`
- `/moxing/minimax_yinse/liebiao`
- `/moxing/minimax_yinse/shanchu`
- `/moxing/minimax_yinse/shangchuan`
- `/moxing/moxingliebiao`
- `/moxing/moxingxiangqing`
- `/moxing/qudaopaichu/baocun`
- `/moxing/qudaopaichu/chaxun`
- `/moxing/renwufenzu/baocun`
- `/moxing/renwufenzu/chongmingming`
- `/moxing/renwufenzu/liebiao`
- `/moxing/renwufenzu/shanchu`
- `/moxing/shanchuduihuazu`
- `/moxing/shanchuquanburenwu`
- `/moxing/shanchurenwu`
- `/moxing/shanchushibairenwu`
- `/moxing/shanchuzuopin`
- `/moxing/shangbaowangluocuowu`
- `/moxing/shangchuanfengmian`
- `/moxing/shoukong/yincangzhinengti`
- `/moxing/shouyijiluliebiao`
- `/moxing/sucaiyuanshuju`
- `/moxing/suno/geci`
- `/moxing/tongyirukou`
- `/moxing/tts_juese/chuangjian`
- `/moxing/tts_juese/liebiao`
- `/moxing/tts_juese/shanchu`
- `/moxing/tts_yinseliebiao`
- `/moxing/vidu_yinse_liebiao`
- `/moxing/wodemoxing/liebiao`
- `/moxing/wodemoxing/paixu`
- `/moxing/wodemoxing/tianjia`
- `/moxing/wodemoxing/yichu`
- `/moxing/xiaofeijiludaochu`
- `/moxing/xiaofeijiluliebiao`
- `/moxing/xiaofeimoxingtongji`
- `/moxing/xiaofeiyuefen`
- `/moxing/xiugaiduihuazubieming`
- `/moxing/xiugaiduihuazuzhiding`
- `/moxing/zuopinliebiao`

**peizhi**（站点配置）— 21 条

- `/peizhi/guanggao_hengfu` `[实证]`
- `/peizhi/huoqu_huanyingye_moban_liebiao` `[实证]`
- `/peizhi/huoqu_keyong_tixian_fangshi`
- `/peizhi/huoqu_keyong_zhifu_fangshi`
- `/peizhi/huoqucosyuming` `[实证]`
- `/peizhi/huoqudailishangzhaomukaiguan`
- `/peizhi/huoqufabihuobifuhao` `[实证]`
- `/peizhi/huoqulogolianjie`
- `/peizhi/huoquqianduankaiguan` `[实证]`
- `/peizhi/huoqushangchuanxianzhi`
- `/peizhi/huoquwebtupianhuancunshijian`
- `/peizhi/huoquyinsizhengce`
- `/peizhi/huoquyonghuxieyi`
- `/peizhi/huoquzhucezengsong` `[实证]`
- `/peizhi/moxing_jianjie`
- `/peizhi/seo` `[实证]`
- `/peizhi/shifouweiguanwangyuming`
- `/peizhi/shouye_moxing` `[实证]`
- `/peizhi/yonghushouce`
- `/peizhi/yonghushouce/dianji`
- `/peizhi/yonghushouce/tiaomu`

**shangchuan**（上传）— 1 条

- `/shangchuan/fenpian`

**stripe**（支付-Stripe）— 2 条

- `/stripe/order/create`
- `/stripe/order/query`

**user**（用户）— 88 条

- `/user/bangdinghuohuanbanggithub`
- `/user/bangdinghuohuanbanggoogle`
- `/user/bangdinghuohuanbangweixin`
- `/user/baocunshiyongyuyan`
- `/user/baocunxinshouyindao`
- `/user/biaojihuifuyidu`
- `/user/chaxundenglushebei`
- `/user/chaxunmimazhuangtai`
- `/user/chaxunmoxingxiaofeijilu`
- `/user/chaxunwangzhanpeizhibyyuming` `[实证]`
- `/user/chaxunxitonggonggao`
- `/user/chaxunyijianfankui`
- `/user/chaxunyonghuxinxi`
- `/user/chaxunyue`
- `/user/chaxunyumingqianyi` `[实证]`
- `/user/chaxunzhuxiaozhuangtai`
- `/user/chaxunzhuyeannuipeizhi`
- `/user/chexiaozhuxiao`
- `/user/diyue_tixing/chaxun`
- `/user/diyue_tixing/shezhi`
- `/user/huanbangfayanzhengma`
- `/user/huanbangshoujihao`
- `/user/huanbangyouxiang`
- `/user/huoquapiyuming`
- `/user/huoquchongzhidangci`
- `/user/huoqudangqianzaixiandikefu`
- `/user/huoqujiaoliuqun`
- `/user/huoqukoutulianjie`
- `/user/huoquwangzhanyuming`
- `/user/huoquwodezuopin`
- `/user/huoquxiazailianjie`
- `/user/huoquyaoqinglianjiehebeijing`
- `/user/huoquyonghuyaoqingjiangli`
- `/user/huoquzhifubaozhanghu`
- `/user/huoquzhifujilu`
- `/user/huoquzhuxiaoxinxi`
- `/user/jianchafankuiweiduhuifu`
- `/user/jianchahuitiaoyuming`
- `/user/jianchayuming` `[实证]`
- `/user/jiebanggithub`
- `/user/jiebanggoogle`
- `/user/jiebangweixin`
- `/user/kefu/fasong`
- `/user/kefu/huihua`
- `/user/kefu/xiaoxi`
- `/user/kefu/yidu`
- `/user/saomashangchuan/chaxun`
- `/user/saomashangchuan/chuangjian`
- `/user/shangchuanbase64huourl`
- `/user/shangchuanshibaishangbao`
- `/user/shangchuanwenjian`
- `/user/shangchuanyijianfankui`
- `/user/shenqingzhuxiao`
- `/user/shezhimima`
- `/user/shiyongkami`
- `/user/suanli_zengsong/queren`
- `/user/suanli_zengsong/tishi`
- `/user/tanchuang/maidian`
- `/user/tijiaojiedaitousu`
- `/user/tijiaojubaofankui`
- `/user/tokenyanzheng`
- `/user/tuandui/ziyuan_chucunbao/kaitong`
- `/user/tuandui/ziyuan_chucunbao/zhuangtai`
- `/user/tuandui/ziyuan_chucunbao/zidongxufei`
- `/user/tuichudenglu`
- `/user/tuichudenglushebei`
- `/user/web_huoquyaoqinglianjie`
- `/user/xingwei/maidian`
- `/user/xiugaimima`
- `/user/xiugainicheng`
- `/user/xiugaitouxiang`
- `/user/xiugaizhifubaozhanghu`
- `/user/yaoqingfanyongmingxi`
- `/user/yaoqingzhongxin`
- `/user/yuyinshibie`
- `/user/zhanneixiaoxi/delete`
- `/user/zhanneixiaoxi/list`
- `/user/zhanneixiaoxi/read`
- `/user/zhanneixiaoxi/read-all`
- `/user/zhanneixiaoxi/tixing-shezhi/chaxun`
- `/user/zhanneixiaoxi/tixing-shezhi/shezhi`
- `/user/zhanneixiaoxi/weidu-count`
- `/user/zhichuanqianming`
- `/user/zhichuanqueren`
- `/user/ziyuan_chucunbao/kaitong`
- `/user/ziyuan_chucunbao/qingli_yujing`
- `/user/ziyuan_chucunbao/zhuangtai`
- `/user/ziyuan_chucunbao/zidongxufei`

**wechatpay**（支付-微信）— 2 条

- `/wechatpay/order/create`
- `/wechatpay/order/status`

**xieyi**（协议）— 3 条

- `/xieyi/huoqu`
- `/xieyi/jiage`
- `/xieyi/zhuangtai` `[实证]`

### A.2 前端路由字面量（非 API）

- `/home`
- `/chat-duo`
- `/manju`
- `/api`
- `/apidoc`
- `/pricing`
- `/about`
- `/privacy`
- `/terms`
- `/refund`
- `/wode`
- `/xiazai`
- `/dailishang`
- `/lzz`
- `/dl`
- `/weikaitong`
- `/yumingqianyi`


> 合计去重路径：260 条（含登录模块与 1 条补充接口）。实际 API 数量可能更多：懒加载 chunk 中可能还有未提取的路径。
