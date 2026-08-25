#!/usr/bin/env python3
"""入库技能资产分发安装器。

把本仓库 `.claude/` 下的入库技能 / 命令资产按档位安装到其他仓库，并留下可审计的
安装清单（逐文件 SHA256）。设计要点：

- **纯标准库、单文件**：目标机裸 Python 3 即可运行，不依赖本项目 conda 环境与任何三方包。
- **档位（profile）**：`.claude/distribution.json` 声明「档位 → 技能/命令名」，文件级信息
  安装时实扫目录得出，避免清单腐烂。
- **内容哈希审计**：安装时记录写入后内容的 SHA256；`verify` 报 ok/modified/missing；
  `uninstall` 只删哈希匹配的文件，**用户改过的文件保留并列出**。
- **`<python>` 占位符**：入库技能文档里的解释器统一写成 `<python>`，不写任何一台机器的绝对路径。
  `install --python <路径>` 会把文本文件里的占位符替换为目标机解释器；不传则原样保留。

逻辑函数一律不 print、返回结构化结果；只有 `main()` 这层 CLI 负责打印。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

CLAUDE_DIR = ".claude"
SKILLS_SUBDIR = "skills"
COMMANDS_SUBDIR = "commands"
DISTRIBUTION_NAME = "distribution.json"
MANIFEST_NAME = "skill-install-manifest.json"
PYTHON_PLACEHOLDER = "<python>"
MANIFEST_VERSION = 1

IGNORED_DIR_NAMES = {"__pycache__", ".git", ".pytest_cache"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}
TEXT_SNIFF_BYTES = 8192


# --------------------------------------------------------------------------- #
# 路径与基础工具
# --------------------------------------------------------------------------- #


def default_source_root() -> Path:
    """默认源仓库根 = 本文件所在的 tools/ 的上一级。"""
    return Path(__file__).resolve().parents[1]


def distribution_path(source_root: Path | str) -> Path:
    return Path(source_root) / CLAUDE_DIR / DISTRIBUTION_NAME


def manifest_path(target_root: Path | str) -> Path:
    return Path(target_root) / CLAUDE_DIR / MANIFEST_NAME


def _rel_posix(path: Path, root: Path) -> str:
    """相对 root 的 POSIX 风格路径（manifest 里统一存这个，跨平台可比）。"""
    return path.resolve().relative_to(root.resolve()).as_posix()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def is_text_bytes(data: bytes) -> bool:
    """文本 / 二进制嗅探：含 NUL 或非 UTF-8 一律当二进制（不做占位符替换）。"""
    if b"\x00" in data[:TEXT_SNIFF_BYTES]:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def render_bytes(data: bytes, python_path: Optional[str]) -> bytes:
    """按需把文本文件里的 `<python>` 占位符替换为目标机解释器路径。"""
    if not python_path:
        return data
    if not is_text_bytes(data):
        return data
    text = data.decode("utf-8")
    if PYTHON_PLACEHOLDER not in text:
        return data
    return text.replace(PYTHON_PLACEHOLDER, python_path).encode("utf-8")


def _now_stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def source_commit(source_root: Path | str) -> str:
    """取源仓库 HEAD commit；取不到（无 git / 非仓库 / 超时）一律返回 unknown，不失败。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    return (proc.stdout or "").strip() or "unknown"


def tracked_claude_files(source_root: Path | str) -> Optional[Set[str]]:
    """源仓库 `.claude` 下被 git 跟踪（入库）的文件集合。

    取不到就返回 None 表示「无信号」，调用方静默跳过入库性校验：
    git 不可用 / 非 git 仓库 / 超时都算无信号；**输出为空也算无信号**——
    分发出去的副本躺在别人仓库里时，`.claude` 一个文件都不跟踪是正常的，
    此时逐个报「未入库」全是噪音。
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(source_root), "ls-files", "--full-name", CLAUDE_DIR],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tracked = {line.strip() for line in (proc.stdout or "").splitlines() if line.strip()}
    return tracked or None


# --------------------------------------------------------------------------- #
# 分发清单 + 目录实扫
# --------------------------------------------------------------------------- #


def load_distribution(source_root: Path | str) -> Dict[str, Any]:
    path = distribution_path(source_root)
    if not path.is_file():
        raise FileNotFoundError(f"分发清单不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"分发清单读取失败: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
        raise ValueError(f"分发清单缺少 profiles 字典: {path}")
    return data


def _collect_dir_files(directory: Path, root: Path) -> List[str]:
    files: List[str] = []
    for entry in sorted(directory.rglob("*")):
        if entry.is_dir():
            continue
        if any(part in IGNORED_DIR_NAMES for part in entry.parts):
            continue
        if entry.suffix in IGNORED_SUFFIXES:
            continue
        files.append(_rel_posix(entry, root))
    return sorted(files)


def scan_assets(source_root: Path | str) -> Dict[str, Dict[str, List[str]]]:
    """实扫源仓库 .claude/，得出「技能名 → 文件列表」「命令名 → 文件列表」。"""
    root = Path(source_root).resolve()

    skills: Dict[str, List[str]] = {}
    skills_dir = root / CLAUDE_DIR / SKILLS_SUBDIR
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir() or entry.name in IGNORED_DIR_NAMES:
                continue
            files = _collect_dir_files(entry, root)
            if files:
                skills[entry.name] = files

    commands: Dict[str, List[str]] = {}
    commands_dir = root / CLAUDE_DIR / COMMANDS_SUBDIR
    if commands_dir.is_dir():
        for entry in sorted(commands_dir.iterdir()):
            if entry.is_file() and entry.suffix == ".md":
                commands[entry.stem] = [_rel_posix(entry, root)]

    return {"skills": skills, "commands": commands}


def resolve_profile(
    distribution: Dict[str, Any],
    profile: str,
    _seen: Optional[Set[str]] = None,
) -> Dict[str, List[str]]:
    """展开档位（含 `includes` 组合），返回去重排序后的技能名 / 命令名。"""
    profiles = distribution.get("profiles", {})
    if profile not in profiles:
        known = ", ".join(sorted(profiles)) or "(空)"
        raise ValueError(f"未知档位 {profile!r}；可用档位: {known}")

    seen = set(_seen or ())
    if profile in seen:
        raise ValueError(f"档位 includes 存在循环引用: {profile}")
    seen.add(profile)

    spec = profiles[profile] or {}
    skills: Set[str] = set(spec.get("skills") or ())
    commands: Set[str] = set(spec.get("commands") or ())
    for included in spec.get("includes") or ():
        sub = resolve_profile(distribution, included, seen)
        skills.update(sub["skills"])
        commands.update(sub["commands"])

    return {"skills": sorted(skills), "commands": sorted(commands)}


def list_profiles(source_root: Path | str) -> Dict[str, Any]:
    """列档位 + 校验清单与目录是否对得上（双向报警告）。"""
    distribution = load_distribution(source_root)
    assets = scan_assets(source_root)
    warnings: List[str] = []
    entries: List[Dict[str, Any]] = []
    covered_skills: Set[str] = set()
    covered_commands: Set[str] = set()

    for name in distribution["profiles"]:
        resolved = resolve_profile(distribution, name)
        missing: List[str] = []
        file_count = 0
        for skill in resolved["skills"]:
            if skill in assets["skills"]:
                covered_skills.add(skill)
                file_count += len(assets["skills"][skill])
            else:
                missing.append(f"{SKILLS_SUBDIR}/{skill}")
        for command in resolved["commands"]:
            if command in assets["commands"]:
                covered_commands.add(command)
                file_count += len(assets["commands"][command])
            else:
                missing.append(f"{COMMANDS_SUBDIR}/{command}")
        for item in missing:
            warnings.append(f"档位 {name} 声明了 {item}，但源仓库 .claude/ 下不存在")
        spec = distribution["profiles"][name] or {}
        entries.append(
            {
                "name": name,
                "description": spec.get("description", ""),
                "skills": resolved["skills"],
                "commands": resolved["commands"],
                "missing": missing,
                "file_count": file_count,
            }
        )

    local_only = distribution.get("local_only") or {}
    local_skills = set(local_only.get("skills") or ())
    local_commands = set(local_only.get("commands") or ())
    local_present: List[str] = []

    for skill in sorted(assets["skills"]):
        if skill in covered_skills:
            if skill in local_skills:
                warnings.append(f"{SKILLS_SUBDIR}/{skill} 既声明为本地资产又被档位收录，二选一")
            continue
        if skill in local_skills:
            local_present.append(f"{SKILLS_SUBDIR}/{skill}")
        else:
            warnings.append(f"{SKILLS_SUBDIR}/{skill} 在目录里但未被任何档位收录")
    for command in sorted(assets["commands"]):
        if command in covered_commands:
            if command in local_commands:
                warnings.append(
                    f"{COMMANDS_SUBDIR}/{command} 既声明为本地资产又被档位收录，二选一"
                )
            continue
        if command in local_commands:
            local_present.append(f"{COMMANDS_SUBDIR}/{command}")
        else:
            warnings.append(f"{COMMANDS_SUBDIR}/{command} 在目录里但未被任何档位收录")

    # 入库性校验：档位资产必须被 git 跟踪，local_only 资产必须没被跟踪。
    # 拿不到跟踪列表就静默跳过（源仓库不是 git 仓库 / 无 git / 分发副本）。
    tracked = tracked_claude_files(source_root)
    if tracked is not None:
        for subdir, names, table in (
            (SKILLS_SUBDIR, sorted(covered_skills), assets["skills"]),
            (COMMANDS_SUBDIR, sorted(covered_commands), assets["commands"]),
        ):
            for name in names:
                untracked = [f for f in table.get(name) or [] if f not in tracked]
                if untracked:
                    shown = ", ".join(untracked[:3])
                    more = f"（共 {len(untracked)} 个）" if len(untracked) > 3 else ""
                    warnings.append(
                        f"{subdir}/{name} 已配档位但未入库（gitignore 漏白名单？）: {shown}{more}"
                    )
        for subdir, names, table in (
            (SKILLS_SUBDIR, sorted(local_skills), assets["skills"]),
            (COMMANDS_SUBDIR, sorted(local_commands), assets["commands"]),
        ):
            for name in names:
                if any(f in tracked for f in table.get(name) or []):
                    warnings.append(f"{subdir}/{name} 声明为本地资产但已入库，二选一")

    return {
        "version": distribution.get("version", "unknown"),
        "profiles": entries,
        "warnings": warnings,
        "local_only": sorted(local_present),
        "git_tracking_checked": tracked is not None,
        "assets": assets,
    }


def collect_profile_files(source_root: Path | str, profile: str) -> Dict[str, Any]:
    """档位 → 实际待安装文件（相对源仓库根的 POSIX 路径）+ 缺失资产列表。"""
    distribution = load_distribution(source_root)
    assets = scan_assets(source_root)
    resolved = resolve_profile(distribution, profile)

    files: List[str] = []
    missing: List[str] = []
    for skill in resolved["skills"]:
        if skill in assets["skills"]:
            files.extend(assets["skills"][skill])
        else:
            missing.append(f"{SKILLS_SUBDIR}/{skill}")
    for command in resolved["commands"]:
        if command in assets["commands"]:
            files.extend(assets["commands"][command])
        else:
            missing.append(f"{COMMANDS_SUBDIR}/{command}")

    return {"files": sorted(set(files)), "missing": missing, "resolved": resolved}


# --------------------------------------------------------------------------- #
# manifest 读写
# --------------------------------------------------------------------------- #


def load_manifest(target_root: Path | str) -> Optional[Dict[str, Any]]:
    path = manifest_path(target_root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"安装清单损坏，无法解析: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ValueError(f"安装清单格式不合法（缺 files 字典）: {path}")
    return data


def _write_manifest(target_root: Path | str, manifest: Dict[str, Any]) -> Path:
    path = manifest_path(target_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path


def _empty_manifest() -> Dict[str, Any]:
    return {"manifest_version": MANIFEST_VERSION, "installs": [], "files": {}}


# --------------------------------------------------------------------------- #
# install / verify / uninstall
# --------------------------------------------------------------------------- #


def install(
    source_root: Path | str,
    target_root: Path | str,
    profile: str = "full",
    python_path: Optional[str] = None,
    force: bool = False,
    timestamp: Optional[str] = None,
    commit: Optional[str] = None,
) -> Dict[str, Any]:
    """把档位资产安装到目标仓库的 .claude/ 下，并合并写入安装清单。

    冲突（目标已存在同名文件且内容不同）默认整体拒绝、一个文件都不写；
    `force=True` 才覆盖，并把原文件哈希记进 manifest 的 `overwrote` 留痕。
    """
    src = Path(source_root).resolve()
    dst = Path(target_root)
    if not dst.is_dir():
        raise FileNotFoundError(f"目标仓库根目录不存在: {dst}")

    plan = collect_profile_files(src, profile)
    stamp = timestamp or _now_stamp()
    head = commit if commit is not None else source_commit(src)

    planned: List[Dict[str, Any]] = []
    conflicts: List[str] = []
    for rel in plan["files"]:
        payload = render_bytes((src / rel).read_bytes(), python_path)
        digest = sha256_bytes(payload)
        target_file = dst / rel
        previous: Optional[str] = None
        if target_file.is_file():
            previous = sha256_file(target_file)
            state = "unchanged" if previous == digest else "conflict"
        else:
            state = "new"
        if state == "conflict":
            conflicts.append(rel)
        planned.append(
            {
                "path": rel,
                "payload": payload,
                "sha256": digest,
                "state": state,
                "previous": previous,
            }
        )

    result: Dict[str, Any] = {
        "status": "ok",
        "profile": profile,
        "source": src.as_posix(),
        "target": Path(dst).resolve().as_posix(),
        "source_commit": head,
        "python": python_path,
        "timestamp": stamp,
        "installed": [],
        "unchanged": [],
        "overwritten": [],
        "conflicts": sorted(conflicts),
        "missing_assets": plan["missing"],
        "manifest_path": manifest_path(dst).as_posix(),
    }

    if conflicts and not force:
        result["status"] = "conflict"
        result["manifest_path"] = None
        return result

    manifest = load_manifest(dst) or _empty_manifest()
    files_entry: Dict[str, Any] = manifest["files"]
    overwrote: Dict[str, str] = {}

    for item in planned:
        rel = item["path"]
        target_file = dst / rel
        if item["state"] == "conflict":
            overwrote[rel] = item["previous"]
            result["overwritten"].append(rel)
        elif item["state"] == "unchanged":
            result["unchanged"].append(rel)
        else:
            result["installed"].append(rel)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(item["payload"])

        record = files_entry.get(rel) or {}
        profiles = set(record.get("profiles") or ())
        profiles.add(profile)
        entry = {
            "sha256": item["sha256"],
            "profiles": sorted(profiles),
            "installed_at": stamp,
            "source_commit": head,
        }
        if python_path:
            entry["python"] = python_path
        prior_overwrote = list(record.get("overwrote") or ())
        if rel in overwrote:
            prior_overwrote.append({"sha256": overwrote[rel], "at": stamp})
        if prior_overwrote:
            entry["overwrote"] = prior_overwrote
        files_entry[rel] = entry

    manifest["manifest_version"] = MANIFEST_VERSION
    manifest.setdefault("installs", []).append(
        {
            "timestamp": stamp,
            "profile": profile,
            "source": src.as_posix(),
            "source_commit": head,
            "python": python_path,
            "forced": bool(force),
            "files": sorted(item["path"] for item in planned),
            "overwrote": [
                {"path": rel, "sha256": digest} for rel, digest in sorted(overwrote.items())
            ],
        }
    )
    _write_manifest(dst, manifest)
    return result


def verify(target_root: Path | str) -> Dict[str, Any]:
    """对照安装清单逐文件报 ok / modified / missing。"""
    manifest = load_manifest(target_root)
    if manifest is None:
        return {
            "status": "no_manifest",
            "target": Path(target_root).resolve().as_posix(),
            "files": [],
            "counts": {"ok": 0, "modified": 0, "missing": 0},
        }

    dst = Path(target_root)
    files: List[Dict[str, Any]] = []
    counts = {"ok": 0, "modified": 0, "missing": 0}
    for rel, record in sorted(manifest["files"].items()):
        expected = record.get("sha256")
        path = dst / rel
        if not path.is_file():
            state, actual = "missing", None
        else:
            actual = sha256_file(path)
            state = "ok" if actual == expected else "modified"
        counts[state] += 1
        files.append(
            {
                "path": rel,
                "state": state,
                "expected": expected,
                "actual": actual,
                "profiles": record.get("profiles") or [],
            }
        )

    return {
        "status": "ok" if counts["modified"] == 0 and counts["missing"] == 0 else "dirty",
        "target": Path(target_root).resolve().as_posix(),
        "files": files,
        "counts": counts,
        "installs": manifest.get("installs", []),
    }


def _prune_empty_dirs(root: Path) -> List[str]:
    """自底向上清掉 .claude 下变空的目录（含 .claude 自身）。"""
    base = Path(root) / CLAUDE_DIR
    removed: List[str] = []
    if not base.is_dir():
        return removed
    for directory in sorted(base.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            removed.append(_rel_posix(directory, Path(root).resolve()))
    if base.is_dir() and not any(base.iterdir()):
        base.rmdir()
        removed.append(CLAUDE_DIR)
    return removed


def uninstall(target_root: Path | str, profile: Optional[str] = None) -> Dict[str, Any]:
    """按清单卸载：哈希匹配的删除，用户改过的保留并列出，missing 的跳过。"""
    manifest = load_manifest(target_root)
    dst = Path(target_root)
    result: Dict[str, Any] = {
        "status": "ok",
        "target": Path(dst).resolve().as_posix(),
        "profile": profile,
        "removed": [],
        "kept_modified": [],
        "missing": [],
        "retained_by_other_profile": [],
        "removed_dirs": [],
        "manifest_removed": False,
    }
    if manifest is None:
        result["status"] = "no_manifest"
        return result

    files_entry: Dict[str, Any] = manifest["files"]
    if profile is None:
        candidates = sorted(files_entry)
    else:
        candidates = sorted(
            rel for rel, rec in files_entry.items() if profile in (rec.get("profiles") or [])
        )
        if not candidates:
            result["status"] = "profile_not_installed"

    for rel in candidates:
        record = files_entry[rel]
        if profile is not None:
            remaining = [p for p in (record.get("profiles") or []) if p != profile]
            if remaining:
                record["profiles"] = remaining
                result["retained_by_other_profile"].append(rel)
                continue
        path = dst / rel
        if not path.is_file():
            result["missing"].append(rel)
            files_entry.pop(rel, None)
            continue
        if sha256_file(path) != record.get("sha256"):
            result["kept_modified"].append(rel)
            continue
        path.unlink()
        result["removed"].append(rel)
        files_entry.pop(rel, None)

    if files_entry:
        _write_manifest(dst, manifest)
    else:
        manifest_file = manifest_path(dst)
        if manifest_file.is_file():
            manifest_file.unlink()
            result["manifest_removed"] = True

    result["removed_dirs"] = _prune_empty_dirs(dst)
    return result


# --------------------------------------------------------------------------- #
# CLI（唯一负责打印的一层）
# --------------------------------------------------------------------------- #


def _print_list(report: Dict[str, Any]) -> int:
    print(f"分发清单版本: {report['version']}")
    for entry in report["profiles"]:
        print(f"\n[{entry['name']}] {entry['description']}")
        print(f"  技能 ({len(entry['skills'])}): {', '.join(entry['skills']) or '-'}")
        print(f"  命令 ({len(entry['commands'])}): {', '.join(entry['commands']) or '-'}")
        print(f"  文件数: {entry['file_count']}")
        if entry["missing"]:
            print(f"  缺失: {', '.join(entry['missing'])}")
    if report.get("local_only"):
        print(f"\n本地资产（不入库、不分发）: {', '.join(report['local_only'])}")
    if report["warnings"]:
        print("\n警告:")
        for warning in report["warnings"]:
            print(f"  ! {warning}")
    else:
        print("\n清单与目录一致，无警告。")
    if not report.get("git_tracking_checked", False):
        print("（跳过入库性校验：源目录不是 git 仓库 / git 不可用 / .claude 无跟踪文件）")
    return 0


def _print_install(report: Dict[str, Any]) -> int:
    if report["status"] == "conflict":
        print(f"安装被拒绝：目标已存在 {len(report['conflicts'])} 个内容不同的文件。")
        for rel in report["conflicts"]:
            print(f"  x {rel}")
        print("确认要覆盖请加 --force（原文件哈希会记进 manifest 的 overwrote 留痕）。")
        return 2
    print(f"档位 {report['profile']} -> {report['target']}")
    print(f"来源 commit: {report['source_commit']}  时间: {report['timestamp']}")
    if report["python"]:
        print(f"解释器占位符 {PYTHON_PLACEHOLDER} 已替换为: {report['python']}")
    for rel in report["installed"]:
        print(f"  + {rel}")
    for rel in report["overwritten"]:
        print(f"  ~ {rel} (覆盖，原哈希已留痕)")
    for rel in report["unchanged"]:
        print(f"  = {rel} (内容一致)")
    if report["missing_assets"]:
        print(f"  ! 清单声明但源目录缺失: {', '.join(report['missing_assets'])}")
    print(
        f"新增 {len(report['installed'])} / 覆盖 {len(report['overwritten'])} / "
        f"未变 {len(report['unchanged'])}；清单: {report['manifest_path']}"
    )
    return 0


def _print_verify(report: Dict[str, Any]) -> int:
    if report["status"] == "no_manifest":
        print(f"目标 {report['target']} 下没有安装清单（未安装过）。")
        return 1
    for item in report["files"]:
        mark = {"ok": "  ok      ", "modified": "  modified", "missing": "  missing "}[item["state"]]
        print(f"{mark} {item['path']}")
    counts = report["counts"]
    print(f"\nok {counts['ok']} / modified {counts['modified']} / missing {counts['missing']}")
    return 0 if report["status"] == "ok" else 1


def _print_uninstall(report: Dict[str, Any]) -> int:
    if report["status"] == "no_manifest":
        print(f"目标 {report['target']} 下没有安装清单，无可卸载内容。")
        return 1
    if report["status"] == "profile_not_installed":
        print(f"清单里没有档位 {report['profile']} 安装的文件。")
        return 1
    for rel in report["removed"]:
        print(f"  - {rel}")
    for rel in report["retained_by_other_profile"]:
        print(f"  keep {rel} (其他档位仍在使用)")
    for rel in report["kept_modified"]:
        print(f"  keep {rel} (内容已被修改，保留不删)")
    for rel in report["missing"]:
        print(f"  skip {rel} (文件已不存在)")
    print(
        f"删除 {len(report['removed'])} / 保留改动 {len(report['kept_modified'])} / "
        f"跳过 {len(report['missing'])}；清单{'已删除' if report['manifest_removed'] else '已更新'}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill_installer",
        description="把本仓库入库的 .claude 技能资产按档位安装到其他仓库（含哈希审计）。",
    )
    parser.add_argument(
        "--source",
        default=str(default_source_root()),
        help="源仓库根目录（默认：本脚本所在仓库）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出档位与各档位包含的资产，并校验清单与目录是否一致")

    p_install = sub.add_parser("install", help="安装档位资产到目标仓库")
    p_install.add_argument("--target", required=True, help="目标仓库根目录")
    p_install.add_argument("--profile", default="full", help="档位名（默认 full）")
    p_install.add_argument(
        "--python",
        dest="python_path",
        default=None,
        help=f"目标机 Python 解释器路径；给了就把文本文件里的 {PYTHON_PLACEHOLDER} 占位符替换掉",
    )
    p_install.add_argument("--force", action="store_true", help="冲突时覆盖（原哈希留痕）")

    p_verify = sub.add_parser("verify", help="对照安装清单校验目标文件")
    p_verify.add_argument("--target", required=True, help="目标仓库根目录")

    p_uninstall = sub.add_parser("uninstall", help="按清单卸载（用户改过的文件保留）")
    p_uninstall.add_argument("--target", required=True, help="目标仓库根目录")
    p_uninstall.add_argument("--profile", default=None, help="只卸载某档位（默认全部）")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "list":
            return _print_list(list_profiles(args.source))
        if args.command == "install":
            return _print_install(
                install(
                    args.source,
                    args.target,
                    profile=args.profile,
                    python_path=args.python_path,
                    force=args.force,
                )
            )
        if args.command == "verify":
            return _print_verify(verify(args.target))
        if args.command == "uninstall":
            return _print_uninstall(uninstall(args.target, profile=args.profile))
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
