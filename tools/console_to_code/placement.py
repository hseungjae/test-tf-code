"""모듈 모드: 기존 루트 안 어디에 넣을지, 다른 리소스 값을 어떻게 넘겨받을지 정하고 파일을 쓴다.

Claude는 리소스 파일 하나만 쓴다. 변수 선언, 출력, module 블록, import 블록은 모두 여기서 쓴다.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Set, Tuple

import hclutil

MODULE_SEGMENT = re.compile(r'module\.([A-Za-z_][A-Za-z0-9_-]*)(\[[^\]]*\])?\.')
RESOURCE_PART = re.compile(r'([A-Za-z0-9_]+)\.([A-Za-z_][A-Za-z0-9_-]*)(?:\[(\d+|"[^"]*")\])?$')
TRY_WRAPPER = re.compile(r'^try\((.*),(?:null|""|\[\]|\{\})\)$')
VAR_FILE_NAMES = ("variables.tf", "var.tf", "vars.tf")
OUTPUT_FILE_NAMES = ("outputs.tf", "output.tf")


class PlacementError(Exception):
    """모듈 모드로 넣을 수 없는 경우. imported/ 방식으로 폴백한다."""


@dataclass
class Placement:
    root_dir: Path
    folder: str                     # 루트 기준 모듈 폴더 (예: "sg")
    module_name: str                # 루트의 module 블록 이름
    new_module: bool
    call_file: str                  # module 블록이 있거나 들어갈 루트 파일
    existing_vars: Set[str]         # 대상 모듈에 이미 있는 변수
    passed: Dict[str, str]          # 기존 module 블록이 넘기는 인자 → 식 (정규화)
    taken: Set[str]                 # 대상 폴더에 이미 있는 리소스 주소

    @property
    def address_prefix(self) -> str:
        return f"module.{self.module_name}"


@dataclass
class NewOutput:
    directory: str                  # 루트 기준 폴더
    name: str
    value: str


@dataclass
class Reference:
    literal: str                    # 초안에 하드코딩된 ID·ARN
    state_address: str              # 대상 루트 state의 주소
    expression: Optional[str]       # 루트에서 쓰는 식. 대상 모듈 안 리소스면 None
    inner: Optional[str] = None     # 대상 모듈 안에서 바로 쓰는 식 (같은 모듈의 리소스)
    var: Optional[str] = None       # 대상 모듈의 변수 이름
    new_outputs: List[NewOutput] = field(default_factory=list)
    reason: str = ""                # 식을 못 찾은 이유

    @property
    def replacement(self) -> Optional[str]:
        if self.inner:
            return self.inner
        return f"var.{self.var}" if self.var else None


# --- 루트 읽기 -------------------------------------------------------------------

def _module_source(block: hclutil.Block) -> Optional[str]:
    return hclutil.unquote(block.attributes().get("source", ""))


def _local_dir(root_dir: Path, source: Optional[str]) -> Optional[str]:
    """`./sg` 같은 로컬 source를 루트 기준 폴더로. 루트 밖이거나 로컬이 아니면 None."""
    if not source or not source.startswith("./"):
        return None
    path = PurePosixPath(source)
    if ".." in path.parts:
        return None
    return str(path)


def local_module_dirs(root_dir: Path) -> List[str]:
    found = []
    for _, block in hclutil.dir_blocks(root_dir, "module"):
        local = _local_dir(root_dir, _module_source(block))
        if local and local not in found:
            found.append(local)
    return found


def place(root_dir: Path, folder: str) -> Placement:
    """대상 모듈 폴더를 정한다. 넣을 수 없으면 PlacementError."""
    calls = []
    names: Set[str] = set()
    first_call_file: Optional[str] = None
    for path, block in hclutil.dir_blocks(root_dir, "module"):
        name = block.labels[0] if block.labels else ""
        names.add(name)
        first_call_file = first_call_file or path.name
        if _local_dir(root_dir, _module_source(block)) == folder:
            calls.append((path, block))

    directory = root_dir / folder
    has_code = directory.is_dir() and any(directory.glob("*.tf"))
    if len(calls) > 1:
        raise PlacementError(f"`./{folder}` 모듈을 루트에서 여러 번 호출함")
    if calls:
        path, block = calls[0]
        attrs = block.attributes()
        if "count" in attrs or "for_each" in attrs:
            raise PlacementError(f"`./{folder}` 모듈을 count·for_each로 호출해서 넣을 인스턴스를 정할 수 없음")
        if len(block.lines) < 2 or block.lines[-1].strip() != "}":
            raise PlacementError(f"`module \"{block.labels[0]}\"` 블록 형식을 읽을 수 없음")
        variables = {b.labels[0] for _, b in hclutil.dir_blocks(directory, "variable") if b.labels}
        return Placement(
            root_dir=root_dir, folder=folder, module_name=block.labels[0], new_module=False,
            call_file=path.name, existing_vars=variables,
            passed={k: hclutil.normalize(v) for k, v in attrs.items()},
            taken=hclutil.existing_addresses(directory))
    if has_code:
        raise PlacementError(f"`{folder}/` 폴더가 있지만 루트에서 호출하지 않음")
    module_name = PurePosixPath(folder).name
    if module_name in names:
        raise PlacementError(f"`module \"{module_name}\"` 이름이 이미 다른 source로 쓰이고 있음")
    return Placement(
        root_dir=root_dir, folder=folder, module_name=module_name, new_module=True,
        call_file=first_call_file or "main.tf", existing_vars=set(), passed={}, taken=set())


def root_variable_value(root_dir: Path, name: str, var_files: Iterable[str]) -> Optional[str]:
    """루트 변수의 값. 변수 파일이 기본값보다 우선한다. 문자열 리터럴이 아니면 None."""
    value: Optional[str] = None
    for _, block in hclutil.dir_blocks(root_dir, "variable"):
        if block.labels and block.labels[0] == name:
            value = hclutil.unquote(block.attributes().get("default", ""))
    for var_file in var_files:
        path = root_dir / var_file
        if not path.is_file():
            continue
        for line in path.read_text().splitlines():
            m = hclutil.ATTRIBUTE.match(line)
            if m and m.group(1) == name:
                value = hclutil.unquote(hclutil.strip_comment(m.group(2)))
    return value


# --- 참조 경로 -------------------------------------------------------------------

def parse_address(address: str) -> Optional[Tuple[List[str], str, str, Optional[str]]]:
    """`module.a.module.b.aws_vpc.this[0]` → (["a", "b"], "aws_vpc", "this", "0").

    모듈 인스턴스에 인덱스가 붙어 있으면 (count·for_each 모듈) None.
    """
    modules: List[str] = []
    rest = address
    while True:
        m = MODULE_SEGMENT.match(rest)
        if not m:
            break
        if m.group(2):
            return None
        modules.append(m.group(1))
        rest = rest[m.end():]
    m = RESOURCE_PART.fullmatch(rest)
    if not m:
        return None
    return modules, m.group(1), m.group(2), m.group(3)


def module_dirs(root_dir: Path) -> Dict[str, str]:
    """`terraform init`이 만든 modules.json: 모듈 키("vpc.vpc") → 루트 기준 폴더."""
    path = root_dir / ".terraform" / "modules" / "modules.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    return {m["Key"]: m["Dir"] for m in data.get("Modules", []) if "Key" in m and "Dir" in m}


def _outputs(directory: Path) -> Dict[str, str]:
    found = {}
    for _, block in hclutil.dir_blocks(directory, "output"):
        value = block.attributes().get("value")
        if block.labels and value is not None:
            found[block.labels[0]] = hclutil.normalize(value)
    return found


def _strip_try(expr: str) -> str:
    m = TRY_WRAPPER.match(expr)
    return m.group(1) if m else expr


def _find_output(outputs: Dict[str, str], tf_type: str, name: str,
                 index: Optional[str], attr: str) -> Optional[Tuple[str, bool]]:
    """리소스 속성을 내보내는 출력. (출력 이름, 목록 출력이면 True)"""
    scalar = {f"{tf_type}.{name}.{attr}"} if index is None else {f"{tf_type}.{name}[{index}].{attr}"}
    listed = {f"{tf_type}.{name}[*].{attr}", f"{tf_type}.{name}.*.{attr}"} if index and index.isdigit() else set()
    for out, value in sorted(outputs.items()):
        value = _strip_try(value)
        if value in scalar:
            return out, False
    for out, value in sorted(outputs.items()):
        value = _strip_try(value)
        if value in listed:
            return out, True
    return None


def _is_local(directory: str) -> bool:
    parts = PurePosixPath(directory).parts
    return ".." not in parts and ".terraform" not in parts


def resolve(root_dir: Path, placement: Placement, literal: str, address: str, attr: str,
            dirs: Dict[str, str]) -> Reference:
    """대상 루트 state의 리소스 주소를 루트에서 쓸 식으로 바꾼다. 못 찾으면 expression이 None."""
    ref = Reference(literal=literal, state_address=address, expression=None)
    parsed = parse_address(address)
    if not parsed:
        ref.reason = "count·for_each 모듈 안 리소스이거나 주소를 읽을 수 없음"
        return ref
    modules, tf_type, name, index = parsed
    resource_ref = f"{tf_type}.{name}" + (f"[{index}]" if index is not None else "") + f".{attr}"

    if not modules:
        ref.expression = resource_ref
        return ref
    if modules == [placement.module_name] and not placement.new_module:
        ref.inner = resource_ref
        return ref

    keys = [".".join(modules[:i]) for i in range(len(modules) + 1)]  # "", "vpc", "vpc.vpc"
    if any(k not in dirs for k in keys):
        ref.reason = "modules.json에 모듈 폴더가 없음 (terraform init 필요)"
        return ref

    found = _find_output(_outputs(root_dir / dirs[keys[-1]]), tf_type, name, index, attr)
    if not found:
        ref.reason = f"`{dirs[keys[-1]]}`에 이 값을 내보내는 output이 없음"
        return ref
    out, is_list = found

    # 바깥쪽으로 올라가며 같은 값을 내보내는 출력을 찾고, 없으면 추가할 출력으로 기록한다.
    for depth in range(len(modules) - 1, 0, -1):
        parent = dirs[keys[depth]]
        inner_expr = f"module.{modules[depth]}.{out}"
        outputs = _outputs(root_dir / parent)
        existing = next((o for o, v in sorted(outputs.items()) if v == inner_expr), None)
        if existing:
            out = existing
            continue
        if not _is_local(parent):
            ref.reason = f"`{parent}`에 출력을 추가할 수 없음 (레지스트리·공유 모듈)"
            return ref
        new_name = out if out not in outputs else f"{modules[depth]}_{out}"
        if new_name in outputs:
            ref.reason = f"`{parent}`에 추가할 출력 이름이 이미 있음 ({new_name})"
            return ref
        ref.new_outputs.append(NewOutput(parent, new_name, inner_expr))
        out = new_name

    ref.expression = f"module.{modules[0]}.{out}" + (f"[{index}]" if is_list else "")
    if not is_list:
        ref.var = out
    return ref


def name_variables(refs: List[Reference], placement: Placement, reserved: Set[str]) -> None:
    """참조마다 대상 모듈 변수 이름을 붙인다. 기존 module 블록이 같은 식을 넘기면 그 변수를 쓴다."""
    by_expr: Dict[str, str] = {}
    used = set(placement.existing_vars) | set(reserved)
    for ref in refs:
        if ref.expression is None:
            continue
        expr = hclutil.normalize(ref.expression)
        if expr in by_expr:
            ref.var = by_expr[expr]
            continue
        passed = next((k for k, v in sorted(placement.passed.items())
                       if v == expr and k in placement.existing_vars), None)
        if passed:
            ref.var = passed
            by_expr[expr] = passed
            continue
        base = ref.var
        if not base:
            parsed = parse_address(ref.state_address)
            tf_type = parsed[1] if parsed else "value"
            attr = "arn" if ref.literal.startswith("arn:") else "id"
            base = f"{tf_type.removeprefix('aws_')}_{attr}"
        var, i = base, 2
        while var in used:
            var = f"{base}_{i}"
            i += 1
        ref.var = var
        used.add(var)
        by_expr[expr] = var


# --- 파일 쓰기 -------------------------------------------------------------------

def _convention(root_dir: Path, names: Tuple[str, ...]) -> str:
    counts: Counter = Counter()
    for directory in [".", *local_module_dirs(root_dir)]:
        for name in names:
            if (root_dir / directory / name).is_file():
                counts[name] += 1
    return counts.most_common(1)[0][0] if counts else names[0]


def _file_with(root_dir: Path, directory: str, kind: str, names: Tuple[str, ...]) -> str:
    """폴더 안에서 kind 블록이 있는 파일. 없으면 레포에서 많이 쓰는 이름."""
    found = hclutil.dir_blocks(root_dir / directory, kind)
    if found:
        return str(PurePosixPath(directory) / found[0][0].name)
    return str(PurePosixPath(directory) / _convention(root_dir, names))


def _short_variable_style(root_dir: Path) -> bool:
    """레포가 `variable "x" {}`처럼 한 줄로 변수를 선언하면 True."""
    for directory in [".", *local_module_dirs(root_dir)]:
        for _, block in hclutil.dir_blocks(root_dir / directory, "variable"):
            if len(block.lines) == 1:
                return True
    return False


def _append(path: Path, text: str, blank_line: bool = True) -> None:
    old = path.read_text() if path.exists() else ""
    if old and not old.endswith("\n"):
        old += "\n"
    if old.strip() and blank_line:
        old += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(old + text)


def _aligned(items: List[Tuple[str, str]], indent: str = "  ") -> List[str]:
    width = max(len(k) for k, _ in items)
    return [f"{indent}{k.ljust(width)} = {v}" for k, v in items]


def write_files(
    placement: Placement,
    resource_file: str,
    resource_hcl: str,
    variables: Dict[str, str],
    outputs: List[NewOutput],
    imports: List[Tuple[str, str]],
    import_file: str,
    header: str,
) -> List[str]:
    """모듈 모드 파일을 쓴다. variables: 새로 넘길 변수 → 루트 식. 바뀐 파일(루트 기준)을 돌려준다."""
    root = placement.root_dir
    changed: List[str] = []

    (root / resource_file).parent.mkdir(parents=True, exist_ok=True)
    (root / resource_file).write_text(header + resource_hcl.strip() + "\n")
    changed.append(resource_file)

    new_vars = [v for v in variables if v not in placement.existing_vars]
    if new_vars:
        var_file = _file_with(root, placement.folder, "variable", VAR_FILE_NAMES)
        short = _short_variable_style(root)
        text = "".join(f'variable "{v}" {{}}\n' if short else f'variable "{v}" {{\n  type = string\n}}\n'
                       for v in new_vars)
        _append(root / var_file, text, blank_line=not short)
        changed.append(var_file)

    for out in outputs:
        out_file = _file_with(root, out.directory, "output", OUTPUT_FILE_NAMES)
        _append(root / out_file, f'output "{out.name}" {{\n  value = {out.value}\n}}\n')
        if out_file not in changed:
            changed.append(out_file)

    args = [(v, variables[v]) for v in new_vars]
    call_path = root / placement.call_file
    if placement.new_module:
        items = [("source", f'"./{placement.folder}"')] + args
        _append(call_path, f'module "{placement.module_name}" {{\n' + "\n".join(_aligned(items)) + "\n}\n")
        changed.append(placement.call_file)
    elif args:
        lines = call_path.read_text().splitlines(keepends=True)
        block = next(b for b in hclutil.blocks("".join(lines))
                     if b.kind == "module" and b.labels and b.labels[0] == placement.module_name)
        insert = ["\n"] + [line + "\n" for line in _aligned(args)]
        lines[block.end:block.end] = insert
        call_path.write_text("".join(lines))
        changed.append(placement.call_file)

    (root / import_file).write_text(
        "# console-to-code: 콘솔에서 만든 리소스를 가져옵니다. apply 후에는 지워도 되고 기록으로 둬도 됩니다.\n\n"
        + hclutil.import_blocks(imports))
    changed.append(import_file)
    return changed


# --- 원래대로 되돌리기 -------------------------------------------------------------

def snapshot(root_dir: Path) -> Dict[str, str]:
    """루트 아래 .tf 파일 내용 (.terraform 제외). 루트 기준 경로 → 내용."""
    files = {}
    for path in sorted(root_dir.rglob("*.tf")):
        rel = path.relative_to(root_dir)
        if ".terraform" in rel.parts:
            continue
        files[rel.as_posix()] = path.read_text()
    return files


def restore(root_dir: Path, before: Dict[str, str]) -> None:
    now = snapshot(root_dir)
    for rel in now:
        if rel not in before:
            path = root_dir / rel
            path.unlink()
            parent = path.parent
            while parent != root_dir and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
    for rel, text in before.items():
        if now.get(rel) != text:
            (root_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (root_dir / rel).write_text(text)
