"""
Zero-dependency 1C:Enterprise Syntax Assistant (.hbk) parser and SQLite API index.
Parses shcntx_ru.hbk from the installed 1C platform into platform_api.db so
check_bsl and MCP tools can validate platform types, properties, methods,
form-control kind extensions, and system enums offline in milliseconds.
"""

from __future__ import annotations

import io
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
        """
    )

    types_rows: list[tuple[str, str, str, str, str, str]] = []
    member_rows: list[tuple[str, str, str, str, str, str]] = []
    seen_types: set[str] = set()

    for entry in zf.namelist():
        if not entry.endswith(".html"):
            continue
        # Only top-level object/enum pages (skip /properties/, /methods/, /events/, /ctors/, catalog*.html)
        parts = entry.split("/")
        if any(p in ("properties", "methods", "events", "ctors", "operators") for p in parts):
            continue
        base = parts[-1]
        if base.startswith("catalog") or base.startswith("__"):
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
    conn.execute("INSERT INTO meta VALUES ('hbk_path', ?)", (str(hbk),))
    conn.execute("INSERT INTO meta VALUES ('platform_version', ?)", (hbk.parent.parent.name,))
    conn.commit()
    conn.close()
    return {"types": len(types_rows), "members": len(member_rows)}


class PlatformApiIndex:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._enum_names: set[str] | None = None
        self._type_members_cache: dict[str, dict[str, set[str]]] = {}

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

    def lookup(self, query: str, filter_member: str = "") -> dict[str, Any]:
        if not self.available:
            return {"error": "platform_api.db not built yet."}
        conn = self._connect()
        q = query.strip().lower()
        row = conn.execute(
            "SELECT name_ru, name_en, kind FROM types WHERE name_ru_lc=? OR name_en_lc=? LIMIT 1", (q, q)
        ).fetchone()
        if not row:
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
        for mk, m_ru, m_en in cur:
            if flt and flt not in m_ru.lower() and flt not in m_en.lower():
                continue
            label = f"{m_ru} ({m_en})" if m_en else m_ru
            grouped[map_k[mk]].append(label)
        return {
            "name_ru": name_ru,
            "name_en": name_en,
            "kind": kind,
            **{k: v for k, v in grouped.items() if v},
        }


if __name__ == "__main__":
    db = Path(__file__).parent / "platform_api.db"
    stats = build_platform_api_db(db)
    print("Built platform_api.db:", stats)
    idx = PlatformApiIndex(db)
    for sample in ("ГруппаФормы", "РасширениеГруппыФормыДляОбычнойГруппы", "КнопкаФормы", "ПолеФормы", "РасширениеПоляФормыДляПоляФлажка", "ГруппыИЭлементы"):
        info = idx.lookup(sample)
        print(f"  {sample}: exact={info.get('exact', True)}, kind={info.get('kind')}, props={len(info.get('properties', []))}, vals={len(info.get('enum_values', []))}")
