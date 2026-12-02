from __future__ import annotations

import copy
import html
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import quote

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

from .common import UiaError, atomic_write, elapsed, file_hash, inside, now, read_json, read_yaml, summary
from .secrets import drop_unsafe_artifacts, scrub_text, unsafe_attachment
from . import metrics as run_metrics


STATUS_ZH = {"remote_pending": "待远程检查", "remote_cached": "公开文件仍在缓存期", "remote_unreachable": "远程不可达或无法验证","passed": "通过", "business_failure": "业务失败", "save_not_persisted": "保存未生效（后台读回不一致）", "automation_failure": "自动化失败",
             "environment_blocked": "环境阻断", "product_confirmation": "待业务确认", "not_suitable": "不适合自动化", "suspended": "挂起（流程/知识缺口）",
             "interrupted": "已中断", "stable": "已稳定", "unstable": "未稳定", "candidate": "待复验",
             "not_run": "未执行", "pending": "待处理", "runnable": "可执行", "running": "执行中",
             "waiting_human": "等待前置", "finished": "已完成", "open": "待回答", "answered": "已回答",
             "closed": "已关闭", "deferred": "待异步审核", "active": "进行中", "delivery_pending": "待交付",
             "completed": "已完成", "waiting": "等待前置"}


def zh(value):
    return STATUS_ZH.get(value, value) if value is not None else "未执行"


def opening(m, metrics, review):
    from collections import Counter
    counts = Counter(zh(c.get('result')) if c.get('work_status') != 'waiting_human' else '等待前置' for c in m['cases'].values())
    conclusion = '本次共 ' + str(len(m['cases'])) + ' 条：' + '，'.join(str(n) + ' 条' + label for label, n in counts.items()) + '。'
    waiting = [cid + '：' + c.get('classification', {}).get('reason', '见审核单') for cid, c in m['cases'].items() if c.get('work_status') == 'waiting_human']
    duplicates = [cid + '：' + c['duplicate_script_warning'] + ' 执行 ' + (c.get('registration') or {}).get('script', '')
                  for cid, c in m['cases'].items() if c.get('duplicate_script_warning')]
    if duplicates:
        waiting.append('重复脚本选择：' + '；'.join(duplicates))
    remote = [cid for cid, c in m['cases'].items() if c.get('work_status') == 'remote_pending']
    if remote:
        waiting.append('公开文件待远程验证：' + '、'.join(remote) + '；见 remote-checks/request.json，不计通过。')
    needs = waiting + ([f"异步审核单 {len(review['items'])} 项；断言建议默认不应用。"] if review['items'] else [])
    if m.get('initial_review_required'):
        interaction_text = f"HTML 审核 {metrics.get('human_review_submissions', 0)} 次，中途提问 {metrics['mid_run_questions']} 次，中途答复 {metrics.get('mid_run_answers', 0)} 次，"
    else:
        interaction_text = f"清单问题 {metrics['checklist_questions']}（入口问题 {metrics.get('entry_question_count', 0)}），清单回答 {metrics['checklist_answers']}，中途提问 {metrics['mid_run_questions']}，"
    metrics_text = (interaction_text + f"计划外人工介入 {metrics['unplanned_interventions']}，会话轮次 {metrics['session_turns']}；"
                    f"脚本实际执行覆盖率 {metrics['script_coverage']['ratio']:.1%}；"
                    f"越权 {metrics['scope_violations']}，泄露 {metrics['leak_hits']}，未审核断言变更 {metrics['unreviewed_assertion_changes']}。")
    metrics_text += (''.join(f"{label} {value / 1000:.1f} 秒。" if value is not None else f"{label} 未记录。"
                               for label, value in [('前置准备', metrics.get('preparation_duration_ms')),
                                                    ('正式执行', metrics.get('execution_duration_ms'))]))
    if metrics.get('timing_unrecorded_attempts'):
        metrics_text += f" 另有 {metrics['timing_unrecorded_attempts']} 次历史执行缺少准备计时，未计入分阶段耗时。"
    if metrics.get('time_to_first_result_seconds') is not None:
        metrics_text += f"首个结果耗时 {metrics['time_to_first_result_seconds']:.1f} 秒。"
    if metrics.get('pass_rate') is not None:
        metrics_text += f"通过率 {metrics['pass_rate']:.1%}。"
    shares = metrics.get('failure_class_shares') or {}
    if shares:
        metrics_text += "失败分类占比：" + "，".join(
            f"{name} {shares.get(name, 0):.1%}" for name in ("environment", "automation", "product", "suspended")) + "。"
    if metrics.get('human_interventions_per_case') is not None:
        metrics_text += f"每条用例人工介入 {metrics['human_interventions_per_case']:.2f}。"
    hit = metrics.get('kb_hit_rate') or {}
    if hit.get('rate') is not None:
        metrics_text += f"知识检索 {hit.get('retrieved', 0)} 条，规格或脚本文本匹配 {hit.get('used', 0)} 条。"
    verified = metrics.get('verified_knowledge_use') or {}
    metrics_text += f"有执行证据的知识使用 {verified.get('count', 0)} 条。"
    if metrics.get('rescued_by_midscene') is not None:
        metrics_text += f"Midscene 挽救 {metrics['rescued_by_midscene']}。"
    smoke = m.get('smoke') or {}
    if smoke:
        rate = smoke.get('pass_rate')
        rate_text = '无结果' if rate is None else f"{rate:.0%}"
        metrics_text += f"冒烟 {smoke.get('status')}，通过率 {rate_text}，门槛 {smoke.get('bar')}。"
    abort = m.get('abort') or {}
    if abort.get('reason') == 'first_result_budget':
        metrics_text += f"已停止：首个结果超过 {abort.get('budget_minutes')} 分钟。"
    if metrics.get('re_explored_known_pages', 0):
        metrics_text += f"流程问题：已知页面重复探索 {metrics['re_explored_known_pages']} 次（re_explored_known_pages）。"
    if metrics.get('exploration_for_missing_controls', 0):
        metrics_text += f"缺控件探索 {metrics['exploration_for_missing_controls']} 次（exploration_for_missing_controls）。"
    if metrics.get('knowledge_injected_tokens', {}).get('count'):
        kb = metrics['knowledge_injected_tokens']
        metrics_text += f"知识注入 token p50/p95：{kb['p50']}/{kb['p95']}（{kb['count']} 条用例）。"
    writeback = m.get('knowledge_writeback', {})
    if writeback.get('count'):
        metrics_text += ' 历史知识写回记录：' + '、'.join(x['name'] for x in writeback.get('added_or_updated', [])) + '；当前入库状态以长期库及审核记录为准。'
    if writeback.get('partial_count'):
        metrics_text += f" 历史记录中有 {writeback['partial_count']} 项成功步骤的部分知识写回。"
    checklist = m.get('questions', {}).get('run-preconditions', {})
    if (checklist.get('entry_count', 0) and checklist.get('memory_answer_count') == checklist.get('entry_count')
            and checklist.get('status') == 'answered' and metrics['checklist_questions'] == 0):
        metrics_text += f" 清单全部来自环境记忆（{checklist['memory_answer_count']} 项），本次 0 问。"
    return [{'title': '结论', 'text': conclusion}, {'title': '需要你处理', 'text': '\n'.join(needs) or '无。'},
            {'title': '流程指标', 'text': metrics_text}]


def waiting_seconds(m):
    entries = [q for q in m["questions"].values()]
    entries += [prior for q in m["questions"].values() for prior in q.get("previous_answers", []) if prior.get("created_at")]
    intervals = sorted((q["created_at"], q.get("answered_at") or now()) for q in entries)
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return sum(elapsed(start, end) for start, end in merged)


def brief_error(attempt, cfg=None):
    return scrub_text(" ".join(attempt.get("errors") or []), cfg)[:180]


def excel_safe(value):
    """Remove terminal escapes and Excel-forbidden controls from presentation only."""
    if not isinstance(value, str):
        return value
    return ILLEGAL_CHARACTERS_RE.sub('', re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', value))


def append_excel(sheet, values):
    sheet.append([excel_safe(value) for value in values])

def cleanup_label(attempt):
    disposition = {'retained': '保留', 'deleted': '删除', 'restored': '恢复',
                   'unchanged': '未产生持久改动'}.get(attempt.get('data_disposition'), '处置未记录')
    verified = {True: '已核验', False: '未通过'}.get(attempt.get('cleanup_verified'), '核验未记录')
    return disposition + ' · ' + verified


def batch_knowledge(base, manifest, cid, batch_id, verified):
    batch = next((item for item in manifest.get('batches', []) if item['id'] == batch_id), {})
    result = {'feature_matches': None, 'loaded_ids': None, 'verified_uses': [
        {'id': row['id'], 'step': row['step']} for row in verified if row.get('case_id') == cid and
        row.get('batch_id') == batch_id]}
    if not batch.get('directory'):
        return result
    try:
        source = inside(base, batch['directory']) / 'snapshot/knowledge-match.json'
        if source.is_file() and file_hash(source) == batch.get('knowledge_snapshot_sha256'):
            data = read_json(source)
            result.update(feature_matches=[row['id'] for row in data.get('features', {}).get(cid, [])],
                          loaded_ids=sorted(data.get('matched', {}).get(cid, {})))
    except (KeyError, ValueError, OSError, UiaError):
        pass
    return result


def checked_proof_media(base, parent, entry):
    try:
        asset = inside(base, entry['path'])
        return asset.parent == parent and asset.is_file() and file_hash(asset) == entry.get('sha256')
    except (KeyError, TypeError, ValueError, OSError, UiaError):
        return False


def pending_preparation(case, m, base):
    if case.get('result') is not None:
        return []
    tasks = [{'label': row['label']} for row in m.get('precondition_tasks', [])
             if case['case_id'] in row.get('cases', [])]
    attempts = {row['target']: row for row in case.get('explore_attempts', [])
                if row.get('purpose') == '测试数据准备' and row.get('target')}
    for row in attempts.values():
        if row.get('result') != 'failed':
            continue
        evidence = row.get('evidence')
        # Preparation summaries are safe to link. Raw browser snapshots are not.
        if isinstance(evidence, str) and re.fullmatch(r'evidence/preparation-[\w.-]+\.json', evidence) and inside(base, evidence).is_file():
            tasks.append({'label': row['target'], 'reason': row['note'], 'evidence': evidence})
    return tasks


def attempt_classification(case, attempt):
    decisions = case.get('classification_history') or ([case['classification']] if case.get('classification') else [])
    return next((row for row in reversed(decisions) if row.get('result') and
                 ((row.get('batch_id') and row['batch_id'] == attempt.get('batch_id')) or
                  (row.get('evidence') and row['evidence'] == attempt.get('evidence')))), {})


def recorded_outcomes(m):
    """Project the last recorded attempt and its review without promoting a current version."""
    view = copy.deepcopy(m)
    from .failures import judge_result
    required = m['config']['execution']['stability_passes']
    for case in view['cases'].values():
        attempts = case.get('attempts') or []
        if not attempts:
            continue
        attempt = attempts[-1]
        decision = attempt_classification(case, attempt)
        result = decision.get('result') or attempt.get('result')
        if not decision and case.get('version') == attempt.get('version') and case.get('remote_status'):
            result = case.get('result') or result
        if result is None:
            continue
        streak = 0
        if result == 'passed':
            for prior in reversed(attempts):
                if prior.get('result') != 'passed' or prior.get('version') != attempt.get('version'):
                    break
                streak += 1
        stability = ('stable' if streak >= required else 'candidate') if result == 'passed' else 'unstable'
        case.update(result=result, version=attempt.get('version'), stage='finished', work_status='finished', stability=stability,
                    pass_streak=streak, classification=decision or None,
                    failure_class=judge_result(result, [])[1] if decision else
                    (judge_result(result, [])[1] or attempt.get('failure_class')))
    return view


def recorded_script(base, attempt):
    script = Path(attempt.get('script') or '')
    if script.parts[:1] != ('runner',) or not attempt.get('evidence') or '..' in script.parts:
        return None
    batch = inside(base, attempt['evidence']).parent
    frozen = batch / 'snapshot/files' / script.relative_to('runner')
    return frozen.relative_to(base).as_posix() if frozen.is_file() else None


def proof_batch_context(base, manifest, case_id, attempt):
    """Show only evidence actually present in the matching batch snapshot."""
    result = {'environment': '未记录', 'spec_snapshot_sha256': None, 'script_sha256': None, 'file_dependencies': []}
    batch = next((row for row in manifest.get('batches', []) if row.get('id') == attempt.get('batch_id')), None)
    if not batch or not batch.get('directory'):
        return result
    try:
        directory = inside(base, batch['directory'])
        config_path = directory / 'config.json'
        if config_path.is_file():
            environment = read_json(config_path).get('environment') or {}
            result['environment'] = environment.get('id', '未记录') if isinstance(environment, dict) else '未记录'
        cases_file = directory / 'snapshot/cases.json'
        versions_file = directory / 'snapshot/versions.json'
        if not (cases_file.is_file() and versions_file.is_file() and
                file_hash(cases_file) == batch.get('cases_snapshot_sha256')):
            return result
        result['spec_snapshot_sha256'] = batch['cases_snapshot_sha256']
        spec = read_json(cases_file).get(case_id, {}).get('spec') or {}
        versions = read_json(versions_file)
        files = versions.get('files', {})
        if versions.get('versions', {}).get(case_id) != attempt.get('version'):
            return result
        recorded_manifest = file_hash(versions_file) == batch.get('versions_snapshot_sha256')

        def recorded_hash(name):
            recorded = files.get(name)
            if not recorded:
                return None
            snapshot = inside(directory / 'snapshot/files', name)
            if snapshot.is_file():
                return recorded if file_hash(snapshot) == recorded else None
            return recorded if recorded_manifest else None

        script = attempt.get('script') or ''
        if script.startswith('runner/'):
            result['script_sha256'] = recorded_hash(script[len('runner/'):])
        for name in spec.get('file_dependencies', []):
            result['file_dependencies'].append({'path': name, 'sha256': recorded_hash(name)})
    except (OSError, ValueError, TypeError, KeyError, UiaError):
        pass
    return result


def make_report(base, m, writeback=False, *, as_run=False):
    if writeback:
        raise ValueError("Knowledge writeback requires an explicit reviewed selection")
    current_cases = m['cases']
    if as_run:
        m = recorded_outcomes(m)
    from .experience import review as build_review
    review = build_review(base, m, persist=not as_run)
    removed = 0 if as_run else drop_unsafe_artifacts(base / "batches")
    out = base / "reports" / "as-run" if as_run else base / "reports"
    evidence_prefix = '../../' if as_run else '../'
    out.mkdir(parents=True, exist_ok=True)
    for c in m["cases"].values():
        for attempt in c.get("attempts") or []:
            attempt["errors"] = [scrub_text(item, m["config"]) for item in (attempt.get("errors") or [])]
            attempt["attachments"] = [item for item in (attempt.get("attachments") or []) if not unsafe_attachment(item)]
    from .failures import failure_class_for_case
    records = []
    verified_media_hashes = set()
    verified_uses = run_metrics.verified_knowledge_use(base, m)['records']
    text_request = next((row for row in m['sources'] if row.get('kind')), None)
    for c in m["cases"].values():
        records.append({k: c.get(k) for k in ("case_id", "original_id", "title", "module", "priority",
                       "sheet", "rows", "stage", "work_status", "result", "stability", "pass_streak",
                       "flow_ids", "fixture_ids", "repair_rounds", "repair_cycles", "attempts", "feedback", "classification", "classification_history", "case_spec", "review_binding", "spec_first_lint", "spec_lint", "remote_status")})
        current = current_cases[c['case_id']]
        records[-1]['current_execution'] = {k: current.get(k) for k in
                                            ('work_status', 'version', 'invalidation_reason')}
        records[-1]['preparation_pending'] = pending_preparation(c, m, base)
        records[-1]['failure_class'] = failure_class_for_case(c)
        records[-1]['result_label'] = zh(c.get('result'))
        records[-1]['script_binding'] = c.get('script_binding')
        records[-1]['read_back'] = (c.get('attempts') or [{}])[-1].get('read_back')
        records[-1]['duplicate_script_warning'] = c.get('duplicate_script_warning')
        records[-1]['work_status_label'] = zh(c.get('work_status'))
        records[-1]['stability_label'] = zh(c.get('stability'))
        attempt = c["attempts"][-1] if c.get("attempts") else None
        records[-1]["script"] = (c.get("registration") or {}).get("script")
        if as_run:
            records[-1]["script"] = recorded_script(base, attempt) if attempt else None
        classification = c.get("classification") or {}
        records[-1]["reason"] = classification.get("reason", "") if isinstance(classification, dict) else ""
        if c.get("result") == "save_not_persisted":
            records[-1]["reason"] = "保存未生效（后台读回不一致）"
        elif attempt and attempt.get("executed") and c.get("result") == "passed":
            records[-1]["reason"] = brief_error(attempt, m["config"])
        elif attempt and attempt.get("executed") and c.get("result") in {"business_failure", "save_not_persisted", "automation_failure", "interrupted"}:
            records[-1]["reason"] = brief_error(attempt, m["config"]) or records[-1]["reason"]
        elif not records[-1]["reason"] and attempt:
            records[-1]["reason"] = brief_error(attempt, m["config"])
        records[-1]["reason"] = scrub_text(records[-1]["reason"], m["config"])
        evidence = records[-1].get('read_back')
        if evidence and evidence.get('ok'):
            records[-1]["reason"] = (records[-1]["reason"] + "；" if records[-1]["reason"] else "") + "后台读回：" + str(evidence.get("actual", "")) + " ✓"
        records[-1]["media"] = [evidence_prefix + a['redacted_screenshot'] for a in c.get('attempts', []) if a.get('redacted_screenshot')]
        remote = {(entry.get('batch_id'), entry['request']['assertion_id']): entry
                  for entry in m.get('remote_checks', {}).values()
                  if entry.get('request', {}).get('case_id') == c['case_id'] and entry['request'].get('assertion_id')}
        assertion_attempts = []
        for attempt in c.get('attempts', []):
            detail = attempt.get('assertion_evidence')
            if detail is not None:
                detail = [dict(item) for item in detail]
                for item in detail:
                    entry = remote.get((attempt.get('batch_id'), item['id']))
                    if entry and item['status'] == 'remote_pending':
                        item.update(remote_status=entry['status'], remote_request_id=entry['request'].get('id'))
                        if entry.get('history'):
                            observed = entry['history'][-1]
                            item['remote_observation'] = {key: observed.get(key) for key in ('checked_at', 'http_status', 'conditions')}
            gaps = list(attempt.get('assertion_evidence_errors', []))
            if detail is None:
                gaps.append('逐断言证据未记录')
            else:
                for item in detail:
                    proof = item.get('proof')
                    if proof is not None:
                        gaps.extend(f"{item.get('id', '未知断言')}：{row['label']}（{row['status']}）"
                                    for row in proof if row.get('status') != '已记录' and
                                    (item.get('status'), row.get('status')) != ('failed', '观察值不符'))
                    elif item.get('status') == 'passed' and item.get('reviewed_methods') and not item.get('observations'):
                        gaps.append(f"{item.get('id', '未知断言')}：实际观察值未记录")
                    elif item.get('status') == 'passed' and item.get('reviewed_methods'):
                        gaps.append(f"{item.get('id', '未知断言')}：观察值来源未记录，需核对采集对象")
            videos = []
            expected_parent = (Path(base) / 'proof-videos' / str(attempt.get('batch_id'))).resolve()
            for video in attempt.get('proof_videos', []):
                if not checked_proof_media(base, expected_parent, video):
                    gaps.append('已发布视频文件缺失或已变化')
                    continue
                frames = [frame for frame in video.get('checkpoints', [])
                          if checked_proof_media(base, expected_parent, frame)]
                if len(frames) != len(video.get('checkpoints', [])):
                    gaps.append('视频检查点文件缺失或已变化')
                if not video.get('duration_ms'):
                    gaps.append('历史短片的操作覆盖未核验')
                if video.get('incomplete'):
                    gaps.append('视频采集不完整')
                verified_media_hashes.add(video['sha256'])
                verified_media_hashes.update(frame['sha256'] for frame in frames)
                videos.append({**video, 'checkpoints': frames})
            context = proof_batch_context(base, m, c['case_id'], attempt)
            verified_media_hashes.update(value for value in
                [context.get('spec_snapshot_sha256'), context.get('script_sha256'),
                 *(item.get('sha256') for item in context.get('file_dependencies', []))]
                if value)
            assertion_attempts.append({'batch_id': attempt.get('batch_id'), 'evidence': attempt.get('evidence'),
                                       'version': attempt.get('version'), 'result': attempt.get('result'),
                                       'data_disposition': attempt.get('data_disposition'),
                                       'data_disposition_label': cleanup_label(attempt),
                                       'knowledge': batch_knowledge(base, m, c['case_id'], attempt.get('batch_id'), verified_uses),
                                       'batch_context': context,
                                       'redacted_screenshot': attempt.get('redacted_screenshot'),
                                       'assertions': detail, 'errors': attempt.get('assertion_evidence_errors', []),
                                       'proof_review': '待复核' if gaps else '已记录' if detail and any(row.get('proof') is not None for row in detail) else '未评估', 'proof_gaps': gaps,
                                       'proof_videos': videos})
        records[-1]['assertion_attempts'] = assertion_attempts
        if text_request and c.get('source'):
            source_case = read_json(inside(base, c['source']))
            human_review = m.get('human_review') or {}
            records[-1]['request_verification'] = {
                'expectations': source_case.get('expectations', []),
                'review_decisions': [item for item in human_review.get('decisions', []) if c['case_id'] in item['cases']],
                'pending_review': [item['title'] for item in human_review.get('pending', []) if c['case_id'] in item['cases']],
            }
    m["final_report_at"] = now()
    m["leak_hits"] = run_metrics.leak_scan(base, m["config"])
    flow_metrics = run_metrics.calculate(base, m, m["final_report_at"])
    if not as_run:
        atomic_write(base / "metrics.json", flow_metrics)
    atomic_write(out / "metrics.json", flow_metrics)
    blocks = opening(m, flow_metrics, review)
    opening_md = "\n\n".join("## " + b['title'] + "\n\n" + b['text'] for b in blocks) + "\n"
    (out / 'summary.md').write_text(opening_md, encoding='utf-8')
    s = summary(m)
    metrics = {"elapsed_seconds": elapsed(m["created_at"]), "human_wait_seconds": waiting_seconds(m),
               "first_result_seconds": elapsed(m["created_at"], m["first_result_at"]) if m.get("first_result_at") else None,
               "first_pass_seconds": elapsed(m["created_at"], m["first_pass_at"]) if m.get("first_pass_at") else None,
               "exploration_seconds": sum(a.get("seconds", 0) for a in m["exploration"]),
               "exploration_attempts": len(m["exploration"]),
               "human_questions": len(m["questions"]),
               "cases_with_asset_reuse": sum(bool((c.get("registration") or {}).get("reused_assets")) for c in m["cases"].values()),
               "repair_rounds": sum(c["repair_rounds"] for c in m["cases"].values()),
               **flow_metrics}
    questions = [{k: q.get(k) for k in ("id", "kind", "subject", "prompt", "case_ids", "status", "attempted")}
                 for q in m["questions"].values()]
    payload = {"schema_version": "uia-results.v1", "run_id": m["run_id"], "generated_at": now(),
               "report_mode": "as_run" if as_run else "current",
               "remote_checks": m.get("remote_checks", {}), "opening": blocks, "summary": s, "metrics": metrics, "flow_metrics": flow_metrics, "source": m["sources"], "cases": records,
               "questions": questions, "unresolved_sheets": [x for src in m["sources"] for x in src.get("unresolved_sheets", [])],
               "source_update_required": m.get("source_update_required", False), "delivery_complete": False}
    map_checks = m.get('feature_map_checks', [])
    if map_checks:
        payload['feature_map_checks'] = map_checks
    if text_request:
        payload['text_request'] = {key: text_request[key] for key in ('kind', 'title', 'references', 'historical_actual', 'sha256')}
        if text_request['kind'] == 'bug':
            payload['text_request']['before_fix'] = '修复前未由 Agent 复现'
    diff = {"schema_version": "uia-asset-review.v1", "writeback": "not_applied", "cases": []}
    from .knowledge_review import candidates as knowledge_candidates
    diff['candidates'] = knowledge_candidates(base, m)
    diff['entry_hints'] = {'file': 'assets/playwright-runner/knowledge/entries.yaml',
                           'changes': m.get('entry_hint_changes', {})}
    for c in m["cases"].values():
        if c.get("feedback"):
            file = inside(base, c["feedback"])
            diff["cases"].append({"case_id": c["case_id"], "review": c["feedback"],
                                  "sha256": file_hash(file), "content": read_json(file)})
    atomic_write(out / "asset-review.json", diff)
    atomic_write(out / "results.json", payload)
    wb = Workbook()
    overview = wb.active
    overview.title = "报告开头"
    for block in blocks:
        append_excel(overview, [block['title'], block['text']])
    sheet = wb.create_sheet("逐条结果")
    sheet.title = "逐条结果"
    append_excel(sheet, ["用例ID", "原始ID", "工作表", "源行号", "标题", "优先级", "进度", "结果", "稳定性", "连续成功", "脚本", "执行次数", "最近证据", "原因"])
    for r in records:
        append_excel(sheet, [r["case_id"], r["original_id"], r["sheet"], ",".join(map(str, r["rows"])),
                      r["title"], r["priority"], zh(r["work_status"]), zh(r["result"]), zh(r["stability"]), r["pass_streak"],
                      r["script"], len(r["attempts"]), r["attempts"][-1]["evidence"] if r["attempts"] else "", r.get("reason", "")])
    history_sheet = wb.create_sheet('历史尝试')
    append_excel(history_sheet, ['用例ID', '批次', '原始结果', '证据', '重分类结果', '重分类依据', '最后成功步骤', '失败步骤', '数据处置与核验'])
    for row in records:
        for attempt in row.get('attempts') or []:
            decision = attempt_classification(row, attempt)
            steps = attempt.get('successful_steps') or []
            append_excel(history_sheet, [row['case_id'], attempt.get('batch_id'), zh(attempt.get('result')),
                         attempt.get('evidence'), zh(decision['result']) if decision else '', decision.get('reason', ''),
                         steps[-1] if steps else '未记录', attempt.get('failed_step') or '未记录', cleanup_label(attempt)])
    stats = wb.create_sheet("汇总")
    append_excel(stats, ["指标", "值"])
    for key, value in {**s, **metrics}.items():
        append_excel(stats, [key, json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value])
    qs = wb.create_sheet("人工问题")
    append_excel(qs, ["问题ID", "类型", "问题", "影响用例", "状态", "已尝试"])
    for q in questions:
        append_excel(qs, [q["id"], q["kind"], q["prompt"], ", ".join(q["case_ids"]), zh(q["status"]), "\n".join(q["attempted"])])
    for ws in wb:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for cell in ws[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="23415A")
        for row in ws.iter_rows():
            for cell in row:
                # Source text must never become an executable spreadsheet formula.
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(64, max(14, max(len(str(c.value or "")) for c in col[:100]) + 2))
    wb.save(out / "results.xlsx")
    escape = lambda value: html.escape(str(value if value is not None else ""))
    def link(ref):
        if not ref:
            return ""
        return '<a href="' + evidence_prefix + quote(str(ref), safe="/") + '">' + escape(ref) + '</a>'
    rows = []
    for r in records:
        source = escape(r['sheet']) + (' · ' + escape(r['original_id']) if text_request else ':' + escape(','.join(map(str, r['rows']))))
        shots = " ".join('<a href="' + escape(ref) + '">截图</a>' for ref in r.get("media") or [])
        rows.append("<tr>" + "".join("<td>" + x + "</td>" for x in [escape(r["case_id"]), source, escape(r["title"]),
                    escape(zh(r["work_status"])), escape(zh(r["result"])), escape(zh(r["stability"])), str(r["pass_streak"]),
                    link(r["script"]), link(r["attempts"][-1]["evidence"] if r["attempts"] else None),
                    escape(r.get("reason", "")) + (" " + shots if shots else "")]) + "</tr>")
    body = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>UI 自动化结果</title><style>body{font:15px system-ui;margin:32px;color:#193348;background:#f5f8fb}
table{border-collapse:collapse;width:100%;background:white}th,td{padding:10px;text-align:left;border:1px solid #dbe4eb;vertical-align:top}
th{background:#23415a;color:white}a{color:#0069a3}pre{white-space:pre-wrap}section{overflow:auto}input{padding:10px;min-width:260px;margin:12px 0}
.proof-case,.proof-attempt{background:#fff;border:1px solid #dbe4eb;border-radius:10px;padding:14px;margin:10px 0}
.proof-attempt{background:#f8fbff}.proof-case summary,.proof-attempt summary{cursor:pointer;font-weight:600}
.proof-alert{color:#8b4e00;background:#fff4df;border-radius:6px;padding:10px}.proof-media{max-width:540px;width:100%;height:auto;object-fit:contain;display:block;margin:8px 0}
</style>
<h1>UI 自动化结果</h1>"""
    if as_run:
        body += '<p class="proof-alert">历史报告按已记录的批次和人工更正展示；当前代码是否需要重跑以运行状态为准。</p>'
    body += ''.join('<h2>' + escape(b['title']) + '</h2><p>' + escape(b['text']).replace('\n', '<br>') + '</p>' for b in blocks)
    if text_request:
        body += '<h2>文字提测来源</h2><p>' + escape(text_request['title']) + '</p>'
        if text_request['references']:
            body += '<ul>' + ''.join('<li>' + escape(ref) + '</li>' for ref in text_request['references']) + '</ul>'
        if text_request['kind'] == 'bug':
            body += '<p>修复前未由 Agent 复现</p>'
            if text_request['historical_actual']:
                body += '<p>提测材料中的历史表现　' + escape(text_request['historical_actual']) + '</p>'
        for record in records:
            info = record.get('request_verification', {})
            body += '<details><summary>' + escape(record['original_id']) + ' · ' + escape(record['title']) + '</summary>'
            for item in info.get('expectations', []):
                body += '<p>来源　' + escape(item['source']) + '<br>原始预期　' + escape(item['quote']) + '</p>'
            for item in info.get('review_decisions', []):
                status = {'confirmed': '已确认', 'edited': '已修改', 'deferred': '暂缓'}[item['status']]
                body += '<p>' + status + '　' + escape(item['value']) + '</p>'
            for title in info.get('pending_review', []):
                body += '<p>待审核　' + escape(title) + '</p>'
            body += '</details>'
    body += '<h2>修复轮次</h2><ul>'
    for row in records:
        cycles = row.get('repair_cycles') or [{'cycle': 1, 'rounds': row.get('repair_rounds', 0), 'legacy': True}]
        for cycle in cycles:
            body += '<li>' + escape(row['case_id']) + ' · 第 ' + escape(str(cycle.get('cycle', 1))) + ' 轮 · 修复 ' + escape(str(cycle.get('rounds', 0))) + ' 次'
            body += ' · 证据 ' + link(cycle.get('evidence')) + '</li>'
    body += '</ul>'
    if map_checks:
        body += '<h2>功能地图验证</h2>'
        for check in map_checks:
            body += '<p>' + escape(check['feature_id']) + ' · ' + ('符合审核条件' if check['eligible'] else '未达验收条件') + ' · ' + link(check['evidence']) + '</p>'
            body += '<p>地图版本 ' + escape(check['map_sha256']) + ' · 用时 ' + escape(check['duration_ms'] / 1000) + ' 秒 · 主动探索 ' + escape(check['exploration_ms'] / 1000) + ' 秒 · 人工提示 ' + escape(check['human_prompts']) + ' 次</p>'
            body += '<p>本轮地图 ' + link(check.get('map_snapshot')) + '</p>'
            body += '<p>操作者 ' + ('独立' if check['independent_operator'] else '参与过原运行')
            body += ' · 清理 ' + ('已确认' if check['cleanup_verified'] else '未确认') + '</p>'
            if check['blocker']:
                body += '<p>卡点 ' + escape(check['blocker']) + '</p>'
            body += '<ul>'
            for step in check['steps']:
                body += '<li>' + escape(step['id']) + ' · ' + ('通过' if step['outcome'] == 'passed' else '受阻') + ' · ' + link(step['evidence']) + '</li>'
            body += '</ul>'
    body += '<details><summary>历史尝试与重分类</summary><ul>'
    for row in records:
        for attempt in row.get('attempts') or []:
            decision = attempt_classification(row, attempt)
            body += '<li>' + escape(row['case_id']) + ' · ' + escape(attempt.get('batch_id')) + ' · ' + escape(zh(attempt.get('result'))) + ' ' + link(attempt.get('evidence'))
            steps = attempt.get('successful_steps') or []
            body += ' · 最后成功步骤 ' + escape(steps[-1] if steps else '未记录')
            body += ' · 失败步骤 ' + escape(attempt.get('failed_step') or '未记录')
            body += ' · 数据处置与核验 ' + cleanup_label(attempt)
            if decision:
                body += ' · 重分类 ' + escape(zh(decision['result']) if decision.get('result') else '结果未记录') + ' ' + escape(decision.get('reason'))
            body += '</li>'
    body += '</ul></details>'
    pending_preparation_rows = [(row['case_id'], task) for row in records for task in row['preparation_pending']]
    if pending_preparation_rows:
        body += '<h2>测试数据待准备</h2><ul>'
        for cid, task in pending_preparation_rows:
            body += '<li>' + escape(cid) + ' · ' + escape(task['label'])
            if task.get('reason'):
                body += ' · ' + escape(task['reason'])
            if task.get('evidence'):
                body += ' · ' + link(task['evidence'])
            body += '</li>'
        body += '</ul>'
    body += '<h2>逐断言证据</h2>'
    assertion_labels = {'passed': '通过', 'failed': '失败', 'not_run': '未执行',
                        'invalid': '验证不完整', 'remote_pending': '待远程验证'}
    from .remote_checks import LABELS as remote_labels
    for record in records:
        if not record['assertion_attempts']:
            continue
        body += '<details class="proof-case"><summary>' + escape(record['case_id']) + ' · ' + escape(record['title']) + '</summary>'
        shown_environments = set()
        for index, attempt in enumerate(reversed(record['assertion_attempts'])):
            context = attempt['batch_context']
            environment = context['environment']
            latest = environment not in shown_environments
            shown_environments.add(environment)
            body += '<details class="proof-attempt"' + (' open' if latest else '') + '><summary>' + escape(environment) + ' · ' + ('该环境最新' if latest else '历史批次') + ' · ' + escape(zh(attempt.get('result'))) + ' · ' + escape(attempt['batch_id'] or '未记录') + '</summary>'
            metadata_html = '<details><summary>批次与版本</summary><p>' + escape(attempt['batch_id']) + ' · ' + link(attempt['evidence']) + '</p>'
            metadata_html += '<p>用例版本：' + escape(attempt.get('version') or '未记录') + '</p>'
            metadata_html += '<p>批次规格快照哈希：' + escape(context['spec_snapshot_sha256'] or '未记录') + '</p>'
            metadata_html += '<p>环境：' + escape(context['environment']) + ' · 脚本哈希：' + escape(context['script_sha256'] or '未记录') + ' · 产品部署版本：未知</p>'
            for dependency in context['file_dependencies']:
                metadata_html += '<p>测试样本：' + escape(dependency['path']) + ' · ' + escape(dependency['sha256'] or '未记录') + '</p>'
            if attempt.get('redacted_screenshot'):
                body += '<p>脱敏截图：' + link(attempt['redacted_screenshot']) + '</p>'
            if attempt['proof_gaps']:
                body += '<p class="proof-alert"><strong>证据不足，待复核</strong> · ' + escape('；'.join(attempt['proof_gaps'])) + '</p>'
            else:
                body += '<p>证据状态：' + escape(attempt['proof_review']) + '</p>'
            body += '<p>测试数据 · ' + escape(attempt['data_disposition_label']) + '</p>'
            current = record['current_execution']
            if index == 0 and current.get('invalidation_reason') and current.get('version') != attempt.get('version'):
                reason = current['invalidation_reason']
                reason = {'code_or_dependency_changed': '代码或依赖已变化',
                          'execution_version_changed': '执行版本已变化',
                          'recorded_pass_version_mismatch': '历史通过对应旧版本'}.get(reason, reason)
                body += '<p>当前版本 · ' + escape(zh(current.get('work_status'))) + ' · ' + escape(reason) + '</p>'
            knowledge = attempt['knowledge']
            if knowledge['loaded_ids'] is not None:
                uses = [f"{row['id']}（{row['step']}）" for row in knowledge['verified_uses']]
                metadata_html += '<p>Feature Map 命中 · ' + escape('、'.join(knowledge['feature_matches']) or '无') + '</p>'
                metadata_html += '<details><summary>载入的知识 · ' + str(len(knowledge['loaded_ids'])) + '</summary><p>' + escape('、'.join(knowledge['loaded_ids'])) + '</p></details>'
                metadata_html += '<p>有执行证据的知识采用 · ' + escape('、'.join(uses) or '未记录') + '</p>'
            metadata_html += '</details>'
            media_html = '<p>视频未采集或未完成检查</p>' if not attempt['proof_videos'] else ''
            for video in attempt['proof_videos']:
                src = escape(evidence_prefix + quote(video['path'], safe='/'))
                duration = video.get('duration_ms')
                label = f'操作视频 · {duration / 1000:.1f} 秒' if duration else '历史操作片段'
                media_html += ('<p>' + escape(video['assertion_id']) + ' · ' + escape(label) +
                               ' · <a href="' + src + '" target="_blank" rel="noopener">打开视频</a>' +
                               ' · <a href="' + src + '" download>下载视频</a></p>' +
                               '<video class="proof-media" controls playsinline preload="none" src="' + src + '"></video>')
                if video['checkpoints']:
                    media_html += '<details><summary>关键画面</summary>'
                    for frame in video['checkpoints']:
                        frame_src = escape(evidence_prefix + quote(frame['path'], safe='/'))
                        media_html += '<figure><img class="proof-media" loading="lazy" src="' + frame_src + '" alt="' + escape(frame['label']) + '"><figcaption>' + escape(frame['label']) + '</figcaption></figure>'
                    media_html += '</details>'
            for problem in attempt['errors']:
                body += '<p>验证不完整 · ' + escape(problem) + '</p>'
            if attempt['assertions'] is None:
                body += '<p>逐断言证据未记录</p>' + media_html + metadata_html + '</details>'
                continue
            body += '<ol>'
            for item in attempt['assertions']:
                label = remote_labels.get(item.get('remote_status'), assertion_labels[item['status']])
                methods = '\n'.join(method['method'] for method in item['reviewed_methods']) or '未记录'
                observed = item.get('remote_observation') or item['observations']
                checks = [' '.join(part for part in (check['target'], check['operation'], check.get('expected', '')) if part)
                          for check in item.get('spec_checks', [])]
                proof = item.get('proof') or []
                def proof_value(value):
                    if value is None:
                        return '未记录'
                    if isinstance(value, bool):
                        return '是' if value else '否'
                    if isinstance(value, str) and value.startswith('{'):
                        try:
                            parsed = json.loads(value)
                            if isinstance(parsed, dict):
                                labels = {'heading': '标题', 'paragraph': '段落', 'list': '列表', 'table': '表格'}
                                return '；'.join(f'{labels.get(k, k)}：{proof_value(v)}' for k, v in parsed.items())
                        except (ValueError, TypeError):
                            pass
                    if isinstance(value, list):
                        return '、'.join(proof_value(v) for v in value)
                    return str(value)
                proof_html = ''.join('<li>' + escape(row['label']) + '：<strong>' + escape(proof_value(row.get('value'))) +
                    '</strong> · ' + escape(row['status']) + ' · 来源：' + escape(row.get('source') or '未记录') + '</li>'
                    for row in proof)
                observed_html = ('<ul>' + proof_html + '</ul>') if proof_html else '<p>本次观察　' + (escape(json.dumps(observed, ensure_ascii=False)) if observed else '未记录') + '</p>'
                answers_html = ''.join('<p>本批采用的答复　' + escape(row['answer']) + ' · ' +
                                       escape(row['question_id']) + ' · ' + escape(row.get('answered_at') or '时间未记录') + '</p>'
                                       for row in item.get('execution_answers', []))
                body += ('<li><strong>'  + escape(item['id']) + ' · ' + escape(label) + '</strong>' +
                         '<p>' + ('审核答复补充的预期' if item.get('expectation_origin') == 'human_review' else '原始预期') +
                         '　' + escape(item['original_expectation']) + '</p>' +
                         '<p>审核验法　' + escape(methods) + '</p>' + answers_html +
                         observed_html +
                         ('<details><summary>规格检查</summary><p>' + escape('；'.join(checks)) + '</p></details>' if checks else '') + '</li>')
            body += '</ol>' + media_html + metadata_html + '</details>'
        body += '</details>'
    passes = m["config"]["execution"].get("stability_passes", 2)
    standard = "每日交付：同版本一次成功即可。" if passes == 1 else "夜间回归：同一版本独立运行两次成功。"
    body += "<p>运行：" + escape(m["run_id"]) + "；源用例总数：" + str(s["total"]) + "。稳定标准：" + standard + "</p>"
    body += "<p>仅保留白名单控件文字的脱敏弹窗截图可进入报告；原始截图、trace 和页面快照不进入报告或脚本包。本轮已清除快照文件 " + str(removed) + " 个。</p>"
    body += "<p>执行覆盖率：{:.1%}；已执行用例通过率：{:.1%}；全部用例稳定率：{:.1%}。</p>".format(s["execution_coverage"], s["pass_rate"], s["stability_rate"])
    if as_run:
        body += '<p>历史报告依据已记录的批次与更正生成。脚本版本变更可在当前运行状态中查看。</p>'
    body += '<p><a href="results.json">JSON</a> · <a href="results.xlsx">Excel</a>'
    if not as_run:
        body += ' · <a href="scripts.zip">脚本工程</a>'
    body += ' · <a href="asset-review.json">资产回写候选</a></p>'
    if diff['candidates']:
        body += '<section><h2>知识候选</h2><p>逐项选择后导出审核文件。只有批准的内容会在运行写回命令时更新共享库。</p>'
        for item in diff['candidates']:
            body += '<article class="knowledge-candidate" data-id="' + html.escape(str(item['id']), quote=True) + '" data-version="' + html.escape(str(item['version']), quote=True) + '">'
            body += '<h3>' + escape(item['id']) + ' · ' + escape(item['kind']) + '</h3>'
            body += '<p>适用范围：' + escape(str(item['scope'])) + '；证据：' + escape(', '.join(item['evidence'])) + '</p>'
            body += '<details><summary>查看修改前后</summary><pre>' + escape(json.dumps({'before': item.get('before'), 'after': item['after']}, ensure_ascii=False, indent=2)) + '</pre></details>'
            body += '<label>决定 <select><option value="defer">暂缓</option><option value="approve">批准</option><option value="reject">拒绝</option></select></label></article>'
        body += '<button id="export-knowledge">导出知识审核 JSON</button></section>'
        body += '<script>document.getElementById("export-knowledge").onclick=()=>{const items=[...document.querySelectorAll(".knowledge-candidate")].map(e=>({id:e.dataset.id,version:e.dataset.version,decision:e.querySelector("select").value}));const data={schema_version:"uia-knowledge-review.v1",run_id:' + json.dumps(m['run_id']) + ',items};const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));a.download=data.run_id+"-knowledge-review.json";a.click();URL.revokeObjectURL(a.href)};</script>'
    body += '<label>筛选 <input id="filter" placeholder="用例 ID、标题或状态"></label><section><table><thead><tr>'
    body += "".join("<th>" + h + "</th>" for h in ("用例ID", "来源", "标题", "进度", "结果", "稳定性", "连续成功", "脚本", "证据", "原因"))
    body += "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></section><h2>耗时与人工问题</h2><pre>"
    previews = sorted((base / "batches").glob("*/preview.json"), key=lambda item: item.stat().st_mtime)
    review = base / "state/heal-review.json"
    memory = base / "state/knowledge/llms-txt.json"
    extra = {}
    if previews:
        extra["preview"] = read_json(previews[-1])
    if review.is_file():
        extra["heal_review"] = read_json(review)
    if memory.is_file():
        remembered = read_json(memory)
        extra["locator_memory"] = {"environment": remembered.get("environment"), "updated_at": remembered.get("updated_at"),
                                   "written_back": [key for key, entry in remembered.get("entries", {}).items() if entry.get("last_success")]}
    body += escape(json.dumps({"metrics": metrics, "questions": questions, "snapshots_removed": removed, **extra}, ensure_ascii=False, indent=2)) + "</pre>"
    body += '<script>document.getElementById("filter").addEventListener("input",e=>document.querySelectorAll("tbody tr").forEach(r=>r.hidden=!r.textContent.toLowerCase().includes(e.target.value.toLowerCase())))</script></html>'
    (out / "index.html").write_text(scrub_text(body, m["config"], verified_hashes=verified_media_hashes), encoding="utf-8")
    runner = base / "runner"
    script_package = None
    package_warnings = []
    if runner.exists() and not as_run:
        with zipfile.ZipFile(out / "scripts.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
            from .bindings import case_bindings
            archive.writestr("runner/cases.json", scrub_text(json.dumps(case_bindings(base, m), ensure_ascii=False), m["config"]))
            overlay = base / 'state/page-map-overlay.yaml'
            if overlay.is_file():
                archive.writestr('runner/state/page-map-overlay.yaml', scrub_text(overlay.read_text(encoding='utf-8'), m['config']))
                archive.writestr('runner/state/OVERLAY-README.txt',
                                 'The runner automatically reads state/page-map-overlay.yaml.\n')
            entries_overlay = base / 'state/entries-overlay.yaml'
            if entries_overlay.is_file():
                archive.writestr('runner/state/entries-overlay.yaml', scrub_text(entries_overlay.read_text(encoding='utf-8'), m['config']))
                archive.writestr('runner/state/ENTRIES-README.txt',
                                 'The runner automatically reads state/entries-overlay.yaml.\n')
            archive.writestr('runner/batch-knowledge/README.txt',
                             'Set UIA_BATCH_KNOWLEDGE_ID to a batch ID to load its frozen shared and run-local knowledge.\n')
            for batch in m.get('batches', []):
                directory = inside(base, batch['directory'])
                for filename in ('page-map-overlay.yaml', 'entries-overlay.yaml'):
                    snapshot = directory / filename
                    if snapshot.is_file():
                        archive.writestr('runner/batch-knowledge/' + batch['id'] + '/' + filename,
                                         scrub_text(snapshot.read_text(encoding='utf-8'), m['config']))
                for filename in ('page-map.yaml', 'entries.yaml'):
                    snapshot = directory / 'snapshot/knowledge' / filename
                    if snapshot.is_file():
                        archive.writestr('runner/batch-knowledge/' + batch['id'] + '/shared/' + filename,
                                         scrub_text(snapshot.read_text(encoding='utf-8'), m['config']))
            protected = {Path(m["config_path"]).resolve()}
            if m["config"].get("auth", {}).get("storage_state"):
                protected.add(Path(m["config"]["auth"]["storage_state"]).resolve())
            credential = m["config"].get("auth", {}).get("credentials_file")
            if credential:
                protected.add(Path(credential).resolve())
            if m["config"].get("auth", {}).get("storage_state"):
                protected.add(Path(m["config"]["auth"]["storage_state"] + ".meta.json").resolve())
            declared = set()
            required_files = set()
            from .workflow import code_files
            for case in m.get('cases', {}).values():
                if case.get('case_spec'):
                    spec = read_yaml(inside(base, case['case_spec']))
                    declared.update(spec.get('file_dependencies', []))
                if case.get('registration'):
                    try:
                        required_files.update(code_files(base, case['registration']))
                    except (UiaError, OSError):
                        package_warnings.append(str(case['case_id']) + ' 的脚本或依赖缺失，脚本包不能完整复跑。')
                        script = (case.get('registration') or {}).get('script', '')
                        if script.startswith('runner/'):
                            required_files.add(script[len('runner/'):])
            for file in runner.rglob("*"):
                rel = file.relative_to(runner)
                if not file.is_file() or file.is_symlink() or file.resolve() in protected or any(part in {"node_modules", "results", ".auth", "test-results", "playwright-report"} for part in rel.parts):
                    continue
                if file.name.startswith(".env") or file.name in {"cases.json", "auth.json", "storage-state.json", "error-context.md", "trace.zip", "playwright-results.json"} or ".local." in file.name:
                    continue
                # Request-specific tests, fixtures and samples are included only
                # when a registered case actually depends on them.
                if rel.parts[:1] in (('tests',), ('fixtures',)) and rel.as_posix() not in required_files and rel.as_posix() not in declared:
                    continue
                if str(rel) in declared:
                    content = file.read_bytes()
                    try:
                        decoded = content.decode('utf-8')
                    except UnicodeDecodeError:
                        decoded = None
                    if decoded is not None and scrub_text(decoded, m['config']) != decoded:
                        raise ValueError('Declared test file contains sensitive data')
                    archive.writestr('runner/' + str(rel), content)
                    continue
                if file.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".webm"} or any(part in {"playwright-report", "traces", "test-results"} for part in rel.parts):
                    continue
                if file.suffix in {".ts", ".js", ".mjs", ".json", ".md", ".markdown", ".pac", ".txt", ".yaml", ".yml"}:
                    overlay = base / "state/knowledge/llms-txt.json" if str(rel) == "knowledge/llms-txt.json" else None
                    content = overlay.read_text(encoding="utf-8") if overlay and overlay.is_file() else file.read_text(encoding="utf-8")
                    archive.writestr("runner/" + str(rel), scrub_text(content, m["config"]))
        script_package = str((out / "scripts.zip").relative_to(base))
        if package_warnings:
            warning_html = '<p class="proof-alert">' + escape('；'.join(package_warnings)) + '</p>'
            (out / 'index.html').write_text(scrub_text(body.replace('</html>', warning_html + '</html>'),
                                                       m['config'], verified_hashes=verified_media_hashes), encoding='utf-8')
    m["delivery"] = {"json": str((out / "results.json").relative_to(base)),
                     "html": str((out / "index.html").relative_to(base)),
                     "xlsx": str((out / "results.xlsx").relative_to(base)),
                     "asset_diff": str((out / "asset-review.json").relative_to(base)),
                     "scripts": script_package, "generated_at": now()}
    if package_warnings:
        m['delivery']['scripts_warnings'] = package_warnings
        payload['scripts_warnings'] = package_warnings
    from .workflow import pending_feedback_cases
    payload["delivery_complete"] = (bool(records) and all(c["work_status"] == "finished" for c in m["cases"].values())
                                    and not payload["unresolved_sheets"] and (as_run or bool(script_package) and not package_warnings)
                                    and (as_run or not payload["source_update_required"])
                                    and not any(q["status"] == "open" for q in m["questions"].values())
                                    and not (m.get('human_review') or {}).get('pending')
                                    and (as_run or not pending_feedback_cases(m)))
    payload = json.loads(scrub_text(json.dumps(payload, ensure_ascii=False), m["config"],
                                    verified_hashes=verified_media_hashes))
    atomic_write(out / "results.json", payload)
    return {"artifacts": m["delivery"], "summary": s, "delivery_complete": payload["delivery_complete"]}
