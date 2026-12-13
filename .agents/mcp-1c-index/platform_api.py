"""
Zero-dependency 1C:Enterprise Syntax Assistant (.hbk) parser and SQLite API index.
Parses shcntx_ru.hbk from the installed 1C platform into platform_api.db so
check_bsl and MCP tools can validate platform types, properties, methods,
form-control kind extensions, and system enums offline in milliseconds.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import struct
import zipfile
from pathlib import Path
from typing import Any

DEFAULT_HBK_GLOBS = [
    Path(r"C:\Program Files (x86)\1cv8"),
    Path(r"C:\Program Files\1cv8"),
]

RE_TITLE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
RE_TAG = re.compile(r"<[^>]+>")
RE_PAIR = re.compile(r"^([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*(?:\(([A-Za-z_][A-Za-z0-9_]*)\))?$")
RE_LINK = re.compile(r"<a\b[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
RE_SECTION = re.compile(
    r"<p[^>]*class=[\"']?V8SH_chapter[\"']?[^>]*>(.*?)</p>(.*?)(?=<p[^>]*class=[\"']?V8SH_chapter[\"']?[^>]*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
RE_RUBRIC = re.compile(
    r"<div[^>]*class=[\"']?V8SH_rubric[\"']?[^>]*>(.*?)</div>(.*?)(?=<div[^>]*class=[\"']?V8SH_rubric[\"']?[^>]*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
RE_P_TITLE = re.compile(r"<p[^>]*class=[\"']?V8SH_title[\"']?[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
RE_P_HEADING = re.compile(r"<p[^>]*class=[\"']?V8SH_heading[\"']?[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
RE_VARIANT_SPLIT = re.compile(
    r"<p[^>]*class=[\"']?V8SH_chapter[\"']?[^>]*>\s*Вариант синтаксиса:.*?</p>",
    re.IGNORECASE | re.DOTALL,
)

# Map form element kind enum value -> Syntax Assistant extension type name(s)
FORM_FIELD_KIND_EXT: dict[str, list[str]] = {
    "полефлажка": ["РасширениеПоляФормыДляПоляФлажка"],
    "checkboxfield": ["РасширениеПоляФормыДляПоляФлажка"],
    "полеввода": ["РасширениеПоляФормыДляПоляВвода"],
    "inputfield": ["РасширениеПоляФормыДляПоляВвода"],
    "поленадписи": ["РасширениеПоляФормыДляПоляНадписи"],
    "labelfield": ["РасширениеПоляФормыДляПоляНадписи"],
    "полекартинки": ["РасширениеПоляФормыДляПоляКартинки"],
    "picturefield": ["РасширениеПоляФормыДляПоляКартинки"],
    "полепереключателя": ["РасширениеПоляФормыДляПоляПереключателя"],
    "radiobuttonfield": ["РасширениеПоляФормыДляПоляПереключателя"],
    "полеиндикатора": ["РасширениеПоляФормыДляПоляИндикатора"],
    "progressbarfield": ["РасширениеПоляФормыДляПоляИндикатора"],
    "полетекстовогодокумента": ["РасширениеПоляФормыДляПоляТекстовогоДокумента"],
    "полеhtmlдокумента": ["РасширениеПоляФормыДляПоляHTMLДокумента"],
    "полетабличногодокумента": ["РасширениеПоляФормыДляПоляТабличногоДокумента"],
}

FORM_GROUP_KIND_EXT: dict[str, list[str]] = {
    "обычнаягруппа": ["РасширениеГруппыФормыДляОбычнойГруппы"],
    "usualgroup": ["РасширениеГруппыФормыДляОбычнойГруппы"],
    "страницы": ["РасширениеГруппыФормыДляСтраниц"],
    "pages": ["РасширениеГруппыФормыДляСтраниц"],
    "страница": ["РасширениеГруппыФормыДляСтраницы"],
    "page": ["РасширениеГруппыФормыДляСтраницы"],
    "команднаяпанель": ["РасширениеГруппыФормыДляКоманднойПанели"],
    "commandbar": ["РасширениеГруппыФормыДляКоманднойПанели"],
    "подменю": ["РасширениеГруппыФормыДляПодменю"],
    "popup": ["РасширениеГруппыФормыДляПодменю"],
    "группакнопок": ["РасширениеГруппыФормыДляГруппыКнопок"],
    "buttongroup": ["РасширениеГруппыФормыДляГруппыКнопок"],
    "группаколонок": ["РасширениеГруппыФормыДляГруппыКолонок"],
    "columngroup": ["РасширениеГруппыФормыДляГруппыКолонок"],
}

FORM_DECORATION_KIND_EXT: dict[str, list[str]] = {
    "надпись": ["РасширениеДекорацииФормыДляНадписи"],
    "label": ["РасширениеДекорацииФормыДляНадписи"],
    "картинка": ["РасширениеДекорацииФормыДляКартинки"],
    "picture": ["РасширениеДекорацииФормыДляКартинки"],
}


def find_shcntx_hbk() -> Path | None:
    env = os.environ.get("ONEC_HBK_PATH")
    if env and Path(env).is_file():
        return Path(env)
    candidates: list[Path] = []
    for root in DEFAULT_HBK_GLOBS:
        if root.is_dir():
            candidates.extend(root.glob("*/bin/shcntx_ru.hbk"))
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.parent.parent.name, reverse=True)
    return candidates[0]


def _read_v8_filestorage(hbk_path: Path) -> bytes:
    data = hbk_path.read_bytes()

    def read_chain(offset: int) -> bytes:
        out = bytearray()
        total_len: int | None = None
        while offset != 0x7FFFFFFF and offset < len(data):
            hdr = data[offset : offset + 31]
            doc_size = int(hdr[2:10], 16)
            page_size = int(hdr[11:19], 16)
            next_addr = int(hdr[20:28], 16)
            if total_len is None:
                total_len = doc_size
            out.extend(data[offset + 31 : offset + 31 + page_size])
            offset = next_addr
        return bytes(out[: total_len or 0])

    toc = read_chain(16)
    for i in range(0, len(toc), 12):
        hdr_addr, body_addr, _ = struct.unpack("<III", toc[i : i + 12])
        if hdr_addr == 0x7FFFFFFF:
            break
        name = read_chain(hdr_addr)[20:].decode("utf-16le", errors="ignore").rstrip("\x00")
        if name == "FileStorage":
            return read_chain(body_addr)
    raise RuntimeError(f"FileStorage not found in {hbk_path}")


def _clean_text(html_fragment: str) -> str:
    txt = RE_TAG.sub("", html_fragment)
    txt = txt.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return " ".join(txt.split()).strip()


def _parse_name_pair(raw: str) -> tuple[str, str]:
    text = raw.strip()
    m = RE_PAIR.match(text)
    if m:
        return m.group(1), m.group(2) or ""
    # Handle titles like "Расширение поля формы для поля ввода (Form field extension for a text box)"
    m2 = re.match(r"^(.+?)\s*\(([^()]+)\)\s*$", text)
    if m2:
        ru = re.sub(r"\s+", "", m2.group(1).strip())
        en = m2.group(2).strip()
        if re.match(r"^[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*$", ru):
            return ru, en
    return "", ""


def _parse_method_html(raw_html: str) -> list[tuple[str, str, str, str, str, str, str, int, int, str, str, str]]:
    """
    Parse a method HTML page from shcntx_ru.hbk.
    Returns list of rows for method_signatures (one per syntax variant):
      (owner_ru_lc, owner_ru, name_ru, name_ru_lc, name_en, name_en_lc,
       syntax, min_args, max_args, params_json, return_types, availability)
    """
    m_owner = RE_P_TITLE.search(raw_html)
    m_head = RE_P_HEADING.search(raw_html)
    if not m_owner or not m_head:
        return []
    owner_ru, _owner_en = _parse_name_pair(_clean_text(m_owner.group(1)))
    name_ru, name_en = _parse_name_pair(_clean_text(m_head.group(1)))
    if not owner_ru or not name_ru:
        return []
    owner_ru_lc = owner_ru.lower()
    name_ru_lc = name_ru.lower()
    name_en_lc = name_en.lower()

    # Global availability & return types (may also be overridden per variant)
    global_avail = ""
    global_ret = ""
    for m_sec in RE_SECTION.finditer(raw_html):
        st = _clean_text(m_sec.group(1)).rstrip(":").lower()
        sb = m_sec.group(2)
        if st == "доступность" and not global_avail:
            global_avail = _clean_text(sb)[:200]
        elif st == "возвращаемое значение" and not global_ret:
            ret_clean = _clean_text(sb)
            m_rt = re.search(r"Тип:\s*([^\.]+)", ret_clean)
            global_ret = m_rt.group(1).strip() if m_rt else ret_clean[:120]

    # Split into syntax variants if multiple exist
    chunks = RE_VARIANT_SPLIT.split(raw_html)
    if len(chunks) > 1:
        variant_chunks = chunks[1:]
    else:
        variant_chunks = [raw_html]

    rows: list[tuple[str, str, str, str, str, str, str, int, int, str, str, str]] = []
    for chunk in variant_chunks:
        syntax = ""
        params_html = ""
        ret_types = global_ret
        avail = global_avail
        for m_sec in RE_SECTION.finditer(chunk):
            st = _clean_text(m_sec.group(1)).rstrip(":").lower()
            sb = m_sec.group(2)
            if st == "синтаксис":
                syntax = _clean_text(sb)
            elif st == "параметры":
                params_html = sb
            elif st == "возвращаемое значение":
                ret_clean = _clean_text(sb)
                m_rt = re.search(r"Тип:\s*([^\.]+)", ret_clean)
                ret_types = m_rt.group(1).strip() if m_rt else ret_clean[:120]
            elif st == "доступность":
                avail = _clean_text(sb)[:200]

        if not syntax:
            continue

        # Parse formal parameter names from syntax: Method(<P1>, <P2>, ...)
        syn_params: list[str] = []
        is_variadic = False
        m_syn = re.search(r"\((.*)\)", syntax)
        if m_syn:
            inner = m_syn.group(1).strip()
            if "..." in inner:
                is_variadic = True
            if inner:
                for p in inner.split(","):
                    pn = p.strip().strip("<>").strip()
                    if pn and pn != "...":
                        syn_params.append(pn)

        # Parse detailed parameter descriptions (required/optional + types)
        param_meta: dict[str, dict[str, Any]] = {}
        param_order: list[dict[str, Any]] = []
        if params_html:
            for m_rub in RE_RUBRIC.finditer(params_html):
                head_txt = _clean_text(m_rub.group(1))
                body_txt = m_rub.group(2)
                m_pn = re.search(r"<([^>]+)>", head_txt)
                pname = m_pn.group(1).strip() if m_pn else head_txt.split("(")[0].strip()
                if not pname or pname == "...":
                    continue
                is_req = "(обязательный)" in head_txt.lower() and "(необязательный)" not in head_txt.lower()
                # Extract "Тип: ..." up to first <br> or sentence period
                body_head = re.split(r"<br\s*/?>", body_txt, maxsplit=1, flags=re.IGNORECASE)[0]
                body_head_clean = _clean_text(body_head)
                types_list: list[str] = []
                m_tp = re.search(r"Тип:\s*([^\.]+)", body_head_clean)
                if m_tp:
                    for t_raw in re.split(r"[,;]", m_tp.group(1)):
                        t_clean = t_raw.strip()
                        if t_clean:
                            types_list.append(t_clean)
                rec = {"name": pname, "required": is_req, "types": types_list}
                param_meta[pname.lower()] = rec
                param_order.append(rec)

        params_list: list[dict[str, Any]] = []
        if syn_params:
            for sp in syn_params:
                rec = param_meta.get(sp.lower())
                if rec is None:
                    rec = {"name": sp, "required": False, "types": []}
                params_list.append(rec)
        else:
            params_list = param_order

        min_args = sum(1 for p in params_list if p.get("required"))
        max_args = -1 if is_variadic else len(params_list)
        rows.append(
            (
                owner_ru_lc,
                owner_ru,
                name_ru,
                name_ru_lc,
                name_en,
                name_en_lc,
                syntax,
                min_args,
                max_args,
                json.dumps(params_list, ensure_ascii=False, separators=(",", ":")),
                ret_types,
                avail,
            )
        )
    return rows


def build_platform_api_db(db_path: Path, hbk_path: Path | None = None) -> dict[str, int]:
    hbk = hbk_path or find_shcntx_hbk()
    if not hbk or not hbk.is_file():
        raise FileNotFoundError("shcntx_ru.hbk not found in 1cv8 installation directory.")

    fs_bytes = _read_v8_filestorage(hbk)
    zf = zipfile.ZipFile(io.BytesIO(fs_bytes))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE types (
            name_ru TEXT NOT NULL,
            name_ru_lc TEXT NOT NULL,
            name_en TEXT NOT NULL,
            name_en_lc TEXT NOT NULL,
            kind TEXT NOT NULL,
            source_path TEXT NOT NULL
        );
        CREATE INDEX idx_types_ru ON types(name_ru_lc);
        CREATE INDEX idx_types_en ON types(name_en_lc);
        CREATE INDEX idx_types_kind ON types(kind);

        CREATE TABLE members (
            type_ru_lc TEXT NOT NULL,
            member_kind TEXT NOT NULL,
            name_ru TEXT NOT NULL,
            name_ru_lc TEXT NOT NULL,
            name_en TEXT NOT NULL,
            name_en_lc TEXT NOT NULL
        );
        CREATE INDEX idx_members_type ON members(type_ru_lc, member_kind);
        CREATE INDEX idx_members_name ON members(name_ru_lc);

        CREATE TABLE method_signatures (
            owner_ru_lc TEXT NOT NULL,
            owner_ru TEXT NOT NULL,
            name_ru TEXT NOT NULL,
            name_ru_lc TEXT NOT NULL,
            name_en TEXT NOT NULL,
            name_en_lc TEXT NOT NULL,
            syntax TEXT NOT NULL,
            min_args INTEGER NOT NULL,
            max_args INTEGER NOT NULL,
            params_json TEXT NOT NULL,
            return_types TEXT NOT NULL,
            availability TEXT NOT NULL
        );
        CREATE INDEX idx_msig_owner_name ON method_signatures(owner_ru_lc, name_ru_lc);
        CREATE INDEX idx_msig_name ON method_signatures(name_ru_lc);
        CREATE INDEX idx_msig_name_en ON method_signatures(name_en_lc);
        """
    )

    types_rows: list[tuple[str, str, str, str, str, str]] = []
    member_rows: list[tuple[str, str, str, str, str, str]] = []
    sig_rows: list[tuple[str, str, str, str, str, str, str, int, int, str, str, str]] = []
    seen_types: set[str] = set()

    for entry in zf.namelist():
        if not entry.endswith(".html"):
            continue
        parts = entry.split("/")
        base = parts[-1]
        if base.startswith("catalog") or base.startswith("__"):
            continue

        # Parse method signature pages
        if "methods" in parts:
            raw_html = zf.read(entry).decode("utf-8", errors="ignore")
            sig_rows.extend(_parse_method_html(raw_html))
            continue

        # Only top-level object/enum pages (skip /properties/, /events/, /ctors/, /operators/)
        if any(p in ("properties", "events", "ctors", "operators") for p in parts):
            continue

        raw_html = zf.read(entry).decode("utf-8", errors="ignore")
        m_title = RE_TITLE.search(raw_html)
        if not m_title:
            continue
        title_clean = _clean_text(m_title.group(1))
        name_ru, name_en = _parse_name_pair(title_clean)
        if not name_ru:
            continue
        ru_lc = name_ru.lower()

        sections: dict[str, list[tuple[str, str]]] = {}
        for m_sec in RE_SECTION.finditer(raw_html):
            sec_title = _clean_text(m_sec.group(1)).rstrip(":").lower()
            sec_body = m_sec.group(2)
            items: list[tuple[str, str]] = []
            for m_link in RE_LINK.finditer(sec_body):
                lt = _clean_text(m_link.group(1))
                p_ru, p_en = _parse_name_pair(lt)
                if p_ru:
                    items.append((p_ru, p_en))
            if items:
                sections[sec_title] = items

        if "значения" in sections and "свойства" not in sections and "методы" not in sections:
            kind = "enum"
        elif "свойства" in sections or "методы" in sections or "события" in sections:
            kind = "type"
        else:
            continue

        if ru_lc not in seen_types:
            seen_types.add(ru_lc)
            types_rows.append((name_ru, ru_lc, name_en, name_en.lower(), kind, entry))

        for sec_key, m_kind in (("свойства", "property"), ("методы", "method"), ("значения", "enum_value"), ("события", "event")):
            for m_ru, m_en in sections.get(sec_key, []):
                member_rows.append((ru_lc, m_kind, m_ru, m_ru.lower(), m_en, m_en.lower()))

    conn.executemany("INSERT INTO types VALUES (?,?,?,?,?,?)", types_rows)
    conn.executemany("INSERT INTO members VALUES (?,?,?,?,?,?)", member_rows)
    conn.executemany("INSERT INTO method_signatures VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", sig_rows)
    conn.execute("INSERT INTO meta VALUES ('hbk_path', ?)", (str(hbk),))
    conn.execute("INSERT INTO meta VALUES ('platform_version', ?)", (hbk.parent.parent.name,))
    conn.commit()
    conn.close()
    return {"types": len(types_rows), "members": len(member_rows), "method_signatures": len(sig_rows)}


class PlatformApiIndex:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._enum_names: set[str] | None = None
        self._global_enum_names: set[str] | None = None
        self._type_members_cache: dict[str, dict[str, set[str]]] = {}
        self._has_msig_table: bool | None = None
        self._global_sigs_cache: dict[str, list[dict[str, Any]]] | None = None

    @property
    def available(self) -> bool:
        return self.db_path.is_file()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
        return self._conn

    def enum_names(self) -> set[str]:
        if self._enum_names is None:
            if not self.available:
                self._enum_names = set()
            else:
                cur = self._connect().execute("SELECT name_ru_lc, name_en_lc FROM types WHERE kind='enum'")
                s: set[str] = set()
                for ru, en in cur:
                    s.add(ru)
                    if en:
                        s.add(en)
                self._enum_names = s
        return self._enum_names

    def global_enum_names(self) -> set[str]:
        """System enums and system value sets exposed directly as read-only Global Context properties.
        Excludes objects/catalog2/catalog370/* (MetadataObjectEnumeratedProperties, accessed via Метаданные.*)."""
        if self._global_enum_names is None:
            if not self.available:
                self._global_enum_names = set()
            else:
                cur = self._connect().execute(
                    "SELECT name_ru_lc, name_en_lc FROM types WHERE kind='enum' AND source_path NOT LIKE 'objects/catalog2/catalog370/%'"
                )
                s: set[str] = set()
                for ru, en in cur:
                    s.add(ru)
                    if en:
                        s.add(en)
                self._global_enum_names = s
        return self._global_enum_names

    def get_type_members(self, type_name: str, extra_types: list[str] | None = None) -> dict[str, set[str]]:
        key = type_name.lower() + "|" + ",".join(sorted(t.lower() for t in (extra_types or [])))
        if key in self._type_members_cache:
            return self._type_members_cache[key]
        result: dict[str, set[str]] = {"property": set(), "method": set(), "enum_value": set(), "event": set()}
        if not self.available:
            return result
        conn = self._connect()
        all_names = [type_name] + list(extra_types or [])
        resolved_ru: list[str] = []
        for nm in all_names:
            lc = nm.lower()
            row = conn.execute(
                "SELECT name_ru_lc FROM types WHERE name_ru_lc=? OR name_en_lc=? LIMIT 1", (lc, lc)
            ).fetchone()
            if row:
                resolved_ru.append(row[0])
        if resolved_ru:
            placeholders = ",".join("?" for _ in resolved_ru)
            cur = conn.execute(
                f"SELECT member_kind, name_ru_lc, name_en_lc FROM members WHERE type_ru_lc IN ({placeholders})",
                resolved_ru,
            )
            for mk, ru, en in cur:
                if mk in result:
                    result[mk].add(ru)
                    if en:
                        result[mk].add(en)
        self._type_members_cache[key] = result
        return result

    def _has_method_signatures(self) -> bool:
        if self._has_msig_table is None:
            if not self.available:
                self._has_msig_table = False
            else:
                row = self._connect().execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='method_signatures'"
                ).fetchone()
                self._has_msig_table = row is not None
        return self._has_msig_table

    def global_method_signatures(self) -> dict[str, list[dict[str, Any]]]:
        """Cached map of lowercase method name (ru & en) -> signature dicts for Global context + ClientApplicationForm."""
        if self._global_sigs_cache is None:
            cache: dict[str, list[dict[str, Any]]] = {}
            if self._has_method_signatures():
                cur = self._connect().execute(
                    """SELECT owner_ru, name_ru, name_ru_lc, name_en, name_en_lc,
                              syntax, min_args, max_args, params_json, return_types, availability
                       FROM method_signatures
                       WHERE owner_ru_lc IN ('глобальныйконтекст', 'формаклиентскогоприложения')"""
                )
                for r in cur:
                    item = {
                        "owner": r[0],
                        "name_ru": r[1],
                        "name_en": r[3],
                        "syntax": r[5],
                        "min_args": r[6],
                        "max_args": r[7],
                        "params": json.loads(r[8]),
                        "return_types": r[9],
                        "availability": r[10],
                    }
                    cache.setdefault(r[2], []).append(item)
                    if r[4]:
                        cache.setdefault(r[4], []).append(item)
            self._global_sigs_cache = cache
        return self._global_sigs_cache

    def get_method_signatures(self, method_name: str, owner_name: str = "") -> list[dict[str, Any]]:
        if not self._has_method_signatures():
            return []
        conn = self._connect()
        m_lc = method_name.strip().lower()
        o_lc = re.sub(r"\s+", "", owner_name.strip().lower())
        if o_lc:
            # Resolve owner by ru or en name
            row = conn.execute(
                "SELECT name_ru_lc FROM types WHERE name_ru_lc=? OR name_en_lc=? LIMIT 1", (o_lc, o_lc)
            ).fetchone()
            if row:
                o_lc = row[0]
            cur = conn.execute(
                """SELECT owner_ru, name_ru, name_en, syntax, min_args, max_args, params_json, return_types, availability
                   FROM method_signatures
                   WHERE owner_ru_lc=? AND (name_ru_lc=? OR name_en_lc=?)""",
                (o_lc, m_lc, m_lc),
            )
        else:
            cur = conn.execute(
                """SELECT owner_ru, name_ru, name_en, syntax, min_args, max_args, params_json, return_types, availability
                   FROM method_signatures
                   WHERE name_ru_lc=? OR name_en_lc=?
                   ORDER BY CASE owner_ru_lc
                       WHEN 'глобальныйконтекст' THEN 0
                       WHEN 'формаклиентскогоприложения' THEN 1
                       ELSE 2 END, owner_ru
                   LIMIT 20""",
                (m_lc, m_lc),
            )
        out: list[dict[str, Any]] = []
        for r in cur:
            out.append(
                {
                    "owner": r[0],
                    "name_ru": r[1],
                    "name_en": r[2],
                    "syntax": r[3],
                    "min_args": r[4],
                    "max_args": r[5],
                    "params": json.loads(r[6]),
                    "return_types": r[7],
                    "availability": r[8],
                }
            )
        return out

    def lookup(self, query: str, filter_member: str = "") -> dict[str, Any]:
        if not self.available:
            return {"error": "platform_api.db not built yet."}
        conn = self._connect()
        q_raw = query.strip()

        # Support "Type.Method" direct signature lookup
        if "." in q_raw:
            owner_q, meth_q = q_raw.split(".", 1)
            sigs = self.get_method_signatures(meth_q, owner_q)
            if sigs:
                return {"query": query, "kind": "method", "signatures": sigs}

        q = q_raw.lower()
        row = conn.execute(
            "SELECT name_ru, name_en, kind FROM types WHERE name_ru_lc=? OR name_en_lc=? LIMIT 1", (q, q)
        ).fetchone()
        if not row:
            # Check exact method name match (e.g. 'ПоказатьВыборИзСписка', 'ОткрытьФорму')
            sigs = self.get_method_signatures(q_raw)
            if sigs:
                return {"query": query, "kind": "method", "signatures": sigs}
            matches = conn.execute(
                "SELECT name_ru, name_en, kind FROM types WHERE name_ru_lc LIKE ? OR name_en_lc LIKE ? ORDER BY length(name_ru) LIMIT 25",
                (f"%{q}%", f"%{q}%"),
            ).fetchall()
            return {"query": query, "exact": False, "matches": [{"name_ru": r[0], "name_en": r[1], "kind": r[2]} for r in matches]}

        name_ru, name_en, kind = row
        cur = conn.execute(
            "SELECT member_kind, name_ru, name_en FROM members WHERE type_ru_lc=? ORDER BY member_kind, name_ru",
            (name_ru.lower(),),
        )
        flt = filter_member.strip().lower()
        grouped: dict[str, list[str]] = {"properties": [], "methods": [], "enum_values": [], "events": []}
        map_k = {"property": "properties", "method": "methods", "enum_value": "enum_values", "event": "events"}
        matched_methods: list[str] = []
        for mk, m_ru, m_en in cur:
            if flt and flt not in m_ru.lower() and flt not in m_en.lower():
                continue
            label = f"{m_ru} ({m_en})" if m_en else m_ru
            grouped[map_k[mk]].append(label)
            if mk == "method":
                matched_methods.append(m_ru)

        res: dict[str, Any] = {
            "name_ru": name_ru,
            "name_en": name_en,
            "kind": kind,
            **{k: v for k, v in grouped.items() if v},
        }
        # When filtering narrowed down to <= 8 methods, attach their full signatures automatically
        if flt and 0 < len(matched_methods) <= 8:
            method_sigs: list[dict[str, Any]] = []
            for m_ru in matched_methods:
                method_sigs.extend(self.get_method_signatures(m_ru, name_ru))
            if method_sigs:
                res["method_signatures"] = method_sigs
        return res


if __name__ == "__main__":
    db = Path(__file__).parent / "platform_api.db"
    stats = build_platform_api_db(db)
    print("Built platform_api.db:", stats)
    idx = PlatformApiIndex(db)
    for sample in ("ГруппаФормы", "РасширениеГруппыФормыДляОбычнойГруппы", "КнопкаФормы", "ПолеФормы", "РасширениеПоляФормыДляПоляФлажка", "ГруппыИЭлементы"):
        info = idx.lookup(sample)
        print(f"  {sample}: exact={info.get('exact', True)}, kind={info.get('kind')}, props={len(info.get('properties', []))}, vals={len(info.get('enum_values', []))}")
