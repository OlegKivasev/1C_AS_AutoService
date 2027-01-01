"""
Lightweight zero-dependency MCP (Model Context Protocol) stdio server for 1C:Enterprise
extensions and configurations. Designed to minimize token usage and response latency.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import signal
import sys
import threading
import traceback
from typing import Any

from pathlib import Path
from bsl_checker import check_bsl_file
from indexer import OneCIndex, summarize_form_xml, summarize_metadata_xml
from platform_api import PlatformApiIndex
from xml_checker import check_extension_xml

_PLATFORM_API = PlatformApiIndex(Path(__file__).parent / "platform_api.db")

SERVER_INFO = {
    "name": "mcp-1c-index",
    "version": "1.5.0",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_project_map",
        "description": "Compact overview of metadata objects and BSL line counts in 'ext' or 'base'. Omits CommonPictures/StyleItems names by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "object_type": {
                    "type": "string",
                    "description": "Optional filter by metadata type (e.g. 'Documents', 'CommonModules', 'Catalogs').",
                    "default": "",
                },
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
        "description": "Read the exact numbered code of one or multiple BSL procedures/functions from a module without loading the entire module. Pass 'name' for a single procedure (with optional around_line/radius or start_offset/max_lines slicing for huge procedures) or 'names' for batch reading in one call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name, or dot ref of the BSL module."},
                "name": {"type": "string", "description": "Single procedure/function name (or overridden base method name)."},
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Batch list of procedure/function names to read from the same module in one call.",
                },
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "context_lines": {"type": "integer", "default": 0},
                "around_line": {
                    "type": "integer",
                    "description": "Optional 1-based file line number (e.g. from search_code) to return only a focused window around that line within the procedure.",
                    "default": 0,
                },
                "radius": {
                    "type": "integer",
                    "description": "Number of lines before and after around_line (default 40).",
                    "default": 40,
                },
                "start_offset": {
                    "type": "integer",
                    "description": "Optional 0-based line offset from procedure start for chunked reading of long procedures.",
                    "default": 0,
                },
                "max_lines": {
                    "type": "integer",
                    "description": "Optional max lines to return for a single long procedure (0 = full procedure).",
                    "default": 0,
                },
                "max_total_lines": {
                    "type": "integer",
                    "description": "Line budget for batch mode ('names'), default 800.",
                    "default": 800,
                },
            },
            "required": ["file"],
        },
    },
    {
        "name": "extract_json_keys",
        "description": "Extract JSON/Structure/Map field keys constructed inside one or more BSL procedures (Новый Структура, Вставить/Insert, Map[key]=...) with nested variable links. Ideal for verifying 1C <-> TypeScript/JS API contracts without reading full serialization code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name, or dot ref of the BSL module."},
                "name": {"type": "string", "description": "Optional single procedure/function name. Omit both 'name' and 'names' to inspect all procedures in the module that construct structures/maps.", "default": ""},
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of procedure/function names to inspect in one call.",
                },
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
            },
            "required": ["file"],
        },
    },
    {
        "name": "search_code",
        "description": "Search BSL code and return matching lines annotated with their enclosing procedure name. Pass either 'pattern' (literal or regex with is_regex=true) or 'queries' (array of literal OR terms). Uses SQLite FTS5 trigram index when built.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Text or regex pattern to search for (optional when 'queries' is provided).", "default": ""},
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of literal substrings to match with OR in one call (accelerated via FTS5).",
                },
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "file_filter": {"type": "string", "description": "Optional path substring (e.g. 'Documents/ЗаказПокупателя' or 'CommonModules/'). Required for scope='base' when FTS5 cannot be used.", "default": ""},
                "is_regex": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 40},
            },
        },
    },
    {
        "name": "get_form_summary",
        "description": "Compact summary of a 1C Form.xml: form events, UI element events, commands, and attributes (skips BaseForm boilerplate to save tokens; set include_base_events=true to also inspect inherited BaseForm event bindings).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "form": {"type": "string", "description": "Form path, partial name (e.g. 'ФормаРМК' or 'ФормаЗаказНаряда'), or dot ref."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "filter_text": {"type": "string", "description": "Optional filter for events/commands/attributes/items (e.g. 'АС_').", "default": ""},
                "include_items": {"type": "boolean", "description": "Include UI ChildItems list (name, type, parent path, DataPath, CommandName).", "default": False},
                "include_base_events": {"type": "boolean", "description": "Include inherited form and element event bindings from BaseForm (marked with source='base').", "default": False},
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
        "description": "Manually rebuild SQLite index (and optional FTS5 full-text index). Note: 'ext' auto-refreshes incrementally on every query; use this mainly for 'base'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
                "bsl_only": {"type": "boolean", "default": False},
                "with_fts": {"type": "boolean", "description": "Build/update SQLite FTS5 trigram full-text index for fast search_code (default: true).", "default": True},
            },
        },
    },
    {
        "name": "check_bsl",
        "description": "Fast static BSL validator for a module: block/preprocessor/paren balance, duplicate procs, client/server context & XDTO serialization safety, CommonModule export/arg-count checks, 1C Query (SQL) trap checks (ПРЕДСТАВЛЕНИЕ in ORDER BY/WHERE, duplicate temp tables), and 1C platform API validation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Relative path, partial name (e.g. 'АС_ИмпортЗаказаПоставщику'), or dot ref."},
                "scope": {"type": "string", "enum": ["ext", "base"], "default": "ext"},
            },
            "required": ["file"],
        },
    },
    {
        "name": "check_extension_xml",
        "description": "Fast static validator for extension XML & Form.xml files: detects malformed XML, 1C 8.5 Form.xml import hang hazards (<v8:TypeSet>, <ChoiceList>, missing <AutoCommandBar>, duplicate element/attribute IDs), duplicate metadata UUIDs, missing Adopted ExtendedConfigurationObject, and missing files declared in Configuration.xml.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of relative XML paths inside ext/src. Omit to validate the entire extension.",
                },
                "check_config": {
                    "type": "boolean",
                    "description": "Also cross-check Configuration.xml and ConfigDumpInfo.xml (default: true).",
                    "default": True,
                },
            },
        },
    },
    {
        "name": "get_platform_type",
        "description": "Lookup 1C:Enterprise platform type, form control extension, system enum, or method signature ('Тип.Метод' or global/form method name) in the indexed Syntax Assistant.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Type, enum, method, or Type.Method (Russian or English, e.g. 'ГруппаФормы', 'ПоказатьВыборИзСписка', 'СписокЗначений.ПоказатьВыборЭлемента', 'ГруппыИЭлементы')."},
                "filter_member": {"type": "string", "description": "Optional substring filter for property/method/value names (auto-includes full signatures when <=8 methods match).", "default": ""},
            },
            "required": ["name"],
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
    mode = f" [{data['search_mode']}]" if data.get("search_mode") else ""
    lines = [
        f"# search_code ({data['scope']}) pattern={data['pattern']!r} | scanned={data['files_scanned']}{mode} hits={len(hits)}{trunc}"
    ]
    for h in hits:
        proc = f" [{h['procedure']}]" if h.get("procedure") else ""
        lines.append(f"{h['rel_path']}:{h['line']}{proc} {h['snippet']}")
    if data.get("hint"):
        lines.append(f"# hint: {data['hint']}")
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
    if data.get("sliced"):
        header1 += f" [slice of L{data['proc_start_line']}-{data['proc_end_line']}]"
    header2 = "# " + " ".join(meta_parts)
    out = f"{header1}\n{header2}\n{data['code']}"
    if data.get("next_offset") is not None:
        out += f"\n# ... more lines until L{data['proc_end_line']} (pass start_offset={data['next_offset']} for next chunk)"
    return out


def _format_procedures_batch_plain(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    blocks: list[str] = [
        f"# Batch get_procedure: {data['rel_path']} ({data['scope']}) | {len(data['procedures'])} procs, {data['total_lines']} lines"
    ]
    for p in data.get("procedures", []):
        meta_parts: list[str] = []
        if p.get("directives"):
            meta_parts.append(p["directives"])
        if p.get("ext_annotation"):
            tgt = f'("{p["ext_target"]}")' if p.get("ext_target") else ""
            meta_parts.append(f"{p['ext_annotation']}{tgt}")
        kind = "Func" if p.get("kind") == "Function" else "Proc"
        exp = " Export" if p.get("is_export") else ""
        meta_parts.append(f"{kind} {p['name']}{exp}")
        blocks.append(f"## L{p['start_line']}-{p['end_line']} {' '.join(meta_parts)}\n{p['code']}")
    if data.get("missing"):
        miss_parts = [
            f"{m['name']}" + (f" (similar: {', '.join(m['similar'][:4])})" if m.get("similar") else "")
            for m in data["missing"]
        ]
        blocks.append("# Missing: " + "; ".join(miss_parts))
    if data.get("skipped_budget"):
        sk_parts = [f"{s['name']} (L{s['start_line']}-{s['end_line']}, {s['lines']}L)" for s in data["skipped_budget"]]
        blocks.append("# Skipped (max_total_lines budget): " + ", ".join(sk_parts))
    return "\n\n".join(blocks)


def _format_json_keys_compact(data: dict[str, Any]) -> str:
    if "error" in data:
        return json.dumps(data, ensure_ascii=False)
    lines: list[str] = [
        f"# extract_json_keys: {data['rel_path']} ({data['scope']}) | {len(data.get('procedures', []))} procedures"
    ]
    for proc in data.get("procedures", []):
        lines.append(f"## {proc['name']} (L{proc['start_line']}-{proc['end_line']})")
        structs = proc.get("structures", [])
        if not structs:
            lines.append("- <no Structure/Map keys>")
            continue
        for st in structs:
            refs = st.get("refs") or {}
            key_tokens = [f"{k}->{refs[k]}" if k in refs else k for k in st["keys"]]
            lines.append(f"- {st['var']} ({st['kind']}, L{st['line']}): " + ", ".join(key_tokens))
    if data.get("missing"):
        miss_parts = [
            f"{m['name']}" + (f" (similar: {', '.join(m['similar'][:4])})" if m.get("similar") else "")
            for m in data["missing"]
        ]
        lines.append("# Missing: " + "; ".join(miss_parts))
    return "\n".join(lines)


def handle_tool_call(idx: OneCIndex, name: str, args: dict[str, Any]) -> Any:
    if name == "get_project_map":
        return _format_project_map_compact(
            idx.get_project_map(
                scope=args.get("scope", "ext"),
                object_type=args.get("object_type", ""),
            ),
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
        names_arg = args.get("names")
        if isinstance(names_arg, list) and len(names_arg) > 0:
            if len(names_arg) == 1 and not args.get("name"):
                return _format_procedure_plain(
                    idx.get_procedure_code(
                        file_query=args["file"],
                        proc_name=str(names_arg[0]),
                        scope=args.get("scope", "ext"),
                        context_lines=int(args.get("context_lines", 0)),
                        around_line=int(args.get("around_line", 0)),
                        radius=int(args.get("radius", 40)),
                        start_offset=int(args.get("start_offset", 0)),
                        max_lines=int(args.get("max_lines", 0)),
                    )
                )
            combined_names = ([args["name"]] if args.get("name") else []) + list(names_arg)
            return _format_procedures_batch_plain(
                idx.get_procedures_code(
                    file_query=args["file"],
                    proc_names=combined_names,
                    scope=args.get("scope", "ext"),
                    context_lines=int(args.get("context_lines", 0)),
                    max_total_lines=int(args.get("max_total_lines", 800)),
                )
            )
        if not args.get("name"):
            return {"error": "Pass either 'name' or 'names' to get_procedure."}
        return _format_procedure_plain(
            idx.get_procedure_code(
                file_query=args["file"],
                proc_name=args["name"],
                scope=args.get("scope", "ext"),
                context_lines=int(args.get("context_lines", 0)),
                around_line=int(args.get("around_line", 0)),
                radius=int(args.get("radius", 40)),
                start_offset=int(args.get("start_offset", 0)),
                max_lines=int(args.get("max_lines", 0)),
            )
        )

    if name == "extract_json_keys":
        return _format_json_keys_compact(
            idx.extract_json_keys(
                file_query=args["file"],
                proc_name=args.get("name", ""),
                proc_names=args.get("names"),
                scope=args.get("scope", "ext"),
            )
        )

    if name == "search_code":
        return _format_search_code_compact(
            idx.search_code(
                pattern=args.get("pattern", ""),
                scope=args.get("scope", "ext"),
                file_filter=args.get("file_filter", ""),
                is_regex=bool(args.get("is_regex", False)),
                limit=int(args.get("limit", 40)),
                queries=args.get("queries"),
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
        include_base_ev = bool(args.get("include_base_events", False))
        flt = args.get("filter_text", "")
        summary = summarize_form_xml(
            path,
            filter_text=flt,
            include_items=bool(args.get("include_items", False)),
            include_base_events=include_base_ev,
        )
        if include_base_ev and scope == "ext":
            rel_form = path.relative_to(idx.root_for_scope("ext"))
            base_form_path = idx.root_for_scope("base") / rel_form
            if base_form_path.is_file():
                base_sum = summarize_form_xml(base_form_path, filter_text=flt, include_items=False)
                for ev in base_sum.get("form_events", []):
                    ev_copy = dict(ev)
                    ev_copy["source"] = "base"
                    summary["form_events"].append(ev_copy)
                for ev in base_sum.get("item_events", []):
                    ev_copy = dict(ev)
                    ev_copy["source"] = "base"
                    summary["item_events"].append(ev_copy)
        return summary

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
            with_fts=bool(args.get("with_fts", True)),
        )

    if name == "check_bsl":
        return check_bsl_file(
            idx=idx,
            file_query=args["file"],
            scope=args.get("scope", "ext"),
        )

    if name == "check_extension_xml":
        return check_extension_xml(
            ext_root=idx.root_for_scope("ext"),
            files=args.get("files"),
            check_config=bool(args.get("check_config", True)),
        )

    if name == "get_platform_type":
        return _PLATFORM_API.lookup(
            query=args["name"],
            filter_member=args.get("filter_member", ""),
        )

    raise ValueError(f"Unknown tool: {name}")


def send_json(out: io.TextIOWrapper, payload: dict[str, Any], lock: threading.Lock | None = None) -> bool:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    try:
        if lock is not None:
            with lock:
                out.write(line)
                out.flush()
        else:
            out.write(line)
            out.flush()
        return True
    except (BrokenPipeError, OSError):
        return False


def _is_heavy_base_call(tool_name: str, tool_args: dict[str, Any]) -> bool:
    """Route heavy 'base' operations to a dedicated pool so 'ext' calls are never queued behind them."""
    scope = str(tool_args.get("scope", "ext")).lower()
    return scope == "base" and tool_name in ("search_code", "reindex_1c")


def main() -> None:
    # Ensure strict UTF-8 stdio on Windows
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    stdout_lock = threading.Lock()

    idx = OneCIndex()

    def _on_signal(_signum: int, _frame: Any) -> None:
        idx.request_shutdown()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    fast_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-fast")
    base_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-base")

    def _run_tool_call(msg_id: Any, tool_name: str, tool_args: dict[str, Any]) -> None:
        try:
            data = handle_tool_call(idx, tool_name, tool_args)
            text = (
                data["code"]
                if isinstance(data, dict) and "code" in data and len(data) == 1
                else _format_result(data)
            )
            is_err = isinstance(data, dict) and "error" in data and len(data) <= 2
            ok = send_json(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_err,
                    },
                },
                stdout_lock,
            )
            if not ok:
                idx.request_shutdown()
        except Exception as exc:
            sys.stderr.write(traceback.format_exc() + "\n")
            ok = send_json(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Tool error: {exc}"}],
                        "isError": True,
                    },
                },
                stdout_lock,
            )
            if not ok:
                idx.request_shutdown()

    try:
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
                    stdout_lock,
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
                    send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": result}, stdout_lock)

                elif method == "ping":
                    send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": {}}, stdout_lock)

                elif method == "tools/list":
                    send_json(stdout, {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}, stdout_lock)

                elif method == "tools/call":
                    tool_name = params.get("name", "")
                    tool_args = params.get("arguments") or {}
                    pool = base_pool if _is_heavy_base_call(tool_name, tool_args) else fast_pool
                    pool.submit(_run_tool_call, msg_id, tool_name, tool_args)

                else:
                    send_json(
                        stdout,
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32601, "message": f"Method not found: {method}"},
                        },
                        stdout_lock,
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
                    stdout_lock,
                )
    finally:
        fast_pool.shutdown(wait=True)
        base_pool.shutdown(wait=True)
        idx.close()


if __name__ == "__main__":
    main()
