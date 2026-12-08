"""HCL을 다루는 작은 도구들. 완전한 파서가 아니라 생성된 코드를 점검할 정도만 한다."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

RESOURCE_HEADER = re.compile(r'^\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
TOP_LEVEL_KEY = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*(=|\{)')
HEREDOC_START = re.compile(r'<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\s*$')

# 생성된 코드에 하드코딩된 AWS ID와 ARN을 찾는다 (다른 리소스 참조로 바꿀 후보).
AWS_ID = re.compile(
    r'"((?:vpc|subnet|sg|igw|nat|rtb|eni|vpce|pl|i|ami|vol|snap|eipalloc|tgw-attach|tgw|acl|lt)'
    r'-[0-9a-f]{8,17})"')
ARN = re.compile(r'"(arn:aws[a-z-]*:[^"\s]+)"')


def hcl_string(value: str) -> str:
    """파이썬 문자열 → HCL 문자열 리터럴 (보간 문법은 이스케이프)."""
    return json.dumps(value).replace("${", "$${").replace("%{", "%%{")


def tf_name(hint: str, tf_type: str, taken: Set[str]) -> str:
    """name_hint로 Terraform 리소스 이름을 짓는다. taken에 주소를 추가하고 이름을 돌려준다."""
    base = re.sub(r"[^a-z0-9]+", "_", hint.lower()).strip("_")
    if not base:
        base = tf_type.split("_", 1)[-1]
    if base[0].isdigit():
        base = f"r_{base}"
    base = base[:60].rstrip("_")
    name, i = base, 2
    while f"{tf_type}.{name}" in taken:
        name = f"{base}_{i}"
        i += 1
    taken.add(f"{tf_type}.{name}")
    return name


def import_blocks(pairs: Iterable[Tuple[str, str]]) -> str:
    """(주소, import ID) 목록 → import 블록들."""
    return "\n".join(
        f"import {{\n  to = {address}\n  id = {hcl_string(import_id)}\n}}\n"
        for address, import_id in pairs)


def _scan_line(line: str, depth: int) -> Tuple[int, Optional[str]]:
    """한 줄을 읽고 괄호 깊이와 (시작됐다면) heredoc 종료 표시를 돌려준다."""
    in_string = False
    i = 0
    while i < len(line):
        c = line[i]
        if in_string:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_string = False
        elif c == '"':
            in_string = True
        elif c == "#" or line.startswith("//", i):
            break
        elif line.startswith("<<", i):
            m = HEREDOC_START.match(line[i:])
            if m:
                return depth, m.group(1)
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            depth = max(0, depth - 1)
        i += 1
    return depth, None


def top_level_arguments(hcl: str) -> Dict[str, Set[str]]:
    """resource 블록마다 바로 아래 단계의 인자·블록 이름을 모은다. {"aws_x.name": {...}}"""
    result: Dict[str, Set[str]] = {}
    current: Optional[str] = None
    depth = 0
    heredoc: Optional[str] = None
    for line in hcl.splitlines():
        if heredoc:
            if line.strip() == heredoc:
                heredoc = None
            continue
        if depth == 0:
            m = RESOURCE_HEADER.match(line)
            current = f"{m.group(1)}.{m.group(2)}" if m else None
            if current:
                result.setdefault(current, set())
        elif depth == 1 and current:
            m = TOP_LEVEL_KEY.match(line)
            if m:
                result[current].add(m.group(1))
        depth, heredoc = _scan_line(line, depth)
    return result


def resource_addresses(hcl: str) -> List[str]:
    return list(top_level_arguments(hcl))


def existing_addresses(root: Path) -> Set[str]:
    taken: Set[str] = set()
    for path in sorted(root.glob("*.tf")):
        taken.update(resource_addresses(path.read_text()))
    return taken


def literal_ids(hcl: str) -> Set[str]:
    return set(AWS_ID.findall(hcl)) | set(ARN.findall(hcl))


def _instance_address(res: dict, inst: dict) -> str:
    address = f"{res['type']}.{res['name']}"
    if res.get("module"):
        address = f"{res['module']}.{address}"
    if "index_key" in inst:
        address += f"[{json.dumps(inst['index_key'])}]"
    return address


def locate(state: dict, wanted: Set[str]) -> Dict[str, List[Tuple[str, str]]]:
    """tfstate 하나에서 wanted에 있는 ID·ARN을 가진 리소스를 찾는다. {id: [(주소, 속성 이름)]}"""
    found: Dict[str, List[Tuple[str, str]]] = {}
    for res in state.get("resources", []):
        if res.get("mode") != "managed":
            continue
        for inst in res.get("instances", []):
            attrs = inst.get("attributes") or {}
            for field in ("id", "arn"):
                value = attrs.get(field)
                if isinstance(value, str) and value in wanted:
                    found.setdefault(value, []).append((_instance_address(res, inst), field))
    return found


def address_index(state: dict, wanted: Set[str]) -> Dict[str, List[str]]:
    """tfstate 하나에서 wanted에 있는 ID·ARN을 가진 리소스 주소를 찾는다. {id: [주소]}"""
    return {rid: [address for address, _ in hits] for rid, hits in locate(state, wanted).items()}


# --- 모듈 모드에서 쓰는 블록 단위 도구 ---------------------------------------------

BLOCK_HEADER = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_-]*)((?:\s+(?:"[^"]*"|[A-Za-z_][A-Za-z0-9_-]*))*)\s*\{')
LABEL = re.compile(r'"([^"]*)"|([A-Za-z_][A-Za-z0-9_-]*)')
ATTRIBUTE = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*=(?!=)\s*(.*)$')
QUOTED = re.compile(r'"((?:[^"\\$%]|\\.)*)"')


@dataclass
class Block:
    kind: str                # resource, module, variable, output ...
    labels: Tuple[str, ...]
    start: int               # 첫 줄 번호 (0부터)
    end: int                 # 닫는 괄호가 있는 줄 번호
    lines: List[str]         # start..end 줄

    def attributes(self) -> Dict[str, str]:
        """블록 바로 아래 단계의 `이름 = 식`. 여러 줄 식은 줄을 이어 붙인다."""
        result: Dict[str, str] = {}
        if len(self.lines) == 1:  # 한 줄짜리 블록은 속성을 읽지 않는다
            return result
        depth, heredoc = 0, None
        current: Optional[str] = None
        for i, line in enumerate(self.lines):
            if heredoc:
                if current:
                    result[current] += "\n" + line
                if line.strip() == heredoc:
                    heredoc = None
                continue
            if i > 0 and depth == 1:
                current = None
                m = ATTRIBUTE.match(line)
                if m:
                    current = m.group(1)
                    result[current] = strip_comment(m.group(2))
            elif current and depth > 1:
                result[current] += "\n" + strip_comment(line)
            depth, heredoc = _scan_line(line, depth)
        return {k: v.strip() for k, v in result.items()}


def strip_comment(text: str) -> str:
    """줄 끝 주석을 뗀다 (문자열 안의 #은 그대로)."""
    in_string = False
    i = 0
    while i < len(text):
        c = text[i]
        if in_string:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_string = False
        elif c == '"':
            in_string = True
        elif c == "#" or text.startswith("//", i):
            return text[:i].rstrip()
        i += 1
    return text.rstrip()


def blocks(hcl: str) -> List[Block]:
    """맨 위 단계 블록 목록."""
    lines = hcl.splitlines()
    found: List[Block] = []
    depth, heredoc = 0, None
    open_block: Optional[Tuple[str, Tuple[str, ...], int]] = None
    for i, line in enumerate(lines):
        if heredoc:
            if line.strip() == heredoc:
                heredoc = None
            continue
        if depth == 0:
            m = BLOCK_HEADER.match(line)
            if m:
                labels = tuple(a or b for a, b in LABEL.findall(m.group(2)))
                open_block = (m.group(1), labels, i)
        depth, heredoc = _scan_line(line, depth)
        if depth == 0 and open_block and not heredoc:
            kind, labels, start = open_block
            found.append(Block(kind, labels, start, i, lines[start:i + 1]))
            open_block = None
    return found


def unquote(expr: str) -> Optional[str]:
    """`"abc"` 같은 단순 문자열 리터럴이면 값을, 아니면 None."""
    m = QUOTED.fullmatch(expr.strip())
    return json.loads(f'"{m.group(1)}"') if m else None


def normalize(expr: str) -> str:
    return re.sub(r"\s+", "", expr)


def dir_blocks(directory: Path, kind: str) -> List[Tuple[Path, Block]]:
    found: List[Tuple[Path, Block]] = []
    for path in sorted(directory.glob("*.tf")):
        found += [(path, b) for b in blocks(path.read_text()) if b.kind == kind]
    return found


def rename_resources(hcl: str, renames: Dict[str, str]) -> str:
    """resource 블록 이름을 바꾼다. renames: {"aws_x.old": "new"}"""
    def repl(m: "re.Match[str]") -> str:
        new = renames.get(f"{m.group(2)}.{m.group(3)}")
        return f'{m.group(1)}"{m.group(2)}" "{new}"' if new else m.group(0)
    return re.sub(r'^(\s*resource\s+)"([^"]+)"\s+"([^"]+)"', repl, hcl, flags=re.M)


def code_parts(hcl: str) -> str:
    """주석과 문자열 리터럴 내용을 지우고 코드(보간 `${ }`, `%{ }` 안 포함)만 남긴다.

    설명·태그 같은 값 안의 글자가 참조나 함수 호출로 잘못 잡히지 않게 하려는 것이다.
    """
    out: List[str] = []
    # 스택 원소: ("str", 0) | ("heredoc", 0) | ("interp", 괄호 깊이). heredoc 종료 표시는 markers에 둔다.
    stack: List[Tuple[str, int]] = []
    markers: List[str] = []
    i, n = 0, len(hcl)
    line_start = True
    while i < n:
        kind, level = stack[-1] if stack else ("code", 0)
        c = hcl[i]
        if kind == "heredoc" and line_start:
            end = hcl.find("\n", i)
            end = n if end == -1 else end
            if hcl[i:end].strip() == markers[-1]:
                stack.pop()
                markers.pop()
                out.append(hcl[i:end])
                i, line_start = end, False
                continue
        if kind in ("str", "heredoc"):
            line_start = c == "\n"
            if kind == "str" and c == "\\":
                i += 2
            elif kind == "str" and c == '"':
                stack.pop()
                out.append(c)
                i += 1
            elif hcl.startswith("$${", i) or hcl.startswith("%%{", i):
                i += 3
            elif hcl.startswith("${", i) or hcl.startswith("%{", i):
                stack.append(("interp", 0))
                out.append(hcl[i:i + 2])
                i += 2
            else:
                if c == "\n":
                    out.append(c)
                i += 1
            continue
        # 코드 (맨 위 또는 보간 안)
        line_start = c == "\n"
        heredoc = HEREDOC_START.match(hcl, i, hcl.find("\n", i) if hcl.find("\n", i) != -1 else n) \
            if hcl.startswith("<<", i) else None
        if c == "#" or hcl.startswith("//", i):
            end = hcl.find("\n", i)
            i = n if end == -1 else end
        elif hcl.startswith("/*", i):
            end = hcl.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif c == '"':
            stack.append(("str", 0))
            out.append(c)
            i += 1
        elif heredoc:
            stack.append(("heredoc", 0))
            markers.append(heredoc.group(1))
            out.append(heredoc.group(0) + "\n")
            i = heredoc.end() + 1
            line_start = True
        elif kind == "interp" and c == "{":
            stack[-1] = ("interp", level + 1)
            out.append(c)
            i += 1
        elif kind == "interp" and c == "}":
            if level == 0:
                stack.pop()
            else:
                stack[-1] = ("interp", level - 1)
            out.append(c)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def variable_refs(hcl: str) -> Set[str]:
    return set(re.findall(r"(?<![\w.])var\.([A-Za-z_][A-Za-z0-9_-]*)", code_parts(hcl)))
