# 个人微信插件升级计划

2026-12-22 · 已随 0.11.0 发布，在线验收部分完成 · 基线为本仓库 `0.10.0`（`a5ec466`）

**建议先修复 AstrBot 的安装、配置和定时提醒，再切换桥接版本。** 直接升级 AstrBot 会影响首次安装和已有群的初始化。agent-wechat 仍使用 HTTP API v1，主要风险集中在游标过期、异步操作回执和私聊身份判断。两端分开升级，便于定位问题和回退。

### 分支验证记录

插件 0.11.0 在 Windows x64、Python 3.12.7 下测试。四组版本组合均运行同一套 122 项测试，含官方 wx 原生程序启动、临时未登录账号创建、版本与账号状态、事件读取及 HTTP 错误解析。AstrBot 使用对应版本的发行包，覆盖安装后独立导入、真实配置管理器重载、事件适配和路由。会话存储、模型、微信联系人与消息采用测试数据。复现方法见 [README](../README.md#开发与测试)。

发布前另在 ARM64 Docker（AstrBot 4.30.5 + agent-wechat 4.13.0）运行同一套测试并上线，沿用已有登录状态，真实私聊文字收发正常。尚未进行重新扫码登录、真实群聊及媒体投递、定时提醒、WebUI 浏览器交互和高负载测试。下方保留原计划作为上线检查表，未勾选项仍需端到端确认。平台启动通过 `/v1/status` 识别 API 和服务版本，按实际请求处理权限错误，未额外轮询账号能力接口。

## 1. 目标与核验范围

| 组件 | 仓库记录的实测版本 | 本次目标 | 对部署的影响 |
| --- | --- | --- | --- |
| AstrBot | 源码 4.29.3、Docker 4.29.4 | [v4.30.5](https://github.com/AstrBotDevs/AstrBot/releases/tag/v4.30.5)（12 月 16 日） | 源码环境需 Python ≥3.12，原 README 的 3.11 下限不适用于此版本 |
| agent-wechat | 1.1.0 文字、1.5.1 含媒体 | [v4.13.0](https://github.com/thisnick/agent-wechat/releases/tag/v4.13.0)（12 月 20 日） | CLI 与服务端按同一版本部署。npm 安装需 Node.js ≥24.16，Docker 单独核验 ARM64 |
| 插件 | 0.10.0 | 0.11.0 | 保留插件名、平台类型 `native_wechat`、平台 ID、配置键和状态文件路径 |

目标采用核验日的 GitHub 最新正式发布，分别与 [PyPI](https://pypi.org/project/astrbot/4.30.5/) 和 [npm](https://www.npmjs.com/package/@agent-wechat/cli/v/4.13.0) 交叉核对。建议保留 4.29.4 和 1.5.1 的过渡兼容，待矩阵通过再声明支持范围。1.1.0 仅保留历史说明。

**已经验证的部分**

- 在临时目录运行现有 [安装脚本](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/scripts/install_plugin.py#L43)，使用相同的模拟平台参数、启用的示例模型和空占位文件。仅提供 `agent_runner.runner_type=local` 时退出码为 0，改成 `agent.runtime=astrbot` 后退出码为 2，原配置未改动。
- 对照 [4.13.0 OpenAPI](https://github.com/thisnick/agent-wechat/blob/v4.13.0/interfaces/http/openapi.json) 检查插件使用的 28 组 HTTP 方法与路径，全部存在，4 组标为弃用。事件、发送、上传、媒体下载和登录主路径可以保留。路径存在无法证明请求体、权限和回执均兼容。
- 其余结论来自固定版本源码与本地代码对照。规划阶段只做静态核验和模拟安装。分支实现后的实测范围见上方记录。

## 2. 现有用户会受到哪些影响

| 优先级 | 现状与影响 | 计划变更 |
| --- | --- | --- |
| P0 安装与启动 | 新版迁移后删除 `agent_runner`。安装器拒绝新版原生运行时，[群和私聊初始化](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1526) 直接索引旧键会触发 `KeyError`，后续掉线监控也可能未启动 | 安装器与插件共用运行时判断。读取新版 `agent` 或旧版 `agent_runner`，仅写当前结构 |
| P0 群人格 | 新版会话可以显式绑定配置并覆盖人格。旧代码只检查通配路由和旧偏好，可能重复克隆配置、切换后仍沿用旧人格 | 分开处理基础配置、显式绑定与会话覆盖。保留历史、模型选择及其他平台的设置 |
| P0 定时提醒 | [现有逻辑](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1328) 以平台名 `cron` 和 `cron_payload` 识别任务。新版使用目标平台，旧判断会漏掉创建者 @ 和未发送正文的兜底 | 按事件来源和目标会话识别任务。工具已投递时不再补发，无法确认创建者时只发正文 |
| P0 收消息 | [轮询](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L536) 从 `0` 或存档游标开始，错误只保留 HTTP 状态。事件日志约保留最近一万条，过期后可能每 5 秒重试同一游标，账号在线却收不到新消息 | 识别 `event_cursor_expired`，恢复到可用窗口，显示缺口。已被桥接清理的消息无法补回 |
| P1 私聊 | [当前准入](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L399) 只验证 `direct` 和白名单。新版区分单聊、账号类别和好友关系 | 收信、主动发送和面板共用判断。明确非好友、已屏蔽及业务账号会被拒绝，资料暂缺时可能延迟回复 |
| P1 管理面板与媒体 | [面板](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/panel.py#L602) 把重连结果当账号返回，网页提交退出后立即提示成功。媒体任务未把 `unsupported` 作为终态 | 显示操作进度与最终结果，提前结束不支持的媒体任务，避免无效等待 |

P0 项在目标组合上线前完成。P1 项随对应功能一起验收。此次不拓展通话、朋友圈等业务，也不切换到 AstrBot 内置微信平台。

## 3. 实施顺序与改动文件

### 第一步　适配安装、配置和人格

涉及 [main.py](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1526)、[scripts/install_plugin.py](../scripts/install_plugin.py)、拟新增的 `astrbot_compat.py` 及安装测试。

1. 先验证运行时，再创建配置、修改路由。4.30.5 使用 `agent.runtime=astrbot`，4.29.x 使用 `agent_runner.runner_type=local`。模型与人格分别位于对应根节点的 `config.model` 和 `config.persona`。两套键同时存在时遵循 AstrBot 的新版优先规则。外部运行时或格式不完整时跳过自动写入并说明原因。
2. 按平台和会话核对显式绑定、精确群路由与私聊通配路由。新版使用 `get_conf_info(umo, follow_route=True)` 对照实际绑定。保留管理员显式选择，遇到共享配置冲突时提示并停止该会话的自动改写。克隆时从基础配置读取，避免把单个会话的覆盖项复制给其他用户。
3. [人格切换](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1788) 在会话锁内比较实际生效值。4.30.5 通过 `get_overrides`、`update_overrides` 只处理 `agent.config.persona.persona_id`，保留其他覆盖项。旧版才访问 `session_service_config`。核对 `update_conversation` 自带的覆盖写入，避免重复更新。只在实际切换且用户启用该选项时新建对话。
4. 安装脚本同步复制新增模块，兼容包内加载与测试直接导入。新增临时目录测试，覆盖旧版、新版、非原生运行时、重复安装和失败后原配置不变。

验收时连续初始化两次并热重载一次。配置数量、路由顺序与对话数量保持稳定，群 A 修改人格不影响群 B、私聊或其他平台。切换后用下一条消息检查实际生效的人格与模型。

### 第二步　恢复定时提醒与防重复投递

涉及 [main.py 的主动发送](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1355)、[响应钩子](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L1473) 和 [tests/test_adapter.py](../tests/test_adapter.py)。

- 4.30.5 识别 `event_kind=agent_wakeup`、`source=cron` 和目标 `native_wechat`，校验完整会话标识。4.29.x 保留原判断。普通聊天、后台任务和其他平台的唤醒均不得触发兜底。
- 新事件提供 `source_id`，没有直接附带原 `cron_payload`。仅在任务记录仍可读取且会话匹配时取创建者，再核对群成员身份。一次性任务入队后可能已删除，无法确认时不猜测成员、不解析提示词。显式 @ 和私聊保持原行为。
- 验证新版最终响应钩子的触发时机。只对尚未投递的最终正文兜底，过滤工具中间轮、空回复与 `Task complete`。按单次执行记录已发送、部分发送和结果不明，防止多次回调重复发消息。相同周期任务的下一次执行应正常发送。
- 保留主动消息开关、跟进窗口与目的地白名单。若无法可靠识别最终正文，禁用该路径的自动补发并报告限制，避免把内部任务摘要发进群。

### 第三步　适配桥接与断线恢复

涉及 [main.py](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/main.py#L370)、[panel.py](https://github.com/qch7/astrbot_plugin_personal_wechat/blob/a5ec466/panel.py#L370)、拟新增的 `bridge_client.py` 和桥接模拟测试。

1. **统一请求与错误处理。** 复用本机地址检查、超时、禁止重定向、响应大小限制及脱敏错误解析。保留 `error.code` 和 `reason`。从 `/v1/status` 读取版本与 API 版本，按需查询账号 `/capabilities`。区分缺少权限、未登录、网络异常和不支持的功能，避免单项权限缺失中断整个适配器。
2. **恢复游标。** 有效存档继续用 `after`。新版首次启动或明确收到游标过期错误时，用 `newest=true&limit=100` 探测近期事件，不同时传 `after`。若满页且最早事件仍在有效时间窗内，向前定位可用起点，再向后分页，避免高峰期只取最后 100 条而漏信。按时间顺序仅处理启动后、五分钟内、来源为 `live` 的新入站消息。缺口须提示，空页检查 `nextCursor`。保留账号校验、最近 2048 个 ID、原子落盘和先保存再分发的顺序。普通超时和鉴权失败不得重置游标。旧桥接不支持 `newest` 时沿用原分页并在无法恢复时告警。
3. **核对私聊关系。** 新版结合 `NativeThread.kind`、`classification` 和 `NativeContact.relation`，拒绝明确的业务、系统、非好友及已屏蔽对象。关系未知时短时缓存并复查，不自动放行。旧版缺少关系字段时保留原有规则并提示差异。面板展示未核验状态，测试发送前再次校验，避免会话列表逐条查询所有联系人。
4. **迁移弃用路径。** 下表省略账号前缀 `/v1/accounts/{a}`。根据已识别的服务版本选路，旧版继续使用旧路径，不因资源不存在、超时或权限错误重复执行写操作。

   | 方法 | 现有路径 | 4.13.0 首选路径 |
   | --- | --- | --- |
   | GET | `/jobs/{id}` | `/media-jobs/{id}` |
   | GET、DELETE | `/operations/{id}` | `/account-operations/{id}` |
   | GET | `/operations/{id}/qr` | `/account-operations/{id}/qr` |

5. **核对发送结果。** 文字与媒体分别解析 `NativeSendIntent` 和 `MediaJob`。发送以 `accepted` 为成功依据，下载的 `available` 单独处理。保留旧版成功值兼容。遇到 `unsupported`、`partial`、`needs_review` 等终态停止轮询。提交超时后，支持时按原幂等键只读查询 `GET /sends/by-idempotency-key?key=…`。结果仍未知时告警，禁止自动重发。
6. **媒体与负载。** 保持文件 50 MiB 上限、长度与 SHA-256 校验。验证自动下载关闭时图片和语音的 `pending` 行为，按需发起一次下载。限制并发下载，卸载时等待任务结束并关闭连接。第一版保留 HTTP 轮询，先测空闲请求数、积压恢复时间和媒体高峰时的文本延迟，再决定是否启用事件流。

### 第四步　面板、部署与版本声明

- [panel.py](../wechat/panel.py) 和 [views/panel/app.js](../views/panel/app.js) 跟踪 `/connect`、`/logout` 的操作编号，操作结束后刷新账号状态。区分断开连接与退出登录，保留退出二次确认。验证设备确认、二维码换代、取消和超时。事件页优先取最新一页，独立于消费游标。事件详情按字段白名单展示，避免透传原始数据。
- 核对 [scripts/wx](../scripts/wx)、[setup_bridge.py](../scripts/setup_bridge.py)、[源码部署](DEPLOYMENT.md) 和 [Docker 部署](DOCKER.md)。固定目标版本，验证启动参数、配置路径、卷权限、FFmpeg 与容器重启后的共享网络。保持 `127.0.0.1:6174`，不对外开放端口，令牌只在服务端读取。
- 更新 [README](../README.md)、[配置](CONFIGURATION.md)、[排障](TROUBLESHOOTING.md)、[来源与许可](../OPEN_SOURCE.md) 和 [变更日志](../CHANGELOG.md)。按目标标签重新核验许可证。通过测试后同步 `metadata.yaml`、插件版本及兼容范围，核对 Python、aiohttp 与 Ruff 的最低版本说明。

## 4. 验收矩阵

| AstrBot | agent-wechat | 目的 | 通过条件 |
| --- | --- | --- | --- |
| 4.29.4 | 1.5.1 | 旧环境回归 | 原有配置、人格、面板和收发行为可用，状态文件可继续读取 |
| 4.30.5 | 1.5.1 | 单独验证框架升级 | 安装、迁移、重载、会话覆盖、定时提醒均通过 |
| 4.29.4 | 4.13.0 | 单独验证桥接升级 | 路径选择、游标恢复、登录与媒体回执通过 |
| 4.30.5 | 4.13.0 | 发布目标 | Python 3.12 源码及 ARM64 Docker 均通过端到端检查 |

先在隔离工作目录运行现有 [适配器](../tests/test_adapter.py) 和 [面板](../tests/test_panel.py) 测试，补充安装、真实框架加载及模拟 HTTP 响应测试。执行 `python -m unittest discover -s tests -v`、`ruff check .` 和 `ruff format --check .`。模拟数据同时覆盖两代结构，避免只用旧版桩对象得到通过结果。

- [ ] 群 @ 只回一次。未 @ 的上下文不执行指令，@全体、回放、撤回、自发消息、非白名单群均无回复。验证含 emoji 的 UTF-16 提及位置。
- [ ] 好友、白名单外用户、非好友、系统号和关系未知分别验证。面板、主动发送与普通回复的结果一致。
- [ ] 周期与一次性提醒、工具已发送、仅最终正文、结果不明、主动发送关闭、跨会话和创建者缺失均有用例。
- [ ] 首次启动、有效续读、游标过期、空页、损坏存档、重复事件、桥接重启与账号不匹配均验证。恢复后下一条合规消息可达，历史消息不补发。
- [ ] 图片、语音转写、表情、普通文件、重启后引用文件、超限、校验失败、任务超时均覆盖。媒体拥堵时文字仍可处理。
- [ ] WebUI 热重载后无重复路由、日志或监控任务。面板鉴权、扫码换代、重连、退出失败、离线与恢复通知均验证。最后只在隔离测试账号和测试群进行真实收发。

## 5. 上线和回退

1. 停止消费和定时发送。备份插件、AstrBot 整个数据目录（含配置、会话绑定、数据库和对话）、桥接配置与数据卷、游标和去重记录。记录原镜像版本，核验备份可恢复。备份放在仓库外并限制访问。
2. 在副本演练迁移，确认新版读写数据后仍能恢复原快照。禁止两套桥接同时使用同一份可写数据。生产先部署兼容插件，再升级 AstrBot，最后切换桥接，每一步均检查白名单、人格、游标与发送记录。
3. 出现串群、重复回复、未授权私聊、人格错配、游标停滞或无法登录时，立即停发并回退出问题的阶段。涉及数据迁移时恢复与旧程序匹配的完整快照，避免旧版直接读取新版数据库。
4. 恢复后先核对账号、存档游标和升级期间已发记录，再放开主动消息。备份后的新增数据可能丢失，发送结果不明的消息保留人工核对，不批量重放。

## 上游核对入口

- AstrBot 4.30.5 的 [运行时迁移](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/utils/migra_helper.py#L404-L415)、[配置选择](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/astrbot_config_mgr.py#L133-L148)、[会话覆盖迁移](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/db/migration/migra_session_overrides.py) 与 [覆盖项接口](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/session_overrides.py)。
- AstrBot 的 [定时任务入队](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/cron/manager.py#L445-L495)、[唤醒事件](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/platform/agent_wakeup_event.py) 与 [自动输出判断](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/pipeline/process_stage/method/agent_sub_stages/internal.py#L78-L80)。
- agent-wechat 4.13.0 的 [CLI 变更记录](https://github.com/thisnick/agent-wechat/blob/v4.13.0/packages/cli/CHANGELOG.md)、[事件字段](https://github.com/thisnick/agent-wechat/blob/v4.13.0/packages/shared/src/native.generated.ts#L6208-L6224)、[客户端实现](https://github.com/thisnick/agent-wechat/blob/v4.13.0/packages/shared/src/native-client.ts) 与 [原生部署说明](https://github.com/thisnick/agent-wechat/blob/v4.13.0/deploy/native/README.md)。
