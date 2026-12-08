#!/usr/bin/env python3
"""콘솔 변경 이벤트 하나를 Terraform 코드로 바꾸고 plan으로 검증한다.

    python tools/console_to_code/codify.py --change change.json --out result.json

result.json의 status:
  ok           plan이 '전부 import, 변경 없음'이고 lint도 통과 → 일반 PR
  needs_human  자동으로 끝내지 못함 → draft PR로 사람에게 넘김
  manual       가져올 리소스를 하나도 확정하지 못함 → PR 없이 바꾼 사람에게 "직접 옮겨야 함" 알림
  skipped      처리할 리소스가 없음 (이미 코드로 관리 중이거나 새 리소스가 아님)
  failed       코드를 만들지 못함 → PR 없이 Slack으로만 알림

변경 이벤트의 events(HANDLERS에 없는 생성 이벤트)는 먼저 Claude로 타입과 import ID를 추론하고
resolve.py로 검증한 뒤, 임시 루트에서 import가 되는지 시험해 통과한 것만 리소스에 더한다.

코드를 넣는 곳:
  module    레포에 .console-to-code.toml이 있으면 기존 루트에, 그 레포의 모듈 폴더 형식대로 넣는다
  imported  설정이 없거나 모듈 모드로 못 하면 imported/<계정>/<범위>/ 루트에 파일 하나로 만든다

이 스크립트는 plan까지만 돌린다. apply는 머지 후 기존 파이프라인이 한다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cleanup as llm  # noqa: E402
import config  # noqa: E402
import hclutil  # noqa: E402
import placement  # noqa: E402
import resolve  # noqa: E402
import verify  # noqa: E402

MAX_ATTEMPTS = int(os.environ.get("CONSOLE_TO_CODE_MAX_ATTEMPTS", "3"))
INFER_ATTEMPTS = 3  # 타입·ID 추론: 처음 1회 + 검증 문제로 다시 묻기 2회
ROOT_PREFIX = os.environ.get("CONSOLE_TO_CODE_ROOT", "imported")
PLAN_ARGS = ["plan", "-input=false", "-lock=false", "-no-color", "-out=tfplan"]
EXCERPT_CHARS = 6000
SAMPLE_CHARS = 4000

BACKEND_TEMPLATE = """\
# console-to-code가 만든 루트 모듈. 콘솔에서 만든 리소스를 가져와 두는 곳입니다.
terraform {{
  required_version = ">= 1.5"

  backend "s3" {{
    bucket = {bucket}
    key    = {key}
    region = {state_region}
    {lock}
  }}

  required_providers {{
    aws = {{
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }}
  }}
}}

provider "aws" {{
  region              = {provider_region}
  allowed_account_ids = [{account}]
}}
"""


class Failed(Exception):
    """코드를 만들지 못한 경우. PR 없이 Slack으로만 알린다."""


@dataclass
class Candidate:
    hcl: str
    problems: List[str]
    source: str  # raw | llm
    notes: List[str] = field(default_factory=list)


def terraform(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0"}
    return subprocess.run(["terraform", *args], cwd=cwd, env=env, capture_output=True, text=True)


def tail(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def state_key(account: str, scope: str) -> str:
    return f"{ROOT_PREFIX}/{account}/{scope}/terraform.tfstate"


def ensure_root(root: Path, account: str, scope: str) -> None:
    """계정·범위마다 루트 모듈 하나. 처음이면 backend와 provider를 만든다."""
    if (root / "backend.tf").exists():
        return
    root.mkdir(parents=True, exist_ok=True)
    lock_table = os.environ.get("STATE_LOCK_TABLE")
    lock = f"dynamodb_table = {hclutil.hcl_string(lock_table)}" if lock_table else "use_lockfile = true"
    (root / "backend.tf").write_text(BACKEND_TEMPLATE.format(
        bucket=hclutil.hcl_string(os.environ["STATE_BUCKET"]),
        key=hclutil.hcl_string(state_key(account, scope)),
        state_region=hclutil.hcl_string(os.environ.get("STATE_BUCKET_REGION", "ap-northeast-2")),
        lock=lock,
        provider_region=hclutil.hcl_string("us-east-1" if scope == "global" else scope),
        account=hclutil.hcl_string(account),
    ))


def plan_problems(root: Path, expected: Set[str], proc: subprocess.CompletedProcess,
                  baseline: Optional[dict] = None) -> Tuple[List[str], Optional[dict]]:
    """plan 결과 검사. baseline(코드를 넣기 전 plan)이 있으면 거기 있던 변경은 문제로 보지 않는다."""
    if proc.returncode != 0:
        return [f"terraform plan 실패:\n{tail(proc.stderr or proc.stdout)}"], None
    shown = terraform(["show", "-json", "tfplan"], root)
    if shown.returncode != 0:
        return [f"terraform show 실패:\n{tail(shown.stderr)}"], None
    plan = json.loads(shown.stdout)
    if baseline is None:
        problems = verify.check_plan(plan, expected)
    else:
        problems = verify.check_plan_against_baseline(plan, expected, baseline)[0]
    if problems:
        human = terraform(["show", "-no-color", "tfplan"], root).stdout
        problems.append(f"plan 출력:\n{tail(human)}")
    return problems, plan


def evaluate(root: Path, gen_file: Path, expected: Set[str], hcl: str) -> Tuple[List[str], str]:
    gen_file.write_text(hcl.rstrip() + "\n")
    terraform(["fmt", gen_file.name], root)
    formatted = gen_file.read_text()
    problems = verify.lint(formatted, expected)
    problems += plan_problems(root, expected, terraform(PLAN_ARGS, root))[0]
    return problems, formatted


def locate_ids(wanted: Set[str]) -> Dict[str, List[Tuple[str, str, str]]]:
    """ID·ARN이 state 버킷의 어느 state, 어느 리소스에 있는지 찾는다. {id: [(state 키, 주소, 속성)]}

    버킷을 읽지 못하면 예외를 그대로 올린다.
    """
    bucket = os.environ.get("STATE_BUCKET")
    if not wanted:
        return {}
    if not bucket:
        raise RuntimeError("STATE_BUCKET 환경 변수가 없음")
    import boto3  # type: ignore

    found: Dict[str, List[Tuple[str, str, str]]] = {}
    s3 = boto3.client("s3", region_name=os.environ.get("STATE_BUCKET_REGION", "ap-northeast-2"))
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith(".tfstate"):
                continue
            state = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            for rid, hits in hclutil.locate(state, wanted).items():
                found.setdefault(rid, []).extend((key, address, attr) for address, attr in hits)
    return found


def lookup_references(hcl: str, account: str, scope: str) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """생성된 코드의 하드코딩 ID가 어느 state의 어떤 리소스인지 찾는다. 못 읽으면 빈 값."""
    wanted = hclutil.literal_ids(hcl)
    if not wanted or not os.environ.get("STATE_BUCKET"):
        return {}, {}
    try:
        located = locate_ids(wanted)
    except Exception as e:  # 참조 정보는 있으면 좋은 것. 없어도 진행한다.
        print(f"::warning::state 버킷을 읽지 못해 참조 정보 없이 진행합니다: {e}")
        return {}, {}
    same_root: Dict[str, str] = {}
    other_roots: Dict[str, List[str]] = {}
    own_key = state_key(account, scope)
    for rid, hits in located.items():
        for key, address, _ in hits:
            if key == own_key:
                same_root[address] = rid
            else:
                other_roots.setdefault(rid, []).append(f"{key}: {address}")
    return same_root, other_roots


def style_sample(repo_root: Path, root: Path, own_files: Set[str]) -> Optional[str]:
    configured = os.environ.get("CONSOLE_TO_CODE_STYLE_SAMPLE")
    candidates = [repo_root / configured] if configured else []
    candidates += [p for p in sorted(root.glob("*.tf")) if p.name not in own_files | {"backend.tf"}]
    for path in candidates:
        if path.is_file():
            return path.read_text()[:SAMPLE_CHARS]
    return None


def codify(change: dict, repo_root: Path, result: dict) -> None:
    result.setdefault("manual", [])
    result.setdefault("not_new", [])
    todo = [r for r in change["resources"] if not r.get("managed")]
    events = change.get("events") or []  # v1 변경 이벤트에는 없다
    if not todo and not events:
        result["status"] = "skipped"
        return

    account, scope, stem = change["account"], change["region"], change["change_id"]
    if not re.fullmatch(r"\d{12}", account) or not re.fullmatch(r"[a-z0-9-]+", scope):
        raise Failed(f"계정 또는 범위 값이 올바르지 않음: {account} / {scope}")
    if not re.fullmatch(r"chg-\d{8}-\d{6}-[0-9a-f]{6}", stem):
        raise Failed(f"change_id 형식이 올바르지 않음: {stem}")

    if events:
        todo += resolve_events(change, todo, repo_root, result)
    if not todo:
        result["status"] = "manual" if result["manual"] else "skipped"
        return

    # 설정 파일이 있으면 기존 루트에 모듈로 넣어 보고, 안 되면 imported/ 방식으로 만든다.
    try:
        cfg = config.load(repo_root)
    except config.ConfigError as e:
        cfg = None
        result["warnings"].append(f"{config.CONFIG_FILE}를 읽지 못해 imported/ 방식으로 만듦: {e}")
    if cfg:
        try:
            codify_module(change, todo, cfg, repo_root, result)
            return
        except Fallback as e:
            for key in ("root", "root_reason", "module", "file", "changed_files", "references", "drift"):
                result.pop(key, None)
            result.update(fallback_reason=e.reason, fallback_details=e.details, attempts=0)
            print(f"::notice::모듈 모드 대신 imported/ 방식으로 만듭니다: {e.reason}")
    codify_imported(change, todo, repo_root, result)


def resource_entry(address: str, import_id: str, todo: List[dict]) -> dict:
    """결과의 리소스 한 줄. Claude가 추론한 리소스면 근거 이벤트를 붙인다."""
    tf_type = address.split("[", 1)[0].split(".")[-2]
    entry = {"address": address, "import_id": import_id}
    source = next((r for r in todo if r["tf_type"] == tf_type and r["import_id"] == import_id), {})
    if source.get("inferred"):
        entry.update(inferred=True, event_name=source.get("event_name", ""))
    return entry


# --- HANDLERS 밖의 이벤트: 타입·import ID 추론 --------------------------------------

def _event_entry(ev: dict, reason: str) -> dict:
    return {"event_id": ev.get("eventID", ""), "event_name": ev.get("eventName", ""), "reason": reason}


def lookup_event(event_id: str, region: str) -> Optional[dict]:
    """eventID로 Event history에서 원본 이벤트를 찾는다. 없으면 None."""
    import boto3  # type: ignore

    client = boto3.client("cloudtrail", region_name=region)
    found = client.lookup_events(
        LookupAttributes=[{"AttributeKey": "EventId", "AttributeValue": event_id}], MaxResults=1).get("Events") or []
    return json.loads(found[0]["CloudTrailEvent"]) if found else None


def fill_events(events: List[dict], scope: str, result: dict) -> List[dict]:
    """크기 때문에 ID만 온 이벤트(truncated)는 Event history에서 원본을 찾아 채운다."""
    full: List[dict] = []
    for ev in events:
        if not ev.get("truncated"):
            full.append(ev)
            continue
        region = ev.get("awsRegion") or ("us-east-1" if scope == "global" else scope)
        try:
            record = lookup_event(ev["eventID"], region)
        except Exception as e:  # 권한·네트워크 문제. 이 이벤트만 사람에게 넘긴다.
            record = None
            result["warnings"].append(f"Event history 조회 실패 ({ev['eventID']}): {e}")
        if record:
            full.append(resolve.trim_event(record))
        else:
            result["manual"].append(_event_entry(ev, "이벤트가 커서 ID만 받았는데 Event history에서 원본을 찾지 못함"))
    return full


def find_lock_file(repo_root: Path) -> Optional[Path]:
    """provider 버전을 레포와 맞추려고 쓰는 lock 파일. 설정의 루트 → 레포 맨 위 순서로 찾는다."""
    try:
        cfg = config.load(repo_root)
    except config.ConfigError:
        cfg = None
    for directory in [repo_root / r.path for r in (cfg.roots if cfg else [])] + [repo_root]:
        if (directory / ".terraform.lock.hcl").is_file():
            return directory / ".terraform.lock.hcl"
    return None


def provider_types(root: Path) -> Set[str]:
    """aws provider의 리소스 타입 목록."""
    proc = terraform(["providers", "schema", "-json"], root)
    if proc.returncode != 0:
        raise Failed(f"terraform providers schema 실패:\n{tail(proc.stderr)}")
    for name, schema in (json.loads(proc.stdout).get("provider_schemas") or {}).items():
        if name.endswith("hashicorp/aws"):
            return set((schema.get("resource_schemas") or {}).keys())
    raise Failed("provider 스키마에 hashicorp/aws가 없음")


def probe_imports(root: Path, candidates: List[dict]) -> Dict[int, str]:
    """임시 루트에서 import와 generate-config-out을 시험한다. 실패한 후보의 순번 → 오류.

    generate-config-out은 import에 성공한 리소스의 코드만 쓰므로, 코드가 없는 주소가 실패한 것이다.
    """
    if not candidates:
        return {}
    taken: Set[str] = set()
    imports: Dict[str, str] = {}
    index: Dict[str, int] = {}
    for i, c in enumerate(candidates):
        address = f"{c['tf_type']}.{hclutil.tf_name(c['name_hint'], c['tf_type'], taken)}"
        imports[address], index[address] = c["import_id"], i
    import_file, out = root / "probe_imports.tf", root / "probe.tf"
    import_file.write_text(hclutil.import_blocks(imports.items()))
    out.unlink(missing_ok=True)
    try:
        proc = terraform([*PLAN_ARGS, f"-generate-config-out={out.name}"], root)
        generated = set(hclutil.resource_addresses(out.read_text())) if out.exists() else set()
    finally:
        for path in (import_file, out, root / "tfplan"):
            path.unlink(missing_ok=True)
    errors = resolve.import_errors(proc.stderr or proc.stdout, imports, generated)
    return {index[address]: error for address, error in errors.items()}


def _infer(context: str, by_id: Dict[str, dict], types: Set[str], account: str, known: Set[Tuple[str, str]],
           result: dict, attempts: int, previous: Optional[dict] = None,
           problems: Optional[List[str]] = None) -> Tuple[Optional[dict], Optional[resolve.Check]]:
    """Claude에 묻고 검증한다. 문제가 있으면 문제 목록을 주고 다시 묻는다. 답을 못 받으면 (None, None)."""
    answer, check = previous, None
    for _ in range(attempts):
        try:
            answer = llm.infer(context, answer if problems else None, problems)
        except llm.CleanupError as e:
            result["warnings"].append(f"타입·import ID 추론 실패: {e}")
            break
        check = resolve.validate(answer, by_id, types, account, known)
        if not check.problems:
            break
        problems = check.problem_text()
    return answer, check


def _settle(check: resolve.Check, events: Dict[str, dict], result: dict) -> List[dict]:
    """검증 결과를 나눈다: 새 리소스 아님 → not_new, 막는 타입·못 찾음 → manual. 통과한 후보를 돌려준다."""
    for s in check.skipped:
        result["not_new"].append(_event_entry(events[s["event_id"]], s["reason"]))
    for d in check.denied:
        result["manual"].append(_event_entry(
            events[d["event_id"]], f"`{d['tf_type']}`은(는) 비밀 값이 들어갈 수 있어 자동으로 옮기지 않음"))
    accepted = check.accepted[:resolve.MAX_RESOURCES]
    done = {c["event_id"] for c in accepted} | {s["event_id"] for s in check.skipped} \
        | {d["event_id"] for d in check.denied}
    for eid, ev in events.items():
        if eid not in done:
            reasons = [p for e, p in check.problems if e == eid] or check.problem_text() or ["답에 없음"]
            result["manual"].append(_event_entry(ev, f"타입·import ID를 확정하지 못함: {reasons[0]}"))
    return accepted


def _drop_managed(candidates: List[dict], events: Dict[str, dict], result: dict) -> List[dict]:
    """이미 어떤 state에 같은 타입·ID로 있는 후보는 뺀다 (지금은 드리프트를 다루지 않는다)."""
    try:
        located = locate_ids({c["import_id"] for c in candidates})
    except Exception as e:
        result["warnings"].append(f"state 버킷을 읽지 못해 이미 관리 중인지 확인하지 못함: {e}")
        return candidates
    keep = []
    for c in candidates:
        hits = [(key, address) for key, address, _ in located.get(c["import_id"], [])
                if address.split("[", 1)[0].split(".")[-2] == c["tf_type"]]
        if hits:
            result["not_new"].append(_event_entry(
                events[c["event_id"]], f"`{c['tf_type']}` {c['import_id']}: 이미 코드로 관리 중 ({hits[0][0]}: {hits[0][1]})"))
        else:
            keep.append(c)
    return keep


def resolve_events(change: dict, known: List[dict], repo_root: Path, result: dict) -> List[dict]:
    """events에서 가져올 리소스를 찾는다. 찾지 못한 이벤트는 result["manual"]에 남긴다."""
    account, scope = change["account"], change["region"]
    full = fill_events(change.get("events") or [], scope, result)
    if not full:
        return []
    if not llm.enabled():
        result["manual"] += [_event_entry(ev, "Claude를 쓸 수 없어 타입과 import ID를 추론하지 못함 "
                                              "(API 키 없음 또는 CONSOLE_TO_CODE_LLM=off)") for ev in full]
        return []

    by_id = {ev["eventID"]: ev for ev in full}
    known_keys = {(r["tf_type"], r["import_id"]) for r in known}
    context = resolve.build_context(account, scope, known, full)
    with tempfile.TemporaryDirectory(prefix="console-to-code-resolve-") as tmp:
        root = Path(tmp)
        (root / "main.tf").write_text(DRAFT_TEMPLATE.format(
            region=hclutil.hcl_string("us-east-1" if scope == "global" else scope),
            account=hclutil.hcl_string(account)))
        lock = find_lock_file(repo_root)
        if lock:
            shutil.copy(lock, root / ".terraform.lock.hcl")
        init = terraform(["init", "-input=false", "-no-color"], root)
        if init.returncode != 0:
            raise Failed(f"추론용 terraform init 실패:\n{tail(init.stderr)}")
        types = provider_types(root)

        # 1) 추론과 검증
        answer, check = _infer(context, by_id, types, account, known_keys, result, INFER_ATTEMPTS)
        if check is None:
            result["manual"] += [_event_entry(ev, "Claude가 타입과 import ID를 답하지 못함") for ev in full]
            return []
        candidates = _drop_managed(_settle(check, by_id, result), by_id, result)

        # 2) import 시험. 실패한 이벤트는 오류를 주고 한 번 더 묻는다.
        failures = probe_imports(root, candidates)
        if failures:
            failed = [candidates[i] for i in sorted(failures)]
            candidates = [c for i, c in enumerate(candidates) if i not in failures]
            problems = [f"{c['event_id']} {c['tf_type']} = {c['import_id']!r}: import 실패\n{failures[i]}"
                        for i, c in zip(sorted(failures), failed)]
            failed_events = {c["event_id"] for c in failed}
            tried = known_keys | {(c["tf_type"], c["import_id"]) for c in candidates + failed}
            _, retry = _infer(context, by_id, types, account, tried, result, 1, answer, problems)
            again = [c for c in (retry.accepted if retry else []) if c["event_id"] in failed_events]
            again = _drop_managed(again, by_id, result)
            errors = probe_imports(root, again)
            candidates += [c for i, c in enumerate(again) if i not in errors]
            resolved = {c["event_id"] for c in candidates}
            not_new = {s["event_id"] for s in (retry.skipped if retry else [])}
            for c, i in zip(failed, sorted(failures)):
                if c["event_id"] in resolved:
                    continue
                if c["event_id"] in not_new:
                    reason = next(s["reason"] for s in retry.skipped if s["event_id"] == c["event_id"])  # type: ignore
                    result["not_new"].append(_event_entry(by_id[c["event_id"]], reason))
                else:
                    first = failures[i].strip().splitlines()[0] if failures[i].strip() else "import 실패"
                    result["manual"].append(_event_entry(
                        by_id[c["event_id"]], f"`{c['tf_type']}` {c['import_id']} import 실패: {first}"))
                resolved.add(c["event_id"])

    return [{"tf_type": c["tf_type"], "import_id": c["import_id"], "arn": "", "name_hint": c["name_hint"],
             "managed": False, "inferred": True, "event_id": c["event_id"],
             "event_name": by_id[c["event_id"]].get("eventName", "")} for c in candidates]


def codify_imported(change: dict, todo: List[dict], repo_root: Path, result: dict) -> None:
    """imported/<계정>/<범위>/ 루트에 리소스를 파일 하나로 만든다."""
    account, scope, stem = change["account"], change["region"], change["change_id"]
    result["mode"] = "imported"
    root = repo_root / ROOT_PREFIX / account / scope
    ensure_root(root, account, scope)
    result["root"] = str(root.relative_to(repo_root))

    # 주소 정하기: name_hint로 이름을 짓고, 루트에 이미 있는 이름과 겹치지 않게 한다.
    taken = hclutil.existing_addresses(root)
    imports: Dict[str, str] = {}
    for r in todo:
        name = hclutil.tf_name(r.get("name_hint") or r["import_id"], r["tf_type"], taken)
        imports[f"{r['tf_type']}.{name}"] = r["import_id"]
    expected = set(imports)
    result["resources"] = [resource_entry(a, i, todo) for a, i in imports.items()]

    import_file = root / f"{stem}_imports.tf"
    gen_file = root / f"{stem}.tf"
    result["file"] = str(gen_file.relative_to(repo_root))
    import_file.write_text(hclutil.import_blocks(imports.items()))

    init = terraform(["init", "-input=false", "-no-color"], root)
    if init.returncode != 0:
        import_file.unlink()
        raise Failed(f"terraform init 실패:\n{tail(init.stderr)}")

    # 1) Terraform이 만든 원본 코드. 설정이 틀려도 파일은 써 준다.
    gen = terraform([*PLAN_ARGS, f"-generate-config-out={gen_file.name}"], root)
    if not gen_file.exists():
        import_file.unlink()
        raise Failed(f"generate-config-out이 코드를 만들지 못함:\n{tail(gen.stderr or gen.stdout)}")
    raw_hcl = gen_file.read_text()
    best = Candidate(raw_hcl, verify.lint(raw_hcl, expected) + plan_problems(root, expected, gen)[0], "raw")

    # 2) LLM 정리 → plan·lint 검증 → 문제를 돌려주며 재시도
    if llm.enabled():
        same_root, other_roots = lookup_references(raw_hcl, account, scope)
        context = llm.build_context(raw_hcl, imports, same_root, other_roots,
                                    style_sample(repo_root, root, {gen_file.name, import_file.name}))
        previous: Optional[str] = None
        problems = best.problems
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result["attempts"] = attempt
            try:
                out = llm.cleanup(context, previous, problems)
            except llm.CleanupError as e:
                result["warnings"].append(f"자동 정리 {attempt}회차 실패: {e}")
                break
            problems, hcl = evaluate(root, gen_file, expected, out["hcl"])
            candidate = Candidate(hcl, problems, "llm", out["notes"])
            if len(candidate.problems) <= len(best.problems):
                best = candidate
            if not problems:
                break
            previous = hcl
    else:
        result["warnings"].append("LLM 정리를 건너뜀 (API 키 없음 또는 CONSOLE_TO_CODE_LLM=off)")

    # 3) import 블록과 리소스를 한 파일로 합치고 최종 검증한다.
    import_file.unlink()
    gen_file.write_text(
        f"# console-to-code {stem} ({change['detected_at']})\n"
        "# 콘솔에서 만든 리소스를 가져옵니다. apply 후 import 블록은 지워도 되고 기록으로 둬도 됩니다.\n\n"
        + hclutil.import_blocks(imports.items()) + "\n" + best.hcl.strip() + "\n")
    terraform(["fmt", gen_file.name], root)
    problems = verify.lint(gen_file.read_text(), expected)
    plan_issues, plan = plan_problems(root, expected, terraform(PLAN_ARGS, root))
    problems += plan_issues
    (root / "tfplan").unlink(missing_ok=True)

    result.update(
        status="ok" if not problems else "needs_human",
        source=best.source,
        notes=best.notes,
        problems=problems,
        plan_summary=verify.summarize(plan) if plan else None,
    )


# --- 모듈 모드 ---------------------------------------------------------------------

class Fallback(Exception):
    """모듈 모드로 만들지 못한 경우. imported/ 방식으로 다시 만든다."""

    def __init__(self, reason: str, details: Optional[List[str]] = None):
        super().__init__(reason)
        self.reason = reason
        self.details = details or []


DRAFT_TEMPLATE = """\
terraform {{
  required_providers {{
    aws = {{
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }}
  }}
}}

provider "aws" {{
  region              = {region}
  allowed_account_ids = [{account}]
}}

"""

# AWS가 관리하는 정책 ARN 등. 어느 state에도 없는 게 정상이라 루트를 정할 때 보지 않는다.
AWS_MANAGED = re.compile(r"^arn:aws[a-z-]*:iam::aws:")


def make_draft(account: str, scope: str, imports: Dict[str, str],
               lock_file: Optional[Path]) -> Tuple[str, Dict[str, Tuple[str, str]]]:
    """레포 밖 임시 루트에서 generate-config-out으로 초안을 만든다.

    Terraform은 루트 모듈 리소스에 대해서만 코드를 만들어 주므로 모듈 주소로는 만들 수 없다.
    돌려주는 값: (초안 HCL, 이 변경 리소스의 ID·ARN → (주소, 속성))
    """
    with tempfile.TemporaryDirectory(prefix="console-to-code-draft-") as tmp:
        root = Path(tmp)
        (root / "main.tf").write_text(DRAFT_TEMPLATE.format(
            region=hclutil.hcl_string("us-east-1" if scope == "global" else scope),
            account=hclutil.hcl_string(account),
        ) + hclutil.import_blocks(imports.items()))
        if lock_file and lock_file.is_file():
            shutil.copy(lock_file, root / ".terraform.lock.hcl")
        init = terraform(["init", "-input=false", "-no-color"], root)
        if init.returncode != 0:
            raise Fallback("초안용 terraform init 실패", [tail(init.stderr)])
        gen = terraform([*PLAN_ARGS, "-generate-config-out=draft.tf"], root)
        draft = root / "draft.tf"
        if not draft.exists():
            raise Fallback("초안을 만들지 못함 (generate-config-out)", [tail(gen.stderr or gen.stdout)])
        raw = draft.read_text()

        # 이 변경 리소스 자신의 ID·ARN. 다른 리소스 참조로 보면 안 된다.
        # 초안은 계산 속성(arn 등)이 섞여 plan이 실패하는 일이 많아서 초안 코드와 import ID에서도 모은다.
        own: Dict[str, Tuple[str, str]] = {import_id: (address, "id") for address, import_id in imports.items()}
        for block in hclutil.blocks(raw):
            address = ".".join(block.labels)
            if block.kind == "resource" and address in imports:
                for attr, expr in block.attributes().items():
                    value = hclutil.unquote(expr) if attr in ("id", "arn") else None
                    if value:
                        own[value] = (address, attr)
        shown = terraform(["show", "-json", "tfplan"], root) if gen.returncode == 0 else None
        if shown is not None and shown.returncode == 0:
            for rc in json.loads(shown.stdout).get("resource_changes", []):
                after = (rc.get("change") or {}).get("after") or {}
                for attr in ("id", "arn"):
                    value = after.get(attr)
                    if isinstance(value, str) and value and rc.get("address") in imports:
                        own[value] = (rc["address"], attr)
        return raw, own


def module_samples(root_dir: Path, place: placement.Placement, repo_root: Path) -> List[Tuple[str, str]]:
    """스타일 참고용 기존 파일. 대상 폴더 → 이웃 모듈 폴더 순으로 리소스가 있는 파일 두 개까지."""
    samples: List[Tuple[str, str]] = []
    configured = os.environ.get("CONSOLE_TO_CODE_STYLE_SAMPLE")
    if configured and (repo_root / configured).is_file():
        samples.append((configured, (repo_root / configured).read_text()[:SAMPLE_CHARS]))
    dirs = ([] if place.new_module else [place.folder])
    dirs += [d for d in placement.local_module_dirs(root_dir) if d != place.folder]
    for directory in dirs:
        for path in sorted((root_dir / directory).glob("*.tf")):
            text = path.read_text()
            if len(samples) >= 2:
                return samples
            if any(b.kind == "resource" for b in hclutil.blocks(text)):
                samples.append((path.relative_to(root_dir).as_posix(), text[:SAMPLE_CHARS]))
    return samples


def codify_module(change: dict, todo: List[dict], cfg: config.Config, repo_root: Path, result: dict) -> None:
    """기존 루트에, 그 레포의 모듈 폴더 형식대로 넣는다. 못 하면 Fallback."""
    account, scope, stem = change["account"], change["region"], change["change_id"]
    candidates = cfg.candidates(account, scope)
    if not candidates:
        raise Fallback("이 계정·범위를 받는 루트가 설정에 없음")

    # 배치할 모듈 폴더 (한 변경 = 한 폴더)
    folders = {r["tf_type"]: cfg.module_dir(r["tf_type"]) for r in todo}
    unknown = sorted(t for t, f in folders.items() if f is None)
    if unknown:
        raise Fallback(f"module_dirs 규칙에 없는 리소스 타입: {', '.join(unknown)}")
    if len(set(folders.values())) > 1:
        raise Fallback(f"한 변경에 여러 모듈 폴더가 섞임 ({', '.join(sorted(set(map(str, folders.values()))))})")
    folder = str(next(iter(folders.values())))

    # 1) 초안
    taken: Set[str] = set()
    imports: Dict[str, str] = {}
    for r in todo:
        name = hclutil.tf_name(r.get("name_hint") or r["import_id"], r["tf_type"], taken)
        imports[f"{r['tf_type']}.{name}"] = r["import_id"]
    lock = next((repo_root / c.path / ".terraform.lock.hcl" for c in candidates
                 if (repo_root / c.path / ".terraform.lock.hcl").is_file()), None)
    raw, own = make_draft(account, scope, imports, lock)

    # 2) 대상 루트: 초안의 하드코딩 ID가 어느 state에 있는지 보고 정한다.
    ids = {i for i in hclutil.literal_ids(raw) if i not in own and not AWS_MANAGED.match(i)}
    try:
        located = locate_ids(ids)
    except Exception as e:
        raise Fallback(f"state 버킷을 읽지 못함: {e}")
    # 어느 state에도 없는 ARN(자기 하위 경로, AWS 소유 등)은 루트를 정하는 데 쓰지 않는다.
    # state에 없는 vpc-·subnet-·sg- 같은 ID는 코드 밖 인프라를 가리키므로 폴백 사유가 된다.
    root_cfg, why = config.choose_root(
        candidates, {rid: [key for key, _, _ in hits] for rid, hits in located.items()},
        {i for i in ids if not i.startswith("arn:")})
    if root_cfg is None:
        raise Fallback(why)
    root_dir = repo_root / root_cfg.path
    result.update(root=root_cfg.path, root_reason=why)

    # 3) 배치
    try:
        place = placement.place(root_dir, folder)
    except placement.PlacementError as e:
        raise Fallback(str(e))
    taken = set(place.taken)
    renames: Dict[str, str] = {}
    local_imports: Dict[str, str] = {}
    for address, import_id in imports.items():
        tf_type, name = address.split(".", 1)
        renames[address] = hclutil.tf_name(name, tf_type, taken)
        local_imports[f"{tf_type}.{renames[address]}"] = import_id
    raw = hclutil.rename_resources(raw, renames)
    own = {value: (f"{a.split('.', 1)[0]}.{renames[a]}", attr) for value, (a, attr) in own.items() if a in renames}
    expected = set(local_imports)
    full_expected = {f"{place.address_prefix}.{a}" for a in expected}
    main_name = renames[min(imports, key=lambda a: (len(a.split(".", 1)[0]), a))]
    file_name, i = main_name, 2
    while (root_dir / folder / f"{file_name}.tf").exists():
        file_name, i = f"{main_name}_{i}", i + 1
    resource_file = f"{folder}/{file_name}.tf"
    import_file = f"imports_{stem}.tf"
    if (root_dir / import_file).exists():
        raise Fallback(f"{import_file} 파일이 이미 있음")

    # 4) 기준 plan: 코드를 넣기 전 이 루트의 plan. 원래 있던 드리프트와 봇의 변경을 구분하는 데 쓴다.
    plan_args = [*PLAN_ARGS, *(f"-var-file={v}" for v in root_cfg.var_files)]
    before = placement.snapshot(root_dir)
    try:
        init = terraform(["init", "-input=false", "-no-color"], root_dir)
        if init.returncode != 0:
            raise Fallback("대상 루트 terraform init 실패", [tail(init.stderr)])
        base = terraform(plan_args, root_dir)
        shown = terraform(["show", "-json", "tfplan"], root_dir) if base.returncode == 0 else None
        if shown is None or shown.returncode != 0:
            raise Fallback("기준 plan 실패 (이 루트를 CI에서 plan할 수 없음)",
                           [tail(base.stderr or base.stdout if shown is None else shown.stderr)])
        baseline = json.loads(shown.stdout)
        _codify_module_files(change, todo, root_cfg, root_dir, place, raw, own, located, ids, local_imports,
                             expected, full_expected, resource_file, import_file, plan_args, baseline,
                             before, repo_root, result)
    except BaseException:
        placement.restore(root_dir, before)
        raise
    finally:
        (root_dir / "tfplan").unlink(missing_ok=True)


def _codify_module_files(change: dict, todo: List[dict], root_cfg: config.Root, root_dir: Path,
                         place: placement.Placement, raw: str, own: Dict[str, Tuple[str, str]],
                         located: Dict[str, List[Tuple[str, str, str]]], ids: Set[str],
                         local_imports: Dict[str, str], expected: Set[str], full_expected: Set[str],
                         resource_file: str, import_file: str, plan_args: List[str], baseline: dict,
                         before: Dict[str, str], repo_root: Path, result: dict) -> None:
    stem = change["change_id"]

    # 5) 참조 경로: 대상 루트 state의 리소스 → 루트에서 쓸 식 → 대상 모듈 변수
    dirs = placement.module_dirs(root_dir)
    refs: List[placement.Reference] = []
    keep: Dict[str, str] = {}
    for rid in sorted(ids):
        hits = located.get(rid, [])
        mine = [(address, attr) for key, address, attr in hits if key == root_cfg.state_key]
        if mine:
            ref = placement.resolve(root_dir, place, rid, mine[0][0], mine[0][1], dirs)
            if ref.replacement or ref.expression:
                refs.append(ref)
            else:
                keep[rid] = f"{root_cfg.state_key}: {mine[0][0]} ({ref.reason})"
        elif hits:
            keep[rid] = ", ".join(f"{key}: {address}" for key, address, _ in hits)
        else:
            keep[rid] = "Terraform state에 없음 (코드로 관리하지 않는 리소스)"
    prefix_var = root_cfg.prefix_var
    placement.name_variables(refs, place, {prefix_var} if prefix_var else set())

    prefix: Optional[Tuple[str, str]] = None
    if prefix_var and (prefix_var not in place.existing_vars or place.passed.get(prefix_var) == f"var.{prefix_var}"):
        value = placement.root_variable_value(root_dir, prefix_var, root_cfg.var_files)
        if value:
            prefix = (prefix_var, value)

    sources: Dict[str, str] = {}      # 새로 넘길 수 있는 변수 → 루트 식
    described: Dict[str, str] = {}    # Claude에게 보여 줄 변수 설명
    for ref in refs:
        if ref.var and ref.expression:
            sources[ref.var] = ref.expression
            described[ref.var] = f"{ref.literal} ({ref.state_address})"
    if prefix:
        sources.setdefault(prefix[0], f"var.{prefix[0]}")
        described[prefix[0]] = f"name prefix, value {json.dumps(prefix[1])}"
    for var in sorted(place.existing_vars):
        described.setdefault(var, "existing variable of this module")
    allowed = set(described)

    replacements = {ref.literal: str(ref.replacement) for ref in refs if ref.replacement}
    for value, (address, attr) in own.items():
        if f'"{value}"' in raw or f"{value}/" in raw:
            replacements[value] = f"{address}.{attr} (except inside {address} itself)"
    context = llm.build_module_context(
        raw, resource_file, place.module_name, local_imports, described, prefix, replacements, keep,
        module_samples(root_dir, place, repo_root))

    rel = lambda p: (PurePosixPath(root_cfg.path) / p).as_posix()  # noqa: E731
    header = f"# console-to-code {stem}: 콘솔에서 만든 리소스 ({change['detected_at']})\n\n"
    imports = [(f"{place.address_prefix}.{a}", i) for a, i in sorted(local_imports.items())]
    state = {"initialized": not place.new_module, "changed": []}

    def evaluate(hcl: str) -> Tuple[List[str], str, Optional[dict]]:
        placement.restore(root_dir, before)
        used = hclutil.variable_refs(hcl)
        variables = {v: sources[v] for v in sorted(used) if v in sources and v not in place.existing_vars}
        outputs: List[placement.NewOutput] = []
        for ref in refs:
            for out in ref.new_outputs if ref.var in variables else []:
                if all((o.directory, o.name) != (out.directory, out.name) for o in outputs):
                    outputs.append(out)
        changed = placement.write_files(place, resource_file, hcl, variables, outputs, imports, import_file, header)
        state["changed"] = changed
        if not state["initialized"]:
            init = terraform(["init", "-input=false", "-no-color"], root_dir)
            if init.returncode != 0:
                return [f"terraform init 실패:\n{tail(init.stderr)}"], hcl, None
            state["initialized"] = True
        terraform(["fmt", resource_file], root_dir)
        formatted = (root_dir / resource_file).read_text()
        formatted = formatted[len(header):] if formatted.startswith(header) else formatted
        problems = verify.lint_module_file(formatted, expected, allowed)
        problems += verify.check_file_changes(before, placement.snapshot(root_dir), set(changed))
        plan_issues, plan = plan_problems(root_dir, full_expected, terraform(plan_args, root_dir), baseline)
        return problems + plan_issues, formatted, plan

    problems, hcl, plan = evaluate(raw)
    best = Candidate(hcl, problems, "raw")
    best_plan, last = plan, best
    if llm.enabled():
        previous: Optional[str] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result["attempts"] = attempt
            try:
                out = llm.cleanup(context, previous, problems, mode="module")
            except llm.CleanupError as e:
                result["warnings"].append(f"모듈 모드 자동 정리 {attempt}회차 실패: {e}")
                break
            problems, hcl, plan = evaluate(out["hcl"])
            last = Candidate(hcl, problems, "llm", out["notes"])
            if len(last.problems) <= len(best.problems):
                best, best_plan = last, plan
            if not problems:
                break
            previous = hcl
    else:
        result["warnings"].append("LLM 정리를 건너뜀 (API 키 없음 또는 CONSOLE_TO_CODE_LLM=off)")

    if best.problems:
        raise Fallback("모듈 모드로 검증을 통과하지 못함", best.problems)
    if best is not last:  # 디스크에 있는 파일을 통과한 후보로 되돌린다
        problems, _, best_plan = evaluate(best.hcl)
        if problems:
            raise Fallback("모듈 모드로 검증을 통과하지 못함", problems)

    drift = verify.check_plan_against_baseline(best_plan or {}, full_expected, baseline)[1]
    result.update(
        mode="module",
        status="ok",
        source=best.source,
        notes=best.notes,
        problems=[],
        module=place.module_name,
        file=rel(resource_file),
        changed_files=[rel(p) for p in state["changed"]],
        resources=[resource_entry(a, i, todo) for a, i in imports],
        references=[{"literal": r.literal, "expression": r.expression or r.inner, "variable": r.var}
                    for r in refs if r.var in hclutil.variable_refs(best.hcl) or r.inner],
        drift=drift,
        plan_summary=verify.summarize(best_plan) if best_plan else None,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--change", required=True, help="계약 형식의 변경 이벤트 JSON 파일")
    parser.add_argument("--out", required=True, help="결과를 쓸 JSON 파일")
    parser.add_argument("--repo-root", default=".", help="인프라 레포 루트")
    args = parser.parse_args(argv)

    change = json.loads(Path(args.change).read_text())
    result: dict = {"change_id": change.get("change_id"), "status": "failed", "resources": [],
                    "notes": [], "problems": [], "warnings": [], "attempts": 0, "manual": [], "not_new": []}
    try:
        codify(change, Path(args.repo_root).resolve(), result)
    except Failed as e:
        result["status"] = "failed"
        result["problems"].append(str(e))
    except Exception as e:
        result["status"] = "failed"
        result["problems"].append(f"예상하지 못한 오류: {e!r}")
        raise
    finally:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({k: result.get(k) for k in ("change_id", "status", "attempts")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
