#!/usr/bin/env python3
"""codify.py 결과로 PR을 만들고 Slack에 알린다.

    python tools/console_to_code/publish.py --change change.json --result result.json

- ok / needs_human: 브랜치·커밋·PR(needs_human이면 draft) → 바꾼 사람에게 DM + SLACK_CHANNEL에 기록
- manual: PR 없이 바꾼 사람에게 "직접 옮겨야 함" DM + SLACK_CHANNEL에 기록
- failed: PR 없이 SLACK_CHANNEL에만 알림 (바꾼 사람을 내부 오류로 귀찮게 하지 않는다)
- skipped: 아무것도 하지 않음
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter
from pathlib import Path
from typing import List, Optional

BOT_NAME = "console-to-code[bot]"
BOT_EMAIL = "console-to-code@users.noreply.github.com"

KIND_NAMES = {
    "aws_security_group": "보안 그룹",
    "aws_vpc_security_group_ingress_rule": "인바운드 규칙",
    "aws_vpc_security_group_egress_rule": "아웃바운드 규칙",
    "aws_s3_bucket": "S3 버킷",
    "aws_s3_bucket_versioning": "버킷 버전 관리 설정",
    "aws_s3_bucket_public_access_block": "버킷 퍼블릭 차단 설정",
    "aws_s3_bucket_server_side_encryption_configuration": "버킷 암호화 설정",
    "aws_s3_bucket_ownership_controls": "버킷 소유권 설정",
    "aws_iam_role": "IAM 역할",
    "aws_iam_policy": "IAM 정책",
    "aws_iam_role_policy_attachment": "역할 정책 연결",
    "aws_iam_role_policy": "역할 인라인 정책",
}


def run(cmd: List[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=check)


def summary(change: dict, result: Optional[dict] = None) -> str:
    """'보안 그룹 1개, aws_subnet 1개' 같은 요약. 결과에 가져온 리소스가 있으면 그걸로 센다."""
    types = [r["address"].split("[", 1)[0].split(".")[-2] for r in (result or {}).get("resources") or []]
    if not types:
        types = [r["tf_type"] for r in change["resources"] if not r.get("managed")]
    counts = Counter(KIND_NAMES.get(t, t) for t in types)
    text = ", ".join(f"{kind} {n}개" for kind, n in counts.items())
    return text or f"콘솔 변경 {len(change.get('events') or [])}건"


def event_lines(entries: List[dict]) -> List[str]:
    return [f"- `{e.get('event_name') or '?'}` (`{e.get('event_id')}`): {e.get('reason')}" for e in entries]


def run_url() -> str:
    server, repo, run_id = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else ""


def pr_body(change: dict, result: dict) -> str:
    actor = change["actor"]
    who = f"@{actor['github']}" if actor.get("github") else f"`{actor['name']}`"
    lines = [
        "## 콘솔 변경을 코드로 옮겼어요",
        "",
        f"- 바꾼 사람: {who}",
        f"- 계정 / 범위: `{change['account']}` / `{change['region']}`",
        f"- 감지 시각: {change['detected_at']}",
        f"- CloudTrail 이벤트: {', '.join(f'`{e}`' for e in change['cloudtrail_event_ids'])}",
    ]
    if result.get("mode") == "module":
        lines.append(f"- 넣은 곳: 기존 루트 `{result.get('root')}`의 `module \"{result.get('module')}\"`")
    elif result.get("root"):
        lines.append(f"- 넣은 곳: 별도 루트 `{result['root']}`")
    if result.get("fallback_reason"):
        lines += ["", f"> 기존 루트에 모듈로 넣지 못해 별도 루트에 만들었습니다: {result['fallback_reason']}"]
        details = [d for d in result.get("fallback_details") or [] if d]
        if details:
            lines += ["", "<details><summary>모듈 모드에서 남은 문제</summary>", "", "```"]
            lines += [d for d in details[:10]] + ["```", "</details>"]
    resources = result.get("resources", [])
    lines += ["", "### 가져오는 리소스", ""]
    if any(r.get("inferred") for r in resources):
        lines += ["Claude가 CloudTrail 이벤트를 보고 타입과 import ID를 추론한 리소스가 있습니다. "
                  "import와 plan으로 확인했지만, 리뷰할 때 타입이 맞는지 한 번 더 봐 주세요.", "",
                  "| 주소 | ID | 근거 |", "|---|---|---|"]
        lines += [f"| `{r['address']}` | `{r['import_id']}` | "
                  + (f"Claude 추론 (`{r.get('event_name')}`)" if r.get("inferred") else "이벤트 매핑") + " |"
                  for r in resources]
    else:
        lines += ["| 주소 | ID |", "|---|---|"]
        lines += [f"| `{r['address']}` | `{r['import_id']}` |" for r in resources]
    if result.get("manual"):
        lines += ["", "### 직접 옮겨야 하는 변경", "",
                  "아래 콘솔 변경은 자동으로 코드로 옮기지 못했습니다. 필요하면 이 PR이나 별도 PR에 직접 추가해 주세요.", ""]
        lines += event_lines(result["manual"])
    if result.get("not_new"):
        lines += ["", "<details><summary>새 리소스가 아니라서 건너뛴 이벤트</summary>", ""]
        lines += event_lines(result["not_new"]) + ["", "</details>"]

    if result.get("changed_files"):
        lines += ["", "### 바뀐 파일", ""] + [f"- `{f}`" for f in result["changed_files"]]
    if result.get("references"):
        lines += ["", "### 하드코딩 대신 넘겨받는 값", "", "| 콘솔에서 쓴 값 | 코드 |", "|---|---|"]
        for r in result["references"]:
            code = f"`var.{r['variable']}` ← `{r['expression']}`" if r.get("variable") else f"`{r['expression']}`"
            lines.append(f"| `{r['literal']}` | {code} |")

    plan = result.get("plan_summary")
    lines += ["", "### plan 결과", ""]
    if plan:
        mark = "✅" if result["status"] == "ok" else "⚠️"
        lines.append(f"{mark} `{plan['import']} to import, {plan['add']} to add, "
                     f"{plan['change']} to change, {plan['destroy']} to destroy`")
    else:
        lines.append("⚠️ plan을 끝까지 실행하지 못했습니다.")
    if result.get("drift"):
        lines += ["", "이 PR과 상관없이 루트에 원래 있던 변경(드리프트)입니다. plan에 함께 보입니다:", ""]
        lines += [f"- `{d}`" for d in result["drift"]]

    if result.get("notes"):
        lines += ["", "### 자동 정리 내용", ""] + [f"- {n}" for n in result["notes"]]

    if result["status"] != "ok":
        lines += ["", "### 사람이 봐야 할 부분", ""]
        for problem in result.get("problems", []):
            first, _, rest = problem.partition("\n")
            lines.append(f"- {first}")
            if rest:
                lines += ["", "  <details><summary>자세히</summary>", "", "  ```", rest, "  ```", "  </details>", ""]

    for warning in result.get("warnings", []):
        lines.append(f"> {warning}")

    lines += [
        "",
        "---",
        "머지하면 기존 apply 파이프라인이 import를 적용합니다. 이 봇은 plan까지만 실행합니다.",
    ]
    if run_url():
        lines.append(f"[워크플로 로그]({run_url()})")
    lines += [
        "",
        "<details><summary>변경 이벤트 JSON (충돌 등으로 다시 만들 때 workflow_dispatch에 넣으세요)</summary>",
        "",
        "```json",
        json.dumps(change, ensure_ascii=False),
        "```",
        "</details>",
    ]
    return "\n".join(lines)


def open_pr(change: dict, result: dict, repo_root: Path) -> str:
    branch = f"console-to-code/{change['change_id']}"
    run(["git", "checkout", "-b", branch], repo_root)
    if result.get("changed_files"):
        # 모듈 모드: 기존 루트에서 봇이 쓴 파일만 올린다 (init이 바꾼 lock 파일 등은 제외).
        run(["git", "add", "--", *result["changed_files"]], repo_root)
    else:
        root = result["root"]
        # .terraform·tfplan은 .gitignore가 거른다. exclude로 이름을 직접 적으면 git add가 오류를 낸다.
        run(["git", "add", "--", root], repo_root)
    run(["git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "commit", "-m",
         f"console-to-code: 콘솔에서 만든 리소스 가져오기 ({change['change_id']})"], repo_root)
    run(["git", "push", "origin", branch], repo_root)

    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(pr_body(change, result))
        body_file = f.name
    cmd = ["gh", "pr", "create", "--head", branch, "--title",
           f"[console-to-code] {summary(change, result)} 가져오기", "--body-file", body_file]
    if result["status"] != "ok":
        cmd.append("--draft")
    url = run(cmd, repo_root).stdout.strip()

    actor_github = change["actor"].get("github")
    reviewers = [actor_github] if actor_github else \
        [r.strip() for r in os.environ.get("FALLBACK_REVIEWERS", "").split(",") if r.strip()]
    if reviewers:
        proc = run(["gh", "pr", "edit", url, "--add-reviewer", ",".join(reviewers)], repo_root, check=False)
        if proc.returncode != 0:
            print(f"::warning::리뷰어 지정 실패: {proc.stderr.strip()}")
    return url


def slack(channel: Optional[str], text: str) -> None:
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token or not channel:
        return
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": channel, "text": text, "unfurl_links": False}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
    except OSError as e:
        print(f"::warning::Slack 전송 실패 ({channel}): {e}")
        return
    if not data.get("ok"):
        print(f"::warning::Slack 전송 실패 ({channel}): {data.get('error')}")


def message(change: dict, result: dict, url: Optional[str]) -> str:
    what = summary(change, result)
    status = result.get("status")
    manual = result.get("manual") or []
    tail = ""
    if manual and status in ("ok", "needs_human"):
        tail = f"\n자동으로 옮기지 못한 변경 {len(manual)}건은 PR 설명의 '직접 옮겨야 하는 변경'에 적어 두었어요."
    if status == "manual":
        lines = ["👀 방금 콘솔에서 리소스를 만드셨네요. 자동으로 코드로 옮기지 못해서 직접 옮겨 주셔야 해요 🙏"]
        lines += [f"• `{e.get('event_name')}`: {e.get('reason')}" for e in manual[:10]]
        if len(manual) > 10:
            lines.append(f"• 외 {len(manual) - 10}건")
        if run_url():
            lines.append(f"워크플로 로그: {run_url()}")
        return "\n".join(lines)
    if status == "ok":
        n = (result.get("plan_summary") or {}).get("import", 0)
        return (f"👀 방금 콘솔에서 이런 리소스를 만드셨네요: {what}\n"
                f"코드로 옮긴 PR을 만들었어요 → <{url}|PR 보기> (plan: {n}개 가져오기, 변경 없음 ✅)\n"
                "머지해 주시면 드리프트가 사라집니다." + tail)
    if status == "needs_human":
        return (f"👀 방금 콘솔에서 이런 리소스를 만드셨네요: {what}\n"
                f"코드로 옮기다가 자동으로 해결하지 못한 부분이 있어 draft PR로 올렸어요 → <{url}|PR 보기>\n"
                "한 번 봐 주시면 고맙겠습니다 🙏" + tail)
    problems = result.get("problems") or ["알 수 없는 오류"]
    first = problems[0].splitlines()[0]
    return (f"⚠️ `{change['change_id']}` 콘솔 변경({what})을 코드로 옮기지 못했어요: {first}\n"
            f"워크플로 로그: {run_url()}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--change", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--repo-root", default=".")
    args = parser.parse_args(argv)

    change = json.loads(Path(args.change).read_text())
    result_path = Path(args.result)
    result = json.loads(result_path.read_text()) if result_path.exists() else {
        "status": "failed", "problems": ["codify 결과 파일이 없음 (앞 단계가 비정상 종료)"]}
    status = result.get("status")
    if status == "skipped":
        print("처리할 리소스가 없어 건너뜁니다.")
        return 0

    url = None
    if status in ("ok", "needs_human"):
        try:
            url = open_pr(change, result, Path(args.repo_root).resolve())
        except subprocess.CalledProcessError as e:
            result = {"status": "failed", "problems": [f"PR 생성 실패: {(e.stderr or '').strip()}"]}
            status = "failed"

    text = message(change, result, url)
    actor = change["actor"]
    if status in ("ok", "needs_human", "manual"):
        slack(actor.get("slack"), text)
    slack(os.environ.get("SLACK_CHANNEL"), f"[{actor['name']}] {text}")
    print(url or text)
    return 0 if status != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
