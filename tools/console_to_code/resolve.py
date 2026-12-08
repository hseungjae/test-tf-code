"""HANDLERS에 없는 생성 이벤트에서 Terraform 타입과 import ID를 찾는다.

Claude가 추론하고(cleanup.infer), 이 파일의 코드가 검증한다. 통과한 것만 import로 넘어가고,
그 뒤에는 다른 리소스와 똑같이 import·plan으로 다시 확인된다.

검증이 막는 것:
- 지어낸 타입: provider 스키마에 있는 타입만 받는다.
- 이 변경과 상관없는 기존 리소스를 끌어오는 것: import ID를 이루는 값이 모두 그 이벤트 안에 있어야 한다.
  이벤트의 이름·태그·설명은 콘솔을 쓴 사람이 정한 값이라 프롬프트 주입이 섞일 수 있다.
- 다른 계정의 리소스, 비밀 값을 담는 타입, 폭주(한 묶음 30개 초과).
"""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

MAX_RESOURCES = 30
MAX_STRING = 512
MAX_LIST = 50
DROP_KEYS = {"requestid", "clienttoken", "clientrequesttoken"}
EVENT_KEYS = ("eventID", "eventTime", "eventSource", "eventName", "awsRegion",
              "requestParameters", "responseElements")

# 비밀 값이나 그 흔적이 PR에 들어갈 수 있는 타입. 자동으로 옮기지 않고 "직접 옮겨야 함"으로 남긴다.
DENIED_TYPES = {
    "aws_secretsmanager_secret_version",
    "aws_ssm_parameter",
    "aws_iam_access_key",
    "aws_iam_user_login_profile",
    "aws_iam_service_specific_credential",
    "aws_lightsail_key_pair",
}

ARN_IN_ID = re.compile(r"arn:aws[a-z-]*:[^,|\s]*")
PIECE_SEPARATORS = re.compile(r"[/:,|_\s]+")

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "resources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "tf_type": {"type": "string"},
                    "import_id": {"type": "string"},
                    "name_hint": {"type": "string"},
                },
                "required": ["event_id", "tf_type", "import_id", "name_hint"],
                "additionalProperties": False,
            },
        },
        "skipped": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"event_id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["event_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["resources", "skipped"],
    "additionalProperties": False,
}


def _trim(obj, depth: int = 0):
    if depth > 12:
        return "…"
    if isinstance(obj, dict):
        return {k: _trim(v, depth + 1) for k, v in obj.items() if str(k).lower() not in DROP_KEYS}
    if isinstance(obj, list):
        items = [_trim(v, depth + 1) for v in obj[:MAX_LIST]]
        return items + ([f"…({len(obj) - MAX_LIST}개 생략)"] if len(obj) > MAX_LIST else [])
    if isinstance(obj, str) and len(obj) > MAX_STRING:
        return obj[:MAX_STRING] + "…(잘림)"
    return obj


def trim_event(record: dict) -> dict:
    """Event history에서 다시 찾은 원본을 감지기가 보낸 것과 같은 모양으로 다듬는다."""
    return {k: _trim(record.get(k)) for k in EVENT_KEYS if k in record}


def build_context(account: str, scope: str, known: List[dict], events: List[dict]) -> str:
    """매 시도마다 똑같이 보내는 부분. 재시도 때 프롬프트 캐시가 맞도록 순서를 고정한다."""
    region = "us-east-1 (global service)" if scope == "global" else scope
    lines = ["## Change", f"- Account: {account}", f"- Provider region: {region}", "",
             "## Resources already identified (do not return these)"]
    lines += [f"- {r['tf_type']} = {r['import_id']}" for r in known] or ["- (none)"]
    lines += ["", "## CloudTrail events"]
    for ev in events:
        lines += ["", f"### {ev['eventID']}", "```json",
                  json.dumps(ev, ensure_ascii=False, indent=1, sort_keys=True), "```"]
    return "\n".join(lines)


def import_pieces(import_id: str) -> List[str]:
    """import ID를 이루는 값. ARN은 통째로, 나머지는 구분자로 나눈 3자 이상 조각."""
    arns = ARN_IN_ID.findall(import_id)
    rest = ARN_IN_ID.sub(" ", import_id)
    return arns + [p for p in PIECE_SEPARATORS.split(rest) if len(p) >= 3]


def _arn_account(arn: str) -> str:
    parts = arn.split(":")
    return parts[4] if len(parts) > 4 else ""


def suggest(tf_type: str, types: Iterable[str]) -> List[str]:
    return difflib.get_close_matches(tf_type, list(types), n=3, cutoff=0.6)


@dataclass
class Check:
    accepted: List[dict] = field(default_factory=list)       # 통과한 리소스
    skipped: List[dict] = field(default_factory=list)        # 새 리소스가 아니라고 답한 이벤트
    denied: List[dict] = field(default_factory=list)         # 막는 타입이라 사람에게 넘길 리소스
    problems: List[Tuple[Optional[str], str]] = field(default_factory=list)  # (이벤트 ID, 문제)

    def problem_text(self) -> List[str]:
        return [p for _, p in self.problems]


def validate(answer: dict, events: Dict[str, dict], types: Set[str], account: str,
             known: Set[Tuple[str, str]]) -> Check:
    """Claude 답을 검증한다. events: 이벤트 ID → 다듬은 이벤트, known: 이미 찾은 (타입, ID)."""
    check = Check()
    texts = {eid: json.dumps(ev, ensure_ascii=False) for eid, ev in events.items()}
    seen: Set[Tuple[str, str]] = set(known)
    covered: Set[str] = set()

    for item in answer.get("resources") or []:
        eid, tf_type = str(item.get("event_id", "")), str(item.get("tf_type", "")).strip()
        import_id = str(item.get("import_id", "")).strip()
        where = f"{eid} {tf_type} = {import_id!r}"
        if eid not in events:
            check.problems.append((None, f"{where}: 이벤트 목록에 없는 event_id"))
            continue
        covered.add(eid)
        if tf_type not in types:
            close = suggest(tf_type, types)
            hint = f" 비슷한 타입: {', '.join(close)}" if close else ""
            check.problems.append((eid, f"{where}: aws provider에 없는 리소스 타입.{hint}"))
            continue
        if tf_type in DENIED_TYPES:
            check.denied.append(dict(item, tf_type=tf_type, import_id=import_id))
            continue
        if not import_id:
            check.problems.append((eid, f"{where}: import_id가 비어 있음"))
            continue
        missing = [p for p in import_pieces(import_id) if p not in texts[eid]]
        if missing:
            check.problems.append((eid, f"{where}: import ID의 값 {', '.join(map(repr, missing))}이(가) "
                                        "이 이벤트에 없음. 이벤트에 있는 값으로만 import ID를 만들어야 함"))
            continue
        other = [a for a in ARN_IN_ID.findall(import_id) if _arn_account(a) not in ("", "aws", account)]
        if other:
            check.problems.append((eid, f"{where}: 다른 계정의 ARN ({', '.join(other)})"))
            continue
        if (tf_type, import_id) in seen:
            continue  # 이미 찾았거나 같은 답이 두 번 나옴
        seen.add((tf_type, import_id))
        check.accepted.append({"event_id": eid, "tf_type": tf_type, "import_id": import_id,
                               "name_hint": str(item.get("name_hint") or import_id)})

    for item in answer.get("skipped") or []:
        eid = str(item.get("event_id", ""))
        if eid not in events:
            check.problems.append((None, f"skipped {eid}: 이벤트 목록에 없는 event_id"))
            continue
        if eid not in covered:
            covered.add(eid)
            check.skipped.append({"event_id": eid, "reason": str(item.get("reason") or "")})

    for eid, ev in events.items():
        if eid not in covered:
            check.problems.append((eid, f"{eid} ({ev.get('eventName')}): 답에 없음. "
                                        "resources나 skipped 중 한 곳에 넣어야 함"))
    if len(check.accepted) > MAX_RESOURCES:
        check.problems.append((None, f"리소스가 너무 많음 ({len(check.accepted)}개, 최대 {MAX_RESOURCES}개)"))
    return check


def import_errors(stderr: str, imports: Dict[str, str], generated: Set[str]) -> Dict[str, str]:
    """import에 실패한 주소와 그 오류. generate-config-out이 코드를 쓰지 못한 주소가 실패한 것이다.

    오류 문단에 주소나 import ID가 나오면 그 문단을 붙이고, 없으면 오류 전체의 앞부분을 붙인다.
    """
    blocks = [b.strip() for b in re.split(r"\n(?=Error: )", "\n" + (stderr or "")) if b.strip()]
    failed: Dict[str, str] = {}
    for address, import_id in imports.items():
        if address in generated:
            continue
        mine = [b for b in blocks if f'"{address}"' in b or f"with {address}," in b or import_id in b]
        text = "\n\n".join(mine) if mine else "\n\n".join(blocks)
        failed[address] = (text or "generate-config-out이 이 리소스의 코드를 만들지 못함")[:1500]
    return failed
