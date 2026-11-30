# startup-devops-baseline 运维 CLI 日志设计

**状态：设计稿，供实施与验收。** 适用于操作者从工作站或流水线调用项目的生命周期工具。首版优先覆盖 AWS dev/test 的完整演练，kind 与独立部署入口沿用同一约定。业务应用、控制器和监控系统继续使用各自的日志。个人首次使用只需终端，无需部署日志服务。

## 一次运行必须回答的问题

用户选了哪个环境和配置？工具当前在哪一步？实际启动了什么进程、准备修改什么？结果确认到什么程度？结束后能从哪里检查现场、下一步可以运行什么？

终端默认依次展示目标、主要阶段、关键命令、结果和文件去向。失败时，先说哪一步失败和已知影响，再给最短的检查命令。详细模式只改变可见性。现有退出码、确认参数、Terraform 行为、调用者读取的 JSON 和凭据来源都属于兼容要求。

## 基于当前实现的接入位置

以下路径均相对仓库根目录。

| 位置 | 当前行为 | 建议接入点 |
|---|---|---|
| `scripts/ops/cli.py` | 选择 inventory、环境、操作；部分命令在 stdout 返回 JSON；集中处理错误 | 建立一次运行的上下文，决定显示级别，统一生成结果与下一步 |
| `aws_preflight.py`、`aws_state.py`（位于 `scripts/ops/`） | 分别检查示例或个人输入；根据配置初始化 backend | 标明检查范围、实际输入文件和失败字段；backend 身份标明信息来自配置还是已初始化的 Terraform |
| `aws_provision.py`、`aws_deploy.py` | Terraform 计划及应用直接调用子进程；其他调用经 `run`、`Cluster.aws`、`Cluster.k`；集群部署进入 Python 函数 `apply_outputs` | 在真正执行的位置记录 argv；Python 内部步骤使用阶段名；同一个子进程只记录一次开始和一次结果 |
| `deploy_aws_stack.py` | 独立脚本从 stdin 读取 Terraform outputs，也进入 `apply_outputs` | 共用集群阶段日志；只记录输入来源和校验结果 |
| `aws_state_bootstrap.py` | 独立初始化，调用原生交互式 apply 或仅导出环境后端 | 保留 Terraform 的交互和返回码；记录 foundation state 路径、实际导出文件与冲突结果 |
| `aws_destroy.py`、`aws_retention.py` | 检查 AWS 和 state，执行分阶段销毁、数据保留及清理核验 | 分开记录计划删除、已请求删除、已确认消失、按策略保留、历史记录及未核验项 |
| `local.py`、`connections.py` | kind 已有命令回显；连接操作可能生成专用 kubeconfig 或备份 | 用同一套脱敏和显示规则替代重复回显；保留 kubeconfig 和备份的实际路径 |

直接在终端运行 Terraform 的用户继续看到 Terraform 原生输出。CLI 通过 Python 函数进入部署时，日志不应声称启动过独立部署脚本。Argo CD 自行同步的资源只记录观察到的状态和 revision，不将其算作 CLI 执行过的 kubectl 命令。

## 终端显示规则

| 操作 | 默认输出 | 使用拟议参数 `--verbose` 后 |
|---|---|---|
| 选择目标、预检 | 命令、环境、集群、region、inventory、tfvars、backend 类型与位置；账号在校验后标明已核验。失败给出文件和字段名 | 显示目标解析和只读检查的命令及用时 |
| Terraform | init、plan、apply 的实际命令；保留原生计划明细和 apply 进度；显示预览或执行、阶段结果 | 增加 show、state pull、output 等调用的安全命令描述 |
| 资源变更 | AWS/Kubernetes/Helm 的实际写操作、上下文、对象和结果；本地重要文件的创建、更新、复用、保留与清理 | 增加查找资源和验证结果的只读操作 |
| 等待 | 显示等待对象和条件；状态变化立即打印。长时间无变化时建议每 60 秒给一行已等时长和最后状态 | 展示各次探测和重试原因，保留原来的探测频率和超时 |
| 结束 | 总耗时、最后确认成功的阶段、失败或未运行的后续阶段、仍可用的文件、可执行的下一步 | 附加失败子进程状态码和允许显示的错误摘要 |

**执行记录与操作建议使用不同标记。** `[run]` 表示即将尝试执行，`[ok]` 表示该步骤确认成功，`[wait]` 表示等待，`[error]` 表示失败，`[file]` 说明文件去向，`[result]` 给出本次结果，`[next]` 给出可运行的命令。无法启动进程要写明启动失败；只有进程真正返回时才记录子进程退出码。记录包含环境和阶段，默认以阶段计时，持续时间使用单调时钟。

命令行从实际传给 subprocess 的参数列表生成，先逐项脱敏，再进行 shell 引用。工作目录或 `-chdir` 影响行为时一并显示。生成 `[next]` 时沿用真实解释器、脚本路径、inventory、环境名和必要参数，并对空格正确引用。需要秘密输入时使用文字指引。可复制命令不能带占位符、已清理路径或脱敏后的假参数。

## 两个容易误读的输出

以下是建议格式。仅用于说明显示行为；路径、耗时和结果均为示例。

**AWS up 预览的结尾**

```text
[ok] aws-dev / plan   计划已生成并通过 CLI 检查，耗时 18s
[file] 临时工作目录已清理，本次 plan 未留存
[result] aws-dev 预览完成；未执行 Terraform apply，集群部署尚未开始
[next] 重新规划并在检查通过后应用，再继续集群部署
.venv/bin/python3 scripts/ops/cli.py up --env aws-dev --confirm startup-devops-baseline-dev
```

运行中在目录创建成功时打印真实目录，plan 写入成功时再打印实际文件路径。清理完成后报告实际结果。若清理失败，报告未清理路径；同时保留最初的业务错误。进程被强杀时可能来不及输出结尾，缺少结尾不能推断成功或清理完成。默认不额外保存二进制 plan。

**Terraform apply 已成功，集群部署随后失败**

```text
[ok] aws-dev / apply   Terraform 已完成；EKS 的可访问性将在连接阶段核验
[error] aws-dev / gitops   等待 Application 同步超时；最后观察状态 OutOfSync
[file] 专用 kubeconfig 已保存，见上方实际路径
[result] 基础设施已应用；GitOps 部署尚未通过核验
```

此时的下一步应为针对该 Application 的只读检查，带上实际 kubeconfig、namespace 和资源名。确认原因后，可从独立的 deploy 阶段重试。如果 apply 自身中断，记录“可能已部分变更”，引导重新查看所选 state 的 plan。CLI 没有验证回滚时不要输出“已回滚”。

## 场景语义

- **预检、预览、干跑。** preflight 标明检查的是示例或个人文件。dry-run 列出拟执行阶段，不能产生 `[run]` 行。真正的 plan 可能初始化后端、读取云资源和创建临时文件，因此结论写“未执行 apply”，而非“未执行任何操作”。
- **local 与 S3。** 区分 kind 本地集群和“在 AWS 部署、state 存本地”。本地 state 显示解析后的路径；S3 显示 backend 配置文件及已知的 bucket/key。可输出已配置的 KMS 标识；实际加密和资源归属须有独立核验才能下结论。
- **state-bootstrap。** 显示 bootstrap 自身的 state 路径、选定环境的输出路径；区分创建、无变更、仅导出、相同文件已复用、文件不同已保留。Terraform 成功、导出失败时，两种结果均应展示，并给出针对原 state 的导出重试命令。
- **destroy。** 预览与已执行的删除使用不同动词。EKS/VPC 已核验不存在，可以按项报告；state bucket 在环境计划外，按“共享后端保留”报告。启用数据保留时另列快照和备份；AWS 返回已安排删除时保留这个状态。账号范围内的未扫描资源不能归入“零残留”。现有 teardown receipt 继续承担恢复职责。
- **等待与重试。** 对重复等待只显示状态变化和心跳。写入后响应中断时记录结果未知；除非原操作已有重试语义，日志层不能自行重放写命令。Ctrl+C 应保留原有的中断处理，并输出能确定的最后阶段。

## 输出通道、落盘和脱敏

首版采用终端文本并增加 `--verbose`。CLI 自身的进度、命令记录、错误和提示发往 stderr。已有 `show`、`preflight`、`--dry-run` 的 JSON 命令保持 stdout 可直接解析。对 Terraform 交互式 apply 保留原有输入、终端显示和确认提示。避免为记录日志而捕获整段 Terraform 计划、缓冲全部进度或改变返回码。

如需将多次运行交给 CI 归档，第二阶段增加显式 `--log-file PATH` 写入 JSON Lines。默认不额外落盘或上传日志。文件仅接收经过脱敏的事件，不复制 Terraform/Kubernetes 原始输出。独立运行生成独立文件，文件权限建议 0600；同名文件不静默覆盖。显式选择落盘却无法创建文件时，应在变更开始前给出清楚诊断。运行中写盘失败要提示日志不完整，并保留实际操作的结果。归档期限由项目或 CI 制品策略配置。

结构化记录建议包含 UTC 时间、run_id、环境、操作、阶段、事件和结果；按需附加 cluster、脱敏 argv、cwd、耗时、退出码、文件状态。输入未完成校验时允许目标字段为空。一次 CLI 调用共用 run_id；凭时间和 run_id 可以关联同次运行的记录。示例如下：

```json
{"timestamp":"2026-11-30T01:00:18Z","run_id":"example-01","environment":"aws-dev","operation":"up","phase":"plan","event":"command_finished","tool":"terraform","exit_code":0,"duration_ms":18230}
```

**在命令执行边界脱敏，同时覆盖错误路径。**

- 普通命令显示已知可公开的选项、资源地址和文件路径。含凭据的 URL、内联变量、补丁、JSON 请求体、token、签名查询参数和凭据参数值应遮盖；同时处理分离参数和 `--flag=value`。未知或无法判定的负载只记录工具、操作和目标。
- `private=True` 调用沿用强保护，只输出安全的操作描述和结果。stdin 的 Secret、manifest、kubeconfig、state、Terraform outputs JSON、plan JSON 和子进程环境均不回显。文件可以报告路径，日志不读取其内容。详细模式沿用相同保护。
- 原样打印 CalledProcessError、argv、stderr 或 traceback 都可能绕过脱敏。错误摘要优先保留工具名、退出码、资源类型、允许显示的诊断和修复位置；私人数据读写失败时不要回显载荷。
- Terraform 的交互式原生输出有独立边界。IaC 作者仍须正确标记敏感变量和 output；默认不启用 TF_LOG、shell xtrace 或收集完整终端转录。不要承诺能清洗外部工具自行输出的所有内容。

## 实施顺序与验收

**第一批：优先解决当前 AWS 演练看不清的地方。** 在现有执行入口复用一套事件渲染和命令脱敏方法，先接入预检、up、create、plan、bootstrap；调用点提供阶段和敏感性，渲染器负责格式。阶段层记录“为何执行”，子进程边界记录“执行了什么”。保持现有 run 函数、Terraform IAM 设置和资源生命周期职责。

**第二批：补齐相同语义。** 将独立集群部署、destroy、kind、connect 接入同一机制，替换重复回显，统一轮询和错误出口。第三批按 CI 实际接入需要增加 JSONL；同一事件渲染到各输出端，避免维护两套流程。

| 验收情形 | 关键断言 |
|---|---|
| up 预览 / 确认执行 | 预览有 plan 而无 apply、无集群写入；确认执行关联本次新生成的 plan；临时路径清理后不会出现在 next 命令 |
| 预检失败 / 子进程启动失败 | 告知实际文件和字段或缺失工具；尚未发生的 AWS 写入不标为成功；保持原退出码 |
| apply 失败 / GitOps 超时 / 中断 | 保留主错误、已完成阶段、未知结果和清理结果；进程中断不误报回滚 |
| 多环境和独立脚本 | 相同命令分别选择 dev/test 后有正确环境、集群和 backend；CLI 内部调用与独立脚本没有虚构或重复的进程记录 |
| bootstrap / destroy | 覆盖 SSE-S3、复用/新建 KMS、仅导出冲突；销毁摘要区分保留、已确认删除和未核验 |
| 敏感输入及子进程失败 | 在 argv、stdin、私有 stderr、URL 和异常中注入测试标记；默认、verbose 和文件事件中均找不到标记；私有输出对调用方仍可用 |
| 机器读取与重试 | stdout 原有 JSON 可解析，等待不刷屏，带空格路径的下一步命令可解析；详细模式不改变命令次数、参数或资源结果 |

首轮真实演练优先看三段完整记录：默认 local state 的 AWS up 预览、确认 up、环境 destroy。再把同一套验收用于 S3 首次创建和已有后端复用。这样可以先验证操作者从终端能否独立判断下一步，再决定是否需要集中采集。
