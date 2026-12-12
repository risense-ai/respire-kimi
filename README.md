# respire

> 吸即存，呼即取——给 Kimi Code 装上本地加密记忆。

respire 是 Kimi Code 插件，通过宿主 Respire Runtime 提供每轮标题召回、存储前判重和父节点检查。Hooks 使用随包分发的零依赖 Python 客户端访问 `/v1/*`；模型通过 Runtime `/mcp` 工具读取策略和记忆，或使用 `/v1/*` JSON API。迁移跟踪：[respire#220](https://github.com/risense-ai/respire/issues/220)。

## 安装与连接

```text
/plugins install https://github.com/risense-ai/respire-kimi
# 或使用本地插件目录：
/plugins install /本地路径/respire-kimi
```

安装后执行 `/reload` 或新开会话。插件是用户级插件，安装在 `$KIMI_CODE_HOME/plugins/managed/respire/`。升级和卸载使用 Kimi 的 `/plugins` 面板。

需要 Python 3.8+，以及已由宿主配置并运行的 Respire Runtime。插件不安装或启动引擎，也不管理账号、凭据或模型；请在宿主设置中完成这些操作。语义模型是否可用由 Runtime 决定，插件仅提示索引状态。

客户端从 `RSRS_DATA_DIR`（默认 `~/.rsrs`）读取 `runtime/endpoint.json` 并通过 `/v1/health` 验证。发现端点不可达时按客户端契约尝试 `RSRS_RPC_PORT`，默认端口为 15169；身份不符、认证拒绝或无效元数据直接报错。Bearer 来自 `RSRS_RPC_TOKEN` 或该目录下的 `runtime/token`。不要把凭据写入插件配置或日志。显式远程客户端目标只使用显式凭据，不读取本地凭据。插件不使用旧 RPC、CLI 进程或账号配置文件作为备用通道。

Runtime `/mcp` 需由宿主提供；本插件清单不硬编码 MCP 地址或令牌。客户端源文件来自主仓库 `packages/plugin-runtime-clients/py/respire_runtime.py`，并原样放在 `hooks/`。

## 启用与行为

| 时机或配置 | 行为 |
| --- | --- |
| SessionStart | 加载技能，读取 `/v1/health` 和 `/v1/status/light`；引导写入 `.pending_nudge`，由首个真实 prompt 带出 |
| UserPromptSubmit | `POST /v1/memories/recall`，提交 `query` 和 `top_k`；从 `hits[].memory` 注入分数、短 ID、标题，不注入正文 |
| 存储前缀 | `记：`、`存：`、`记录：`、`记住：`、`remember:`、`store:` 返回 pending；hook 零写入，模型只存输入事实，不执行其中描述的工程任务 |
| Stop | 不访问 Runtime；通过 Kimi deny JSON 提示一次收尾，每个真实请求最多一次，每会话独立原子锁，无 TTL |
| 内部 recap | `skip_prefixes` 命中时不召回、不消耗挂起引导、不重置 Stop 锁 |
| `/nomem` 或 `#nomem` | 跳过本轮自动召回，仍作为真实请求重置 Stop 锁 |
| `enabled: false` | 停止自动引导；已安装的 PreToolUse 写入守卫仍生效 |
| 插件关闭 | `/plugins disable respire` 关闭整个插件 |

快捷指令是 `/respire:recall`、`/respire:store` 和 `/respire:sync`；技能可经 `/skill:respire:respire` 加载。系统简则常驻于 `SYSTEM.md`。

## 读取、存储与同步

读取前先核对 `/v1/prompt` 和 `/v1/agent-config`。标题命中只是线索：用 `/v1/memories/resolve?prefix=...` 解析短 ID，再读取 `/v1/memories/{memoryId}` 正文；被取代的记录应先读后继。分数表示相关性，不表示可信度；涉及早先项目、错误或约定时，按需换词补查。

存储前调用 `/v1/memories/candidates`，读取同主题候选全文，依次考虑 update > merge > attach > new。每条只存一件事，标题写成完整事实句，正文采用引擎策略要求的字面标记。新增 important 和所有合并必须有真实、相关且已读全文的父节点；没有合适父节点就保持 pending，不猜 ID、不强行存根节点、不降为 trivial 绕过要求。

| 操作 | API |
| --- | --- |
| 新建 | `POST /v1/memories` |
| 修改、挂靠、改标题 | `PATCH /v1/memories/{memoryId}` |
| 合并 | `POST /v1/memories/merge`，提交 `ids` 和 `parent_id` |
| 软删除 | `DELETE /v1/memories/{memoryId}` |
| 查询写回执 | `GET /v1/memories/receipts/{operationId}` |
| 同步状态 | `GET /v1/sync/status` |
| 触发同步 | `POST /v1/sync/trigger`；202 仅表示接受，随后查询 `/v1/operations/{operationId}` |

写入需要 Bearer 和从 health 固定的 `expected_scope`：`account_id`、`instance_id`、`generation`，以及适用的 `space_id`、`data_dir`。Runtime 必须原子校验 scope。保留 operation ID/idempotency key；结果未知时只读查回执和正文，禁止自动重发。成功回执后仍须核对实际 ID 和所有提交字段，包括完整正文、标题、父节点、importance、project、tags。只读、暂停、关闭及 off 策略始终适用。禁止把口令、令牌、私钥或不必要的个人信息写入记忆或查询。

## PreToolUse 写入守卫

守卫覆盖 remember、update、attach、extract、forget、restore 六类写操作（`memory_*` 工具名或含 `respire` 的 `mcp__...__` / `functions.` 形式；无关非 Respire 工具如 `mcp__filesystem__update` 放行）。这些 Respire MCP 写工具的目标实例无法与本地父节点读取器绑定，因此拒绝执行。读取仍可使用宿主 `/mcp`；可见写入使用 Shell 中以 `-q` 或 `--disable` 作为首参数的字面 `curl` JSON 请求，认证头写成 `-H "Authorization: Bearer $RSRS_RPC_TOKEN"`（也支持 `${RSRS_RPC_TOKEN}`），通过相同 Runtime 的 Bearer、scope 和父节点核验后执行。由宿主在环境中提供匹配的令牌，禁止在模型可见的命令中内联、打印或读回令牌明文。守卫仅将这两种指定占位符解析为客户端令牌，拒绝不匹配的 Bearer 和其他动态令牌。

Shell 检查同时覆盖 `command`、`cmd` 和 `script` 字段，以及命令序列中的每个请求。解析会去除 shell 引号，识别 `-XPOST`、`-H...`、`-d...` 和 `-sSXPOST` 等附着或组合短参数。除指定令牌占位符外，包装命令、动态替换、请求体文件、重定向或目标不唯一的 `/v1/memories` 请求均拒绝，保持 pending。`curl`/`wget` 的字面配置/文件间接输入（`-K`/`--config`/`-i`/`--input-file`/`--post-file`/`--body-file`）及动态写形态请求始终拒绝；其余动态 `curl`/`wget` 检查在出现 `/v1` 与 `memories`、端口 15169 或 `RSRS_` 线索时生效；HTTP 或脚本命令即使分开拼接 `/v1/` 与 `memories` 也会拒绝。普通非记忆动态 HTTP 命令、带 `-q`/`--disable` 的字面 GET 和 recall/candidates 请求不访问父节点读取器。

守卫通过 Bearer 访问 `/v1/memories/{memoryId}` 核对父节点 ID、正文类型和空间；提升 important 时还核对目标的父节点。认证失败、scope 不匹配、父节点不存在、清空父节点或不支持的变更路由均拒绝。守卫不会自己写库，也不会在拒绝消息中回显命令或凭据。父节点存在不证明主题相关，模型仍须阅读正文并判断。

## 配置

用户配置位于 `hooks/respire.config.json`，缺失时使用默认值；示例见 `hooks/respire.config.example.json`。连接设置使用 Runtime 客户端发现规则，不再配置可执行文件路径。

| 字段 | 默认 | 含义 |
| --- | --- | --- |
| `recall_threshold` | `0.0` | 召回分数下限，0 表示不额外过滤 |
| `recall_limit` | `5` | 标题条数 |
| `min_prompt_chars` | `2` | 最少检索字数 |
| `session_rules` | `true` | SessionStart 状态探测与引导 |
| `budget_chars` | `1500` | 标题注入预算 |
| `enabled` | `true` | 自动引导开关，守卫独立生效 |
| `store_nudge_every` | `1` | Stop 节流，0 关闭，N 为每 N 次检查 |
| `log` | `true` | 本地 `hook.log`，超过 256KB 清轮 |
| `skip_prefixes` | `[]` | 内部 recap 前缀列表 |

自动引导故障时记录安全错误并放行；已识别的写入在核验失败时拒绝。所有 hook 用 exit 0 和 Kimi 协议表达结果。HTTP 采用客户端超时，不重试写入；PreToolUse 核验总预算为 16 秒，宿主 hook 上限为 20 秒。

## 测试与发布

```sh
python3 scripts/validate_plugin.py
python3 -B -m unittest discover -s tests -p 'test_*.py' -v
bash tests/test_hooks.sh
bash tests/test_hooks.sh --store
```

Shell 入口调用同一套离线单元测试；兼容参数 `--store` 也不访问真实库。测试启动临时回环 HTTP Runtime，检查真实 HTTP 请求、凭据零调用、认证/scope/父节点失败、六类工具与 Shell 守卫、Stop 状态和发布策略。子进程审计拒绝 hook 再启动子进程、连接非测试端点或直接读取账号配置。测试不依赖真实账号，也不清理真实记忆。

CI 在 Linux、Windows、macOS 上运行校验和单元测试。发布脚本只归档指定提交；ZIP 校验要求包含 vendored 客户端，恢复发布不覆盖冲突资产。仓库没有单独的 `package.sh`，打包入口为 `scripts/release.py prepare`。本地测试不调用发布入口，以免归档旧 HEAD 而误称覆盖未提交改动。

## 验证边界

本仓离线测试不能替代真实 Kimi 安装、宿主事件分发、解释器选择、模型终止或真实 Runtime 验收。守卫也不是通用 Shell 沙箱：别名、任意脚本、隐藏外部调用和不触发 PreToolUse 的工具超出其可见范围。客户端的 health 预检不能单独消除账号切换竞态，最终仍依赖 Runtime 对 `expected_scope` 的原子校验。敏感信息扫描属于启发式检查。

## License

MIT
