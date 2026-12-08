"""생성된 코드가 PR로 올릴 만한지 판정한다. LLM이 무엇을 쓰든 최종 판정은 여기서 한다."""
from __future__ import annotations

import re
from typing import Dict, List, Set, Tuple

from hclutil import blocks, code_parts, top_level_arguments, variable_refs

# 별도 리소스와 함께 쓰면 같은 대상을 두 곳에서 관리하게 되는 인라인 인자들.
# plan은 지금 당장 '변경 없음'이어도 나중에 서로 덮어쓰는 문제가 생긴다.
FORBIDDEN_ARGUMENTS: Dict[str, Set[str]] = {
    "aws_security_group": {"ingress", "egress"},
    "aws_iam_role": {"managed_policy_arns", "inline_policy"},
    "aws_s3_bucket": {
        "acl", "grant", "policy", "versioning", "server_side_encryption_configuration",
        "lifecycle_rule", "logging", "website", "cors_rule", "replication_configuration",
        "object_lock_configuration", "acceleration_status", "request_payer",
    },
    "aws_route_table": {"route"},
}

ALLOWED_ACTIONS = (["no-op"], ["read"])


def lint(hcl: str, expected_addresses: Set[str]) -> List[str]:
    problems: List[str] = []
    arguments = top_level_arguments(hcl)
    found = set(arguments)
    for address in sorted(expected_addresses - found):
        problems.append(f"{address}: resource 블록이 없음 (주소를 바꾸거나 지우면 안 됨)")
    for address in sorted(found - expected_addresses):
        problems.append(f"{address}: 가져오기 대상이 아닌 resource 블록이 추가됨")
    for address, keys in sorted(arguments.items()):
        tf_type = address.split(".", 1)[0]
        bad = keys & FORBIDDEN_ARGUMENTS.get(tf_type, set())
        if bad:
            problems.append(
                f"{address}: {', '.join(sorted(bad))} 인자는 별도 리소스와 중복 관리되므로 지워야 함")
    return problems


def check_plan(plan: dict, expected_addresses: Set[str]) -> List[str]:
    """terraform show -json 결과가 '전부 import, 나머지 변경 없음'인지 확인한다."""
    problems: List[str] = []
    importing: Set[str] = set()
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        address = rc.get("address", "?")
        if change.get("importing") is not None:
            importing.add(address)
        actions = change.get("actions") or []
        if actions not in ALLOWED_ACTIONS:
            problems.append(f"{address}: plan에 {'/'.join(actions)} 동작이 있음 (변경 없음이어야 함)")
    for address in sorted(expected_addresses - importing):
        problems.append(f"{address}: plan에 import가 없음")
    return problems


def summarize(plan: dict) -> Dict[str, int]:
    counts = {"import": 0, "add": 0, "change": 0, "destroy": 0}
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if change.get("importing") is not None:
            counts["import"] += 1
        if "create" in actions:
            counts["add"] += 1
        if "update" in actions:
            counts["change"] += 1
        if "delete" in actions:
            counts["destroy"] += 1
    return counts


# --- 모듈 모드 검사 ----------------------------------------------------------------

# Claude가 쓰는 리소스 파일에서 막는 것. 파일 읽기 함수와 다른 모듈·data·local 참조는
# 리소스 설정값(태그, 설명)을 통한 프롬프트 주입으로 레포 안 다른 값을 끌어오는 길이 될 수 있다.
FORBIDDEN_REFERENCE = re.compile(r"(?<![\w.])(module|data|local|path|terraform)\.")
FORBIDDEN_FUNCTION = re.compile(
    r"(?<![\w.])(file|fileexists|fileset|filebase64|filebase64sha256|filebase64sha512|filemd5|filesha1|"
    r"filesha256|filesha512|templatefile|pathexpand|abspath)\s*\(")
# lifecycle(ignore_changes 등)은 plan 차이를 가려서 '변경 없음' 검사를 무력하게 만들 수 있다.
FORBIDDEN_NESTED = {"provisioner", "connection", "lifecycle"}


def lint_module_file(hcl: str, expected_addresses: Set[str], allowed_vars: Set[str]) -> List[str]:
    """모듈 모드에서 Claude가 쓴 리소스 파일 검사. 주소는 모듈 안 주소 (aws_x.name)."""
    problems: List[str] = []
    for block in blocks(hcl):
        if block.kind != "resource":
            problems.append(f"`{block.kind}` 블록은 쓸 수 없음 (resource 블록만 허용)")
    problems += lint(hcl, expected_addresses)
    for address, keys in sorted(top_level_arguments(hcl).items()):
        bad = keys & FORBIDDEN_NESTED
        if bad:
            problems.append(f"{address}: {', '.join(sorted(bad))} 블록은 쓸 수 없음")
    code = code_parts(hcl)
    for var in sorted(variable_refs(hcl) - allowed_vars):
        problems.append(f"var.{var}: 넘겨준 변수 목록에 없는 변수 (쓸 수 있는 변수: "
                        f"{', '.join(f'var.{v}' for v in sorted(allowed_vars)) or '없음'})")
    for kind in sorted(set(FORBIDDEN_REFERENCE.findall(code))):
        problems.append(f"`{kind}.` 참조는 쓸 수 없음 (값은 변수나 같은 파일의 리소스로만 받음)")
    for func in sorted(set(FORBIDDEN_FUNCTION.findall(code))):
        problems.append(f"`{func}()` 함수는 쓸 수 없음")
    return problems


def _is_subsequence(old: List[str], new: List[str]) -> bool:
    it = iter(new)
    return all(any(line == candidate for candidate in it) for line in old)


def check_file_changes(before: Dict[str, str], after: Dict[str, str], allowed: Set[str]) -> List[str]:
    """허용한 파일만 바뀌었고, 기존 파일은 줄을 더하기만 했는지 본다. 경로는 루트 기준."""
    problems: List[str] = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if path not in allowed:
            problems.append(f"{path}: 바꾸면 안 되는 파일이 바뀜")
        elif new is None:
            problems.append(f"{path}: 기존 파일이 지워짐")
        elif old is not None and not _is_subsequence(old.splitlines(), new.splitlines()):
            problems.append(f"{path}: 기존 줄이 바뀌거나 지워짐 (줄을 더하기만 해야 함)")
    return problems


def pending_changes(plan: dict) -> Dict[str, Tuple[str, ...]]:
    """plan에서 변경 없음·읽기가 아닌 리소스. {주소: 동작}"""
    found: Dict[str, Tuple[str, ...]] = {}
    for rc in plan.get("resource_changes", []):
        actions = (rc.get("change") or {}).get("actions") or []
        if actions not in ALLOWED_ACTIONS:
            found[rc.get("address", "?")] = tuple(actions)
    return found


def check_plan_against_baseline(plan: dict, expected_addresses: Set[str],
                                baseline: dict) -> Tuple[List[str], List[str]]:
    """기존 루트 plan 검사. 코드를 넣기 전 plan(baseline)에 이미 있던 변경은 문제로 보지 않고 드리프트로 돌려준다.

    돌려주는 값: (문제, 기존 드리프트)
    """
    problems: List[str] = []
    drift: List[str] = []
    before = pending_changes(baseline)
    importing: Set[str] = set()
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        address = rc.get("address", "?")
        if change.get("importing") is not None:
            importing.add(address)
        actions = tuple(change.get("actions") or [])
        if list(actions) in ALLOWED_ACTIONS:
            continue
        if address not in expected_addresses and before.get(address) == actions:
            drift.append(f"{address}: {'/'.join(actions)}")
        else:
            problems.append(f"{address}: plan에 {'/'.join(actions)} 동작이 있음 (변경 없음이어야 함)")
    for address in sorted(expected_addresses - importing):
        problems.append(f"{address}: plan에 import가 없음")
    return problems, drift
