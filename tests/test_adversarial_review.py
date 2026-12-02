import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[1] / "scripts" / "adversarial_review.py"
_spec = importlib.util.spec_from_file_location("adversarial_review", _path)
assert _spec
assert _spec.loader
ar = importlib.util.module_from_spec(_spec)
sys.modules["adversarial_review"] = ar  # dataclass 需要模块可被找到
_spec.loader.exec_module(ar)


def _file_diff(path: str, added: int) -> str:
    body = "".join(f"+line {i}\n" for i in range(added))
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{added} @@\n{body}"
    )


def test_filter_diff_drops_images() -> None:
    diff = _file_diff("docs/logo.png", 500) + _file_diff("src/a.py", 3)
    out = ar.filter_diff(diff)
    assert "logo.png" not in out
    assert "src/a.py" in out


def test_diff_stats_ignores_headers() -> None:
    assert ar.diff_stats(_file_diff("a.py", 7) + _file_diff("b.py", 3)) == (10, 2)


@pytest.mark.parametrize(
    ("lines", "files", "expected"),
    [
        (10, 1, ["skeptic"]),
        (49, 2, ["skeptic"]),
        (60, 2, ["skeptic", "architect"]),
        (10, 4, ["skeptic", "architect"]),
        (250, 3, ["skeptic", "architect", "minimalist"]),
        (10, 9, ["skeptic", "architect", "minimalist"]),
    ],
)
def test_select_lenses(lines: int, files: int, expected: list[str]) -> None:
    assert [lens.key for lens in ar.select_lenses(lines, files)] == expected


def _ok_scan(_: str) -> list[str]:
    return []


def _no_personal(_: list[str]) -> list[str]:
    return []


def test_parse_findings_normalizes_and_ids() -> None:
    text = json.dumps(
        {
            "findings": [
                {
                    "severity": "HIGH",
                    "location": "a.py:1",
                    "description": "boom",
                    "recommendation": "fix",
                },
                {"severity": "low", "location": "", "description": "meh", "recommendation": ""},
            ]
        }
    )
    fs = ar.parse_findings(text, "skeptic")
    assert [(f.id, f.severity) for f in fs] == [("S1", "high"), ("S2", "low")]


def test_parse_findings_accepts_code_fence() -> None:
    assert ar.parse_findings('```json\n{"findings": []}\n```', "architect") == []


_BASE = {"severity": "high", "description": "x", "location": "", "recommendation": ""}


@pytest.mark.parametrize(
    "text",
    [
        "{}",  # 缺 findings 不等于没有发现
        '{"findings": null}',
        '{"findings": ["oops"]}',
        json.dumps({"findings": [{**_BASE, "severity": "weird"}]}),
        json.dumps({"findings": [{**_BASE, "description": ""}]}),
        '{"findings": [{"severity": "high", "location": "", "recommendation": ""}]}',
        "not json",
        "[]",
    ],
)
def test_malformed_findings_raise(text: str) -> None:
    with pytest.raises(ar.ReviewProtocolError):
        ar.parse_findings(text, "skeptic")


@pytest.mark.parametrize(
    "decisions",
    [
        [{"id": "S1", "status": "maybe"}],  # 取值不在三类之内
        [{"id": "S1", "accept": True}],  # 旧格式不再接受
        [{"id": "S1", "status": "confirmed"}, {"id": "S1", "status": "rejected"}],  # 重复
        [{"id": "S1", "status": "confirmed"}, {"id": "X9", "status": "confirmed"}],  # 未知编号
        [],  # 漏判
        [{"id": "S1", "status": "rejected"}],  # 不成立没有理由
        [{"id": "S1", "status": "needs_verification", "reason": "   "}],  # 待验证没有理由
        [{"id": "S1", "status": "confirmed", "reason": 1}],  # 理由类型错误
    ],
)
def test_malformed_decisions_raise(decisions: list[object]) -> None:
    with pytest.raises(ar.ReviewProtocolError):
        ar.parse_decisions(json.dumps({"decisions": decisions}), ["S1"])


def _finding(fid: str, sev: str) -> object:
    return ar.Finding(fid, "skeptic", sev, "x", "d", "r")


def test_verdicts() -> None:
    high, low = _finding("S1", "high"), _finding("S2", "low")
    accept = {"S1": ar.Decision("S1", "confirmed", ""), "S2": ar.Decision("S2", "confirmed", "")}
    reject = {"S1": ar.Decision("S1", "rejected", "误报"), "S2": accept["S2"]}
    pending = {"S1": ar.Decision("S1", "needs_verification", "缺调用方"), "S2": accept["S2"]}
    assert ar.decide_verdict([low], {"S2": accept["S2"]}, []) == "PASS"
    assert ar.decide_verdict([high, low], accept, []) == "REJECT"
    assert ar.decide_verdict([high, low], reject, []) == "CONTESTED"
    assert ar.decide_verdict([high, low], pending, []) == "CONTESTED"
    assert ar.decide_verdict([], {}, ["boom"]) == "ERROR"


def test_confirmed_critical_rejects_and_medium_never_blocks() -> None:
    crit, med = _finding("S1", "critical"), _finding("S2", "medium")
    ok = {"S1": ar.Decision("S1", "confirmed", ""), "S2": ar.Decision("S2", "confirmed", "")}
    assert ar.decide_verdict([crit, med], ok, []) == "REJECT"
    assert ar.decide_verdict([med], {"S2": ok["S2"]}, []) == "PASS"


def test_comment_uses_five_section_format() -> None:
    f = ar.Finding("S1", "skeptic", "high", "a.py:1", "问题", "建议")
    d = {"S1": ar.Decision("S1", "needs_verification", "缺少调用方上下文")}
    body = ar.render_comment(ar.ReviewResult("CONTESTED", "", [f], d), "m")
    for heading in ("1. GPT 审查结果", "2. 意见处理", "3. 修复情况", "4. 验证情况", "5. 最终结论"):
        assert heading in body
    assert "High 1" in body
    assert "S1（待验证）" in body


def test_doc_only_change_skips_review() -> None:
    def no_chat(_: list[dict[str, str]]) -> str:
        raise AssertionError("纯文档改动不应调用模型")

    result = ar.run_review(
        "意图",
        "原则",
        _file_diff("docs/x.md", 3),
        no_chat,
        scan=_ok_scan,
        personal_check=_no_personal,
    )
    assert result.verdict == "PASS"
    assert "跳过" in result.summary


@pytest.mark.parametrize("path", ["AGENTS.md", ".claude/skills/a/SKILL.md", ".github/x.md", "a.py"])
def test_agent_instructions_are_not_low_risk(path: str) -> None:
    assert not ar.is_low_risk_doc(path)


def test_run_review_end_to_end_with_fake_model() -> None:
    calls: list[str] = []

    def fake_chat(messages: list[dict[str, str]]) -> str:
        system = messages[0]["content"]
        calls.append(system[:6])
        if "主审" in system:
            assert "被审查的 diff" in messages[1]["content"]  # 主审能看到代码
            return json.dumps(
                {"decisions": [{"id": "S1", "status": "confirmed", "reason": "真实问题"}]}
            )
        return json.dumps(
            {
                "findings": [
                    {
                        "severity": "high",
                        "location": "a.py:1",
                        "description": "泄露密钥",
                        "recommendation": "用 SecretStr",
                    }
                ]
            }
        )

    result = ar.run_review(
        "意图",
        "原则",
        _file_diff("src/a.py", 5),
        fake_chat,
        scan=_ok_scan,
        personal_check=_no_personal,
    )
    assert result.verdict == "REJECT"
    assert len(calls) == 2  # 1 个审查员 + 1 次主审
    body = ar.render_comment(result, "test-model", "abcdef1234")
    assert body.startswith(ar.COMMENT_MARKER)
    assert "REJECT" in body
    assert "泄露密钥" in body
    assert "abcdef1" in body


def test_malformed_reviewer_output_is_error_not_pass() -> None:
    result = ar.run_review(
        "i", "p", _file_diff("a.py", 3), lambda _: "{}", scan=_ok_scan, personal_check=_no_personal
    )
    assert result.verdict == "ERROR"


def test_reviewer_failure_is_error() -> None:
    def broken(_: list[dict[str, str]]) -> str:
        raise RuntimeError("down")

    assert (
        ar.run_review(
            "i", "p", _file_diff("a.py", 3), broken, scan=_ok_scan, personal_check=_no_personal
        ).verdict
        == "ERROR"
    )


def test_empty_diff_passes_without_calls() -> None:
    def never(_: list[dict[str, str]]) -> str:
        raise AssertionError("不应调用模型")

    result = ar.run_review(
        "i", "p", _file_diff("docs/logo.png", 3), never, scan=_ok_scan, personal_check=_no_personal
    )
    assert result.verdict == "PASS"


def _never_chat(_: list[dict[str, str]]) -> str:
    raise AssertionError("不应向外部模型发送任何内容")


def test_oversized_diff_is_error_without_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar, "MAX_DIFF_CHARS", 200)
    result = ar.run_review(
        "i", "p", _file_diff("a.py", 100), _never_chat, scan=_ok_scan, personal_check=_no_personal
    )
    assert result.verdict == "ERROR"
    assert "拆分" in result.errors[0]


def test_secret_in_material_blocks_sending() -> None:
    seen: list[str] = []

    def scan(material: str) -> list[str]:
        seen.append(material)
        return ["第 3 行：generic-api-key"]

    diff = _file_diff("a.py", 3) + "-OLD_KEY=deleted-line-secret\n"
    result = ar.run_review(
        "PR 描述", "p", diff, _never_chat, scan=scan, personal_check=_no_personal
    )
    assert result.verdict == "ERROR"
    assert "未向外部模型发送" in result.errors[0]
    # 扫的是实际要发出的全部材料
    assert "PR 描述" in seen[0]
    assert "deleted-line-secret" in seen[0]
    assert "deleted-line-secret" not in ar.render_comment(result, "m")  # 报告不含原文


def test_personal_data_path_blocks_sending() -> None:
    result = ar.run_review(
        "i",
        "p",
        _file_diff("workspace/topics.csv", 2),
        _never_chat,
        scan=_ok_scan,
        personal_check=ar._personal_data_paths,
    )
    assert result.verdict == "ERROR"
    assert any("workspace/topics.csv" in e for e in result.errors)


def test_scanner_failure_is_error() -> None:
    def broken_scan(_: str) -> list[str]:
        raise RuntimeError("未找到 gitleaks")

    result = ar.run_review(
        "i", "p", _file_diff("a.py", 3), _never_chat, scan=broken_scan, personal_check=_no_personal
    )
    assert result.verdict == "ERROR"


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="需要 gitleaks")
def test_gitleaks_scan_detects_and_redacts() -> None:
    scan = ar.gitleaks_scan(None)
    key = "AIzaSy" + "D-1234567890abcdefghijklmnopqrstu"
    hits = scan(f"line1\nGOOGLE_KEY={key}\n")
    assert hits
    assert all(key not in h for h in hits)
    assert scan("nothing here\n") == []


@pytest.mark.parametrize("url", ["http://api.openai.com/v1", "ftp://x/v1", "https:///v1"])
def test_endpoint_must_be_https(url: str) -> None:
    with pytest.raises(ValueError, match="https"):
        ar.make_openai_chat(ar.Secret("sk-test"), "m", url)


def test_redirects_are_not_followed() -> None:
    handler = ar._NoRedirect()
    assert handler.redirect_request() is None


def test_redact() -> None:
    assert ar._redact("key sk-abc123 here", [ar.Secret("sk-abc123")]) == "key *** here"


def test_main_fork_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("GITHUB_TOKEN", "GITHUB_STEP_SUMMARY", "GITHUB_REPOSITORY", "PR_NUMBER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("IS_FORK", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-used")
    assert ar.main() == 1
    captured = capsys.readouterr()
    assert "verdict=ERROR" in captured.out
    assert "fork" in captured.out
    assert "sk-should-not-be-used" not in captured.out + captured.err


def test_main_without_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in (
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "GITHUB_STEP_SUMMARY",
        "GITHUB_REPOSITORY",
        "PR_NUMBER",
        "IS_FORK",
    ):
        monkeypatch.delenv(k, raising=False)
    assert ar.main() == 1
    assert "verdict=ERROR" in capsys.readouterr().out


class _FakeComments:
    """模拟 GitHub 评论接口：记录 PATCH / POST，支持分页。"""

    def __init__(self, pages: list[list[dict[str, object]]]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str]] = []

    def urlopen(self, req: object, timeout: int = 0) -> object:
        import io
        import urllib.parse

        url, method = req.full_url, req.get_method()  # type: ignore[attr-defined]
        self.calls.append((method, url))
        if method == "GET":
            page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["page"][0])
            data = self.pages[page - 1] if page <= len(self.pages) else []
        else:
            data = {}
        resp = io.BytesIO(json.dumps(data).encode("utf-8"))
        resp.__enter__ = lambda: resp  # type: ignore[method-assign]
        resp.__exit__ = lambda *a: None  # type: ignore[method-assign]
        return resp

    open = urlopen  # build_opener(...).open 与 urlopen 同签名


def _patch_opener(monkeypatch: pytest.MonkeyPatch, fake: object) -> list[tuple[object, ...]]:
    seen: list[tuple[object, ...]] = []

    def build_opener(*handlers: object) -> object:
        seen.append(handlers)
        return fake

    monkeypatch.setattr(ar.urllib.request, "build_opener", build_opener)
    return seen


def _comment(i: int, login: str, body: str) -> dict[str, object]:
    return {"url": f"https://api.github.com/c/{i}", "user": {"login": login}, "body": body}


def test_upsert_finds_own_comment_on_second_page_and_ignores_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page1 = [_comment(i, "someone", "filler") for i in range(99)]
    page1.append(
        _comment(99, "someone", f"引用一下 {ar.COMMENT_MARKER} 这个标记")
    )  # 用户引用，不是我们的
    page2 = [_comment(100, ar.BOT_LOGIN, ar.COMMENT_MARKER + "\n旧结论")]
    fake = _FakeComments([page1, page2])
    handlers = _patch_opener(monkeypatch, fake)
    ar.upsert_pr_comment("o/r", "1", ar.Secret("t"), "新结论")
    writes = [c for c in fake.calls if c[0] != "GET"]
    assert writes == [("PATCH", "https://api.github.com/c/100")]
    assert handlers == [(ar._NoRedirect,)]  # 带令牌的请求不跟随重定向


def test_upsert_creates_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeComments([[_comment(1, "someone", "hi")]])
    _patch_opener(monkeypatch, fake)
    ar.upsert_pr_comment("o/r", "1", ar.Secret("t"), "新结论")
    assert [c[0] for c in fake.calls if c[0] != "GET"] == ["POST"]


def test_lockfile_changes_are_summarized_not_dropped() -> None:
    lock = (
        "diff --git a/uv.lock b/uv.lock\n--- a/uv.lock\n+++ b/uv.lock\n@@ -1,4 +1,4 @@\n"
        " [[package]]\n"
        '-name = "requests"\n-version = "2.31.0"\n'
        '+name = "requests"\n+version = "9.9.9"\n'
        '+source = { registry = "https://evil.example.com/simple" }\n'
        '+sdist = { hash = "sha256:abc" }\n'
    )
    out = ar.filter_diff(lock)
    kept = out.splitlines()
    assert '+version = "9.9.9"' in kept  # 依赖变更送审
    assert '+source = { registry = "https://evil.example.com/simple" }' in kept
    assert "sdist" not in out  # 其余噪声去掉


def test_unparseable_path_blocks_sending() -> None:
    diff = (
        'diff --git "a/odd\\tpath" "b/odd\\tpath"\n'
        '--- "a/odd\\tpath"\n+++ "b/odd\\tpath"\n@@ -0,0 +1 @@\n+x\n'
    )
    result = ar.run_review("i", "p", diff, _never_chat, scan=_ok_scan, personal_check=_no_personal)
    assert result.verdict == "ERROR"
    assert any("无法解析" in e for e in result.errors)


def test_principle_shown_in_comment() -> None:
    f = ar.Finding("S1", "skeptic", "high", "a.py:1", "问题", "建议", "make-operations-idempotent")
    result = ar.ReviewResult(
        "REJECT", "", findings=[f], decisions={"S1": ar.Decision("S1", "confirmed", "")}
    )
    assert "原则：make-operations-idempotent" in ar.render_comment(result, "m")


class _FakeOpener:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def open(self, req: object, timeout: int = 0) -> object:
        import io

        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        resp = io.BytesIO(json.dumps(outcome).encode("utf-8"))
        resp.__enter__ = lambda: resp  # type: ignore[method-assign]
        resp.__exit__ = lambda *a: None  # type: ignore[method-assign]
        return resp


def _http_error(code: int) -> Exception:
    return ar.urllib.error.HTTPError("https://x", code, "err", {}, None)  # type: ignore[arg-type]


def _ok(content: object) -> dict[str, object]:
    return {"choices": [{"message": {"content": content}}]}


@pytest.fixture
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar.time, "sleep", lambda _: None)


@pytest.mark.usefixtures("_no_sleep")
@pytest.mark.parametrize(
    ("outcomes", "expected_calls", "ok"),
    [
        ([_http_error(429), _http_error(503), _ok("{}")], 3, True),  # 可重试错误后成功
        ([_http_error(302)], 1, False),  # 重定向不跟随、不重试
        ([_http_error(401)], 1, False),  # 其他 4xx 不重试
        ([_http_error(500)] * 3, 3, False),  # 重试用尽
        ([ConnectionResetError(), _ok("{}")], 2, True),  # 连接被重置
        ([ar.http.client.IncompleteRead(b""), _ok("{}")], 2, True),  # 响应读到一半断开
        ([json.JSONDecodeError("x", "", 0), _ok("{}")], 2, True),  # 响应体被截断
    ],
)
def test_chat_retry_policy(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[object], expected_calls: int, ok: bool
) -> None:
    opener = _FakeOpener(list(outcomes))
    monkeypatch.setattr(ar.urllib.request, "build_opener", lambda *_: opener)
    chat = ar.make_openai_chat(ar.Secret("sk-secret-in-test-123"), "m")
    if ok:
        assert chat([]) == "{}"
    else:
        with pytest.raises(RuntimeError) as ei:
            chat([])
        assert "sk-secret-in-test-123" not in str(ei.value)
    assert opener.calls == expected_calls


@pytest.mark.usefixtures("_no_sleep")
def test_chat_missing_content_is_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _FakeOpener([_ok(None)])
    monkeypatch.setattr(ar.urllib.request, "build_opener", lambda *_: opener)
    with pytest.raises(ar.ReviewProtocolError):
        ar.make_openai_chat(ar.Secret("k"), "m")([])


@pytest.mark.usefixtures("_no_sleep")
def test_main_publish_failure_fails_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("IS_FORK", "false")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak-456")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_token_should_not_leak")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", "1")
    monkeypatch.setenv("BASE_SHA", "a")
    monkeypatch.setenv("HEAD_SHA", "b")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(ar, "_git_diff", lambda *a: "")  # 空 diff → PASS

    def fail(*_: object) -> None:
        raise OSError("network down")

    monkeypatch.setattr(ar, "upsert_pr_comment", fail)
    monkeypatch.setattr(ar, "record_backlog", lambda *a: None)
    assert ar.main() == 1  # 结论是 PASS，但评论没发出去，检查仍失败
    captured = capsys.readouterr()
    written = summary.read_text(encoding="utf-8")
    assert "published=False" in captured.out
    assert "发布失败" in written
    for secret in ("sk-should-not-leak-456", "ghs_token_should_not_leak"):
        assert secret not in captured.out + captured.err + written


def test_rename_out_of_workspace_is_blocked(tmp_path: Path) -> None:
    """把 workspace/ 下的文件改名移出，旧路径和内容也不能被发送。"""
    import subprocess

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "notes.md").write_text("私人笔记\n" * 5, encoding="utf-8")
    git("add", "-f", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "docs").mkdir()
    git("mv", "workspace/notes.md", "docs/notes.md")
    git("commit", "-qm", "rename")
    head = git("rev-parse", "HEAD")

    diff = ar._git_diff(str(tmp_path), base, head)
    result = ar.run_review(
        "i", "p", diff, _never_chat, scan=_ok_scan, personal_check=ar._personal_data_paths
    )
    assert result.verdict == "ERROR"
    assert any("workspace/notes.md" in e for e in result.errors)


@pytest.mark.parametrize(
    ("header_and_lines", "expected"),
    [
        # 路径里含 " b/"：从文件头切分会得到 y.md，必须从 ---/+++ 行取完整路径
        (
            "diff --git a/workspace/x b/y.md b/workspace/x b/y.md\n"
            "--- a/workspace/x b/y.md\n+++ b/workspace/x b/y.md\n",
            ["workspace/x b/y.md"],
        ),
        ("diff --git a/a b.md b/a b.md\n--- a/a b.md\t\n+++ b/a b.md\t\n", ["a b.md"]),
        (
            "diff --git a/x.md b/x.md\ndeleted file mode 100644\n--- a/x.md\n+++ /dev/null\n",
            ["x.md"],
        ),
        (
            "diff --git a/bin.png b/bin.png\nBinary files a/bin.png and b/bin.png differ\n",
            ["bin.png"],
        ),
        ('diff --git "a/\\346.md" "b/\\346.md"\n--- "a/\\346.md"\n+++ "b/\\346.md"\n', ["?"]),
        ("diff --git a/x b/y b/z\nold mode 100644\nnew mode 100755\n", ["?"]),  # 不对称且无 ---/+++
    ],
)
def test_chunk_paths(header_and_lines: str, expected: list[str]) -> None:
    assert ar.chunk_paths(header_and_lines) == expected


def test_path_with_space_cannot_bypass_personal_check() -> None:
    diff = (
        "diff --git a/workspace/x b/y.md b/workspace/x b/y.md\n"
        "new file mode 100644\n--- /dev/null\n+++ b/workspace/x b/y.md\n@@ -0,0 +1 @@\n+私人\n"
    )
    result = ar.run_review(
        "i", "p", diff, _never_chat, scan=_ok_scan, personal_check=ar._personal_data_paths
    )
    assert result.verdict == "ERROR"
    assert any("workspace/x b/y.md" in e for e in result.errors)


def test_body_lines_are_not_parsed_as_file_headers() -> None:
    """正文里的 '+++ b/x.png' / '--- foo' 不能被当成文件头。"""
    chunk = (
        "diff --git a/src/evil.py b/src/evil.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/src/evil.py\n@@ -0,0 +1,3 @@\n"
        "+++ b/x.png\n+++ b/uv.lock\n--- foo\n"
    )
    assert ar.chunk_paths(chunk) == ["src/evil.py"]
    out = ar.filter_diff(chunk)
    assert "src/evil.py" in out  # 没有被当成图片丢掉
    assert "锁文件已摘要" not in out  # 也没有被当成锁文件摘要


def test_rejection_with_reason_is_accepted() -> None:
    d = ar.parse_decisions(
        json.dumps(
            {"decisions": [{"id": "S1", "status": "rejected", "reason": "第 3 行已有校验"}]}
        ),
        ["S1"],
    )
    assert d["S1"].accept is False
    assert d["S1"].reason == "第 3 行已有校验"


def test_secret_never_shows_in_text() -> None:
    s = ar.Secret("sk-very-secret-value")
    rendered = [repr(s), str(s), f"{s}", f"{s!r}", "%s" % (s,), str([s]), str({"k": s})]  # noqa: UP031 - 验证 % 格式化
    assert all("sk-very-secret-value" not in r for r in rendered)
    assert s.reveal() == "sk-very-secret-value"
    assert not ar.Secret("")


# ---------------------------------------------------------------- 待办记录（Medium / Low）


def _backlog_result() -> object:
    fs = [
        ar.Finding("S1", "skeptic", "high", "a.py:1", "高", "修"),
        ar.Finding("S2", "skeptic", "medium", "a.py:2", "中", "修"),
        ar.Finding("S3", "skeptic", "low", "a.py:3", "低-误报", "无"),
        ar.Finding("S4", "skeptic", "critical", "a.py:4", "待验证的严重问题", "补测试"),
    ]
    ds = {
        "S1": ar.Decision("S1", "confirmed", ""),
        "S2": ar.Decision("S2", "confirmed", ""),
        "S3": ar.Decision("S3", "rejected", "第 3 行已处理"),
        "S4": ar.Decision("S4", "needs_verification", "缺调用方"),
    }
    return ar.ReviewResult("REJECT", "", fs, ds)


def test_backlog_keeps_medium_low_and_pending_drops_rejected() -> None:
    ids = [f.id for f, _ in ar.backlog_items(_backlog_result())]
    assert ids == ["S2", "S4"]  # high 成立的走修复流程；不成立的 low 不进待办


class _FakeGitHub:
    def __init__(self, issues: list[dict[str, object]], comments: list[dict[str, object]]) -> None:
        self.issues, self.comments = issues, comments
        self.writes: list[tuple[str, str, dict[str, str] | None]] = []

    def __call__(self, url: str, method: str, data: dict[str, str] | None = None) -> object:
        if method == "GET":
            if "page=1" not in url:
                return []
            return self.comments if "/comments" in url else self.issues
        self.writes.append((method, url, data))
        return {"number": 7}


def test_record_backlog_creates_issue_and_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGitHub([], [])
    monkeypatch.setattr(ar, "_github", lambda _t: fake)
    ar.record_backlog("o/r", "12", ar.Secret("t"), _backlog_result(), "abcdef1")
    methods = [(m, u.rsplit("/", 2)[-2:]) for m, u, _ in fake.writes]
    assert methods == [("POST", ["r", "issues"]), ("POST", ["7", "comments"])]
    body = fake.writes[1][2]
    assert body is not None
    assert body["body"].startswith(ar.BACKLOG_MARKER + " pr=12\n")


def test_record_backlog_updates_own_comment_for_same_pr_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue = {"number": 7, "title": ar.BACKLOG_TITLE}
    comments = [
        _comment(1, ar.BOT_LOGIN, f"{ar.BACKLOG_MARKER} pr=123\n别的 PR"),
        _comment(2, ar.BOT_LOGIN, f"{ar.BACKLOG_MARKER} pr=12\n旧条目"),
    ]
    fake = _FakeGitHub([issue], comments)
    monkeypatch.setattr(ar, "_github", lambda _t: fake)
    clean = ar.ReviewResult("PASS", "")
    ar.record_backlog("o/r", "12", ar.Secret("t"), clean, "abcdef1")
    assert [(m, u) for m, u, _ in fake.writes] == [("PATCH", "https://api.github.com/c/2")]


def test_record_backlog_noop_when_nothing_to_record(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGitHub([], [])
    monkeypatch.setattr(ar, "_github", lambda _t: fake)
    ar.record_backlog("o/r", "12", ar.Secret("t"), ar.ReviewResult("PASS", ""), "abcdef1")
    assert fake.writes == []


# ---------------------------------------------------------------- 主审驳回与辩论


class _Debate:
    """按提示词路由的假模型：审查员报一条发现；主审、答辩按脚本回答。"""

    def __init__(
        self,
        first: dict[str, str],
        rebuttals: list[str],
        rejudges: list[dict[str, str]],
        severity: str = "high",
    ) -> None:
        self.first, self.rebuttals, self.rejudges = first, list(rebuttals), list(rejudges)
        self.severity = severity
        self.calls: list[str] = []

    def __call__(self, messages: list[dict[str, str]]) -> str:
        system = messages[0]["content"]
        if "提出了异议" in system:
            self.calls.append("rebuttal")
            pos = self.rebuttals.pop(0)
            return json.dumps(
                {"responses": [{"id": "S1", "position": pos, "argument": "第 2 行没有校验"}]}
            )
        if "你是主审" in system:
            if "上一轮的分歧" in messages[1]["content"]:
                self.calls.append("rejudge")
                return json.dumps({"decisions": [{"id": "S1", **self.rejudges.pop(0)}]})
            self.calls.append("judge")
            return json.dumps({"decisions": [{"id": "S1", **self.first}]})
        self.calls.append("review")
        finding = {
            "severity": self.severity,
            "location": "src/a.py:2",
            "description": "问题",
            "recommendation": "修",
        }
        return json.dumps({"findings": [finding]})


def _debate_run(fake: _Debate, rounds: int = 3) -> object:
    return ar.run_review(
        "意图",
        "原则",
        _file_diff("src/a.py", 3),
        fake,
        scan=_ok_scan,
        personal_check=_no_personal,
        max_debate_rounds=rounds,
    )


def _sole(result: object) -> object:
    assert len(result.findings) == 1  # type: ignore[attr-defined]
    fid = result.findings[0].id  # type: ignore[attr-defined]
    return result.decisions[fid]  # type: ignore[attr-defined]


def _rejected() -> dict[str, str]:
    return {"status": "rejected", "reason": "第 3 行已有校验"}


def test_judge_rejection_accepted_by_reviewer_is_agreement() -> None:
    fake = _Debate(_rejected(), ["withdraw"], [])
    result = _debate_run(fake)
    assert result.verdict == "CONTESTED"  # type: ignore[attr-defined]
    assert _sole(result).status == "rejected"  # type: ignore[attr-defined]
    assert fake.calls.count("rebuttal") == 1


def test_reviewer_rebuttal_can_flip_judge() -> None:
    fake = _Debate(_rejected(), ["maintain"], [{"status": "confirmed", "reason": "反证不成立"}])
    result = _debate_run(fake)
    assert result.verdict == "REJECT"  # type: ignore[attr-defined]
    assert "改判" in " ".join(_sole(result).trail)  # type: ignore[attr-defined]


def test_unresolved_blocking_dispute_escalates_after_max_rounds() -> None:
    fake = _Debate(_rejected(), ["maintain"] * 2, [_rejected()] * 2)
    result = _debate_run(fake, rounds=2)
    assert result.verdict == "ESCALATE"  # type: ignore[attr-defined]
    assert _sole(result).status == "disputed"  # type: ignore[attr-defined]
    assert fake.calls.count("rebuttal") == 2  # 有上限，不无限循环
    assert [f.id for f, _ in ar.backlog_items(result)] == ["S1"]  # type: ignore[arg-type]
    body = ar.render_comment(result, "m")  # type: ignore[arg-type]
    assert "需所有者裁决的分歧：S1" in body


def test_agreed_downgrade_unblocks() -> None:
    first = {"status": "confirmed", "reason": "成立但影响有限", "severity": "medium"}
    result = _debate_run(_Debate(first, ["withdraw"], []))
    assert result.verdict == "PASS"  # type: ignore[attr-defined]
    assert "high→medium" in ar.render_comment(result, "m")  # type: ignore[arg-type]


def test_unresolved_severity_dispute_escalates() -> None:
    first = {"status": "confirmed", "reason": "影响有限", "severity": "medium"}
    fake = _Debate(first, ["maintain"], [first])
    result = _debate_run(fake, rounds=1)
    assert result.verdict == "ESCALATE"  # type: ignore[attr-defined]
    d = _sole(result)
    assert d.status == "disputed"  # type: ignore[attr-defined]
    assert "仅严重度有分歧" in d.trail[-1]  # type: ignore[attr-defined]
    assert [f.id for f, _ in ar.backlog_items(result)] == ["S1"]  # type: ignore[arg-type]


def test_rebuttals_go_to_original_lens_in_batches() -> None:
    findings = [
        ar.Finding(f"{p}{i}", lens, "high", "a", "d", "r")
        for p, lens in (("S", "skeptic"), ("A", "architect"))
        for i in range(14)
    ]
    first = {f.id: ar.Decision(f.id, "rejected", "误报") for f in findings}
    batches: list[tuple[str, int]] = []

    def reviewer(messages: list[dict[str, str]]) -> str:
        ids = re.findall(r"id=([SA]\d+)", messages[1]["content"])
        lens = "Skeptic" if "Skeptic" in messages[0]["content"] else "Architect"
        batches.append((lens, len(ids)))
        return json.dumps(
            {"responses": [{"id": i, "position": "withdraw", "argument": ""} for i in ids]}
        )

    def judge(_: list[dict[str, str]]) -> str:
        raise AssertionError("全部撤回，不需要复判")

    out = ar.debate("i", "p", "d", findings, first, reviewer=reviewer, judge=judge)
    assert all(d.status == "rejected" for d in out.values())
    assert batches == [("Skeptic", 12), ("Skeptic", 2), ("Architect", 12), ("Architect", 2)]


def test_rejudge_sees_whole_trail() -> None:
    f = ar.Finding("S1", "skeptic", "high", "a", "d", "r")
    d = ar.Decision("S1", "rejected", "不可达", trail=("第1轮审查员坚持（调用路径可达）",))
    content = ar.build_rejudge_messages("i", "p", "diff", [(f, d, "会损坏数据")])[1]["content"]
    assert "调用路径可达" in content
    assert "会损坏数据" in content


def test_downgrade_needs_reason() -> None:
    item = {"id": "S1", "status": "confirmed", "reason": "", "severity": "medium"}
    with pytest.raises(ar.ReviewProtocolError, match="理由"):
        ar.parse_decisions(json.dumps({"decisions": [item]}), ["S1"], {"S1": "high"})


def test_trail_keeps_arguments_for_owner_and_next_round() -> None:
    fake = _Debate(_rejected(), ["maintain"], [_rejected()])
    result = _debate_run(fake, rounds=1)
    trail = " ".join(_sole(result).trail)  # type: ignore[attr-defined]
    assert "第 2 行没有校验" in trail  # 审查员论据
    assert "第 3 行已有校验" in trail  # 主审理由
    assert trail.startswith("主审初判不成立")  # 初判理由不因改判而丢失
    assert "第 2 行没有校验" in ar.render_comment(result, "m")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "item",
    [
        {"id": "S1", "status": "rejected", "reason": "误报", "severity": "medium"},  # 非成立不能调
        {"id": "S1", "status": "confirmed", "reason": "", "severity": "critical"},  # 不能上调
    ],
)
def test_severity_adjustment_rules(item: dict[str, str]) -> None:
    with pytest.raises(ar.ReviewProtocolError):
        ar.parse_decisions(json.dumps({"decisions": [item]}), ["S1"], {"S1": "high"})


def test_same_severity_is_not_an_adjustment() -> None:
    item = {"id": "S1", "status": "confirmed", "reason": "", "severity": "high"}
    d = ar.parse_decisions(json.dumps({"decisions": [item]}), ["S1"], {"S1": "high"})
    assert d["S1"].severity is None


def test_judge_is_called_in_batches() -> None:
    findings = [ar.Finding(f"S{i}", "skeptic", "low", "a", "d", "r") for i in range(30)]
    calls: list[int] = []

    def judge(messages: list[dict[str, str]]) -> str:
        ids = re.findall(r"id=(S\d+)", messages[1]["content"])
        calls.append(len(ids))
        return json.dumps(
            {"decisions": [{"id": i, "status": "confirmed", "reason": ""} for i in ids]}
        )

    out = ar.judge_in_batches(
        judge, lambda b: ar.build_judge_messages("i", "p", b, "d"), findings, lambda f: f
    )
    assert len(out) == 30
    assert calls == [12, 12, 6]


def test_confirmed_needs_no_debate() -> None:
    fake = _Debate({"status": "confirmed", "reason": ""}, [], [])
    _debate_run(fake)
    assert "rebuttal" not in fake.calls


@pytest.mark.parametrize(
    "responses",
    [
        [],
        [{"id": "S1", "position": "maybe", "argument": "x"}],
        [{"id": "S1", "position": "maintain", "argument": ""}],  # 坚持必须给理由
        [{"id": "X9", "position": "withdraw", "argument": ""}],
    ],
)
def test_parse_responses_rejects_bad_output(responses: list[dict[str, str]]) -> None:
    with pytest.raises(ar.ReviewProtocolError):
        ar.parse_responses(json.dumps({"responses": responses}), ["S1"])


def test_judge_severity_must_be_known() -> None:
    bad = {"decisions": [{"id": "S1", "status": "confirmed", "reason": "", "severity": "huge"}]}
    with pytest.raises(ar.ReviewProtocolError):
        ar.parse_decisions(json.dumps(bad), ["S1"])


class _Resp:
    def __init__(self, body: dict[str, object]) -> None:
        self._b = json.dumps(body).encode("utf-8")

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self._b


def test_anthropic_chat_sends_system_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, object]] = []

    class _Opener:
        def open(self, req: object, timeout: float) -> _Resp:
            sent.append(json.loads(req.data))  # type: ignore[attr-defined]
            assert req.get_header("X-api-key") == "k"  # type: ignore[attr-defined]
            return _Resp({"content": [{"type": "text", "text": '{"decisions": []}'}]})

    monkeypatch.setattr(ar.urllib.request, "build_opener", lambda *_: _Opener())
    chat = ar.make_anthropic_chat(ar.Secret("k"), "claude-x")
    out = chat([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}])
    assert out == '{"decisions": []}'
    assert sent[0]["messages"] == [{"role": "user", "content": "U"}]
    assert str(sent[0]["system"]).startswith("S")


def test_anthropic_chat_failure_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Opener:
        def open(self, req: object, timeout: float) -> _Resp:
            raise ar.urllib.error.HTTPError("u", 401, "no", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(ar.urllib.request, "build_opener", lambda *_: _Opener())
    with pytest.raises(RuntimeError) as e:
        ar.make_anthropic_chat(ar.Secret("sk-ant-secret"), "m")([{"role": "user", "content": "U"}])
    assert "sk-ant-secret" not in str(e.value)


def test_anthropic_truncated_output_is_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Opener:
        def open(self, req: object, timeout: float) -> _Resp:
            return _Resp({"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{"}]})

    monkeypatch.setattr(ar.urllib.request, "build_opener", lambda *_: _Opener())
    with pytest.raises(ar.ReviewProtocolError, match="截断"):
        ar.make_anthropic_chat(ar.Secret("k"), "m")([{"role": "user", "content": "U"}])


def test_debate_stops_when_time_budget_is_short() -> None:
    fake = _Debate(_rejected(), ["maintain"], [_rejected()])
    f = ar.Finding("S1", "skeptic", "high", "a", "d", "r")
    first = {"S1": ar.Decision("S1", "rejected", "误报")}
    out = ar.debate(
        "i", "p", "d", [f], first, reviewer=fake, judge=fake, deadline=100.0, clock=lambda: 50.0
    )
    assert out["S1"].status == "disputed"
    assert "时间预算用尽" in out["S1"].trail[-1]
    assert fake.calls == []  # 时间不够一整轮，不再调用模型


@pytest.mark.parametrize(
    "body", [[], {"content": "x"}, {"content": [{"type": "text", "text": 1}]}, {"content": [1]}]
)
def test_anthropic_bad_shape_is_protocol_error(body: object) -> None:
    with pytest.raises(ar.ReviewProtocolError):
        ar._anthropic_text(body)
