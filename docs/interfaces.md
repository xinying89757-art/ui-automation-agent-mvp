# CLI 与阶段接口

从项目根目录调用 `python3 scripts/uia.py`。正常结果为 JSON；`ok: false` 表示操作未完成。
退出码 0 为命令完成，1 为静态校验报告存在错误，2 为输入/阶段条件错误，130 为中断。
路径参数 `--run` 接受 run ID、运行目录或 manifest 文件。证据路径和注册路径相对运行目录；
coverage、hooks、dependencies 的代码路径相对该运行下的 runner。

命令实际执行需由 Codex 按技能推进。`next` 只返回下一动作，**不调用模型、不启动浏览器**。

本地网页提交与 `review-page ingest` 共用校验和保存逻辑，生成 `review-decisions.json` 和按用例
汇总答复及待答问题的 `review-handoff.json`。后者的 `processing: not_applied` 表示仅已接收，Agent
仍须逐项落实到执行规格、断言或本轮范围，再做校验；不会自动修改规格、写入知识库或运行测试。
没有版本信息的历史原型导出不能直接作为当前审核版本导入，需保留原件并人工对照审核项和来源。

已核对的入口答复可通过 `review-page apply-entry --run R --case C --review-id ID --review-source prototype`
接入匹配的运行内清单；旧原型仍记录无审核版本。规格完成后 `review-page bind-case --run R --case C
--review-source prototype --review-ids ID1 ID2` 记录审核项和规格指纹，要求原始用例未变化且通过规格校验；
Agent 仍须对照确认断言语义，工具不凭自然语言自动推断预期。新页面可用 `--review-source current`。

`login --run R --headed` 和 `run-batch --run R --cases C --headed` 使用有界面浏览器；已通过用例的同版本复跑
可加 `--rerun`，保留历史执行及门禁。`report --run R` 默认不写长期知识库；旧参数 `--no-knowledge-writeback` 仍可使用。经用户逐项审核并导出 JSON 后，才手动执行 `kb writeback --run R --review review.json`。
运行内新控件可写在 `state/page-map-overlay.yaml`（`pages` / `targets`），不能覆盖共享名称；批次快照包含该文件，
导出脚本包自动加载本轮 overlay；设置 `UIA_BATCH_KNOWLEDGE_ID` 可使用指定批次冻结的共享和运行内知识。它们不会自动提升为共享知识。

原型迁移可用 `review-page ingest-prototype --run R --file OLD.json --mapping MAP.json`：MAP 是旧 ID
到当前 ID 的一对一对象；命令核对运行、用例归属及已确认内容，另存来源摘要和 `reviewed_revision: null`，
不会声称审核过当前版本。自由文本答复需由 Agent 逐用例拆解为计划，写入 JSON：

```json
{"run_id":"R", "review_source":"review-decisions.json", "review_source_sha256":"答复文件的 SHA-256",
 "items":[{"review_id":"Q1", "case_id":"C1", "disposition":"implement", "scope":"产品描述",
           "instruction":"进入产品描述并打开 FAQ 面板"}]}
```

`review-page validate-plan --run R --file PLAN.json` 核验来源摘要及每个答复与关联用例的组合均有处理项；
`disposition` 支持 implement、partial_exclusion、exclude、blocked。通过仅表示覆盖完整、结构有效；
它不证明语义正确、规格已生成、控件已验证或测试可运行。规格和执行结果必须另行落实。

知识查询通过 `uia go` 自动按每例的页面/入口运行，结果写入 `runs/<id>/knowledge-match.json`，在 generator/spec-gen 之前完成。手动查询与维护命令：

```bash
python3 scripts/uia.py kb query --case TC-0004 [--run GO-id] [--max-tokens N]
python3 scripts/uia.py knowledge merge --from /path/to/assets/playwright-runner/knowledge --run-id GO-id
python3 scripts/uia.py kb validate
python3 scripts/uia.py kb prune [--stale-after-days 90] [--candidate-after-days 180]
python3 scripts/uia.py kb propose --run GO-id --file candidate.json
python3 scripts/uia.py kb writeback --run GO-id --review review.json
```

自动匹配按 case 的页面、frame 执行硬过滤，再仅保留 case 查询 BM25 分数大于 0 的条目，以及 case-spec 直接引用的入口、路线和目标；不会设置默认 token 上限。手动 `kb query` 只有显式传 `--max-tokens` 才应用上限。`knowledge-match.json` 继续记录每例实际用量，报告保留 p50/p95。索引过滤与排序见 [知识库设计](knowledge-base.md)。

历史结果用 `uia.py report --run R --as-run` 输出到 `reports/as-run/`。它按已记录的批次和对应的人工更正生成报告，不刷新当前执行版本、改写运行清单或清理旧批次。历史报告链接到原始批次，当前可执行脚本包仍由常规报告生成。

### `explore` action

直接通过 Playwright 进行的有界探索使用 `exploration-log --method playwright`，并关联实际证据；不要将其记作 snapshot 或 generator。

`next` 返回 `explore` 时先自主探索；若已经没有可行线索，也可提前评估并提问。它先选择占位目标最少、优先级最高的 case，每次最多 8 个目标；同入口/frame 的其他 case 仅在共享同一目标时加入 `case_ids` 和 `targets_by_case`。推荐执行 action 返回的 `generator_command`：它包含 `--cases` 和 `--targets`，generator 会把 step ID/占位目标清单写入 prompt，并输出逐目标的 `step_targets` 映射。快照可用 `snapshot --run R --node editor --entry PAGE --purpose TARGET --evidence evidence/CASE-TARGET-1.json` 保存脱敏后的入口、frame、失败步骤等结果元数据，不保存 DOM。

```bash
python3 scripts/uia.py exploration-log --run R --case CASE --target TARGET --method snapshot --purpose TARGET --result failed --evidence evidence/CASE-TARGET-1.json --duration-ms 1234 --note '到达入口后控件仍不可见'
```

成功的 snapshot 同样用 `--result ok` 记录。Generator session 自动记录各 case/target 的结果与耗时；运行 `hints promote --run R --report exploration/generator-SLUG.json` 后，promote 仅接受 `verified: true` 且 `match_count: 1` 的 step locator，写入运行内补充层、绑定 run 内占位符并重写 case-spec；通常不需要手动 `--for`。手动 `hints target`/`hints promote --for '?placeholder'` 仍可用于精确绑定。没有绑定目标不视为目标已解决。两次尝试、无进展或累计 5 分钟后，`next` 返回 `assess_exploration` 提醒 Agent 判断，不自动给出用例结论；Agent 也可以提前评估。`gap-assess --decision continue` 记录新线索并继续，`gap-assess --decision ask` 创建仅阻断相关用例的答疑；关键问题加 `--urgency critical`，其他问题在独立工作完成后集中提问。答复用 `answer --question ID --file answer.json`（JSON 字符串），并保存为未验证的 run 内知识候选；`candidate-verify --question ID --evidence PATH` 记录人工核对过的实测证据，不自动写入长期知识库。报告中的 exploration_duration_ms 记录次数、总时长和 p50/p95。

```bash
python3 scripts/uia.py exploration-log --run R --case C1 --target '?faq' --method snapshot --purpose faq --result failed --evidence evidence/faq.json --duration-ms 30000 --progress stalled --note '已查看产品描述，没有发现组件入口'
python3 scripts/uia.py gap-assess --run R --cases C1 C2 --target '?faq' --decision ask --page 产品描述 --reason '无进一步线索' --prompt '如何打开 FAQ 组件面板？'
python3 scripts/uia.py gap-assess --run R --cases C1 --target '?faq' --decision continue --reason '发现产品菜单，继续查看'
```

提问时 `--page` 表示业务适用范围，用于避免跨页面复用同名目标的答复；同一页面和目标的问题会合并。若本运行审核答复已覆盖该用例，先用 `gap-assess ... --review-id REVIEW_ID` 取回答复，再按适用范围验证。待处理的审核页问题只暂停其关联用例。

每完成探索、绑定、lint/gen、批次或恢复动作后都重新调用 `next`，继续处理 runnable 用例和其他 AI action，直至所有用例均已结论并生成最终报告；不能以中间摘要结束。

## 初始化、导入、状态与分组

配置三环境及公共登录见 [环境与登录说明](environments-and-login.md)。新增接口：

```bash
python3 scripts/uia.py env list
python3 scripts/uia.py setup --profile my-gray --environment gray --site en.example.com --account my-account
python3 scripts/uia.py init --run-id REQ-001 --profile my-gray
python3 scripts/uia.py login --profile my-gray --check-only
python3 scripts/uia.py login --run REQ-001
```

`setup` 的密码隐藏输入，或显式使用 `--credentials-file` / `--password-env`；不接受密码参数。
裸域名会探测 HTTP/HTTPS；写明协议则保持该协议。`profile set` 修改已有配置的站点、变更范围和稳定性次数，不手改 JSON：

```bash
python3 scripts/uia.py profile set --profile my-prod --site http://en.example.test \
  --mutation-allowed --scope llms.txt --stability-passes 1 --run REQ-001
```

`mutation.allowed: false` 且 `scope: []` 为只读。`scope` 中的名字是允许变更的功能；
用例的 `mutation_scope` 必须是其中的子集。`llms.txt` 允许在该站点上增删改这一功能，并要求清理被验证。
`stability_passes` 为 1 时，一次清理成功即交付；为 2 时需要夜间的第二批独立成功。
站点和范围只在 `init` 前的清单阶段修改；运行中 CLI 会拒绝并记录范围变更。专用测试站点如允许
编辑器内任意数据，需显式记录批准人与恢复要求：

```bash
python3 scripts/uia.py profile set --profile my-prod --mutation-allowed --scope '*' --editor-data-restorable
```

`login` 的 `--profile`、`--config`、`--run` 三选一，可加 `--force`；`--run` 成功后保存环境/站点证据并接入 preflight。
后台目标必须可达且已登录。公开站点失败只写入 `capabilities.public_frontend` 和脱敏后的原因，
不阻断后台用例；只有脚本调用 `waitForPublic` 的用例会等待公开站点。
命名环境的证据必须含当前环境 ID、实际初始地址、网络指纹及灰度标记，不可只沿用下方旧配置的 targets 示例。
旧 `init --config` 接口继续兼容。配置格式仍为 `uia-config.v1`，新增 `environment`、`network`、`site` 及 `auth.provider/credentials_file/identity`。

```bash
python3 scripts/uia.py go /path/to/cases.xlsx --profile my-prod
python3 scripts/uia.py go /path/to/cases.xlsx --profile my-prod --code /path/to/project
python3 scripts/uia.py init --run-id REQ-001 --config config/uia.local.yaml
python3 scripts/uia.py import --run REQ-001 --excel /path/to/cases.xlsx
python3 scripts/uia.py bind-specs --run REQ-001
python3 scripts/uia.py status --run REQ-001
python3 scripts/uia.py next --run REQ-001
python3 scripts/uia.py bind --run REQ-001 --cases TC-01 TC-02 --flows product-create --fixtures products
```

`go` 在导入和 bind-specs 之后运行 spec-pathfinder。默认只做无代码 v1，写出 `runs/<id>/spec-pathfinder/<需求>/SPEC-human-v1.md` 与 `DOUBTS-v1.md`。`--code` 额外运行索引器并写出执行版、证据附录和 v1→v2 升级记录；索引 JSON 只留在该 run 目录。业务存疑汇入 HTML 审核，未知入口及控件先由 Agent 探索。已手工修改的规格在后续 `go` 中保留。

导入响应会提示先运行 `bind-specs`，索引 `tests/*.spec.ts`。已有脚本在相关审核答复落实后执行。页面探索使用
`python3 scripts/uia.py snapshot --run REQ-001 --node page|content-admin|editor`：登录、打开目标页面、
输出脱敏 DOM 结构（含同源 `#backstage-innerpage`）后退出。禁止原始 page/body、cookie 或 storage dump。
无界面浏览器在站点选择或打开后台入口时超时，可以在原快照命令上加 `--headed`。该选项使用有界面浏览器，仍自动登录并执行相同的环境与站点校验。

`--isolated` 只用于已证明数据隔离的用例；多 worker 另需 registration 的
`isolation_evidence`。默认单 worker。

表头映射 JSON 示例（列号可为 Excel 字母或从 1 开始的整数）：

```json
{
  "产品管理": {
    "header_row": 2,
    "columns": {
      "id": "A", "module": "B", "title": "C", "priority": "D",
      "preconditions": "E", "steps": "F", "expected": "G", "data": "H"
    }
  },
  "说明页": {"ignore": true}
}
```

通过 `import --mapping /path/to/mapping.json` 提供，或回答 column_mapping 问题。
问题的答案文件只放单张工作表的 `{header_row, columns}` 对象，回答后重新导入。
空白负向输入按原样保存；读取公式文本，不求值。

`source.json` 保存原始 ID、sheet、rows、每个字段的原始单元格位置和原始内容，
业务内容指纹与位置分离。manifest 的规范 case ID 用于目录和 test 标题，原始 ID
始终保留。跨工作表重复 ID 加来源后缀，缺失 ID 按来源内容生成并保存映射。

## case-spec 与生成

格式见 [case-spec 契约](case-spec.md)。旧 advance/match/register 只保留历史兼容，
新代码不手填覆盖行号。

```bash
python3 scripts/uia.py spec lint --run REQ-001 --cases TC-0004
python3 scripts/uia.py spec gen --run REQ-001 --cases TC-0004
python3 scripts/uia.py spec render --run REQ-001 --cases TC-0004
python3 scripts/uia.py snapshot --run REQ-001 --node editor --frame '#backstage-innerpage'
python3 scripts/uia.py snapshot --run REQ-001 --node editor --open-target llms --scope '#backstage-dialog-customizeFile'
```

快照过滤隐藏节点、图标字符和敏感信息，并报告重复 role/name。lint 聚合未知目标及业务问题，
每条断言须引用 Excel 原始期望行/单元格。生成器输出统一 fixture、独立 spec 和覆盖标记；
TODO 不能进入执行。preflight 仍由真实浏览器证据接入。

## 探索、问题和演示

```bash
python3 scripts/uia.py explore --run REQ-001 --flow product-create --gap save-entry \
  --strategy accessible-name --seconds 80 --outcome unresolved --evidence evidence/save-entry.json
python3 scripts/uia.py question --run REQ-001 --kind product --subject target-product \
  --prompt "请确认目标产品的唯一标识" --cases TC-01 TC-02
python3 scripts/uia.py answer --run REQ-001 --question QUESTION_ID --file /path/to/answer.json
python3 scripts/uia.py replay-demo --run REQ-001 --question QUESTION_ID --evidence evidence/demo-replay.json
```

问题类型：login、environment、product、demo、column_mapping、preconditions。
`preconditions` 在导入时合并成一个问题。回答 `{"available":["item"],"unavailable":["item"]}`。
unavailable 的用例保持等待，结果留空，不记为 not_suitable。
`--key` 可显式提供缺口身份，默认按类型/subject/sheet 合并。人工回答用 JSON 值或对象，
不要包含凭证值。demo 回答为 `{"script":"/path/to/recorded.spec.ts"}`，导入后仍需独立回放。
回放证据含实际 `script_sha256`、`result: passed` 和 `cleanup_verified: true`。

## 文字提测

`uia.py go --request FILE --profile NAME` 接收 UTF-8 JSON，与 Excel 路径二选一。`--cases` 可以使用文件中的编号。保留同一文件路径、环境和验证项编号可以继续原运行。CLI 校验结构并执行现有流程，Agent 负责从文字和引用资料整理验证项。

```json
{
  "schema_version": "uia-text-request.v1",
  "kind": "requirement",
  "title": "产品名称搜索",
  "original": "按完整产品名搜索时，只显示名称匹配的产品。",
  "references": ["提测消息中的需求描述"],
  "cases": [
    {
      "id": "01",
      "title": "按完整产品名搜索",
      "module": "产品列表",
      "steps": ["打开产品列表并按一个已存在的完整产品名搜索"],
      "expectations": [{
        "quote": "按完整产品名搜索时，只显示名称匹配的产品。",
        "source": "提测消息中的需求描述",
        "method": "搜索后确认匹配产品可见，逐行检查名称与输入一致"
      }]
    }
  ]
}
```

验证项可加 `preconditions`、`priority`。预期无法确定时写 `expectation_question`，填写希望用户明确的可观察行为。用户答复后，用原样答复作为 `case-spec.v1` 断言的 `excel` 值并绑定该审核项。Bug 使用 `kind: "bug"`，可以用 `historical_actual` 单独保留材料中记录的旧表现。脚本通过 case-spec 生成或显式注册，运行内保存每版文字请求和实际批次证据。

## 执行、修复和恢复

```bash
python3 scripts/uia.py run-batch --run REQ-001 --cases TC-01 TC-02
python3 scripts/uia.py wait --run REQ-001
python3 scripts/uia.py preconditions --run REQ-001
python3 scripts/uia.py next --run REQ-001
python3 scripts/uia.py repair --run REQ-001 --case TC-01 --evidence evidence/diagnosis.json
python3 scripts/uia.py repair --run REQ-001 --case TC-01 --evidence evidence/new-diagnosis.json --new-cycle
python3 scripts/uia.py recover --run REQ-001
python3 scripts/uia.py recover --run REQ-001 --abandon --evidence evidence/interruption.json
python3 scripts/uia.py resolve-fixture --run REQ-001 --fixture products --evidence evidence/cleanup.json
```

`run-batch` 是实际启动浏览器的入口。保存 active batch 后运行独立 Playwright 进程，
并用 `runs/<id>/heartbeat.json` 每几秒写一次进度。`wait` 只读这个文件，不看 PID。
运行结束自动读取专用 reporter 结果；有通过用例时自动吸收定位。`record-run` 可显式导入同一 active batch 的结果，
不能导入未知批次或重复导入历史报告。脚本或依赖在执行期间变化不会计入成功。
同一批复用一个编辑器会话。每日 `stability_passes: 1` 时，这一次成功就是交付；
夜间任务设为 2，才需要另一批独立成功。公开文件缓存不作为当次断言。

清理恢复证据包含 `fixture_id`、`cleanup_verified: true` 及实际观察记录。清理后还需
回答相关问题，以保留人工/环境阻断的完整生命周期。只允许修复 automation_failure；
业务失败不得通过修复期望或填补负向数据转为通过。

需要结束无法继续的用例时：

```bash
python3 scripts/uia.py classify --run REQ-001 --case TC-01 --result environment_blocked \
  --reason "说明不能继续的具体原因" --evidence evidence/blocker.json
```

结果为 passed、business_failure、automation_failure、environment_blocked、
product_confirmation、not_suitable 或 interrupted。passed 只能来自实际批次报告，
不能用 classify 人工设置。

## 反馈、报告与校验

```bash
python3 scripts/uia.py feedback --run REQ-001 --case TC-01 --file /path/to/feedback.json
python3 scripts/uia.py report --run REQ-001
python3 scripts/uia.py validate
python3 scripts/uia.py validate --run REQ-001
```

反馈 JSON 为 `{case_id, items}`，items 可为空。每项包含 classification、summary、
evidence 文件引用列表；分类沿用 UPDATE_UI_KNOWLEDGE、UPDATE_EXISTING_ASSET、
NEW_ASSET_CANDIDATE、DO_NOT_PERSIST。回写候选可附 proposed_change、target_asset_id
和 before/after，项目不会自动应用。

`report` 可生成部分结果，未执行/等待用例清楚保留。JSON 和 Excel 包含逐条状态与指标，
HTML 支持筛选；脚本 ZIP 排除依赖、凭证与运行日志。只有源用例全部有最终结果、
未知工作表已解决、PASS 反馈完成且交付物齐全时，run 才进入 completed。

`validate` 检查技能引用、规格与代码覆盖，以及运行状态与证据一致性。
它不代替真实执行或证明页面定位稳定。校验不代替真实站点验证。


## 新需求提测与 HTML 审核

新需求的人审阶段默认使用本机审核网页。先准备审核材料，再启动该运行的网页。

```bash
python3 scripts/uia.py go /path/to/cases.xlsx --profile my-prod
python3 scripts/uia.py review-page serve --run GO-xxx
```

服务只在 `127.0.0.1` 开放临时链接。终端先输出 `review_ready` 和链接，保存后输出 `review_saved`，其中包含运行编号与已保存、待处理数量。Agent 收到回执后继续落实意见，服务保持开启以接收补充提交。按 `Ctrl+C` 可关闭服务，已提交的意见仍保存在运行记录里。重新启动会生成新链接。

静态 HTML 备选方式仍支持下载和导入。

```bash
python3 scripts/uia.py review-page render --run GO-xxx
python3 scripts/uia.py review-page ingest --run GO-xxx --file /path/to/GO-xxx-review.json
```

页面生成到 `runs/<id>/review.html`，自动显示运行清单中的问题。可选的 `runs/<id>/review-input.json`
提供 `title`、`questions` 与 `checks`。每项使用稳定的 `id`、`title` 和包含实际用例 ID 的 `cases` 数组，
可附 `description`、`source`、HTTPS `link`。问题可附现有 `answer`，同 ID 可补充系统问题。
关键断言用 `checks` 字符串数组说明操作、观察对象和通过条件。新关键项同时提供 `expectations`，键为关联用例 ID，值为该用例的一整条原始预期。审核页并列显示原文与验法。`review-page bind-case` 把已审核验法关联到引用该原文的断言编号，只有未落实的关联用例等待。定位或等待调整后可用原审核答复重新绑定。
网页直接提交意见，部分提交时只挂起待答项关联的用例。审核材料或已提交意见变化时，刷新页面重新确认，旧版草稿可在同一链接下对照。
Agent 按返回的决定更新相关规格并核验后继续执行。工具保存审核意见，业务步骤与断言由 Agent 按用例原文和审核结果落实。

新批次按冻结的 `snapshot/cases.json` 核对逐断言回执。关键本地断言用 `businessAssertion('A1', async observe => { … })` 的 `observe(value, slot?)` 保存与断言同一次采集的观察值。传短文本、数字或布尔值，使用不同的 `slot` 记录多个值；旧写法仍可用。缺少必要回执或关键观察值时显示「验证不完整」。公开前台断言需生成匹配的请求并通过远程回执验证。HTML 和 JSON 报告中的逐断言证据按批次保留，历史批次缺失的字段显示「未记录」。

```bash
.venv/bin/python scripts/uia.py preflight --profile my-prod
.venv/bin/python scripts/uia.py go /path/to/cases.xlsx --profile my-prod --cases TC-0004,TC-0016 \
  --smoke-size 3 --smoke-pass-rate 1 --first-result-budget-minutes 26
.venv/bin/python scripts/uia.py answer --run GO-xxx --question QUESTION_ID --file /path/to/answer.json
.venv/bin/python scripts/uia.py session-turn --run GO-xxx --id conversation-turn-1 --kind 发起
```

`uia preflight` 不带 `--evidence` 时现场检查登录、目标网站是否可选、内容编辑器是否打开。凭据只来自环境变量或 `.auth/`。失败时把整个 run 标为 `environment_blocked` 并停止，不执行用例。`--run` 加 `--evidence` 仍只校验已有浏览器证据。

`uia go` 在执行前先做预检，新运行的首条就绪用例单独执行，随后继续独立用例。后续全量批次仍沿用 `--smoke-size`（默认 3）和 `--smoke-pass-rate`（默认 1）。首个结果耗时超过 `--first-result-budget-minutes`（默认 26）时中止后续批次。

`--cases` 以逗号分隔；不传则保留全部用例。未知 ID 直接报错。省略 profile 时仅在恰有一份
私有配置时自动选择。相同工作簿路径、profile、用例范围恢复同一个 run；工作簿内容变化仍做来源对齐。
导入、索引既有脚本、真实环境自检、可恢复样本契约复用、case-spec 任务、前置聚合和可执行批次由 go 衔接。
只有全量业务指纹匹配才复用样本契约。未知工作簿由当前 Codex 会话编写契约，不会启动模型子进程。
已有脚本和新规格都须在相关审核答复落实后执行。等待答复的用例不会阻断独立用例。

HTML 审核页是新需求的人工审核入口。执行中新增问题使用 `answer --question --file` 保存答复；
旧 Intent 运行的原文件和报告可只读查看，需要复跑时检出历史 Git 版本。
环境记忆位于私有 .auth/environment-memory，绑定环境/站点/身份/网络指纹，权限 0600；不打印身份内容。跨运行只自动采用环境和授权条件，业务预期与入口答复在本运行内保留，未验证前不作为跨运行确认结果。
否定答案也长期记忆。记忆不代替实时可达性、认证和变更范围检查；同意 B 也不能扩大已锁定权限。
新发现的业务歧义和操作缺口可以在运行中提问；只等待受影响的用例，其他用例继续。明确预期后的实际不符先留证并按业务问题处理。
通过独立审核及原有 replay-demo 入口吸收动作脚本，不自动信任录制或改动断言。

会话适配器/当前 Codex 对每个用户消息调用一次 session-turn，稳定 id 去重。
四类计划内事件为发起、答清单、审核单、看报告；其余交互标记计划外。
HTML 审核提交和运行中答复分别计数；AI 调用 repair/classify/login 不计入人工介入。
没有接入会话轮次记录的调用者，无法从终端自动推断真实聊天轮次；指标只统计已记录事件。

报告的 Markdown/HTML/Excel 首先展示“结论、需要你处理、流程指标”，可见状态使用中文。
JSON 保留兼容的机器状态码，并附同样中文开头。`results.json` 的 `metrics` 与 `flow_metrics`，以及
`metrics.json`，都包含：`time_to_first_result_seconds`、`pass_rate`、`failure_class_counts`、
`failure_class_shares`（environment / automation / product / suspended，在已分类失败中的占比）、
`human_interventions_per_case`、`kb_hit_rate`（检索到且被规格或脚本实际引用的条目占比）、
`re_explored_known_pages`、`knowledge_injected_tokens` 的 p50/p95，以及 `rescued_by_midscene`
（计数字段，由并行改动写入 run；缺省为 0）。逐条结果带 `failure_class`。
`SITE_NOT_ACCESSIBLE`、未找到目标网站、登录失败和站点加载超时归入 `environment`，不再记为自动化失败。
review.json 包含复现、原始期望、实际失败、证据和受限脱敏截图。
只有公共控件文字白名单保留的弹窗截图可保留；任意输入、自由文字及媒体均遮罩，未采集时明确标注，
不替代成原始全页截图。截图不进入 scripts.zip。

## 公开文件远程交接（Phase 4）

```bash
.venv/bin/python scripts/uia.py remote-checks ingest --run RUN /path/to/results.json
.venv/bin/python scripts/uia.py remote-checks restore --run RUN
```

[完整协议及 schema](remote-checks.md)。限定用例的 go 正常完成后台保存、FAQ 准备和时序检查；公开前台不可达不挂起 defer_public 用例。交接文件为 `runs/<id>/remote-checks/{request.json,check.mjs}`，外部只需 Node 18+。回执保留 pass/fail/still-cached/unreachable 四类，严格绑定请求文件字节哈希、批次和版本；远程通过仍需本机恢复成功。等待远程的准备快照不发送到外部；最终回执会自动恢复，到期/取消可显式 restore，或通过 go 续跑处理到期恢复。

新修复轮次的诊断 JSON 包含 case_id、batch_id、observation、change 和 evidence（运行内证据文件路径列表）。轮次只适用于已清理的自动化失败，证据与关联批次保存在运行历史。

### 关键断言的证据

`case-spec.v1` 的断言可声明 `proof` 数组。每项包含稳定的 `id`、给审阅者看的 `label` 和描述采集对象的 `source`，可选 `equals` 指定需要核对的实际值。执行脚本在同一次采集中使用 `observe(value, slot, {id, source})`，槽位为 0–7。报告依据该批次保留的规格核对每项的来源、值、缺失与重复；新批次执行期间固定脚本，结果保存后保留脚本版本标识。证据不满足时显示「证据不足，待复核」，不改写批次原判定。旧记录没有来源时显示未记录。声明的来源仍需结合实际操作和视频核对。

重点通过场景和需复核的失败场景可以调用 `recordProofVideo(page, region, assertionId, async checkpoint => { … }, clipId?)`。从已登录页面的指定测试区域开始采集，关键状态出现时调用 `await checkpoint('画面说明')`。回放会在检查点停留。录制区域变大或缩小时，每帧保留原始比例，以留白补齐视频画布。断言失败仍尽量保存已录画面，业务异常照常抛出。只录制专用测试数据及相关控件。

片段与检查点先留在 `proof-video-quarantine`。人工或 Agent 检查完整视频和所有检查点的内容与操作覆盖后，使用 `uia.py proof-video --run RUN --case CASE --batch BATCH --assertion A1 --sha256 HASH [--clip ID]` 发布。报告核验媒体的字节哈希，显示时长、独立打开及下载入口，并在「关键画面」中显示检查点。历史短片标明操作覆盖未核验。采集不完整时显示待复核。

运行中已回答的业务问题可通过 `uia.py review-page bind-answer --run RUN --case CASE --review-id QUESTION --assertions A1` 关联相应断言。答复及断言内容变化时重新核对和绑定，批次只展示冻结时采用的决定。历史业务失败需要补充操作证据时，`run-batch --rerun` 校验失败批次的原规格、断言和清理证据。

测试数据处置可由 fixture 的可选 `dataDisposition(state)` 返回 `retained`、`deleted`、`restored` 或 `unchanged`。仅在核验通过后记录，历史核验标志保留原样。

视频由操作区域的采样帧按每秒 4 帧编码，采样和页面操作的实际耗时可能导致回放速度与真实速度不同；它适合观察状态变化，不能作为精确计时依据。超过 120 帧、区域离开视口或录制失败时，跳过视频并保留诊断，业务操作和断言照常执行。

读回滚动位置、初始化后正文等需要先稳定的数据时，可用 `waitForStableObservation` 检查实际观察值。把就绪检查放在业务断言之前，并以已记录步骤标明等待失败。组合前置未齐全时，用 `exploration-log` 记录具体缺项和脱敏准备摘要。目的为「测试数据准备」且证据为 `evidence/preparation-*.json` 的未完成项可随报告查看。
