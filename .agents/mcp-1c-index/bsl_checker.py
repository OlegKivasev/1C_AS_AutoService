"""
Fast pure-Python static validator for 1C:Enterprise BSL modules.
Checks:
  1. Block & preprocessor balance (Процедура/Функция/Если/Цикл/Попытка/#Если/#Область),
     parentheses/brackets balance, unclosed strings.
  2. Duplicate procedure/function names in the same module.
  3. Same-module calls: client/server compilation directive compatibility and argument count.
  4. Cross-module calls (CommonModule.Method): export existence & argument count against
     the indexed extension + base configuration.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from indexer import OneCIndex, parse_bsl_symbols, read_text_smart
from platform_api import (
    FORM_DECORATION_KIND_EXT,
    FORM_FIELD_KIND_EXT,
    FORM_GROUP_KIND_EXT,
    PlatformApiIndex,
)

_PLATFORM_API: PlatformApiIndex | None = None


def _get_platform_api() -> PlatformApiIndex:
    global _PLATFORM_API
    if _PLATFORM_API is None:
        _PLATFORM_API = PlatformApiIndex(Path(__file__).parent / "platform_api.db")
    return _PLATFORM_API


RE_FORM_ELEM_ADD = re.compile(
    r"(?:^|[;\n])\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*"
    r"(?:Элементы\.(?:Добавить|Вставить)\s*\([^;]*?Тип\s*\(\s*\"([^\"]+)\"\s*\)"
    r"|Команды\.Добавить\s*\()",
    re.IGNORECASE,
)
RE_FORM_ELEM_KIND = re.compile(
    r"(?:^|[;\n])\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Вид|Type)\s*=\s*"
    r"(?:ВидПоляФормы|FormFieldType|ВидГруппыФормы|FormGroupType|ВидДекорацииФормы|FormDecorationType)"
    r"\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)",
    re.IGNORECASE,
)
RE_PROP_ASSIGN = re.compile(
    r"(?:^|[;\n])\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=",
)
RE_RHS_ENUM = re.compile(
    r"=\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)(?!\s*\()",
)
RE_ENUM_LIKE_PREFIX = re.compile(
    r"^(?:Вид|Выбор|Отображение|Положение|Группировка|Режим|КодВозврата|ГруппыИЭлементы|Использование|ДопустимыйЗнак|Способ|Направление|ТипКнопки)",
    re.IGNORECASE,
)

# Keywords that are NOT function calls even when followed by '('
BSL_CONTROL_WORDS = {
    "если", "if", "иначеесли", "elsif", "пока", "while", "возврат", "return",
    "новый", "new", "вызватьисключение", "raise", "не", "not", "и", "and",
    "или", "or", "для", "for", "из", "in", "по", "to", "знач", "val",
    "процедура", "procedure", "функция", "function", "асинх", "async",
    "ждать", "await", "выполнить", "execute", "вычислить", "eval",
    "тип", "type", "типзнч", "typeof", "формат", "format", "стршаблон", "strtemplate",
}

# Match module.method( or bare method(
RE_QUAL_CALL = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*\("
)
RE_BARE_CALL = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*\("
)

RE_WORD = re.compile(r"[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*")
RE_PREPROC_IF = re.compile(r"^\s*#(?:Если|If)\b", re.IGNORECASE)
RE_PREPROC_ENDIF = re.compile(r"^\s*#(?:КонецЕсли|EndIf)\b", re.IGNORECASE)
RE_PREPROC_REG = re.compile(r"^\s*#(?:Область|Region)\b", re.IGNORECASE)
RE_PREPROC_ENDREG = re.compile(r"^\s*#(?:КонецОбласти|EndRegion)\b", re.IGNORECASE)


def _strip_comments_and_strings(lines: list[str]) -> tuple[list[str], list[str]]:
    """
    Return (cleaned_lines, string_errors).
    Replaces string literal contents with spaces (preserving quotes as '""')
    and strips '//' comments so regexes never match inside comments or strings.
    Handles BSL multiline strings starting with '|'.
    """
    cleaned: list[str] = []
    errors: list[str] = []
    in_string = False

    for lineno, line in enumerate(lines, start=1):
        out: list[str] = []
        i = 0
        n = len(line)

        if in_string:
            stripped = line.lstrip()
            if stripped.startswith("|"):
                # Valid BSL multiline string continuation
                i = line.index("|") + 1
                out.append(" " * i)
            else:
                # Previous string was never closed and this line does not start with '|'
                errors.append(f"ERROR L{lineno - 1}: Unclosed string literal")
                in_string = False

        while i < n:
            ch = line[i]
            if in_string:
                if ch == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        # Escaped quote inside string
                        out.append("  ")
                        i += 2
                        continue
                    out.append('"')
                    in_string = False
                    i += 1
                    continue
                out.append(" ")
                i += 1
            else:
                if ch == "/" and i + 1 < n and line[i + 1] == "/":
                    break
                if ch == '"':
                    in_string = True
                    out.append('"')
                    i += 1
                    continue
                out.append(ch)
                i += 1

        cleaned.append("".join(out))

    if in_string:
        errors.append(f"ERROR L{len(lines)}: Unclosed string literal at EOF")

    return cleaned, errors


def _parse_param_bounds(params_str: str) -> tuple[int, int]:
    """Return (min_required_args, max_args) from a BSL parameter list string."""
    s = params_str.strip()
    if not s:
        return 0, 0
    # Split on top-level commas (ignore commas inside quotes/parens)
    parts: list[str] = []
    depth = 0
    in_q = False
    buf: list[str] = []
    i = 0
    while i < len(s):
        c = s[i]
        if in_q:
            buf.append(c)
            if c == '"':
                if i + 1 < len(s) and s[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_q = False
        else:
            if c == '"':
                in_q = True
                buf.append(c)
            elif c in "([":
                depth += 1
                buf.append(c)
            elif c in ")]":
                depth = max(0, depth - 1)
                buf.append(c)
            elif c == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(c)
        i += 1
    if buf:
        parts.append("".join(buf).strip())

    parts = [p for p in parts if p]
    max_args = len(parts)
    min_args = sum(1 for p in parts if "=" not in p)
    return min_args, max_args


def _count_call_args(cleaned_text: str, open_paren_pos: int) -> int | None:
    """
    Count arguments in a call starting at open_paren_pos ('(').
    Returns None if parentheses are unbalanced.
    """
    n = len(cleaned_text)
    if open_paren_pos >= n or cleaned_text[open_paren_pos] != "(":
        return None
    depth = 1
    i = open_paren_pos + 1
    has_non_ws = False
    commas = 0
    while i < n and depth > 0:
        c = cleaned_text[i]
        if c == "(":
            depth += 1
            has_non_ws = True
        elif c == ")":
            depth -= 1
            if depth == 0:
                return 0 if (commas == 0 and not has_non_ws) else commas + 1
        elif c == "[":
            depth += 1
            has_non_ws = True
        elif c == "]":
            depth -= 1
        elif c == "," and depth == 1:
            commas += 1
        elif not c.isspace():
            has_non_ws = True
        i += 1
    return None


def _normalize_directive(directives: str) -> str:
    d = directives.lower()
    if "наклиентенасерверебезконтекста" in d or "atclientatservernocontext" in d:
        return "client_server_no_ctx"
    if "наклиентенасервере" in d or "atclientatserver" in d:
        return "client_server"
    if "насерверебезконтекста" in d or "atservernocontext" in d:
        return "server_no_ctx"
    if "насервере" in d or "atserver" in d:
        return "server"
    if "наклиенте" in d or "atclient" in d:
        return "client"
    return "unspecified"


def _is_context_call_allowed(caller_ctx: str, callee_ctx: str) -> bool:
    if caller_ctx == "unspecified" or callee_ctx == "unspecified":
        return True
    if caller_ctx == callee_ctx:
        return True
    if callee_ctx == "client_server_no_ctx":
        return True
    if caller_ctx == "client":
        # Client can call server, server_no_ctx, client_server_no_ctx
        return callee_ctx in ("server", "server_no_ctx", "client_server_no_ctx")
    if caller_ctx == "server":
        # Server can call server_no_ctx, client_server_no_ctx, client_server
        return callee_ctx in ("server_no_ctx", "client_server_no_ctx", "client_server")
    if caller_ctx == "server_no_ctx":
        # ServerNoContext CANNOT call client or server (with form context)
        return callee_ctx == "client_server_no_ctx"
    if caller_ctx == "client_server_no_ctx":
        return callee_ctx == "client_server_no_ctx"
    return True


def _check_block_balance(cleaned_lines: list[str]) -> list[str]:
    errors: list[str] = []
    block_stack: list[tuple[str, int]] = []
    pre_if_stack: list[int] = []
    pre_reg_stack: list[int] = []

    open_to_close = {
        "процедура": "конецпроцедуры",
        "procedure": "конецпроцедуры",
        "функция": "конецфункции",
        "function": "конецфункции",
        "если": "конецесли",
        "if": "конецесли",
        "цикл": "конеццикла",
        "do": "конеццикла",
        "попытка": "конецпопытки",
        "try": "конецпопытки",
    }
    close_norm = {
        "конецпроцедуры": "конецпроцедуры",
        "endprocedure": "конецпроцедуры",
        "конецфункции": "конецфункции",
        "endfunction": "конецфункции",
        "конецесли": "конецесли",
        "endif": "конецесли",
        "конеццикла": "конеццикла",
        "enddo": "конеццикла",
        "конецпопытки": "конецпопытки",
        "endtry": "конецпопытки",
    }

    paren_depth = 0
    bracket_depth = 0

    for lineno, line in enumerate(cleaned_lines, start=1):
        s = line.strip()
        if not s:
            continue

        if s.startswith("#"):
            if RE_PREPROC_IF.match(s):
                pre_if_stack.append(lineno)
            elif RE_PREPROC_ENDIF.match(s):
                if not pre_if_stack:
                    errors.append(f"ERROR L{lineno}: Unexpected #КонецЕсли without #Если")
                else:
                    pre_if_stack.pop()
            elif RE_PREPROC_REG.match(s):
                pre_reg_stack.append(lineno)
            elif RE_PREPROC_ENDREG.match(s):
                if not pre_reg_stack:
                    errors.append(f"ERROR L{lineno}: Unexpected #КонецОбласти without #Область")
                else:
                    pre_reg_stack.pop()
            continue

        if s.startswith("&"):
            continue

        for ch in s:
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth -= 1
                if paren_depth < 0:
                    errors.append(f"ERROR L{lineno}: Unexpected ')'")
                    paren_depth = 0
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth -= 1
                if bracket_depth < 0:
                    errors.append(f"ERROR L{lineno}: Unexpected ']'")
                    bracket_depth = 0

        # Skip keywords after '.' (e.g. Объект.Если or Структура.Функция)
        for m in RE_WORD.finditer(line):
            pos = m.start()
            if pos > 0 and line[pos - 1] == ".":
                continue
            w = m.group(0).lower()
            if w in open_to_close:
                # Avoid counting 'Цикл' inside 'КонецЦикла' (already separate token)
                # Avoid counting 'Функция'/'Процедура' if not at statement start? Actually in BSL they only start declarations.
                block_stack.append((open_to_close[w], lineno))
            elif w in close_norm:
                expected = close_norm[w]
                if not block_stack:
                    errors.append(f"ERROR L{lineno}: Unexpected {m.group(0)} with no open block")
                elif block_stack[-1][0] != expected:
                    top_exp, top_line = block_stack[-1]
                    errors.append(
                        f"ERROR L{lineno}: Found {m.group(0)}, expected {top_exp} (opened at L{top_line})"
                    )
                    # Try to recover if matching opener is lower on stack
                    for k in range(len(block_stack) - 2, -1, -1):
                        if block_stack[k][0] == expected:
                            del block_stack[k:]
                            break
                else:
                    block_stack.pop()

    for exp, ln in block_stack:
        errors.append(f"ERROR L{ln}: Unclosed block (missing {exp})")
    for ln in pre_if_stack:
        errors.append(f"ERROR L{ln}: Unclosed #Если (missing #КонецЕсли)")
    for ln in pre_reg_stack:
        errors.append(f"ERROR L{ln}: Unclosed #Область (missing #КонецОбласти)")
    if paren_depth > 0:
        errors.append(f"ERROR EOF: {paren_depth} unclosed '('")
    if bracket_depth > 0:
        errors.append(f"ERROR EOF: {bracket_depth} unclosed '['")

    return errors


def check_bsl_file(idx: OneCIndex, file_query: str, scope: str = "ext") -> str:
    """Run static BSL checks on a single module and return a compact report."""
    if scope == "ext":
        idx.ensure_ext_fresh()

    path = idx.resolve_file(file_query, scope=scope, ext_filter=".bsl")
    if path is None:
        return f"ERROR: BSL file not found for {file_query!r} in scope {scope!r}"

    root = idx.root_for_scope(scope)
    rel = path.relative_to(root).as_posix()
    text = read_text_smart(path)
    raw_lines = text.splitlines()

    cleaned_lines, errors = _strip_comments_and_strings(raw_lines)
    errors.extend(_check_block_balance(cleaned_lines))
    warnings: list[str] = []

    syms = parse_bsl_symbols(text)

    # Map local procedures + detect duplicates
    local_procs: dict[str, dict[str, Any]] = {}
    for s in syms:
        key = s["name"].lower()
        if key in local_procs:
            errors.append(
                f"ERROR L{s['header_line']}: Duplicate procedure/function '{s['name']}' "
                f"(already defined at L{local_procs[key]['header_line']})"
            )
        else:
            local_procs[key] = s

    # Load known CommonModule names from index (ext + base) for cross-module validation
    cm_rows = idx.conn.execute(
        "SELECT DISTINCT object_name FROM files WHERE object_type = 'CommonModules' AND ext = '.bsl'"
    ).fetchall()
    known_common_modules: dict[str, str] = {r["object_name"].lower(): r["object_name"] for r in cm_rows}
    cm_exports_cache: dict[str, dict[str, tuple[int, int, str]]] = {}

    def get_cm_exports(mod_lower: str) -> dict[str, tuple[int, int, str]]:
        if mod_lower not in cm_exports_cache:
            mod_real = known_common_modules[mod_lower]
            rows = idx.conn.execute(
                """SELECT name, name_lower, params, is_export, scope
                   FROM symbols
                   WHERE object_ref LIKE ?""",
                (f"CommonModules.{mod_real}.%",),
            ).fetchall()
            exp_map: dict[str, tuple[int, int, str]] = {}
            for r in rows:
                if r["is_export"]:
                    mn, mx = _parse_param_bounds(r["params"])
                    exp_map[r["name_lower"]] = (mn, mx, r["name"])
            cm_exports_cache[mod_lower] = exp_map
        return cm_exports_cache[mod_lower]

    # Check calls inside each procedure
    calls_checked = 0
    for s in syms:
        caller_name = s["name"]
        caller_ctx = _normalize_directive(s["directives"])
        # Body lines (skip header line itself)
        start_idx = s["header_line"]  # 1-based -> next line is index header_line
        end_idx = min(len(cleaned_lines), s["end_line"])
        body_lines = cleaned_lines[start_idx:end_idx]
        body_text = "\n".join(body_lines)

        # Build line offset table for fast line-number lookup
        offsets: list[int] = []
        pos = 0
        for bl in body_lines:
            offsets.append(pos)
            pos += len(bl) + 1

        def offset_to_line(off: int) -> int:
            # Binary search
            lo, hi = 0, len(offsets) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                if offsets[mid] <= off:
                    lo = mid + 1
                else:
                    hi = mid - 1
            return start_idx + hi + 1

        # 1) Cross-module calls: CommonModule.Method(...)
        for m in RE_QUAL_CALL.finditer(body_text):
            mod_name = m.group(1)
            meth_name = m.group(2)
            mod_low = mod_name.lower()
            if mod_low not in known_common_modules:
                continue
            calls_checked += 1
            lineno = offset_to_line(m.start())
            exports = get_cm_exports(mod_low)
            meth_low = meth_name.lower()
            if meth_low not in exports:
                errors.append(
                    f"ERROR L{lineno} [{caller_name}]: {mod_name}.{meth_name}() — export method not found in CommonModules.{known_common_modules[mod_low]}"
                )
            else:
                mn, mx, real_name = exports[meth_low]
                open_p = m.end() - 1
                argc = _count_call_args(body_text, open_p)
                if argc is not None and (argc < mn or argc > mx):
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: {mod_name}.{real_name}() called with {argc} args, expected {mn}..{mx}"
                    )

        # 2) Same-module bare calls: Method(...)
        for m in RE_BARE_CALL.finditer(body_text):
            callee_name = m.group(1)
            callee_low = callee_name.lower()
            if callee_low in BSL_CONTROL_WORDS or callee_low not in local_procs:
                continue
            calls_checked += 1
            lineno = offset_to_line(m.start())
            target = local_procs[callee_low]
            callee_ctx = _normalize_directive(target["directives"])

            if not _is_context_call_allowed(caller_ctx, callee_ctx):
                errors.append(
                    f"ERROR L{lineno} [{caller_name}]: context {s['directives']} cannot call {target['directives']} '{target['name']}'"
                )

            mn, mx = _parse_param_bounds(target["params"])
            open_p = m.end() - 1
            argc = _count_call_args(body_text, open_p)
            if argc is not None and (argc < mn or argc > mx):
                errors.append(
                    f"ERROR L{lineno} [{caller_name}]: '{target['name']}' called with {argc} args, expected {mn}..{mx}"
                )

        # 3) Platform API validation (form element properties & system enums)
        papi = _get_platform_api()
        if papi.available:
            raw_body_text = "\n".join(raw_lines[start_idx:end_idx])
            var_types: dict[str, str] = {}
            var_kinds: dict[str, list[str]] = {}

            for m in RE_FORM_ELEM_ADD.finditer(raw_body_text):
                vname = m.group(1).lower()
                tname = m.group(2)
                if tname:
                    var_types[vname] = tname
                else:
                    var_types[vname] = "КомандаФормы"

            for m in RE_FORM_ELEM_KIND.finditer(body_text):
                vname = m.group(1).lower()
                kind_val = m.group(2).lower()
                vtype = var_types.get(vname, "").lower()
                if vtype in ("полеформы", "formfield") and kind_val in FORM_FIELD_KIND_EXT:
                    var_kinds[vname] = FORM_FIELD_KIND_EXT[kind_val]
                elif vtype in ("группаформы", "formgroup") and kind_val in FORM_GROUP_KIND_EXT:
                    var_kinds[vname] = FORM_GROUP_KIND_EXT[kind_val]
                elif vtype in ("декорацияформы", "formdecoration") and kind_val in FORM_DECORATION_KIND_EXT:
                    var_kinds[vname] = FORM_DECORATION_KIND_EXT[kind_val]

            for m in RE_PROP_ASSIGN.finditer(body_text):
                vname = m.group(1).lower()
                prop = m.group(2)
                if vname not in var_types:
                    continue
                base_type = var_types[vname]
                exts = var_kinds.get(vname, [])
                # If kind wasn't explicitly set for a form group/field/decoration, allow base + all extensions
                if not exts and base_type.lower() in ("группаформы", "formgroup"):
                    exts = ["РасширениеГруппыФормыДляОбычнойГруппы", "РасширениеГруппыФормыДляСтраниц", "РасширениеГруппыФормыДляСтраницы", "РасширениеГруппыФормыДляКоманднойПанели", "РасширениеГруппыФормыДляПодменю", "РасширениеГруппыФормыДляГруппыКнопок", "РасширениеГруппыФормыДляГруппыКолонок"]
                elif not exts and base_type.lower() in ("полеформы", "formfield"):
                    exts = ["РасширениеПоляФормыДляПоляВвода", "РасширениеПоляФормыДляПоляФлажка", "РасширениеПоляФормыДляПоляНадписи"]
                elif not exts and base_type.lower() in ("декорацияформы", "formdecoration"):
                    exts = ["РасширениеДекорацииФормыДляНадписи", "РасширениеДекорацииФормыДляКартинки"]
                members = papi.get_type_members(base_type, exts)
                if members["property"] and prop.lower() not in members["property"]:
                    lineno = offset_to_line(m.start())
                    ext_info = f" ({', '.join(exts)})" if exts and len(exts) == 1 else ""
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: '{m.group(1)}.{prop}' — property '{prop}' does not exist on {base_type}{ext_info}"
                    )

            # Check system enums on RHS (EnumName.ValueName)
            known_enums = papi.enum_names()
            local_assigned = {
                m_a.group(1).lower()
                for m_a in re.finditer(r"(?:^|[;\n])\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=", body_text)
            }
            param_names = {
                p.strip().split("=")[0].strip().split()[-1].lower()
                for p in (s["params"] or "").split(",")
                if p.strip()
            }
            for m in RE_RHS_ENUM.finditer(body_text):
                enum_name = m.group(1)
                val_name = m.group(2)
                enum_lc = enum_name.lower()
                if enum_lc in known_enums:
                    vals = papi.get_type_members(enum_name)["enum_value"]
                    if vals and val_name.lower() not in vals:
                        lineno = offset_to_line(m.start())
                        errors.append(
                            f"ERROR L{lineno} [{caller_name}]: '{enum_name}.{val_name}' — value '{val_name}' not found in system enum {enum_name}"
                        )
                elif (
                    RE_ENUM_LIKE_PREFIX.match(enum_name)
                    and enum_lc not in local_assigned
                    and enum_lc not in param_names
                    and enum_lc not in known_common_modules
                ):
                    lineno = offset_to_line(m.start())
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: '{enum_name}.{val_name}' — unknown system enum '{enum_name}'"
                    )

    header = f"# check_bsl: {rel} ({scope}) | {len(errors)} errors, {len(warnings)} warnings ({len(syms)} procs, {calls_checked} calls checked)"
    if not errors and not warnings:
        return header + "\nOK"
    out_lines = [header] + errors[:60] + warnings[:30]
    if len(errors) > 60:
        out_lines.append(f"... +{len(errors) - 60} more errors")
    return "\n".join(out_lines)
