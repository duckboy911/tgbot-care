# tgbot-care

基于 **Python 3.12 + `aiogram 3` + Docker** 的极简 Telegram 频道无痕搬运机器人：将单个**源频道 A** 新发布的内容自动转发到多个**目标频道或群组（B、C、D...）**，仅隐藏发送者名称，其余原封不动。

## 核心特性

- **无痕搬运**：使用 Telegram `copyMessage` / `copyMessages` API，不显示「转发自」来源标记。
- **零带宽消耗**：完全由 Telegram 服务端内部引用复制，支持超大文件（含 2GB/4GB 视频），不经过本机下载/上传。
- **全内容原样保留**：保留文字、`#标签`、富文本排版、Caption、图片、实况图、视频、未压缩视频（Document）、音频、贴纸、普通投票、剧透遮罩与单条内联按钮，自动跳过系统提示与不可复制类型。
- **相册保序支持**：多图/多视频/混合相册自动聚合（默认 1.5 秒）后批量搬运，保留相册格式不重复 Caption，并与普通消息保持严格先后顺序。
- **极简命令控制**：白名单管理员私聊管理源频道、目标频道/群组及总开关，状态持久化在 JSON 文件中。
- **稳定可靠**：启动自动发送上线自检通知；启动丢弃离线期间积压消息，只处理实时新帖；遇到 `RetryAfter` 自动等待冷却重试（最多 3 次）；多目标互相独立，失败自动私聊提醒管理员。

## 快速部署（Docker）

1. 克隆仓库并准备环境变量：

   ```bash
   git clone https://github.com/duckboy911/tgbot-care.git
   cd tgbot-care
   cp .env.example .env
   ```

2. 编辑 `.env`，填入你的 `BOT_TOKEN` 和管理员 `ADMIN_IDS`（支持逗号分隔多个）：

   ```env
   BOT_TOKEN=123456:your_bot_token
   ADMIN_IDS=123456789
   ```

3. 启动容器：

   ```bash
   docker compose up -d --build
   docker logs -f tgbot-care
   ```

   上线后，管理员私聊会立即收到 `🚀 机器人已启动` 自检通知。

> [!TIP]
> 默认使用 Docker 命名卷 `bot_data:/app/data` 持久化状态，自动匹配容器内非 root 用户权限。如需改用宿主机目录挂载 `./data:/app/data`，请先在宿主机执行 `mkdir -p data && chown 1000:1000 data`。

## 频道与群组授权步骤

1. **源频道 A**：将 Bot 添加为频道管理员。
2. **目标频道 B/C/D**：将 Bot 添加为频道管理员并授予「**发送消息**」权限；同时在目标频道设置中**关闭「显示管理员签名 / Sign Messages」**，否则 Telegram 会在帖尾显示 Bot 名称。
3. **目标群组**：将 Bot 拉入群组（推荐设为管理员，避免慢速模式或媒体发言权限限制）。

## 管理员私聊命令

仅 `.env` 中 `ADMIN_IDS` 白名单管理员私聊可用，非白名单消息静默忽略：

| 命令 | 说明 |
| --- | --- |
| `/status` | 查看当前开关状态、源频道与全部目标频道/群组 |
| `/on` | 开启转发 |
| `/off` | 暂停转发并清空在途队列 |
| `/set_source <ID\|@用户名\|链接>` | 设置或更换源频道 A |
| `/add_target_channel <ID\|@用户名\|链接>` | 添加目标频道（同时兼容别名 `/add_target_chanel`） |
| `/add_target_group <ID\|@用户名\|链接>` | 添加目标群组/超级群 |
| `/del_target <序号\|ID\|@用户名\|链接>` | 按 `/status` 序号、ID、用户名或链接移除目标 |
| `/help` | 查看命令帮助 |

### 获取私有频道 / 群组 ID

- **私有频道**：直接将频道内任意原创帖转发给 Bot，Bot 会自动返回 `-100...` ID 与可直接复制的命令。
- **私有超级群**：复制群内任意消息的 `https://t.me/c/<数字>/<消息ID>` 链接直接发给 `/add_target_group`，或转发匿名群管理员发出的消息给 Bot。
- **私有普通群（未升级超级群）**：因 Telegram 不提供链接与匿名转发来源，可先在 Telegram 网页版查看群 ID，或将群升级为超级群。

## 能力边界说明

- 仅处理新发布的频道帖子，不同步后续编辑（`edited_channel_post`）和回复引用关系（源频道回复旧帖的新帖会作为普通独立帖照常转发）。
- 无法复制系统服务消息、`paid_media`、`giveaway`、`invoice`、`game`、`widget`、`checklist`、未知答案的 Quiz 测验投票以及 `story`（后者会暴露原频道来源）。
- 若源频道开启了「禁止保存内容」，Telegram 服务端会拦截 `copyMessage`。
