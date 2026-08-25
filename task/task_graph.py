"""Task state-machine visualisation: task JSON -> mermaid stateDiagram-v2.

A task is a recognition-gated state machine whose edges are *name references*
(`next` / `on_timeout` / a watchdog's `skip_to` / the task-level `on_finding`)
scattered across a JSON object -- and, once `includes` are merged, across
several files. Reading the file top-to-bottom tells you neither the flow nor
where a node came from. This module renders the merged graph so a human can
audit it at a glance: which branches are recovery paths, which jumps are
bug-skips, which nodes are agent hand-offs, which anchors are rotting.

Strictly read-only: nothing here touches the engine, the recognisers or any
run artefact. It only reads a task dict (as returned by
`task_loader.load_task` / `resolve_task`, i.e. *after* include merging and
`defaults` expansion) plus, optionally, the cross-run aggregate from
`anchor_health.scan_health` to tint nodes by how often they needed a fallback.

Two-pass resolution: every node name is indexed first, then every reference is
resolved against that index. A reference to a node that does not exist is NOT
an error here -- `load_task` would already have rejected it, but this module is
also handed hand-written / half-migrated dicts, and a dangling edge is exactly
the kind of mistake a human is looking at the picture to find. Those render as
a loud "未定义" state instead of blowing up.

Library module: no `print` (the CLI in `user_interface/cli_handler.py` prints
the paths); logging goes through the stdlib logger per `core.logger`.
"""

from __future__ import annotations

import hashlib
import html
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Union

from task.task_loader import MAIN_FILE_LABEL

_LOGGER = logging.getLogger(__name__)

#: Where `write_outputs` puts its artefacts by default (see outputs/README.md).
DEFAULT_GRAPH_DIR = Path("outputs") / "graph"

# --- edge kinds -------------------------------------------------------------
#: Ordinary `next` candidate: the normal forward transition.
EDGE_NEXT = "next"
#: A node's `on_timeout` escape (recognition budget exhausted -- a stall, NOT a
#: bug report; see the engine's bug-skip rules).
EDGE_TIMEOUT = "timeout"
#: A task-level watchdog's `skip_to`: report the bug, then keep testing.
EDGE_BUG_SKIP = "bug-skip"
#: The task-level `on_finding` fallback target (covers logcat crashes too).
EDGE_ON_FINDING = "on_finding"
#: Synthetic edge to mermaid's end marker for a node with an empty `next`.
EDGE_END = "end"

EDGE_KINDS = (EDGE_NEXT, EDGE_TIMEOUT, EDGE_BUG_SKIP, EDGE_ON_FINDING, EDGE_END)

#: Transition labels drawn on the diagram (ASCII: they are flow semantics, and
#: the node labels already carry the task's own Chinese names).
EDGE_LABELS = {
    EDGE_NEXT: "",  # the common case stays unlabelled so the picture breathes
    EDGE_TIMEOUT: "timeout",
    EDGE_BUG_SKIP: "bug-skip",
    EDGE_ON_FINDING: "on_finding",
    EDGE_END: "",
}

# --- node kinds -------------------------------------------------------------
KIND_NODE = "node"
#: A name referenced by an edge but absent from `nodes`.
KIND_DANGLING = "dangling"
#: Synthetic source for a watchdog's skip_to (a watchdog is task-level: its
#: jump can fire from ANY node, so it gets its own box rather than a fake edge
#: out of some arbitrary node).
KIND_WATCHDOG = "watchdog"
#: Synthetic source for the task-level `on_finding` fallback.
KIND_FINDING_HUB = "finding_hub"

# --- health overlay thresholds ---------------------------------------------
#: fallback_rate = (timeout_recoveries + popup_assisted_hits) / total hits, as
#: aggregated by anchor_health. Above WARN the anchor needed help often enough
#: to be worth a look; above BAD it is mostly *not* hitting directly any more.
HEALTH_WARN_FALLBACK = 0.2
HEALTH_BAD_FALLBACK = 0.5
#: Accumulated anchor drift events that make a node a rot suspect. Mirrors the
#: engine's per-run `engine.rot_suspect_timeouts` default (2).
HEALTH_ROT_DRIFT = 2


@dataclass
class GraphNode:
    """One box in the diagram (a task node, or a synthetic/dangling marker)."""

    name: str
    node_id: str = ""
    kind: str = KIND_NODE
    recognition: str = ""
    action: str = ""
    #: Which file defined it: `MAIN_FILE_LABEL` ("<task>") or an include ref.
    source: str = MAIN_FILE_LABEL
    is_entry: bool = False
    is_agent: bool = False
    has_finding: bool = False
    finding_severity: Optional[str] = None
    #: Populated by `render_mermaid` when a health aggregate is supplied.
    health: Optional[Dict] = None

    @property
    def from_include(self) -> bool:
        return self.kind == KIND_NODE and self.source != MAIN_FILE_LABEL


@dataclass
class GraphEdge:
    """A resolved reference between two boxes."""

    source: str  # key into TaskGraph.nodes
    target: str  # key into TaskGraph.nodes
    kind: str = EDGE_NEXT
    #: Extra context drawn next to the kind (e.g. which watchdog jumps here).
    note: str = ""


@dataclass
class TaskGraph:
    task_name: str = ""
    entry: Optional[str] = None
    nodes: Dict[str, GraphNode] = field(default_factory=dict)
    edges: List[GraphEdge] = field(default_factory=list)
    #: Names referenced by an edge but never defined (also present in `nodes`
    #: as KIND_DANGLING boxes).
    dangling: List[str] = field(default_factory=list)

    def stats(self) -> Dict[str, int]:
        """Counts for the CLI summary line."""
        out = {
            "nodes": sum(1 for n in self.nodes.values() if n.kind == KIND_NODE),
            "edges": len([e for e in self.edges if e.kind != EDGE_END]),
            "dangling": len(self.dangling),
            "agent_nodes": sum(1 for n in self.nodes.values() if n.is_agent),
            "finding_nodes": sum(1 for n in self.nodes.values() if n.has_finding),
            "include_nodes": sum(1 for n in self.nodes.values() if n.from_include),
        }
        for kind in EDGE_KINDS:
            out[f"edges_{kind.replace('-', '_')}"] = sum(
                1 for e in self.edges if e.kind == kind
            )
        return out


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def build_graph(task: Dict, task_name: str = "") -> TaskGraph:
    """Extract the visualisable graph model from a *merged* task dict.

    `task` is what `task_loader.load_task` returns: includes already merged,
    `defaults` already expanded, and (when includes were used) a `_merge`
    block whose `include_map` says which file each node came from.

    Pass 1 indexes the node names; pass 2 resolves every reference against
    that index, minting a `KIND_DANGLING` box for anything unresolved instead
    of raising -- the picture is *how* you find those.
    """
    graph = TaskGraph(task_name=task_name or str(task.get("name") or ""))
    raw_nodes = task.get("nodes")
    if not isinstance(raw_nodes, dict):
        _LOGGER.warning("task_graph: task '%s' has no 'nodes' object", graph.task_name)
        raw_nodes = {}

    include_map = _include_map(task)
    entry = task.get("entry")
    graph.entry = entry if isinstance(entry, str) else None

    # --- pass 1: index every declared node -------------------------------
    for name, node in raw_nodes.items():
        node = node if isinstance(node, dict) else {}
        recognition = node.get("recognition") if isinstance(node.get("recognition"), dict) else {}
        action = node.get("action") if isinstance(node.get("action"), dict) else {}
        action_type = action.get("type")
        finding = node.get("finding")
        graph.nodes[name] = GraphNode(
            name=name,
            node_id=_node_id(name),
            kind=KIND_NODE,
            recognition=_rec_summary(recognition),
            action=_act_summary(action),
            source=include_map.get(name, MAIN_FILE_LABEL),
            is_entry=(name == graph.entry),
            # "llm" is the deprecated alias the loader still accepts.
            is_agent=action_type in ("agent", "llm"),
            has_finding=finding is not None,
            finding_severity=(
                finding.get("severity") if isinstance(finding, dict) else None
            ),
        )

    # --- pass 2: resolve references --------------------------------------
    for name, node in raw_nodes.items():
        if not isinstance(node, dict):
            continue
        next_nodes = node.get("next")
        next_list = [n for n in next_nodes if isinstance(n, str)] if isinstance(next_nodes, list) else []
        for target in next_list:
            _add_edge(graph, name, target, EDGE_NEXT)
        if not next_list:
            # `"next": []` is the engine's "task done" marker.
            graph.edges.append(GraphEdge(source=name, target="[*]", kind=EDGE_END))
        on_timeout = node.get("on_timeout")
        if isinstance(on_timeout, str):
            _add_edge(graph, name, on_timeout, EDGE_TIMEOUT)

    # Entry may itself be missing (a hand-written dict; load_task would reject).
    if graph.entry is not None and graph.entry not in graph.nodes:
        _ensure_dangling(graph, graph.entry)

    _add_watchdog_edges(graph, task)
    _add_on_finding_edge(graph, task)
    return graph


def _add_watchdog_edges(graph: TaskGraph, task: Dict) -> None:
    """One synthetic box per watchdog that carries a `skip_to`.

    A watchdog is a task-level negative assertion checked after every step, so
    its jump has no single origin node; drawing it out of a real node would be
    a lie. Watchdogs without `skip_to` are not flow at all (they record a
    finding, maybe `fail_task`) and stay off the diagram.
    """
    watchdogs = task.get("watchdogs")
    if not isinstance(watchdogs, list):
        return
    for index, watchdog in enumerate(watchdogs):
        if not isinstance(watchdog, dict):
            continue
        skip_to = watchdog.get("skip_to")
        if not isinstance(skip_to, str) or not skip_to:
            continue
        label = _watchdog_label(watchdog)
        key = _unique_key(graph, f"@@watchdog#{index}")
        graph.nodes[key] = GraphNode(
            name=label,
            node_id=f"wd_{index}",
            kind=KIND_WATCHDOG,
        )
        _add_edge(graph, key, skip_to, EDGE_BUG_SKIP)


def _add_on_finding_edge(graph: TaskGraph, task: Dict) -> None:
    """The task-level `on_finding` recovery target (global bug-skip fallback)."""
    target = task.get("on_finding")
    if not isinstance(target, str) or not target:
        return
    key = _unique_key(graph, "@@on_finding")
    graph.nodes[key] = GraphNode(
        name="任意 finding（watchdog / logcat 崩溃）",
        node_id="bug_hub",
        kind=KIND_FINDING_HUB,
    )
    _add_edge(graph, key, target, EDGE_ON_FINDING)


def _add_edge(graph: TaskGraph, source: str, target: str, kind: str, note: str = "") -> None:
    if target not in graph.nodes:
        _ensure_dangling(graph, target)
    edge = GraphEdge(source=source, target=target, kind=kind, note=note)
    if edge not in graph.edges:
        graph.edges.append(edge)


def _ensure_dangling(graph: TaskGraph, name: str) -> None:
    """Mint a loud placeholder for a reference to an undeclared node."""
    if name in graph.nodes:
        return
    graph.nodes[name] = GraphNode(
        name=name, node_id=_node_id(name), kind=KIND_DANGLING
    )
    if name not in graph.dangling:
        graph.dangling.append(name)
    _LOGGER.warning(
        "task_graph: task '%s' references undefined node '%s'", graph.task_name, name
    )


def _include_map(task: Dict) -> Dict[str, str]:
    merge = task.get("_merge")
    if not isinstance(merge, dict):
        return {}
    include_map = merge.get("include_map")
    return include_map if isinstance(include_map, dict) else {}


def _unique_key(graph: TaskGraph, base: str) -> str:
    """A dict key for a synthetic box that cannot collide with a node name."""
    key = base
    while key in graph.nodes:
        key += "_"
    return key


def _node_id(name: str) -> str:
    """A mermaid-safe, stable, reproducible state id for any node name.

    Node names are Chinese in practically every real task, and mermaid state
    ids must be bare identifiers -- so the name becomes the *description* and
    the id is a hash of it. sha1 (not `hash()`, which is randomised per
    process): the same task must produce a byte-identical .mmd every run, or
    diffs of committed diagrams become noise.
    """
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"n_{digest}"


def _rec_summary(rec: Dict) -> str:
    rtype = rec.get("type")
    if not isinstance(rtype, str) or not rtype:
        return "?"
    for key in ("expected", "template", "label"):
        value = rec.get(key)
        if isinstance(value, str) and value:
            return f"{rtype}:{value}"
    return rtype


def _act_summary(act: Dict) -> str:
    atype = act.get("type")
    if not isinstance(atype, str) or not atype:
        return "?"
    if atype in ("agent", "llm"):
        return "agent"
    if atype == "custom":
        name = act.get("name")
        return f"custom:{name}" if isinstance(name, str) and name else "custom"
    if atype == "click" and act.get("target") == "recognized":
        return "click:命中处"
    return atype


def _watchdog_label(watchdog: Dict) -> str:
    wtype = watchdog.get("type", "?")
    for key in ("expected", "template", "label"):
        value = watchdog.get(key)
        if isinstance(value, str) and value:
            return f"watchdog {wtype}:{value}"
    message = watchdog.get("message")
    if isinstance(message, str) and message:
        return f"watchdog {wtype}:{message}"
    return f"watchdog {wtype}"


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

#: classDef names emitted into the diagram. One class per box (mermaid applies
#: the last `class` statement), so `_node_class` resolves a precedence rather
#: than stacking styles; anything a class cannot say (the include's file name,
#: the fallback percentage) also goes into the box's text label.
CLASS_ENTRY = "sEntry"
CLASS_AGENT = "sAgent"
CLASS_FINDING = "sFinding"
CLASS_INCLUDE = "sInclude"
CLASS_DANGLING = "sDangling"
CLASS_WATCHDOG = "sWatchdog"
CLASS_HEALTH_WARN = "sHealthWarn"
CLASS_HEALTH_BAD = "sHealthBad"

_CLASS_DEFS = (
    (CLASS_ENTRY, "fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px"),
    (CLASS_AGENT, "fill:#ede7f6,stroke:#5e35b1,stroke-width:2px,stroke-dasharray:4 3"),
    (CLASS_FINDING, "fill:#fff8e1,stroke:#ef6c00,stroke-width:2px"),
    (CLASS_INCLUDE, "fill:#e3f2fd,stroke:#1565c0,stroke-width:1px"),
    (CLASS_DANGLING, "fill:#ffebee,stroke:#b71c1c,stroke-width:3px"),
    (CLASS_WATCHDOG, "fill:#fce4ec,stroke:#ad1457,stroke-width:1px,stroke-dasharray:3 3"),
    (CLASS_HEALTH_WARN, "fill:#fff3e0,stroke:#e65100,stroke-width:2px"),
    (CLASS_HEALTH_BAD, "fill:#ffcdd2,stroke:#b71c1c,stroke-width:3px"),
)

LEGEND_LINES = (
    "入口=[*] 起始箭头（绿）  agent 交接=紫虚线  带 finding 的异常分支=橙  include 来源=蓝（标签内 ⟨来源文件⟩）",
    "watchdog/on_finding 触发源=粉虚线  悬空引用（next 指向未定义节点）=红粗框",
    "健康度叠加（--days）：fallback 偏高=橙  fallback 很高或锚点疑似腐烂=红粗框",
    "边：无标签=next 候选  timeout=on_timeout 兜底  bug-skip=watchdog skip_to  on_finding=任务级兜底",
)


def render_mermaid(graph: TaskGraph, health: Optional[Dict] = None) -> str:
    """Render a `TaskGraph` as a mermaid `stateDiagram-v2` source string.

    `health` is the cross-run aggregate from `anchor_health.scan_health`, in
    any of the shapes that call site can hand over: the whole
    `{task: bucket}` result, one task's `bucket`, or just its `nodes` map. Node
    boxes then get a fallback-rate tint and their rate in the label. Without it
    (no runs yet, or `--days` not given) the diagram renders plain.
    """
    node_health = _normalize_health(health, graph.task_name)
    lines: List[str] = []
    title = graph.task_name or "task"
    lines.append(f"%% 任务状态机：{title}")
    lines.append("%% 由 AutoPlayQA `task graph` 生成（只读视图，不影响引擎行为）")
    for legend in LEGEND_LINES:
        lines.append(f"%% 图例｜{legend}")
    lines.append("stateDiagram-v2")
    lines.append("    direction TB")

    # Boxes first, so ids exist before any transition mentions them.
    for key, node in graph.nodes.items():
        node.health = node_health.get(node.name) if node.kind == KIND_NODE else None
        lines.append(f'    state "{_state_label(node)}" as {node.node_id}')

    if graph.entry and graph.entry in graph.nodes:
        lines.append(f"    [*] --> {graph.nodes[graph.entry].node_id}")

    for edge in graph.edges:
        source = graph.nodes.get(edge.source)
        if source is None:
            continue
        if edge.kind == EDGE_END:
            lines.append(f"    {source.node_id} --> [*]")
            continue
        target = graph.nodes.get(edge.target)
        if target is None:
            continue
        label = _edge_label(edge)
        suffix = f" : {label}" if label else ""
        lines.append(f"    {source.node_id} --> {target.node_id}{suffix}")

    lines.append("")
    for class_name, style in _CLASS_DEFS:
        lines.append(f"    classDef {class_name} {style}")
    for key, node in graph.nodes.items():
        class_name = _node_class(node)
        if class_name:
            lines.append(f"    class {node.node_id} {class_name}")

    return "\n".join(lines) + "\n"


def _state_label(node: GraphNode) -> str:
    """The text inside a box. Mermaid state descriptions are quoted strings, so
    a literal double quote (game text does contain them) has to go."""
    parts = [node.name]
    if node.kind == KIND_DANGLING:
        parts.append("⚠ 未定义（悬空引用）")
    elif node.kind == KIND_NODE:
        detail = " / ".join(p for p in (node.recognition, node.action) if p)
        if detail:
            parts.append(detail)
        if node.from_include:
            parts.append(f"⟨{node.source}⟩")
        if node.has_finding:
            severity = node.finding_severity or "finding"
            parts.append(f"[{severity}]")
        health_note = _health_note(node.health)
        if health_note:
            parts.append(health_note)
    label = " · ".join(parts)
    return _sanitize_label(label)


def _health_note(health: Optional[Dict]) -> str:
    if not isinstance(health, dict):
        return ""
    rate = health.get("fallback_rate")
    drift = health.get("drift_count") or 0
    bits: List[str] = []
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
        bits.append(f"fallback {rate:.0%}")
    if isinstance(drift, (int, float)) and not isinstance(drift, bool) and drift:
        bits.append(f"drift {int(drift)}")
    return " ".join(bits)


def _sanitize_label(text: str) -> str:
    """Quotes end a mermaid description; newlines end the statement."""
    return text.replace('"', "'").replace("\n", " ").replace("\r", " ").strip()


def _edge_label(edge: GraphEdge) -> str:
    base = EDGE_LABELS.get(edge.kind, edge.kind)
    note = edge.note
    label = f"{base} ({note})" if base and note else (base or note)
    # A colon would start a second transition description.
    return label.replace(":", "-").replace("\n", " ").strip()


def _node_class(node: GraphNode) -> str:
    """Pick the single class a box gets.

    Precedence is "what a reviewer must not miss first": a broken reference
    beats a rotting anchor beats a hand-off beats provenance. Everything a
    losing class would have said is still in the label text, so nothing is
    actually hidden.

    Entry ranks LAST on purpose: the `[*] -->` start arrow already marks it
    unmistakably, and in real tasks the entry is usually a node pulled in from
    a boot include (`common/boot.json`) — letting entry win would
    erase the provenance colour from exactly the nodes people ask "wait, where
    is this one defined?" about.
    """
    if node.kind == KIND_DANGLING:
        return CLASS_DANGLING
    if node.kind in (KIND_WATCHDOG, KIND_FINDING_HUB):
        return CLASS_WATCHDOG
    health_class = _health_class(node.health)
    if health_class:
        return health_class
    if node.is_agent:
        return CLASS_AGENT
    if node.has_finding:
        return CLASS_FINDING
    if node.from_include:
        return CLASS_INCLUDE
    if node.is_entry:
        return CLASS_ENTRY
    return ""


def _health_class(health: Optional[Dict]) -> str:
    if not isinstance(health, dict):
        return ""
    rate = health.get("fallback_rate")
    rate = float(rate) if isinstance(rate, (int, float)) and not isinstance(rate, bool) else 0.0
    drift = health.get("drift_count")
    drift = drift if isinstance(drift, (int, float)) and not isinstance(drift, bool) else 0
    if rate >= HEALTH_BAD_FALLBACK or drift >= HEALTH_ROT_DRIFT:
        return CLASS_HEALTH_BAD
    if rate >= HEALTH_WARN_FALLBACK:
        return CLASS_HEALTH_WARN
    return ""


def _normalize_health(health: Optional[Dict], task_name: str) -> Dict[str, Dict]:
    """Accept any of scan_health's nesting levels and return {node: stats}.

    scan_health returns {task: {"runs", "nodes", "timeline"}}; callers variously
    have that, one bucket, or the bare node map. Sniffing the shape here keeps
    the CLI (and tests) from having to unwrap it correctly.
    """
    if not isinstance(health, dict) or not health:
        return {}
    if "nodes" in health and isinstance(health.get("nodes"), dict):
        return health["nodes"]
    bucket = health.get(task_name)
    if isinstance(bucket, dict) and isinstance(bucket.get("nodes"), dict):
        return bucket["nodes"]
    # A {task: bucket} map for some other task name: unwrap it only when there
    # is exactly one, otherwise we would be guessing.
    buckets = [v for v in health.values() if isinstance(v, dict) and isinstance(v.get("nodes"), dict)]
    if len(buckets) == 1:
        return buckets[0]["nodes"]
    if all(isinstance(v, dict) for v in health.values()):
        return health  # already a node map
    return {}


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>任务状态机 · {title}</title>
<!--
  本页用 CDN 上的 mermaid.js 在浏览器里渲染下面的图源。
  离线 / 内网打不开 CDN 时：直接用同目录的 {stem}.mmd —— 任何支持 mermaid 的
  查看器都能看（VS Code 的 Markdown Preview Mermaid、Typora、GitHub 的 ```mermaid
  代码块、https://mermaid.live 粘贴）。图源本身是纯文本，不依赖本页。
  由 AutoPlayQA `task graph` 生成：只读视图，不影响任务引擎行为。
-->
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0; padding: 24px; font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .sub {{ color: #777; font-size: 13px; margin: 0 0 16px; }}
  .legend {{ font-size: 13px; line-height: 1.7; background: rgba(127,127,127,.10);
            border-radius: 6px; padding: 10px 14px; margin: 0 0 18px; }}
  .diagram {{ overflow-x: auto; }}
  pre.mermaid {{ margin: 0; }}
  details {{ margin-top: 24px; }}
  details pre {{ overflow-x: auto; background: rgba(127,127,127,.10); padding: 12px; border-radius: 6px; }}
</style>
</head>
<body>
<h1>任务状态机 · {title}</h1>
<p class="sub">{subtitle}</p>
<div class="legend">{legend}</div>
<div class="diagram"><pre class="mermaid">{diagram}</pre></div>
<details><summary>mermaid 图源（{stem}.mmd）</summary><pre>{source}</pre></details>
<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.esm.min.mjs";
  mermaid.initialize({{ startOnLoad: true, theme: "default", securityLevel: "loose" }});
</script>
</body>
</html>
"""


def write_outputs(
    task_name: str,
    mermaid_str: str,
    out_dir: Union[str, Path] = DEFAULT_GRAPH_DIR,
    subtitle: str = "",
) -> List[Path]:
    """Write `<out_dir>/<task_name>/<task_name>.mmd` + `.html`; return both paths.

    The `.mmd` is the artefact of record (plain text, diffable, viewable in any
    mermaid-aware viewer); the `.html` is the double-click convenience wrapper
    around it and needs a CDN, which its own header comment says out loud.
    """
    target_dir = Path(out_dir) / task_name
    target_dir.mkdir(parents=True, exist_ok=True)
    mmd_path = target_dir / f"{task_name}.mmd"
    html_path = target_dir / f"{task_name}.html"

    mmd_path.write_text(mermaid_str, encoding="utf-8")
    escaped = html.escape(mermaid_str)
    page = _HTML_TEMPLATE.format(
        title=html.escape(task_name),
        stem=html.escape(task_name),
        subtitle=html.escape(subtitle or "只读视图：识别门控状态机的节点与转移"),
        legend="<br>".join(html.escape(line) for line in LEGEND_LINES),
        diagram=escaped,
        source=escaped,
    )
    html_path.write_text(page, encoding="utf-8")
    _LOGGER.info("task_graph: wrote %s and %s", mmd_path, html_path)
    return [mmd_path, html_path]
