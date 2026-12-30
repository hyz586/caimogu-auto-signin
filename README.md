# 采蘑菇自动签到机

采蘑菇论坛（caimogu.cc）自动签到工具，每天自动在指定板块回复帖子，获取活跃度。

## 功能

- 自动登录采蘑菇论坛并回复帖子
- 图形界面（GUI）：登录设置、设置 AI、签到、测试、开机自启一键操作，日志实时滚动
- **自动重登**：保存账号密码后，登录令牌到期（或剩余 3 天内）自动重新登录，不用每 7 天手动扫一次
- 支持 OpenAI 兼容 API 生成评论，或本地模板模式
- 自动跳过置顶帖和水帖
- 防重复机制：同一天多次运行不会重复回复，跨天 30 天内不重复
- 评论质量评分（0-100 分，六维度评估）
- 评论重复检测（n-gram + Jaccard 相似度，对比 7 天历史）
- 状态机管理帖子生命周期
- UNKNOWN 状态自动恢复，过期自动清理
- 关键问题弹窗通知
- 单实例锁，防止多实例并发冲突
- 支持开机自启动
- 随机延迟模拟真人行为

## Windows 日常使用

推荐使用图形界面（exe 版双击即开；源码版运行 `python caimogu_signin.py --gui`）：

1. 点击【登录设置】，填入采蘑菇账号和密码保存（密码用 Windows DPAPI 加密存 creds.enc）。令牌到期或剩余 3 天内会自动重新登录，不用每周手动登一次。
2. 点击【设置 AI】，填入 Key、接口地址和模型；不使用 AI 可跳过。
3. 点击【测试评论】预览评论生成效果，这一步不会实际发帖。
4. 点击【立即签到】执行自动签到，窗口下方实时滚动运行日志。
5. 点击【开机自启】开启后，开机时自动在后台完成签到，不弹窗口。

账号还没设过密码、只能用微信/扫码登录时，【登录设置】对话框底部有「改用浏览器手动登录（兜底）」按钮可以临时救急；之后建议尽快去网站补个密码，让自动重登能生效。

以上操作也都可以用命令行完成，见下文。

## 环境要求与安装

源码版需要：

- Windows 10/11
- Python 3.8+
- Playwright + Chromium

安装依赖：

```powershell
pip install -r requirements.txt
playwright install chromium
```

## 命令行使用

```powershell
python caimogu_signin.py             # 执行自动签到
python caimogu_signin.py --gui       # 启动图形界面
python caimogu_signin.py --login     # 配置登录（浏览器手动登录，兜底）
python caimogu_signin.py --set-creds # 设置自动登录的账号密码
python caimogu_signin.py --clear-creds # 删除保存的登录凭证
python caimogu_signin.py --set-ai    # 设置 Key、接口地址与模型
python caimogu_signin.py --test      # 测试评论生成效果，不会实际发帖
python caimogu_signin.py --auto      # 后台静默签到（开机自启调用）
python caimogu_signin.py --help      # 显示帮助
```

### 自动重登（V3.7.0）

站点下发的登录令牌有效期固定约 7 天，且**不会因为每天签到而滚动续期**，所以过期后必须重新登录。配置一次账号密码即可免去每周手动登录：

```powershell
python caimogu_signin.py --set-creds
```

之后每次运行签到前，程序会自动检查令牌状态：

| 令牌状态 | 行为 |
|----------|------|
| 已过期 | 自动用保存的账号密码登录，成功后继续签到 |
| 剩余 ≤ 3 天 | 提前自动登录，换一个新令牌，避免"到期当天才发现" |
| 剩余 > 3 天 | 正常签到，不动账号密码 |

账号密码用 Windows DPAPI 加密存到 `creds.enc`，与 `api_key.enc` 同一套机制，只对当前 Windows 用户可解，**绝不会明文写进 `config.json`**。删除凭证：

```powershell
python caimogu_signin.py --clear-creds
```

安全约束（有意为之，避免触发站点风控）：

- 单次运行最多自动登录一次，绝不循环重试
- 登录页出现图形验证码立即停手，转为人工登录
- 登录被拒（如密码错误）只报告站点原文，不反复尝试
- 自动登录失败时弹窗提示，并引导用【登录设置】手动处理

## 配置说明

编辑 `config.json`：

```json
{
  "circle_url": "https://www.caimogu.cc/circle/308.html",
  "reply_count": 3,
  "min_delay": 8,
  "max_delay": 20,
  "headless": true,
  "page_timeout_ms": 90000,
  "ai_base_url": "https://token.sensenova.cn/v1",
  "ai_model": "deepseek-v4-flash"
}
```

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `circle_url` | 签到板块网址 | 多人运动圈 |
| `reply_count` | 每天回复数量 | 3 |
| `min_delay` / `max_delay` | 每条回复间隔（秒） | 8-20 |
| `headless` | 是否无头模式 | true |
| `page_timeout_ms` | 页面超时时间（毫秒） | 90000 |
| `ai_base_url` | OpenAI 兼容 API 地址 | DeepSeek 官方 |
| `ai_model` | 模型名 | deepseek-chat |

## 设置 AI 接口

推荐在图形界面点【设置 AI】，一次完成 Key、接口地址和模型设置；也可以运行：

```powershell
python caimogu_signin.py --set-ai
```

Key 会使用 Windows DPAPI 加密保存到 `api_key.enc`，绑定当前 Windows 用户。接口地址和模型写入 `config.json`。也可以只设置环境变量：

```powershell
$env:CAIMOGU_AI_API_KEY = "你的Key"
```

环境变量的优先级高于 `api_key.enc`（旧变量名 `CAIMOGU_DEEPSEEK_API_KEY` 仍然兼容）。

### 更换接口和模型

脚本调用 OpenAI 兼容的 `/chat/completions` 接口。只要服务商提供这种接口，填入它的地址和模型名即可，没有固定服务商限制。一个 Key 对应一个 `ai_base_url`。

DeepSeek 官方示例：

```json
{
  "ai_base_url": "https://api.deepseek.com/v1",
  "ai_model": "deepseek-chat"
}
```

商汤日日新示例：

```json
{
  "ai_base_url": "https://token.sensenova.cn/v1",
  "ai_model": "deepseek-v4-flash"
}
```

## 评论生成机制

- **AI 模式**：根据帖子标题和正文生成自然回复
- **模板模式**：未配置 API Key 时自动使用
- 两种模式都会先判断帖子是否适合回复，`SKIP` 的帖子不会回复

## 防重复

- 每天已回复的数量记录在 `replied_posts.json`
- 同一天多次运行只补剩余数量
- 完成当天目标后自动跳过
- 跨天 30 天内不重复回复同一帖子
- 提交结果无法确认时进入待验证队列，不盲目重复提交

## 文件说明

核心文件：

| 文件 | 用途 |
|------|------|
| `caimogu_signin.py` | 主程序源码 |
| `config.json` | 配置文件 |
| `requirements.txt` | Python 依赖 |
| `打开主界面.bat` | 启动图形界面 |
| `test_v33.py` / `test_v36.py` / `test_v37.py` | 离线验收测试（不访问网络） |
| `cmg-debug.spec` | exe 打包调试配置 |

运行生成的数据：

| 文件 | 用途 |
|------|------|
| `auth_state.enc` | 加密登录状态，请勿分享 |
| `api_key.enc` | 加密 API Key |
| `creds.enc` | 加密的自动登录账号密码（`--set-creds` 生成），请勿分享 |
| `replied_posts.json` | 回复记录与执行详情 |
| `signin_log.txt` | 签到日志 |
| `daily_report.json` | 每日签到报告 |
| `signin.lock` | 单实例锁，运行后自动生成 |

## 常见问题

**登录状态失效怎么办？**

已配置账号密码（`--set-creds`）时程序会自动重新登录，一般无需人工介入。没配置或自动登录失败时：在图形界面点【登录设置】保存账号密码，或运行 `python caimogu_signin.py --set-creds`。账号没设过密码只能用微信/扫码的话，先在【登录设置】里点「改用浏览器手动登录（兜底）」救急，之后去网站补个密码即可。建议直接 `python caimogu_signin.py --set-creds` 配一次，以后就不用每周手动登录了。

**如何取消开机自启动？**

在图形界面再点一次【开机自启】按钮即可关闭。

**想改每天回复数量？**

用记事本打开 `config.json`，修改 `reply_count`。

**想改签到板块？**

修改 `config.json` 中的 `circle_url`。

**想看浏览器运行过程？**

把 `config.json` 中的 `headless` 改成 `false`。

**提示未安装 Playwright？**

执行：

```powershell
pip install -r requirements.txt
playwright install chromium
```

**出问题时排查哪些文件？**

优先查看 `signin_log.txt` 和 `daily_report.json`。

**第一次运行很慢？**

第一次需要初始化浏览器内核，之后会快很多。

## 安全与账号保护

- 登录 Cookie 和 API Key 都使用 Windows DPAPI 加密保存。
- `--set-creds` 保存的账号密码同样用 Windows DPAPI 加密（`creds.enc`），与 API Key 同级保护，绝不写入 `config.json`。
- 自动登录只提交到站点官方登录接口，且单次运行最多一次；出现图形验证码立即停止转人工。
- 账号密码保存在本机有理论上的泄露风险（恶意软件可尝试解密），请自行权衡是否使用；不使用也完全不影响原有手动登录流程。
- 登录 Cookie 精简为站点功能 Cookie 白名单（`cmg_token`、`CAIMOGU`），第三方广告和统计 Cookie 会被过滤。
- 加密文件只允许当前 Windows 用户、SYSTEM 和管理员读取。
- 加密文件绑定当前 Windows 用户和这台电脑，复制到其他电脑或用户后无法解密。
- 如果旧版 `config.json` 仍包含 `deepseek_api_key` 明文 Key，新版首次运行会自动加密迁移并清空该字段。
- 旧版 `deepseek_base_url` / `deepseek_model` 配置项已更名为 `ai_base_url` / `ai_model`（接口本身是通用的 OpenAI 兼容格式，不限于 DeepSeek），首次运行会自动迁移，无需手动修改。

## Windows 免安装版

不使用 Python 的用户直接双击 `caimogu-auto-signin.exe` 打开图形界面，按界面按钮操作即可（首次使用：登录设置 → 设置 AI（可选）→ 立即签到）。

在 exe 所在目录放置 `打赏二维码.png`，界面右上角会显示收款码。

命令行参数在 exe 上同样可用（`--login`、`--set-creds`、`--clear-creds`、`--set-ai`、`--test`、`--auto` 等）。

## 更新记录

### V3.7.1（2026-12-30）

- 修复登录态误判导致 Cookie 被清空覆盖的问题：站点个人中心真实地址为 `/user/my/setting.html`，旧地址 `/user/setting.html` 未登录也不跳转 URL，现改为同时校验浏览器内 `cmg_token` 与页面个人资料内容。
- 防止空登录态覆盖有效 `auth_state.enc`：新状态缺少 `cmg_token` 时拒绝覆盖已有登录文件。
- 自动登录兜底补全：本地无 `auth_state.enc` 或缺少 `cmg_token` 但已保存账号密码时，先自动登录再签到；回帖被服务端判定未登录（`AUTH_EXPIRED`）时自动重登一次并继续签到。
- 修复 PyInstaller 打包版浏览器路径：Playwright 新版在 frozen 模式默认 `PLAYWRIGHT_BROWSERS_PATH=0` 会去临时目录找浏览器，现显式优先使用程序旁 `playwright-browsers` 或系统 `ms-playwright` 目录，并在 Chromium 缺失时回退系统 Edge。

### V3.7.0

- 新增账号密码自动重登：`--set-creds` 保存凭证（DPAPI 加密存 `creds.enc`），令牌过期或剩余 ≤ 3 天时自动重新登录，不用每周手动登录。
- 签到前的登录预检与签到中的服务端校验失败，都会先尝试一次自动登录再决定是否转人工。
- 自动登录安全约束：单次运行最多一次、出现图形验证码立即停手、被拒只报告站点原文。
- 新增 `--clear-creds` 删除凭证；GUI 状态栏显示自动重登是否已配置（含账号）。
- GUI【登录设置】对话框：保存/删除账号密码为主入口，浏览器手动登录降级为对话框内的兜底按钮。
- 新增 `test_v37.py` 离线验收测试（48 项，不访问网络）。

### V3.6.0（2026-09-20）

- 签到前先本地检查令牌有效期：已过期直接提示并退出，不再白启动浏览器（省约 40 秒）。
- 令牌剩余不多于 2 天时每天弹窗提醒一次重登（此前预警只写在日志里，后台模式看不到）。
- AI Key 失效（401/403）时立即弹窗提醒，本次运行剩余帖子自动改走模板模式，不再逐帖白试。
- 429 限流优先遵守服务端 Retry-After；连续 3 次 429 后本次运行停用 AI，不硬撞限流。
- AI 输出被截断（finish_reason=length）时自动放大 max_tokens 重试一次。
- AI 失败后的兜底回复只允许"带帖子细节"的模板，提不出细节就跳过该帖（少回一条），不再发与帖子无关的万能句。

## 免责声明

本工具仅供学习交流使用，请遵守论坛规则，合理使用。使用本工具产生的一切后果由使用者自行承担。

## License

[MIT](LICENSE)
