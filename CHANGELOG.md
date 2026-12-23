# 更新日志

配置项的完整说明见 [docs/CONFIGURATION.md](docs/CONFIGURATION.md)。

## 0.12.1 · 2026-12-23

- 修复 agent-wechat 4.13.0 下收不到文件：桥接在文件还在上传时就提交消息，上传完成后再更新同一条消息，插件此前忽略了这次更新，文件被静默丢弃。现在上传完成后接收文件，并从完成时刻起算消息时效，耗时较长的上传也能收到和回复。
- 更新后要重启 AstrBot；桥接与 AstrBot 共用网络命名空间时，随后重启一次桥接容器。更新前漏掉的文件不会补收，需要重新发送。

## 0.12.0 · 2026-12-22

- 插件名改回 `astrbot_plugin_native_wechat`，与插件市场原有条目一致，从市场安装 0.9.1 的用户可以直接更新。功能没有变化，GitHub 仓库名和平台类型 `native_wechat` 也不变。
- **从 0.9.1 及更早版本更新**：插件名没变，不需要改名，跳过 0.10.0 的迁移步骤。更新后要重启 AstrBot，只重载插件不会重启正在运行的微信适配器；桥接与 AstrBot 共用网络命名空间时，随后重启一次桥接容器。
- **从 0.10.0 至 0.11.1 更新**：这几个版本的插件名是 `astrbot_plugin_personal_wechat`，需要手动迁移：
  1. 停止 AstrBot。
  2. 把 `data/plugins/astrbot_plugin_personal_wechat/` 换成新版本的 `data/plugins/astrbot_plugin_native_wechat/`，两个目录不能同时存在。
  3. 把 `data/config/astrbot_plugin_personal_wechat_config.json` 重命名为 `astrbot_plugin_native_wechat_config.json`，保留群人格、掉线提醒等插件配置。
  4. 如果有 `data/plugin_data/astrbot_plugin_personal_wechat/`（0.11.1 才有），把它重命名为 `astrbot_plugin_native_wechat/`。漏掉这一步会丢失消息读取位置，可能重复回复旧消息。
  5. 如果某个配置的 `plugin_set` 列了插件名，换成新的插件名；`["*"]` 不用改。
  6. 启动 AstrBot；桥接与 AstrBot 共用网络命名空间时，随后重启一次桥接容器。

## 0.11.1 · 2026-12-22

- 事件游标、已处理消息、`.health.json` 和图片语音缓存改存到 `data/plugin_data/astrbot_plugin_personal_wechat/`，平台配置不再需要 `state_file`。
- 旧配置里的 `state_file` 可以不动：首次启动会把旧状态复制到新位置，升级后不会重复回复。旧文件原样保留，确认运行正常后可自行删除旧状态文件、旧 `.health.json` 和旧 `media/` 目录。需要回退到 0.11.0 时请保留这个配置项。
- 监控脚本若读取 `.health.json`，需要改成新路径。
- 管理面板的日志改用 `astrbot.api` 的 logger 收集，不再引用 Python 内置日志模块。

## 0.11.0 · 2026-12-22

- 支持 AstrBot 4.30.5 的原生运行时、会话覆盖和定时任务唤醒事件，保留 4.29.4 的处理方式。跳过显式绑定的群。任务创建者无法确认时不自动 @。
- 适配 agent-wechat 4.13.0 的好友关系、账号操作和媒体任务。游标过期后恢复近期事件，发送超时只查单，结果不明时不重发。旧桥接 1.5.1 保留原接口。
- 管理面板显示待核验好友，重新连接和退出登录会检查操作结果。事件详情只展示选定字段。
- 更新前备份插件与运行数据，升级时一并复制 `wechat/` 和 `views/`。目标环境使用 Python ≥3.12。Windows 新目录由桥接自行创建。
- 源码按职责拆分到 `wechat/` 目录，根目录只保留插件入口 `main.py`。配置项、平台类型和状态文件不变。旧版本遗留在插件目录根部的 `panel.py` 不再使用，可以删除。
- 已在 ARM64 Docker（AstrBot 4.30.5 + agent-wechat 4.13.0）上线，真实私聊文字收发正常。群聊 @、图片、文件、语音、定时提醒和重新扫码在这一组合上只经过自动测试或尚未实测。
- [升级计划及验证范围](docs/UPGRADE-PLAN.md)

## 0.10.0 · 2026-12-02

- 插件改名为 `astrbot_plugin_personal_wechat`（原 `astrbot_plugin_native_wechat`），GitHub 仓库同步改名为 `qch7/astrbot_plugin_personal_wechat`；旧仓库地址由 GitHub 自动跳转。功能没有变化。
- 平台类型仍是 `native_wechat`，`cmd_config.json` 里的平台配置、会话 ID（如 `wechat_personal:GroupMessage:*`）和路由都不用改。
- **升级注意**：插件内部名变了，已有安装需要手动迁移：
  1. 停止 AstrBot。
  2. 把 `data/plugins/astrbot_plugin_native_wechat/` 换成新版本的 `data/plugins/astrbot_plugin_personal_wechat/`。
  3. 把 `data/config/astrbot_plugin_native_wechat_config.json` 重命名为 `astrbot_plugin_personal_wechat_config.json`，群人格、掉线提醒等插件配置才会保留。
  4. 如果某个配置的 `plugin_set` 列了插件名，把旧名换成新名；`["*"]` 不用改。
  5. 启动 AstrBot；桥接与 AstrBot 共用网络命名空间，随后重启一次桥接容器。
- WebUI 面板路由前缀随之变为 `/astrbot_plugin_personal_wechat/panel/`，页面本身无需改动。

## 0.9.1 · 2026-11-08

- AstrBot WebUI 的「机器人」列表和插件卡片显示微信图标（`logo.png`）。

## 0.9.0 · 2026-11-08

- 新增 WebUI 管理面板（插件 → 本插件 → 微信管理面板），需要 AstrBot 4.28 及以上：
  - 仪表盘：账号与连接状态、今日收发、最近活动、桥接版本、掉线提醒状态和回复范围，横幅直接说明当前问题。
  - 登录：设备确认登录或扫码登录，二维码自动刷新，实时显示进度和失败提示；支持取消、重新连接、断开和需要输入确认的退出登录。
  - 会话：列出群聊和私聊并标出机器人会回复的会话，搜索通讯录，向会回复的会话发测试消息。
  - 日志：插件最近 500 条日志和桥接的掉线、登录事件。
- 面板路由使用 AstrBot WebUI 的登录鉴权，桥接令牌只在服务器端使用。安装脚本和文档同步复制 `panel.py`、`views/`、`.astrbot-plugin/`。

## 0.8.1 · 2026-11-08（含 0.8.0）

- 收发普通文件：开启 `receive_media` 后，文件按需下载并校验长度和 SHA-256，作为 AstrBot 的 `File` 附件交给模型；私聊发文件即可处理，群里在 `attach_recent_file_seconds` 内 @ 机器人或引用文件时附上。
- 回复、流式回复、定时任务和 `send_message_to_user` 中的文件会保留文件名上传发送，并确认桥接回执。单个文件上限 50 MiB，缓存一小时，下载失败显示「文件未能获取」。
- 引用文件时，从该会话最近 1000 条消息中查找原文件，重启后的旧文件引用也能找到。

## 0.7.0 · 2026-11-06

- 好友私聊：默认回复所有好友，不需要 @；`friend_whitelist` 与 `allowed_friends` 可限制范围或关闭私聊。只有桥接标记为私聊的会话才算数，系统和公众号会话被忽略。
- 私聊路由到自动建立的「微信 · 私聊」配置，新建时关闭继承的 ID 白名单；新增 `private_reply_style_hint`。
- 定时提醒和主动消息也能发到私聊。
- **升级注意**：升级后所有好友都能私聊机器人。只想服务群时设置 `friend_whitelist: true` 并留空 `allowed_friends`。

## 0.6.1 · 2026-11-05

- 模型在定时任务里只写了最终回复、没有调用 `send_message_to_user` 时，插件补发这条回复，并去掉「任务完成、提醒已送达」之类的说明。

## 0.6.0 · 2026-11-05

- `proactive_messages`：允许定时任务、插件和 `send_message_to_user` 主动发到白名单群，不限条数。
- 消息里的 At 组件变成真正的微信 @，一条消息可以 @ 多人。
- 群成员创建的定时提醒，第一段文字会 @ 创建者。

## 0.5.1 · 2026-11-05

- 修复较大的图片只收到一部分的问题：完整读取媒体内容，并按桥接提供的长度和 SHA-256 校验。

## 0.5.0 · 2026-11-05

- `receive_media`：接收图片、语音和动画表情，作为群聊上下文交给 AstrBot；语音使用 AstrBot 的语音转文字。
- 引用回复当作文字处理，可以 @ 机器人，并注明引用了谁的什么内容。
- @ 机器人时附上被引用的图片，或提问者 `attach_recent_image_seconds` 内发的最后一张图。

## 0.4.1 · 2026-11-05

- `show_member_ids`：成员显示为「昵称(微信 ID)」，防止改昵称冒充；消息 @ 了其他成员时附注被 @ 者。
- `text_mentions`：手打的「@机器人群昵称」也算 @。

## 0.4.0 · 2026-11-05

- 发送回复中的图片（agent-wechat 1.3 及以上）。
- 表情包等插件的补发，只在该群最近一次 @ 后的 `proactive_window_seconds` 内放行。
- `mention_sender`、`strip_markdown` 和插件配置 `reply_style_hint`。

## 0.3.0 · 2026-11-05

- `context_messages`：白名单群里未 @ 的消息作为群聊上下文交给 AstrBot，不会被回复；`context_skip_prefixes` 防止成员绕过 @ 执行指令。
- `resolve_member_names`：使用群昵称作为发送者名称。
- 独立群配置的默认值：自动加入 ID 白名单，开启群聊上下文时关闭主动回复、打开识别发送者。
- 掉线提醒：`alert_sessions` 与 `alert_after_seconds`。
- 新增 [Docker 部署](docs/DOCKER.md) 文档。

## 0.2.0 · 2026-10-28

由原作者 shuizhaodemumu 发布，详见 [docs/RELEASE-v0.2.0.md](docs/RELEASE-v0.2.0.md)。

- 插件配置按群名显示白名单群，每个群可以选择人格；保存后自动重载。
- 切换人格时默认新建对话，旧会话保留。

## 0.1.0 · 2026-10-28

由原作者 shuizhaodemumu 发布。

- 通过本机 agent-wechat 原生服务，接收白名单群中明确 @ 机器人的文字消息并回复。
- 为目标群创建独立的 AstrBot 配置；保存事件游标和已处理消息 ID，发送带幂等键，发送前复查撤回。
