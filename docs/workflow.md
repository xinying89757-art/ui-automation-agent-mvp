# Codex 阶段工作流

Excel 导入接受常见中英文表头别名并跳过无用例内容的行；缺少用例 ID 时使用模块和标题生成稳定 AUTO ID。非 ASCII 原始 ID 在报告中保留，路径和 Playwright grep 使用 ASCII case ID。

## 入口和职责

`uia-orchestrator` 是总入口。所有技能都由当前 Codex 会话按约定读取和执行，Python
脚本不包含模型 SDK，也不声称能够自己理解任意页面。技能按需加载关联材料，避免
一次把整份 Excel、所有 Intent 和知识库正文塞入上下文。

总控读取 `next` 返回的 action。每完成一阶段、一个批次或收到人工答复后重新调用
`next`，并持续循环处理所有 AI action 和 runnable case，直至所有用例均已结论并生成最终报告；
不得以中间进度摘要结束当前自动化任务。用户仅查询进度时使用 `status`，不自动开始执行。

| 阶段 | 输入与动作 | 完成门 | 下一步 |
|---|---|---|---|
| 提测导入 | Excel 按原行导入，文字需求和 Bug 通过 `go --request` 导入。按用例检索知识 | 来源与绑定可追溯 | HTML 审核 |
| HTML 审核 | `go` 编译审核材料；Agent 对照需求和设计补充存疑预期及关键断言 | 导入答复，待答仅阻断关联用例 | case-spec |
| case-spec | 已有 pathfinder 确认稿时不再从 Excel 重推入口、步骤和预期；lint 仍校验原文、词表和去重 | 独立目标；未知聚合 | gen |
| 预检/生成 | 环境、会话、数据预检；spec gen 按模板生成单用例文件 | 统一 fixture；标记自动推出覆盖 | execution |
| 探索 | `next` 对缺失知识目标返回 `explore`；按入口做限定快照/生成器探索 | 保存已验证知识候选；失败须有有界尝试证据 | spec gen / execution |
| 运行 | run-batch/wait 保留尝试；环境→会话→数据→定位/时序→业务分诊 | 每日 1 次，夜间 2 批同版本成功 | feedback |
| 反馈交付 | 生成审核候选与结果 | 长期写回经用户审核 | completed |

运行总状态为 active、waiting_human、delivery_pending 或 completed。每条用例的
阶段和工作状态分别保存；`result` 与 `stability` 分开，避免把代码已生成或一次成功
当成稳定完成。部分结果可随时报告，但不能将尚有未知工作表或未完成用例的运行标为完成。

## spec-pathfinder

`uia go` 在绑定已有脚本之后、生成新脚本之前运行 spec-pathfinder。每个需求（模块，否则工作表）写一份中文人审版和存疑清单，编号在同一次编译内稳定。没有 `--code` 时置信度最高为中。`--code 代码根` 会运行 `skills/spec-pathfinder/scripts/build-index.mjs`，把索引和 agent 执行版写到 `runs/<id>/spec-pathfinder/`，不写进 skill 目录。

存疑预期进入 HTML 审核，未知入口和控件先交给 Agent 查询知识并探索。没有新线索时再按受影响用例提问。人工答复保留来源，实际验证后才可作为知识候选。

确认稿可投影成 case-spec；尚未定位的起点可以是 `?名称`。Agent 手工修改过的规格由 Agent 维护，后续 `go` 不覆盖这些修改。已绑定的脚本执行前仍需检查相关审核答复。

## 调度和速度

默认批次上限 10 条，不限制总用例数。case-spec 分批消费原始用例；已就绪的脚本
立即执行。新运行的第一批只跑一条已就绪用例。记录首条结果后继续独立用例，清理失败只暂停依赖同一数据基线的用例。之后按公共业务流程选择能解锁最多用例的工作，P0/P1 在同等条件下优先。
已有兼容脚本优先重跑，公共流程只在需要时探索一次。

旧 Intent 和资产匹配执行链已退役，历史运行保留为只读。资产盘点及产品源码知识构建作为专项工具使用。
同一运行内通过验证的参数化能力可直接供其他用例使用。长期资产回写只生成可审阅
候选，默认不直接写入两个规范知识库。

## 人工问题

提测可选 `go --hints FILE_OR_TEXT` 或 `hints add --run R "页面=路径"`。不明确的入口先查询知识并探索；无新线索时按影响范围提问，关键路径可及时提问，其余先继续独立用例。人工答复先作为本次线索，实际验证后才可成为知识候选。
探索从 `snapshot --entry PAGE` / `generator --entry PAGE` 开始；`next` 优先选择缺失占位目标最少的 case，每次最多 8 个目标，同入口/frame 的其他 case 只有在共享这些目标时才加入。按返回的 `targets_by_case` 执行 action 的精确 `generator_command`；命令带 `--cases`/`--targets`，报告包含 case spec 的 step ID 与 placeholder 对应的唯一已验证 locator。快照命令示例：`uia.py snapshot --run R --node editor --entry PAGE --purpose TARGET --evidence evidence/TARGET.json`。Generator 成功后执行返回的 `hints promote --report` 命令；它自动保存唯一 locator 并绑定 placeholder，不需要手工 `--for`。Snapshot 结果用 `uia.py exploration-log` 按 case/目标记录，并传 `--duration-ms`。两次尝试、无进展或参考预算到达后，`next` 提醒评估；Agent 可以依据新线索继续，也可以创建人工问题，等待期间其他用例继续。菜单交互先滚动并尝试普通 click，失败后才使用 typeahead/Enter 或 ArrowDown/Enter；保持焦点在当前编辑器或触发控件。禁止猜测控件或在探索报告未成功时绑定。粗略路径转为 --goto/--step 后用 `hints confirm` 保存；仅已知入口到达且 generator 在指定 --interaction 失败后才可请求演示。

问题保存类型、影响用例、尝试记录和恢复位置。登录和凭证只接收状态/环境变量引用，
不在对话或清单中保存密码值。同一缺口合并询问，已经确认的业务答案再次使用；
如果新证据证明环境问题仍存在，重新打开该问题并保留以前的回答。

优先处理独立工作，最后集中提示必须人工处理的缺口。演示要求明确起点、操作目标、
数据范围和完成信号。只接收 Playwright 动作脚本，原文件留存，独立回放通过且清理
得到验证后才能用作注册依据。截图和 Trace 可补充证据。

## 重复运行与失败处理

新运行在 `runs/<run-id>/runner/` 内维护当前脚本与专用样本，公共运行器位于
`assets/playwright-runner/`。运行创建时复制已维护的公共文件，恢复时同步没有本地改动的
公共文件。已存在的链接式运行继续使用原路径。脚本包包含已登记用例及其所需测试依赖。

正式批次执行期间使用固定的脚本和依赖，并记录版本；结果成功写回后删除临时执行文件。
每次批次保留结果、断言、版本标识和证据，历史运行已有快照继续保留。每个用例保留当前
可复跑脚本；脚本修改后，历史版本未必能够重新运行。

每批使用新的进程、batch ID 和默认浏览器上下文。fixture 使用 batch/case 组合的
owner marker 准备独有数据，验证起点后才执行业务操作；无论断言成功与否都清理并
验证恢复。只读用例同样验证前置状态及基线。

稳定版本指纹包含 spec、静态本地导入、显式动态依赖、fixture、运行器配置、
相关数据规则和 case-spec（历史运行仍包含 Intent 与复用计划）。编辑后重新计数，原始尝试和版本记录继续保留。
每日交付把 `stability_passes` 设为 1。夜间回归设为 2，不能用重试、同一批里的页面复用
或历史 PASS 凑够第二次。一批内部可以复用编辑器会话，那只减少打开编辑器的时间。

`uia go` 的第一步是环境预检：登录、目标网站可选、内容编辑器能打开。失败则整批
`environment_blocked` 并停止，不执行用例。`SITE_NOT_ACCESSIBLE`、未找到目标网站、登录失败和站点加载超时属于
`environment`，与 automation、product、suspended 分开；报告给出各类占比。

业务断言通过 `businessAssertion` 标识，失败保留为 business_failure。准备、定位、
等待或生成错误为 automation_failure，保存诊断后最多两轮修复。修复不修改业务期望。
环境与产品问题进入问题队列；不能继续的用例最终明确分类。

新运行先单独执行首条就绪用例。此后全量 go 的代表用例冒烟和首结果时间预算仍可通过命令行配置，分别默认 3 条和 26 分钟。

清理失败写入共享 fixture 污染标记，同批后续依赖用例也在准备前检查标记；独立
fixtures 可继续。清理恢复需要实际证据，通过 `resolve-fixture` 清除对应标记。

执行中断时 active_batch 收据仍在。先确认原进程已退出；若已有完整 reporter 结果，
`recover` 导入它，否则保存中断证据后 abandon。被中断的写操作必须检查和恢复数据，
不能将缺失结果当成成功。

## 变更与兼容

每个 run 接收一份 Excel 的当前版本。重新导入按保存的身份映射对齐用例；排序或
源行号改变不重置业务结果，业务内容变动使对应 Intent 和执行结果失效。删除用例
进入历史归档，无法解析的工作表不会静默删除既有用例。

目标地址变化重新预检、发现并注册；数据规则变化只影响相关 fixture 的用例。
修改公共依赖使实际引用它的用例重新验证。认证状态恢复重新预检，不删除历史结果。

原有 Intent/reuse-plan 的 schema、历史运行和证据只读保留。需要复跑时检出历史 Git 版本。`cases/TC_PD_001` 是本地历史样本，包含产品环境信息，不纳入公开仓库。
项目技能与全局技能之间没有运行时路径依赖。

Xinying 已授权测试站及账号自由修改、保存、发布；实际可行时恢复数据以便复跑。

公开文件采用远程交接时，先运行不需要 hold 的用例，再准备 deferred 用例并最后生成请求。hold 写在环境私有记忆 `.auth/remote-holds/`；同环境的其他 run/clone 会阻止数据修改，但可运行只读用例。清理快照保留在本机，远程最终回执后按准备反序恢复。只有远程断言和本机恢复核验都通过才计通过/稳定。缓存结果保持等待；不可达不会冒充业务失败。到期通过 go 或 `remote-checks restore` 恢复，详细协议见 [remote-checks.md](remote-checks.md)。

### 知识库检索与回写

`go` 在问题清单、探索和 spec generation 之前运行索引检索：每例按页面/frame/版本/状态硬过滤，并把 case 与 spec 的目标、feature 和关键词送入 BM25 排序，再按每例 token 预算加载相关小文件。generator 与 spec-gen 只收到该用例命中项及其模式。`runs/<id>/knowledge-match.json` 保存所选条目、被预算截断条目和注入 token 数。报告记录 token p50/p95；对已知页面再次探索会增加 `re_explored_known_pages` 并作为 `process_issue` 显示。

report/close-out 和远程回执导入不自动写入长期知识。已执行成功的操作步骤可作为待审核候选，记录入口、控件、路线、来源和适用范围；断言与业务语义不作为知识证据。只有用户审核并批准具体变更后才运行 `kb writeback`。完整的入口与定位器成功记录仍按重复验证更新稳定性计数。两次独立失败会将同版本知识设为 `needs_review`，默认不注入。`kb prune` 超过 90 天未验证标为 stale；180 天无命中仅列删除候选，不删文件。历史扁平 `entries.yaml`/`page-map.yaml` 由 `knowledge merge` 迁移到按页面/组件/流程/模式拆分的 YAML 文件。

缺失 page-map 控件是探索任务，不是业务失败。Agent 根据证据和进展决定继续或提问；写入 catalog 但未绑定 `?placeholder` 不算该规格目标已发现。每次成功后运行 lint/gen，并继续调用 `next`；只有所有用例均结论并已生成最终报告后才结束。

控件就绪分为可见、可操作和数据就绪三个阶段。进入编辑区后确认目标可见、可编辑且重绘完成；保存前等待按钮可用，出现异步确认时等待并按已授权范围处理；回读面板须等待该对象的数据回填，再执行独立业务断言。就绪检查应记录为步骤，失败时保留最后成功步骤和失败步骤。历史记录缺少步骤证据时显示未记录。
