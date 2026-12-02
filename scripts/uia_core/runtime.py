from __future__ import annotations

import os
import re
import signal
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .checks import case_errors
from .common import (RESULTS, atomic_write, digest, elapsed, event, file_hash, inside,
                     now, read_json, read_yaml, redact, require, reset_case)
from .workflow import case_version, code_files, fixture_blocked, question, refresh
from .profiles import network_fingerprint


def process_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5
        code = wintypes.DWORD()
        try:
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


def heartbeat_path(base):
    return Path(base) / "heartbeat.json"


def read_heartbeat(base):
    path = heartbeat_path(base)
    if not path.is_file():
        return None
    try:
        return read_json(path)
    except (OSError, ValueError):
        return None


def write_heartbeat(base, batch, running):
    completed = []
    report = inside(base, batch["directory"]) / "case-results.json"
    if report.is_file():
        try:
            payload = read_json(report)
            completed = [{"case_id": row.get("case_id"), "result": row.get("result")}
                         for row in payload.get("cases", []) if isinstance(row, dict)]
        except (OSError, ValueError):
            completed = []
    body = {"batch_id": batch["id"], "updated_at": now(), "running": running,
            "case_ids": list(batch.get("case_ids") or []), "completed": completed}
    atomic_write(heartbeat_path(base), body)
    atomic_write(inside(base, batch["directory"]) / "heartbeat.json", body)
    return body


def grep_tag_pattern(case_id):
    """Escape Playwright's title tag while retaining its accepted hyphen syntax."""
    return re.escape('[' + case_id + ']').replace('\\-', '-')


def batch_running(base, batch):
    """Heartbeat is the source of truth. A missing PID does not mean the batch died."""
    if not batch:
        return False
    beat = read_heartbeat(base)
    if beat and beat.get("batch_id") == batch.get("id"):
        try:
            age = elapsed(beat.get("updated_at"))
        except (TypeError, ValueError):
            age = None
        if age is not None and beat.get("running") is True and age < 180:
            return True
        if age is not None and beat.get("running") is False and age < 30:
            return True
    if elapsed(batch.get("started_at") or now()) < 20 and process_alive(batch.get("owner_pid")):
        return True
    return False


def ensure_stopped(base, batch):
    require(batch, "No active batch")
    require(not batch_running(base, batch), "The batch heartbeat is fresh; use wait instead of recovering")
    receipt = inside(base, batch["directory"]) / "process.json"
    if receipt.is_file():
        require(not process_alive(read_json(receipt).get("pid")), "The Playwright process is still running")


def case_needs_public(base, case):
    registration = case.get("registration") or {}
    if case.get("case_spec"):
        from .common import read_yaml
        spec = read_yaml(inside(base, case['case_spec']))
        if any(s.get('verb') == 'defer_public' for s in spec.get('steps', [])):
            return False
        if 'public_frontend' in spec.get('required_env', []):
            return True
    if registration.get("needs_public"):
        return True
    script = registration.get("script")
    if not script:
        return False
    try:
        body = inside(base, script).read_text(encoding="utf-8")
    except OSError:
        return False
    return "waitForPublic(" in body


def preflight(base, m, evidence):
    require(not m.get("active_batch"), "An execution batch is still active")
    cfg = m["config"]
    proof_path = inside(base, evidence)
    require(proof_path.is_file(), "Save real browser preflight evidence inside the run")
    proof = read_json(proof_path)
    targets = cfg.get("targets", {})
    errors = []
    if cfg.get("environment"):
        observed_environment = proof.get("environment", {})
        if (observed_environment.get("environment") != cfg["environment"]["id"] or
                observed_environment.get("entry_url") != cfg["environment"]["entry_url"] or
                observed_environment.get("verified") is not True or
                observed_environment.get("network_fingerprint") != network_fingerprint(cfg)):
            errors.append("Selected environment and network were not verified")
        if cfg["environment"]["id"] == "gray" and "ld-gray" not in observed_environment.get("x_via", "").lower():
            errors.append("Gray response marker is missing")
    if not targets:
        errors.append("Target URLs missing")
    public_error = None
    for name, url in targets.items():
        observed = proof.get("targets", {}).get(name, {})
        if urlsplit(url).hostname.endswith(".invalid"):
            errors.append("Replace the example target: " + name)
        if name == "public":
            reachable = observed.get("url") == url and observed.get("reachable") is True and observed.get("target_visible") is True
            if not reachable:
                public_error = redact(str(observed.get("error") or "public frontend unreachable"), cfg)[:300]
            continue
        if observed.get("url") != url or observed.get("reachable") is not True or observed.get("target_visible") is not True:
            errors.append("Target not verified in the current browser: " + name)
        if observed.get("authenticated") is not True:
            errors.append("Authenticated target access not verified: " + name)
    for name in cfg.get("auth", {}).get("secret_env", []):
        if not os.environ.get(name):
            errors.append("Required environment variable missing: " + name)
    auth = cfg.get("auth", {}).get("storage_state")
    if auth and not Path(auth).is_file():
        errors.append("Storage state reference missing")
    status = "blocked" if errors else "passed"
    public_ok = bool(targets.get("public")) and not public_error
    m["preflight"] = {"status": status, "checked_at": now(), "config_hash": m["config_hash"],
                      "auth_sha256": file_hash(auth) if auth else None,
                      "proxy_sha256": network_fingerprint(cfg),
                      "evidence": evidence, "sha256": file_hash(proof_path), "errors": errors,
                      "capabilities": {"public_frontend": public_ok, "public_error": public_error}}
    if status == "passed" and not public_ok and targets.get("public"):
        affected = [cid for cid, c in m["cases"].items()
                    if c["work_status"] != "finished" and case_needs_public(base, c)]
        if affected:
            question(m, "environment", "public-frontend",
                     "Public front end is unreachable. Only cases that read the public site are waiting. " + (public_error or ""),
                     affected, attempted=[public_error or "public frontend unreachable"], reopen=True)
    if errors:
        affected = [cid for cid, c in m["cases"].items() if c["work_status"] != "finished" and c["stage"] in {"discovery", "execution", "repair"}]
        question(m, "environment", "preflight", "Restore the listed environment prerequisites, then repeat browser preflight.",
                 affected, attempted=errors, reopen=True)
    event(m, "preflight", status=status)
    return m["preflight"]


def verified_knowledge_uses(base, batch, cid, successful_steps):
    """Identify retrieved targets reached by successful, instrumented spec steps."""
    directory = inside(base, batch['directory'])
    case_file = directory / 'snapshot/cases.json'
    knowledge_file = directory / 'snapshot/knowledge-match.json'
    if not (case_file.is_file() and knowledge_file.is_file() and
            file_hash(case_file) == batch.get('cases_snapshot_sha256') and
            file_hash(knowledge_file) == batch.get('knowledge_snapshot_sha256')):
        return []
    spec = (read_json(case_file).get(cid) or {}).get('spec') or {}
    selected = (read_json(knowledge_file).get('matched') or {}).get(cid) or {}
    hits = []
    for step in spec.get('steps', []):
        target = step.get('target')
        if step.get('id') not in successful_steps or not isinstance(target, str):
            continue
        for item_id in (target, 'target.' + target, 'page.' + target, 'entry.' + target):
            if item_id in selected:
                hit = {'id': item_id, 'step': step['id'], 'batch_id': batch['id'],
                       'evidence': batch['report'],
                       'cases_snapshot': str(case_file.relative_to(base)),
                       'cases_snapshot_sha256': batch['cases_snapshot_sha256'],
                       'knowledge_snapshot': str(knowledge_file.relative_to(base)),
                       'knowledge_snapshot_sha256': batch['knowledge_snapshot_sha256']}
                if hit not in hits:
                    hits.append(hit)
    return hits


def require_rerunnable(m, case, base=None):
    from .workflow import question_requires_human_answer
    cid = case['case_id']
    attempts = case.get('attempts', [])
    if case.get('result') == 'business_failure' and base is not None:
        from .metrics import assertion_signature
        from .specs import spec_path
        from .common import read_yaml
        attempt = attempts[-1] if attempts else {}
        batch = next((row for row in m.get('batches', []) if row['id'] == attempt.get('batch_id')), {})
        require(case.get('work_status') == 'finished' and attempt.get('executed') and
                attempt.get('result') == 'business_failure' and attempt.get('cleanup_verified') and
                batch.get('directory') and case.get('case_spec'), 'Rerun requires a verified prior failure', cid)
        snapshot = inside(base, batch['directory']) / 'snapshot'
        old_cases = snapshot / 'cases.json'
        current_script = inside(base, case['registration']['script'])
        relative_script = current_script.relative_to((base / 'runner').resolve()).as_posix()
        versions_file = snapshot / 'versions.json'
        prior_script = inside(snapshot / 'files', relative_script)
        versions = read_json(versions_file) if versions_file.is_file() else {}
        if batch.get('isolated_execution'):
            recorded_signature = versions.get('assertion_signatures', {}).get(cid)
            signature = assertion_signature(current_script)
            unchanged = (versions_file.is_file() and file_hash(versions_file) == batch.get('versions_snapshot_sha256') and
                         file_hash(current_script) == versions.get('files', {}).get(relative_script) and
                         (digest(signature) if isinstance(recorded_signature, str) else signature) == recorded_signature)
        else:
            unchanged = (prior_script.is_file() and
                         file_hash(prior_script) == versions.get('files', {}).get(relative_script) and
                         assertion_signature(prior_script) == assertion_signature(current_script))
        require(old_cases.is_file() and file_hash(old_cases) == batch.get('cases_snapshot_sha256') and
                read_json(old_cases).get(cid, {}).get('spec') == read_yaml(spec_path(base, case)) and unchanged,
                'Business failure rerun requires unchanged spec and assertions', cid)
    else:
        require(case.get('result') == 'passed' and case.get('work_status') == 'finished' and
                any(row.get('result') == 'passed' and row.get('executed') for row in attempts),
                'Rerun requires a finished passed case with execution evidence', cid)
    blocked = any(q.get('status') in {'open', 'deferred'} and cid in q.get('case_ids', []) and
                  question_requires_human_answer(q) for q in m.get('questions', {}).values())
    blocked |= any(cid in row.get('cases', []) for row in (m.get('human_review') or {}).get('pending', []))
    require(not blocked and not case.get('checklist_wait') and not case.get('review_wait'), 'Case awaits review', cid)


def begin_batch(base, m, case_ids, headed=False, rerun=False):
    from .workflow import historical_intent_run
    require(not historical_intent_run(base, m), '历史 Intent 运行仅供查看，请使用原始项目版本复跑')
    require(not m.get("active_batch"), "Recover the active batch before starting another")
    if m.get('runner_layout') == 'isolated.v1':
        from .workflow import scaffold
        scaffold(base)
    require(not m.get('initial_review_required') or m.get('human_review'), '请先提交 HTML 审核答复')
    refresh(base, m)
    if any(source.get('kind') for source in m.get('sources', [])):
        require(not m.get('source_update_required'), '文字请求已变更，请先使用 go --request 重新导入')
    require(case_ids and len(case_ids) == len(set(case_ids)), "Select distinct case IDs")
    require(len(case_ids) <= m["config"]["execution"]["batch_size"], "Selected batch exceeds configured batch size")
    pre = m.get("preflight")
    require(pre and pre["status"] == "passed" and pre["config_hash"] == m["config_hash"], "Run browser preflight first")
    require(file_hash(inside(base, pre["evidence"])) == pre["sha256"], "Preflight evidence changed")
    auth = m["config"].get("auth", {}).get("storage_state")
    require(pre.get("auth_sha256") == (file_hash(auth) if auth else None), "Login state changed; repeat preflight")
    require(all(os.environ.get(name) for name in m["config"].get("auth", {}).get("secret_env", [])),
            "Required secret environment variables are missing")
    cli = base / "runner/node_modules/@playwright/test/cli.js"
    require(cli.is_file(), "Install runner dependencies with npm ci before execution")
    require(all(cid in m["cases"] for cid in case_ids), "Unknown selected case ID")
    selected = [m["cases"][cid] for cid in case_ids]
    from .remote_checks import hold_path
    hold_file = hold_path(m)
    if hold_file.is_file():
        hold = read_json(hold_file)
        if hold.get('run_id') != m['run_id']:
            require(not any((c.get('registration') or {}).get('fixture', {}).get('mutates') for c in selected),
                    'Another run holds environment data for remote verification; only read-only cases may run')
    caps = (m.get("preflight") or {}).get("capabilities") or {}
    for c in selected:
        review = m.get('human_review') or {}
        require(not any(c['case_id'] in row['cases'] for row in review.get('pending', [])),
                '审核仍有待处理项', c['case_id'])
        require(c.get('registration'), '用例尚未注册执行脚本', c['case_id'])
        require(Path(c["registration"]["script"]).name != "seed.spec.ts", "Exploration seed cannot run as a case")
        from .workflow import unbound_review_ids
        required = {row['id'] for row in review.get('decisions', [])
                    if c['case_id'] in row.get('cases', []) and row.get('status') in {'confirmed', 'edited'}}
        if required:
            require(not unbound_review_ids(m, c, base), '审核答复尚未完整落实到用例规格', c['case_id'])
            from .specs import spec_path
            from .checks import review_binding_errors
            spec_file = spec_path(base, c)
            require(spec_file.is_file() and not review_binding_errors(base, c, spec_file),
                    '审核绑定的规格或用例来源已变化', c['case_id'])
        if rerun:
            require_rerunnable(m, c, base)
        else:
            require(c["work_status"] == "runnable", "Case is not runnable", c["case_id"])
        require(not fixture_blocked(m, c), "Fixture requires verified recovery", c["case_id"])
        if caps.get("public_frontend") is False and case_needs_public(base, c):
            require(False, "This case reads the public site, which is unreachable",
                    {"case_id": c["case_id"], "error": caps.get("public_error")})
        errors, _ = case_errors(base, c, m["config"], execution=True)
        require(not errors, "Execution gate failed", {"case_id": c["case_id"], "errors": errors})
    # Runtime bindings are a projection of the manifest, not a second mutable truth.
    from .bindings import case_bindings
    from .assertion_evidence import is_remote, remote_requirements
    bindings = case_bindings(base, m)
    from .review_page import current_execution_answers
    for c in selected:
        selected_binding = bindings[c['case_id']]
        answers = current_execution_answers(m, c, selected_binding.get('spec'))
        if answers:
            selected_binding['execution_answers'] = answers
    remote_cases = [cid for cid in case_ids if any(is_remote(a) for a in (bindings[cid].get('spec') or {}).get('assertions', []))]
    if remote_cases:
        from .specs import catalogs
        pages = catalogs(base)[2]
        for cid in remote_cases:
            bindings[cid]['remote_resources'] = remote_requirements(bindings[cid]['spec'], pages)
    cases_file = base / "state/cases.json"
    atomic_write(cases_file, bindings)
    knowledge_source = base / "runner/knowledge/llms-txt.json"
    knowledge_overlay = base / "state/knowledge/llms-txt.json"
    if knowledge_source.is_file() and not knowledge_overlay.is_file():
        knowledge_overlay.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copyfile(knowledge_source, knowledge_overlay)
    if m["config"]["execution"]["workers"] > 1:
        require(all(c["isolated"] and c["registration"].get("isolation_evidence") and
                    inside(base, c["registration"]["isolation_evidence"]).is_file() for c in selected),
                "Parallel execution requires per-case isolation evidence")
    batch_id = uuid.uuid4().hex
    directory = base / "batches" / batch_id
    directory.mkdir(parents=True)
    versions, snapshot = {}, {}
    for c in selected:
        version = case_version(base, m, c)
        if c.get("version") != version:
            reset_case(c, "execution_version_changed", "execution")
        c.update(version=version, work_status="running")
        if rerun:
            c.update(stage='execution', result=None)
        versions[c["case_id"]] = version
        for name, sha in code_files(base, c["registration"]).items():
            snapshot[name] = sha
    # Capture the exact source files for this attempt, not just pointers to mutable files.
    import shutil
    for name in snapshot:
        dest = directory / "snapshot/files" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(inside(base / "runner", name), dest)
        require(file_hash(dest) == snapshot[name], "Dependency changed while capturing batch snapshot", name)
    isolated = m.get('runner_layout') == 'isolated.v1'
    signatures = {}
    if isolated:
        from .metrics import assertion_signature
        signatures = {c['case_id']: digest(assertion_signature(inside(base, c['registration']['script']))) for c in selected}
        from .workflow import link_runner_modules
        link_runner_modules(base / 'runner/node_modules', directory / 'snapshot/files/node_modules')
    atomic_write(directory / "snapshot/versions.json", {"versions": versions, "files": snapshot,
                                                         **({'assertion_signatures': signatures} if isolated else {})})
    atomic_write(directory / "snapshot/cases.json", {cid: bindings[cid] for cid in case_ids})
    knowledge_file = base / (m.get('knowledge_match') or {}).get('file', 'knowledge-match.json')
    knowledge_snapshot = directory / 'snapshot/knowledge-match.json'
    if knowledge_file.is_file():
        selected_knowledge = read_json(knowledge_file)
        atomic_write(knowledge_snapshot, {'matched': {cid: selected_knowledge.get('matched', {}).get(cid, {})
                                                     for cid in case_ids}, 'features': {cid: selected_knowledge.get('features', {}).get(cid, []) for cid in case_ids}})
    # Freeze catalogs actually read by the navigation helper, even when a test did
    # not list them as static imports. Future shared writebacks cannot change a batch.
    knowledge_snapshot_dir = directory / 'snapshot/knowledge'
    knowledge_snapshot_dir.mkdir(parents=True, exist_ok=True)
    for filename in ('page-map.yaml', 'entries.yaml'):
        source = base / 'runner/knowledge' / filename
        if source.is_file():
            source_hash = file_hash(source)
            shutil.copyfile(source, knowledge_snapshot_dir / filename)
            require(file_hash(knowledge_snapshot_dir / filename) == source_hash,
                    'Knowledge changed while capturing batch snapshot', filename)
    overlay = base / 'state/page-map-overlay.yaml'
    if overlay.is_file():
        shutil.copyfile(overlay, directory / 'page-map-overlay.yaml')
    entries_overlay = base / 'state/entries-overlay.yaml'
    if entries_overlay.is_file():
        shutil.copyfile(entries_overlay, directory / 'entries-overlay.yaml')
    knowledge_files = [directory / 'snapshot/knowledge/page-map.yaml', directory / 'snapshot/knowledge/entries.yaml',
                       directory / 'page-map-overlay.yaml', directory / 'entries-overlay.yaml']
    atomic_write(directory / 'snapshot/knowledge-hashes.json',
                 {str(path.relative_to(directory)): file_hash(path) for path in knowledge_files if path.is_file()})
    import copy
    snapshot_config = copy.deepcopy(m["config"])
    if snapshot_config.get("network", {}).get("mode") == "pac":
        from .profiles import runtime_root
        pac_source = snapshot_config["network"].get("pac_file") or runtime_root() / "network/gray.pac"
        shutil.copyfile(pac_source, directory / "active.pac")
        snapshot_config["network"]["pac_file"] = str((directory / "active.pac").resolve())
    atomic_write(directory / "config.json", snapshot_config)
    # Playwright compiles file and title filters with the unicode flag, which rejects escaped hyphens.
    pattern = lambda value: re.escape(value).replace("\\-", "-")
    escaped = "|".join(grep_tag_pattern(cid) for cid in case_ids)
    selected_scripts = sorted({str(inside(base, c["registration"]["script"]).relative_to((base / "runner").resolve())).replace("\\", "/") for c in selected})
    # Title grep cannot be anchored: Playwright joins the file suite title in front of the case title.
    command = ["node", str(cli), "test"] + [pattern(name) + "$" for name in selected_scripts] + ["--grep", "(?:" + escaped + ")\\s"]
    if headed:
        command.append('--headed')
    batch = {"id": batch_id, "case_ids": case_ids, "versions": versions,
             "scripts": {c['case_id']: c['registration']['script'] for c in selected},
             "owner_pid": os.getpid(),
             "started_at": now(), "directory": str(directory.relative_to(base)),
             "report": str((directory / "case-results.json").relative_to(base)), "command": command,
             "assertion_evidence_version": 1,
             "headed": bool(headed), "rerun": bool(rerun)}
    batch['cases_snapshot_sha256'] = file_hash(directory / 'snapshot/cases.json')
    if isolated:
        batch['isolated_execution'] = True
        batch['versions_snapshot_sha256'] = file_hash(directory / 'snapshot/versions.json')
    if knowledge_snapshot.is_file():
        batch['knowledge_snapshot_sha256'] = file_hash(knowledge_snapshot)
    m["active_batch"] = batch
    event(m, "batch_started", batch_id=batch_id, case_ids=case_ids)
    return batch


def execute_process(base, batch, cfg):
    import threading
    directory = inside(base, batch["directory"])
    working_runner = base / 'runner'
    if batch.get('isolated_execution'):
        versions_file = directory / 'snapshot/versions.json'
        require(versions_file.is_file() and file_hash(versions_file) == batch.get('versions_snapshot_sha256'),
                'Batch version record changed before execution')
        working_runner = directory / 'snapshot/files'
        for name, sha in read_json(versions_file).get('files', {}).items():
            file = inside(working_runner, name)
            require(working_runner.resolve() in file.parents and file.is_file() and file_hash(file) == sha,
                    'Batch file changed before execution', name)
    cases_file = directory / "snapshot/cases.json"
    knowledge_overlay = Path(base) / "state/knowledge/llms-txt.json"
    env = dict(os.environ, UIA_BATCH_ID=batch["id"], UIA_CONFIG=str(directory / "config.json"),
               UIA_CASES_FILE=str(cases_file), UIA_STATE_DIR=str(base / "state/fixture-snapshots"),
               UIA_BATCH_FILES_DIR=str(directory / "snapshot/files"),
               UIA_KNOWLEDGE_FILE=str(knowledge_overlay),
               UIA_RESULTS_DIR=str(directory), UIA_CONTAMINATION_DIR=str(base / "state/contaminated"))
    if (directory / 'snapshot/knowledge/page-map.yaml').is_file():
        env['UIA_KNOWLEDGE_DIR'] = str(directory / 'snapshot/knowledge')
    else:
        env.pop('UIA_KNOWLEDGE_DIR', None)
    if (directory / 'page-map-overlay.yaml').is_file():
        env['UIA_PAGE_MAP_OVERLAY'] = str(directory / 'page-map-overlay.yaml')
    else:
        env.pop('UIA_PAGE_MAP_OVERLAY', None)
    if (directory / 'entries-overlay.yaml').is_file():
        env['UIA_ENTRIES_OVERLAY'] = str(directory / 'entries-overlay.yaml')
    else:
        env.pop('UIA_ENTRIES_OVERLAY', None)
    stop = threading.Event()

    def pump():
        write_heartbeat(base, batch, True)
        while not stop.wait(5):
            write_heartbeat(base, batch, True)

    writer = threading.Thread(target=pump, name="uia-heartbeat", daemon=True)
    writer.start()
    try:
        with (directory / "process.log").open("w", encoding="utf-8") as log:
            os.chmod(directory / "process.log", 0o600)
            proc = subprocess.Popen(batch["command"], cwd=str(working_runner), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, start_new_session=os.name != "nt")
            atomic_write(directory / "process.json", {"pid": proc.pid, "batch_id": batch["id"], "started_at": now()})
            try:
                for line in proc.stdout:
                    log.write(redact(line, cfg))
                    log.flush()
                return proc.wait()
            except BaseException:
                if os.name == "nt":
                    proc.terminate()
                else:
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                raise
            finally:
                if proc.stdout:
                    proc.stdout.close()
    finally:
        stop.set()
        writer.join(timeout=1)
        write_heartbeat(base, batch, False)


def consume_batch(base, m, exit_code=None):
    batch = m.get("active_batch")
    require(batch, "No active execution batch")
    report_path = inside(base, batch["report"])
    from .secrets import drop_unsafe_artifacts
    drop_unsafe_artifacts(report_path.parent)
    require(report_path.is_file(), "Reporter output missing; recover with --abandon and saved evidence")
    report = read_json(report_path)
    require(report.get("schema_version") == "uia-batch-results.v1" and report.get("batch_id") == batch["id"],
            "Reporter output is not from this batch")
    require(report.get("complete") is True, "Reporter is still writing a partial batch; wait or abandon after interruption")
    rows = report.get("cases", [])
    ids = [r.get("case_id") for r in rows]
    require(len(ids) == len(set(ids)) and set(ids) <= set(batch["case_ids"]),
            "Unexpected or duplicate case results; inspect test titles and recover the batch")
    by_id = {r["case_id"]: r for r in rows}
    frozen = None
    if batch.get('assertion_evidence_version') == 1:
        snapshot = report_path.parent / 'snapshot/cases.json'
        if file_hash(snapshot) == batch.get('cases_snapshot_sha256') and snapshot.is_file():
            try:
                read = read_json(snapshot)
                if isinstance(read, dict):
                    frozen = read
            except (OSError, ValueError):
                pass
    from .assertion_evidence import read_remote, reconcile
    for cid in batch["case_ids"]:
        c = m["cases"][cid]
        row = by_id.get(cid, {"result": "interrupted", "errors": ["No test result emitted"], "lifecycle": {}})
        lifecycle = row.get("lifecycle", {})
        result = row.get("result")
        require(result in RESULTS, "Unknown reporter result")
        clean = lifecycle.get("cleanup_verified") is True
        cleanup_pending = lifecycle.get("cleanup_pending") is True and (base / batch["directory"] / ("remote-" + cid + ".json")).is_file()
        prepared = lifecycle.get("setup_verified") is True
        current_version = case_version(base, m, c)
        version = batch["versions"][cid]
        if current_version != version:
            result = "interrupted"
            row.setdefault("errors", []).append("Source/dependency changed during execution")
        if result == "passed" and (not prepared or not (clean or cleanup_pending) or lifecycle.get("batch_id") != batch["id"] or row.get("retry") != 0):
            result = "automation_failure"
        details, gaps = None, []
        if batch.get('assertion_evidence_version') == 1 and (c.get('registration') or {}).get('case_spec'):
            binding = (frozen or {}).get(cid, {})
            if binding.get('spec'):
                remote_file = report_path.parent / ('remote-' + cid + '.json')
                details, gaps = reconcile(binding, row.get('assertions', []), read_remote(remote_file),
                                          m['config'].get('targets', {}).get('public', ''), m['config'])
            else:
                gaps = ['批次用例规格快照缺失或已变化']
            if result == 'passed' and gaps:
                result = 'automation_failure'
                row.setdefault('errors', []).append('验证不完整：' + '；'.join(gaps))
                row['failure_stage'] = 'assertion_evidence'
        from .failures import judge_result
        result, failure_class = judge_result(result, row.get("errors") or [])
        attempt = {"batch_id": batch["id"], "at": now(), "version": version, "result": result,
                   "failure_class": failure_class,
                   "script": batch.get("scripts", {}).get(cid),
                   "evidence": batch["report"], "evidence_sha256": file_hash(report_path),
                   "executed": cid in by_id and row.get("playwright_status") not in {"skipped", None},
                   "setup_verified": prepared, "cleanup_verified": clean, "cleanup_pending": cleanup_pending,
                   "data_disposition": lifecycle.get('data_disposition') if lifecycle.get('data_disposition') in
                   {'retained', 'deleted', 'restored', 'unchanged'} else None,
                   "setup_started": row.get("setup_started", False),
                   "preparation_ms": lifecycle.get("preparation_ms"),
                   "preparation_steps_ms": row.get("preparation_steps_ms"),
                   "duration_ms": row.get("duration_ms", 0), "errors": row.get("errors", []),
                   "attachments": row.get("attachments", []),
                   "assertions": row.get("assertions", []), "failure_stage": row.get("failure_stage")}
        if details is not None:
            attempt['assertion_evidence'] = details
        if row.get('failure_stage') == 'assertion_evidence':
            attempt['assertion_evidence_errors'] = gaps
        attempt["successful_steps"] = [str(step) for step in row.get("successful_steps", [])
                                       if isinstance(step, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", step)]
        if isinstance(row.get('failed_step'), str) and re.fullmatch(r'[A-Za-z0-9_.-]+', row['failed_step']):
            attempt['failed_step'] = row['failed_step']
        if result == 'passed' and attempt['executed']:
            attempt['verified_knowledge_uses'] = verified_knowledge_uses(base, batch, cid, attempt['successful_steps'])
        if row.get("read_back"):
            attempt["read_back"] = row["read_back"]
        if row.get("saves"):
            attempt["saves"] = row["saves"]
        if result == "passed" and c.get("repair_baseline_script"):
            attempt["repair_baseline_script"] = c["repair_baseline_script"]
            attempt["repair_script"] = c.get("registration", {}).get("script")
        shot = next((a.get('path') for a in row.get('attachments', []) if a.get('name') == 'uia-redacted-dialog'), None)
        if shot:
            from .secrets import unsafe_artifact
            shot_path = inside(base, shot)
            if shot_path.is_file() and not unsafe_artifact(shot_path):
                attempt['redacted_screenshot'] = str(shot_path.relative_to(base))
        prior = c["attempts"][-1] if c["attempts"] else None
        c["attempts"].append(attempt)
        if batch.get('isolated_execution') and result == 'automation_failure':
            # Keep a single repair baseline until this case has been repaired.
            import shutil
            relative_script = Path(batch['scripts'][cid]).relative_to('runner')
            recorded = report_path.parent / 'snapshot/files' / relative_script
            if recorded.is_file():
                target = base / 'state/repair-baselines' / (cid + '.spec.ts')
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(recorded, target)
                c['repair_baseline_script'] = target.relative_to(base).as_posix()
        if attempt["executed"] and not m.get("first_result_at"):
            m["first_result_at"] = now()
        c["result"] = result
        if failure_class:
            c["failure_class"] = failure_class
        else:
            c.pop("failure_class", None)
        if result == "save_not_persisted":
            c["classification"] = {"reason": "保存未生效（后台读回不一致）", "suspected_product_defect": True, "at": now()}
        if result == "passed" and (cleanup_pending or details and any(a['status'] == 'remote_pending' for a in details)):
            c.update(result="remote_pending", pass_streak=0, stability="not_run", stage="remote", work_status="remote_pending")
        elif result == "passed":
            need = int(m["config"]["execution"]["stability_passes"])
            if c.get("preserve_delivery"):
                c["pass_streak"] = max(c.get("pass_streak", 0), c.get("delivery_pass_streak", 0)) + 1
                c.pop("preserve_delivery", None)
                c.pop("delivery_pass_streak", None)
                c.pop("repair_baseline_script", None)
            else:
                c["pass_streak"] = (c["pass_streak"] + 1 if prior and prior["version"] == version and prior["result"] == "passed" else 1)
            stable = c["pass_streak"] >= need
            c.update(stability="stable" if stable else "candidate", work_status="finished" if stable else "runnable",
                     stage="feedback" if stable else "execution")
            if not m.get("first_pass_at"):
                m["first_pass_at"] = now()
        else:
            if prior and prior.get("result") == "passed" and c.get("pass_streak", 0):
                c["delivery_pass_streak"] = c["pass_streak"]
            c.update(pass_streak=0, stability="unstable", work_status="finished", stage="finished")
            if result in {"environment_blocked", "product_confirmation"}:
                c["work_status"] = "waiting_human"
                question(m, "environment" if result == "environment_blocked" else "product", cid,
                         "Resolve the execution blocker using the saved evidence, then resume this case.", [cid],
                         attempted=row.get("errors", []), reopen=True)
                c["stage"] = "execution"
            elif result == "automation_failure" and clean and c["repair_rounds"] < m["config"]["execution"]["repair_rounds"]:
                c.update(work_status="pending", stage="repair")
        # A failed attempt can still hold a baseline for restoration. Block its
        # fixture, while retaining the lease for the existing restore command.
        if not clean and (not cleanup_pending or result != 'passed') and c["registration"]["fixture"]["mutates"] and (row.get("setup_started") or cid not in by_id):
            contaminated = c["fixture_ids"] or ["case:" + cid]
            for fid in contaminated:
                m["contaminated_fixtures"][fid] = {"batch_id": batch["id"], "evidence": batch["report"]}
            affected = [other["case_id"] for other in m["cases"].values()
                        if set(other["fixture_ids"] or ["case:" + other["case_id"]]) & set(contaminated)]
            for other_id in affected:
                other = m["cases"][other_id]
                if other["result"] is None:
                    other.update(stage="execution", work_status="waiting_human")
            question(m, "environment", "fixture:" + ",".join(contaminated),
                     "Restore and verify the affected fixtures before resuming dependent cases.", affected,
                     attempted=["cleanup verification failed"], reopen=True)
    batch.update(finished_at=now(), exit_code=exit_code, report_sha256=file_hash(report_path))
    m["batches"].append(batch)
    m["active_batch"] = None
    m["delivery"] = {}
    event(m, "batch_finished", batch_id=batch["id"])
    absorbed = None
    from .remote_checks import collect
    for cid in batch["case_ids"]:
        collect(base, m, batch, cid, m["cases"][cid]["attempts"][-1])
    if any(m["cases"][cid]["result"] == "passed" for cid in batch["case_ids"]):
        from .workflow import absorb_locators
        absorbed = absorb_locators(base, m)
    if batch.get('isolated_execution'):
        # The manifest and result must be committed before temporary files disappear.
        batch['runtime_files_disposable'] = True
    return {"batch_id": batch["id"], "results": {cid: m["cases"][cid]["result"] for cid in batch["case_ids"]},
            "locators": absorbed, "next": "next"}


def abandon_batch(base, m, evidence):
    batch = m.get("active_batch")
    require(batch and inside(base, evidence).is_file(), "Recovery needs an active batch and saved interruption evidence")
    for cid in batch["case_ids"]:
        c = m["cases"][cid]
        c.update(pass_streak=0, stability="unstable", work_status="pending", stage="discovery", result=None)
        c["attempts"].append({"batch_id": batch["id"], "at": now(), "version": batch["versions"][cid],
                              "result": "interrupted", "executed": False, "cleanup_verified": False,
                              "evidence": evidence, "evidence_sha256": file_hash(inside(base, evidence))})
        if c["registration"]["fixture"]["mutates"]:
            for fid in c["fixture_ids"] or ["case:" + cid]:
                m["contaminated_fixtures"][fid] = {"batch_id": batch["id"], "evidence": evidence}
            affected = [other["case_id"] for other in m["cases"].values()
                        if set(other["fixture_ids"] or ["case:" + other["case_id"]]) &
                           set(c["fixture_ids"] or ["case:" + cid])]
            question(m, "environment", "interrupted-fixture:" + cid,
                     "Verify that the interrupted process has stopped; restore and verify its owned data.",
                     affected, attempted=["batch interrupted before cleanup was confirmed"], reopen=True)
    batch.update(finished_at=now(), abandoned=True, evidence=evidence)
    m["batches"].append(batch)
    m["active_batch"] = None
    event(m, "batch_abandoned", batch_id=batch["id"])
    return {"batch_id": batch["id"], "next": "next", "cleanup_verification_required": True}


def repair(base, m, cid, evidence, new_cycle=False):
    c = m["cases"][cid]
    latest = c.get("attempts", [])[-1] if c.get("attempts") else None
    reclassified = c.get("result") == "automation_failure" and c.get("classification", {}).get("evidence")
    require(latest and (latest["result"] == "automation_failure" or reclassified and
            inside(base, c["classification"]["evidence"]).is_file()), "Only automation failures enter repair")
    require(c["attempts"][-1].get("cleanup_verified") or c["attempts"][-1].get("setup_started", True) is False or c.get("cleanup_recovery", {}).get("batch_id") == c["attempts"][-1]["batch_id"],
            "Restore the fixture before a repair rerun")
    require(inside(base, evidence).is_file(), "Repair needs a saved diagnosis")
    if new_cycle:
        require(c.get('result') == 'automation_failure', 'Only an automation failure may start a new cycle')
        require(m['config']['execution']['repair_rounds'] > 0, 'Repair cycles are disabled')
        from .workflow import fixture_blocked
        require(not fixture_blocked(m, c), "Fixture requires verified recovery")
        proof = read_json(inside(base, evidence))
        require(isinstance(proof, dict), "New cycle diagnosis must be a JSON object")
        require(proof.get('case_id') == cid and proof.get('batch_id') == latest.get('batch_id'), "Diagnosis must identify this case and its latest failed batch")
        for field in ('observation', 'change'):
            require(isinstance(proof.get(field), str) and proof[field].strip(), "Diagnosis requires " + field)
        references = proof.get('evidence')
        require(isinstance(references, list) and references, "Diagnosis requires evidence references")
        for reference in references:
            require(isinstance(reference, str) and inside(base, reference).is_file(), "Diagnosis evidence is missing")
        evidence_hash = file_hash(inside(base, evidence))
        cycles = c.setdefault('repair_cycles', [])
        require(not any(row.get('evidence_sha256') == evidence_hash for row in cycles), "Diagnosis has already started a repair cycle")
        reference_hashes = {ref: file_hash(inside(base, ref)) for ref in references}
        previous_hashes = {value for row in cycles for value in (row.get('evidence_refs') or {}).values()}
        require(not previous_hashes or any(value not in previous_hashes for value in reference_hashes.values()),
                'New cycle requires new supporting evidence')

        if not cycles:
            cycles.append({'cycle': 1, 'rounds': c['repair_rounds'], 'legacy': True})
        else:
            cycles[-1]['rounds'] = c['repair_rounds']
        cycles.append({'cycle': len(cycles) + 1, 'rounds': 0, 'started_at': now(),
                       'evidence': evidence, 'evidence_sha256': evidence_hash, 'evidence_refs': reference_hashes, 'batch_id': latest['batch_id']})
        c['repair_rounds'] = 0
    require(c["repair_rounds"] < m["config"]["execution"]["repair_rounds"], "Repair budget exhausted")
    registration = c.get("registration") or {}
    if registration.get("script"):
        script = Path(registration["script"])
        try:
            relative = script.relative_to("runner")
        except ValueError:
            relative = script
        previous = next((b for b in reversed(m.get("batches", []))
                         if b.get("id") == c["attempts"][-1].get("batch_id")), None)
        if previous:
            snapshot = inside(base, previous["directory"]) / "snapshot/files" / relative
            if snapshot.is_file():
                c["repair_baseline_script"] = str(snapshot.relative_to(base))
    c["repair_rounds"] += 1
    if c.get("repair_cycles"):
        c["repair_cycles"][-1]["rounds"] = c["repair_rounds"]
    c.update(stage="discovery", work_status="pending", pass_streak=0, result=None, stability="unstable")
    event(m, "repair_started", case_id=cid, round=c["repair_rounds"], evidence=evidence)
    return {"case_id": cid, "repair_round": c["repair_rounds"], "next": "generate_and_register"}


def wait_for_batch(run_id, stale_seconds=180):
    """Block until the active batch finishes. Progress comes from heartbeat.json, never from PIDs."""
    import sys
    import time
    from .common import load_run, summary
    announced = None
    started = time.monotonic()
    while True:
        _path, manifest = load_run(run_id)
        base = _path.parent
        active = manifest.get("active_batch")
        beat = read_heartbeat(base)
        if not active:
            print("heartbeat idle", file=sys.stderr, flush=True)
            return {"status": "idle", "summary": summary(manifest), "heartbeat": beat}
        age = None
        if beat and beat.get("batch_id") == active.get("id") and beat.get("updated_at"):
            try:
                age = elapsed(beat["updated_at"])
            except (TypeError, ValueError):
                age = None
        completed = (beat or {}).get("completed") or []
        signature = (len(completed), completed[-1].get("case_id") if completed else None)
        if signature != announced:
            announced = signature
            last = (str(completed[-1].get("case_id")) + " " + str(completed[-1].get("result"))) if completed else "starting"
            age_text = "n/a" if age is None else str(int(age)) + "s"
            print("heartbeat batch={0} completed={1}/{2} last={3} age={4}".format(
                str(active.get("id"))[:8], len(completed), len(active.get("case_ids") or []), last, age_text),
                file=sys.stderr, flush=True)
        if beat and beat.get("batch_id") == active.get("id") and beat.get("running") is False:
            if age is not None and age < 60:
                time.sleep(2)
                continue
            require(False, "Batch heartbeat says it stopped, but the run is still active. Inspect heartbeat.json before recover")
        fresh = age is not None and age < stale_seconds
        starting = beat is None and elapsed(active.get("started_at") or now()) < stale_seconds
        if not fresh and not starting:
            require(False, "Batch heartbeat is stale. Do not infer death from a missing PID; inspect heartbeat.json")
        if time.monotonic() - started > 6 * 60 * 60:
            require(False, "wait exceeded 6 hours")
        time.sleep(5)
