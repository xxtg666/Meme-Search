# 吊图一堆 (Meme-Search)

自托管的智能梗图收集、搜索与管理系统。自动从 Discord 频道、帖子与论坛（Forum）增量抓取梗图，调用 OpenAI 兼容多模态模型提取标题、图中文字、描述与标签，提供毫秒级中文全文检索、视觉+标签混合找相似、免登录实时进度面板与现代化管理后台。

---

## 1. 功能简介

- **Discord 增量抓取与单消息多图解析**：支持普通频道、子区帖子（Thread）和论坛频道（Forum 自动枚举活跃与公开归档子帖）；按来源独立控制**单消息多图合并**开关，可将同一条消息中的多张连续截图或对比图作为一组整体分析。
- **AI 多模态分析**：兼容 OpenAI `/chat/completions` 接口（Gemini、GPT-4o、Claude 反代等），内置长图自动切片重叠、动图抽帧、超大图自适应压缩与非 JSON 模式自动降级；支持单图/多图双套提示词与人工编辑保护。
- **强力中文搜索、以图搜图与两层找相似**：基于 SQLite FTS5 二元组（Bigram）+ 单字（Unigram）混合分词，支持布尔组合、排除词、精确短语、标签同义词别名展开、仅搜图中文字/标题；内置纯 Python 感知哈希（pHash / dHash）内存索引，支持拖拽/粘贴**以图搜图**，以及**全资产画面相似（pHash + dHash 联合匹配）+ IDF 加权标签相似**两层**找相似**。
- **高质感舒适前台体验**：温润深浅双主题与居中宽幅低密度双层顶栏，支持**卡片瀑布流**（3–4 列大间距，按缩略图比例预留占位零跳动）与**紧凑瀑布流**（2–5 列自然长宽比紧密排列，不裁切方块）双视图；首页卡片极简呈现（标题置顶于图片上方，图片画面纯净无按钮遮挡，不平铺 OCR 文字与描述，点击进入灯箱查看完整信息），卡片右下角与标签同行整合 `···` 操作菜单（复制图片 / 找相似 / 收藏 / 下载原图 / 复制文字 / 分享链接 / 一键**纵向拼成长图**）；支持大体积 GIF/APNG 自动生成动态 WebP 悬停预览与剧透/NSFW 毛玻璃遮罩。
- **免登录实时进度面板（`GET /api/status`）**：无需登录管理员，前台顶栏点击「进度」按钮即可打开实时进度弹窗，查看图库收录概览、Discord 抓取进度、AI 分析速率与**预计剩余时间（ETA）**及维护任务进度（接口与弹窗严格脱敏，**不暴露 Discord 频道名**、内部错误日志、堆栈或密钥）。
- **单张梗图分享页 `/m/{id}`**：服务端注入 OpenGraph / Twitter Card 标签，粘贴到 Discord、Telegram、X 等平台即可展示大图卡片预览（敏感内容自动隐藏预览图）；主页与分享页均不展示任何图片来源链接或管理后台入口。
- **一站式管理后台 `/admin`**：管理员直接访问 `/admin` 登录后台，日常配置与运维全部在网页完成，支持热生效系统设置、批量导入（本地文件 / 远程直链带 SSRF 防护 / 单条 Discord 消息）、合并/拆分/组内拖拽重排、标签重命名与别名治理、疑似重复并排对比裁决、墓碑管理、全量 JSON 导出，以及带**预计剩余时间（ETA）**的顶栏状态条与增量日志抽屉。

### 界面预览

> 截图位置（部署后可替换为实际运行截图）：
> - `docs/screenshots/home.png` —— 前台瀑布流搜索页（双层低密度顶栏 / 标题置顶极简卡片 / 免登录实时进度入口）
> - `docs/screenshots/progress.png` —— 前台免登录实时进度弹窗（图库概览 / 抓取与 AI 速率 ETA）
> - `docs/screenshots/lightbox.png` —— 多图灯箱预览、完整文字与描述、一键拼长图
> - `docs/screenshots/admin-memes.png` —— 管理后台顶栏实时进度条（含 ETA）与梗图管理
> - `docs/screenshots/admin-tools.png` —— 来源树、疑似重复并排对比与系统设置

---

## 2. 快速开始

### 环境要求

- Python **3.10 – 3.13**（无需 Node.js 前端构建链，零外部系统依赖）

### 本地直接运行

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 启动服务（默认监听 http://0.0.0.0:5000，所有运行数据存放在 ./data）
python backend.py
```

1. **获取管理密钥**：首次启动且未配置密钥时，程序会自动生成 32 字节随机管理密钥写入 `data/.admin_key`，并在**控制台醒目打印一次**。
2. **登录管理后台**：主页不展示后台入口按钮，管理员请直接在浏览器访问 `http://localhost:5000/admin`，粘贴控制台打印的管理密钥登录（登录状态通过 HMAC 签名的 `HttpOnly` Cookie 长期保持）。
3. **填写运行配置**：切换到 **「系统设置」** Tab，填入 `DISCORD_BOT_TOKEN`、`OPENAI_API_BASE`、`OPENAI_API_KEY`、`OPENAI_MODEL`（如需代理可填 `PROXY_URL`），保存后**立即热生效**，无需重启；可点击「测试 Discord」和「测试 AI」验证连通性。
4. **添加抓取来源**：切换到 **「来源与导入」** Tab，点击「批量添加」，每行粘贴一个 Discord 频道/帖子/论坛链接进行预检，必选**「单消息多图合并」**开或关后确认添加；也可直接拖拽上传本地图片或粘贴图片直链入库。
5. **查看实时进度与预计剩余时间（ETA）**：
   - **免登录公开进度面板（前台）**：普通访客无需登录管理员，点击前台顶栏右侧 **「进度」** 按钮即可打开实时进度弹窗（数据来自公开脱敏接口 `GET /api/status`，不暴露频道名、原始日志或密钥），实时查看图库概览（已收录 / 待分析 / 失败）、Discord 抓取进度、AI 分析速率与预计剩余时间以及维护任务进度；弹窗关闭时后台低频刷新状态圆点，打开时自动高频轮询，页面不可见时自动暂停。
   - **管理后台状态条与详细日志（`/admin`）**：访问 `/admin` 登录后，顶栏状态条同样展示 **Discord 抓取**、**AI 分析队列**、**维护任务** 三条独立进度轨道，点击可展开增量日志抽屉（支持滚动锁定与文字复制）；未登录时后台登录页底部提供返回前台查看图库与进度的快捷入口。
   - **预计剩余时间（ETA）计算规则**：**AI 分析队列**根据最近 10 分钟（最多 50 条）的实际完成速度动态计算速率与**预计剩余时间**（例如显示 `· 约 4.2 张/分钟 · 预计剩余 9 分钟`；样本不足 3 条时显示 `· 预计剩余 估算中…`；队列暂停或空闲时不显示）。**维护任务**（补全缩略图与哈希、重算疑似重复、重建索引、清理孤立文件）按当前任务已完成数与已用时间估算剩余时间；Discord 抓取因频道历史总消息数未知，仅展示当前来源与批次扫描计数，不估算剩余时间。

---

## 3. 配置说明与 Docker 部署

配置分为**启动配置**（环境变量或 `.env`，修改后需重启）和**运行配置**（存储在 SQLite `system_settings` 表，后台随时修改并立即生效）。没有 `.env` 文件也能直接以默认值启动。

### 3.1 启动配置（`.env` 或环境变量）

可复制 `.env.example` 为 `.env` 按需修改（内置轻量解析器自动读取，不覆盖已存在的系统环境变量）：

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `HOST` | `0.0.0.0` | HTTP 监听地址 |
| `PORT` | `5000` | HTTP 监听端口 |
| `DATA_DIR` | `./data` | 运行数据目录（相对路径按 `backend.py` 所在仓库根目录解析） |
| `ADMIN_SECRET_KEY` | 空 | 管理后台密钥。优先读取此环境变量；为空时读取 `data/.admin_key`；两者都未设置（或等于旧版默认占位串）时自动生成随机密钥写入 `data/.admin_key`。修改环境变量或 `data/.admin_key` 后重启生效，所有旧浏览器会话会自动失效 |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | 信任的反向代理 IP（用于解析 `X-Forwarded-Proto` 与 `X-Forwarded-For`；容器网络或 Cloudflare Tunnel 可设为代理网段或 `*`） |

### 3.2 运行配置注册表（后台「系统设置」页）

以下配置均可在 `/admin` 的「系统设置」页直接修改并热生效：

- **环境变量锁定规则**：若系统环境变量或 `.env` 中存在与下表**同名且非空**的变量，则以环境变量为准，后台对应表单项会自动变为只读并标注“由环境变量锁定”。
- **密钥打码保护**：标记为敏感（Secret）的字段在读取接口中仅返回 `前3位****后4位`（长度 `≤ 8` 时全打码为 `********`）；后台保存设置时将密钥框留空即表示不修改原值。

| 配置键（Key） | 类型 | 默认值 | 范围 | 敏感 | 说明 |
|---|---|---|---|---|---|
| `DISCORD_BOT_TOKEN` | `str` | `""` | — | 是 | 用于抓取频道与帖子消息的 Discord Bot Token |
| `OPENAI_API_BASE` | `str` | `https://api.openai.com/v1` | — | 否 | OpenAI 兼容接口地址（不含 `/chat/completions`） |
| `OPENAI_API_KEY` | `str` | `""` | — | 是 | OpenAI 兼容接口密钥（更新后若 AI 队列因鉴权失败暂停会自动恢复） |
| `OPENAI_MODEL` | `str` | `gemini-2.5-pro` | — | 否 | 用于视觉分析的多模态模型名称 |
| `PROXY_URL` | `str` | `""` | — | 否 | HTTP / SOCKS 代理地址，留空表示不使用代理（修改后平滑热替换连接池） |
| `PUBLIC_BASE_URL` | `str` | `""` | — | 否 | 分享页 `/m/{id}` 生成绝对链接的前缀（如 `https://meme.example.com`）；留空则从请求头自动推断 |
| `FETCH_INTERVAL_MINUTES` | `int` | `30` | `5–1440` | 否 | 定时增量同步 Discord 来源的间隔时间（分钟） |
| `DOWNLOAD_CONCURRENCY` | `int` | `8` | `1–32` | 否 | 同时下载图片的最大并发数 |
| `AI_CONCURRENCY` | `int` | `3` | `1–16` | 否 | 同时调用 AI 分析的最大并发数 |
| `MAX_RETRY_ATTEMPTS` | `int` | `10` | `1–50` | 否 | AI 临时失败后的最大退避重试次数（5m → 15m → 1h → 4h） |
| `SIMILAR_THRESHOLD` | `int` | `8` | `0–12` | 否 | 后台「整理工具」显示的疑似重复 pHash 汉明距离上限 |
| `PROMPT_SINGLE` | `text` | `""` | — | 否 | 自定义单图分析提示词；留空使用内置 `app/prompts/single.md` |
| `PROMPT_MULTI` | `text` | `""` | — | 否 | 自定义多图分析提示词；留空使用内置 `app/prompts/multi.md` |

### 3.3 Docker 部署

容器化部署**只需挂载 `./data` 一个目录**，数据库、原图、缩略图、日志与密钥全部持久化在其中。

使用 Docker Compose（推荐，`.env` 可选，不建 `.env` 也可直接启动）：

```bash
docker compose up -d --build

# 首次启动查看自动生成的管理密钥
docker compose logs meme-search
```

或直接使用 `docker run`：

```bash
docker build -t meme-search .
docker run -d \
  --name meme-search \
  --restart unless-stopped \
  -p 5000:5000 \
  -v "$(pwd)/data:/app/data" \
  meme-search
```

---

## 4. 从旧版（v1）升级

如果你正在运行重构前的旧版（根目录含 `config.py`、`memes.db`、`uploads/`、`memes.txt`），按以下四步原地升级：

```bash
mv config.py config.old.py          # 改过 config.py 的用户
mv prompt.md prompt.old.md          # 改过 prompt.md 的用户（没改过可跳过）
git pull
python backend.py
```

> 说明：若升级前未手动重命名，工作区仍残留未提交的旧格式 `config.py` 或 `prompt.md`，启动时同样会自动识别并迁移。整个迁移流程幂等且在事务内执行，中途中断后重跑安全无损。

### 启动后会自动完成以下迁移工作

1. **数据库备份与迁移**：先将旧 `memes.db` 完整备份为 `data/memes.db.pre_v2.bak`，再移至 `data/memes.db`（支持识别旧配置中的自定义 SQLite `DB_URL`）。
2. **无损移动图片目录**：将 `./uploads` 移至 `data/uploads`，**所有旧图片保持原文件名与梗图 `id` 不变**，不影响外部已引用的链接或 CDN 缓存。
3. **导入配置与提示词**：用 `ast` 安全解析 `config.old.py`（不执行代码），仅导入你修改过的配置项（自动过滤旧版占位符、默认代理 `http://127.0.0.1:7890` 等），旧 `ADMIN_SECRET_KEY` 写入 `data/.admin_key`；`prompt.old.md` 会与旧版基线做规范化哈希比对，**只有确实改动过**才会写入自定义 `PROMPT_SINGLE`。
4. **导入来源并提示确认**：读取 `memes.txt` 导入为启用来源，默认关闭多图合并（`merge_message_images=false`），并在后台「来源与导入」页顶部显示一次性确认条，方便按频道逐一开启多图合并。
5. **清洗记录与归档报告**：原 `success` 记录直接保留（从 `discord_` 文件名中的附件 Snowflake 解码真实原帖时间 `posted_at`），其余未完成记录清空“待分析”等旧占位文本重新入队；旧表重命名为 `_legacy_meme_images` 保留；旧配置文件自动追加 `.migrated` 后缀，并在 `data/logs/migration_report.txt` 输出迁移报告。
6. **自动回填与首次同步补全**：启动后后台自动运行一次「补全缩略图与哈希」任务（进度在后台顶栏可见）；首次同步 Discord 频道时，命中已有附件 ID 的旧记录**不会重复下载图片或重调 AI**，仅静默补全精确的消息链接、消息配文与发帖时间。

---

## 5. 创建与配置 Discord Bot

1. 打开 [Discord Developer Portal](https://discord.com/developers/applications)，点击 **New Application** 创建应用。
2. 进入左侧 **Bot** 页面：
   - 点击 **Reset Token** 生成并复制 Bot Token，填入「吊图一堆」后台的 `DISCORD_BOT_TOKEN`。
   - 向下滚动到 **Privileged Gateway Intents**，**务必开启 `MESSAGE CONTENT INTENT`** 并保存（未开启时将无法读取普通消息中的图片附件、Embed 与配文；可在后台设置页点击「测试 Discord」一键检查该开关状态）。
3. 进入左侧 **OAuth2 → URL Generator**：
   - **SCOPES** 勾选 `bot`。
   - **BOT PERMISSIONS** 勾选：
     - `View Channels`（查看频道）
     - `Read Message History`（读取消息历史，抓取频道、子区帖子与 Forum 归档子帖均需此权限）
4. 复制底部生成的邀请链接，在浏览器打开并将 Bot 邀请至目标服务器。若要抓取私密频道，请在该频道的权限设置中显式添加该 Bot 并授予上述两项权限。

---

## 6. 反向代理、HTTPS 与 Cloudflare CDN

### 6.1 反向代理与 `FORWARDED_ALLOW_IPS`

后端默认启用 `uvicorn(..., proxy_headers=True)`，只有在请求来源 IP 匹配 `FORWARDED_ALLOW_IPS` 时才会信任 `X-Forwarded-Proto` 与 `X-Forwarded-For`：

- **本机 Nginx / Caddy 反代**（反代与后端同机）：保持默认 `FORWARDED_ALLOW_IPS=127.0.0.1` 即可。Nginx 示例：
  ```nginx
  location / {
      proxy_pass http://127.0.0.1:5000;
      proxy_set_header Host $host;
      proxy_set_header X-Real-IP $remote_addr;
      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
      proxy_set_header X-Forwarded-Proto $scheme;
      client_max_body_size 35m;
  }
  ```
- **Docker 跨容器反代 / Cloudflare Tunnel (`cloudflared`) / 局域网独立反代机**：请在 `.env` 中设置反代容器/主机 IP，或在确保后端 `5000` 端口不直接暴露公网的前提下设置：
  ```ini
  FORWARDED_ALLOW_IPS=*
  ```

### 6.2 登录 Cookie `Secure` 属性判断

管理员登录 Cookie `ms_session`（`HttpOnly; SameSite=Strict; Max-Age=34560000`）会根据请求的实际协议动态决定是否设置 `Secure` 标志：
- 在 `localhost` 或**局域网纯 HTTP**（如 `http://192.168.1.10:5000`）直接访问时，不附加 `Secure`，浏览器可正常保存登录态。
- 通过 HTTPS 反向代理访问时，只要正确配置了 `X-Forwarded-Proto: https` 与 `FORWARDED_ALLOW_IPS`，服务端会自动附加 `Secure` 属性。

### 6.3 `PUBLIC_BASE_URL` 与 CDN 缓存说明

- **`PUBLIC_BASE_URL`**：分享页 `/m/{id}` 输出的 `og:image` 与 `og:url` 需要完整绝对地址。建议在公网部署后于后台设置中填写 `PUBLIC_BASE_URL`（例如 `https://memes.example.com`）；留空时将根据反代转发的 `Host` 与协议头自动推断。
- **缓存策略与 CDN Purge**：
  - `/uploads/*` 与 `/thumbs/*` 返回 `Cache-Control: public, max-age=31536000, immutable`（一年强缓存；新入库文件均以内容 SHA-256 前 16 位命名）。
  - `/static/*` 在服务端渲染模板时自动追加 `?v=<文件哈希前8位>`，且响应头附带 `Cache-Control: no-cache`（保留 `ETag` / `Last-Modified` 304 协商验证），确保 ES 子模块更新重启后浏览器不会命中旧缓存。
  - `/` 与 `/admin` 返回 `Cache-Control: no-cache`；分享页 `/m/{id}` 返回 `Cache-Control: public, max-age=300`。
  - **注意**：若开启了 Cloudflare 等 CDN 缓存，在后台永久删除梗图后，CDN 边缘节点在缓存过期前仍可能继续响应已缓存的 `/uploads/...` 或 `/thumbs/...` 直链。若因隐私或违规原因删除图片，请同时前往 CDN 控制台对相应图片 URL 执行 **Purge Cache（清除缓存）**。

---

## 7. 搜索语法速查

搜索框支持自由组合以下语法，所有输入均经过安全分词与双引号包裹，遇到任何不完整语法或特殊字符都会自动降级为子串匹配，绝不返回错误：

| 语法 | 示例 | 说明 |
|---|---|---|
| 多词交集（AND） | `猫 加班` / `猫 AND 加班` | 空格分隔默认同时满足多个条件（匹配标题、标签、图中文字、描述、消息配文） |
| 并集（OR） | `猫 \| 狗` / `猫 OR 狗` | 满足任一条件。**`\|` / `OR` 优先级高于相邻空格 `AND`**（如 `打工人 周一 \| 周五` 等价于 `打工人 AND (周一 OR 周五)`） |
| 排除词 | `-广告` / `猫 -狗` / `-#政治` | 排除包含指定词、短语、标签或字段的结果；支持**仅输入排除词**浏览其余全部梗图 |
| 精确短语 | `"禁止套娃"` / `"good morning"` | 双引号包裹做连续短语匹配，且关闭英文前缀扩展（内部双引号写为 `""`） |
| 英文前缀 | `program` | 未加引号且长度 `≥ 3` 个字母的纯英文词自动开启前缀匹配（可命中 `programmer`、`programming`） |
| 精确标签（含别名） | `#猫猫` / `tag:猫猫` / `tag:"无语 瞬间"` | 精确匹配标签数组（不走模糊分词），并**自动展开标签别名集合**（若配置了 `猫咪 → 猫猫`，搜 `tag:猫咪` 或 `tag:猫猫` 互通） |
| 只查图中文字 | `text:下班` / `text:"不想上班"` | 仅在图片 OCR 文字（`text_content`）中检索 |
| 只查标题 | `title:熊猫头` | 仅在梗图标题（`title`）中检索 |

此外，前台还支持：
- **两层混合「找相似」（`GET /api/memes/{id}/similar`）**：点击卡片右下角 `···` 菜单或灯箱中的「找相似」按钮时，后端依次执行两层召回（最多返回 50 条）：
  1. **第一层 · 画面相似（`visual`）**：遍历目标梗图的**全部资产**（适配多图组，不只看封面），使用感知哈希内存索引进行 **pHash（汉明距离 `≤ 16`）与 dHash（汉明距离 `≤ 13`）联合匹配**，按综合距离排序，有效召回同底图、同聊天截图模板或轻微裁切改字的梗图，前台标注「高度相似」或「画面相似」。
  2. **第二层 · 标签/主题相似（`tag`）**：当画面相似结果不足上限时，基于 SQLite 标签索引按**逆文档频率（IDF）加权**召回共享高区分度标签的同系列梗图（满足共同标签门槛，避免无共同标签的无关梗图误召回），前台标注「同款梗 · N标签」并展示共同标签。
- **以图搜图（`POST /api/search/image`）**：点击搜索框右侧相机图标（或在页面任意位置直接 `Ctrl+V` 粘贴图片、拖入图片），前端缩至短边 128px JPEG 上传后，后端以联合感知哈希阈值（`pHash ≤ 16` 或 `dHash ≤ 12`）检索，返回前 50 个视觉相似梗图。
- **多维筛选、排序与快捷操作**：按类型（全部 / 多图 / 单图 / 动图）、发布日期区间、隐藏敏感内容筛选；支持**相关度**（BM25 权重排序）、**最新**（按发布时间从新到旧）与**随机**（固定种子无重复翻页，可点“换一批”）切换；支持卡片瀑布流与自然长宽比紧凑瀑布流双视图；快捷键 `/` 或 `Ctrl+K` 快速聚焦搜索框。

---

## 8. 备份与数据恢复

所有运行状态均收敛在 `data/` 目录下：

```text
data/
├── memes.db          # SQLite 主数据库（含 FTS5 索引、运行配置、来源游标、墓碑）
├── uploads/          # 原图文件
├── thumbs/           # 480px WebP 缩略图与大动图动态 WebP 预览
├── logs/             # 轮转运行日志（10MB × 3）与旧版迁移报告
├── .admin_key        # 自动生成的管理后台密钥（未通过环境变量指定时）
└── .secret           # Cookie 会话 HMAC 签名密钥
```

- **完整备份（推荐）**：停止「吊图一堆」服务后，直接打包复制整个 `data/` 目录即可完成 100% 完整备份；恢复时放回 `data/` 启动服务即可。
- **导出元数据 JSON**：登录后台进入「整理工具」Tab，点击 **「导出 JSON」**（或带鉴权请求 `GET /api/admin/export.json`），可流式下载包含非敏感配置、来源列表、全部梗图元数据、标签别名与墓碑的 JSON 归档文件（不含任何 API Key / Token；目前仅支持导出，不提供 JSON 导入）。

---

## 9. 限制与说明

1. **只支持单进程运行**：内存感知哈希索引、增量日志环形缓冲、抓取互斥锁与后台协程队列均为单进程内状态，部署时请保持 `workers=1` 且仅运行单个容器/进程实例，不支持多进程或多副本部署。
2. **不要用外部工具直接修改数据库**：SQLite 的 `memes` 表触发器依赖应用启动连接时动态注册的自定义分词函数（`cjk_bi`、`cjk_uni`、`tags_text`）。若使用外部 `sqlite3` 命令行或 GUI 工具直接对 `memes` 表执行 `INSERT / UPDATE / DELETE`，会触发 `OperationalError: no such function: cjk_bi`（外部只读 `SELECT` 查询不受影响）。请始终通过管理后台修改数据；若索引不一致可在后台「整理工具」点击「重建索引」。
3. **暂不支持视频与 `gifv`**：目前仅处理静态图片与动图（JPEG、PNG/APNG、GIF、WebP，以及自动转 PNG 的 BMP/TIFF）；Discord 消息中的视频文件（如 `.mp4`、`.webm`）以及 Tenor / Giphy 的 `gifv` 伪动图视频链接会自动跳过。
4. **删除不可恢复**：系统不设回收站，所有删除操作经二次确认后将永久删除数据库记录与本地图片文件，并写入墓碑（Tombstone）防止后续 Discord 增量/全量同步重新抓回（若后续希望重新导入某张已删图片，可在后台手动上传该图自动解除墓碑，或在「整理工具」中删除对应墓碑记录）。
5. **剧透 / NSFW 模糊只是显示效果，不是访问控制**：前台与分享页对标记为剧透或 NSFW 的图片默认使用 CSS 模糊遮罩（分享页同时隐藏 `og:image`），目的仅是防止浏览时误看剧透或不适内容；底层 `/uploads` 与 `/thumbs` 图片 URL 仍为公开可访问资源，不可替代权限访问控制。
6. **CDN 缓存需手动 Purge**：由于图片静态路径启用了一年 `immutable` 缓存头，若接入了 CDN，后台删除图片不会自动通知 CDN 清理缓存；对需要立即下线的敏感图片请手动在 CDN 后台执行 URL Purge。
7. **微信不显示 OpenGraph 链接预览**：分享页 `/m/{id}` 提供了标准 OpenGraph 标签，在 Discord、Telegram、X 等应用中粘贴链接可自动展开标题与大图卡片；但微信客户端对未接入公众号授权签名的普通网页链接默认不展示富媒体大图预览（点击链接在微信内置浏览器中打开查看不受影响）。
8. **局域网 HTTP 下的复制图片降级**：受浏览器 Web Clipboard 安全策略限制，仅在 `https://` 或 `http://localhost` 下可直接将图片写入系统剪贴板；若通过局域网纯 HTTP IP 访问，点击“复制图片”会自动改为下载图片并提示原因。
