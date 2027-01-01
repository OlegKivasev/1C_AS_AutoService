"""
Lightweight offline indexer and XML/BSL summarizer for 1C:Enterprise configurations & extensions.
Pure Python standard library (sqlite3 + xml.etree.ElementTree), zero external dependencies.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

# Default workspace roots (auto-detected relative to <Расширение>/.agents/mcp-1c-index/indexer.py)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_AUTO_EXT_ROOT = _REPO_ROOT / "src" if (_REPO_ROOT / "src" / "Configuration.xml").exists() else _REPO_ROOT
_AUTO_BASE_ROOT = _REPO_ROOT.parent / "Конфигурация (база)"
DEFAULT_EXT_ROOT = Path(os.environ.get("MCP_1C_EXT_ROOT", str(_AUTO_EXT_ROOT)))
DEFAULT_BASE_ROOT = Path(os.environ.get("MCP_1C_BASE_ROOT", str(_AUTO_BASE_ROOT)))
DEFAULT_DB_PATH = Path(os.environ.get("MCP_1C_DB_PATH", str(Path(__file__).with_name("index.db"))))

# --- BSL regexes ---
RE_REGION_START = re.compile(r"^\s*#(?:Область|Region)\s+(\S+)", re.IGNORECASE)
RE_REGION_END = re.compile(r"^\s*#(?:КонецОбласти|EndRegion)\b", re.IGNORECASE)
RE_DIRECTIVE = re.compile(
    r"^\s*(&(?:НаКлиентеНаСервереБезКонтекста|НаКлиентеНаСервере|НаСервереБезКонтекста|НаСервере|НаКлиенте"
    r"|AtClientAtServerNoContext|AtClientAtServer|AtServerNoContext|AtServer|AtClient))\b",
    re.IGNORECASE,
)
RE_EXT_ANN = re.compile(
    r'^\s*&(Вместо|Перед|После|ИзменениеИКонтроль|Instead|Before|After|ChangeAndValidate)\s*\(\s*"([^"]+)"\s*\)',
    re.IGNORECASE,
)
RE_PROC_START = re.compile(
    r"^\s*(?:(Асинх|Async)\s+)?(Процедура|Функция|Procedure|Function)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*\((.*)$",
    re.IGNORECASE,
)
RE_PROC_END = re.compile(
    r"^\s*(?:КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b",
    re.IGNORECASE,
)
RE_EXPORT = re.compile(r"\b(?:Экспорт|Export)\b", re.IGNORECASE)
RE_COMMENT_OR_EMPTY = re.compile(r"^\s*(?://.*)?$")


def read_text_smart(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return path.read_text(encoding="cp1251", errors="replace")


def parse_rel_metadata(rel_path: str) -> tuple[str, str, str]:
    """
    Derive (object_type, object_name, sub_name) from relative path like:
      Documents/ЗаказПокупателя/Forms/ФормаЗаказНаряда/Ext/Form/Module.bsl
      src/CommonModules/АС_АгрегаторСервер/Ext/Module.bsl
    """
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) > 1 and parts[0].lower() == "src":
        parts = parts[1:]
    obj_type = parts[0] if len(parts) > 0 else ""
    obj_name = parts[1] if len(parts) > 1 else ""
    if obj_name.endswith(".xml"):
        obj_name = obj_name[:-4]
    sub_name = ""
    if len(parts) >= 4 and parts[2] == "Forms":
        sub_name = f"Form.{parts[3]}"
    elif len(parts) >= 4 and parts[2] == "Commands":
        sub_name = f"Command.{parts[3]}"
    elif parts[-1].lower() == "objectmodule.bsl":
        sub_name = "ObjectModule"
    elif parts[-1].lower() == "managermodule.bsl":
        sub_name = "ManagerModule"
    elif parts[-1].lower() == "recordsetmodule.bsl":
        sub_name = "RecordSetModule"
    elif parts[-1].lower() == "module.bsl":
        sub_name = "Module"
    return obj_type, obj_name, sub_name


def make_object_ref(obj_type: str, obj_name: str, sub_name: str) -> str:
    base = f"{obj_type}.{obj_name}" if obj_name else obj_type
    return f"{base}.{sub_name}" if sub_name else base


def parse_bsl_symbols(text: str) -> list[dict[str, Any]]:
    """Parse procedures/functions, directives, extension annotations, and regions from BSL text."""
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []
    region_stack: list[str] = []

    pending_directives: list[str] = []
    pending_ext_ann: str = ""
    pending_ext_target: str = ""
    pending_start_line: int | None = None

    current: dict[str, Any] | None = None
    collecting_params = False
    param_buf: list[str] = []

    for idx, line in enumerate(lines, start=1):
        if current is None:
            m_reg = RE_REGION_START.match(line)
            if m_reg:
                region_stack.append(m_reg.group(1))
                pending_directives.clear()
                pending_ext_ann = ""
                pending_ext_target = ""
                pending_start_line = None
                continue
            if RE_REGION_END.match(line):
                if region_stack:
                    region_stack.pop()
                pending_directives.clear()
                pending_ext_ann = ""
                pending_ext_target = ""
                pending_start_line = None
                continue

            m_dir = RE_DIRECTIVE.match(line)
            if m_dir:
                if pending_start_line is None:
                    pending_start_line = idx
                pending_directives.append(m_dir.group(1))
                continue

            m_ann = RE_EXT_ANN.match(line)
            if m_ann:
                if pending_start_line is None:
                    pending_start_line = idx
                pending_ext_ann = f"&{m_ann.group(1)}"
                pending_ext_target = m_ann.group(2)
                continue

            m_proc = RE_PROC_START.match(line)
            if m_proc:
                is_async = 1 if m_proc.group(1) else 0
                raw_kind = m_proc.group(2).lower()
                kind = "Function" if raw_kind in ("функция", "function") else "Procedure"
                name = m_proc.group(3)
                rest = m_proc.group(4)

                # Strip inline comment from rest before checking ')'
                rest_no_comment = rest.split("//", 1)[0]
                if ")" in rest_no_comment:
                    p_part, after_paren = rest_no_comment.split(")", 1)
                    params = " ".join(p_part.split())
                    is_export = 1 if RE_EXPORT.search(after_paren) else 0
                    collecting_params = False
                else:
                    params = ""
                    is_export = 0
                    collecting_params = True
                    param_buf = [rest_no_comment.strip()]

                current = {
                    "name": name,
                    "kind": kind,
                    "is_export": is_export,
                    "is_async": is_async,
                    "params": params,
                    "directives": ", ".join(pending_directives),
                    "ext_annotation": pending_ext_ann,
                    "ext_target": pending_ext_target,
                    "region": "/".join(region_stack),
                    "start_line": pending_start_line if pending_start_line is not None else idx,
                    "header_line": idx,
                    "end_line": idx,
                }
                pending_directives.clear()
                pending_ext_ann = ""
                pending_ext_target = ""
                pending_start_line = None
                continue

            if not RE_COMMENT_OR_EMPTY.match(line) and not line.lstrip().startswith("#"):
                # Some module-level statement (like Перем) resets pending annotations
                pending_directives.clear()
                pending_ext_ann = ""
                pending_ext_target = ""
                pending_start_line = None
        else:
            if collecting_params:
                chunk = line.split("//", 1)[0]
                if ")" in chunk:
                    p_part, after_paren = chunk.split(")", 1)
                    param_buf.append(p_part.strip())
                    current["params"] = " ".join(" ".join(param_buf).split())
                    if RE_EXPORT.search(after_paren):
                        current["is_export"] = 1
                    collecting_params = False
                    param_buf = []
                else:
                    param_buf.append(chunk.strip())

            if RE_PROC_END.match(line):
                current["end_line"] = idx
                symbols.append(current)
                current = None
                collecting_params = False
                param_buf = []

    if current is not None:
        current["end_line"] = len(lines)
        symbols.append(current)

    return symbols


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _ru_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    for item in elem:
        if _local_tag(item.tag) == "item":
            lang = ""
            content = ""
            for ch in item:
                lt = _local_tag(ch.tag)
                if lt == "lang" and ch.text:
                    lang = ch.text.strip()
                elif lt == "content" and ch.text:
                    content = ch.text.strip()
            if lang == "ru" and content:
                return content
            if content:
                return content
    return (elem.text or "").strip()


def _extract_types(type_elem: ET.Element | None) -> str:
    if type_elem is None:
        return ""
    types: list[str] = []
    for ch in type_elem:
        lt = _local_tag(ch.tag)
        if lt in ("Type", "TypeSet") and ch.text:
            types.append(ch.text.strip())
    return ", ".join(types)


def summarize_form_xml(
    path: Path,
    filter_text: str = "",
    include_items: bool = False,
    include_base_form: bool = False,
    include_base_events: bool = False,
) -> dict[str, Any]:
    """
    Parse a 1C Form.xml (even 2.5 MB) and return a compact structured summary
    containing events, commands, attributes, and UI element event bindings.
    """
    tree = ET.parse(path)
    root = tree.getroot()
    flt = filter_text.strip().lower()

    form_events: list[dict[str, str]] = []
    commands: list[dict[str, str]] = []
    attributes: list[dict[str, Any]] = []
    item_events: list[dict[str, str]] = []
    items_matched: list[dict[str, str]] = []

    def walk_element(
        el: ET.Element,
        events_only: bool = False,
        source: str = "",
        parent_path: tuple[str, ...] = (),
    ) -> None:
        tag = _local_tag(el.tag)
        if tag in ("ExtendedTooltip", "SearchStringAddition", "ViewStatusAddition", "SearchControlAddition"):
            return
        name = el.attrib.get("name", "")
        child_path = parent_path + (name,) if name else parent_path
        data_path = ""
        cmd_name = ""
        title = ""
        el_events: list[tuple[str, str, str]] = []
        for ch in el:
            ct = _local_tag(ch.tag)
            if ct == "DataPath" and ch.text:
                data_path = ch.text.strip()
            elif ct == "CommandName" and ch.text:
                cmd_name = ch.text.strip()
            elif ct == "Title":
                title = _ru_text(ch)
            elif ct == "Events":
                for ev in ch:
                    ev_name = ev.attrib.get("name", "")
                    call_type = ev.attrib.get("callType", "")
                    handler = (ev.text or "").strip()
                    el_events.append((ev_name, call_type, handler))
            elif ct == "ChildItems":
                for sub in ch:
                    walk_element(sub, events_only=events_only, source=source, parent_path=child_path)
            elif ct in ("AutoCommandBar", "ContextMenu"):
                walk_element(ch, events_only=events_only, source=source, parent_path=child_path)

        for ev_name, call_type, handler in el_events:
            rec = {
                "element": name,
                "element_type": tag,
                "event": ev_name,
                "handler": handler,
            }
            if call_type:
                rec["call_type"] = call_type
            if data_path:
                rec["data_path"] = data_path
            if source:
                rec["source"] = source
            if not flt or flt in f"{name} {ev_name} {handler} {data_path}".lower():
                item_events.append(rec)

        if not events_only and include_items and name:
            hay = f"{name} {tag} {data_path} {cmd_name} {title}".lower()
            if not flt or flt in hay:
                item_rec: dict[str, str] = {"name": name, "type": tag}
                if parent_path:
                    item_rec["path"] = " > ".join(parent_path)
                if data_path:
                    item_rec["data_path"] = data_path
                if cmd_name:
                    item_rec["command"] = cmd_name
                if title:
                    item_rec["title"] = title
                items_matched.append(item_rec)

    def walk_items(parent: ET.Element, events_only: bool = False, source: str = "") -> None:
        if _local_tag(parent.tag) == "ChildItems":
            for el in parent:
                walk_element(el, events_only=events_only, source=source)
        else:
            walk_element(parent, events_only=events_only, source=source)

    def collect_form_events(ev_node: ET.Element, source: str = "") -> None:
        for ev in ev_node:
            if _local_tag(ev.tag) != "Event":
                continue
            rec = {
                "event": ev.attrib.get("name", ""),
                "handler": (ev.text or "").strip(),
            }
            ct = ev.attrib.get("callType", "")
            if ct:
                rec["call_type"] = ct
            if source:
                rec["source"] = source
            if not flt or flt in f"{rec['event']} {rec['handler']}".lower():
                form_events.append(rec)

    for child in root:
        tag = _local_tag(child.tag)
        if tag == "BaseForm":
            if include_base_events or include_base_form:
                for bchild in child:
                    btag = _local_tag(bchild.tag)
                    if btag == "Events":
                        collect_form_events(bchild, source="base")
                    elif btag in ("ChildItems", "AutoCommandBar", "ContextMenu"):
                        walk_items(bchild, events_only=not include_base_form, source="base")
            continue
        if tag == "Events":
            collect_form_events(child)
        elif tag == "Commands":
            for cmd in child:
                if _local_tag(cmd.tag) != "Command":
                    continue
                cname = cmd.attrib.get("name", "")
                action = ""
                shortcut = ""
                title = ""
                for ch in cmd:
                    ct = _local_tag(ch.tag)
                    if ct == "Action" and ch.text:
                        action = ch.text.strip()
                    elif ct == "Shortcut" and ch.text:
                        shortcut = ch.text.strip()
                    elif ct == "Title":
                        title = _ru_text(ch)
                if not flt or flt in f"{cname} {action} {title}".lower():
                    rec = {"name": cname, "action": action}
                    if shortcut:
                        rec["shortcut"] = shortcut
                    if title:
                        rec["title"] = title
                    commands.append(rec)
        elif tag == "Attributes":
            for attr in child:
                if _local_tag(attr.tag) != "Attribute":
                    continue
                aname = attr.attrib.get("name", "")
                atype = ""
                is_main = False
                cols: list[str] = []
                for ch in attr:
                    ct = _local_tag(ch.tag)
                    if ct == "Type":
                        atype = _extract_types(ch)
                    elif ct == "MainAttribute" and ch.text == "true":
                        is_main = True
                    elif ct == "Columns":
                        for col in ch:
                            col_name = col.attrib.get("name", "")
                            if col_name:
                                cols.append(col_name)
                if not flt or flt in f"{aname} {atype} {' '.join(cols)}".lower():
                    rec_a: dict[str, Any] = {"name": aname}
                    if atype:
                        rec_a["type"] = atype
                    if is_main:
                        rec_a["main"] = True
                    if cols:
                        rec_a["columns"] = cols
                    attributes.append(rec_a)
        elif tag in ("ChildItems", "AutoCommandBar", "ContextMenu"):
            walk_items(child)

    result: dict[str, Any] = {
        "file": str(path),
        "size_kb": round(path.stat().st_size / 1024, 1),
        "form_events": form_events,
        "item_events": item_events,
        "commands_count": len(commands),
        "commands": commands[:80],
        "attributes_count": len(attributes),
        "attributes": attributes[:80],
    }
    if len(commands) > 80:
        result["commands_truncated"] = f"Showing 80 of {len(commands)}. Pass filter_text to narrow."
    if len(attributes) > 80:
        result["attributes_truncated"] = f"Showing 80 of {len(attributes)}. Pass filter_text to narrow."
    if include_items:
        result["items_count"] = len(items_matched)
        result["items"] = items_matched[:120]
        if len(items_matched) > 120:
            result["items_truncated"] = f"Showing 120 of {len(items_matched)}. Pass filter_text to narrow."
    return result


def summarize_metadata_xml(path: Path, filter_text: str = "") -> dict[str, Any]:
    """Parse a 1C metadata object XML (Document/Catalog/Register/CommonModule/etc.) into a compact summary."""
    tree = ET.parse(path)
    root = tree.getroot()
    flt = filter_text.strip().lower()

    if len(root) == 0:
        return {"file": str(path), "error": "Empty XML"}

    obj_elem = root[0]
    obj_type = _local_tag(obj_elem.tag)
    props_out: dict[str, Any] = {}
    extended_props: list[str] = []
    attributes: list[dict[str, str]] = []
    dimensions: list[dict[str, str]] = []
    resources: list[dict[str, str]] = []
    tabular_sections: list[dict[str, Any]] = []
    forms: list[str] = []
    commands: list[str] = []
    templates: list[str] = []
    enum_values: list[str] = []

    def parse_field(el: ET.Element) -> dict[str, Any]:
        rec: dict[str, Any] = {}
        flags: list[str] = []
        for ch in el:
            if _local_tag(ch.tag) == "Properties":
                for p in ch:
                    pt = _local_tag(p.tag)
                    if pt == "Name" and p.text:
                        rec["name"] = p.text.strip()
                    elif pt == "Synonym":
                        syn = _ru_text(p)
                        if syn:
                            rec["synonym"] = syn
                    elif pt == "Type":
                        t = _extract_types(p)
                        if t:
                            rec["type"] = t
                    elif pt == "ObjectBelonging" and p.text:
                        rec["belonging"] = p.text.strip()
                    elif pt == "Indexing" and p.text:
                        val = p.text.strip()
                        if val == "Index":
                            flags.append("Index")
                        elif val == "IndexWithAdditionalOrder":
                            flags.append("Index+AddOrder")
                        elif val and val != "DontIndex":
                            flags.append(val)
                    elif pt == "Master" and p.text and p.text.strip().lower() == "true":
                        flags.append("Master")
                    elif pt == "MainFilter" and p.text and p.text.strip().lower() == "true":
                        flags.append("MainFilter")
        if flags:
            rec["flags"] = flags
        return rec

    for ch in obj_elem:
        tag = _local_tag(ch.tag)
        if tag == "InternalInfo":
            for ii in ch:
                if _local_tag(ii.tag) == "PropertyState":
                    pname = ""
                    pstate = ""
                    for ps in ii:
                        pst = _local_tag(ps.tag)
                        if pst == "Property" and ps.text:
                            pname = ps.text.strip()
                        elif pst == "State" and ps.text:
                            pstate = ps.text.strip()
                    if pname:
                        extended_props.append(f"{pname}={pstate}")
        elif tag == "Properties":
            for p in ch:
                pt = _local_tag(p.tag)
                if pt in (
                    "Name",
                    "ObjectBelonging",
                    "Server",
                    "ClientManagedApplication",
                    "ClientOrdinaryApplication",
                    "ExternalConnection",
                    "ServerCall",
                    "Privileged",
                    "Global",
                    "ReturnValuesReuse",
                    "InformationRegisterPeriodicity",
                    "WriteMode",
                ) and p.text:
                    props_out[pt] = p.text.strip()
                elif pt == "Synonym":
                    syn = _ru_text(p)
                    if syn:
                        props_out["Synonym"] = syn
        elif tag == "ChildObjects":
            for co in ch:
                ct = _local_tag(co.tag)
                if ct == "Attribute":
                    rec = parse_field(co)
                    if rec and (not flt or flt in str(rec).lower()):
                        attributes.append(rec)
                elif ct == "Dimension":
                    rec = parse_field(co)
                    if rec and (not flt or flt in str(rec).lower()):
                        dimensions.append(rec)
                elif ct == "Resource":
                    rec = parse_field(co)
                    if rec and (not flt or flt in str(rec).lower()):
                        resources.append(rec)
                elif ct == "TabularSection":
                    ts_name = ""
                    ts_attrs: list[dict[str, str]] = []
                    for tsc in co:
                        tst = _local_tag(tsc.tag)
                        if tst == "Properties":
                            for tp in tsc:
                                if _local_tag(tp.tag) == "Name" and tp.text:
                                    ts_name = tp.text.strip()
                        elif tst == "ChildObjects":
                            for tsa in tsc:
                                if _local_tag(tsa.tag) == "Attribute":
                                    arec = parse_field(tsa)
                                    if arec:
                                        ts_attrs.append(arec)
                    if not flt or flt in f"{ts_name} {ts_attrs}".lower():
                        tabular_sections.append({"name": ts_name, "attributes": ts_attrs})
                elif ct == "Form" and co.text:
                    forms.append(co.text.strip())
                elif ct == "Command":
                    rec = parse_field(co)
                    if rec.get("name"):
                        commands.append(rec["name"])
                elif ct == "Template" and co.text:
                    templates.append(co.text.strip())
                elif ct == "EnumValue":
                    rec = parse_field(co)
                    if rec.get("name"):
                        enum_values.append(rec["name"])

    out: dict[str, Any] = {
        "file": str(path),
        "size_kb": round(path.stat().st_size / 1024, 1),
        "type": obj_type,
        "properties": props_out,
    }
    if extended_props:
        out["extended_properties"] = extended_props
    if attributes:
        out["attributes"] = attributes
    if dimensions:
        out["dimensions"] = dimensions
    if resources:
        out["resources"] = resources
    if tabular_sections:
        out["tabular_sections"] = tabular_sections
    if forms:
        out["forms"] = forms
    if commands:
        out["commands"] = commands
    if templates:
        out["templates"] = templates
    if enum_values:
        out["enum_values"] = enum_values
    return out


MAX_UNINDEXED_BASE_SCAN = 1000
REINDEX_BATCH_FILES = 200
REINDEX_BATCH_BYTES = 12 * 1024 * 1024  # 12 MB text per commit batch

_REGEX_QUANTIFIER_RE = re.compile(r"\{(\d*)(?:,(\d*))?\}")
_REGEX_SPECIAL_ESCAPES = frozenset("dDsSwWbBAZ0123456789xuUNpPgktnrfva")


def _split_regex_top_level_or(pattern: str) -> list[str]:
    """Split a regex pattern on top-level '|' outside (...) groups and [...] classes."""
    branches: list[str] = []
    buf: list[str] = []
    depth = 0
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(pattern[i + 1])
            i += 2
            continue
        if in_class:
            buf.append(ch)
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            buf.append(ch)
            if i + 1 < n and pattern[i + 1] == "^":
                buf.append("^")
                i += 1
            if i + 1 < n and pattern[i + 1] == "]":
                buf.append("]")
                i += 1
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and depth == 0:
            branches.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    branches.append("".join(buf))
    return branches


def _extract_branch_mandatory_literals(branch: str) -> list[str]:
    """
    Conservatively extract literal substrings (len >= 3) guaranteed to appear in every
    string matched by a single regex branch (no top-level '|').
    Never returns a literal that might be optional (zero false negatives).
    """
    literals: list[str] = []
    cur: list[str] = []
    last_was_literal = False
    i = 0
    n = len(branch)

    def flush() -> None:
        nonlocal last_was_literal
        if len(cur) >= 3:
            literals.append("".join(cur))
        cur.clear()
        last_was_literal = False

    while i < n:
        ch = branch[i]

        if ch == "\\":
            if i + 1 >= n:
                flush()
                break
            nxt = branch[i + 1]
            if nxt in _REGEX_SPECIAL_ESCAPES:
                flush()
            else:
                cur.append(nxt)
                last_was_literal = True
            i += 2
            continue

        if ch == "[":
            flush()
            i += 1
            if i < n and branch[i] == "^":
                i += 1
            if i < n and branch[i] == "]":
                i += 1
            while i < n:
                if branch[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if branch[i] == "]":
                    i += 1
                    break
                i += 1
            continue

        if ch == "(":
            flush()
            depth = 1
            i += 1
            in_cls = False
            while i < n and depth > 0:
                c2 = branch[i]
                if c2 == "\\" and i + 1 < n:
                    i += 2
                    continue
                if in_cls:
                    if c2 == "]":
                        in_cls = False
                    i += 1
                    continue
                if c2 == "[":
                    in_cls = True
                    i += 1
                    if i < n and branch[i] == "^":
                        i += 1
                    if i < n and branch[i] == "]":
                        i += 1
                    continue
                if c2 == "(":
                    depth += 1
                elif c2 == ")":
                    depth -= 1
                i += 1
            continue

        if ch in ".^$)|":
            flush()
            i += 1
            continue

        if ch in "*?":
            if last_was_literal and cur:
                cur.pop()
            flush()
            i += 1
            if i < n and branch[i] in "?+":
                i += 1
            continue

        if ch == "+":
            # Preceding literal occurs at least once, so keep it at the end of cur and flush
            flush()
            i += 1
            if i < n and branch[i] in "?+":
                i += 1
            continue

        if ch == "{":
            qm = _REGEX_QUANTIFIER_RE.match(branch, i)
            if qm:
                min_rep = int(qm.group(1)) if qm.group(1) else 0
                if min_rep == 0 and last_was_literal and cur:
                    cur.pop()
                flush()
                i = qm.end()
                if i < n and branch[i] in "?+":
                    i += 1
                continue
            # Literal '{'
            cur.append(ch)
            last_was_literal = True
            i += 1
            continue

        cur.append(ch)
        last_was_literal = True
        i += 1

    flush()
    return literals


def _build_trigram_clause(literals: list[str], max_trigrams: int = 24) -> str | None:
    """Build an FTS5 trigram AND-query from mandatory literal substrings (detail=none compatible)."""
    tris: list[str] = []
    seen: set[str] = set()
    for lit in literals:
        if len(lit) < 3:
            continue
        for i in range(len(lit) - 2):
            tri = lit[i : i + 3]
            if "\x00" in tri:
                continue
            key = tri.lower()
            if key not in seen:
                seen.add(key)
                tris.append(tri)
    if not tris:
        return None
    if len(tris) > max_trigrams:
        step = (len(tris) - 1) / float(max_trigrams - 1)
        tris = [tris[round(i * step)] for i in range(max_trigrams)]
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in tris)


_BSL_REGEX_META_RE = re.compile(
    r"(?:(?<!\\)\||(?<!\\)\.\*|(?<!\\)\.\+|\\[sdwSDW]|(?<!\\)\[\^?[^\]\r\n]+\]|(?<!\\)\([^)\r\n]*\|[^)\r\n]*\))"
)

_BSL_NEW_STRUCT_RE = re.compile(
    r"^\s*(?P<var>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\s*=\s*"
    r"(?:Новый|New)\s+(?:Структура|Structure)\s*(?:\(\s*(?P<args>.*))?",
    re.IGNORECASE,
)

_BSL_NEW_MAP_RE = re.compile(
    r"^\s*(?P<var>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\s*=\s*"
    r"(?:Новый|New)\s+(?:Соответствие|Map)\b",
    re.IGNORECASE,
)

_BSL_NEW_ARRAY_RE = re.compile(
    r"^\s*(?P<var>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\s*=\s*"
    r"(?:Новый|New)\s+(?:Массив|Array)\b",
    re.IGNORECASE,
)

_BSL_INSERT_RE = re.compile(
    r"\b(?P<var>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*(?:\.[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)*)"
    r"\.(?:Вставить|Insert)\s*\(\s*\"(?P<key>(?:[^\"]|\"\")*)\"(?:\s*,\s*(?P<val>[^;)]+))?",
    re.IGNORECASE,
)

_BSL_INDEX_SET_RE = re.compile(
    r"^\s*(?P<var>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\s*\[\s*\"(?P<key>(?:[^\"]|\"\")*)\"\s*\]\s*=\s*(?P<val>[^;]+)",
    re.IGNORECASE,
)

_BSL_ARRAY_ADD_RE = re.compile(
    r"\b(?P<arr>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\.(?:Добавить|Add)\s*\(\s*(?P<item>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)\s*\)",
    re.IGNORECASE,
)

_BSL_IDENT_RE = re.compile(r"^[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*$")


def _strip_bsl_comment(line: str) -> str:
    """Strip trailing // comment outside BSL string literals."""
    in_str = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '"':
            if in_str and i + 1 < n and line[i + 1] == '"':
                i += 2
                continue
            in_str = not in_str
        elif not in_str and ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


def _extract_first_bsl_string(expr: str) -> tuple[str | None, str]:
    """Parse the leading BSL string literal from an argument list; return (literal, rest)."""
    s = expr.lstrip()
    if not s.startswith('"'):
        return None, s
    out: list[str] = []
    i = 1
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == '"':
            if i + 1 < n and s[i + 1] == '"':
                out.append('"')
                i += 2
                continue
            return "".join(out), s[i + 1 :]
        out.append(ch)
        i += 1
    return None, s


def _split_top_level_args(args_str: str) -> list[str]:
    """Split comma-separated BSL arguments respecting quotes and nested parens."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str = False
    i = 0
    n = len(args_str)
    while i < n:
        ch = args_str[i]
        if ch == '"':
            cur.append(ch)
            if in_str and i + 1 < n and args_str[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def extract_bsl_json_keys(code_lines: list[str], start_line: int = 1) -> dict[str, Any]:
    """
    Extract JSON/Structure/Map keys inserted in a BSL procedure body.
    Tracks:
      - Var = Новый Структура("k1, k2", v1, v2)
      - Var = Новый Соответствие
      - Var.Вставить("key", val) / Var.Insert("key", val)
      - Var["key"] = val
      - ArrayVar.Добавить(ItemVar) links so nested array item structures are visible.
    """
    containers: dict[str, dict[str, Any]] = {}
    container_order: list[str] = []
    array_items: dict[str, list[str]] = {}
    declared_arrays: set[str] = set()

    def _ensure_container(var_name: str, kind: str, lineno: int) -> dict[str, Any]:
        key_l = var_name.lower()
        if key_l not in containers:
            containers[key_l] = {
                "var": var_name,
                "kind": kind,
                "line": lineno,
                "keys": [],
                "key_set": set(),
                "refs": {},
            }
            container_order.append(key_l)
        return containers[key_l]

    def _add_key(entry: dict[str, Any], raw_key: str, val_expr: str = "") -> None:
        k = raw_key.replace('""', '"').strip()
        if not k:
            return
        if k not in entry["key_set"]:
            entry["key_set"].add(k)
            entry["keys"].append(k)
        v = val_expr.strip().rstrip(";").strip()
        if v and _BSL_IDENT_RE.match(v):
            entry["refs"][k] = v

    for offset, raw_line in enumerate(code_lines):
        lineno = start_line + offset
        code = _strip_bsl_comment(raw_line).strip()
        if not code:
            continue

        m_arr = _BSL_NEW_ARRAY_RE.match(code)
        if m_arr:
            declared_arrays.add(m_arr.group("var").lower())
            continue

        m_add = _BSL_ARRAY_ADD_RE.search(code)
        if m_add:
            arr_l = m_add.group("arr").lower()
            item_var = m_add.group("item")
            lst = array_items.setdefault(arr_l, [])
            if item_var not in lst:
                lst.append(item_var)

        m_struct = _BSL_NEW_STRUCT_RE.match(code)
        if m_struct:
            var_name = m_struct.group("var")
            entry = _ensure_container(var_name, "Structure", lineno)
            args_part = m_struct.group("args") or ""
            if args_part:
                lit, rest = _extract_first_bsl_string(args_part)
                if lit:
                    val_args: list[str] = []
                    rest_s = rest.lstrip()
                    if rest_s.startswith(","):
                        val_args = _split_top_level_args(rest_s[1:])
                    for idx_k, piece in enumerate(lit.split(",")):
                        k_name = piece.strip()
                        if k_name:
                            v_expr = val_args[idx_k] if idx_k < len(val_args) else ""
                            _add_key(entry, k_name, v_expr)
            continue

        m_map = _BSL_NEW_MAP_RE.match(code)
        if m_map:
            _ensure_container(m_map.group("var"), "Map", lineno)
            continue

        for m_ins in _BSL_INSERT_RE.finditer(code):
            var_name = m_ins.group("var")
            entry = _ensure_container(var_name, "Structure/Map", lineno)
            _add_key(entry, m_ins.group("key"), m_ins.group("val") or "")

        m_idx = _BSL_INDEX_SET_RE.match(code)
        if m_idx:
            var_name = m_idx.group("var")
            entry = _ensure_container(var_name, "Map", lineno)
            _add_key(entry, m_idx.group("key"), m_idx.group("val") or "")

    # Build clean output resolving refs only to known containers or arrays of known containers
    known_vars = set(containers.keys())
    structures_out: list[dict[str, Any]] = []
    for key_l in container_order:
        c = containers[key_l]
        if not c["keys"]:
            continue
        clean_refs: dict[str, str] = {}
        for k, ref_var in c["refs"].items():
            ref_l = ref_var.lower()
            if ref_l in known_vars:
                clean_refs[k] = ref_var
            elif ref_l in array_items:
                item_targets = [iv for iv in array_items[ref_l] if iv.lower() in known_vars]
                if item_targets:
                    clean_refs[k] = f"[{', '.join(item_targets)}]"
                else:
                    clean_refs[k] = f"[{ref_var}]"
            elif ref_l in declared_arrays:
                clean_refs[k] = "[]"
        structures_out.append(
            {
                "var": c["var"],
                "kind": c["kind"],
                "line": c["line"],
                "keys": c["keys"],
                "refs": clean_refs,
            }
        )
    return {"structures": structures_out}


def _pattern_has_regex_meta(pattern: str) -> bool:
    return bool(pattern and _BSL_REGEX_META_RE.search(pattern))


def build_fts_match_query(pattern: str, is_regex: bool = False) -> str | None:
    """
    Build a safe FTS5 trigram MATCH query for candidate file pre-filtering,
    or return None if the pattern cannot safely use FTS5.
    """
    if not pattern:
        return None
    if not is_regex:
        if len(pattern) < 3:
            return None
        return _build_trigram_clause([pattern])

    # Verbose regexes (?x) ignore whitespace/comments, so skip FTS literal extraction
    if re.search(r"\(\?[a-zA-Z-]*x", pattern):
        return None

    branches = _split_regex_top_level_or(pattern)
    if not branches or len(branches) > 16:
        return None
    clauses: list[str] = []
    for br in branches:
        lits = _extract_branch_mandatory_literals(br)
        clause = _build_trigram_clause(lits, max_trigrams=16 if len(branches) > 1 else 24)
        if clause is None:
            return None
        clauses.append(clause)
    if len(clauses) == 1:
        return clauses[0]
    return " OR ".join(f"({c})" for c in clauses)


class OneCIndex:
    """Thread-safe SQLite-backed incremental index (with optional FTS5) for 1C Extension & Base Configuration."""

    def __init__(
        self,
        ext_root: Path = DEFAULT_EXT_ROOT,
        base_root: Path = DEFAULT_BASE_ROOT,
        db_path: Path = DEFAULT_DB_PATH,
    ) -> None:
        self.ext_root = Path(ext_root)
        self.base_root = Path(base_root)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: list[sqlite3.Connection] = []
        self._write_lock = threading.Lock()
        self._ext_refresh_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._fts_available = False
        self._last_ext_check: float = 0.0
        self._init_schema()

    def _get_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # Override SQLite ASCII-only LOWER() with full Unicode (Cyrillic) lower()
            conn.create_function("LOWER", 1, lambda s: s.lower() if isinstance(s, str) else s)
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA cache_size=-32000;")
            self._local.conn = conn
            with self._conns_lock:
                self._conns.append(conn)
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        """Per-thread SQLite connection for safe concurrent reads across worker threads."""
        return self._get_conn()

    def request_shutdown(self) -> None:
        """Signal long-running loops (reindex/search) to abort promptly."""
        self._shutdown_event.set()

    def close(self) -> None:
        """Close all thread-local SQLite connections."""
        self._shutdown_event.set()
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    line_count INTEGER NOT NULL DEFAULT 0,
                    object_type TEXT NOT NULL DEFAULT '',
                    object_name TEXT NOT NULL DEFAULT '',
                    sub_name TEXT NOT NULL DEFAULT '',
                    fts_indexed INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(scope, rel_path)
                );

                CREATE TABLE IF NOT EXISTS symbols (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    object_ref TEXT NOT NULL,
                    name TEXT NOT NULL,
                    name_lower TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    is_export INTEGER NOT NULL,
                    is_async INTEGER NOT NULL,
                    params TEXT NOT NULL,
                    directives TEXT NOT NULL,
                    ext_annotation TEXT NOT NULL,
                    ext_target TEXT NOT NULL,
                    region TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    header_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_files_scope_ext ON files(scope, ext);
                CREATE INDEX IF NOT EXISTS idx_files_scope_obj ON files(scope, object_type, object_name);
                CREATE INDEX IF NOT EXISTS idx_symbols_scope_name ON symbols(scope, name_lower);
                CREATE INDEX IF NOT EXISTS idx_symbols_scope_path ON symbols(scope, rel_path);
                CREATE INDEX IF NOT EXISTS idx_symbols_ext_target ON symbols(scope, ext_target);
                CREATE INDEX IF NOT EXISTS idx_symbols_file_start ON symbols(file_id, start_line, end_line, name);
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
            if "fts_indexed" not in cols:
                conn.execute("ALTER TABLE files ADD COLUMN fts_indexed INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_files_scope_ext_fts ON files(scope, ext, fts_indexed);")
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                        content,
                        tokenize='trigram',
                        content='',
                        contentless_delete=1,
                        detail=none
                    )
                    """
                )
                self._fts_available = True
            except sqlite3.Error as exc:
                self._fts_available = False
                sys.stderr.write(f"[mcp-1c-index] FTS5 trigram unavailable, falling back to scan: {exc}\n")
            conn.commit()

    def root_for_scope(self, scope: str) -> Path:
        if scope == "ext":
            return self.ext_root
        if scope == "base":
            return self.base_root
        raise ValueError(f"Unknown scope: {scope!r}. Expected 'ext' or 'base'.")

    def reindex_scope(
        self,
        scope: str = "ext",
        bsl_only: bool = False,
        with_fts: bool = True,
    ) -> dict[str, Any]:
        """
        Incrementally index files for a scope ('ext' or 'base').
        Reads & parses files outside the write lock and commits in batches so
        concurrent 'ext' queries are never blocked during 'base' indexing.
        """
        root = self.root_for_scope(scope)
        if not root.exists():
            return {"scope": scope, "error": f"Root not found: {root}"}

        t0 = time.perf_counter()
        use_fts = bool(with_fts and self._fts_available)
        conn = self._get_conn()

        # Read snapshot without holding _write_lock (SQLite WAL allows concurrent reads)
        existing: dict[str, tuple[int, float, int, int, str]] = {}
        for row in conn.execute(
            "SELECT id, rel_path, mtime, size, fts_indexed, ext FROM files WHERE scope = ?", (scope,)
        ):
            existing[row["rel_path"]] = (
                row["id"],
                row["mtime"],
                row["size"],
                row["fts_indexed"],
                row["ext"],
            )

        seen_paths: set[str] = set()
        added = 0
        updated = 0
        unchanged = 0
        fts_indexed_now = 0
        symbols_count = 0

        # Pending batch tuples: (kind, payload)
        #   ("fts_backfill", file_id, text)
        #   ("upsert", prev_id_or_None, prev_fts, rel, ext, mtime, size, line_count, obj_type, obj_name, sub_name, syms, text_or_None)
        batch: list[tuple[Any, ...]] = []
        batch_bytes = 0

        def flush_batch() -> None:
            nonlocal batch_bytes, added, updated, fts_indexed_now, symbols_count
            if not batch:
                return
            with self._write_lock:
                c = self._get_conn()
                for item in batch:
                    kind = item[0]
                    if kind == "fts_backfill":
                        _, file_id, text = item
                        c.execute("INSERT INTO files_fts(rowid, content) VALUES (?, ?)", (file_id, text))
                        c.execute("UPDATE files SET fts_indexed=1 WHERE id=?", (file_id,))
                        fts_indexed_now += 1
                    else:
                        (
                            _,
                            prev_id,
                            prev_fts,
                            rel,
                            ext,
                            mtime,
                            size,
                            line_count,
                            obj_type,
                            obj_name,
                            sub_name,
                            syms,
                            text,
                        ) = item
                        want_fts = 1 if (use_fts and ext == ".bsl" and text is not None) else 0
                        if prev_id is not None:
                            file_id = prev_id
                            c.execute(
                                """UPDATE files
                                   SET mtime=?, size=?, line_count=?, object_type=?, object_name=?, sub_name=?, fts_indexed=?
                                   WHERE id=?""",
                                (mtime, size, line_count, obj_type, obj_name, sub_name, want_fts, file_id),
                            )
                            c.execute("DELETE FROM symbols WHERE file_id=?", (file_id,))
                            if self._fts_available and prev_fts:
                                c.execute("DELETE FROM files_fts WHERE rowid=?", (file_id,))
                            updated += 1
                        else:
                            cur = c.execute(
                                """INSERT INTO files(
                                       scope, rel_path, ext, mtime, size, line_count,
                                       object_type, object_name, sub_name, fts_indexed
                                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (scope, rel, ext, mtime, size, line_count, obj_type, obj_name, sub_name, want_fts),
                            )
                            file_id = cur.lastrowid
                            added += 1

                        if want_fts and text is not None:
                            c.execute("INSERT INTO files_fts(rowid, content) VALUES (?, ?)", (file_id, text))
                            fts_indexed_now += 1

                        if syms:
                            obj_ref = make_object_ref(obj_type, obj_name, sub_name)
                            c.executemany(
                                """INSERT INTO symbols(
                                       file_id, scope, rel_path, object_ref, name, name_lower,
                                       kind, is_export, is_async, params, directives,
                                       ext_annotation, ext_target, region, start_line, header_line, end_line
                                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                [
                                    (
                                        file_id,
                                        scope,
                                        rel,
                                        obj_ref,
                                        s["name"],
                                        s["name"].lower(),
                                        s["kind"],
                                        s["is_export"],
                                        s["is_async"],
                                        s["params"],
                                        s["directives"],
                                        s["ext_annotation"],
                                        s["ext_target"],
                                        s["region"],
                                        s["start_line"],
                                        s["header_line"],
                                        s["end_line"],
                                    )
                                    for s in syms
                                ],
                            )
                            symbols_count += len(syms)
                c.commit()
            batch.clear()
            batch_bytes = 0

        for dirpath, dirnames, filenames in os.walk(root):
            if self._shutdown_event.is_set():
                break
            # Skip hidden/vcs dirs
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fname in filenames:
                if self._shutdown_event.is_set():
                    break
                ext = os.path.splitext(fname)[1].lower()
                if bsl_only and ext != ".bsl":
                    continue
                if ext not in (".bsl", ".xml"):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                seen_paths.add(rel)

                try:
                    st = full.stat()
                except OSError:
                    continue
                mtime = st.st_mtime
                size = st.st_size

                prev = existing.get(rel)
                if prev is not None and abs(prev[1] - mtime) < 1e-6 and prev[2] == size:
                    # File unchanged; check if FTS backfill is needed for this .bsl file
                    if use_fts and ext == ".bsl" and not prev[3]:
                        text = read_text_smart(full)
                        batch.append(("fts_backfill", prev[0], text))
                        batch_bytes += len(text)
                        if len(batch) >= REINDEX_BATCH_FILES or batch_bytes >= REINDEX_BATCH_BYTES:
                            flush_batch()
                    unchanged += 1
                    continue

                obj_type, obj_name, sub_name = parse_rel_metadata(rel)
                line_count = 0
                syms: list[dict[str, Any]] = []
                text_val: str | None = None
                if ext == ".bsl":
                    text_val = read_text_smart(full)
                    line_count = text_val.count("\n") + (1 if text_val else 0)
                    syms = parse_bsl_symbols(text_val)
                    batch_bytes += len(text_val)

                batch.append(
                    (
                        "upsert",
                        prev[0] if prev is not None else None,
                        prev[3] if prev is not None else 0,
                        rel,
                        ext,
                        mtime,
                        size,
                        line_count,
                        obj_type,
                        obj_name,
                        sub_name,
                        syms,
                        text_val if use_fts else None,
                    )
                )
                if len(batch) >= REINDEX_BATCH_FILES or batch_bytes >= REINDEX_BATCH_BYTES:
                    flush_batch()

        flush_batch()

        # Delete removed files only if we completed the full walk (not aborted)
        removed_rows: list[tuple[int, int]] = []
        if not self._shutdown_event.is_set():
            removed_rows = [
                (v[0], v[3])
                for k, v in existing.items()
                if k not in seen_paths and (not bsl_only or v[4] == ".bsl")
            ]
            if removed_rows:
                with self._write_lock:
                    c = self._get_conn()
                    if self._fts_available:
                        fts_del = [(fid,) for fid, fts_flag in removed_rows if fts_flag]
                        if fts_del:
                            c.executemany("DELETE FROM files_fts WHERE rowid=?", fts_del)
                    id_list = [(fid,) for fid, _ in removed_rows]
                    c.executemany("DELETE FROM symbols WHERE file_id=?", id_list)
                    c.executemany("DELETE FROM files WHERE id=?", id_list)
                    c.commit()

        if added + updated + fts_indexed_now + len(removed_rows) > 100:
            with self._write_lock:
                try:
                    self._get_conn().execute("PRAGMA wal_checkpoint(PASSIVE);")
                except sqlite3.Error:
                    pass

        if scope == "ext":
            self._last_ext_check = time.monotonic()

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        total_syms = conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE scope=?", (scope,)
        ).fetchone()[0]
        unindexed_fts = conn.execute(
            "SELECT COUNT(*) FROM files WHERE scope=? AND ext='.bsl' AND fts_indexed=0", (scope,)
        ).fetchone()[0]
        total_bsl = conn.execute(
            "SELECT COUNT(*) FROM files WHERE scope=? AND ext='.bsl'", (scope,)
        ).fetchone()[0]
        return {
            "scope": scope,
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "removed": len(removed_rows),
            "symbols_indexed_now": symbols_count,
            "total_symbols": total_syms,
            "fts_indexed_now": fts_indexed_now,
            "fts_ready": bool(self._fts_available and total_bsl > 0 and unindexed_fts == 0),
            "elapsed_ms": elapsed_ms,
        }

    def ensure_ext_fresh(self, ttl_seconds: float = 2.0) -> None:
        """Fast incremental refresh of the extension (~15-30ms when unchanged), throttled by TTL."""
        now = time.monotonic()
        if now - self._last_ext_check < ttl_seconds:
            return
        with self._ext_refresh_lock:
            now = time.monotonic()
            if now - self._last_ext_check < ttl_seconds:
                return
            self.reindex_scope("ext", bsl_only=False, with_fts=True)

    def resolve_file(
        self,
        query: str,
        scope: str = "ext",
        ext_filter: str = ".bsl",
        must_end_with: str = "",
    ) -> Path | None:
        """
        Resolve a file by relative path, dot ref (e.g. 'Номенклатура.Forms.ФормаСписка'
        or 'Documents.ЗаказПокупателя.Form.ФормаЗаказНаряда'), or partial name.
        Works even if 'base' scope hasn't been fully indexed.
        """
        root = self.root_for_scope(scope)
        q_norm = query.strip().replace("\\", "/")
        end_low = must_end_with.lower()
        direct = root / q_norm
        if direct.is_file() and (not end_low or q_norm.lower().endswith(end_low)):
            return direct

        # Tokenize query supporting both '/' and '.' separators
        q_base = q_norm
        for suffix in (".xml", ".bsl"):
            if q_base.lower().endswith(suffix):
                q_base = q_base[: -len(suffix)]
                break
        raw_tokens = [t.lower() for t in re.split(r"[/.]+", q_base) if t]
        # Normalize 1C dot-ref singular 'form' -> 'forms', 'command' -> 'commands'
        tokens = [
            "forms" if t == "form" else ("commands" if t == "command" else t)
            for t in raw_tokens
            if t not in ("ext",)
        ]

        def _tokens_match_in_order(rel_low: str) -> bool:
            pos = 0
            for tok in tokens:
                idx_pos = rel_low.find(tok, pos)
                if idx_pos == -1:
                    return False
                pos = idx_pos + len(tok)
            return True

        # Try indexed files first
        q_low = q_norm.lower()
        rows = self.conn.execute(
            "SELECT rel_path FROM files WHERE scope=? AND ext=?",
            (scope, ext_filter),
        ).fetchall()
        candidates_rel = [
            r["rel_path"]
            for r in rows
            if not end_low or r["rel_path"].lower().endswith(end_low)
        ]

        # 1) Direct substring match
        matches = [p for p in candidates_rel if q_low in p.lower()]
        # 2) Ordered token match (handles 'Номенклатура.Forms.ФормаСписка' -> 'Catalogs/Номенклатура/Forms/ФормаСписка/Ext/Form.xml')
        if not matches and tokens:
            matches = [p for p in candidates_rel if _tokens_match_in_order(p.lower())]
        # 3) Unordered token match fallback
        if not matches and tokens:
            matches = [p for p in candidates_rel if all(t in p.lower() for t in tokens)]

        if matches:
            matches.sort(key=lambda p: (not p.lower().endswith(q_low), len(p)))
            return root / matches[0]

        # Fallback for unindexed base config (or unindexed XMLs in base): try direct path patterns
        if root.exists() and raw_tokens:
            parts = [t for t in re.split(r"[/.]+", q_base) if t]
            obj_types = (
                "Documents",
                "Catalogs",
                "DataProcessors",
                "Reports",
                "CommonForms",
                "CommonModules",
                "InformationRegisters",
                "AccumulationRegisters",
                "ChartsOfCharacteristicTypes",
                "ChartsOfAccounts",
                "BusinessProcesses",
                "Tasks",
                "Enums",
                "Constants",
            )
            fs_candidates: list[Path] = []
            if len(parts) >= 2:
                # Full Type.Name[.Form.FormName]
                if ext_filter == ".xml":
                    if len(parts) >= 4 and parts[2].lower() in ("form", "forms"):
                        fs_candidates.append(root / parts[0] / parts[1] / "Forms" / parts[3] / "Ext" / "Form.xml")
                    elif len(parts) == 3 and parts[1].lower() in ("form", "forms"):
                        # Short Name.Forms.FormName without ObjectType
                        for ot in obj_types:
                            fs_candidates.append(root / ot / parts[0] / "Forms" / parts[2] / "Ext" / "Form.xml")
                    elif parts[0] == "CommonForms":
                        fs_candidates.append(root / "CommonForms" / parts[1] / "Ext" / "Form.xml")
                    else:
                        fs_candidates.append(root / parts[0] / f"{parts[1]}.xml")
                elif ext_filter == ".bsl":
                    if len(parts) >= 4 and parts[2].lower() in ("form", "forms"):
                        fs_candidates.append(root / parts[0] / parts[1] / "Forms" / parts[3] / "Ext" / "Form" / "Module.bsl")
                    elif len(parts) == 3 and parts[1].lower() in ("form", "forms"):
                        for ot in obj_types:
                            fs_candidates.append(root / ot / parts[0] / "Forms" / parts[2] / "Ext" / "Form" / "Module.bsl")
                    elif parts[0] == "CommonModules":
                        fs_candidates.append(root / parts[0] / parts[1] / "Ext" / "Module.bsl")
                    elif parts[0] == "CommonForms":
                        fs_candidates.append(root / parts[0] / parts[1] / "Ext" / "Form" / "Module.bsl")
                    else:
                        fs_candidates.append(root / parts[0] / parts[1] / "Ext" / "ObjectModule.bsl")
                        fs_candidates.append(root / parts[0] / parts[1] / "Ext" / "ManagerModule.bsl")
            elif len(parts) == 1 and ext_filter == ".xml" and not end_low:
                for ot in obj_types:
                    fs_candidates.append(root / ot / f"{parts[0]}.xml")

            for c in fs_candidates:
                if c.is_file():
                    return c
        return None

    def find_symbols(
        self,
        query: str,
        scope: str = "ext",
        file_filter: str = "",
        export_only: bool = False,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        if scope in ("ext", "all"):
            self.ensure_ext_fresh()

        clauses = []
        params: list[Any] = []
        if scope in ("ext", "base"):
            clauses.append("scope = ?")
            params.append(scope)
        if query.strip():
            q = f"%{query.strip().lower()}%"
            clauses.append("(name_lower LIKE ? OR LOWER(ext_target) LIKE ?)")
            params.extend([q, q])
        if file_filter.strip():
            clauses.append("LOWER(rel_path) LIKE ?")
            params.append(f"%{file_filter.strip().lower()}%")
        if export_only:
            clauses.append("is_export = 1")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT scope, rel_path, object_ref, name, kind, is_export, is_async,
                   params, directives, ext_annotation, ext_target, region,
                   start_line, header_line, end_line
            FROM symbols
            {where}
            ORDER BY CASE WHEN name_lower = ? THEN 0 ELSE 1 END, scope DESC, rel_path, start_line
            LIMIT ?
        """
        params.extend([query.strip().lower(), limit])
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_module_procedures(
        self,
        file_query: str,
        scope: str = "ext",
        filter_text: str = "",
    ) -> dict[str, Any]:
        if scope == "ext":
            self.ensure_ext_fresh()
        path = self.resolve_file(file_query, scope=scope, ext_filter=".bsl")
        if path is None:
            return {"error": f"BSL file not found for {file_query!r} in scope {scope!r}"}

        root = self.root_for_scope(scope)
        rel = path.relative_to(root).as_posix()
        rows = self.conn.execute(
            """SELECT name, kind, is_export, is_async, params, directives,
                      ext_annotation, ext_target, region, start_line, end_line
               FROM symbols WHERE scope=? AND rel_path=? ORDER BY start_line""",
            (scope, rel),
        ).fetchall()

        if rows:
            procs = [dict(r) for r in rows]
        else:
            # Parse directly on the fly (handy for unindexed base files)
            text = read_text_smart(path)
            procs = parse_bsl_symbols(text)

        flt = filter_text.strip().lower()
        if flt:
            procs = [
                p for p in procs
                if flt in p["name"].lower()
                or flt in p.get("ext_target", "").lower()
                or flt in p.get("region", "").lower()
            ]
        return {
            "scope": scope,
            "rel_path": rel,
            "size_kb": round(path.stat().st_size / 1024, 1),
            "count": len(procs),
            "procedures": procs,
        }

    def get_procedure_code(
        self,
        file_query: str,
        proc_name: str,
        scope: str = "ext",
        context_lines: int = 0,
        around_line: int = 0,
        radius: int = 40,
        start_offset: int = 0,
        max_lines: int = 0,
    ) -> dict[str, Any]:
        if scope == "ext":
            self.ensure_ext_fresh()
        path = self.resolve_file(file_query, scope=scope, ext_filter=".bsl")
        if path is None:
            return {"error": f"BSL file not found for {file_query!r} in scope {scope!r}"}

        root = self.root_for_scope(scope)
        rel = path.relative_to(root).as_posix()
        text = read_text_smart(path)
        lines = text.splitlines()

        syms = parse_bsl_symbols(text)
        target = proc_name.strip().lower()
        matched = [s for s in syms if s["name"].lower() == target]
        if not matched:
            # Fallback: match by ext_target (e.g. searching base method name overridden in extension)
            matched = [s for s in syms if s["ext_target"].lower() == target]
        if not matched:
            # Partial match hint
            hints = [s["name"] for s in syms if target in s["name"].lower()][:10]
            return {
                "error": f"Procedure {proc_name!r} not found in {rel}",
                "similar": hints,
            }

        s = matched[0]
        full_sl = max(1, s["start_line"] - context_lines)
        full_el = min(len(lines), s["end_line"] + context_lines)
        sl = full_sl
        el = full_el

        around = int(around_line or 0)
        rad = max(1, int(radius or 40))
        off = max(0, int(start_offset or 0))
        lim = max(0, int(max_lines or 0))

        if around > 0:
            sl = max(full_sl, around - rad)
            el = min(full_el, around + rad)
            if sl > el:
                sl, el = full_sl, full_el
        else:
            if off > 0:
                sl = min(full_el, full_sl + off)
            if lim > 0:
                el = min(full_el, sl + lim - 1)

        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(sl, el + 1))
        is_sliced = sl > full_sl or el < full_el
        result: dict[str, Any] = {
            "scope": scope,
            "rel_path": rel,
            "name": s["name"],
            "kind": s["kind"],
            "directives": s["directives"],
            "ext_annotation": s["ext_annotation"],
            "ext_target": s["ext_target"],
            "is_export": bool(s["is_export"]),
            "start_line": sl,
            "end_line": el,
            "proc_start_line": full_sl,
            "proc_end_line": full_el,
            "sliced": is_sliced,
            "code": numbered,
        }
        if el < full_el:
            result["next_offset"] = (el - full_sl) + 1
        return result

    def get_procedures_code(
        self,
        file_query: str,
        proc_names: list[str],
        scope: str = "ext",
        context_lines: int = 0,
        max_total_lines: int = 800,
    ) -> dict[str, Any]:
        """Read multiple procedures from one BSL module in a single file read and parse."""
        if scope == "ext":
            self.ensure_ext_fresh()
        path = self.resolve_file(file_query, scope=scope, ext_filter=".bsl")
        if path is None:
            return {"error": f"BSL file not found for {file_query!r} in scope {scope!r}"}

        cleaned = [n.strip() for n in proc_names if isinstance(n, str) and n.strip()]
        if not cleaned:
            return {"error": "At least one procedure name is required."}

        root = self.root_for_scope(scope)
        rel = path.relative_to(root).as_posix()
        text = read_text_smart(path)
        lines = text.splitlines()
        syms = parse_bsl_symbols(text)

        by_name: dict[str, dict[str, Any]] = {}
        by_target: dict[str, dict[str, Any]] = {}
        for s in syms:
            by_name.setdefault(s["name"].lower(), s)
            if s.get("ext_target"):
                by_target.setdefault(s["ext_target"].lower(), s)

        budget = max(50, int(max_total_lines))
        used_lines = 0
        found: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        skipped_budget: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        for raw_name in cleaned:
            target = raw_name.lower()
            if target in seen_names:
                continue
            seen_names.add(target)

            s = by_name.get(target) or by_target.get(target)
            if s is None:
                hints = [sym["name"] for sym in syms if target in sym["name"].lower()][:8]
                missing.append({"name": raw_name, "similar": hints})
                continue

            sl = max(1, s["start_line"] - context_lines)
            el = min(len(lines), s["end_line"] + context_lines)
            proc_len = el - sl + 1

            # Always include at least the first requested procedure even if it exceeds budget
            if found and used_lines + proc_len > budget:
                skipped_budget.append({"name": s["name"], "start_line": sl, "end_line": el, "lines": proc_len})
                continue

            used_lines += proc_len
            numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(sl, el + 1))
            found.append(
                {
                    "name": s["name"],
                    "kind": s["kind"],
                    "directives": s["directives"],
                    "ext_annotation": s["ext_annotation"],
                    "ext_target": s["ext_target"],
                    "is_export": bool(s["is_export"]),
                    "start_line": sl,
                    "end_line": el,
                    "code": numbered,
                }
            )

        return {
            "scope": scope,
            "rel_path": rel,
            "procedures": found,
            "missing": missing,
            "skipped_budget": skipped_budget,
            "total_lines": used_lines,
        }

    def extract_json_keys(
        self,
        file_query: str,
        proc_name: str = "",
        proc_names: list[str] | None = None,
        scope: str = "ext",
    ) -> dict[str, Any]:
        """Extract JSON/Structure/Map keys constructed inside one or more BSL procedures."""
        if scope == "ext":
            self.ensure_ext_fresh()
        path = self.resolve_file(file_query, scope=scope, ext_filter=".bsl")
        if path is None:
            return {"error": f"BSL file not found for {file_query!r} in scope {scope!r}"}

        root = self.root_for_scope(scope)
        rel = path.relative_to(root).as_posix()
        text = read_text_smart(path)
        lines = text.splitlines()
        syms = parse_bsl_symbols(text)

        requested: list[str] = []
        if proc_name and proc_name.strip():
            requested.append(proc_name.strip())
        if proc_names:
            for item in proc_names:
                if isinstance(item, str) and item.strip():
                    requested.append(item.strip())

        by_name = {s["name"].lower(): s for s in syms}
        by_target = {s["ext_target"].lower(): s for s in syms if s.get("ext_target")}

        target_syms: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        if requested:
            seen: set[str] = set()
            for req in requested:
                rl = req.lower()
                if rl in seen:
                    continue
                seen.add(rl)
                sym = by_name.get(rl) or by_target.get(rl)
                if sym is None:
                    hints = [s["name"] for s in syms if rl in s["name"].lower()][:8]
                    missing.append({"name": req, "similar": hints})
                else:
                    target_syms.append(sym)
        else:
            # If no procedure name specified, scan all procedures in the module and keep those with structures
            target_syms = syms

        procedures_out: list[dict[str, Any]] = []
        for sym in target_syms:
            sl = sym["start_line"]
            el = sym["end_line"]
            extracted = extract_bsl_json_keys(lines[sl - 1 : el], start_line=sl)
            structs = extracted["structures"]
            if not requested and not structs:
                continue
            procedures_out.append(
                {
                    "name": sym["name"],
                    "start_line": sl,
                    "end_line": el,
                    "structures": structs,
                }
            )

        return {
            "scope": scope,
            "rel_path": rel,
            "procedures": procedures_out,
            "missing": missing,
        }

    def search_code(
        self,
        pattern: str = "",
        scope: str = "ext",
        file_filter: str = "",
        is_regex: bool = False,
        limit: int = 40,
        queries: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Search BSL code and attribute each hit to its enclosing procedure name.
        Supports either a single `pattern` (literal or regex) or `queries` (array of
        literal OR terms accelerated via SQLite FTS5 trigram index).
        """
        if scope == "ext":
            self.ensure_ext_fresh()
        root = self.root_for_scope(scope)
        limit = max(1, int(limit))

        cleaned_queries = [q for q in (queries or []) if isinstance(q, str) and q]
        if cleaned_queries:
            effective_pattern = "|".join(re.escape(q) for q in cleaned_queries)
            effective_is_regex = True
            display_pattern = " | ".join(cleaned_queries)
        else:
            if not pattern:
                return {"error": "Either 'pattern' or non-empty 'queries' must be provided."}
            effective_pattern = pattern
            effective_is_regex = is_regex
            display_pattern = pattern

        try:
            rx = re.compile(effective_pattern if effective_is_regex else re.escape(effective_pattern), re.IGNORECASE)
        except re.error as exc:
            return {"error": f"Invalid regex pattern {display_pattern!r}: {exc}"}

        conn = self._get_conn()
        flt = file_filter.strip()
        flt_like = f"%{flt.lower()}%" if flt else ""

        if scope == "base":
            total_base_bsl = conn.execute(
                "SELECT COUNT(*) FROM files WHERE scope='base' AND ext='.bsl'"
            ).fetchone()[0]
            if total_base_bsl == 0:
                return {
                    "error": "Base configuration is not indexed yet. Call reindex_1c(scope='base') first, or search in scope='ext'."
                }

        # Determine whether FTS5 can safely pre-filter candidate files
        fts_query = build_fts_match_query(effective_pattern, is_regex=effective_is_regex) if self._fts_available else None
        unindexed_sql = "SELECT COUNT(*) FROM files WHERE scope=? AND ext='.bsl' AND fts_indexed=0"
        unindexed_params: list[Any] = [scope]
        if flt_like:
            unindexed_sql += " AND LOWER(rel_path) LIKE ?"
            unindexed_params.append(flt_like)
        unindexed_count = conn.execute(unindexed_sql, unindexed_params).fetchone()[0]

        file_rows: list[sqlite3.Row] | None = None
        used_fts = False

        if fts_query is not None and unindexed_count == 0:
            fts_sql = """
                SELECT f.id, f.rel_path
                FROM files_fts
                JOIN files f ON f.id = files_fts.rowid
                WHERE files_fts MATCH ?
                  AND f.scope = ?
                  AND f.ext = '.bsl'
            """
            fts_params: list[Any] = [fts_query, scope]
            if flt_like:
                fts_sql += " AND LOWER(f.rel_path) LIKE ?"
                fts_params.append(flt_like)
            fts_sql += " ORDER BY f.rel_path"
            try:
                file_rows = conn.execute(fts_sql, fts_params).fetchall()
                used_fts = True
            except sqlite3.OperationalError:
                file_rows = None
                used_fts = False

        if file_rows is None:
            sql = "SELECT id, rel_path FROM files WHERE scope=? AND ext='.bsl'"
            params: list[Any] = [scope]
            if flt_like:
                sql += " AND LOWER(rel_path) LIKE ?"
                params.append(flt_like)
            sql += " ORDER BY rel_path"
            file_rows = conn.execute(sql, params).fetchall()

            # Guard against slow full-disk scans on 'base' when FTS5 wasn't used
            if scope == "base":
                if not flt:
                    if unindexed_count > 0:
                        return {
                            "error": (
                                f"Base FTS5 full-text index is not built yet ({unindexed_count} unindexed BSL files). "
                                "Call reindex_1c(scope='base', with_fts=true) to enable fast full-text search across 'base', "
                                "or pass a non-empty file_filter (e.g. 'Documents/ЗаказПокупателя' or 'CommonModules/ИмяМодуля')."
                            )
                        }
                    return {
                        "error": (
                            f"Pattern {display_pattern!r} cannot use the FTS5 index (requires a literal substring of at least 3 chars). "
                            f"Pass file_filter (e.g. 'Documents/ЗаказПокупателя') to narrow scope='base' instead of scanning {len(file_rows)} files."
                        )
                    }
                if len(file_rows) > MAX_UNINDEXED_BASE_SCAN:
                    reason = (
                        f"FTS5 index is not built ({unindexed_count} unindexed files)"
                        if unindexed_count > 0
                        else "pattern cannot use FTS5 (requires >=3-char literal substring)"
                    )
                    return {
                        "error": (
                            f"file_filter={file_filter!r} matches {len(file_rows)} base BSL files and {reason} "
                            f"(non-FTS base scan limit is {MAX_UNINDEXED_BASE_SCAN}). "
                            "Narrow file_filter or call reindex_1c(scope='base', with_fts=true)."
                        )
                    }

        pat_lower = "" if effective_is_regex else effective_pattern.lower()
        hits: list[dict[str, Any]] = []
        files_scanned = 0
        for frow in file_rows:
            if self._shutdown_event.is_set():
                break
            rel = frow["rel_path"]
            full = root / rel
            if not full.is_file():
                continue
            files_scanned += 1
            text = read_text_smart(full)
            if not effective_is_regex:
                if pat_lower not in text.lower():
                    continue
            elif not rx.search(text):
                continue

            # Load procedure ranges for this file to annotate enclosing procedure
            procs = conn.execute(
                "SELECT name, start_line, end_line FROM symbols WHERE file_id=? ORDER BY start_line",
                (frow["id"],),
            ).fetchall()

            for lineno, line in enumerate(text.splitlines(), start=1):
                matched = (pat_lower in line.lower()) if not effective_is_regex else bool(rx.search(line))
                if matched:
                    enclosing = ""
                    for p in procs:
                        if p["start_line"] <= lineno <= p["end_line"]:
                            enclosing = p["name"]
                            break
                    hits.append(
                        {
                            "rel_path": rel,
                            "line": lineno,
                            "procedure": enclosing,
                            "snippet": line.strip()[:180],
                        }
                    )
                    if len(hits) >= limit:
                        return {
                            "scope": scope,
                            "pattern": display_pattern,
                            "search_mode": "fts5" if used_fts else "scan",
                            "files_scanned": files_scanned,
                            "truncated": True,
                            "hits": hits,
                        }

        result: dict[str, Any] = {
            "scope": scope,
            "pattern": display_pattern,
            "search_mode": "fts5" if used_fts else "scan",
            "files_scanned": files_scanned,
            "truncated": False,
            "hits": hits,
        }
        if not hits and not effective_is_regex and _pattern_has_regex_meta(effective_pattern):
            result["hint"] = (
                "Pattern contains regex metacharacters (e.g. '|', '.*') while is_regex=false. "
                "Retry with is_regex=true or pass queries=[...] for literal OR search."
            )
        return result

    def get_project_map(self, scope: str = "ext", object_type: str = "") -> dict[str, Any]:
        """Return a compact structural map of all metadata objects & modules in the scope."""
        if scope == "ext":
            self.ensure_ext_fresh()
        rows = self.conn.execute(
            """SELECT object_type, object_name,
                      COUNT(CASE WHEN ext='.bsl' THEN 1 END) AS bsl_files,
                      SUM(CASE WHEN ext='.bsl' THEN line_count ELSE 0 END) AS bsl_lines,
                      COUNT(CASE WHEN ext='.xml' THEN 1 END) AS xml_files
               FROM files
               WHERE scope=? AND object_type != '' AND object_name != ''
               GROUP BY object_type, object_name
               ORDER BY object_type, object_name""",
            (scope,),
        ).fetchall()

        ot_filter = object_type.strip().lower()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            ot = r["object_type"]
            if ot_filter and ot_filter not in ot.lower():
                continue
            grouped.setdefault(ot, []).append(
                {
                    "name": r["object_name"],
                    "bsl_files": r["bsl_files"],
                    "bsl_lines": r["bsl_lines"] or 0,
                    "xml_files": r["xml_files"],
                }
            )
        total_syms = self.conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE scope=?", (scope,)
        ).fetchone()[0]
        return {
            "scope": scope,
            "total_symbols": total_syms,
            "objects_by_type": grouped,
        }


if __name__ == "__main__":
    import json

    idx = OneCIndex()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "reindex"
    if cmd == "reindex":
        sc = sys.argv[2] if len(sys.argv) > 2 else "ext"
        bsl_only = "--bsl-only" in sys.argv
        with_fts = "--no-fts" not in sys.argv
        print(json.dumps(idx.reindex_scope(sc, bsl_only=bsl_only, with_fts=with_fts), ensure_ascii=False, indent=2))
    elif cmd == "map":
        print(json.dumps(idx.get_project_map("ext"), ensure_ascii=False, indent=2))
    elif cmd == "find":
        q = sys.argv[2] if len(sys.argv) > 2 else ""
        print(json.dumps(idx.find_symbols(q, "ext"), ensure_ascii=False, indent=2))
    elif cmd == "search":
        q = sys.argv[2] if len(sys.argv) > 2 else ""
        sc = sys.argv[3] if len(sys.argv) > 3 else "ext"
        flt = sys.argv[4] if len(sys.argv) > 4 else ""
        print(json.dumps(idx.search_code(q, scope=sc, file_filter=flt), ensure_ascii=False, indent=2))
