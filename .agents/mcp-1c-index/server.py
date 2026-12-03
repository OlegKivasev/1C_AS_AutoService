"""
Lightweight zero-dependency MCP (Model Context Protocol) stdio server for 1C:Enterprise
extensions and configurations. Designed to minimize token usage and response latency.
"""

from __future__ import annotations

import io
import json
import sys
import traceback
from typing import Any

from bsl_checker import check_bsl_file
from indexer import OneCIndex, summarize_form_xml, summarize_metadata_xml

SERVER_INFO = {
    "name": "mcp-1c-index",
    "version": "1.0.0",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_project_map",
        "description": "Compact overview of metadata objects and BSL line counts in 'ext' or 'base'. Omits CommonPictures/StyleItems names by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "include_assets": {"type": "boolean", "description": "Include full lists of CommonPictures and StyleItems.", "default": False},
            },
        },
    },
    {
        "name": "find_symbols",
        "description": "Find BSL procedures/functions by name or overridden base method (&Вместо/&После/&Перед). Returns file, line range, directives (&НаКлиенте/&НаСервере), and params.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring of procedure/function name or overridden method name."},
                "scope": {"type": "string", "enum": ["ext", "base", "all"], "default": "ext"},
                "file_filter": {"type": "string", "description": "Optional path substring (e.g. 'ФормаЗаказНаряда' or 'АС_Агрегатор').", "default": ""},
                "export_only": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_procedures",
        "description": "List procedures/functions in a specific BSL module with signatures, compilation directives, extension annotations, and line ranges.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name (e.g. 'ФормаЗаказНаряда'), or dot ref ('Documents.ЗаказПокупателя.Form.ФормаЗаказНаряда')."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "filter_text": {"type": "string", "default": ""},
            },
            "required": ["file"],
        },
    },
    {
        "name": "get_procedure",
        "description": "Read the exact numbered code of a single BSL procedure/function without loading the entire module.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name, or dot ref of the BSL module."},
                "name": {"type": "string", "description": "Procedure/function name (or overridden base method name)."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "context_lines": {"type": "integer", "default": 0},
            },
            "required": ["file", "name"],
        },
    },
    {
        "name": "search_code",
        "description": "Search BSL code and return matching lines annotated with their enclosing procedure name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Text or regex pattern to search for."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "file_filter": {"type": "string", "default": ""},
                "is_regex": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 40},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "get_form_summary",
        "description": "Compact summary of a 1C Form.xml: form events, UI element events, commands, and attributes (skips BaseForm boilerplate to save tokens).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "form": {"type": "string", "description": "Form path, partial name (e.g. 'ФормаРМК' or 'ФормаЗаказНаряда'), or dot ref."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "filter_text": {"type": "string", "description": "Optional filter for events/commands/attributes/items (e.g. 'АС_').", "default": ""},
                "include_items": {"type": "boolean", "description": "Include UI ChildItems list (name, type, DataPath, CommandName).", "default": False},
            },
            "required": ["form"],
        },
    },
    {
        "name": "get_metadata_summary",
        "description": "Compact summary of a 1C metadata object XML (Document, Catalog, Register, CommonModule): properties, attributes, tabular sections, forms.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "object_path": {"type": "string", "description": "XML path or name (e.g. 'Documents/ЗаказПокупателя.xml' or 'Documents.ЗаказПокупателя')."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "filter_text": {"type": "string", "default": ""},
            },
            "required": ["object_path"],
        },
    },
    {
        "name": "reindex_1c",
        "description": "Manually rebuild SQLite index. Note: 'ext' auto-refreshes incrementally on every query; use this mainly for 'base'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "bsl_only": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "check_bsl",
        "description": "Fast static BSL validator for a module: block/preprocessor/paren balance, duplicate procs, client/server context compatibility, and CommonModule export/arg-count checks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name (e.g. 'АС_ИмпортЗаказаПоставщику'), or dot ref."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
            },
            "required": ["file"],
        },
    },
]


def _format_result(data: Any) -> str:
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


ASSET_TYPES = {"CommonPictures", "StyleItems"}


def _format_project_map_compact(data: dict[str, Any], include_assets: bool = False) -> str:
    lines = [f"# Project Map ({data['scope']}) | symbols: {data['total_symbols']}"]
    for obj_type, items in data.get("objects_by_type", {}).items():
        if not include_assets and obj_type in ASSET_TYPES:
            lines.append(f"{obj_type} ({len(items)}): <omitted, pass include_assets=true>")
            continue
        parts: list[str] = []
        for it in items:
            if it["bsl_lines"]:
                parts.append(f"{it['name']}({it['bsl_lines']}L)")
            else:
                parts.append(it["name"])
        lines.append(f"{obj_type} ({len(items)}): " + ", ".join(parts))
    return "\n".join(lines)


def _format_proc_sig(p: dict[str, Any]) -> str:
    parts: list[str] = []
    if p.get("directives"):
        parts.append(p["directives"])
    if p.get("ext_annotation"):
        tgt = f'("{p["ext_target"]}")' if p.get("ext_target") else ""
        parts.append(f"{p['ext_annotation']}{tgt}")
    if p.get("is_async"):
        parts.append("Async")
    kind = "Func" if p.get("kind") == "Function" else "Proc"
    exp = " Export" if p.get("is_export") else ""
    parts.append(f"{kind} {p['name']}({p.get('params', '')}){exp}")
    if p.get("region"):
        parts.append(f"[{p['region']}]")
    return " ".join(parts)


def _format_find_symbols_compact(hits: list[dict[str, Any]], query: str, scope: str) -> str:
    lines = [f"# find_symbols ({scope}) query={query!r} | {len(hits)} hits"]
    for h in hits:
        lines.append(f"[{h['scope']}] {h['rel_path']}:{h['start_line']}-{h['end_line']} {_format_proc_sig(h)}")
    return "\n".join(lines)


def _format_list_procedures_compact(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    lines = [f"# {data['rel_path']} ({data['scope']}, {data['size_kb']} KB) | {data['count']} procedures"]
    for p in data.get("procedures", []):
        lines.append(f"L{p['start_line']}-{p['end_line']} {_format_proc_sig(p)}")
    return "\n".join(lines)


def _format_search_code_compact(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    hits = data.get("hits", [])
    trunc = " (truncated)" if data.get("truncated") else ""
    lines = [
        f"# search_code ({data['scope']}) pattern={data['pattern']!r} | scanned={data['files_scanned']} hits={len(hits)}{trunc}"
    ]
    for h in hits:
        proc = f" [{h['procedure']}]" if h.get("procedure") else ""
        lines.append(f"{h['rel_path']}:{h['line']}{proc} {h['snippet']}")
    return "\n".join(lines)


def _format_metadata_compact(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    props = data.get("properties", {})
    name = props.get("Name", "")
    header = f"# {data.get('type', '')}.{name} ({data.get('size_kb', 0)} KB)"
    lines = [header, f"file: {data.get('file', '')}"]
    prop_items = [f"{k}={v}" for k, v in props.items() if k != "Name"]
    if prop_items:
        lines.append("props: " + ", ".join(prop_items))
    if data.get("extended_properties"):
        lines.append("extended: " + ", ".join(data["extended_properties"]))

    def _fmt_fields(title: str, fields: list[dict[str, Any]], cap: int = 60) -> None:
        if not fields:
            return
        lines.append(f"## {title} ({len(fields)}):")
        for f in fields[:cap]:
            t = f" [{f['type']}]" if f.get("type") else ""
            fl = "".join(f" [{flag}]" for flag in f.get("flags", []))
            syn = f' "{f["synonym"]}"' if f.get("synonym") and f["synonym"] != f.get("name") else ""
            bel = f" ({f['belonging']})" if f.get("belonging") else ""
            lines.append(f"- {f.get('name', '')}{t}{fl}{syn}{bel}")
        if len(fields) > cap:
            lines.append(f"... +{len(fields) - cap} more (use filter_text to narrow)")

    _fmt_fields("Attributes", data.get("attributes", []))
    _fmt_fields("Dimensions", data.get("dimensions", []))
    _fmt_fields("Resources", data.get("resources", []))

    tsecs = data.get("tabular_sections", [])
    if tsecs:
        lines.append(f"## TabularSections ({len(tsecs)}):")
        for ts in tsecs:
            attrs = ts.get("attributes", [])
            attr_names: list[str] = []
            for a in attrs[:40]:
                base_a = f"{a.get('name', '')}[{a.get('type', '')}]" if a.get("type") else a.get("name", "")
                fl_a = "".join(f"[{flag}]" for flag in a.get("flags", []))
                attr_names.append(f"{base_a}{fl_a}")
            suffix = f" (+{len(attrs) - 40} more)" if len(attrs) > 40 else ""
            lines.append(f"- {ts.get('name', '')} ({len(attrs)}): " + ", ".join(attr_names) + suffix)

    for key, label in (("forms", "Forms"), ("commands", "Commands"), ("templates", "Templates"), ("enum_values", "EnumValues")):
        vals = data.get(key)
        if vals:
            lines.append(f"{label} ({len(vals)}): " + ", ".join(vals[:60]) + (f" (+{len(vals) - 60})" if len(vals) > 60 else ""))

    return "\n".join(lines)


def _format_procedure_plain(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    meta_parts: list[str] = []
    if data.get("directives"):
        meta_parts.append(data["directives"])
    if data.get("ext_annotation"):
        tgt = f'("{data["ext_target"]}")' if data.get("ext_target") else ""
        meta_parts.append(f"{data['ext_annotation']}{tgt}")
    kind = "Func" if data.get("kind") == "Function" else "Proc"
    exp = " Export" if data.get("is_export") else ""
    meta_parts.append(f"{kind} {data['name']}{exp}")
    header1 = f"# {data['rel_path']}:{data['start_line']}-{data['end_line']} ({data['scope']})"
    header2 = "# " + " ".join(meta_parts)
    return f"{header1}\n{header2}\n{data['code']}"


def handle_tool_call(idx: OneCIndex, name: str, args: dict[str, Any]) -> Any:
    if name == "get_project_map":
        return _format_project_map_compact(
            idx.get_project_map(scope=args.get("scope", "ext")),
            include_assets=bool(args.get("include_assets", False)),
        )

    if name == "find_symbols":
        q = args.get("query", "")
        sc = args.get("scope", "ext")
        hits = idx.find_symbols(
            query=q,
            scope=sc,
            file_filter=args.get("file_filter", ""),
            export_only=bool(args.get("export_only", False)),
            limit=int(args.get("limit", 30)),
        )
        return _format_find_symbols_compact(hits, q, sc)

    if name == "list_procedures":
        return _format_list_procedures_compact(
            idx.list_module_procedures(
                file_query=args["file"],
                scope=args.get("scope", "ext"),
                filter_text=args.get("filter_text", ""),
            )
        )

    if name == "get_procedure":
        return _format_procedure_plain(
            idx.get_procedure_code(
                file_query=args["file"],
                proc_name=args["name"],
                scope=args.get("scope", "ext"),
                context_lines=int(args.get("context_lines", 0)),
            )
        )

    if name == "search_code":
        return _format_search_code_compact(
            idx.search_code(
                pattern=args["pattern"],
                scope=args.get("scope", "ext"),
                file_filter=args.get("file_filter", ""),
                is_regex=bool(args.get("is_regex", False)),
                limit=int(args.get("limit", 40)),
            )
        )

    if name == "get_form_summary":
        scope = args.get("scope", "ext")
        if scope == "ext":
            idx.ensure_ext_fresh()
        q = args["form"]
        path = idx.resolve_file(q, scope=scope, ext_filter=".xml", must_end_with="/form.xml")
        if path is None:
            return {"error": f"Form.xml not found for {q!r} in scope {scope!r}"}
        return summarize_form_xml(
            path,
            filter_text=args.get("filter_text", ""),
            include_items=bool(args.get("include_items", False)),
        )

    if name == "get_metadata_summary":
        scope = args.get("scope", "ext")
        if scope == "ext":
            idx.ensure_ext_fresh()
        q = args["object_path"]
        path = idx.resolve_file(q, scope=scope, ext_filter=".xml")
        if path is None and not q.lower().endswith(".xml"):
            path = idx.resolve_file(f"{q}.xml", scope=scope, ext_filter=".xml")
        if path is None:
            return {"error": f"Metadata XML not found for {q!r} in scope {scope!r}"}
        return _format_metadata_compact(summarize_metadata_xml(path, filter_text=args.get("filter_text", "")))

    if name == "reindex_1c":
        return idx.reindex_scope(
            scope=args.get("scope", "ext"),
            bsl_only=bool(args.get("bsl_only", False)),
        )

    if name == "check_bsl":
        return check_bsl_file(
            idx=idx,
            file_query=args["file"],
            scope=args.get("scope", "ext"),
        )

    raise ValueError(f"Unknown tool: {name}")


def send_json(out: io.TextIOWrapper, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    out.flush()


def main() -> None:
    # Ensure strict UTF-8 stdio on Windows
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")

    idx = OneCIndex()

    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue

        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            send_json(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                },
            )
            continue

        msg_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # Notifications have no 'id' and must not receive a response
        if msg_id is None:
            continue

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion", "2024-11-05")
                result = {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                }
                send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": result})

            elif method == "ping":
                send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": {}})

            elif method == "tools/list":
                send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})

            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                try:
                    data = handle_tool_call(idx, tool_name, tool_args)
                    text = data["code"] if isinstance(data, dict) and "code" in data and len(data) == 1 else _format_result(data)
                    is_err = isinstance(data, dict) and "error" in data and len(data) <= 2
                    send_json(
                        stdout,
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": {
                                "content": [{"type": "text", "text": text}],
                                "isError": is_err,
                            },
                        },
                    )
                except Exception as exc:
                    sys.stderr.write(traceback.format_exc() + "\n")
                    send_json(
                        stdout,
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": {
                                "content": [{"type": "text", "text": f"Tool error: {exc}"}],
                                "isError": True,
                            },
                        },
                    )

            else:
                send_json(
                    stdout,
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    },
                )

        except Exception as exc:
            sys.stderr.write(traceback.format_exc() + "\n")
            send_json(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                },
            )


if __name__ == "__main__":
    main()
