"""인프라 레포의 `.console-to-code.toml`을 읽고, 변경을 넣을 기존 루트를 정한다.

설정 파일이 없으면 모듈 모드를 쓰지 않는다 (지금처럼 `imported/`만 쓴다).
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Set, Tuple

CONFIG_FILE = ".console-to-code.toml"

DEFAULT_MODULE_DIRS: Dict[str, List[str]] = {
    "sg": ["aws_security_group", "aws_vpc_security_group_*_rule"],
    "s3": ["aws_s3_bucket", "aws_s3_bucket_*"],
    "iam": ["aws_iam_*"],
}

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# 루트 기준 모듈 폴더. "sg"나 "modules/sg"처럼 쓴다. 마지막 이름이 module 블록 이름이 된다.
FOLDER_NAME = re.compile(r"(?:[a-z0-9][a-z0-9_-]*/)*[a-z_][a-z0-9_-]*")


class ConfigError(Exception):
    pass


@dataclass
class Root:
    path: str                 # 레포 기준 상대 경로. "."이면 레포 루트
    state_key: str            # 이 루트의 state가 있는 S3 키
    scopes: List[str]         # 받을 범위 (리전 이름 또는 "global")
    prefix_var: Optional[str] = None
    account: Optional[str] = None
    var_files: List[str] = field(default_factory=list)

    def accepts(self, account: str, scope: str) -> bool:
        return scope in self.scopes and (self.account is None or self.account == account)


@dataclass
class Config:
    roots: List[Root]
    module_dirs: Dict[str, List[str]] = field(default_factory=lambda: dict(DEFAULT_MODULE_DIRS))

    def candidates(self, account: str, scope: str) -> List[Root]:
        return [r for r in self.roots if r.accepts(account, scope)]

    def module_dir(self, tf_type: str) -> Optional[str]:
        """리소스 타입이 들어갈 모듈 폴더 이름. 규칙에 없으면 None."""
        for folder, patterns in self.module_dirs.items():
            if any(fnmatch.fnmatchcase(tf_type, p) for p in patterns):
                return folder
        return None


def _load_toml(text: str) -> dict:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:
        try:
            import tomli as tomllib  # type: ignore
        except ModuleNotFoundError as e:
            raise ConfigError("TOML을 읽으려면 Python 3.11 이상이나 tomli 패키지가 필요함") from e
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{CONFIG_FILE} 형식 오류: {e}") from e


def _relative_path(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{what}: 문자열이어야 함")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "\\" in value:
        raise ConfigError(f"{what}: 레포 안의 상대 경로여야 함 ({value})")
    return str(path)


def _string_list(value: object, what: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{what}: 문자열 목록이어야 함")
    return list(value)


def from_dict(data: dict) -> Config:
    roots_data = data.get("roots")
    if not isinstance(roots_data, list) or not roots_data:
        raise ConfigError("[[roots]]가 하나 이상 있어야 함")
    roots: List[Root] = []
    for i, item in enumerate(roots_data):
        where = f"roots[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: 테이블이어야 함")
        unknown = set(item) - {"path", "state_key", "scopes", "prefix_var", "account", "var_files"}
        if unknown:
            raise ConfigError(f"{where}: 알 수 없는 키 {', '.join(sorted(unknown))}")
        state_key = item.get("state_key")
        if not isinstance(state_key, str) or not state_key.endswith(".tfstate"):
            raise ConfigError(f"{where}.state_key: .tfstate로 끝나는 S3 키여야 함")
        prefix_var = item.get("prefix_var")
        if prefix_var is not None and not (isinstance(prefix_var, str) and IDENTIFIER.fullmatch(prefix_var)):
            raise ConfigError(f"{where}.prefix_var: 변수 이름이어야 함")
        account = item.get("account")
        if account is not None and not (isinstance(account, str) and re.fullmatch(r"\d{12}", account)):
            raise ConfigError(f"{where}.account: 12자리 계정 ID 문자열이어야 함")
        roots.append(Root(
            path=_relative_path(item.get("path", "."), f"{where}.path"),
            state_key=state_key,
            scopes=_string_list(item.get("scopes"), f"{where}.scopes"),
            prefix_var=prefix_var,
            account=account,
            var_files=[_relative_path(v, f"{where}.var_files")
                       for v in _string_list(item.get("var_files", []), f"{where}.var_files")],
        ))

    module_dirs = dict(DEFAULT_MODULE_DIRS)
    custom = data.get("module_dirs")
    if custom is not None:
        if not isinstance(custom, dict):
            raise ConfigError("[module_dirs]는 테이블이어야 함")
        module_dirs = {}
        for folder, patterns in custom.items():
            if not FOLDER_NAME.fullmatch(folder):
                raise ConfigError(f"module_dirs.{folder}: 폴더 이름은 소문자·숫자·_·-·/만 쓸 수 있음 "
                                  "(마지막 이름은 숫자로 시작할 수 없음)")
            module_dirs[folder] = _string_list(patterns, f"module_dirs.{folder}")
    return Config(roots=roots, module_dirs=module_dirs)


def load(repo_root: Path) -> Optional[Config]:
    path = repo_root / CONFIG_FILE
    if not path.is_file():
        return None
    config = from_dict(_load_toml(path.read_text()))
    for root in config.roots:
        if not (repo_root / root.path).is_dir():
            raise ConfigError(f"루트 폴더가 없음: {root.path}")
    return config


def choose_root(
    candidates: List[Root],
    located: Dict[str, List[str]],
    unresolved: Iterable[str],
) -> Tuple[Optional[Root], str]:
    """초안의 하드코딩 ID가 어느 state에 있는지(located: ID → state 키 목록)로 루트를 정한다.

    돌려주는 값: (루트, 이유). 루트가 None이면 이유가 폴백 사유다.
    """
    if not candidates:
        return None, "이 계정·범위를 받는 루트가 설정에 없음"
    by_key = {r.state_key: r for r in candidates}
    hit: Set[str] = set()
    elsewhere: Set[str] = set()
    for rid, keys in located.items():
        matched = [k for k in keys if k in by_key]
        if matched:
            hit.update(matched)
        else:
            elsewhere.add(rid)
    unresolved = set(unresolved) - set(located)

    if len(hit) > 1:
        return None, f"참조가 여러 루트로 갈림 ({', '.join(sorted(by_key[k].path for k in hit))})"
    if len(hit) == 1:
        root = by_key[hit.pop()]
        return root, f"참조하는 리소스가 이 루트에 있음 ({root.state_key})"
    if elsewhere or unresolved:
        sample = sorted(elsewhere | unresolved)[:3]
        return None, f"참조하는 리소스가 대상 루트 state에 없음 ({', '.join(sample)})"
    if len(candidates) == 1:
        return candidates[0], "참조가 없고 후보 루트가 하나뿐임"
    return None, "참조가 없는데 후보 루트가 여러 개라 고를 수 없음"
