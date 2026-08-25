"""技能分发安装器单测：全部在 tmp_path 造假仓库，git 取 commit 的 subprocess 一律 mock。"""

from __future__ import annotations

import json
import subprocess

import pytest

from tools import skill_installer as si

FAKE_COMMIT = "0123456789abcdef0123456789abcdef01234567"

TEXT_WITH_PLACEHOLDER = (
    "# alpha 技能\n\n```powershell\n<python> .claude/skills/alpha/helper.py --check\n```\n"
)
BINARY_BLOB = b"\x89PNG\x00\x00<python>\x00\xff\xfe"


def _fake_git(ls_files=""):
    """按子命令分派的假 git：rev-parse 给假 HEAD，ls-files 给指定跟踪列表。"""

    def fake_run(cmd, **kwargs):
        stdout = ls_files if "ls-files" in cmd else FAKE_COMMIT + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return fake_run


@pytest.fixture(autouse=True)
def mock_git(monkeypatch):
    """禁止真的调 git。默认 ls-files 返回空 → 入库性校验按「无信号」静默跳过。"""
    runner = _fake_git()
    monkeypatch.setattr(si.subprocess, "run", runner)
    return runner


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


DISTRIBUTION = {
    "version": "test-1",
    "profiles": {
        "authoring": {
            "description": "写任务",
            "skills": ["alpha"],
            "commands": ["alpha-cmd"],
        },
        "lint": {"description": "体检", "skills": ["beta"], "commands": []},
        "full": {
            "description": "全部",
            "includes": ["authoring", "lint"],
            "skills": [],
            "commands": [],
        },
    },
}


@pytest.fixture
def source_repo(tmp_path):
    """假源仓库：alpha（含占位符文本 + 二进制附件）、beta、未收录的 gamma、一个命令。"""
    root = tmp_path / "src"
    claude = root / ".claude"
    _write(claude / "distribution.json", json.dumps(DISTRIBUTION, ensure_ascii=False, indent=2))
    _write(claude / "skills" / "alpha" / "SKILL.md", TEXT_WITH_PLACEHOLDER)
    _write(claude / "skills" / "alpha" / "helper.py", "print('alpha')\n")
    _write(claude / "skills" / "alpha" / "assets" / "logo.bin", BINARY_BLOB)
    _write(claude / "skills" / "alpha" / "__pycache__" / "helper.cpython-311.pyc", b"junk")
    _write(claude / "skills" / "beta" / "SKILL.md", "# beta\n")
    _write(claude / "skills" / "gamma" / "SKILL.md", "# gamma 未被任何档位收录\n")
    _write(claude / "commands" / "alpha-cmd.md", "run <python> now\n")
    return root


@pytest.fixture
def target_repo(tmp_path):
    root = tmp_path / "dst"
    root.mkdir()
    return root


ALPHA_FILES = {
    ".claude/skills/alpha/SKILL.md",
    ".claude/skills/alpha/assets/logo.bin",
    ".claude/skills/alpha/helper.py",
    ".claude/commands/alpha-cmd.md",
}
BETA_FILES = {".claude/skills/beta/SKILL.md"}


# --------------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------------- #


def test_scan_assets_skips_pycache(source_repo):
    assets = si.scan_assets(source_repo)
    assert set(assets["skills"]) == {"alpha", "beta", "gamma"}
    assert all("__pycache__" not in f for f in assets["skills"]["alpha"])
    assert assets["commands"]["alpha-cmd"] == [".claude/commands/alpha-cmd.md"]


def test_list_profiles_expands_includes(source_repo):
    report = si.list_profiles(source_repo)
    names = {entry["name"]: entry for entry in report["profiles"]}
    assert names["full"]["skills"] == ["alpha", "beta"]
    assert names["full"]["commands"] == ["alpha-cmd"]
    assert names["authoring"]["file_count"] == 4


def test_list_warns_on_asset_not_in_any_profile(source_repo):
    report = si.list_profiles(source_repo)
    assert any("gamma" in w and "未被任何档位收录" in w for w in report["warnings"])


def test_list_warns_on_declared_but_missing_asset(source_repo):
    dist = json.loads((source_repo / ".claude" / "distribution.json").read_text(encoding="utf-8"))
    dist["profiles"]["lint"]["skills"].append("nope")
    _write(source_repo / ".claude" / "distribution.json", json.dumps(dist, ensure_ascii=False))
    report = si.list_profiles(source_repo)
    assert any("skills/nope" in w and "不存在" in w for w in report["warnings"])
    entry = next(e for e in report["profiles"] if e["name"] == "lint")
    assert entry["missing"] == ["skills/nope"]


def test_local_only_assets_are_not_warnings(source_repo):
    dist = json.loads((source_repo / ".claude" / "distribution.json").read_text(encoding="utf-8"))
    dist["local_only"] = {"skills": ["gamma"], "commands": []}
    _write(source_repo / ".claude" / "distribution.json", json.dumps(dist, ensure_ascii=False))
    report = si.list_profiles(source_repo)
    assert report["local_only"] == ["skills/gamma"]
    assert not any("gamma" in w for w in report["warnings"])


def test_local_only_conflicting_with_profile_warns(source_repo):
    dist = json.loads((source_repo / ".claude" / "distribution.json").read_text(encoding="utf-8"))
    dist["local_only"] = {"skills": ["alpha"], "commands": []}
    _write(source_repo / ".claude" / "distribution.json", json.dumps(dist, ensure_ascii=False))
    report = si.list_profiles(source_repo)
    assert any("alpha" in w and "二选一" in w for w in report["warnings"])


ALL_TRACKED = "\n".join(
    sorted(
        ALPHA_FILES
        | BETA_FILES
        | {".claude/distribution.json", ".claude/skills/alpha/assets/logo.bin"}
    )
)


def test_list_warns_when_profile_asset_is_not_tracked(source_repo, monkeypatch):
    """alpha 配了档位却没入库（gitignore 漏白名单）→ 报警告。"""
    tracked = "\n".join(sorted(BETA_FILES | {".claude/distribution.json"}))
    monkeypatch.setattr(si.subprocess, "run", _fake_git(tracked))
    report = si.list_profiles(source_repo)
    assert report["git_tracking_checked"] is True
    assert any(
        "skills/alpha" in w and "已配档位但未入库" in w for w in report["warnings"]
    ), report["warnings"]
    assert any("commands/alpha-cmd" in w and "已配档位但未入库" in w for w in report["warnings"])
    # 已入库的 beta 不该被点名
    assert not any("skills/beta" in w for w in report["warnings"])


def test_list_warns_when_local_only_asset_is_tracked(source_repo, monkeypatch):
    """gamma 声明为本地资产却已入库 → 报「二选一」。"""
    dist = json.loads((source_repo / ".claude" / "distribution.json").read_text(encoding="utf-8"))
    dist["local_only"] = {"skills": ["gamma"], "commands": []}
    _write(source_repo / ".claude" / "distribution.json", json.dumps(dist, ensure_ascii=False))
    tracked = ALL_TRACKED + "\n.claude/skills/gamma/SKILL.md\n"
    monkeypatch.setattr(si.subprocess, "run", _fake_git(tracked))
    report = si.list_profiles(source_repo)
    assert any("skills/gamma" in w and "二选一" in w for w in report["warnings"])
    assert not any("已配档位但未入库" in w for w in report["warnings"])


def test_list_all_tracked_produces_no_tracking_warning(source_repo, monkeypatch):
    monkeypatch.setattr(si.subprocess, "run", _fake_git(ALL_TRACKED))
    report = si.list_profiles(source_repo)
    assert report["git_tracking_checked"] is True
    assert not any("未入库" in w or "二选一" in w for w in report["warnings"])


@pytest.mark.parametrize(
    "runner",
    [
        pytest.param(lambda cmd, **kw: (_ for _ in ()).throw(OSError("no git")), id="git-missing"),
        pytest.param(
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, stdout="", stderr="not a repo"),
            id="not-a-repo",
        ),
        pytest.param(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
                     id="empty-output"),
    ],
)
def test_list_silently_skips_tracking_check_without_git(source_repo, monkeypatch, runner):
    """git 不可用 / 非仓库 / 无跟踪文件 → 静默降级，list 本身照常工作。"""
    monkeypatch.setattr(si.subprocess, "run", runner)
    report = si.list_profiles(source_repo)
    assert report["git_tracking_checked"] is False
    assert not any("未入库" in w or "二选一" in w for w in report["warnings"])
    names = {entry["name"] for entry in report["profiles"]}
    assert names == {"authoring", "lint", "full"}
    assert si.tracked_claude_files(source_repo) is None


def test_unknown_profile_raises(source_repo):
    with pytest.raises(ValueError, match="未知档位"):
        si.resolve_profile(si.load_distribution(source_repo), "ghost")


# --------------------------------------------------------------------------- #
# install
# --------------------------------------------------------------------------- #


def test_install_full_profile_copies_every_asset(source_repo, target_repo):
    result = si.install(source_repo, target_repo, profile="full")
    assert result["status"] == "ok"
    assert set(result["installed"]) == ALPHA_FILES | BETA_FILES
    for rel in ALPHA_FILES | BETA_FILES:
        assert (target_repo / rel).is_file()
    assert result["source_commit"] == FAKE_COMMIT
    # gamma 没进任何档位，不该被装过去
    assert not (target_repo / ".claude" / "skills" / "gamma").exists()


def test_install_single_profile_only_copies_that_profile(source_repo, target_repo):
    result = si.install(source_repo, target_repo, profile="lint")
    assert set(result["installed"]) == BETA_FILES
    assert not (target_repo / ".claude" / "skills" / "alpha").exists()
    assert not (target_repo / ".claude" / "commands").exists()


def test_install_replaces_python_placeholder_in_text_only(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="authoring", python_path="C:/py/python.exe")
    text = (target_repo / ".claude" / "skills" / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert "<python>" not in text
    assert "C:/py/python.exe .claude/skills/alpha/helper.py --check" in text
    cmd = (target_repo / ".claude" / "commands" / "alpha-cmd.md").read_text(encoding="utf-8")
    assert cmd == "run C:/py/python.exe now\n"
    # 二进制文件原样拷贝，占位符不动
    assert (target_repo / ".claude" / "skills" / "alpha" / "assets" / "logo.bin").read_bytes() == (
        BINARY_BLOB
    )


def test_install_without_python_keeps_placeholder(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="authoring")
    text = (target_repo / ".claude" / "skills" / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert "<python>" in text


def test_manifest_records_hash_of_written_content(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="authoring", python_path="C:/py/python.exe")
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert set(manifest["files"]) == ALPHA_FILES
    for rel, record in manifest["files"].items():
        written = (target_repo / rel).read_bytes()
        assert record["sha256"] == si.sha256_bytes(written)
        assert record["profiles"] == ["authoring"]
        assert record["source_commit"] == FAKE_COMMIT
        assert record["python"] == "C:/py/python.exe"
    # 替换后的哈希 != 源文件哈希（证明哈希按写入后内容算）
    src_hash = si.sha256_file(source_repo / ".claude" / "skills" / "alpha" / "SKILL.md")
    assert manifest["files"][".claude/skills/alpha/SKILL.md"]["sha256"] != src_hash
    assert len(manifest["installs"]) == 1
    assert manifest["installs"][0]["profile"] == "authoring"


def test_manifest_paths_are_posix(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="full")
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert all("\\" not in rel for rel in manifest["files"])


def test_install_conflict_is_refused_by_default(source_repo, target_repo):
    _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# 我自己改过的 beta\n")
    result = si.install(source_repo, target_repo, profile="full")
    assert result["status"] == "conflict"
    assert result["conflicts"] == [".claude/skills/beta/SKILL.md"]
    # 拒绝时一个文件都不写，manifest 也不产生
    assert result["installed"] == []
    assert not si.manifest_path(target_repo).exists()
    assert not (target_repo / ".claude" / "skills" / "alpha").exists()
    assert (target_repo / ".claude" / "skills" / "beta" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "# 我自己改过的 beta\n"


def test_install_force_overwrites_and_records_previous_hash(source_repo, target_repo):
    victim = _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# 旧内容\n")
    old_hash = si.sha256_file(victim)
    result = si.install(source_repo, target_repo, profile="full", force=True)
    assert result["status"] == "ok"
    assert result["overwritten"] == [".claude/skills/beta/SKILL.md"]
    assert victim.read_text(encoding="utf-8") == "# beta\n"
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    record = manifest["files"][".claude/skills/beta/SKILL.md"]
    assert record["overwrote"][0]["sha256"] == old_hash
    assert manifest["installs"][0]["overwrote"] == [
        {"path": ".claude/skills/beta/SKILL.md", "sha256": old_hash}
    ]


def test_identical_existing_file_counts_as_unchanged(source_repo, target_repo):
    _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# beta\n")
    result = si.install(source_repo, target_repo, profile="lint")
    assert result["status"] == "ok"
    assert result["unchanged"] == [".claude/skills/beta/SKILL.md"]
    assert result["installed"] == []


def test_repeated_install_merges_manifest(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="authoring")
    si.install(source_repo, target_repo, profile="lint")
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert set(manifest["files"]) == ALPHA_FILES | BETA_FILES
    assert len(manifest["installs"]) == 2
    assert [i["profile"] for i in manifest["installs"]] == ["authoring", "lint"]
    # 同一文件被两个档位覆盖时，profiles 合并而非覆写
    si.install(source_repo, target_repo, profile="full")
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert manifest["files"][".claude/skills/beta/SKILL.md"]["profiles"] == ["full", "lint"]
    assert len(manifest["installs"]) == 3


def test_install_requires_existing_target(source_repo, tmp_path):
    with pytest.raises(FileNotFoundError):
        si.install(source_repo, tmp_path / "nope", profile="lint")


# --------------------------------------------------------------------------- #
# verify
# --------------------------------------------------------------------------- #


def test_verify_reports_ok_modified_missing(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="full")
    _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# 被人改了\n")
    (target_repo / ".claude" / "skills" / "alpha" / "helper.py").unlink()

    report = si.verify(target_repo)
    states = {item["path"]: item["state"] for item in report["files"]}
    assert states[".claude/skills/beta/SKILL.md"] == "modified"
    assert states[".claude/skills/alpha/helper.py"] == "missing"
    assert states[".claude/skills/alpha/SKILL.md"] == "ok"
    assert report["counts"] == {"ok": 3, "modified": 1, "missing": 1}
    assert report["status"] == "dirty"


def test_verify_clean_install_is_ok(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="full")
    report = si.verify(target_repo)
    assert report["status"] == "ok"
    assert report["counts"]["ok"] == 5


def test_verify_without_manifest(target_repo):
    assert si.verify(target_repo)["status"] == "no_manifest"


# --------------------------------------------------------------------------- #
# uninstall
# --------------------------------------------------------------------------- #


def test_uninstall_keeps_user_modified_files_and_prunes_dirs(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="full")
    _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# 用户改过\n")
    (target_repo / ".claude" / "skills" / "alpha" / "helper.py").unlink()

    report = si.uninstall(target_repo)
    assert report["kept_modified"] == [".claude/skills/beta/SKILL.md"]
    assert report["missing"] == [".claude/skills/alpha/helper.py"]
    assert set(report["removed"]) == {
        ".claude/commands/alpha-cmd.md",
        ".claude/skills/alpha/SKILL.md",
        ".claude/skills/alpha/assets/logo.bin",
    }
    # alpha 整棵树清空了要被剪掉；beta 因为用户改过的文件还在，目录保留
    assert not (target_repo / ".claude" / "skills" / "alpha").exists()
    assert not (target_repo / ".claude" / "commands").exists()
    assert (target_repo / ".claude" / "skills" / "beta" / "SKILL.md").is_file()
    # 还剩改过的文件 → manifest 保留该条，不删清单
    assert si.manifest_path(target_repo).is_file()
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {".claude/skills/beta/SKILL.md"}


def test_full_uninstall_removes_manifest_and_claude_dir(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="full")
    report = si.uninstall(target_repo)
    assert report["kept_modified"] == []
    assert report["manifest_removed"] is True
    assert not (target_repo / ".claude").exists()
    assert target_repo.is_dir()


def test_uninstall_profile_retains_files_owned_by_another_profile(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="lint")
    si.install(source_repo, target_repo, profile="full")
    report = si.uninstall(target_repo, profile="full")
    assert report["retained_by_other_profile"] == [".claude/skills/beta/SKILL.md"]
    assert set(report["removed"]) == ALPHA_FILES
    assert (target_repo / ".claude" / "skills" / "beta" / "SKILL.md").is_file()
    manifest = json.loads(si.manifest_path(target_repo).read_text(encoding="utf-8"))
    assert manifest["files"][".claude/skills/beta/SKILL.md"]["profiles"] == ["lint"]


def test_uninstall_unknown_profile_reports_not_installed(source_repo, target_repo):
    si.install(source_repo, target_repo, profile="lint")
    report = si.uninstall(target_repo, profile="authoring")
    assert report["status"] == "profile_not_installed"
    assert (target_repo / ".claude" / "skills" / "beta" / "SKILL.md").is_file()


def test_uninstall_without_manifest(target_repo):
    assert si.uninstall(target_repo)["status"] == "no_manifest"


# --------------------------------------------------------------------------- #
# git commit 兜底 + CLI 层
# --------------------------------------------------------------------------- #


def test_source_commit_unknown_when_git_missing(source_repo, monkeypatch):
    def boom(cmd, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(si.subprocess, "run", boom)
    assert si.source_commit(source_repo) == "unknown"


def test_source_commit_unknown_on_nonzero_exit(source_repo, monkeypatch):
    monkeypatch.setattr(
        si.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, stdout="", stderr="not a repo"),
    )
    assert si.source_commit(source_repo) == "unknown"


def test_install_records_unknown_commit_without_failing(source_repo, target_repo, monkeypatch):
    monkeypatch.setattr(si.subprocess, "run", lambda cmd, **kw: (_ for _ in ()).throw(OSError()))
    result = si.install(source_repo, target_repo, profile="lint")
    assert result["status"] == "ok"
    assert result["source_commit"] == "unknown"


def test_cli_roundtrip(source_repo, target_repo, capsys):
    assert si.main(["--source", str(source_repo), "list"]) == 0
    assert "gamma" in capsys.readouterr().out

    args = ["--source", str(source_repo), "install", "--target", str(target_repo)]
    assert si.main(args) == 0
    capsys.readouterr()

    assert si.main(["verify", "--target", str(target_repo)]) == 0
    capsys.readouterr()

    _write(target_repo / ".claude" / "skills" / "beta" / "SKILL.md", "# 改了\n")
    assert si.main(["verify", "--target", str(target_repo)]) == 1
    assert "modified" in capsys.readouterr().out

    assert si.main(args) == 2  # 冲突默认拒绝
    assert "--force" in capsys.readouterr().out

    assert si.main(["uninstall", "--target", str(target_repo)]) == 0
    out = capsys.readouterr().out
    assert "内容已被修改，保留不删" in out


def test_cli_reports_error_on_bad_source(tmp_path, capsys):
    assert si.main(["--source", str(tmp_path), "list"]) == 2
    assert "错误" in capsys.readouterr().err
