from __future__ import annotations

import copy
import re
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .checks import case_errors
from .common import (ROOT, UiaError, atomic_write, config, digest, elapsed, event,
                     execution_config_fingerprint, env_fingerprints, file_hash, inside, now, read_json,
                     read_yaml, require, reset_case, safe_id, summary)
from .workbooks import extract


def run_config(base, path):
    cfg = config(path)
    if cfg.get("network", {}).get("mode") == "pac" and not cfg["network"].get("pac_file"):
        pac = base / "runner/network/gray.pac"
        if pac.is_file():
            from .profiles import connection_settings
            cfg["network"]["pac_file"] = str(pac.resolve())
            cfg["connection_fingerprint"] = digest(connection_settings(cfg))
    return cfg


def init(run_id, config_path):
    require(run_id == safe_id(run_id), "Run ID must be a safe directory name")
    base = ROOT / "runs" / run_id
    require(not (base / "run.json").exists(), "Run already exists; use status/next to resume")
    cfg = run_config(base, config_path)
    initial_specs = sorted("runner/" + str(p.relative_to(ROOT / "assets/playwright-runner")) for p in
                           shared_runner_files() if p.name.endswith('.spec.ts'))
    from .metrics import assertion_signature
    initial_assertions = {relative: assertion_signature(ROOT / "assets/playwright-runner" / Path(relative).relative_to("runner")) for relative in initial_specs}
    m = {"schema_version": "uia-run.v1", "pipeline": "case-spec.v1", "runner_layout": "isolated.v1", "run_id": run_id, "created_at": now(),
         "updated_at": now(), "config_path": str(Path(config_path).resolve()), "config": cfg,
         "config_hash": execution_config_fingerprint(cfg), "sources": [], "identity_map": {},
         "cases": {}, "archived_cases": [], "questions": {}, "exploration": [],
         "batches": [], "active_batch": None, "contaminated_fixtures": {},
         "history": [], "delivery": {}, "preflight": None, "status": "active",
         "initial_spec_files": initial_specs, "initial_assertion_signatures": initial_assertions,
         "unplanned_interventions": 0,
         "scope_violations": 0, "unreviewed_assertion_changes": 0}
    event(m, "initialized")
    atomic_write(base / "run.json", m)
    return {"run": str(base / "run.json"), "next": "import", "status": "not_executed"}


def question(m, kind, subject, prompt, case_ids, key=None, attempted=None, sheet=None, reopen=False, interaction=None, base=None, page=None, urgency='normal'):
    require(all(cid in m["cases"] for cid in case_ids), "Question refers to an unknown case")
    if kind in {"demo", "record_request"}:
        from .exploration import demo_gate
        demo_gate(m, subject, case_ids, interaction, base=base, page=page)
    require(kind != "column_mapping" or sheet, "A column mapping question needs its source sheet")
    key = key or digest([kind, subject, sheet])[:16]
    existing = m["questions"].get(key)
    if existing and existing["status"] == "answered" and not reopen:
        for cid in case_ids:
            if cid not in existing['case_ids']:
                existing['case_ids'].append(cid)
        return existing
    if existing and existing["status"] in {"answered", "closed"}:
        existing.setdefault("previous_answers", []).append({k: existing.get(k) for k in ("created_at", "answer", "answered_at", "wait_seconds")})
        existing.update(status="open", created_at=now(), prompt=prompt)
        existing.pop("answered_at", None)
    q = existing or {"id": key, "kind": kind, "subject": subject, "prompt": prompt,
                     "case_ids": [], "attempted": [], "created_at": now(), "status": "open",
                     "resume_states": {}, "sheet": sheet}
    require(not (kind == "environment" and PUBLIC_RE.search(prompt or "")), PUBLIC_GUIDE)
    if kind in {"demo", "record_request"}:
        q.update(interaction=interaction, page=page)
    elif page:
        q["page"] = page
    if kind == 'exploration':
        require(urgency in {'normal', 'critical'}, 'Invalid question urgency')
        q.update(urgency=urgency, requires_answer=True)
        if not existing:
            m.setdefault('interaction_events', []).append({'kind': 'mid_run_question', 'question_id': key, 'at': now()})
    if m.get("interaction_mode") == "once" and subject != "run-preconditions" and kind != 'exploration':
        q["status"] = "deferred"
    q["attempted"] = list(dict.fromkeys(q["attempted"] + (attempted or [])))
    for cid in case_ids:
        if cid not in q["case_ids"]:
            q["case_ids"].append(cid)
            q["resume_states"][cid] = m["cases"][cid]["work_status"]
        c = m["cases"][cid]
        if c["work_status"] != "finished" and question_requires_human_answer(q):
            c["work_status"] = "waiting_human"
    m["questions"][key] = q
    event(m, "question_queued", question_id=key, case_ids=case_ids)
    return q


def answer(m, qid, value, base):
    require(qid in m["questions"], "Unknown question")
    q = m["questions"][qid]
    require(q["status"] in {"open", "deferred"}, "Question already answered")
    require(q["kind"] != "login" or not isinstance(value, dict) or
            not any(k in value for k in ("password", "token", "cookie")), "Answer with a login-state reference, not a secret")
    if q["kind"] == "preconditions":
        require(isinstance(value, dict) and set(value) <= {"available", "unavailable", "business"},
                "Answer with available/unavailable precondition ids and business question answers")
        for key in ("available", "unavailable"):
            require(isinstance(value.get(key, []), list) and all(isinstance(item, str) for item in value.get(key, [])),
                    "Precondition answer lists must be string arrays")
        require(isinstance(value.get("business", {}), dict) and all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in value.get("business", {}).items()),
                "Business answers must map questions to nonempty text")
        q.update(status="answered", answer=value, answered_at=now(), wait_seconds=elapsed(q["created_at"]))
        from .preconditions import apply_precondition_answer
        apply_precondition_answer(m, q)
        event(m, "question_answered", question_id=qid)
        waiting = [cid for cid in q["case_ids"] if m["cases"][cid]["work_status"] == "waiting_human"]
        return {"question_id": qid, "next": "next", "waiting": waiting}
    if q["kind"] == "demo":
        require(isinstance(value, dict) and value.get("script"), "Demo answer requires a script path")
        src = Path(value["script"]).expanduser().resolve()
        require(src.is_file() and src.suffix in {".ts", ".js", ".mjs"}, "Provide a Playwright action script, not a Trace")
        dest = base / "demonstrations" / qid / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        dest.chmod(0o600)
        value = {"script": str(dest.relative_to(base)), "sha256": file_hash(dest), "replay": "pending"}
    if q['kind'] == 'exploration':
        from .secrets import scrub_text
        import json
        text = json.dumps(value, ensure_ascii=False)
        require(scrub_text(text, m.get('config')) == text, '答复不能包含敏感内容')
        require(isinstance(value, str) and value.strip(), '答复需要非空文字')
    q.update(status="answered", answer=value, answered_at=now(), wait_seconds=elapsed(q["created_at"]))
    for cid in q["case_ids"]:
        c = m["cases"][cid]
        others = [x for x in m["questions"].values() if x["status"] in {"open", "deferred"} and cid in x["case_ids"] and question_requires_human_answer(x)]
        if not others and c["work_status"] != "finished":
            c["work_status"] = "runnable" if c.get("registration") and c["stage"] == "execution" and q["kind"] != "demo" else "pending"
            if q["kind"] == "demo":
                c["stage"] = "discovery"
            if q['kind'] == 'exploration':
                target = q['subject'].lstrip('?？')
                c.setdefault('gap_assessments', {})[target] = {'attempt_count': len(target_exploration_state(c, target)['attempts']), 'decision': 'answered'}
    if q['kind'] == 'exploration':
        m.setdefault('knowledge_candidates', {})[qid] = {'question_id': qid, 'subject': q['subject'],
            'page': q.get('page'), 'case_ids': list(q['case_ids']), 'answer': value,
            'source': 'human_answer', 'verification': 'unverified', 'created_at': now()}
    if q["kind"] in {"login", "environment"}:
        m["preflight"] = None
    event(m, "question_answered", question_id=qid)
    return {"question_id": qid, "next": "next", "replay_required": q["kind"] == "demo"}


def _restore_deselected(m, cid, content_hash, pop=False):
    """Latest archived copy of a case removed only by subset selection, if its source is unchanged."""
    archive = m.get("archived_cases", [])
    for index in range(len(archive) - 1, -1, -1):
        row = archive[index]
        if row.get("reason") == "deselected" and row["case"].get("case_id") == cid:
            if row["case"].get("source_hash") != content_hash:
                return None
            return archive.pop(index)["case"] if pop else row["case"]
    return None


def import_excel(base, m, excel, mapping=None):
    require(not any(row.get('kind') for row in m['sources']), '文字提测请使用 go --request 更新来源')
    mappings = copy.deepcopy(mapping or {})
    for q in m["questions"].values():
        if q["kind"] == "column_mapping" and q["status"] == "answered":
            require(isinstance(q["answer"], dict), "Column mapping answer must be a JSON object")
            mappings[q["sheet"]] = q["answer"]
    source = Path(excel).resolve()
    require(source.is_file(), "Source workbook does not exist")
    return _import_cases(base, m, source, extract(source, mappings), mappings)


def import_request(base, m, source, parsed):
    return _import_cases(base, m, source, parsed, {})


def _import_cases(base, m, source, parsed, mappings):
    require(not m.get("active_batch"), "Finish or recover the active batch before importing")
    require(not any(c.get("attempts") and c["attempts"][-1].get("cleanup_pending") for c in m["cases"].values()), "Restore held remote data before importing another source version")
    # Keep a single active source, reconciling each version by stable case identity.
    if m.get("selected_cases"):
        require(set(m["selected_cases"]) <= {r["suggested_id"] for r in parsed["cases"]}, "Unknown selected case ID")
    old = m["cases"]
    new, used = {}, set()
    counts = {"added": 0, "changed": 0, "unchanged": 0, "archived": 0}
    for raw in parsed["cases"]:
        if m.get("selected_cases") and raw["suggested_id"] not in m["selected_cases"]:
            continue
        identity = raw["identity_key"]
        cid = m["identity_map"].get(identity, raw["suggested_id"])
        reserved = {v for k, v in m["identity_map"].items() if k != identity}
        if cid in used or cid in reserved:
            cid += "--" + digest(identity)[:8]
        used.add(cid)
        m["identity_map"][identity] = cid
        raw["case_id"] = cid
        folder = Path("cases") / cid
        source_path = folder / "source.json"
        previous = old.get(cid)
        if previous is None and 'metadata' in parsed:
            previous = next((row['case'] for row in reversed(m.get('archived_cases', []))
                             if row['case']['case_id'] == cid), None)
        if previous and 'metadata' in parsed and previous['source_hash'] != raw['content_hash']:
            prior_spec = inside(base, previous.get('case_spec') or str(folder / 'case-spec.yaml'))
            if prior_spec.is_file():
                archived = base / folder / 'source-versions' / previous['source_hash']
                archived.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(prior_spec, archived / 'case-spec.yaml')
                prior_spec.unlink()
        atomic_write(base / source_path, raw)
        if cid in old:
            c = old[cid]
            changed = c["source_hash"] != raw["content_hash"]
            counts["changed" if changed else "unchanged"] += 1
            if changed:
                reset_case(c, "source_case_changed", "spec" if m.get("pipeline") else "intent")
                c["registration"] = None
                c["intent_hash"] = None
                c["plan_hash"] = None
                c["repair_rounds"] = 0
                if 'metadata' in parsed:
                    c.pop('review_binding', None)
                    c.pop('case_spec', None)
                    c.pop('spec_lint', None)
        elif _restore_deselected(m, cid, raw["content_hash"]) is not None:
            # A case dropped only by an earlier subset selection keeps its results and scripts.
            c = _restore_deselected(m, cid, raw["content_hash"], pop=True)
            counts["unchanged"] += 1
        else:
            counts["added"] += 1
            c = {"case_id": cid, "stage": "spec" if m.get("pipeline") else "intent", "work_status": "pending", "result": None,
                 "stability": "not_run", "pass_streak": 0, "version": None,
                 "flow_ids": ["case:" + cid], "fixture_ids": [], "isolated": False,
                 "registration": None, "intent_hash": None, "plan_hash": None,
                 "attempts": [], "repair_rounds": 0, "feedback": None,
                 "intent": str(folder / "automation-intent.yaml"),
                 "reuse_plan": str(folder / "reuse-plan.slim.yaml")}
        c.update(source=str(source_path), source_hash=raw["content_hash"], original_id=raw["original_id"],
                 title=raw["title"], module=raw["module"], priority=raw["priority"],
                 sheet=raw["sheet"], rows=raw["rows"])
        new[cid] = c
    incomplete_sheets = {g["sheet"] for g in parsed["gaps"]}
    still_in_source = {m["identity_map"].get(r["identity_key"], r["suggested_id"]) for r in parsed["cases"]}
    for cid, c in old.items():
        if cid not in new:
            if c["sheet"] in incomplete_sheets:
                new[cid] = c  # Unreadable sheets must not silently delete previously known cases.
            elif cid in still_in_source:
                m["archived_cases"].append({"at": now(), "reason": "deselected", "case": c})
            else:
                m["archived_cases"].append({"at": now(), "reason": "removed_from_source", "case": c})
                counts["archived"] += 1
    m["cases"] = new
    if not new and not parsed["gaps"]:
        question(m, "product", "no_source_cases", "No source cases were identified. Confirm the workbook and intended sheets.", [], reopen=True)
    elif new:
        for q in m["questions"].values():
            if q["subject"] == "no_source_cases" and q["status"] == "open":
                q.update(status="closed", answered_at=now())
    for gap in parsed["gaps"]:
        affected = [c["case_id"] for c in new.values() if c["sheet"] == gap["sheet"]]
        question(m, "column_mapping", gap["sheet"], gap["prompt"], affected,
                 attempted=gap["errors"], sheet=gap["sheet"], reopen=True)
    for q in m["questions"].values():
        q["case_ids"] = [cid for cid in q["case_ids"] if cid in new]
    m["sources"] = [{"path": str(source), "sha256": parsed.get('sha256') or file_hash(source), "sheets": parsed["sheets"],
                     "mapping": mappings, "imported_at": now(), "unresolved_sheets": sorted(incomplete_sheets)}]
    if 'metadata' in parsed:
        snapshot = Path('sources') / (parsed['sha256'] + '.json')
        atomic_write(base / snapshot, parsed['original'])
        m['sources'][0].update(parsed['metadata'], snapshot=str(snapshot))
    m["source_update_required"] = False
    m["delivery"] = {}
    event(m, 'request_imported' if 'metadata' in parsed else 'excel_imported', **counts)
    from .preconditions import sync_preconditions
    preconditions = sync_preconditions(base, m)
    return {**counts, "total": len(new), "unresolved_sheets": sorted(incomplete_sheets),
            "source_rows_preserved": True, "preconditions": preconditions,
            "next": "bind_existing_specs", "instruction": "Run `uia.py bind-specs` to index tests/*.spec.ts, then run runnable cases before creating new specs."}


def bind(m, case_ids, flow_ids, fixture_ids, isolated):
    require(flow_ids, "Provide at least one business flow ID")
    for cid in case_ids:
        require(cid in m["cases"], "Unknown case: " + cid)
        c = m["cases"][cid]
        c.update(flow_ids=flow_ids, fixture_ids=fixture_ids, isolated=isolated)
    event(m, "flow_bound", case_ids=case_ids, flow_ids=flow_ids)
    return {"bound": case_ids}



def shared_runner_files():
    """List maintained runner files without copying another run's working scripts."""
    source = ROOT / 'assets/playwright-runner'
    ignored = {'node_modules', 'results', 'test-results', 'playwright-report', '.auth', '__pycache__'}
    def usable(path):
        return (path.is_file() and not path.is_symlink() and source.resolve() in path.resolve().parents
                and not ignored.intersection(path.relative_to(source).parts)
                and '.local.' not in path.name and not path.name.startswith('.env'))
    try:
        result = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', 'assets/playwright-runner'],
                                capture_output=True, check=False)
    except FileNotFoundError:
        result = None
    if result and result.returncode == 0:
        files = [ROOT / os.fsdecode(name) for name in result.stdout.split(b'\0') if name]
        return [path for path in files if usable(path)]
    return [path for path in source.rglob('*') if usable(path)]


def link_runner_modules(source, target):
    """Share installed packages, or copy them where symlinks are unavailable."""
    if target.is_symlink() and not target.exists():
        target.unlink()
    if target.exists() or not source.is_dir():
        return
    try:
        target.symlink_to(source.resolve(), target_is_directory=True)
    except OSError:
        shutil.copytree(source, target)


def scaffold(base):
    dest = base / "runner"
    source = ROOT / "assets/playwright-runner"
    manifest_path = base / 'run.json'
    isolated = manifest_path.is_file() and read_json(manifest_path).get('runner_layout') == 'isolated.v1'
    if not dest.exists() and isolated:
        # Build off to the side so an interrupted scaffold never looks complete.
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.runner-', dir=base) as temporary:
            staged = Path(temporary) / 'runner'
            staged.mkdir()
            template_files = shared_runner_files()
            for file in template_files:
                relative = file.relative_to(source)
                target = staged / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, target)
            link_runner_modules(source / 'node_modules', staged / 'node_modules')
            os.rename(staged, dest)
            atomic_write(base / 'state/runner-template.json', {
                str(file.relative_to(source)): file_hash(file) for file in template_files
                if file.relative_to(source).parts[0] != 'tests'
            })
    elif not dest.exists():
        # Historical runs retain the layout under which they were registered.
        dest.symlink_to(source, target_is_directory=True)
    if isolated:
        require(dest.is_dir() and not dest.is_symlink(), 'Isolated run requires a private runner directory')
        link_runner_modules(source / 'node_modules', dest / 'node_modules')
        baseline_file = base / 'state/runner-template.json'
        if not baseline_file.is_file():
            # Recover safely if creation stopped after installing the runner but
            # before writing its bookkeeping. Never treat a changed file as shared.
            baseline = {}
            for file in shared_runner_files():
                relative = file.relative_to(source)
                if relative.parts[0] == 'tests':
                    continue
                target = dest / relative
                if (not target.is_symlink() and dest.resolve() in target.resolve().parents and
                        target.is_file() and file_hash(target) == file_hash(file)):
                    baseline[relative.as_posix()] = file_hash(file)
            atomic_write(baseline_file, baseline)
        if baseline_file.is_file() and not read_json(manifest_path).get('active_batch'):
            baseline = read_json(baseline_file)
            for file in shared_runner_files():
                relative = file.relative_to(source)
                if relative.parts[0] == 'tests':
                    continue
                name = relative.as_posix()
                target = dest / relative
                previous = baseline.get(name)
                latest = file_hash(file)
                if target.is_symlink() or dest.resolve() not in target.resolve().parents:
                    continue
                if target.is_file() and (previous is None or file_hash(target) != previous):
                    continue
                if not target.exists() or latest != previous:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, target)
                baseline[name] = latest
            atomic_write(baseline_file, baseline)
    else:
        require(dest.is_symlink() and dest.resolve() == source.resolve(), 'Historical run requires the shared runner')
    state = base / "state/cases.json"
    if not state.exists():
        atomic_write(state, {})
    return {"runner": str(dest), "run_binding_file": str(state),
            "dependencies_installed": (dest / "node_modules/@playwright/test").is_dir(),
            "next": "bind_existing_specs_then_generate_final_scripts"}


def code_files(base, registration):
    """Resolve static local TS/JS imports; include explicit dynamic dependencies."""
    runner = base / "runner"
    pending = [inside(base, registration["script"]),
               inside(runner, registration["fixture"]["hooks"])]
    pending += [inside(runner, p) for p in registration.get("dependencies", [])]
    pending += [runner / name for name in ("playwright.config.ts", "package-lock.json", "package.json", "tsconfig.json")]
    pending.append(runner / "support/uia-reporter.ts")
    pending += [file for folder in ("network", "scripts") for file in (runner / folder).rglob("*") if file.is_file()]
    if (runner / "environments.json").is_file():
        pending.append(runner / "environments.json")
    visited = set()
    while pending:
        file = pending.pop()
        file = inside(runner, file)
        require(file.is_file(), "Script dependency missing", str(file))
        if file in visited:
            continue
        visited.add(file)
        if file.suffix not in {".ts", ".js", ".mjs"}:
            continue
        content = file.read_text()
        refs = re.findall(r'(?:from\s*|import\s*\(\s*|import\s*)[\'"]([^\'"]+)[\'"]', content)
        for ref in refs:
            if not ref.startswith("."):
                continue
            raw = file.parent / ref
            options = [raw, raw.with_suffix(".ts") if raw.suffix == ".js" else Path(str(raw) + ".ts"),
                       Path(str(raw) + ".js"), raw / "index.ts"]
            resolved = next((x for x in options if x.is_file()), None)
            require(resolved is not None, "Local import cannot be resolved", {"file": str(file), "import": ref})
            pending.append(resolved)
    return {str(p.relative_to(runner.resolve())): file_hash(p) for p in sorted(visited)}


EXECUTED_RESULTS = {"product_confirmation", "business_failure", "save_not_persisted", "automation_failure"}


def classification_gate(base, m, c, result, reason=None):
    """Outcomes are earned by running; public checks go to remote hand-off; human waits come from the checklist."""
    if result in EXECUTED_RESULTS:
        require(c.get("attempts"), "未执行不能下结论：先补全 case-spec（探索/hints target）并 run-batch；"
                                   "product_confirmation 只用于执行后实际行为与期望不一致、需产品确认的情况")
    if result == "suspended":
        require(re.match(r"^(缺知识|缺控件|缺公开路径|远程条件不可表达|需求级|生成门禁|其他)[:：]", reason or ""),
                "挂起需写明原因类别：缺知识|缺控件|缺公开路径|远程条件不可表达|需求级|生成门禁|其他：<说明>")
    if result == "environment_blocked" and not c.get("attempts") and not c.get("checklist_wait"):
        require(False, "环境阻断只能来自清单中未满足的前置或执行证据；公开前台断言请在 spec 中用 defer_public，"
                       "运行后台部分并生成 remote-check 请求（结果 remote_pending），不要直接判环境阻断")


def reopen_unearned(m):
    """Self-heal: earlier unexecuted verdicts go back to the AI queue instead of counting as outcomes."""
    reopened = []
    for cid, c in m["cases"].items():
        if c.get("stage") == "finished" or c.get("work_status") == "finished":
            if (c.get("result") in EXECUTED_RESULTS or c.get("result") == "environment_blocked" and not c.get("checklist_wait")) \
                    and not c.get("attempts"):
                previous = c.get("result")
                c.update(result=None, stage="spec", work_status="pending", stability="not_run",
                         classification={"reason": "重新打开：未执行的结论（" + str(previous) + "）不计为结果", "at": now()})
                event(m, "case_reopened_unearned", case_id=cid, previous=previous)
                reopened.append(cid)
    return reopened


def page_map_slice(base, c, *, catalog_override=None, overlay_override=None, include_provenance=False):
    """Only the page-map entries a case-spec references (transitively) version the case; new targets do not rerun it."""
    path = base / "runner/knowledge/page-map.yaml"
    if not path.is_file():
        path = ROOT / "assets/playwright-runner/knowledge/page-map.yaml"
    catalog = copy.deepcopy(catalog_override) if catalog_override is not None else (read_yaml(path) if path.is_file() else {})
    overlay = base / 'state/page-map-overlay.yaml'
    if overlay_override is not None or overlay.is_file():
        extra = overlay_override if overlay_override is not None else read_yaml(overlay)
        for section in ('pages', 'targets'):
            catalog.setdefault(section, {}).update(extra.get(section, {}))
    spec_path = inside(base, c["case_spec"])
    spec = read_yaml(spec_path) if spec_path.is_file() else {}
    sections = {k: catalog.get(k) or {} for k in ("pages", "targets")}
    strings = set()
    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str):
            strings.add(value)
    walk(spec)
    seen, pending = {}, [x for x in strings if any(x in sec for sec in sections.values())]
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        row = next((sec[name] for sec in sections.values() if name in sec), None)
        # Verification history is evidence, not executable navigation or locator
        # behavior. Recording another successful use must not invalidate a case.
        if isinstance(row, dict) and not include_provenance:
            row = {key: value for key, value in row.items() if key != 'provenance'}
        seen[name] = row
        refs = set()
        walk_refs = [row]
        while walk_refs:
            v = walk_refs.pop()
            if isinstance(v, dict):
                walk_refs += list(v.values())
            elif isinstance(v, list):
                walk_refs += v
            elif isinstance(v, str) and any(v in sec for sec in sections.values()):
                refs.add(v)
        pending += [r for r in refs if r not in seen]
    return digest({"slice": seen, "schema": catalog.get("schema_version")})


def _case_version(base, m, c, *, catalog_override=None, overlay_override=None, include_provenance=False):
    registration = c["registration"]
    cfg = m["config"]
    data = cfg.get("data_rules", {})
    relevant_data = {fid: data.get(fid) for fid in c["fixture_ids"]} if c["fixture_ids"] else data
    relevant_config = {k: cfg.get(k) for k in ("targets", "mutation", "proxy_env", "connection_fingerprint")}
    relevant_config["data_rules"] = relevant_data
    relevant_config["data_env_fingerprints"] = env_fingerprints(relevant_data)
    relevant_config["execution"] = {k: cfg["execution"][k] for k in ("workers", "timeout_ms")}
    from .profiles import network_fingerprint
    relevant_config["proxy_fingerprint"] = network_fingerprint(cfg)
    files = code_files(base, registration)
    if "knowledge/page-map.yaml" in files and c.get("case_spec"):
        files["knowledge/page-map.yaml"] = page_map_slice(base, c, catalog_override=catalog_override,
                                                          overlay_override=overlay_override,
                                                          include_provenance=include_provenance)
    entry_overlay = base / "state/entries-overlay.yaml"
    if entry_overlay.is_file():
        files["run/entries-overlay.yaml"] = file_hash(entry_overlay)
        shared_entries = base / 'runner/knowledge/entries.yaml'
        if shared_entries.is_file():
            files['knowledge/entries.yaml'] = file_hash(shared_entries)
    methods = (c.get('review_binding') or {}).get('assertion_methods')
    return digest({"files": files, "source": c["source_hash"],
                   "intent": file_hash(inside(base, c["intent"])),
                   "plan": file_hash(inside(base, c["reuse_plan"])),
                   "case_spec": file_hash(inside(base, c.get("case_spec", "__missing__"))),
                   "config": digest(relevant_config), "fixture": registration["fixture"],
                   "flow_ids": c["flow_ids"], "fixture_ids": c["fixture_ids"],
                   **({'assertion_methods': methods} if methods else {}),
                   **({'execution_answer_bindings': c['execution_answer_bindings']} if c.get('execution_answer_bindings') else {})})


def case_version(base, m, c):
    current = _case_version(base, m, c)
    previous = c.get('version')
    if not previous or previous == current or not c.get('case_spec'):
        return current
    # Earlier versions included provenance in the page-map hash. Preserve a
    # previous version only when its batch snapshot proves both the legacy
    # hash and the current executable slice match; all other dependencies and
    # the configuration are still hashed from the current run.
    for attempt in reversed(c.get('attempts') or []):
        if attempt.get('version') != previous:
            continue
        batch = next((item for item in m.get('batches', []) if item.get('id') == attempt.get('batch_id')), None)
        if not batch:
            continue
        directory = inside(base, batch['directory'])
        map_path = directory / 'snapshot/files/knowledge/page-map.yaml'
        versions_path = directory / 'snapshot/versions.json'
        overlay_path = directory / 'page-map-overlay.yaml'
        if not map_path.is_file() or not versions_path.is_file():
            continue
        if read_json(versions_path).get('versions', {}).get(c['case_id']) != previous:
            continue
        snapshot_map = read_yaml(map_path)
        snapshot_overlay = read_yaml(overlay_path) if overlay_path.is_file() else {}
        snapshot_slice = page_map_slice(base, c, catalog_override=snapshot_map, overlay_override=snapshot_overlay)
        if snapshot_slice != page_map_slice(base, c):
            continue
        legacy = _case_version(base, m, c, catalog_override=snapshot_map,
                               overlay_override=snapshot_overlay, include_provenance=True)
        if legacy == previous:
            return previous
    return current


def register(base, m, cid, registration):
    if m["cases"][cid].get("case_spec"):
        from .specs import register_script
        require(registration.get("case_id") == cid, "Registration case ID mismatch")
        return register_script(base, m, cid, registration["script"])
    c = m["cases"][cid]
    require(c.get("result") not in {"automation_failure", "business_failure", "save_not_persisted", "product_confirmation", "environment_blocked"}, "Resolve failed case before registration")
    require(not m.get("active_batch"), "Cannot register while a batch is active")
    require(not any(q["status"] == "open" and cid in q["case_ids"] for q in m["questions"].values()),
            "Resolve this case's pending questions before registration")
    require(c["stage"] in {"discovery", "execution", "feedback"}, "Complete Intent and matching gates first")
    require(not any(q["kind"] == "demo" and cid in q["case_ids"] and
                    (q["status"] != "answered" or q.get("answer", {}).get("replay") != "verified")
                    for q in m["questions"].values()), "Replay imported demonstrations before registering affected cases")
    require(c["intent_hash"] == file_hash(inside(base, c["intent"])) and
            c["plan_hash"] == file_hash(inside(base, c["reuse_plan"])), "Intent/plan changed; re-run the relevant gate")
    require(registration.get("case_id") == cid, "Registration case ID mismatch")
    require(isinstance(registration.get("fixture", {}).get("mutates"), bool), "Declare whether this fixture mutates data")
    script = inside(base, registration.get("script", "__missing__"))
    inside(base / "runner/tests", script)
    require(script.is_file() and script.suffix == ".ts", "Final spec must exist inside runner/tests")
    require("[" + cid + "]" in script.read_text(), "Test title must contain [case_id]")
    previous = c.get("registration")
    baseline = c.get("repair_baseline_script")
    if baseline:
        prior_spec = inside(base, baseline)
        from .metrics import assertion_signature, locator_wait_only
        if prior_spec.is_file() and locator_wait_only(prior_spec, script):
            c["preserve_delivery"] = True
        elif prior_spec.is_file() and assertion_signature(prior_spec) != assertion_signature(script):
            m["unreviewed_assertion_changes"] = int(m.get("unreviewed_assertion_changes", 0)) + 1
    c["registration"] = registration
    try:
        errors, warnings = case_errors(base, c, m["config"], execution=True)
        require(not errors, "Script registration gate failed", errors)
        version = case_version(base, m, c)
    except Exception:
        c["registration"] = previous
        raise
    if c.get("version") != version:
        if c.get("preserve_delivery"):
            c.update(version=version, pass_streak=c.get("delivery_pass_streak", 0), result=None,
                     stability="candidate" if c.get("delivery_pass_streak", 0) else "not_run")
        else:
            reset_case(c, "script_or_dependency_version_changed", "execution")
    c.update(version=version, stage="execution", work_status="runnable")
    cases_file = base / "state/cases.json"
    entries = read_json(cases_file) if cases_file.exists() else {}
    entries[cid] = {"case_id": cid, "hooks": registration["fixture"]["hooks"],
                    "mutates": registration["fixture"]["mutates"], "isolated": c["isolated"],
                    "fixture_ids": c["fixture_ids"], "flow_ids": c["flow_ids"]}
    atomic_write(cases_file, entries)
    event(m, "script_registered", case_id=cid, version=version)
    return {"case_id": cid, "status": "runnable", "version": version, "warnings": warnings}


def refresh(base, m):
    cfg = run_config(base, m["config_path"])
    if cfg.get("mutation") != m.get("config", {}).get("mutation"):
        m["scope_violations"] = int(m.get("scope_violations", 0)) + 1
        event(m, "scope_change_rejected", source="profile_refresh")
        atomic_write(base / "run.json", m)
        require(False, "Mutation scope is locked after run initialization; update it only in the upfront checklist before init")
    new_hash = execution_config_fingerprint(cfg)
    if new_hash != m["config_hash"]:
        old = m["config"]
        target_changed = old.get("targets") != cfg.get("targets")
        changed_data = {k for k in set(old.get("data_rules", {})) | set(cfg.get("data_rules", {}))
                        if old.get("data_rules", {}).get(k) != cfg.get("data_rules", {}).get(k)}
        other = any(old.get(k) != cfg.get(k) for k in ("mutation", "proxy_env", "connection_fingerprint"))
        for c in m["cases"].values():
            if target_changed or other or bool(changed_data & set(c["fixture_ids"])) or (changed_data and not c["fixture_ids"]):
                reset_case(c, "environment_or_data_rules_changed", "discovery" if target_changed else "execution")
                if target_changed:
                    c["registration"] = None
        m["preflight"] = None
        m["delivery"] = {}
        event(m, "configuration_changed")
    m["config"], m["config_hash"] = cfg, new_hash
    m["source_update_required"] = bool(m["sources"] and file_hash(m["sources"][0]["path"]) != m["sources"][0]["sha256"])
    if not m.get('active_batch'):
        from .review_page import reconcile_request_review
        reconcile_request_review(base, m)
    auth = cfg.get("auth", {}).get("storage_state")
    if m.get("preflight") and m["preflight"].get("auth_sha256") != (file_hash(auth) if auth else None):
        m["preflight"] = None
    from .profiles import network_fingerprint
    if m.get("preflight") and m["preflight"].get("proxy_sha256") != network_fingerprint(cfg):
        m["preflight"] = None
    for c in m["cases"].values():
        if c.get("spec_hash") and file_hash(inside(base, c.get("case_spec", "__missing__"))) != c["spec_hash"]:
            reset_case(c, "case_spec_changed", "spec")
            c.update(spec_hash=None, registration=None)
        elif c.get("intent_hash") and file_hash(inside(base, c["intent"])) != c["intent_hash"]:
            reset_case(c, "intent_changed", "intent")
            c.update(intent_hash=None, plan_hash=None, registration=None)
        elif c.get("plan_hash") and file_hash(inside(base, c["reuse_plan"])) != c["plan_hash"]:
            reset_case(c, "reuse_plan_changed", "matching")
            c.update(plan_hash=None, registration=None)
        elif c.get("registration") and c.get("result") not in {None, "passed"}:
            # A code edit is not permission to bypass failure classification or repair limits.
            # Explicit repair/source/config changes establish a new actionable attempt.
            continue
        elif c.get("registration") and c["stage"] == "execution" and c["work_status"] not in {"waiting_human", "finished", "running"}:
            # Only a case's actual data rules participate in its version.
            try:
                version = case_version(base, m, c)
            except UiaError as exc:
                reset_case(c, "dependency_unavailable: " + str(exc), "discovery")
                c["registration"] = None
                continue
            if version != c["version"]:
                reset_case(c, "code_or_dependency_changed", "execution")
                c["version"] = version
                c["work_status"] = "runnable"
        elif c.get("registration") and c.get("version"):
            try:
                version = case_version(base, m, c)
            except UiaError as exc:
                reset_case(c, "dependency_unavailable: " + str(exc), "discovery")
                c["registration"] = None
                continue
            if version != c["version"]:
                reset_case(c, "code_or_dependency_changed", "execution")
                c.update(version=version, work_status="runnable")
            elif (c.get('result') == 'passed' and c.get('attempts') and
                  not any(a.get('executed') and a.get('version') == version for a in c['attempts'])):
                reset_case(c, 'recorded_pass_version_mismatch', 'execution')
                c.update(version=version, work_status='runnable')
    release_resolved(m)
    reopen_unearned(m)
    park_cases_with_open_questions(m)
    park_cases_with_pending_review(m)


def park_cases_with_pending_review(m):
    review = m.get('human_review') or {}
    pending = {cid for row in review.get('pending', []) for cid in row.get('cases', [])}
    for cid, case in m.get('cases', {}).items():
        if case.get('result') is not None or case.get('stage') == 'finished':
            continue
        if cid in pending:
            case['review_wait'] = True
            case['work_status'] = 'waiting_human'
        elif case.pop('review_wait', False) and case.get('work_status') == 'waiting_human':
            blockers = [q for q in m.get('questions', {}).values() if q.get('status') in {'open', 'deferred'}
                        and cid in q.get('case_ids', []) and question_requires_human_answer(q)]
            if not blockers and not case.get('checklist_wait'):
                case['work_status'] = 'runnable' if case.get('registration') and case.get('stage') == 'execution' else 'pending'


def park_cases_with_open_questions(m):
    """Only explicit human-answer gates park cases; deferred review items are advisory."""
    for q in m.get("questions", {}).values():
        if q["status"] in {"open", "deferred"} and question_requires_human_answer(q):
            for cid in q["case_ids"]:
                case = m.get("cases", {}).get(cid)
                if case and case.get("result") is None and case.get("stage") != "finished":
                    case["work_status"] = "waiting_human"


def question_requires_human_answer(q):
    """Return whether this question is a blocking checklist the human must answer."""
    return q.get("kind") in {"preconditions", "checklist", "login", "exploration"} or q.get('requires_answer') is True


def assess_gap(base, m, case_ids, target, decision, reason, prompt=None, urgency='normal', page=None, review_id=None):
    from .secrets import scrub_text
    require(case_ids and all(cid in m['cases'] for cid in case_ids), '探索评估需要关联有效用例')
    require(isinstance(target, str) and target.strip().lstrip('?？'), '探索评估需要目标')
    require(decision in {'continue', 'ask'} and isinstance(reason, str) and reason.strip(), '探索评估需要决定和原因')
    require(scrub_text(reason, m.get('config')) == reason, '探索评估包含敏感内容')
    name = target.strip().lstrip('?？')
    if review_id:
        matches = [item for source in ('human_review', 'prototype_review')
                   for item in (m.get(source) or {}).get('decisions', [])
                   if item.get('id') == review_id and set(case_ids) <= set(item.get('cases', []))
                   and item.get('status') in {'confirmed', 'edited'}]
        require(len(matches) == 1, '未找到适用于这些用例的唯一审核答复')
        return {'decision': 'use_review_answer', 'review_id': review_id, 'answer': matches[0]['value'],
                'note': '使用已有答复作为线索；需按范围验证，不创建重复问题。'}
    if decision == 'ask':
        require(isinstance(prompt, str) and prompt.strip() and scrub_text(prompt, m.get('config')) == prompt,
                '提问需要不含敏感内容的具体问题')
        require(isinstance(page, str) and page.strip() and scrub_text(page, m.get('config')) == page,
                '提问需要明确页面或业务范围，避免跨页面误用答复')
        attempts = []
        for cid in case_ids:
            for row in target_exploration_state(m['cases'][cid], name)['attempts']:
                attempts.append({k: row[k] for k in ('method', 'result', 'note', 'evidence', 'duration_ms') if k in row})
        qkey = digest(['exploration', name, page or ''])[:16]
        q = question(m, 'exploration', name, prompt, case_ids, key=qkey, attempted=[], base=base, page=page, urgency=urgency)
        if q.get('status') == 'answered':
            return {'decision': 'use_answer', 'question': q,
                    'note': '该页面和目标已有答复；继续按适用范围验证。'}
        q['exploration_attempts'] = attempts
        q['assessment_reason'] = reason
        return {'decision': decision, 'question': q}
    for cid in case_ids:
        case = m['cases'][cid]
        case.setdefault('gap_assessments', {})[name] = {'attempt_count': len(target_exploration_state(case, name)['attempts']),
                                                        'decision': 'continue', 'reason': reason, 'at': now()}
    event(m, 'exploration_assessed', target=name, decision=decision, case_ids=case_ids)
    return {'decision': decision, 'case_ids': case_ids, 'target': name}


PUBLIC_RE = re.compile(r"公开(?:前台|页面|站点)|前台不可达|public[ _-]?(?:front|site|page)", re.I)
PUBLIC_GUIDE = ("公开前台不可达不是人工阻断：在 case-spec 中先做后台部分，公开断言用 defer_public + remote_file，"
                "运行后生成 remote-check 请求（结果 remote_pending），不要排队环境问题")


def release_resolved(m):
    """A deferred review item about a page is closed once shared knowledge confirms that page's entry."""
    from .entries import resolve
    released = []
    for q in m.get("questions", {}).values():
        if q["status"] != "deferred" or q.get("subject") == "run-preconditions":
            continue
        page = q.get("page")
        hint = resolve(page) if page else None
        public = q.get("kind") == "environment" and PUBLIC_RE.search(q.get("prompt") or "")
        if not public and not (hint and hint.get("confirmed") and not hint.get("not_a_page")):
            continue
        q.update(status="closed", resolution="public_checks_use_remote_handoff" if public else "entry_confirmed_by_knowledge",
                 closed_at=now())
        for cid in q["case_ids"]:
            c = m["cases"].get(cid)
            if c and c["work_status"] == "waiting_human":
                prior = q.get("resume_states", {}).get(cid)
                c["work_status"] = prior if prior and prior != "waiting_human" else "pending"
        released.append(q["id"])
        event(m, "question_resolved_by_knowledge", question_id=q["id"], page=page)
    return released


def unresolved_targets(base, m, c, spec_cache=None):
    from . import specs
    path = specs.spec_path(base, c)
    if not path.is_file():
        return []
    found = []
    def walk(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k in {"target", "start_page"} and isinstance(v, str) and v.startswith(("?", "？")):
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
    spec = spec_cache[c['case_id']] if spec_cache is not None and c['case_id'] in spec_cache else None
    walk(spec if spec is not None else read_yaml(path))
    bindings = c.get('target_bindings') or {}
    return list(dict.fromkeys(target for target in found if target not in bindings))


def navigation_catalog(base):
    from .common import ROOT
    from .entries import load as load_entries
    shared = ROOT / 'knowledge/page-map.yaml'
    page_data = read_yaml(shared if shared.is_file() else ROOT / 'assets/playwright-runner/knowledge/page-map.yaml') or {}
    overlay = base / 'state/page-map-overlay.yaml'
    if overlay.is_file():
        extra = read_yaml(overlay)
        for section in ('pages', 'targets'):
            page_data.setdefault(section, {}).update(extra.get(section, {}))
    known_targets = set(page_data.get('pages', {})) | set(page_data.get('targets', {}))
    return page_data, known_targets, load_entries(base).get('entries', {})


def missing_catalog_targets(base, c, spec_cache=None, known_targets=None, entry_routes=None):
    """Return concrete spec targets absent from shared page-map knowledge."""
    from . import specs
    path = specs.spec_path(base, c)
    if not path.is_file():
        return []
    spec = spec_cache[c['case_id']] if spec_cache is not None and c['case_id'] in spec_cache else read_yaml(path) or {}
    if known_targets is None:
        _, known_targets, routes = navigation_catalog(base)
        if entry_routes is None:
            entry_routes = routes
    known = set(known_targets)
    known.update((c.get('target_bindings') or {}).values())
    names = [spec.get('start_page')]
    if entry_routes is None:
        from .entries import load as load_entries
        entry_routes = load_entries(base).get('entries', {})
    for step in spec.get('steps', []):
        if not isinstance(step, dict):
            continue
        target = step.get('target')
        route = specs.canonical_entry_route(target, entry_routes) if step.get('verb') == 'open' else None
        if not (route and entry_routes[route].get('confirmed')):
            names.append(target)
    names.extend(check.get('target') for assertion in spec.get('assertions', [])
                 for check in assertion.get('checks', []) if isinstance(check, dict))
    return list(dict.fromkeys(name for name in names if isinstance(name, str) and name and
                              not name.startswith(('?', '？')) and name not in known and name not in (c.get('target_bindings') or {}).values() and
                              name not in {'defer_public', 'remote_file'}))


def target_exploration_state(case, target, known_targets=None):
    name = str(target or '').lstrip('?？')
    attempts = [row for row in case.get('explore_attempts', []) if row.get('target') == name]
    bound = (case.get('target_bindings') or {}).get(str(target or '')) or (case.get('target_bindings') or {}).get(name)
    placeholder = str(target or '').startswith(('?', '？'))
    succeeded = bool(bound and (known_targets is None or bound in known_targets)) or (
        not placeholder and name in (known_targets or set()) and any(row.get('result') == 'ok' for row in attempts))
    failed = [row for row in attempts if row.get('result') == 'failed' and isinstance(row.get('evidence'), str) and row.get('evidence')]
    # A successful browser exploration that did not bind its spec placeholder did not
    # resolve the requested target. Count it against the same bounded retry budget.
    if not bound and (placeholder or name not in (known_targets or set())):
        failed.extend({**row, 'result': 'failed', 'note': 'exploration target was not bound to a catalog target'}
                      for row in attempts if row.get('result') == 'ok' and row.get('evidence'))
    return {'succeeded': succeeded, 'failed': failed, 'attempts': attempts}


def script_todos(base, c):
    """Exploration TODO labels left in a case's generated script (run-batch's static gate rejects them)."""
    script = (c.get("registration") or {}).get("script")
    if not script:
        return []
    try:
        body = inside(base, script).read_text()
    except (OSError, UiaError):
        return []
    return list(dict.fromkeys(line.split("TODO explore:", 1)[1].strip() for line in body.splitlines() if "TODO explore:" in line))


def historical_intent_run(base, m):
    if m.get('pipeline') == 'case-spec.v1':
        return False
    for case in m.get('cases', {}).values():
        if case.get('stage') in {'intent', 'matching'}:
            return True
        if case.get('intent') and inside(base, case['intent']).is_file():
            return True
    return False


def unbound_review_ids(m, case, base=None):
    review = m.get('human_review') or {}
    required = {row['id'] for row in review.get('decisions', [])
                if case['case_id'] in row.get('cases', []) and row.get('status') in {'confirmed', 'edited'}}
    binding = case.get('review_binding') or {}
    decisions = [row for row in review.get('decisions', []) if row.get('id') in required]
    changed = False
    if required and base is not None and binding:
        from .specs import spec_path
        spec = spec_path(base, case)
        source = inside(base, case['source'])
        changed = (not spec.is_file() or not source.is_file() or
                   binding.get('spec_sha256') != file_hash(spec) or
                   binding.get('source_file_sha256') != file_hash(source))
    if required and (binding.get('source') != 'current' or set(binding.get('review_ids', [])) != required or changed or
                     m.get('initial_review_required') and binding.get('decisions_digest') != digest(decisions)):
        return sorted(required)
    return []


def pending_feedback_cases(m):
    cases = [c for c in m.get('cases', {}).values()
             if c.get('result') == 'passed' and c.get('stability') == 'stable' and not c.get('feedback')]
    if m.get('initial_review_required'):
        candidates = m.get('knowledge_candidates', {}).values()
        candidate_cases = {cid for item in candidates if item.get('verification') == 'verified'
                           for cid in item.get('case_ids', [])}
        cases = [case for case in cases if case['case_id'] in candidate_cases]
    return cases


def fixture_blocked(m, case):
    fixtures = case.get('fixture_ids') or ['case:' + case['case_id']]
    return not set(fixtures).isdisjoint(m.get('contaminated_fixtures', {}))


def first_batch_pending(m):
    return not any(case.get('attempts') for case in m['cases'].values())


def next_task(base, m):
    if m.get("active_batch"):
        from .runtime import batch_running
        active = m["active_batch"]
        running = batch_running(base, active)
        return {"action": "monitor" if running else "recover",
                "skill": "uia-runtime", "batch_id": active["id"], "report": active["report"],
                "wait": "python3 scripts/uia.py wait --run " + m["run_id"]}
    if historical_intent_run(base, m):
        return {'action': 'historical_read_only', 'file': str(base / 'reports/index.html'),
                'instruction': '历史 Intent 运行仅供查看；需要复跑时检出原始项目版本。'}
    if m.get('initial_review_required') and not m.get('human_review'):
        return {'action': 'review', 'file': str(base / 'review.html'),
                'instruction': '用 review-page serve 启动本机审核页，收到审核回执后继续。'}
    urgent = [q for q in m['questions'].values() if q.get('status') == 'open' and q.get('kind') == 'exploration' and q.get('urgency') == 'critical']
    if urgent:
        return {'action': 'ask_human', 'questions': urgent, 'message': '关键路径需要人工答复。'}
    from .preconditions import triage
    unclassified = [row for row in triage(base, m) if row["classification"] == "unclassified"]
    if unclassified:
        return {"action": "classify_preconditions", "items": unclassified}
    refresh(base, m)
    if m["sources"] and file_hash(m["sources"][0]["path"]) != m["sources"][0]["sha256"]:
        reason = 'source_request_changed' if m['sources'][0].get('kind') else 'source_workbook_changed'
        return {"action": "import", "reason": reason, "source": m["sources"][0]["path"]}
    cases = list(m["cases"].values())
    budget = m["config"]["execution"]["batch_size"]
    rank = lambda c: ({"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(c["priority"].upper(), 4), c["case_id"])
    concluded = {"passed", "business_failure", "automation_failure", "product_confirmation", "environment_blocked", "not_suitable", "suspended"}
    available = sorted([c for c in cases if c["work_status"] not in {"waiting_human", "finished"}
                        and not (c.get("result") in concluded and c.get("stage") != "repair")], key=rank)
    unbound_reviews = {}
    for case in available:
        required = unbound_review_ids(m, case, base)
        if required:
            unbound_reviews[case['case_id']] = required
    # Read every case spec and the shared catalog once. This keeps next() independent of
    # case count for filesystem metadata while preserving fresh data on each invocation.
    from . import specs
    spec_cache = {c['case_id']: (read_yaml(specs.spec_path(base, c)) or {})
                  for c in available if specs.spec_path(base, c).is_file()}
    from .review_page import current_execution_answers
    stale_answers = {}
    for case in available:
        if not case.get('execution_answer_bindings'):
            continue
        try:
            current_execution_answers(m, case, spec_cache.get(case['case_id']))
        except UiaError as exc:
            stale_answers[case['case_id']] = exc.details
    page_data, known_targets, entry_routes = navigation_catalog(base)
    missing_by_case = {}
    assessments = []
    for c in available:
        spec = spec_cache.get(c['case_id'], {})
        unresolved = unresolved_targets(base, m, c, spec_cache)
        missing = missing_catalog_targets(base, c, spec_cache, known_targets, entry_routes)
        targets = list(dict.fromkeys(unresolved + missing))
        missing_by_case[c['case_id']] = targets
        for target in targets:
            state = target_exploration_state(c, target, known_targets)
            baseline = c.get('gap_assessments', {}).get(str(target).lstrip('?？'), {}).get('attempt_count', 0)
            fresh = state['attempts'][baseline:]
            if not state['succeeded'] and (sum(row.get('result') == 'failed' or
                    (row.get('result') == 'ok' and not state['succeeded']) for row in fresh) >= 2 or
                    any(row.get('progress') == 'stalled' for row in fresh) or
                    sum(row.get('duration_ms', 0) for row in fresh) >= 300000):
                evidence = [row.get('evidence') for row in state['failed'] if row.get('evidence')]
                assessments.append({'case_id': c['case_id'], 'target': target, 'attempts': fresh,
                                    'attempt_evidence': evidence, 'duration_ms': sum(row.get('duration_ms', 0) for row in state['attempts'])})
    # Breadth first: runnable cases with complete specs go before any further exploration.
    ready = [c for c in available if c['case_id'] not in unbound_reviews and c['case_id'] not in stale_answers and c["work_status"] == "runnable" and
             not fixture_blocked(m, c) and not missing_by_case.get(c['case_id']) and not script_todos(base, c)]
    if ready:
        if not m.get("preflight") or m["preflight"]["status"] != "passed":
            return {"action": "preflight", "skill": "uia-runtime", "case_ids": [c["case_id"] for c in ready]}
        limit = 1 if first_batch_pending(m) else budget
        return {"action": "run-batch", "skill": "uia-runtime", "case_ids": [c["case_id"] for c in ready[:limit]]}
    if stale_answers:
        cid = next(iter(stale_answers))
        return {'action': 'spec', 'skill': 'uia-case-spec', 'case_ids': [cid],
                'execution_answer': stale_answers[cid],
                'instruction': '核对本用例的已答业务问题与当前断言，再使用 review-page bind-answer 绑定。'}
    if unbound_reviews:
        cid = next(iter(unbound_reviews))
        return {'action': 'spec', 'skill': 'uia-case-spec', 'case_ids': [cid],
                'review_ids': unbound_reviews[cid],
                'instruction': '将已确认的审核答复落实到规格，校验后用 review-page bind-case 绑定全部审核项。'}
    if assessments:
        return {'action': 'assess_exploration', 'items': assessments,
                'instruction': '评估是否仍有新线索：有进展可继续，无线索则用 gap-assess 创建问题；不得仅因次数判用例失败。'}
    repairs = [c for c in available if c["stage"] == "repair"]
    # Breadth first: every case gets a first execution before any case gets another repair round.
    untried = [c for c in available if not c.get("attempts") and c["stage"] in {"spec", "intent", "matching", "discovery"}]
    if repairs and not untried:
        return {"action": "repair", "skill": "uia-runtime", "case_ids": [c["case_id"] for c in repairs[:budget]]}
    if m.get("checklist_issued") or (m.get('initial_review_required') and m.get('human_review')):
        refine = [(c, missing_by_case.get(c['case_id'], []) +
                   ["TODO explore: " + t for t in script_todos(base, c)]) for c in available]
        refine = [(c, t) for c, t in refine if t]
        if refine:
            missing = []
            for c, targets in refine:
                pending = [target for target in targets if not target.startswith('TODO explore:')]
                pending = [target for target in pending if not target_exploration_state(c, target, known_targets)['succeeded']]
                if pending:
                    missing.append((c, pending))
            missing = [(c, targets) for c, targets in missing if targets]
            if missing:
                groups = {}
                for c, targets in missing:
                    spec = spec_cache.get(c['case_id'], {})
                    entry = spec.get('start_page')
                    frame = spec.get('frame') or (page_data.get('pages') or {}).get(entry, {}).get('frame')
                    placeholders = unresolved_targets(base, m, c, spec_cache)
                    priority = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(c["priority"].upper(), 4)
                    groups.setdefault((entry, frame), []).append((c, targets, placeholders, priority))
                # Start with the case closest to generation; never make the agent carry
                # the whole workbook's unknown-control list through one exploration task.
                (entry, frame), candidates = min(
                    groups.items(),
                    key=lambda item: min((len(placeholders), priority, c['case_id'])
                                         for c, targets, placeholders, priority in item[1]))
                primary, primary_targets, _, _ = min(
                    candidates, key=lambda row: (len(row[2]), row[3], row[0]['case_id']))
                selected_targets = list(dict.fromkeys(primary_targets))[:8]
                selected_set = set(selected_targets)
                members = [(primary, selected_targets)]
                for case, targets, _placeholders, _priority in sorted(
                        candidates, key=lambda row: (len(row[2]), row[3], row[0]['case_id'])):
                    if case is primary:
                        continue
                    shared = [target for target in targets if target in selected_set]
                    if shared:
                        members.append((case, shared))
                case_ids = [c['case_id'] for c, _ in members]
                targets_by_case = {c['case_id']: targets for c, targets in members}
                purpose = 'case-' + primary['case_id'] + '-controls'
                import shlex
                run_arg = shlex.quote(m.get('run_id') or '')
                generator_command = ('python3 scripts/uia.py generator --run ' + run_arg + ' --cases ' + ' '.join(case_ids) +
                    ' --targets ' + ' '.join(shlex.quote(target) for target in selected_targets) +
                    ' --purpose ' + shlex.quote(purpose) + ' --entry ' + shlex.quote(entry or 'editor') +
                    ((' --frame ' + shlex.quote(frame)) if isinstance(frame, str) and frame else '') +
                    ' --plan ' + shlex.quote('Explore only the requested case-spec targets. Return route.step_targets with case_id, step_id, placeholder, target, locator, verified=true and match_count=1 only for directly observed unique locators; concrete spec targets keep their exact catalog name.') +
                    ' --draft')
                promote_command = ('python3 scripts/uia.py hints promote --run ' + run_arg + ' --report ' +
                                   shlex.quote('exploration/generator-' + purpose + '.json'))
                return {"action": "explore", "skill": "uia-runtime", "case_ids": case_ids,
                        "entry": entry, "frame": frame,
                        "targets_by_case": targets_by_case,
                        "targets": list(dict.fromkeys(t for _, ts in members for t in ts)),
                        "generator_command": generator_command,
                        "promote_command": promote_command,
                        "report": 'exploration/generator-' + purpose + '.json',
                        "instruction": "优先完成最接近可生成的首例；每项最多 8 个不同目标。targets_by_case 只列本批共享目标，其余目标留待后续。执行以下命令：\n" +
                        generator_command + "\n" + promote_command +
                        "\ngenerator 会记录目标、耗时及结果；promote 只写入实测唯一目标。不得猜 locator。之后运行 spec lint/gen 并立即 next；可运行用例先 run-batch。snapshot 须记录耗时和进展，遇到无进展时评估是否继续或提问。"}
            known = sorted((page_data.get("targets") or {}).keys())
            return {"action": "refine_specs", "skill": "uia-case-spec",
                    "case_ids": [c["case_id"] for c, _ in refine[:budget]],
                    "unresolved": {c["case_id"]: t for c, t in refine[:budget]},
                    "known_targets": known,
                    "instruction": "清单已定稿：把规格中的 ?目标 替换成已知 page-map 目标（generator 结果先用 hints promote 写入），"
                                   "每条 Excel 期望拆成可观察的 checks；start_page 用入口提示确认路线所在区域（如 content-admin），不要沿用草稿占位；仍未知的目标先 snapshot --entry/generator --entry 探索。"
                                   "改完运行 spec lint/gen，再按 next 执行；探索后仍无法确定时记录问题。"}
    selected = [c for c in available if c["stage"] == "spec" or (m.get("pipeline") == "case-spec.v1" and c["stage"] in {"intent", "matching"})][:budget]
    if selected:
        return {"action": "spec", "skill": "uia-case-spec", "case_ids": [c["case_id"] for c in selected],
                "input_paths": [str(base / c["source"]) for c in selected]}
    legacy = [c for c in available if c['stage'] in {'intent', 'matching'}]
    if legacy:
        return {'action': 'historical_read_only', 'case_ids': [c['case_id'] for c in legacy[:budget]],
                'instruction': '历史 Intent 运行仅供查看；需要复跑时检出原始项目版本。'}
    flows = {}
    for c in available:
        if c["stage"] == "discovery":
            for fid in c["flow_ids"]:
                flows.setdefault(fid, []).append(c)
    if flows:
        if not m.get("preflight") or m["preflight"]["status"] != "passed":
            return {"action": "preflight", "skill": "uia-runtime", "case_ids": [c["case_id"] for c in available]}
        fid, members = sorted(flows.items(), key=lambda pair: (-len(pair[1]), min(rank(c) for c in pair[1]), pair[0]))[0]
        return {"action": "discover", "skill": "uia-runtime", "flow_id": fid,
                "case_ids": [c["case_id"] for c in sorted(members, key=rank)[:budget]], "unlocks": len(members),
                "verified_flow_sources": [{"case_id": c["case_id"], "flow_ids": c["flow_ids"],
                                           "registration": c["registration"], "evidence": c["attempts"][-1]["evidence"]}
                                          for c in cases if c.get("result") == "passed" and c.get("registration") and
                                          set(c["flow_ids"]) & {flow for member in members for flow in member["flow_ids"]}]}
    if repairs:
        return {"action": "repair", "skill": "uia-runtime", "case_ids": [c["case_id"] for c in repairs[:budget]]}
    feedback = pending_feedback_cases(m)
    if feedback:
        return {"action": "feedback", "skill": "uia-runtime-feedback-reviewer", "case_ids": [c["case_id"] for c in feedback[:budget]]}
    pending_questions = [q for q in m["questions"].values() if q["status"] == "open"]
    if pending_questions:
        return {"action": "ask_human", "questions": pending_questions,
                "message": "All currently independent work has been processed; consolidate these requests."}
    pending_review = (m.get('human_review') or {}).get('pending', [])
    if m.get('initial_review_required') and pending_review:
        return {'action': 'review', 'file': str(base / 'review.html'), 'pending': pending_review}
    if not m.get('initial_review_required') and m.get("interaction_mode") == "once" and m.get("checklist_issued"):
        return {"action": "review", "file": str(base / "review.md"),
                "mid_run_questions": sum(e.get('kind') == 'mid_run_question' for e in m.get('interaction_events', []))}
    if not cases:
        return {"action": "import", "reason": "no_source_cases"}
    return {"action": "report", "summary": summary(m)}


def explore(base, m, flow_id, gap_id, strategy, seconds, outcome, evidence):
    raise UiaError("legacy explore is retired; use snapshot --goto/--step")


def bind_specs(base, m):
    """Point imported cases at Playwright specs. This is the daily path: no intent YAML."""
    require(not m.get("active_batch"), "Recover the active batch before binding specs")
    runner = base / "runner"
    if any(source.get('kind') for source in m.get('sources', [])):
        # A text request acquires scripts through explicit case-spec generation/registration.
        # Discovering a file by ID could reattach a script invalidated by a new review.
        return {'bound': sorted(cid for cid, case in m['cases'].items() if case.get('registration')),
                'next': 'next'}
    specs = sorted(path for path in (runner / "tests").rglob("*.spec.ts") if path.name not in {"healer-rehearsal.spec.ts", "seed.spec.ts"})
    # Empty fresh runners simply queue case-spec tasks.
    found = {}
    registered = set()
    legacy_claims = {}
    for legacy in specs:
        if "generated" in legacy.relative_to(runner).parts:
            continue
        body = legacy.read_text(encoding="utf-8")
        for match in re.finditer(r"\[([A-Za-z0-9][A-Za-z0-9_.-]*)\]", body):
            cid = match.group(1)
            if cid in m['cases']:
                legacy_claims.setdefault(cid, []).append(legacy.relative_to(base).as_posix())
    # A lint-passing generated contract is the authoritative executable when
    # both generated and handwritten scripts claim the same imported case.
    for cid, case in m['cases'].items():
        lint = case.get('spec_lint') or {}
        generated = runner / 'tests/generated' / (cid + '.spec.ts')
        if case.get('case_spec') and lint.get('errors') == [] and generated.is_file() and not case.get('spec_generation_blocked'):
            found[cid] = (generated, generated.read_text(encoding='utf-8')[:500], True)
        elif (case.get('registration') or {}).get('case_spec'):
            registered.add(cid)
    for spec in specs:
        if "generated" in spec.relative_to(runner).parts:
            continue  # Generated tests require case-spec fixtures, not legacy hooks.
        body = spec.read_text(encoding="utf-8")
        for match in re.finditer(r"\[([A-Za-z0-9][A-Za-z0-9_.-]*)\]", body):
            cid = match.group(1)
            case = m["cases"].get(cid)
            lint_passed = bool(case and case.get('case_spec') and (case.get('spec_lint') or {}).get('errors') == []
                               and not case.get('spec_generation_blocked'))
            generated = runner / 'tests/generated' / (cid + '.spec.ts')
            if cid not in m["cases"] or cid in found or cid in registered or (lint_passed and generated.is_file()):
                continue
            found[cid] = (spec, body[match.end():match.end() + 500], False)
    if not found and not registered:
        return {"bound": [], "next": "spec", "instruction": "Write missing case-specs with uia-case-spec"}
    bound = sorted(registered)
    for cid, (spec, window, generated) in found.items():
        c = m["cases"][cid]
        if generated:
            old_script = (c.get('registration') or {}).get('script')
            c['registration'] = {'case_id': cid, 'case_spec': True,
                'script': spec.relative_to(base).as_posix(),
                'fixture': {'hooks': read_yaml(inside(base, c['case_spec'])).get('fixture_hook', 'fixtures/case-spec.mjs'), 'mutates': bool(read_yaml(inside(base, c['case_spec']))['mutation_scope']),
                            'mutation_scope': read_yaml(inside(base, c['case_spec']))['mutation_scope']},
                'dependencies': ['knowledge/page-map.yaml', 'knowledge/data-prep.yaml', 'knowledge/network.yaml', 'knowledge/patterns.yaml'] + read_yaml(inside(base, c['case_spec'])).get('file_dependencies', [])}
            duplicates = set(legacy_claims.get(cid, []))
            if old_script and old_script != c['registration']['script']:
                duplicates.add(old_script)
            c['script_binding'] = {'selected': c['registration']['script'],
                                   'reason': 'lint-passing case-spec generated script takes precedence',
                                   'duplicates': sorted(duplicates)}
            c['daily_spec'] = False
            c['fixture_ids'] = c.get('fixture_ids') or ['case-spec:' + cid]
            c['flow_ids'] = ['case-spec']
            c['isolated'] = False
            version = case_version(base, m, c)
            if c.get('version') != version:
                reset_case(c, 'generated_case_spec_preferred', 'execution')
                c['version'] = version
                c['work_status'] = 'runnable'
            c['stage'] = 'execution'
            bound.append(cid)
            if c['script_binding']['duplicates']:
                c['duplicate_script_warning'] = '同时存在 legacy 与 generated 脚本；本次运行 generated。'
            else:
                c.pop('duplicate_script_warning', None)
            continue
        mutates = "uia-mutates" in window
        registration = {
            "case_id": cid, "daily_spec": True,
            "script": spec.relative_to(base).as_posix(),
            "fixture": {"hooks": "fixtures/llms-txt.mjs", "mutates": mutates,
                        "mutation_scope": ["llms.txt"] if mutates else []},
            "dependencies": ["flows/llms-txt.mjs", "support/heal.mjs"],
        }
        c["daily_spec"] = True
        c["registration"] = registration
        generated = runner / 'tests/generated' / (cid + '.spec.ts')
        if c.get('case_spec') or generated.is_file():
            duplicates = set(legacy_claims.get(cid, [])) - {registration['script']}
            if generated.is_file():
                duplicates.add(generated.relative_to(base).as_posix())
            c['script_binding'] = {'selected': registration['script'],
                                   'reason': ('case-spec generation refused: ' + c['spec_generation_blocked']) if c.get('spec_generation_blocked') else
                                             'case-spec generated script unavailable or did not pass lint; legacy script fallback',
                                   'duplicates': sorted(duplicates)}
            c['duplicate_script_warning'] = '同时存在 case-spec 或 generated 与 legacy 脚本；生成脚本不可用或未通过 lint，本次运行 legacy。'
        else:
            c.pop('script_binding', None)
            c.pop('duplicate_script_warning', None)
        c["flow_ids"] = ["llms-txt"]
        c["fixture_ids"] = ["llms-overview"] if mutates else ["llms-readonly"]
        c["isolated"] = False
        errors, _warnings = case_errors(base, c, m["config"], execution=True)
        require(not errors, "Daily spec gate failed", {"case_id": cid, "errors": errors})
        version = case_version(base, m, c)
        if c.get("version") == version and (c.get("result") is not None or c.get("work_status") in {"runnable", "waiting_human"}):
            continue
        if c.get("version") and c.get("version") != version:
            reset_case(c, "daily_spec_changed", "execution")
        c.update(version=version, stage="execution", work_status="runnable", intent_hash=None,
                 plan_hash=None, result=None, stability="not_run", pass_streak=0)
        bound.append(cid)
    entries = {}
    for cid, c in m["cases"].items():
        if not c.get("registration"):
            continue
        entries[cid] = {"case_id": cid, "hooks": c["registration"]["fixture"]["hooks"],
                        "mutates": c["registration"]["fixture"]["mutates"], "isolated": c["isolated"],
                        "fixture_ids": c["fixture_ids"], "flow_ids": c["flow_ids"]}
    atomic_write(base / "state/cases.json", entries)
    event(m, "specs_bound", case_ids=sorted(found))
    return {"bound": sorted(found), "reopened": bound,
            "script_choices": {cid: m['cases'][cid].get('script_binding') for cid in sorted(found) if m['cases'][cid].get('script_binding')},
            "duplicate_warnings": {cid: m['cases'][cid]['duplicate_script_warning'] for cid in sorted(found) if m['cases'][cid].get('duplicate_script_warning')},
            "next": "preflight_then_run_batch" if bound else "generate_missing_specs",
            "instruction": "Run existing runnable specs before generating any new spec."}


def absorb_locators(base, m):
    """Write fingerprints back only for cases that passed in that batch. Never edit specs."""
    files = sorted((base / "batches").glob("*/locator-hits.json"), key=lambda item: item.stat().st_mtime)
    if not files:
        return {"updated": [], "missing": True}
    hits_path = files[-1]
    hits = read_json(hits_path)
    batch_id = hits_path.parent.name
    passed = {cid for cid, c in m["cases"].items()
              if any(a.get("batch_id") == batch_id and a.get("result") == "passed" for a in c.get("attempts", []))}
    knowledge_path = base / "state/knowledge/llms-txt.json"
    if not knowledge_path.is_file():
        knowledge_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(base / "runner/knowledge/llms-txt.json", knowledge_path)
    knowledge = read_json(knowledge_path)
    environment = m["config"].get("environment", {}).get("id")
    updated = []
    from .specs import has_snapshot_ref
    for hit in hits:
        if has_snapshot_ref(hit):
            continue
        key = str(hit.get("key") or "")
        if key.startswith("rehearse.") or hit.get("case_id") not in passed or hit.get("environment") != environment:
            continue
        if hit.get("via") == "preview":
            knowledge["preview"] = {"iframe": "#backstage-innerpage",
                                    **{name: hit.get(name) for name in ("access", "sameOrigin", "parentCanvas", "frameCanvas", "iframeCount")}}
            updated.append("preview")
            continue
        entry = knowledge.get("entries", {}).get(key)
        if not entry or not hit.get("selector"):
            continue
        previous = entry.get("last_success")
        if previous and previous != hit["selector"]:
            entry["history"] = ([{"selector": previous, "at": entry.get("updated_at")}] + entry.get("history", []))[:3]
        entry["last_success"] = hit["selector"]
        for field in ("bbox", "ancestors", "tag"):
            if hit.get(field):
                entry[field] = hit[field]
        text = " ".join(str(hit.get("text") or "").split())
        if text:
            entry["observed_text"] = text[:80]
            current = str(entry.get("name") or "")
            huge = ("\n" in current) or len(current) > 40
            if len(text) <= 40 and (not current or huge):
                entry["name"] = text
            elif huge:
                entry.pop("name", None)
        entry["via"] = hit.get("via")
        entry["updated_at"] = now()
        updated.append(key)
    knowledge["environment"] = environment
    knowledge["updated_at"] = now()
    require(not has_snapshot_ref(knowledge), "Knowledge write-back cannot contain snapshot refs")
    atomic_write(knowledge_path, knowledge)
    event(m, "locators_absorbed", updated=updated, passed=sorted(passed))
    return {"updated": updated, "passed_cases": sorted(passed), "writeback": "passed_cases_only"}


def heal_review(base, evidence):
    """Classify a proposed repair. The spec file is never written."""
    import subprocess
    payload_path = inside(base, evidence)
    payload = read_json(payload_path)
    spec = inside(base, payload["spec"])
    before = spec.read_bytes()
    out = base / "state" / "heal-review.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    cli = ROOT / "assets/playwright-runner/support/heal-cli.mjs"
    proc = subprocess.run(["node", str(cli), str(payload_path), str(out), str(base)],
                          check=False, capture_output=True, text=True)
    require(proc.returncode == 0 and out.is_file(), "Heal review failed", (proc.stderr or proc.stdout)[-500:])
    require(spec.read_bytes() == before, "Heal review rewrote the spec")
    result = read_json(out)
    require(result.get("applied") is False and result.get("spec_unchanged") is True, "Heal review must leave the spec unchanged")
    return result
