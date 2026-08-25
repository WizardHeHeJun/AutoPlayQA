"""Tests for the read-only task state-machine visualiser (task/task_graph.py).

No device, no subprocess, no engine: everything here is a task dict in, a
mermaid string / two files out.
"""
from __future__ import annotations

import hashlib
import re

import pytest

from task.task_graph import (
    CLASS_AGENT,
    CLASS_DANGLING,
    CLASS_FINDING,
    CLASS_HEALTH_BAD,
    CLASS_HEALTH_WARN,
    CLASS_INCLUDE,
    EDGE_BUG_SKIP,
    EDGE_NEXT,
    EDGE_ON_FINDING,
    EDGE_TIMEOUT,
    KIND_DANGLING,
    build_graph,
    render_mermaid,
    write_outputs,
)
from task.task_loader import MAIN_FILE_LABEL

def _syntax_lines(mermaid: str):
    """Lines carrying mermaid syntax (everything but the `%%` comment header)."""
    return [ln for ln in mermaid.splitlines() if ln.strip() and not ln.strip().startswith("%%")]


def _ids_in(mermaid: str):
    """Every state id mentioned on a declaration / transition / class line."""
    ids = set()
    for line in _syntax_lines(mermaid):
        stripped = line.strip()
        match = re.match(r'^state ".*" as (\S+)$', stripped)
        if match:
            ids.add(match.group(1))
            continue
        match = re.match(r"^(\S+) --> (\S+?)(?: : .*)?$", stripped)
        if match:
            ids.update({match.group(1), match.group(2)})
            continue
        match = re.match(r"^class (\S+) (\S+)$", stripped)
        if match:
            ids.add(match.group(1))
    ids.discard("[*]")
    return ids


@pytest.fixture
def chinese_task():
    """Two Chinese-named nodes, one of them an agent hand-off with a finding."""
    return {
        "entry": "主界面",
        "nodes": {
            "主界面": {
                "recognition": {"type": "ocr", "expected": "首页"},
                "action": {"type": "click", "target": "recognized"},
                "next": ["动态手势"],
                "on_timeout": "主界面未找到",
            },
            "动态手势": {
                "recognition": {"type": "always"},
                "action": {"type": "agent", "text": "手动完成该步"},
                "next": [],
            },
            "主界面未找到": {
                "recognition": {"type": "always"},
                "action": {"type": "none"},
                "next": [],
                "finding": {"severity": "warning", "message": "主界面识别不到"},
            },
        },
    }


# --- 1. Chinese node names -> stable ascii hash aliases ---------------------


def test_chinese_names_become_stable_ascii_aliases(chinese_task):
    mermaid = render_mermaid(build_graph(chinese_task, task_name="冒烟任务"))

    ids = _ids_in(mermaid)
    assert ids, "no state ids were emitted"
    for state_id in ids:
        assert state_id.isascii(), f"non-ascii mermaid id leaked: {state_id}"
        assert re.fullmatch(r"[A-Za-z0-9_]+", state_id), state_id

    # The Chinese name survives as the quoted description, never as an id.
    assert 'state "主界面' in mermaid
    for line in _syntax_lines(mermaid):
        if line.strip().startswith("state "):
            continue
        assert line.isascii(), f"raw Chinese outside a quoted description: {line}"

    # Stable across calls and reproducible from the name alone (sha1, not the
    # per-process randomised hash()).
    again = render_mermaid(build_graph(chinese_task, task_name="冒烟任务"))
    assert mermaid == again
    graph = build_graph(chinese_task, task_name="冒烟任务")
    expected_id = "n_" + hashlib.sha1("主界面".encode("utf-8")).hexdigest()[:8]
    assert graph.nodes["主界面"].node_id == expected_id


def test_agent_and_finding_nodes_get_their_own_class(chinese_task):
    graph = build_graph(chinese_task, task_name="冒烟任务")
    mermaid = render_mermaid(graph)

    assert graph.nodes["动态手势"].is_agent is True
    assert graph.nodes["主界面未找到"].has_finding is True
    assert f"class {graph.nodes['动态手势'].node_id} {CLASS_AGENT}" in mermaid
    assert f"class {graph.nodes['主界面未找到'].node_id} {CLASS_FINDING}" in mermaid
    # severity shows up in the label so the reader knows how bad it is
    assert "[warning]" in mermaid


# --- 2. include provenance --------------------------------------------------


def test_include_sourced_nodes_are_marked_and_coloured():
    task = {
        "entry": "冷启动",
        "nodes": {
            "冷启动": {
                "recognition": {"type": "always"},
                "action": {"type": "none"},
                "next": ["用例开始"],
            },
            "用例开始": {
                "recognition": {"type": "ocr", "expected": "首页"},
                "action": {"type": "none"},
                "next": [],
            },
        },
        "_merge": {
            "includes": ["/abs/common/boot.json"],
            "conflicts": [],
            "include_map": {
                "冷启动": "common/boot.json",
                "用例开始": MAIN_FILE_LABEL,
            },
        },
    }
    graph = build_graph(task, task_name="smoke_flow")

    assert graph.nodes["冷启动"].source == "common/boot.json"
    assert graph.nodes["冷启动"].from_include is True
    assert graph.nodes["用例开始"].from_include is False
    assert graph.stats()["include_nodes"] == 1

    mermaid = render_mermaid(graph)
    # Provenance is both in the label (survives any class precedence) and in a
    # classDef when nothing louder outranks it.
    assert "⟨common/boot.json⟩" in mermaid
    assert f"class {graph.nodes['冷启动'].node_id} {CLASS_INCLUDE}" in mermaid


# --- 3. edge kinds ----------------------------------------------------------


def test_edge_kinds_and_transition_labels():
    task = {
        "entry": "开始",
        "on_finding": "回主场景兜底",
        "watchdogs": [
            {"type": "ocr", "expected": "错误", "skip_to": "回主场景兜底"},
            {"type": "blank_screen", "message": "白屏"},  # no skip_to -> not flow
        ],
        "nodes": {
            "开始": {
                "recognition": {"type": "ocr", "expected": "开始"},
                "action": {"type": "click", "target": "recognized"},
                "next": ["下一步"],
                "on_timeout": "重试",
            },
            "下一步": {
                "recognition": {"type": "always"},
                "action": {"type": "none"},
                "next": [],
            },
            "重试": {
                "recognition": {"type": "always"},
                "action": {"type": "none"},
                "next": ["开始"],
                "finding": "重试了",
            },
            "回主场景兜底": {
                "recognition": {"type": "always"},
                "action": {"type": "key", "params": {"keycode": 4}},
                "next": [],
            },
        },
    }
    graph = build_graph(task, task_name="edges")
    kinds = {(e.source, e.target, e.kind) for e in graph.edges}

    assert ("开始", "下一步", EDGE_NEXT) in kinds
    assert ("开始", "重试", EDGE_TIMEOUT) in kinds
    assert ("重试", "开始", EDGE_NEXT) in kinds
    # task-level jumps hang off synthetic source boxes (a watchdog can fire from
    # any node, so no real node owns the edge)
    bug_skips = [e for e in graph.edges if e.kind == EDGE_BUG_SKIP]
    assert len(bug_skips) == 1, "only the watchdog WITH skip_to is flow"
    assert bug_skips[0].target == "回主场景兜底"
    on_finding = [e for e in graph.edges if e.kind == EDGE_ON_FINDING]
    assert len(on_finding) == 1 and on_finding[0].target == "回主场景兜底"

    stats = graph.stats()
    assert stats["edges_next"] == 2
    assert stats["edges_timeout"] == 1
    assert stats["edges_bug_skip"] == 1
    assert stats["edges_on_finding"] == 1

    mermaid = render_mermaid(graph)
    ids = {name: node.node_id for name, node in graph.nodes.items()}
    assert f"{ids['开始']} --> {ids['重试']} : timeout" in mermaid
    assert f"--> {ids['回主场景兜底']} : bug-skip" in mermaid
    assert f"--> {ids['回主场景兜底']} : on_finding" in mermaid
    # plain next transitions stay unlabelled
    assert f"{ids['开始']} --> {ids['下一步']}" in mermaid
    assert f"{ids['开始']} --> {ids['下一步']} :" not in mermaid


# --- 4. dangling references -------------------------------------------------


def test_dangling_reference_renders_loudly_without_raising():
    task = {
        "entry": "开始",
        "nodes": {
            "开始": {
                "recognition": {"type": "always"},
                "action": {"type": "none"},
                "next": ["不存在的节点"],
                "on_timeout": "也不存在",
            }
        },
    }
    graph = build_graph(task, task_name="broken")  # must not raise

    assert set(graph.dangling) == {"不存在的节点", "也不存在"}
    assert graph.nodes["不存在的节点"].kind == KIND_DANGLING
    assert graph.stats()["dangling"] == 2
    # dangling boxes are not counted as real nodes
    assert graph.stats()["nodes"] == 1

    mermaid = render_mermaid(graph)
    assert "未定义（悬空引用）" in mermaid
    assert f"class {graph.nodes['不存在的节点'].node_id} {CLASS_DANGLING}" in mermaid


def test_missing_nodes_object_does_not_raise():
    graph = build_graph({"entry": "开始"}, task_name="empty")
    assert graph.stats()["nodes"] == 0
    # the entry itself is a dangling reference
    assert graph.dangling == ["开始"]
    render_mermaid(graph)  # must not raise


# --- 5. health overlay ------------------------------------------------------


@pytest.fixture
def health_task():
    return {
        "entry": "健康节点",
        "nodes": {
            "健康节点": {
                "recognition": {"type": "ocr", "expected": "A"},
                "action": {"type": "none"},
                "next": ["半腐节点"],
            },
            "半腐节点": {
                "recognition": {"type": "ocr", "expected": "B"},
                "action": {"type": "none"},
                "next": ["烂锚点"],
            },
            "烂锚点": {
                "recognition": {"type": "ocr", "expected": "C"},
                "action": {"type": "none"},
                "next": [],
            },
        },
    }


def _fake_scan_health(task_name):
    """Same shape as anchor_health.scan_health's return value."""
    return {
        task_name: {
            "runs": 6,
            "nodes": {
                "健康节点": {"runs_seen": 6, "direct_hits": 12, "timeout_recoveries": 0,
                             "popup_assisted_hits": 0, "drift_count": 0, "fallback_rate": 0.0},
                "半腐节点": {"runs_seen": 6, "direct_hits": 6, "timeout_recoveries": 2,
                             "popup_assisted_hits": 0, "drift_count": 0, "fallback_rate": 0.25},
                "烂锚点": {"runs_seen": 6, "direct_hits": 2, "timeout_recoveries": 5,
                           "popup_assisted_hits": 1, "drift_count": 4, "fallback_rate": 0.75},
            },
            "timeline": [],
        }
    }


def test_health_overlay_colours_nodes_by_fallback_rate(health_task):
    graph = build_graph(health_task, task_name="health")
    mermaid = render_mermaid(graph, health=_fake_scan_health("health"))
    ids = {name: node.node_id for name, node in graph.nodes.items()}

    assert f"class {ids['半腐节点']} {CLASS_HEALTH_WARN}" in mermaid
    assert f"class {ids['烂锚点']} {CLASS_HEALTH_BAD}" in mermaid
    # a healthy node keeps its structural class (entry here), not a health one
    assert f"class {ids['健康节点']} {CLASS_HEALTH_WARN}" not in mermaid
    assert f"class {ids['健康节点']} {CLASS_HEALTH_BAD}" not in mermaid
    # the numbers go into the label, not only the colour
    assert "fallback 75%" in mermaid
    assert "drift 4" in mermaid


def test_health_overlay_accepts_bucket_or_node_map(health_task):
    graph = build_graph(health_task, task_name="health")
    full = _fake_scan_health("health")
    bucket = full["health"]
    node_map = bucket["nodes"]
    rendered = [
        render_mermaid(build_graph(health_task, task_name="health"), health=h)
        for h in (full, bucket, node_map)
    ]
    assert rendered[0] == rendered[1] == rendered[2]
    assert CLASS_HEALTH_BAD in rendered[0]


def test_without_health_the_graph_still_renders(health_task):
    mermaid = render_mermaid(build_graph(health_task, task_name="health"))
    assert CLASS_HEALTH_WARN not in _class_applications(mermaid)
    assert CLASS_HEALTH_BAD not in _class_applications(mermaid)
    assert "stateDiagram-v2" in mermaid


def _class_applications(mermaid: str):
    """Class names actually APPLIED to a state (classDef lines always exist)."""
    return {
        line.strip().split()[2]
        for line in mermaid.splitlines()
        if line.strip().startswith("class ")
    }


# --- 6. output files --------------------------------------------------------


def test_write_outputs_creates_mmd_and_html(tmp_path, chinese_task):
    graph = build_graph(chinese_task, task_name="冒烟任务")
    mermaid = render_mermaid(graph)

    paths = write_outputs("冒烟任务", mermaid, out_dir=tmp_path)

    assert [p.name for p in paths] == ["冒烟任务.mmd", "冒烟任务.html"]
    mmd, page = paths
    assert mmd.is_file() and page.is_file()
    assert mmd.read_text(encoding="utf-8") == mermaid

    html_text = page.read_text(encoding="utf-8")
    assert "mermaid" in html_text
    assert 'class="mermaid"' in html_text
    # the offline escape hatch is documented in the file header
    assert "冒烟任务.mmd" in html_text
    assert "cdn.jsdelivr.net" in html_text
    # every node made it into the page
    for node in graph.nodes.values():
        assert node.node_id in html_text


def test_write_outputs_is_idempotent(tmp_path, chinese_task):
    mermaid = render_mermaid(build_graph(chinese_task, task_name="t"))
    first = write_outputs("t", mermaid, out_dir=tmp_path)
    second = write_outputs("t", mermaid, out_dir=tmp_path)
    assert first == second
    assert first[0].read_text(encoding="utf-8") == mermaid


# --- CLI parsing ------------------------------------------------------------


def test_command_parser_accepts_task_graph():
    from user_interface.command_parser import parse_command

    assert parse_command("task graph smoke_flow") == {
        "type": "task_graph", "name": "smoke_flow", "days": None,
    }
    assert parse_command("task graph smoke_flow --days 7") == {
        "type": "task_graph", "name": "smoke_flow", "days": 7,
    }
    # a name is required (unlike health/handoffs, which may scan everything)
    assert parse_command("task graph")["type"] == "unknown"
    assert parse_command("task graph --days 7")["type"] == "unknown"
    assert parse_command("task graph a b")["type"] == "unknown"
