"""Reconcile a batch's frozen assertion contract with its execution receipts."""
from urllib.parse import urljoin, urlsplit

from .common import UiaError, read_json
from .secrets import scrub_text


def remote_requirements(spec, pages):
    targets = (pages or {}).get('targets', {})
    return {a['id']: targets.get(a['checks'][0]['target'], {}).get('resource', {})
            for a in spec.get('assertions', []) if is_remote(a)}


def is_remote(assertion):
    return bool(assertion.get('checks')) and all(check.get('op') == 'remote_file' for check in assertion['checks'])


def remote_matches(receipt, assertion, resource, public_url):
    from .remote_checks import timestamp
    try:
        stamp = timestamp(receipt['saved_at'])
        expected_url = urljoin(public_url, resource['path'])
        parsed = urlsplit(expected_url)
        if not (stamp and parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username
                and not parsed.password and not parsed.query and receipt['url'] == expected_url
                and receipt['method'] == 'GET' and receipt['expected'] == assertion['excel']
                and receipt.get('max_latency_seconds') == resource.get('max_latency_seconds')):
            return False
        expected = [check['value'] for check in assertion['checks']]
        actual = receipt['conditions']
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        for condition, wanted in zip(actual, expected):
            # Only value can be resolved from a runtime fixture by deferPublic.
            if isinstance(wanted.get('value'), str) and wanted['value'].startswith('$fixture.'):
                if not isinstance(condition, dict) or not isinstance(condition.get('value'), (str, int, list, dict)):
                    return False
                wanted = {**wanted, 'value': condition['value']}
            if condition != wanted:
                return False
        return True
    except (KeyError, TypeError, ValueError, UiaError):
        return False


def read_remote(path):
    if not path.is_file():
        return []
    try:
        return read_json(path)
    except (OSError, ValueError):
        return None


def proof_evidence(assertion, receipts, cfg):
    """Check explicitly declared evidence without changing the business verdict."""
    requirements = assertion.get('proof')
    if not requirements:
        return None
    captured = receipts[0].get('proof_observations', []) if len(receipts) == 1 else []
    if not isinstance(captured, list):
        captured = []
    result = []
    for requirement in requirements:
        matches = [row for row in captured if isinstance(row, dict) and row.get('id') == requirement['id']]
        row = matches[0] if len(matches) == 1 else {}
        value = row.get('value')
        value_valid = type(value) in (str, int, float, bool) and (not isinstance(value, str) or bool(value.strip()))
        valid_source = row.get('source') == requirement['source']
        expected = requirement.get('equals')
        valid_value = 'equals' not in requirement or (type(value) is type(expected) and value == expected)
        if len(matches) != 1:
            status = '重复' if matches else '未记录'
        elif not value_valid:
            status = '观察值无效'
        elif not valid_source:
            status = '来源不符'
        elif not valid_value:
            status = '观察值不符'
        else:
            status = '已记录'
        result.append({'id': requirement['id'], 'label': scrub_text(requirement['label'], cfg),
                       'expected_source': scrub_text(requirement['source'], cfg), 'status': status,
                       'source': scrub_text(row.get('source', ''), cfg)[:200],
                       'value': scrub_text(value, cfg)[:200] if isinstance(value, str) else value})
    return result


def reconcile(binding, local_rows, remote_rows, public_url, cfg):
    """Produce a reportable row per spec assertion, plus any receipt discrepancies."""
    spec = binding['spec']
    assertions = spec.get('assertions', [])
    methods = binding.get('assertion_methods', {})
    rows, problems = [], []
    local_ids = {a['id'] for a in assertions if not is_remote(a)}
    remote_ids = {a['id'] for a in assertions if is_remote(a)}

    def by_id(receipts, field, allowed, label):
        indexed = {}
        if not isinstance(receipts, list):
            problems.append(f'{label}回执格式错误')
            return indexed
        for item in receipts:
            key = item.get(field) if isinstance(item, dict) else None
            if not isinstance(key, str) or key not in allowed:
                ident = key if isinstance(key, str) and len(key) <= 24 and key.isascii() and key.isalnum() else '未知编号'
                problems.append(f'{label}回执编号不符 {ident}')
                continue
            indexed.setdefault(key, []).append(item)
        return indexed

    local = by_id(local_rows, 'id', local_ids, '本地')
    remote = by_id(remote_rows, 'assertion_id', remote_ids, '远程')
    for assertion in assertions:
        aid = assertion['id']
        deferred = is_remote(assertion)
        matches = (remote if deferred else local).get(aid, [])
        status, observations = 'not_run', []
        if len(matches) != 1:
            problems.append(f'{aid} 回执{"重复" if matches else "缺失"}')
            if matches:
                status = 'invalid'
        elif deferred:
            resource = binding.get('remote_resources', {}).get(aid, {})
            if remote_matches(matches[0], assertion, resource, public_url):
                status = 'remote_pending'
            else:
                status = 'invalid'
                problems.append(f'{aid} 远程请求与规格不符')
        else:
            observed = matches[0].get('observations', [])
            if isinstance(observed, list):
                observations = [scrub_text(v, cfg)[:200] if isinstance(v, str) else v for v in observed[:8]
                                if type(v) in (str, int, float, bool) and (not isinstance(v, str) or v.strip())]
            passed = matches[0].get('passed')
            status = 'passed' if passed is True else 'failed' if passed is False else 'invalid'
            if passed is not True:
                problems.append(f'{aid} 无通过回执')
            elif aid in methods and not observations:
                problems.append(f'{aid} 缺少关键观察值')
        checks = [{'target': scrub_text(check.get('target', ''), cfg), 'operation': check['op'],
                   **({'expected': scrub_text(check['value'], cfg)[:240]} if 'value' in check else {})}
                  for check in assertion.get('checks', [])]
        origin = next((m.get('expectation_origin') for m in methods.get(aid, []) if m.get('expectation_origin')), None)
        proof = proof_evidence(assertion, matches, cfg) if not deferred else None
        rows.append({'id': aid, 'original_expectation': scrub_text(assertion['excel'], cfg), 'spec_checks': checks,
                     **({'expectation_origin': origin} if origin else {}),
                     **({'proof': proof} if proof is not None else {}),
                     'reviewed_methods': methods.get(aid, []),
                     **({'execution_answers': [{**entry, 'answer': scrub_text(entry['answer'], cfg)} for entry in answers]}
                        if (answers := binding.get('execution_answers', {}).get(aid)) else {}), 'status': status, 'observations': observations})
    return rows, problems
