# ins2mail：Instagram 关注更新 → 163 邮箱

**只要一个 GitHub 账号。** 不花钱、不买服务器、不在本机装软件、本机不用挂梯子、电脑也不用开机。
每轮 GitHub Actions 在自己的 Ubuntu 机器上临时起一个 RSSHub 容器，抓完就销毁，然后把新帖发到你的 163 邮箱。

```
.
├── .github/workflows/
│   ├── ins2mail.yml          # 主：每小时一轮，runner 内起 RSSHub（唯一必需）
│   └── ins2mail-remote.yml   # 备：抓外部 RSSHub，手动触发，以后有 VPS 再用
├── accounts.txt              # 关注的 Instagram 账号，一行一个
├── ins2mail.py               # 主程序，授权码走 Secrets
├── requirements.txt
├── state/seen.json           # 去重状态，由 Actions 自动提交
└── .env.example              # 本地调试用，可忽略
```

## 抓取模式：只有 cookie 一条路（2026-12 实测）

现行 RSSHub 镜像里：

| 路由 | 状态 |
| --- | --- |
| `/instagram/user/:用户名` | **唯一可用**，但必须提供 `INSTAGRAM_COOKIE`，否则直接 503 `ConfigNotFoundError` |
| `/instagram/2/user/:用户名` | 已删除，访问报 404 |
| `/picuki/profile/:用户名` | 存在但跑不通：新版改为抓 tikvib.com 并依赖 Playwright 无头浏览器，官方镜像里没装，报 `Executable doesn't exist`；上游还返回 403 |
| 公共实例 `rsshub.app` | 对所有非浏览器请求返回 403，并声明仅用于测试 |

所以：**必须有 Instagram 登录后的 cookie**，`sessionid` + `ds_user_id` 两项，存进 Secret `INSTAGRAM_COOKIE`。没有 cookie 就取不到任何 Instagram 内容，这不是配置问题。

> cookie 需要一个能打开 instagram.com 的环境去取一次（手机浏览器 + 梯子、或公司/朋友电脑都行），取到后填进 Secret 即可长期使用，后续 Actions 每轮自动跑，不再需要你能访问 Instagram。

---

## 详细步骤

### 第 1 步：开 163 的 SMTP，拿授权码

1. 浏览器登录 `mail.163.com`
2. 顶部「设置」→「POP3/SMTP/IMAP」
3. 找到 **SMTP 服务**，点「开启」，按提示扫码或发短信验证
4. 页面弹出 **16 位授权码**（字母数字混合），复制存好——**只显示这一次**，关掉就找不回，只能重新生成
5. 顺手做两件事：把这个发件地址加进通讯录；在「反垃圾设置」里把自家地址加白名单，否则自己发给自己也常进垃圾箱

> 这个授权码不是你的邮箱登录密码，是专门给客户端用的。

### 第 2 步：取 Instagram cookie（必须）

用一个能打开 instagram.com 的环境（手机浏览器挂梯子、公司电脑、朋友的电脑都行），**建议新注册的小号**，别用主号——Actions 每轮出口 IP 都不同，等于同一账号在全世界跳着登录，主号容易被要求验证。

1. 浏览器登录 `instagram.com`，按 F12 打开开发者工具
2. 切到 **Network** 面板，过滤框输入 `i.instagram.com`
3. 刷新页面，点左边任一请求 → **Headers** → 往下找 **Request Headers** → **Cookie**
4. 里面很长，只需要复制两段：`sessionid=xxxxx` 和 `ds_user_id=xxxxx`，拼成
   ```
   sessionid=xxxxx; ds_user_id=xxxxx
   ```
   中间用英文分号和空格隔开

### 第 3 步：建 GitHub 仓库

1. 打开 `github.com`，右上角 **+** → **New repository**
2. Repository name 填 `ins2mail`
3. 选 **Public**（私有库每月只有 2000 Actions 分钟，每小时一轮约 1440 分钟，没余量）
4. 下面的 Add README / .gitignore / license **全部不勾**，保持空仓库
5. **Create repository**

### 第 4 步：把文件传上去

**方式 A：装 Git（推荐，一次搞定）**

```powershell
winget install --id Git.Git -e
```

装完重开一个终端：

```bash
cd C:\Users\Administrator\Doubao\chats\2026-12-09\new-chat\ins2mail-actions
git init
git add -A
git commit -m "init"
git remote add origin https://github.com/你的用户名/ins2mail.git
git branch -M main
git push -u origin main
```

推送时弹出浏览器，登录 GitHub 授权即可。

**方式 B：网页上传（不装任何东西）**

1. 先在资源管理器里打开「查看」→ 勾上 **隐藏的项目**，否则看不到 `.github` 这个文件夹，漏了它整个自动化都不会跑
2. 仓库页面点 **Add file** → **Upload files**
3. 把 `ins2mail-actions` 里的**所有内容**（不是外层文件夹本身）拖进去，包括 `.github`
4. 底部 **Commit changes**
5. 传完核对仓库首页：应该同时看到 `.github`、`accounts.txt`、`ins2mail.py`、`requirements.txt`、`state` 五项

如果拖拽总是丢 `.github`，改用兜底办法：仓库页面 **Add file** → **Create new file**，文件名框里直接输入 `.github/workflows/ins2mail.yml`（GitHub 会自动建目录），把本文件内容粘进去，提交。

### 第 5 步：加 Secrets

仓库 → **Settings** → 左侧 **Secrets and variables** → **Actions** → 右侧绿色 **New repository secret**，逐个添加（名字必须一字不差，全大写）：

| Name | Secret | 什么时候要 |
| --- | --- | --- |
| `SMTP_USER` | `你的账号@163.com` | 必填 |
| `SMTP_PASS` | 第 1 步的 16 位授权码 | 必填 |
| `INSTAGRAM_COOKIE` | `sessionid=xxx; ds_user_id=xxx` | 仅 cookie 模式 |
| `MAIL_TO` | 收件地址，可留空 | 可选，留空发给自己 |

### 第 6 步：填关注列表

仓库里点 `accounts.txt` → 右上角铅笔图标 → 一行一个用户名（不带 @，不要贴主页链接）：

```
nasa
natgeo
你关注的人
```

→ **Commit changes** → 下方 **Commit changes** 确认。

### 第 7 步：先测发信通道

这一步能省掉后面大量排查时间。

1. 打开 `.github/workflows/ins2mail.yml` → 铅笔编辑
2. 找到 `run: python ins2mail.py`，改成 `run: python ins2mail.py --test-mail`
3. Commit
4. 仓库顶部 **Actions** → 左侧点 **ins2mail** → 右侧 **Run workflow** → 绿色按钮
5. 等 20 秒，日志出现「测试邮件已发送到 xxx@163.com」
6. 去 163 收信（找不到就看垃圾箱）。收到了说明授权码和地址都对
7. 把命令改回 `run: python ins2mail.py`，再 Commit 一次

### 第 8 步：跑第一轮正式抓取

**Actions** → **ins2mail** → **Run workflow**。等 2–3 分钟，日志正常长这样：

```
RSSHub 就绪，用时 40 秒
[nasa] 首次收录，索引 12 条（不发信）
状态文件已更新
没有新内容
```

**这一轮不发邮件是设计如此**：第一次见到某个账号只建索引，避免一次性收到几百条历史帖。之后的新帖才会推。

### 第 9 步：等它自己跑

`schedule` 已配好每小时第 17 分。**GitHub 免费调度会延迟 5–20 分钟，第一次自动触发可能等一两个小时**，不是坏了。

---

## cookie 失效会自动发告警

不用等你发现「怎么没邮件了」。每个账号的连续失败次数记在 `state/seen.json` 的 `failures` 里：

- 连续失败达到 `ALERT_AFTER` 轮（默认 3 轮 ≈ 3 小时）→ 发一封 `【ins2mail 告警】Instagram 抓取连续失败` 到 163，正文写清哪个账号、失败了几次、最近一次成功是什么时候、最近一次报错，并附上重抓 cookie 的三步；
- 同一告警 12 小时内不重复（`ALERT_COOLDOWN_HOURS`）。修好之前，每 12 小时提醒一次，不会每小时轰炸；
- 一旦抓到内容，失败计数立刻清零，不打扰你。

告警阈值可以按需调：想更早发现就 `ALERT_AFTER: "2"`，想更安静就 `"6"`。

## 关于 cookie 的存放

cookie 只存在两个地方之外的**任何地方都不存在**：

- GitHub Secrets 里的 `INSTAGRAM_COOKIE`（加密，日志里自动打星号）；
- 运行时以环境变量注给临时的 RSSHub 容器，容器跑完即销毁。

脚本不写 cookie 到磁盘，仓库里的 `.env.example` 只有占位符，状态文件只记 guid 和失败计数。存档包里也核对过没有真实 cookie。

---

## 排错

| 日志现象 | 处理 |
| --- | --- |
| `RSSHub 未能启动` | 看下面打印的容器日志；多数是缓存损坏，重跑一次 |
| `feed 为空` | cookie 失效 / 该模式被限流。cookie 模式换新 cookie，或把 `ROUTE_MODE` 改成 `picuki` |
| `404 路由不存在` | `accounts.txt` 里用户名拼错，或账号已改名、注销、设成私密 |
| `HTTP 429` | 请求太密，cron 降到每天 2–4 次 |
| `SMTPAuthenticationError` | 用了登录密码而不是授权码，或没开 SMTP 服务 |
| 邮件进垃圾箱 | 发件人加白名单；`MAX_ITEMS` 调到 10，一封少放几条 |
| 明明有新帖却没邮件 | 先去 Actions 看这轮是否成功；成功但「没有新内容」说明状态库已记录过这条 |
| 定时任务不跑了 | 仓库 60 天无提交会被 GitHub 停用，`state/heartbeat.txt` 每月自动打卡防这个；也可去 Actions 点 Enable |
| 想不发信只看抓到什么 | 命令改成 `python ins2mail.py --dry-run` |
| 收到告警邮件了 | cookie 过期了。按邮件里的三步重抓 `sessionid` + `ds_user_id`，更新 Secret `INSTAGRAM_COOKIE`，再手动跑一轮 |

## 成本

0 元。公开仓库 Actions 分钟不计费。唯一持续成本是 cookie 失效时手动换一次（picuki 模式连这个都没有）。