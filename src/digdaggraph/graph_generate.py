from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from graphviz import Digraph
from cron_descriptor import get_description

from .graph_blocks import Block
from .yaml_includes import DigLoader, resolve_includes
from .sql_extract import maybe_sql_path
from .html_pages import write_workflow_html_inline, write_sql_page, write_yaml_page
from .index_page import ScheduleEntry
from .constants import GRAPHS_DIR
from .logging_config import get_logger
from .td_meta import td_task_meta, td_console_links, td_tooltip  # NEW
from .digdag_meta import normalize_retry, retry_tooltip


logger = get_logger(__name__)


# -------- Operator palette (shapes/colors) ----------
# Extend here as you add awareness for more operators.
PALETTE = {
    "td>": dict(color="webgreen", shape="box"),
    "td_load>": dict(color="darkseagreen4", shape="cds"),
    "td_wait>": dict(color="darkgoldenrod3", shape="hexagon"),
    "td_for_each>": dict(color="lightskyblue4", shape="folder"),
    "http>": dict(color="darkgreen", shape="box"),
    "mail>": dict(color="crimson", shape="box"),
    "if>": dict(color="darkorchid2", shape="diamond"),
    "call>": dict(color="cornflowerblue", shape="box"),
    "require>": dict(color="cornflowerblue", shape="box"),
    "_do": dict(color="green", shape="note"),
    "_error": dict(color="red", shape="Mcircle"),
}


def _style_for(key: str) -> Dict[str, str]:
    # Normalize e.g., "td>" or "td_load>" etc.; default style if unknown
    return PALETTE.get(key, {"color": "lightslategrey", "shape": "box"})


def _proj_from_path(filepath: str) -> str:
    return Path(filepath).parent.name


def _wf_from_path(filepath: str) -> str:
    return Path(filepath).name


def _workflow_html_abs(filepath: str) -> Path:
    project = _proj_from_path(filepath)
    wf_html = _wf_from_path(filepath).replace(".dig", ".html")
    return Path(os.getcwd()) / GRAPHS_DIR / project / wf_html


def _workflow_html_href(filepath: str) -> str:
    project = _proj_from_path(filepath)
    wf_html = _wf_from_path(filepath).replace(".dig", ".html")
    return f"./{GRAPHS_DIR}/{project}/{wf_html}"


def _kv_lines(d: Dict[str, Any], prefix: str = "") -> List[str]:
    lines: List[str] = []
    for k, v in d.items():
        if isinstance(v, dict):
            lines.append(f"{prefix}{k}:")
            lines.extend(_kv_lines(v, prefix + "  "))
        else:
            lines.append(f"{prefix}{k}: {v}")
    return lines


def _smart_export_label(export_data: Dict[str, Any], included_files: List[str] = None) -> tuple[str, bool]:
    """
    Create a concise, readable export label that avoids horizontal scrolling.
    Summarizes large arrays instead of displaying full content.

    Returns: (label_text, is_summarized)
    """
    lines = ["_export"]
    is_summarized = False
    MAX_LABEL_LENGTH = 8000  # Stay well under 16KB Graphviz limit

    # Show included files if any
    if included_files:
        is_summarized = True
        lines.append("")
        lines.append("  📁 Included files:")
        for inc_file in included_files:
            filename = Path(inc_file).name
            lines.append(f"    • {filename}")
        lines.append("")

    # Process export content
    for key, val in export_data.items():
        if isinstance(val, list) and len(val) > 3:
            # Large array - show summary instead
            is_summarized = True
            lines.append(f"  {key}: [{len(val)} items]")
            lines.append(f"    Preview:")
            # Show first 2 items
            for i, item in enumerate(val[:2]):
                if isinstance(item, dict):
                    # For dict items, show a key field if available
                    display = item.get("target_table") or item.get("name") or str(item)[:40]
                    lines.append(f"      • {display}")
                else:
                    lines.append(f"      • {str(item)[:60]}")
            if len(val) > 2:
                lines.append(f"      ... and {len(val) - 2} more items")
        elif isinstance(val, str) and len(val) > 80:
            # Long string - truncate
            is_summarized = True
            lines.append(f"  {key}: {val[:77]}...")
        elif isinstance(val, dict):
            # Nested dict - show keys
            lines.append(f"  {key}:")
            for k2, v2 in val.items():
                if isinstance(v2, str) and len(str(v2)) < 60:
                    lines.append(f"    {k2}: {v2}")
                else:
                    lines.append(f"    {k2}: ...")
        else:
            # Simple value
            lines.append(f"  {key}: {val}")

        # Check if we're approaching the limit
        current_length = sum(len(line) for line in lines)
        if current_length > MAX_LABEL_LENGTH:
            lines.append("  ... (content truncated)")
            is_summarized = True
            break

    # Add footer if summarized
    if is_summarized:
        lines.append("")
        lines.append("  📄 Click to view source files")

    return "\n".join(lines), is_summarized


def _extract_export_includes(filepath: str) -> List[str]:
    """
    Parse the .dig file to find !include directives in the _export section.
    Returns list of included YAML file paths relative to the .dig file.
    """
    import re
    includes = []

    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()

        lines = content.split('\n')
        in_export = False
        export_indent = None

        for line in lines:
            stripped = line.lstrip()
            current_indent = len(line) - len(stripped)

            # Detect entering _export section
            if stripped.startswith('_export:'):
                in_export = True
                export_indent = current_indent
                continue

            # Detect leaving _export section (back to same or lower indentation)
            if in_export and export_indent is not None:
                if stripped and current_indent <= export_indent:
                    break

            # Look for !include directives
            if in_export and '!include' in line:
                # Match both "!include : path" and "!include: path"
                match = re.search(r'!include\s*:\s*(.+)', line)
                if match:
                    include_path = match.group(1).strip()
                    includes.append(include_path)

    except Exception as e:
        logger.warning(f"Could not parse includes from {filepath}: {e}")

    return includes


def _source_dig_href(filepath: str, output_dir: Path, workflow: str) -> str:
    """Calculate relative path from output_dir back to source .dig file location."""
    abs_filepath = Path(filepath).resolve()
    cwd = Path(os.getcwd()).resolve()

    try:
        rel_path = abs_filepath.relative_to(cwd)
    except ValueError:
        # If not relative to cwd, use project/workflow path
        project = _proj_from_path(filepath)
        rel_path = Path(project) / workflow

    return f"../../{rel_path}"


def _create_export_sources_page(filepath: str, included_files: List[str], output_dir: Path) -> str:
    """
    Create an HTML page listing all source files for the _export section.
    Also generates HTML viewer pages for YAML files and .dig file.
    Returns the relative URL to this page from the workflow HTML.
    """
    from .html_theme import dark_base_css
    from .html_pages import write_yaml_page

    dig_file = Path(filepath)
    project = _proj_from_path(filepath)
    workflow = _wf_from_path(filepath)

    # Unique filename for this workflow's export sources page
    sources_filename = f"_export_sources_{workflow.replace('.dig', '.html')}"
    sources_path = output_dir / sources_filename

    files_html = []

    # Add main .dig file - create HTML viewer for it
    try:
        dig_content = dig_file.read_text(encoding='utf-8')
        dig_viewer_filename = f"_source_{workflow.replace('.dig', '.html')}"
        dig_viewer_path = output_dir / dig_viewer_filename

        write_yaml_page(
            project=project,
            yaml_path=workflow,
            yaml_text=dig_content,
            back_href=f"./{sources_filename}",
            out_html_abs=dig_viewer_path
        )

        files_html.append(
            f'<li><a href="./{dig_viewer_filename}">📄 {workflow}</a> '
            f'<span class="muted">(main workflow)</span></li>'
        )
    except Exception as e:
        logger.warning(f"Could not create viewer for {workflow}: {e}")

    # Add included YAML files - create HTML viewers for each
    for inc_file in included_files:
        inc_abs = (dig_file.parent / inc_file).resolve()
        try:
            yaml_content = inc_abs.read_text(encoding='utf-8')

            # Create unique filename for this YAML viewer
            yaml_safe_name = inc_file.replace('/', '_').replace('\\', '_').replace('.yml', '.html')
            workflow_prefix = workflow.replace('.dig', '')
            yaml_viewer_filename = f"_yaml_{workflow_prefix}_{yaml_safe_name}"
            yaml_viewer_path = output_dir / yaml_viewer_filename

            write_yaml_page(
                project=project,
                yaml_path=inc_file,
                yaml_text=yaml_content,
                back_href=f"./{sources_filename}",
                out_html_abs=yaml_viewer_path
            )

            files_html.append(f'<li><a href="./{yaml_viewer_filename}">📁 {inc_file}</a></li>')
        except Exception as e:
            logger.warning(f"Could not create viewer for {inc_file}: {e}")

    # Create the export sources index page
    files_list_html = "\n    ".join(files_html)

    html_content = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{project} · _export Configuration Sources</title>
  <style>{dark_base_css()}
    .file-list{{list-style:none;padding:0}}
    .file-list li{{padding:8px 0;border-bottom:1px solid var(--border)}}
    .file-list li:last-child{{border-bottom:none}}
    .file-list a{{color:var(--accent);text-decoration:none;font-size:14px}}
    .file-list a:hover{{text-decoration:underline}}
  </style>
</head>
<body>

<header>
  <div class="wrap">
    <h1>{project} <span class="muted">/</span> {workflow.replace('.dig', '')}</h1>
    <div class="muted">_export Configuration Sources</div>
  </div>
</header>

<main class="wrap">
  <div class="card" style="padding:16px">
    <h3>Source Files:</h3>
    <ul class="file-list">
    {files_list_html}
    </ul>
  </div>
</main>

<a class="btn-back" href="./{workflow.replace('.dig', '.html')}" title="Back to workflow">← Back to Workflow Graph</a>

</body>
</html>"""

    sources_path.write_text(html_content, encoding='utf-8')
    logger.info(f"Created export sources page: {sources_path}")

    # Return relative URL from workflow HTML to this sources page
    return f"./{sources_filename}"


def _load_block_tree(
    root: Block,
    data: Optional[Dict[str, Any]],
    filepath: str,
    schedule_entries: List[ScheduleEntry],
) -> None:
    root.penwidth = 1.0
    root.URL = ""
    dirpath = str(Path(filepath).parent) + "/"

    if data is None:
        data = {"Empty Task": "This is empty dummy task"}

    # Prefer reading global exports once for td meta
    global_exports = data.get("_export", {}) if isinstance(data, dict) else {}

    for key in list(data.keys()):
        val = data.get(key)
        logger.info(f"{key} --> {val}")

        project = _proj_from_path(filepath)
        workflow_name = _wf_from_path(filepath)

        if key == "timezone":
            st = _style_for("timezone")
            root.append(val, color="mediumspringgreen", shape="cds")

        if key == "schedule":
            if isinstance(val, dict) and "cron>" in val:
                label = f"{json.dumps(val)}\n{get_description(val['cron>'])}"
            else:
                label = f"{key}\n{json.dumps(val)}"
            st = _style_for("schedule")
            root.append(label=label, color="magenta1", URL="", shape="component")
            schedule_entries.append(
                ScheduleEntry(
                    project=project,
                    workflow=workflow_name,
                    schedule_text=label,
                    href=_workflow_html_href(filepath),
                )
            )

        if key == "_export":
            # Extract includes from the .dig file
            included_files = _extract_export_includes(filepath)

            # Use smart label that summarizes large content
            label, is_summarized = _smart_export_label(val, included_files)

            # Create export sources page if we have included files
            export_url = ""
            if is_summarized and included_files:
                project = _proj_from_path(filepath)
                output_dir = Path(os.getcwd()) / GRAPHS_DIR / project
                output_dir.mkdir(parents=True, exist_ok=True)
                export_url = _create_export_sources_page(filepath, included_files, output_dir)

            st = _style_for("_export")
            root.append(label=label, color="goldenrod4", URL=export_url, shape="box3d", penwidth=2.0)

        if key == "_parallel":
            root.color = "purple2"
            root.parallel = val

        # ---- TD operator awareness ----
        if key in ("td>", "td_load>", "td_wait>", "td_for_each>"):
            st = _style_for(key)
            root.color = st["color"]
            root.shape = st["shape"]
            root.penwidth = 1.5
            root.label = f"{root.label}\n{val}"

            # TD meta + tooltip
            meta = td_task_meta(val, global_exports)
            root.tooltip = td_tooltip(meta)

            # If it's a td> query (not load/wait/for_each) and references SQL, generate a page + link
            if key == "td>":
                sql_path = maybe_sql_path(val)
                if sql_path:
                    workflow_html_abs = _workflow_html_abs(filepath)
                    src_sql_abs = Path(filepath).parent / sql_path  # read relative to .dig
                    logger.info(f"Reading SQL from {src_sql_abs}")

                    # Output under graphs/<project>/queries/... .html
                    out_html_abs = (
                        Path(os.getcwd()) / GRAPHS_DIR / project / Path(sql_path).with_suffix(".html")
                    )
                    out_html_abs.parent.mkdir(parents=True, exist_ok=True)

                    try:
                        sql_text = src_sql_abs.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        sql_text = f"-- FileNotFoundError: {src_sql_abs}"
                        logger.warning(f"SQL file not found: {src_sql_abs}")

                    # TD Console links
                    links = td_console_links(meta, sql_text)

                    # Back link + write SQL page (now with meta & links)
                    back_href = os.path.relpath(workflow_html_abs, out_html_abs.parent).replace(
                        "\\", "/"
                    )
                    write_sql_page(
                        project=project,
                        querypath=sql_path,
                        sql_text=sql_text,
                        back_href=back_href,
                        out_html_abs=out_html_abs,
                        td_meta=meta,
                        td_links=links,
                    )

                    # Link the graph node to the generated SQL page
                    href_from_workflow = os.path.relpath(
                        out_html_abs, workflow_html_abs.parent
                    ).replace("\\", "/")
                    root.URL = href_from_workflow

            # If it's a td_for_each> query and references SQL, generate a page + link
            if key == "td_for_each>":
                sql_path = maybe_sql_path(val)
                if sql_path:
                    workflow_html_abs = _workflow_html_abs(filepath)
                    src_sql_abs = Path(filepath).parent / sql_path
                    logger.info(f"Reading SQL from td_for_each>: {src_sql_abs}")

                    # Output under graphs/<project>/queries/... .html
                    out_html_abs = (
                        Path(os.getcwd()) / GRAPHS_DIR / project / Path(sql_path).with_suffix(".html")
                    )
                    out_html_abs.parent.mkdir(parents=True, exist_ok=True)

                    try:
                        sql_text = src_sql_abs.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        sql_text = f"-- FileNotFoundError: {src_sql_abs}"
                        logger.warning(f"SQL file not found: {src_sql_abs}")

                    # Back link + write SQL page
                    back_href = os.path.relpath(workflow_html_abs, out_html_abs.parent).replace(
                        "\\", "/"
                    )
                    write_sql_page(
                        project=project,
                        querypath=sql_path,
                        sql_text=sql_text,
                        back_href=back_href,
                        out_html_abs=out_html_abs,
                        td_meta=meta,
                        td_links=td_console_links(meta, sql_text),
                    )

                    # Link the graph node to the generated SQL page
                    href_from_workflow = os.path.relpath(
                        out_html_abs, workflow_html_abs.parent
                    ).replace("\\", "/")
                    root.URL = href_from_workflow

        # Other ops (http/mail/if/call/require)
        if key == "http>":
            st = _style_for("http>")
            root.color = st["color"]
            root.shape = st["shape"]
            root.label = f"{root.label}\n{val}"

        if key == "mail>":
            st = _style_for("mail>")
            root.color = st["color"]
            root.shape = st["shape"]
            root.label = f"{root.label}\n{val}"

        if key == "if>":
            st = _style_for("if>")
            root.color = st["color"]
            root.shape = st["shape"]
            root.label = f"{root.label}\nif {val}"

        if key in ("call>", "require>"):
            st = _style_for(key)
            fpath = dirpath + val
            root.color = st["color"]
            root.shape = st["shape"]
            root.penwidth = 3.0
            if not fpath.endswith(".dig"):
                fpath += ".dig"
                root.label = f"{root.label}\n{val}.dig"
                root.URL = f"./{val}.html"
            if not os.path.exists(fpath):
                for p in Path(fpath).parent.parent.rglob(f"{val}.dig"):
                    root.URL = f"../{p.parent.name}/{val}.html"

        if key in ["_do"]:
            st = _style_for("_do")
            block = root.append(key, penwidth=1.0, color=st["color"], shape=st["shape"])
            _load_block_tree(block, val, filepath, schedule_entries)

        if key in ["_else_do"]:
            st = _style_for("_do")  # Use same style as _do
            block = root.append(key, penwidth=1.0, color=st["color"], shape=st["shape"])
            _load_block_tree(block, val, filepath, schedule_entries)

        if key in ["_error"]:
            st = _style_for("_error")
            block = root.append(key, penwidth=1.0, color=st["color"], shape=st["shape"])
            _load_block_tree(block, val, filepath, schedule_entries)
        
                # --- Digdag retry annotation ---
        if key == "_retry":
            rt = normalize_retry(val)
            if rt:
                # Append a line to the node label for quick visibility
                root.label = f"{root.label}\n_retry: {rt.get('limit', val)}"
                # Enrich tooltip (append; keep existing content)
                tip = retry_tooltip(rt)
                if tip:
                    root.tooltip = (root.tooltip + " • " + tip) if root.tooltip else tip


        # Only process tasks starting with '+'
        if not key.startswith("+"):
            continue

        if root.label == "Click to HomePage":
            from .constants import SCHEDULE_INDEX_FILE

            root.URL = f"../../{SCHEDULE_INDEX_FILE}"

        child = root.append(key)
        _load_block_tree(child, val, filepath, schedule_entries)


def generate_graph(input_filepath: str, output_dot_file: str) -> None:
    """
    Build the graph for a single .dig file, render SVG + inline-HTML page,
    and generate SQL pages for any td> file references.
    """
    dot = Digraph(format="svg", edge_attr={"color": "red"})
    dot.attr(target="_top")
    root = Block("root", "Click to HomePage", "brown")

    try:
        with open(input_filepath, encoding="utf-8") as f:
            import yaml

            data_raw = yaml.load(f, Loader=DigLoader)
            data = resolve_includes(data_raw)
            _load_block_tree(root, data, input_filepath, [])
    except FileNotFoundError:
        logger.error(f"Input file not found: {input_filepath}")
        return
    except Exception as e:
        logger.error(f"Error loading workflow {input_filepath}: {e}", exc_info=True)
        return

    root.draw(dot)

    try:
        dot.render(output_dot_file)
    except Exception as e:
        logger.error(f"Error rendering graph for {input_filepath}: {e}", exc_info=True)
        return

    svg_path = output_dot_file + ".svg"
    try:
        svg_text = Path(svg_path).read_text(encoding="utf-8")
    except Exception as e:
        logger.error(f"Failed reading SVG {svg_path}: {e}")
        svg_text = (
            "<svg xmlns='http://www.w3.org/2000/svg'><text x='10' y='20'>SVG read error</text></svg>"
        )

    html_path = output_dot_file + ".html"
    project = _proj_from_path(input_filepath)
    workflow = _wf_from_path(input_filepath)
    write_workflow_html_inline(svg_text, html_path, project, workflow)
