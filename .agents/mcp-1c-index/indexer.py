"""
Lightweight offline indexer and XML/BSL summarizer for 1C:Enterprise configurations & extensions.
Pure Python standard library (sqlite3 + xml.etree.ElementTree), zero external dependencies.
"""

from __future__ import annotations

import os
import re
import sqlite3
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

    def walk_element(el: ET.Element) -> None:
        tag = _local_tag(el.tag)
        if tag in ("ExtendedTooltip", "SearchStringAddition", "ViewStatusAddition", "SearchControlAddition"):
            return
        name = el.attrib.get("name", "")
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
                    walk_element(sub)
            elif ct in ("AutoCommandBar", "ContextMenu"):
                walk_element(ch)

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
            if not flt or flt in f"{name} {ev_name} {handler} {data_path}".lower():
                item_events.append(rec)

        if include_items and name:
            hay = f"{name} {tag} {data_path} {cmd_name} {title}".lower()
            if not flt or flt in hay:
                item_rec: dict[str, str] = {"name": name, "type": tag}
                if data_path:
                    item_rec["data_path"] = data_path
                if cmd_name:
                    item_rec["command"] = cmd_name
                if title:
                    item_rec["title"] = title
                items_matched.append(item_rec)

    def walk_items(parent: ET.Element) -> None:
        if _local_tag(parent.tag) == "ChildItems":
            for el in parent:
                walk_element(el)
        else:
            walk_element(parent)

    for child in root:
        tag = _local_tag(child.tag)
        if tag == "BaseForm" and not include_base_form:
            continue
        if tag == "Events":
            for ev in child:
                if _local_tag(ev.tag) != "Event":
                    continue
                rec = {
                    "event": ev.attrib.get("name", ""),
                    "handler": (ev.text or "").strip(),
                }
                ct = ev.attrib.get("callType", "")
                if ct:
                    rec["call_type"] = ct
                if not flt or flt in f"{rec['event']} {rec['handler']}".lower():
                    form_events.append(rec)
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


class OneCIndex:
    """SQLite-backed incremental index for 1C Extension & Base Configuration."""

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
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # Override SQLite ASCII-only LOWER() with full Unicode (Cyrillic) lower()
        self.conn.create_function("LOWER", 1, lambda s: s.lower() if isinstance(s, str) else s)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._last_ext_check: float = 0.0
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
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
            """
        )
        self.conn.commit()

    def root_for_scope(self, scope: str) -> Path:
        if scope == "ext":
            return self.ext_root
        if scope == "base":
            return self.base_root
        raise ValueError(f"Unknown scope: {scope!r}. Expected 'ext' or 'base'.")

    def reindex_scope(self, scope: str = "ext", bsl_only: bool = False) -> dict[str, Any]:
        """Incrementally index files for a scope ('ext' or 'base')."""
        root = self.root_for_scope(scope)
        if not root.exists():
            return {"scope": scope, "error": f"Root not found: {root}"}

        t0 = time.perf_counter()
        existing: dict[str, tuple[int, float, int]] = {}
        for row in self.conn.execute(
            "SELECT id, rel_path, mtime, size FROM files WHERE scope = ?", (scope,)
        ):
            existing[row["rel_path"]] = (row["id"], row["mtime"], row["size"])

        seen_paths: set[str] = set()
        added = 0
        updated = 0
        unchanged = 0
        symbols_count = 0

        for dirpath, dirnames, filenames in os.walk(root):
            # Skip hidden/vcs dirs
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if bsl_only and ext != ".bsl":
                    continue
                if ext not in (".bsl", ".xml"):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                seen_paths.add(rel)

                st = full.stat()
                mtime = st.st_mtime
                size = st.st_size

                prev = existing.get(rel)
                if prev is not None and abs(prev[1] - mtime) < 1e-6 and prev[2] == size:
                    unchanged += 1
                    continue

                obj_type, obj_name, sub_name = parse_rel_metadata(rel)
                line_count = 0
                syms: list[dict[str, Any]] = []
                if ext == ".bsl":
                    text = read_text_smart(full)
                    line_count = text.count("\n") + (1 if text else 0)
                    syms = parse_bsl_symbols(text)

                if prev is not None:
                    file_id = prev[0]
                    self.conn.execute(
                        """UPDATE files SET mtime=?, size=?, line_count=?, object_type=?, object_name=?, sub_name=?
                           WHERE id=?""",
                        (mtime, size, line_count, obj_type, obj_name, sub_name, file_id),
                    )
                    self.conn.execute("DELETE FROM symbols WHERE file_id=?", (file_id,))
                    updated += 1
                else:
                    cur = self.conn.execute(
                        """INSERT INTO files(scope, rel_path, ext, mtime, size, line_count, object_type, object_name, sub_name)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (scope, rel, ext, mtime, size, line_count, obj_type, obj_name, sub_name),
                    )
                    file_id = cur.lastrowid
                    added += 1

                if syms:
                    obj_ref = make_object_ref(obj_type, obj_name, sub_name)
                    self.conn.executemany(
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

        # Delete removed files
        removed_ids = [v[0] for k, v in existing.items() if k not in seen_paths]
        if removed_ids:
            self.conn.executemany("DELETE FROM symbols WHERE file_id=?", [(i,) for i in removed_ids])
            self.conn.executemany("DELETE FROM files WHERE id=?", [(i,) for i in removed_ids])

        self.conn.commit()
        if added + updated + removed_ids.__len__() > 100:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
        if scope == "ext":
            self._last_ext_check = time.monotonic()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        total_syms = self.conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE scope=?", (scope,)
        ).fetchone()[0]
        return {
            "scope": scope,
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "removed": len(removed_ids),
            "symbols_indexed_now": symbols_count,
            "total_symbols": total_syms,
            "elapsed_ms": elapsed_ms,
        }

    def ensure_ext_fresh(self, ttl_seconds: float = 2.0) -> None:
        """Fast incremental refresh of the extension (~15-30ms when unchanged), throttled by TTL."""
        now = time.monotonic()
        if now - self._last_ext_check < ttl_seconds:
            return
        self.reindex_scope("ext", bsl_only=False)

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
        sl = max(1, s["start_line"] - context_lines)
        el = min(len(lines), s["end_line"] + context_lines)
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(sl, el + 1))
        return {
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
            "code": numbered,
        }

    def search_code(
        self,
        pattern: str,
        scope: str = "ext",
        file_filter: str = "",
        is_regex: bool = False,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Search BSL code and attribute each hit to its enclosing procedure name."""
        if scope == "ext":
            self.ensure_ext_fresh()
        root = self.root_for_scope(scope)
        flags = re.IGNORECASE
        rx = re.compile(pattern if is_regex else re.escape(pattern), flags)

        sql = "SELECT id, rel_path FROM files WHERE scope=? AND ext='.bsl'"
        params: list[Any] = [scope]
        if file_filter.strip():
            sql += " AND LOWER(rel_path) LIKE ?"
            params.append(f"%{file_filter.strip().lower()}%")
        sql += " ORDER BY rel_path"

        file_rows = self.conn.execute(sql, params).fetchall()
        if not file_rows and scope == "base":
            return {
                "error": "Base configuration is not indexed yet. Call reindex_1c(scope='base') first, or search in scope='ext'."
            }

        hits: list[dict[str, Any]] = []
        files_scanned = 0
        for frow in file_rows:
            rel = frow["rel_path"]
            full = root / rel
            if not full.is_file():
                continue
            files_scanned += 1
            text = read_text_smart(full)
            if not rx.search(text):
                continue

            # Load procedure ranges for this file to annotate enclosing procedure
            procs = self.conn.execute(
                "SELECT name, start_line, end_line FROM symbols WHERE file_id=? ORDER BY start_line",
                (frow["id"],),
            ).fetchall()

            for lineno, line in enumerate(text.splitlines(), start=1):
                if rx.search(line):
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
                            "pattern": pattern,
                            "files_scanned": files_scanned,
                            "truncated": True,
                            "hits": hits,
                        }

        return {
            "scope": scope,
            "pattern": pattern,
            "files_scanned": files_scanned,
            "truncated": False,
            "hits": hits,
        }

    def get_project_map(self, scope: str = "ext") -> dict[str, Any]:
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

        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            ot = r["object_type"]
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
    import sys

    idx = OneCIndex()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "reindex"
    if cmd == "reindex":
        sc = sys.argv[2] if len(sys.argv) > 2 else "ext"
        bsl_only = "--bsl-only" in sys.argv
        print(json.dumps(idx.reindex_scope(sc, bsl_only=bsl_only), ensure_ascii=False, indent=2))
    elif cmd == "map":
        print(json.dumps(idx.get_project_map("ext"), ensure_ascii=False, indent=2))
    elif cmd == "find":
        q = sys.argv[2] if len(sys.argv) > 2 else ""
        print(json.dumps(idx.find_symbols(q, "ext"), ensure_ascii=False, indent=2))
