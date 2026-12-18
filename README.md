# astrbot_plugin_qq_digest

AstrBot 插件：安静采集指定 QQ 群的全部消息、公告与群文件元数据，按配置的时间让 DeepSeek 筛选重点，并**只把摘要私聊发送给用户本人**。群内不发送摘要、错误、进度、测试或命令用法。

## 已验证环境

- AstrBot：本机实测 **4.26.7**（Windows 桌面版 Tauri 后端）。`metadata.yaml` 声明 `astrbot_version: ">=4.26,<4.31"`；4.30.x 未在本机实测，升级前请先在测试群复核。
- QQ 接入：**LLBot（LuckyLillia Desktop）的 OneBot 11 实现**，通过反向 WebSocket 连接到 AstrBot 的 `aiocqhttp` 适配器。本机实测 LLBot `plugin-onebot11` 1.3.0。NapCat 不是本项目目标，不要再按 NapCat 配置。
- 模型：AstrBot 中已配置可用的 DeepSeek 提供商；本机实测使用 `deepseek/deepseek-flash` 做过一次合成数据的真实摘要调用。
- 平台标识：`metadata.yaml` 只声明 `aiocqhttp`。LLBot 是 OneBot 11 协议实现，AstrBot 侧仍使用标准 `aiocqhttp` 适配器，不需要写 `llbot`。

## 安装

1. 将本目录复制到 AstrBot 数据目录的插件目录，例如：
   `C:\Users\<用户名>\.astrbot\data\plugins\astrbot_plugin_qq_digest`
2. 重启 AstrBot，或在 AstrBot WebUI 的插件页启用 `astrbot_plugin_qq_digest`。
3. 打开插件配置页，填写 `target_qq`、`monitored_groups`、`provider_id` 等。保存后 AstrBot 会热重载插件。
4. 确认 AstrBot 已启用一个 `aiocqhttp` 平台实例，且 LLBot 的 OneBot 11 配置指向它。本机连接方式为 LLBot 侧 `ws-reverse` 到 `ws://127.0.0.1:6199/ws`；token 必须与 AstrBot 平台配置一致。只填连接地址/token 设置即可，不需要也不应该把 token 写进本仓库。

插件运行数据保存在 AstrBot 数据目录：

`data/plugin_data/astrbot_plugin_qq_digest/qq_digest.sqlite3`

SQLite 不在插件源码目录内，也不应提交到仓库。

## 配置项

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 关闭后不采集、不轮询、不自动摘要；本人私聊管理命令仍可使用。 |
| `monitored_groups` | 空 | 要采集的群号。支持换行、逗号、中文顿号、分号分隔；自动去重。 |
| `target_qq` | 空 | 摘要接收人本人的 QQ，必填。 |
| `schedule_times` | `09:00,21:00` | 每日摘要时间（本地 `HH:MM`），支持逗号/换行分隔。 |
| `timezone` | `Asia/Shanghai` | IANA 时区名。 |
| `catch_up` | `true` | 启动/恢复时错过计划时刻且有持久化游标时立即补一次。 |
| `poll_interval_minutes` | `5` | 公告与群文件列表的只读轮询间隔，最小 1 分钟。 |
| `provider_id` | 空 | AstrBot 的模型提供商 ID，必填；在 WebUI 通过模型选择器选择。 |
| `max_message_chars` | `2000` | 单条消息转录上限；长消息会拆成续段继续送入模型，不会被静默丢弃。 |
| `max_batch_chars` | `12000` | 每批送入模型的字符上限；超过会分批，每批都处理后再合并。 |
| `max_part_chars` | `1800` | 单条私聊摘要分段上限；超长输出按段落/换行边界切分。 |
| `retention_days` | `30` | 已成功摘要且超过保留期的消息/摘要清理天数。未摘要、未发送内容不会被清理。 |
| `notify_when_empty` | `true` | 本时段无新增时是否私聊发送一条简短提示。 |

`target_qq`、`monitored_groups`、`provider_id` 未配置完整时，插件不会开始采集/轮询/定时摘要，也不会发送摘要；`/工作秘书 状态` 会给出原因。

## 使用步骤

1. 在 AstrBot WebUI 配置插件：填本人 QQ、监控群号、选 DeepSeek 提供商，保存并等待热重载。
2. 用本人 QQ 私聊机器人，发送：
   - `/工作秘书 绑定`：记住当前私聊会话，后续摘要只发到这个私聊。
   - `/工作秘书 测试推送`：验证私聊发送链路。
   - `/工作秘书 状态`：查看启用状态、监控群数、游标、下次计划、待发摘要、绑定和最近错误。
   - `/工作秘书 立即汇总`：立即对上次成功游标到当前时间窗补做一次摘要。
3. 这些命令**只在本人 QQ 的 aiocqhttp 私聊**中响应；群内发送命令不会得到任何回复，并且受监控群的事件会被高优先级拦截。
4. 普通私聊消息也会自动更新绑定（只接受发送者 QQ 等于 `target_qq` 的私聊）。若更换了 QQ 或机器人实例，请重新私聊发送 `/工作秘书 绑定`。
5. AstrBot 在唤醒阶段会按 `wake_prefix`（默认 `/`）去掉消息开头的斜杠，插件监听器可能收到 `工作秘书 立即汇总`。插件同时识别带 `/` 和不带 `/` 的命令形式，避免命令漏判后交给 LLM 回答。若命令没有触发插件处理，请先查看日志中是否出现“收到本人私聊命令”。

## 群内保持安静

插件对受监控群使用最高优先级的事件监听器：记录后不 yield 任何回复，并调用 `event.stop_event()`，从而阻止 AstrBot 后续插件处理器和默认 LLM 回复。

建议同时做第二道保险：在 AstrBot WebUI 的会话管理/会话配置中找到这些群，关闭该群会话的 LLM 自动回复（`llm_enabled`）。不同 AstrBot 版本菜单名称可能略有差异；也可以把不需要自动回复的群从聊天白名单中排除。不要只依赖插件来保证群内安静，因为插件被禁用、配置失效或 AstrBot 升级后行为可能变化。

## 摘要规则

- 采集窗口：`(last_success_end, window_end]`。首次成功初始化时把游标设为当时时间，只覆盖启用后的采集内容。
- 每条来源有稳定 ID：消息 `M*`、公告事件 `A*`、群文件 `F*`。模型输出必须引用这些 ID；没有有效来源 ID 的条目会被丢弃。
- 优先关注固定为：`@全体成员`(0) → 群公告(1) → 带文件消息/群文件(2) → 其他重要(3) → 其他(4)。**排序由程序按来源标记确定**，不是只靠提示词。
- 所有 `@全体成员`、公告事件、带文件消息和独立群文件事件都是强制保留项；模型漏掉时由程序用原始内容生成确定性条目补上。
- 内容超过批上限时逐批调用模型，每批都处理；再带强制保留清单做最终合并。模型返回不是合法 JSON 时重试一次，仍失败则对该批/最终结果使用确定性兜底，不会静默丢消息。
- 空窗口默认私聊一条“本时段没有采集到新增消息”。关闭 `notify_when_empty` 后静默推进游标。
- 摘要中的模型文本只用于渲染给固定目标，不参与路由、配置或系统指令。

## 数据、去重与可靠发送

- 消息唯一键：`platform_id + group_id + message_id`；无 message_id 时使用内容 hash 回退。重复投递不会重复入库。
- 公告按快照比较：首次同步只建立基线，不把历史公告当新公告推送；后续检测发布、编辑、删除。轮询失败不制造删除事件。
- 群文件上传可能同时产生普通文件消息和 `group_upload` 通知；插件按群、文件名、大小、上传者、时间窗口容错合并，并和轮询结果去重。
- 摘要生成后先持久化摘要和每个分段，再逐段发送。每段发送成功才记录该段；中途失败或重启只续发第一条未发段；**所有分段成功后才在同一个事务中标记已发送并推进游标**。
- 极端情况下 OneBot 已发送成功但响应丢失，重试可能重复最后一次发送的分段；这是外部消息系统的固有限制，插件不宣称严格 exactly-once。
- 发送函数固定调用 `send_private_msg`，并把 `user_id` 锁定为 `target_qq`；绑定目标不匹配、平台不是 `aiocqhttp`、未绑定目标时一律拒绝。不会接受群号、群 UMO 或群事件来源。
- 日志只记录数量、ID、异常类型/摘要，不主动记录聊天正文、图片内容或 API Key。

## 隐私与数据范围

- 消息文本、发送者/群名/时间、回复引用、公告文本、图片数量等元数据会发送给配置的 DeepSeek 提供商用于摘要。
- 图片**只保留元数据**（文件名、大小、数量等）；不下载、不 OCR、不识别、不把图片二进制送给模型。
- 群文件**只保留元数据**（文件名、大小、上传者、时间等）；不下载文件正文、不调用 `get_group_file_url`。
- 插件对 LLBot 只调用只读动作：`_get_group_notice`、`get_group_root_files`、`get_group_files_by_folder`、`get_group_info`；不调用发群消息、发公告、上传/删除/移动群文件、撤回等写动作。
- SQLite 只保存在本机 AstrBot 数据目录，包含消息正文和摘要；请自行保护该目录和备份。

## 离线与限制说明

- 机器人离线期间 AstrBot 事件流收不到群消息，补发只能补摘要，不能凭空补回离线消息。公告和群文件可在恢复后通过只读轮询补一部分。
- 首次轮询到的历史公告/群文件只建基线，不会当作新内容推送。
- LLBot 的 `get_group_files_by_folder` 当前实现返回的 `folders` 为空，因此默认处理根目录和一层文件夹；更深的嵌套文件夹不能保证被轮询覆盖（消息里的文件附件仍会正常采集）。
- `_get_group_notice` 的 `publish_time` 按 epoch 秒处理并做毫秒容错；公告无独立“新增/修改”标志，编辑/删除是快照差异推断。
- 本项目只支持 `aiocqhttp`（LLBot OneBot 11），不支持其他平台；图片不做 OCR；不补齐离线消息。
- AstrBot 4.30.x 仅通过元数据声明兼容，未在 4.30.5 上实测。

## 开发与测试

插件核心在 `qq_digest/`，入口在 `main.py`。测试不依赖真实 QQ、真实群或真实 Key：

```powershell
$env:PYTHONPATH='E:\SomeSoftware\DSHWorkSpace\Default\astrbot_plugin_qq_digest'
& 'D:\Some software\Astrbot\backend\python\python.exe' -m unittest discover -s tests -v
```

本机已通过 44 项离线测试，覆盖配置/时区/DST、消息/公告/群文件归一化与去重、优先项排序与强制保留、分批与 JSON 兜底、摘要分段、发送失败续发、游标保护、私聊出口校验、群内静默，以及 AstrBot 去掉 wake_prefix 后的本人私聊命令匹配。另用合成数据做过一次真实 DeepSeek 调用验证，模型输出经过来源 ID 校验后正常渲染。

## 人格文件

插件目录中的 `PERSONA.md` 是可直接使用的人格设定文本（Markdown）：

- 群聊中为绝对沉默的 MsgCollector，不产生任何对外输出；
- 本人私聊中为工作秘书，只响应本人命令并汇报群消息摘要，不主动发起无关输出。

当前插件**不会自动加载或覆盖 AstrBot 的全局人格**；需要使用时，请将 `PERSONA.md` 的内容复制到 AstrBot 的人格设置中，或按 AstrBot 当前版本的人格导入方式使用。修改人格文本不会改变插件对受监控群的静默拦截、命令校验和摘要优先顺序；这些仍由程序控制。

## 目录结构

- `main.py`：AstrBot 插件入口、装饰器与生命周期。
- `metadata.yaml`：插件元数据（`support_platforms: aiocqhttp`）。
- `_conf_schema.json`：WebUI 配置项。
- `qq_digest/`：配置、时间、归一化、SQLite、公告/文件轮询、摘要生成、渲染、发送、调度与事件处理。
- `tests/`：不依赖真实 QQ/Key 的单元与集成测试。
- `requirements.txt`：仅声明 `tzdata`（Windows 上 zoneinfo 的 IANA 时区数据）。
