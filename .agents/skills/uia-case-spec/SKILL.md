---
name: uia-case-spec
description: 从已导入 Excel 原文编写 case-spec.v1，校验后确定性生成单用例 Playwright，仅探索未知页面目标。
---

# Excel → case-spec → Playwright

Read `docs/case-spec.md` from the project root.

Use scripts/uia.py to import the source and bind existing specs. Review ambiguous
expectations and key assertions in the HTML review before executing affected cases.
Resume run.json; never create a multi-agent layer.
Read only each selected imported source.json. Write case-spec.yaml with schema_version,
case_id, intent, automatable {status: 'yes'|'needs-env'|'manual', reason}, required_env,
data_prep, mutation_scope, start_page, steps, assertions and questions (normally ~40 lines).

Use environment names from preconditions.yaml and AI data keys from
assets/playwright-runner/knowledge/data-prep.yaml (e.g. faq.count: 5); extend catalogs
rather than hardcoding case branches. Unsupported data handlers remain TODO.
Use named targets from assets/playwright-runner/knowledge/page-map.yaml; unknowns are
?name. No selectors in case-spec. Steps use open/click/fill/hover/select/check/uncheck/
press/upload/wait/close/assert, each with its own target and unique S-number.
A step whose wording is “press Enter” or “按回车” uses verb `press` and value `Enter`. Never generate that step as a click.
Before writing a case-spec or generating Playwright, consume the automatic per-case
knowledge match from `uia go` (or query `uia.py kb query --case CASE_ID`). The index
filters page/frame/version/status before BM25 ranking and loads only relevant files;
never read the whole catalog into the prompt. Token caps are opt-in via `--max-tokens`.
Page targets may reference `knowledge/patterns.yaml`: preserve `FRAME_JOIN`,
`RERENDER_RELOCATE`, and `OCCLUDED_SCROLL_OR_COLLAPSE` and let spec-gen compile them
to shared runtime helpers. Do not store transient snapshot references.
Use checks op disabled/enabled for blocked/available controls (native and aria-disabled).
Blocked / cannot save / 无法保存 / 置灰 expectations require a disabled check and an
assert observation step, never click a disabled control. Preserve every Excel error
message and dialog clause; missing errors remain business failures. Do not force-click.
For save-in-progress transitions, the initial click may precede a disabled assertion.

Assertions have A-number, after S-number, exact imported expectation cell/line in excel,
and nonempty checks. Preserve numbering, punctuation, all business clauses and blank
negative inputs. Never replace public-file expectations with editor-value assertions.

For a critical assertion, declare the observations needed to understand the result in its
optional `proof` list. Each item has a stable `id`, readable `label` and the actual
observation `source`; use `equals` only when an existing approved expectation supports
that exact value. Keep the original checks and reviewed business expectations. See
`docs/interfaces.md` for the evidence contract and historical compatibility.

Absent/ambiguous expectations become questions in the HTML review. Locator
and data preparation gaps use known routes/fixtures and bounded exploration first.
Before authoring code, map the source steps and approved method to the spec. Verify key actions and the exact object, and record the agreed pass condition against the original expectation.
For each mutating save, add an optional top-level read_back entry with an R-number, the
save step, field target and intended value, a named reopen target sequence, and save_target
that references its network rule. The generated test checks the save business response,
reopens the editor and records redacted intended/actual evidence; mismatches are classified
as save_not_persisted. Lint warns when a mutating save has no read-back declaration.
Checks shared across cases are allowed and reported as warnings; preserve each case’s independently required expectations. Close steps require hidden assertions; technical teardown stays in fixtures.

Run spec lint, spec gen and optionally spec render through scripts/uia.py. Unknown
steps emit throwing TODO markers and cannot run. Specs must import test/expect/
businessAssertion from support/fixtures, whose page fixture opens the editor.
Coverage derives from // @step S1 and await businessAssertion('A1', ...); no hand-filled lines.

Classify unmatched workbook preconditions; AI preparation and exploration are tasks,
while human-only conditions become scoped review questions.
Explore each node once: knowledge → snapshot --goto/--open-target/--step/--frame/--scope → generator_setup_page with tests/seed.spec.ts; Midscene only for visual expectations.
Write named targets into page-map.yaml (+ routes into flows) before writing specs; never persist snapshot refs. Continue writing/running other nodes while one is unknown.
Generator/healer output may change locators/waits only (approval mode approve); Midscene uses the DeepSeek key only from /home/box/.secrets/deepseek.env, exploration only, never in replay.
Strip icon glyphs, scope dialog locators, disambiguate repeated role/name pairs with a container.
Work on ready cases independently. Confirmed review decisions must be applied and
bound to each affected case-spec before its execution. Unanswered cases may wait while
other cases continue.
Start with snapshot --entry PAGE / generator --entry PAGE; translate rough hints to navigation, then persist concrete steps with hints confirm.
Generator rung = `uia.py generator --run R --purpose NODE --plan '...'`; retain its
actual output and evidence rather than treating self-reported attempts as proof.
Use exploration-log only for Midscene; demo/record_request only after the ladder, for cases referencing that unknown node. External calls: timeout 2h codex exec ... < /dev/null.

Run with run-batch/wait; triage environment → session → data → locator/timing → business.
Only locator/timing changes may be repaired automatically. Never relax assertions.
Xinying authorizes test-site editing, saving and publishing; restore practical baselines
for repeatability. Never print credentials, tokens, cookies, storage or account names.

## Public files, network controls and FAQ

Read docs/remote-checks.md. Use defer_public + remote_file with a catalog public
resource; quote the complete Excel expectation unchanged. @deferred markers record
handoff coverage only, never a local assertion pass. Resolve FAQ conditions from the
prepared list. Preserve immediate-update expectations separately from cache grace.
Use network_delay/network_release and request_count from knowledge/network.yaml.
double_click and attempt_click send real pointer events; observe + occurrence_count
count transient visible results. visible_text observes displayed loading text.
Use faq.count from data-prep.yaml, preserving original IDs/order/content and verifying
restoration; do not delete baseline records to force a smaller count.
