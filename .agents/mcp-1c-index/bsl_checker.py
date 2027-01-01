"""
Fast pure-Python static validator for 1C:Enterprise BSL modules.
Checks:
  1. Block & preprocessor balance (Процедура/Функция/Если/Цикл/Попытка/#Если/#Область),
     parentheses/brackets balance, unclosed strings.
  2. Duplicate procedure/function names in the same module.
  3. Same-module calls: client/server compilation directive compatibility and argument count.
  4. Cross-module calls (CommonModule.Method): export existence & argument count against
     the indexed extension + base configuration.
  5. Client<->Server serialization safety: by-ref parameter reassignment without 'Знач'
     and returning server-only types (ValueTable, Query, Object, etc.) to thin client.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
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
    r"(?:(?<![А-Яа-яЁёA-Za-z0-9_.])(?:Элементы|Items)\.(?:Добавить|Вставить|Add|Insert)\s*\([^;]*?Тип\s*\(\s*\"([^\"]+)\"\s*\)"
    r"|(?<![А-Яа-яЁёA-Za-z0-9_.])(?:Команды|Commands)\.(?:Добавить|Найти|Add|Find)\s*\()",
    re.IGNORECASE,
)
RE_FORM_CMD_VAR = re.compile(
    r"(?:"
    r"(?:^|[;\n]|\b(?:Тогда|Иначе|Then|Else)\b)\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*"
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])(?:Команды|Commands)"
    r"(?:\.(?:Добавить|Найти|Add|Find)\s*\(|\s*\[|\.(?!(?:Количество|Count|Удалить|Delete)\s*\()[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*(?!\s*\())"
    r"|\b(?:Для\s+Каждого|For\s+Each)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s+(?:Из|In)\s+(?<![А-Яа-яЁёA-Za-z0-9_.])(?:Команды|Commands)\b"
    r")",
    re.IGNORECASE,
)
RE_CLIENT_DIRECT_CMD_PROP_ASSIGN = re.compile(
    r"(?:^|[;\n]|\b(?:Тогда|Иначе|Then|Else)\b)\s*"
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])(?:Команды|Commands)"
    r"(?:\.(?:Найти|Find|Добавить|Add)\s*\([^)\n]*\)|\s*\[[^\]\n]*\]|\.[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)"
    r"\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=(?!=)",
    re.IGNORECASE,
)
RE_CLIENT_SERVER_ONLY_FORM_COLLECTION_CALL = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])"
    r"(?:(Команды|Commands)\.(Добавить|Удалить|Add|Delete)"
    r"|(Элементы|Items)\.(Добавить|Вставить|Удалить|Переместить|Add|Insert|Delete|Move))\s*\(",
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
RE_ANY_ENUM_ACCESS = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)(?!\s*\()",
)
RE_ENUM_LIKE_PREFIX = re.compile(
    r"^(?:Вид|Выбор|Отображение|Положение|Группировка|Режим|КодВозврата|ГруппыИЭлементы|Использование|ДопустимыйЗнак|Способ|Направление|ТипКнопки)",
    re.IGNORECASE,
)
RE_LOCAL_ASSIGN = re.compile(
    r"(?:^|[;\n]|\b(?:Тогда|Иначе|Then|Else)\b)\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)
RE_FOR_EACH_VAR = re.compile(
    r"\b(?:Для\s+Каждого|For\s+Each)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s+(?:Из|In)\b",
    re.IGNORECASE,
)
RE_FOR_VAR = re.compile(
    r"\b(?:Для|For)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)
RE_VAR_DECL = re.compile(
    r"(?:^|[;\n])\s*(?:Перем|Var)\s+([^;\n]+)",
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

RE_STMT_ASSIGN = re.compile(
    r"(?:^|[;\n])\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=(?!=)([^\n;]*)"
)
RE_RETURN_STMT = re.compile(
    r"(?:^|[;\n])\s*(?:Возврат|Return)\s+([^\n;]+)",
    re.IGNORECASE,
)
RE_SERVER_ONLY_EXPR = re.compile(
    r"(?:"
    r"\b(?:Новый|New)\s+(?:ТаблицаЗначений|ValueTable|ДеревоЗначений|ValueTree|Запрос|Query|"
    r"МенеджерВременныхТаблиц|TempTablesManager|БлокировкаДанных|DataLock)\b(?![.\[])"
    r"|\.(?:Выгрузить|Unload|Выбрать|Select|Выполнить|Execute|ВыполнитьПакет|ExecuteBatch|"
    r"ПолучитьОбъект|GetObject|СоздатьЭлемент|CreateItem|СоздатьДокумент|CreateDocument|"
    r"СоздатьНаборЗаписей|CreateRecordSet|СоздатьМенеджерЗаписи|CreateRecordManager)\s*\([^()]*\)\s*$"
    r"|\b(?:РеквизитФормыВЗначение|FormAttributeToValue)\s*\([^()]*\)\s*$"
    r")",
    re.IGNORECASE,
)
RE_SAFE_LITERAL_RHS = re.compile(
    r"^\s*(?:Истина|Ложь|True|False|Неопределено|Undefined|Null|\"[^\"]*\"|-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)
RE_STRING_FUNC_CALL = re.compile(
    r"^\s*(?:СтрШаблон|StrTemplate|НСтр|NStr|Формат|Format|Строка|String|"
    r"СокрЛП|TrimAll|СокрЛ|TrimL|СокрП|TrimR|ВРег|Upper|НРег|Lower|"
    r"Лев|Left|Прав|Right|Сред|Mid|СтрЗаменить|StrReplace|СтрСоединить|StrConcat)\s*\(",
    re.IGNORECASE,
)
RE_NEW_TYPE_EXPR = re.compile(
    r"^\s*(?:Новый|New)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\b",
    re.IGNORECASE,
)
RE_NUM_LITERAL = re.compile(r"^\s*-?\d+(?:\.\d+)?\s*$")
RE_BOOL_LITERAL = re.compile(r"^\s*(?:Истина|Ложь|True|False)\s*$", re.IGNORECASE)
RE_STR_LITERAL = re.compile(r'^\s*"[^"]*"(?:\s*\+\s*"[^"]*")*\s*$')


def _split_call_args(cleaned_text: str, open_paren_pos: int) -> list[str] | None:
    """Split top-level call arguments starting at open_paren_pos ('('). Returns None if unbalanced."""
    n = len(cleaned_text)
    if open_paren_pos >= n or cleaned_text[open_paren_pos] != "(":
        return None
    depth = 1
    i = open_paren_pos + 1
    buf: list[str] = []
    args: list[str] = []
    has_any = False
    while i < n and depth > 0:
        c = cleaned_text[i]
        if c == "(":
            depth += 1
            buf.append(c)
            has_any = True
        elif c == ")":
            depth -= 1
            if depth == 0:
                if has_any or args:
                    args.append("".join(buf).strip())
                return args
            buf.append(c)
        elif c == "[":
            depth += 1
            buf.append(c)
            has_any = True
        elif c == "]":
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 1:
            args.append("".join(buf).strip())
            buf = []
            has_any = True
        else:
            if not c.isspace():
                has_any = True
            buf.append(c)
        i += 1
    return None


def _infer_arg_type(arg_expr: str) -> str:
    """Return obvious BSL type name for literals/constructors/string functions, or '' if unknown."""
    s = arg_expr.strip()
    if not s:
        return ""
    if RE_STR_LITERAL.match(s) or RE_STRING_FUNC_CALL.match(s):
        return "Строка"
    if RE_BOOL_LITERAL.match(s):
        return "Булево"
    if RE_NUM_LITERAL.match(s):
        return "Число"
    m_new = RE_NEW_TYPE_EXPR.match(s)
    if m_new:
        return m_new.group(1)
    return ""


def _type_matches_allowed(inferred: str, allowed_types: list[str]) -> bool:
    if not inferred or not allowed_types:
        return True
    inf_lc = inferred.lower()
    # Normalize common English->Russian equivalents
    en_to_ru = {
        "string": "строка",
        "boolean": "булево",
        "number": "число",
        "array": "массив",
        "structure": "структура",
        "valuelist": "списокзначений",
        "valuetable": "таблицазначений",
        "callbackdescription": "описаниеоповещения",
    }
    inf_lc = en_to_ru.get(inf_lc, inf_lc)
    for t in allowed_types:
        t_lc = t.lower()
        if "произвольный" in t_lc or "arbitrary" in t_lc or "любой" in t_lc:
            return True
        if inf_lc == t_lc or inf_lc in t_lc:
            return True
    return False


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


def _parse_param_specs(params_str: str) -> list[tuple[str, bool, bool]]:
    """Return list of (param_name, is_val, has_default) from a BSL parameter list."""
    s = (params_str or "").strip()
    if not s:
        return []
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

    specs: list[tuple[str, bool, bool]] = []
    for raw in parts:
        if not raw:
            continue
        has_default = "=" in raw
        head = raw.split("=", 1)[0].strip()
        tokens = head.split()
        if not tokens:
            continue
        is_val = tokens[0].lower() in ("знач", "val")
        pname = tokens[-1]
        specs.append((pname, is_val, has_default))
    return specs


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
    bsl_reserved_var_kw = frozenset({
        "знач", "val", "если", "if", "тогда", "then", "иначе", "else",
        "иначеесли", "elsif", "конецесли", "endif", "цикл", "do", "конеццикла", "enddo",
        "для", "for", "каждого", "each", "из", "in", "по", "to", "пока", "while",
        "возврат", "return", "перем", "var", "экспорт", "export",
        "процедура", "procedure", "функция", "function",
        "конецпроцедуры", "endprocedure", "конецфункции", "endfunction",
        "попытка", "try", "исключение", "except", "конецпопытки", "endtry",
        "новый", "new", "истина", "true", "ложь", "false", "неопределено", "undefined",
        "прервать", "break", "продолжить", "continue", "вызватьисключение", "raise",
    })
    re_ident_assign = re.compile(r"^([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=")
    re_var_decl = re.compile(r"^(?:перем|var)\s+([^;]+)", re.IGNORECASE)
    re_for_each = re.compile(
        r"^(?:для|for)\s+(?:каждого|each)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s+(?:из|in)\b",
        re.IGNORECASE,
    )
    re_for_counter = re.compile(
        r"^(?:для|for)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=",
        re.IGNORECASE,
    )
    re_proc_params = re.compile(
        r"^(?:(?:асинх|async)\s+)?(?:процедура|функция|procedure|function)\s+"
        r"[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*\s*\(([^)]*)\)",
        re.IGNORECASE,
    )
    re_val_prefix = re.compile(r"^(?:знач|val)\s+", re.IGNORECASE)
    re_export_suffix = re.compile(r"\s+(?:экспорт|export)$", re.IGNORECASE)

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

        m_res = re_ident_assign.match(s)
        if m_res and m_res.group(1).lower() in bsl_reserved_var_kw:
            errors.append(
                f"ERROR L{lineno}: Reserved BSL keyword '{m_res.group(1)}' cannot be used as a variable name in assignment"
            )
        else:
            m_var = re_var_decl.match(s)
            if m_var:
                for raw_v in m_var.group(1).split(","):
                    v_name = re_export_suffix.sub("", raw_v.strip()).strip()
                    if v_name and v_name.lower() in bsl_reserved_var_kw:
                        errors.append(
                            f"ERROR L{lineno}: Reserved BSL keyword '{v_name}' cannot be declared with Перем/Var"
                        )
            else:
                m_fe = re_for_each.match(s) or re_for_counter.match(s)
                if m_fe and m_fe.group(1).lower() in bsl_reserved_var_kw:
                    errors.append(
                        f"ERROR L{lineno}: Reserved BSL keyword '{m_fe.group(1)}' cannot be used as a loop variable"
                    )
                else:
                    m_pp = re_proc_params.match(s)
                    if m_pp and m_pp.group(1).strip():
                        for raw_p in m_pp.group(1).split(","):
                            p_head = raw_p.split("=", 1)[0].strip()
                            p_name = re_val_prefix.sub("", p_head).strip()
                            if p_name and p_name.lower() in bsl_reserved_var_kw:
                                errors.append(
                                    f"ERROR L{lineno}: Reserved BSL keyword '{p_name}' cannot be used as a parameter name"
                                )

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


RE_QUERY_SELECT = re.compile(r"\b(?:ВЫБРАТЬ|SELECT)\b", re.IGNORECASE)
RE_QUERY_FROM = re.compile(r"\b(?:ИЗ|FROM)\b", re.IGNORECASE)
RE_QUERY_PRES_ALIAS = re.compile(
    r"\b(?:ПРЕДСТАВЛЕНИЕ|PRESENTATION)\s*\([^()]*\)\s+(?:КАК|AS)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)",
    re.IGNORECASE,
)
RE_QUERY_PRES_CALL = re.compile(r"\b(?:ПРЕДСТАВЛЕНИЕ|PRESENTATION)\s*\(", re.IGNORECASE)
RE_QUERY_ORDER_BY = re.compile(r"\b(?:УПОРЯДОЧИТЬ\s+ПО|ORDER\s+BY)\b", re.IGNORECASE)
RE_QUERY_CLAUSE_END = re.compile(
    r"\b(?:АВТОУПОРЯДОЧИВАНИЕ|AUTOORDER|ИТОГИ|TOTALS|ДЛЯ\s+ИЗМЕНЕНИЯ|FOR\s+UPDATE|ИНДЕКСИРОВАТЬ\s+ПО|INDEX\s+BY)\b",
    re.IGNORECASE,
)
RE_QUERY_FORBIDDEN_PRES_CLAUSE = re.compile(
    r"\b(?:ГДЕ|WHERE|СГРУППИРОВАТЬ\s+ПО|GROUP\s+BY|ИМЕЮЩИЕ|HAVING|ИНДЕКСИРОВАТЬ\s+ПО|INDEX\s+BY)\b",
    re.IGNORECASE,
)
RE_QUERY_PUT_TT = re.compile(
    r"\b(?:ПОМЕСТИТЬ|INTO)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)",
    re.IGNORECASE,
)
RE_QUERY_DROP_TT = re.compile(
    r"\b(?:УНИЧТОЖИТЬ|DROP)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)",
    re.IGNORECASE,
)
RE_QUERY_ALIAS = re.compile(
    r"\b(?:КАК|AS)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\b",
    re.IGNORECASE,
)
RE_QUERY_SELECT_ALLOWED = re.compile(
    r"\b(?:ВЫБРАТЬ|SELECT)\s+(?:РАЗРЕШЕННЫЕ|ALLOWED)\b",
    re.IGNORECASE,
)
# 1C Query Language reserved keywords that cannot be used as table or field aliases after КАК/AS
# (causes runtime parse error: "Ожидается имя ... КАК <<?>>В")
QUERY_RESERVED_ALIAS_KW = frozenset({
    "в", "in", "и", "and", "или", "or", "не", "not",
    "между", "between", "подобно", "like", "есть", "is",
    "null", "истина", "true", "ложь", "false", "неопределено", "undefined",
    "выбрать", "select", "из", "from", "где", "where", "как", "as", "по", "on",
    "сгруппировать", "group", "имеющие", "having", "упорядочить", "order",
    "объединить", "union", "поместить", "into",
    "уничтожить", "drop", "индексировать", "index",
    "выбор", "case", "когда", "when", "тогда", "then", "иначе", "else", "конец", "end",
    "соединение", "join", "левое", "left", "правое", "right",
    "внутреннее", "inner", "полное", "full", "внешнее", "outer",
    "первые", "top", "различные", "distinct", "разрешенные", "allowed",
    "все", "all", "возр", "asc", "убыв", "desc",
    "автоупорядочивание", "autoorder", "для", "for",
    "общие", "overall", "только", "only", "иерархия", "hierarchy", "иерархии",
    "периодами", "periods", "значение", "value", "тип", "type",
    "выразить", "cast", "естьnull", "isnull", "спецсимвол", "escape",
})


def _extract_bsl_string_literals(raw_lines: list[str]) -> list[tuple[int, str]]:
    """Extract BSL string literals (including multiline '|' strings) as (start_line, content)."""
    literals: list[tuple[int, str]] = []
    in_str = False
    start_line = 0
    buf: list[str] = []

    for lineno, line in enumerate(raw_lines, start=1):
        i = 0
        n = len(line)
        if in_str:
            # Multiline string continuation starts after optional whitespace + '|'
            stripped = line.lstrip()
            if stripped.startswith("|"):
                i = line.index("|") + 1
                buf.append("\n")
            else:
                # Broken multiline literal (already caught by _strip_comments_and_strings)
                in_str = False
                buf.clear()
                continue

        while i < n:
            ch = line[i]
            if not in_str:
                if ch == "/" and i + 1 < n and line[i + 1] == "/":
                    break
                if ch == '"':
                    in_str = True
                    start_line = lineno
                    buf = []
                i += 1
            else:
                if ch == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        buf.append('"')
                        i += 2
                    else:
                        in_str = False
                        literals.append((start_line, "".join(buf)))
                        buf = []
                        i += 1
                else:
                    buf.append(ch)
                    i += 1

    return literals


def _strip_sql_comments_and_strings(sql: str) -> str:
    """Replace SQL string literals and // comments with spaces while preserving newlines."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_q = False
    while i < n:
        ch = sql[i]
        if in_q:
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append("  ")
                    i += 2
                else:
                    in_q = False
                    out.append(" ")
                    i += 1
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
        else:
            if ch == "/" and i + 1 < n and sql[i + 1] == "/":
                while i < n and sql[i] != "\n":
                    out.append(" ")
                    i += 1
            elif ch == '"':
                in_q = True
                out.append(" ")
                i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


_MD_QUERY_PREFIX_MAP = {
    "документ": ("Documents", "document"),
    "document": ("Documents", "document"),
    "справочник": ("Catalogs", "catalog"),
    "catalog": ("Catalogs", "catalog"),
    "регистрсведений": ("InformationRegisters", "inforeg"),
    "informationregister": ("InformationRegisters", "inforeg"),
    "планвидовхарактеристик": ("ChartsOfCharacteristicTypes", "coct"),
    "chartofcharacteristictypes": ("ChartsOfCharacteristicTypes", "coct"),
    "плансчетов": ("ChartsOfAccounts", "coa"),
    "chartofaccounts": ("ChartsOfAccounts", "coa"),
}

_MD_STD_FIELDS: dict[str, frozenset[str]] = {
    "document": frozenset({
        "ссылка", "ref", "версияданных", "dataversion", "пометкаудаления", "deletionmark",
        "номер", "number", "дата", "date", "проведен", "posted",
        "моментвремени", "pointintime", "представление", "presentation",
    }),
    "catalog": frozenset({
        "ссылка", "ref", "версияданных", "dataversion", "пометкаудаления", "deletionmark",
        "код", "code", "наименование", "description", "предопределенный", "predefined",
        "имяпредопределенныхданных", "predefineddataname", "представление", "presentation",
    }),
    "inforeg": frozenset({
        "период", "period", "регистратор", "recorder", "номерстроки", "linenumber",
        "активность", "active",
    }),
    "coct": frozenset({
        "ссылка", "ref", "версияданных", "dataversion", "пометкаудаления", "deletionmark",
        "код", "code", "наименование", "description",
        "типзначения", "valuetype", "предопределенный", "predefined",
        "имяпредопределенныхданных", "predefineddataname", "представление", "presentation",
    }),
    "coa": frozenset({
        "ссылка", "ref", "версияданных", "dataversion", "пометкаудаления", "deletionmark",
        "код", "code", "наименование", "description", "родитель", "parent", "порядок", "order",
        "вид", "type", "забалансовый", "offbalance", "предопределенный", "predefined",
        "имяпредопределенныхданных", "predefineddataname", "представление", "presentation",
    }),
    "tabular": frozenset({
        "ссылка", "ref", "номерстроки", "linenumber",
    }),
}

_MD_INFOREG_VIRTUAL = frozenset({
    "срезпоследних", "slicelast", "срезпервых", "slicefirst",
})

# Cache for parsed metadata fields: (folder, obj_name_lower) -> (mtime_sig, obj_fields, ts_fields, obj_unlimited, ts_unlimited, obj_for_item_only)
_MD_FIELDS_CACHE: dict[
    tuple[str, str],
    tuple[tuple[float, float], set[str], dict[str, set[str]], set[str], dict[str, set[str]], set[str]],
] = {}


def _local_xml_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _is_unlimited_string_props(props_elem: ET.Element) -> bool:
    """Return True if a metadata field's <Properties> defines an unlimited-length string (xs:string with Length=0)."""
    for prop in props_elem:
        if _local_xml_tag(prop.tag) != "Type":
            continue
        has_string = False
        is_zero_len = False
        for ch in prop:
            ctag = _local_xml_tag(ch.tag)
            if ctag == "Type" and ch.text and ch.text.strip() == "xs:string":
                has_string = True
            elif ctag == "StringQualifiers":
                for sq in ch:
                    if _local_xml_tag(sq.tag) == "Length" and sq.text and sq.text.strip() == "0":
                        is_zero_len = True
        if has_string and is_zero_len:
            return True
    return False


def _parse_md_fields_from_xml(
    xml_path: Path,
    obj_fields: set[str],
    ts_fields: dict[str, set[str]],
    obj_unlimited: set[str] | None = None,
    ts_unlimited: dict[str, set[str]] | None = None,
    kind: str = "",
    obj_for_item_only: set[str] | None = None,
) -> None:
    try:
        tree = ET.parse(xml_path)
    except Exception:
        return
    root = tree.getroot()
    if len(root) == 0:
        return
    obj_elem = root[0]
    props_elem = None
    child_objs = None
    for ch in obj_elem:
        tag = _local_xml_tag(ch.tag)
        if tag == "Properties":
            props_elem = ch
        elif tag == "ChildObjects":
            child_objs = ch
    if props_elem is not None and kind in ("catalog", "coct"):
        hierarchical = None
        hierarchy_type = None
        has_owners = False
        for prop in props_elem:
            ptag = _local_xml_tag(prop.tag)
            if ptag == "Hierarchical" and prop.text:
                hierarchical = prop.text.strip().lower() == "true"
            elif ptag == "HierarchyType" and prop.text:
                hierarchy_type = prop.text.strip()
            elif ptag == "Owners" and len(prop) > 0:
                has_owners = True
        if hierarchical:
            obj_fields.add("родитель")
            obj_fields.add("parent")
            if kind == "coct" or hierarchy_type != "HierarchyOfItems":
                obj_fields.add("этогруппа")
                obj_fields.add("isfolder")
        if kind == "catalog" and has_owners:
            obj_fields.add("владелец")
            obj_fields.add("owner")
    if child_objs is None:
        return
    for item in child_objs:
        itag = _local_xml_tag(item.tag)
        if itag in ("Attribute", "Dimension", "Resource"):
            for p in item:
                if _local_xml_tag(p.tag) == "Properties":
                    fname = ""
                    use_scope = ""
                    for prop in p:
                        pt = _local_xml_tag(prop.tag)
                        if pt == "Name" and prop.text:
                            fname = prop.text.strip().lower()
                        elif pt == "Use" and prop.text:
                            use_scope = prop.text.strip()
                    if fname:
                        obj_fields.add(fname)
                        if obj_unlimited is not None and _is_unlimited_string_props(p):
                            obj_unlimited.add(fname)
                        if (
                            obj_for_item_only is not None
                            and kind == "catalog"
                            and itag == "Attribute"
                            and "этогруппа" in obj_fields
                            and use_scope == "ForItem"
                        ):
                            obj_for_item_only.add(fname)
                    break
        elif itag == "TabularSection":
            ts_name = ""
            ts_cols: set[str] = set()
            ts_unlim_cols: set[str] = set()
            for p in item:
                ptag = _local_xml_tag(p.tag)
                if ptag == "Properties":
                    for prop in p:
                        if _local_xml_tag(prop.tag) == "Name" and prop.text:
                            ts_name = prop.text.strip().lower()
                            break
                elif ptag == "ChildObjects":
                    for col in p:
                        if _local_xml_tag(col.tag) == "Attribute":
                            for cp in col:
                                if _local_xml_tag(cp.tag) == "Properties":
                                    cname = ""
                                    for cprop in cp:
                                        if _local_xml_tag(cprop.tag) == "Name" and cprop.text:
                                            cname = cprop.text.strip().lower()
                                            break
                                    if cname:
                                        ts_cols.add(cname)
                                        if ts_unlimited is not None and _is_unlimited_string_props(cp):
                                            ts_unlim_cols.add(cname)
                                    break
            if ts_name:
                obj_fields.add(ts_name)
                ts_fields.setdefault(ts_name, set(_MD_STD_FIELDS["tabular"])).update(ts_cols)
                if ts_unlimited is not None and ts_unlim_cols:
                    ts_unlimited.setdefault(ts_name, set()).update(ts_unlim_cols)


def _get_query_table_schema(
    idx: OneCIndex | None, prefix: str, obj_name: str, sub_name: str | None
) -> tuple[set[str] | None, set[str], set[str]]:
    if idx is None:
        return None, set(), set()
    mapped = _MD_QUERY_PREFIX_MAP.get(prefix.lower())
    if not mapped:
        return None, set(), set()
    folder, kind = mapped
    cache_key = (folder, obj_name.lower())

    base_path = idx.root_for_scope("base") / folder / f"{obj_name}.xml"
    ext_path = idx.root_for_scope("ext") / folder / f"{obj_name}.xml"
    base_mt = base_path.stat().st_mtime if base_path.is_file() else -1.0
    ext_mt = ext_path.stat().st_mtime if ext_path.is_file() else -1.0
    if base_mt < 0 and ext_mt < 0:
        return None, set(), set()

    sig = (base_mt, ext_mt)
    cached = _MD_FIELDS_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        _, obj_fields, ts_fields, obj_unlimited, ts_unlimited, obj_for_item_only = cached
    else:
        obj_fields = set(_MD_STD_FIELDS[kind])
        ts_fields: dict[str, set[str]] = {}
        obj_unlimited: set[str] = set()
        ts_unlimited: dict[str, set[str]] = {}
        obj_for_item_only: set[str] = set()
        if base_mt >= 0:
            _parse_md_fields_from_xml(
                base_path, obj_fields, ts_fields, obj_unlimited, ts_unlimited, kind, obj_for_item_only
            )
        if ext_mt >= 0:
            _parse_md_fields_from_xml(
                ext_path, obj_fields, ts_fields, obj_unlimited, ts_unlimited, kind, obj_for_item_only
            )
        _MD_FIELDS_CACHE[cache_key] = (sig, obj_fields, ts_fields, obj_unlimited, ts_unlimited, obj_for_item_only)

    if sub_name:
        sub_lc = sub_name.lower()
        if kind == "inforeg" and sub_lc in _MD_INFOREG_VIRTUAL:
            return obj_fields, obj_unlimited, set()
        return ts_fields.get(sub_lc), ts_unlimited.get(sub_lc, set()), set()
    return obj_fields, obj_unlimited, obj_for_item_only


def _get_query_table_fields(idx: OneCIndex | None, prefix: str, obj_name: str, sub_name: str | None) -> set[str] | None:
    fields, _, _ = _get_query_table_schema(idx, prefix, obj_name, sub_name)
    return fields


RE_QUERY_SELECT_START = re.compile(r"^\s*(?:ВЫБРАТЬ|SELECT)\b", re.IGNORECASE)
RE_QUERY_UNION_SPLIT = re.compile(r"\b(?:ОБЪЕДИНИТЬ(?:\s+ВСЕ)?|UNION(?:\s+ALL)?)\b", re.IGNORECASE)
RE_QUERY_FROM_CLAUSE = re.compile(r"\b(?:ИЗ|FROM)\b", re.IGNORECASE)
RE_QUERY_AFTER_FROM_END = re.compile(
    r"\b(?:ГДЕ|WHERE|СГРУППИРОВАТЬ\s+ПО|GROUP\s+BY|ИМЕЮЩИЕ|HAVING|УПОРЯДОЧИТЬ\s+ПО|ORDER\s+BY|ИТОГИ|TOTALS|АВТОУПОРЯДОЧИВАНИЕ|AUTOORDER|ДЛЯ\s+ИЗМЕНЕНИЯ|FOR\s+UPDATE)\b",
    re.IGNORECASE,
)
RE_QUERY_TABLE_SOURCE = re.compile(
    r"(?:\b(?:ИЗ|FROM|СОЕДИНЕНИЕ|JOIN)\b|,)\s*"
    r"(?:"
    r"\(\s*\)\s*(?:(?:КАК|AS)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*))?"
    r"|([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*(?:\.[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*){0,2})(?:\s*\([^)]*\))?"
    r"(?:\s+(?:КАК|AS)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*))?"
    r")",
    re.IGNORECASE,
)
RE_QUERY_QUAL_FIELD = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_.&])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)(?!\s*\()",
)
RE_QUERY_NON_SOURCE_KW = frozenset({
    "левое", "правое", "внутреннее", "полное", "внешнее", "соединение",
    "left", "right", "inner", "full", "outer", "join", "по", "on",
    "где", "where", "как", "as", "выбрать", "select", "из", "from",
    "поместить", "into", "и", "или", "не", "and", "or", "not",
})


def _iter_select_scopes(stmt: str, base_line: int) -> list[tuple[int, str]]:
    """Extract independent SELECT scopes (recursively handling parenthesized subqueries and UNIONs)."""
    scopes: list[tuple[int, str]] = []
    # Mask top-level parenthesized subqueries starting with ВЫБРАТЬ/SELECT, while recursing into them
    masked_chars = list(stmt)
    n = len(stmt)
    i = 0
    has_unclosed_subquery = False
    while i < n:
        if stmt[i] == "(":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if stmt[j] == "(":
                    depth += 1
                elif stmt[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = stmt[i + 1 : j - 1]
                if RE_QUERY_SELECT_START.match(inner):
                    inner_line = base_line + stmt[: i + 1].count("\n")
                    scopes.extend(_iter_select_scopes(inner, inner_line))
                    for k in range(i + 1, j - 1):
                        if masked_chars[k] != "\n":
                            masked_chars[k] = " "
                i = j
                continue
            else:
                # Query assembled via BSL string concatenation: check inner subquery only
                inner = stmt[i + 1 :]
                if RE_QUERY_SELECT_START.match(inner):
                    has_unclosed_subquery = True
                    inner_line = base_line + stmt[: i + 1].count("\n")
                    scopes.extend(_iter_select_scopes(inner, inner_line))
                break
        i += 1

    if has_unclosed_subquery:
        return scopes

    masked = "".join(masked_chars)
    pos = 0
    for m_u in RE_QUERY_UNION_SPLIT.finditer(masked):
        seg = masked[pos : m_u.start()]
        if RE_QUERY_SELECT.search(seg) and RE_QUERY_FROM.search(seg):
            scopes.append((base_line + masked[:pos].count("\n"), seg))
        pos = m_u.end()
    tail = masked[pos:]
    if RE_QUERY_SELECT.search(tail) and RE_QUERY_FROM.search(tail):
        scopes.append((base_line + masked[:pos].count("\n"), tail))
    return scopes


def _check_query_scope_metadata(
    scope_sql: str,
    scope_line: int,
    idx: OneCIndex | None,
    errors: list[str],
) -> None:
    """Validate table field existence and ambiguous aliases colliding with joined table attributes."""
    if idx is None:
        return
    m_from = RE_QUERY_FROM_CLAUSE.search(scope_sql)
    if not m_from:
        return
    from_tail = scope_sql[m_from.start():]
    m_end = RE_QUERY_AFTER_FROM_END.search(from_tail)
    from_section = from_tail[: m_end.start()] if m_end else from_tail

    # Strip ON/ПО join predicates inside from_section so table regex only sees FROM / JOIN table declarations
    # Replace anything between \bПО\b/\bON\b and the next JOIN keyword with spaces (preserving newlines)
    from_clean = re.sub(
        r"\b(?:ПО|ON)\b[\s\S]*?(?=\b(?:ЛЕВОЕ|ПРАВОЕ|ВНУТРЕННЕЕ|ПОЛНОЕ|LEFT|RIGHT|INNER|FULL|СОЕДИНЕНИЕ|JOIN)\b|$)",
        lambda m: "".join("\n" if c == "\n" else " " for c in m.group(0)),
        from_section,
        flags=re.IGNORECASE,
    )

    # Parse sources: alias_lc -> (orig_alias, table_display, fields_set | None, unlimited_fields_set, for_item_only_set)
    sources: dict[str, tuple[str, str, set[str] | None, set[str], set[str]]] = {}
    for m_src in RE_QUERY_TABLE_SOURCE.finditer(from_clean):
        sub_alias = m_src.group(1)
        table_path = m_src.group(2)
        explicit_alias = m_src.group(3)
        if sub_alias:
            sources[sub_alias.lower()] = (sub_alias, "(subquery)", None, set(), set())
            continue
        if not table_path:
            continue
        parts = table_path.split(".")
        if parts[0].lower() in RE_QUERY_NON_SOURCE_KW:
            continue
        alias = explicit_alias or parts[-1]
        if alias.lower() in RE_QUERY_NON_SOURCE_KW:
            continue
        fields: set[str] | None = None
        unlimited_fields: set[str] = set()
        for_item_only: set[str] = set()
        if len(parts) >= 2 and parts[0].lower() in _MD_QUERY_PREFIX_MAP:
            sub = parts[2] if len(parts) >= 3 else None
            fields, unlimited_fields, for_item_only = _get_query_table_schema(idx, parts[0], parts[1], sub)
        sources[alias.lower()] = (alias, table_path, fields, unlimited_fields, for_item_only)

    if not sources:
        return

    # Map ambiguous aliases: alias_lc -> colliding other table display name
    ambiguous_aliases: dict[str, str] = {}
    for alias_lc in sources:
        for other_lc, (_, other_tbl, other_fields, _, _) in sources.items():
            if other_lc == alias_lc or not other_fields:
                continue
            if alias_lc in other_fields:
                ambiguous_aliases[alias_lc] = other_tbl
                break

    select_section = scope_sql[: m_from.start()]
    after_from = scope_sql[m_from.start():]
    # Detect aliases that explicitly select ЭтоГруппа/IsFolder AND do not exclude groups in WHERE
    aliases_selecting_groups: set[str] = set()
    for alias_lc, (orig_alias, _, _, _, for_item_only) in sources.items():
        if not for_item_only:
            continue
        esc = re.escape(orig_alias)
        if re.search(rf"\b{esc}\.(?:ЭтоГруппа|IsFolder)\b", select_section, re.IGNORECASE):
            excludes_groups = bool(
                re.search(
                    rf"(?:\b(?:НЕ|NOT)\s+{esc}\.(?:ЭтоГруппа|IsFolder)\b"
                    rf"|\b{esc}\.(?:ЭтоГруппа|IsFolder)\s*=\s*(?:ЛОЖЬ|FALSE)\b"
                    rf"|\b{esc}\.(?:Ссылка|Ref)\s*(?:=|\b(?:В|IN)\b))",
                    after_from,
                    re.IGNORECASE,
                )
            )
            if not excludes_groups:
                aliases_selecting_groups.add(alias_lc)

    # Strip ИЗ/FROM table declarations themselves when checking field references (keep ПО/ON!)
    # Check qualified field usages across the entire SELECT scope, skipping `Таблица.Имя` right after ИЗ/СОЕДИНЕНИЕ/ЗНАЧЕНИЕ(
    reported_ambiguous: set[str] = set()
    for m_f in RE_QUERY_QUAL_FIELD.finditer(scope_sql):
        alias = m_f.group(1)
        field = m_f.group(2)
        alias_lc = alias.lower()
        if alias_lc not in sources:
            continue
        # Skip if this is actually a metadata table path right after ИЗ/СОЕДИНЕНИЕ/ЗНАЧЕНИЕ(
        prefix_ctx = scope_sql[max(0, m_f.start() - 24) : m_f.start()]
        if re.search(r"\b(?:ИЗ|FROM|СОЕДИНЕНИЕ|JOIN|ЗНАЧЕНИЕ|VALUE|ССЫЛКА|REFS|ТИП|TYPE)\s*\(?\s*$", prefix_ctx, re.IGNORECASE):
            continue
        ln = scope_line + scope_sql[: m_f.start(1)].count("\n")

        if alias_lc in ambiguous_aliases and alias_lc not in reported_ambiguous:
            reported_ambiguous.add(alias_lc)
            errors.append(
                f"ERROR L{ln}: 1C Query ambiguous field '{alias}.{field}' — "
                f"table alias '{alias}' collides with attribute '{alias}' of joined table '{ambiguous_aliases[alias_lc]}' "
                f"(rename alias '{alias}')"
            )

        _, tbl_display, valid_fields, unlimited_fields, for_item_only = sources[alias_lc]
        field_lc = field.lower()
        if valid_fields is not None and field_lc not in valid_fields:
            errors.append(
                f"ERROR L{ln}: 1C Query field '{alias}.{field}' does not exist in {tbl_display}"
            )
            continue

        # Check selecting ForItem-only catalog attributes when folders (ЭтоГруппа) are included without ЕСТЬNULL/ISNULL
        # (returns 1C Null on folder rows, which crashes ЗаписатьJSON with "Значение содержит данные недопустимых типов")
        if alias_lc in aliases_selecting_groups and field_lc in for_item_only and m_f.start() < m_from.start():
            before_ctx = scope_sql[max(0, m_f.start() - 24) : m_f.start()]
            if not re.search(r"\b(?:ЕСТЬNULL|ISNULL)\s*\(\s*$", before_ctx, re.IGNORECASE):
                errors.append(
                    f"ERROR L{ln}: 1C Query selects ForItem-only attribute '{alias}.{field}' of hierarchical "
                    f"{tbl_display} while folder rows are included (ЭтоГруппа) without ЕСТЬNULL() — "
                    f"folder rows return 1C NULL and break ЗаписатьJSON; wrap in ЕСТЬNULL({alias}.{field}, ...)"
                )

        # Check forbidden direct comparisons of unlimited-length string fields (xs:string Length=0)
        if field_lc in unlimited_fields:
            before_ctx = scope_sql[max(0, m_f.start() - 32) : m_f.start()]
            # If wrapped in ПОДСТРОКА()/SUBSTRING()/ВЫРАЗИТЬ()/CAST(), comparison operates on bounded result
            if not re.search(r"\b(?:ПОДСТРОКА|SUBSTRING|ВЫРАЗИТЬ|CAST)\s*\(\s*$", before_ctx, re.IGNORECASE):
                after_ctx = scope_sql[m_f.end() : min(len(scope_sql), m_f.end() + 24)]
                m_rhs = re.match(r"\s*(<>|!=|<=|>=|=|<|>|\b(?:В|IN|МЕЖДУ|BETWEEN)\b)", after_ctx, re.IGNORECASE)
                m_lhs = re.search(r"(<>|!=|<=|>=|=|<|>)\s*$", before_ctx)
                bad_op = m_rhs.group(1) if m_rhs else (m_lhs.group(1) if m_lhs else "")
                if bad_op:
                    errors.append(
                        f"ERROR L{ln}: 1C Query forbids comparing unlimited-length string field "
                        f"'{alias}.{field}' (String(0) in {tbl_display}) with '{bad_op}' — "
                        f"use ПОДСТРОКА({alias}.{field}, 1, N) or ВЫРАЗИТЬ({alias}.{field} КАК СТРОКА(N))"
                    )


def _check_1c_queries(
    raw_lines: list[str],
    errors: list[str],
    warnings: list[str],
    idx: OneCIndex | None = None,
) -> None:
    """Static checks for common 1C Query Language runtime errors embedded in BSL string literals."""
    for start_line, content in _extract_bsl_string_literals(raw_lines):
        if "\n" not in content and len(content) < 25:
            continue
        if not (RE_QUERY_SELECT.search(content) and RE_QUERY_FROM.search(content)):
            continue

        cleaned_sql = _strip_sql_comments_and_strings(content)
        # Split into batch queries on ';'
        stmts: list[tuple[int, str]] = []
        line_offset = 0
        for part in cleaned_sql.split(";"):
            stmts.append((start_line + line_offset, part))
            line_offset += part.count("\n")

        active_tts: dict[str, int] = {}
        for stmt_line, stmt in stmts:
            if not stmt.strip():
                continue

            # Check reserved 1C Query keywords used as table/column aliases (e.g. КАК В -> Ожидается имя)
            for m_al in RE_QUERY_ALIAS.finditer(stmt):
                alias_raw = m_al.group(1)
                if alias_raw.lower() in QUERY_RESERVED_ALIAS_KW:
                    ln = stmt_line + stmt[: m_al.start(1)].count("\n")
                    errors.append(
                        f"ERROR L{ln}: 1C Query alias 'КАК {alias_raw}' uses reserved 1C Query keyword "
                        f"'{alias_raw}' (Ожидается имя); rename the alias"
                    )

            # Check РАЗРЕШЕННЫЕ/ALLOWED in non-first SELECT of a statement (UNION / subquery -> runtime error)
            first_select = RE_QUERY_SELECT.search(stmt)
            first_select_pos = first_select.start() if first_select else -1
            for m_all in RE_QUERY_SELECT_ALLOWED.finditer(stmt):
                if m_all.start() != first_select_pos:
                    ln = stmt_line + stmt[: m_all.start()].count("\n")
                    errors.append(
                        f"ERROR L{ln}: 1C Query keyword 'РАЗРЕШЕННЫЕ/ALLOWED' is only allowed in the first "
                        f"ВЫБРАТЬ/SELECT of a query statement (forbidden in ОБЪЕДИНИТЬ/UNION and subqueries)"
                    )

            # Track duplicate temp tables in the same batch literal
            for m_drop in RE_QUERY_DROP_TT.finditer(stmt):
                active_tts.pop(m_drop.group(1).lower(), None)
            for m_put in RE_QUERY_PUT_TT.finditer(stmt):
                tt_name = m_put.group(1)
                tt_lc = tt_name.lower()
                ln = stmt_line + stmt[: m_put.start()].count("\n")
                if tt_lc in active_tts:
                    errors.append(
                        f"ERROR L{ln}: 1C Query creates temp table '{tt_name}' twice in one batch "
                        f"(first at L{active_tts[tt_lc]}) without УНИЧТОЖИТЬ/DROP"
                    )
                else:
                    active_tts[tt_lc] = ln

            # Find ПРЕДСТАВЛЕНИЕ(...) КАК Alias definitions in this statement
            pres_aliases: dict[str, tuple[str, int]] = {}
            for m_pa in RE_QUERY_PRES_ALIAS.finditer(stmt):
                alias = m_pa.group(1)
                ln = stmt_line + stmt[: m_pa.start()].count("\n")
                pres_aliases[alias.lower()] = (alias, ln)

            # Check ORDER BY / УПОРЯДОЧИТЬ ПО for ПРЕДСТАВЛЕНИЕ() or its alias
            for m_ord in RE_QUERY_ORDER_BY.finditer(stmt):
                tail = stmt[m_ord.end():]
                m_end = RE_QUERY_CLAUSE_END.search(tail)
                order_body = tail[: m_end.start()] if m_end else tail
                ord_base_line = stmt_line + stmt[: m_ord.end()].count("\n")

                m_direct = RE_QUERY_PRES_CALL.search(order_body)
                if m_direct:
                    ln = ord_base_line + order_body[: m_direct.start()].count("\n")
                    errors.append(
                        f"ERROR L{ln}: 1C Query forbids ПРЕДСТАВЛЕНИЕ()/PRESENTATION() in УПОРЯДОЧИТЬ ПО / ORDER BY"
                    )

                if pres_aliases:
                    for m_tok in RE_WORD.finditer(order_body):
                        pos = m_tok.start()
                        if pos > 0 and order_body[pos - 1] == ".":
                            continue
                        tok_lc = m_tok.group(0).lower()
                        if tok_lc in pres_aliases:
                            orig_alias, def_ln = pres_aliases[tok_lc]
                            ln = ord_base_line + order_body[:pos].count("\n")
                            errors.append(
                                f"ERROR L{ln}: 1C Query forbids ordering by ПРЕДСТАВЛЕНИЕ() alias "
                                f"'{orig_alias}' (defined at L{def_ln}) in УПОРЯДОЧИТЬ ПО / ORDER BY"
                            )

            # Check ПРЕДСТАВЛЕНИЕ() inside WHERE / GROUP BY / HAVING / INDEX BY
            for m_fc in RE_QUERY_FORBIDDEN_PRES_CLAUSE.finditer(stmt):
                tail = stmt[m_fc.end():]
                # Bound to next major clause keyword
                m_next = re.search(
                    r"\b(?:ВЫБРАТЬ|SELECT|ИЗ|FROM|ОБЪЕДИНИТЬ|UNION|УПОРЯДОЧИТЬ\s+ПО|ORDER\s+BY|ИТОГИ|TOTALS|ПОМЕСТИТЬ|INTO)\b",
                    tail,
                    re.IGNORECASE,
                )
                seg = tail[: m_next.start()] if m_next else tail
                m_p = RE_QUERY_PRES_CALL.search(seg)
                if m_p:
                    ln = stmt_line + stmt[: m_fc.end()].count("\n") + seg[: m_p.start()].count("\n")
                    errors.append(
                        f"ERROR L{ln}: 1C Query forbids ПРЕДСТАВЛЕНИЕ()/PRESENTATION() inside '{m_fc.group(0)}'"
                    )

            # Check metadata table fields & ambiguous aliases per SELECT scope
            for sc_line, sc_sql in _iter_select_scopes(stmt, stmt_line):
                _check_query_scope_metadata(sc_sql, sc_line, idx, errors)


_EXT_OBJ_MOD_FOLDER_MAP = {
    "documents": "document",
    "catalogs": "catalog",
    "dataprocessors": "dataprocessor",
    "chartsofcharacteristictypes": "coct",
    "chartsofaccounts": "coa",
}
RE_EXT_OBJECT_MODULE = re.compile(
    r"^(Documents|Catalogs|DataProcessors|ChartsOfCharacteristicTypes|ChartsOfAccounts)/([^/]+)/Ext/ObjectModule\.bsl$",
    re.IGNORECASE,
)
_OBJ_RUNTIME_BUILTINS = frozenset({
    "этотобъект", "thisobject", "обменданными", "dataexchange",
    "дополнительныесвойства", "additionalproperties", "движения", "registerrecords",
})
RE_MAIN_ATTR_BLOCK = re.compile(
    r'<Attribute\s+name="([^"]+)"\s+id="(\d+)"[^>]*>([\s\S]*?)</Attribute>',
    re.IGNORECASE,
)


def _get_unadopted_object_module_attrs(idx: OneCIndex, rel: str) -> tuple[str, set[str]]:
    """For an adopted extension ObjectModule.bsl, return (obj_display, set of base attr names NOT adopted in ext XML)."""
    m = RE_EXT_OBJECT_MODULE.match(rel)
    if not m:
        return "", set()
    folder, obj_name = m.group(1), m.group(2)
    kind = _EXT_OBJ_MOD_FOLDER_MAP.get(folder.lower(), "")
    ext_xml = idx.root_for_scope("ext") / folder / f"{obj_name}.xml"
    base_xml = idx.root_for_scope("base") / folder / f"{obj_name}.xml"
    if not (ext_xml.is_file() and base_xml.is_file()):
        return "", set()
    try:
        ext_text = read_text_smart(ext_xml)
    except Exception:
        return "", set()
    if "<ObjectBelonging>Adopted</ObjectBelonging>" not in ext_text:
        return "", set()

    base_fields: set[str] = set()
    ext_fields: set[str] = set()
    _parse_md_fields_from_xml(base_xml, base_fields, {})
    _parse_md_fields_from_xml(ext_xml, ext_fields, {})
    std = _MD_STD_FIELDS.get(kind, frozenset()) | _OBJ_RUNTIME_BUILTINS
    unadopted = base_fields - ext_fields - std
    return f"{folder}/{obj_name}", unadopted


def _form_non_extension_main_attr_id(form_xml_path: Path) -> int | None:
    """Return numeric id (< 1000000) if extension Form.xml declares MainAttribute with a non-extension id."""
    if not form_xml_path.is_file():
        return None
    try:
        text = read_text_smart(form_xml_path)
    except Exception:
        return None
    working = text.split("<BaseForm", 1)[0]
    for m in RE_MAIN_ATTR_BLOCK.finditer(working):
        body = m.group(3)
        if "<MainAttribute>true</MainAttribute>" in body:
            attr_id = int(m.group(2))
            if attr_id < 1000000:
                return attr_id
    return None


def _proc_body_start_idx(cleaned_lines: list[str], header_line: int, end_line: int) -> int:
    """Return 0-based index of the first body line after a (possibly multiline) Proc/Func header."""
    end_idx = min(len(cleaned_lines), end_line)
    hdr_depth = 0
    hdr_started = False
    for h_idx in range(max(0, header_line - 1), end_idx):
        for ch in cleaned_lines[h_idx]:
            if ch == "(":
                hdr_depth += 1
                hdr_started = True
            elif ch == ")":
                hdr_depth -= 1
        if hdr_started and hdr_depth <= 0:
            return h_idx + 1
    return header_line


RE_NEW_STRUCT_LITERAL = re.compile(
    r"(?:новый|new)\s+(?:структура|structure)\s*\(\s*\"([^\"]+)\"",
    re.IGNORECASE,
)
RE_VALID_1C_STRUCT_KEY = re.compile(r"^[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*$")


def _check_1c_struct_keys(raw_lines: list[str], errors: list[str]) -> None:
    """Validate literal key names in Новый Структура(\"k1, k2\") — keys must be valid 1C identifiers."""
    for lineno, raw in enumerate(raw_lines, start=1):
        # Strip // comment outside quotes
        in_str = False
        code_end = len(raw)
        i = 0
        while i < len(raw):
            ch = raw[i]
            if ch == '"':
                if in_str and i + 1 < len(raw) and raw[i + 1] == '"':
                    i += 2
                    continue
                in_str = not in_str
            elif not in_str and ch == "/" and i + 1 < len(raw) and raw[i + 1] == "/":
                code_end = i
                break
            i += 1
        code = raw[:code_end]
        for m in RE_NEW_STRUCT_LITERAL.finditer(code):
            for piece in m.group(1).split(","):
                key = piece.strip()
                if not key:
                    continue
                if not RE_VALID_1C_STRUCT_KEY.match(key):
                    errors.append(
                        f"ERROR L{lineno}: Invalid 1C Structure key '{key}' in Новый Структура(...) "
                        "(must start with a letter/underscore and contain only letters, digits, underscores — no hyphens/UUIDs)"
                    )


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
    _check_1c_struct_keys(raw_lines, errors)
    warnings: list[str] = []
    _check_1c_queries(raw_lines, errors, warnings, idx=idx)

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

    # Module-level Перем / Var declarations (before first procedure/function)
    module_vars: set[str] = set()
    first_proc_idx = min((s["header_line"] - 1 for s in syms), default=len(cleaned_lines))
    module_head_text = "\n".join(cleaned_lines[:max(0, first_proc_idx)])
    for m_v in RE_VAR_DECL.finditer(module_head_text):
        for part in m_v.group(1).split(","):
            tokens = part.strip().split()
            if tokens and RE_WORD.fullmatch(tokens[0]):
                module_vars.add(tokens[0].lower())

    ext_obj_display, unadopted_obj_attrs = (
        _get_unadopted_object_module_attrs(idx, rel) if scope == "ext" else ("", set())
    )
    is_form_module = rel.lower().endswith("/form/module.bsl")
    static_form_attrs: set[str] = set()
    on_read_handlers: set[str] = set()
    if is_form_module:
        for fxml in (path.parent.parent / "Form.xml", idx.root_for_scope("base") / rel[:-len("/Form/Module.bsl")] / "Form.xml"):
            if fxml.is_file():
                try:
                    fxml_text = read_text_smart(fxml)
                    for m_fa in re.finditer(r'<Attribute\s+name="([^"]+)"', fxml_text):
                        fa_low = m_fa.group(1).lower()
                        module_vars.add(fa_low)
                        static_form_attrs.add(fa_low)
                    for m_ev in re.finditer(
                        r'<Event\s+name="OnReadAtServer"[^>]*>\s*([^<\s]+)\s*</Event>',
                        fxml_text,
                        re.IGNORECASE,
                    ):
                        on_read_handlers.add(m_ev.group(1).lower())
                except Exception:
                    pass
    non_ext_main_attr_id = (
        _form_non_extension_main_attr_id(path.parent.parent / "Form.xml")
        if (scope == "ext" and is_form_module)
        else None
    )

    # Check calls inside each procedure
    calls_checked = 0
    # Track server procs called from client: target_lower -> list of (caller_name, lineno, argc)
    client_called_server: dict[str, list[tuple[str, int, int | None]]] = {}
    # Track local call graph for form lifecycle checks: caller_low -> list of (callee_low, lineno)
    local_call_graph: dict[str, list[tuple[str, int]]] = {}
    for s in syms:
        caller_name = s["name"]
        caller_ctx = _normalize_directive(s["directives"])
        # Body lines (skip header line(s))
        start_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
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

        # 2) Same-module bare calls: Method(...) & global/form platform method validation
        papi = _get_platform_api()
        global_sigs = papi.global_method_signatures() if papi.available else {}
        for m in RE_BARE_CALL.finditer(body_text):
            callee_name = m.group(1)
            callee_low = callee_name.lower()
            if callee_low in BSL_CONTROL_WORDS:
                continue
            if callee_low not in local_procs:
                if (
                    non_ext_main_attr_id is not None
                    and caller_ctx == "client"
                    and callee_low in ("записать", "write")
                ):
                    lineno = offset_to_line(m.start())
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: bare '{callee_name}()' fails 1C /CheckModules "
                        f"in extension form with non-extension MainAttribute id={non_ext_main_attr_id} — "
                        f"use 'ЭтотОбъект.{callee_name}()'"
                    )
                    continue
                # Validate known Global context / ClientApplicationForm platform methods
                sigs = global_sigs.get(callee_low)
                if not sigs:
                    continue
                if not is_form_module:
                    sigs = [sg for sg in sigs if sg["owner"].lower() != "формаклиентскогоприложения"]
                    if not sigs:
                        continue
                if rel.lower().endswith("/managermodule.bsl") and callee_low in ("получитьданныевыбора", "getchoicedata"):
                    continue
                # Skip if this is preceded by 'Новый ' / 'New ' (constructor call)
                prefix = body_text[max(0, m.start() - 12) : m.start()]
                if re.search(r"\b(?:Новый|New)\s+$", prefix, re.IGNORECASE):
                    continue
                calls_checked += 1
                lineno = offset_to_line(m.start())
                open_p = m.end() - 1
                raw_args = _split_call_args(body_text, open_p)
                if raw_args is None:
                    continue
                argc = len(raw_args)

                # Client-side call to server-only global method (e.g. ТекущаяДатаСеанса() in &НаКлиенте)
                if caller_ctx == "client":
                    avails = [sg["availability"].lower() for sg in sigs if sg.get("availability")]
                    if avails and all(
                        ("сервер" in a and "тонкий клиент" not in a and "веб-клиент" not in a) for a in avails
                    ):
                        errors.append(
                            f"ERROR L{lineno} [{caller_name}]: '{callee_name}()' is server-only and cannot be called from &НаКлиенте"
                        )

                # Argument count check across all overloads
                matching_sigs = [
                    sg for sg in sigs if argc >= sg["min_args"] and (sg["max_args"] < 0 or argc <= sg["max_args"])
                ]
                if not matching_sigs:
                    min_a = min(sg["min_args"] for sg in sigs)
                    max_a_vals = [sg["max_args"] for sg in sigs]
                    max_lbl = "..." if any(v < 0 for v in max_a_vals) else str(max(max_a_vals))
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: platform method '{callee_name}()' called with {argc} args, expected {min_a}..{max_lbl}"
                    )
                    continue

                # Argument type check for obvious literals / constructors
                for arg_idx, arg_expr in enumerate(raw_args):
                    inferred = _infer_arg_type(arg_expr)
                    if not inferred:
                        continue
                    any_ok = False
                    expected_samples: list[str] = []
                    for sg in matching_sigs:
                        plist = sg["params"]
                        if arg_idx >= len(plist):
                            any_ok = True
                            break
                        allowed = plist[arg_idx].get("types") or []
                        if _type_matches_allowed(inferred, allowed):
                            any_ok = True
                            break
                        if allowed:
                            expected_samples.append(f"<{plist[arg_idx]['name']}>: {', '.join(allowed[:3])}")
                    if not any_ok and expected_samples:
                        errors.append(
                            f"ERROR L{lineno} [{caller_name}]: '{callee_name}()' arg #{arg_idx + 1} "
                            f"got {inferred}, expected {expected_samples[0]}"
                        )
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

            if caller_ctx == "client" and callee_ctx in ("server", "server_no_ctx"):
                client_called_server.setdefault(callee_low, []).append((caller_name, lineno, argc))

            if is_form_module:
                local_call_graph.setdefault(caller_name.lower(), []).append((callee_low, lineno))

        # 2.4) Extension ObjectModule: direct read of unadopted base attributes fails 1C /CheckModules
        if unadopted_obj_attrs:
            declared_obj_vars = set(module_vars)
            for p_raw in (s["params"] or "").split(","):
                p_toks = p_raw.strip().split("=")[0].strip().split()
                if p_toks:
                    declared_obj_vars.add(p_toks[-1].lower())
            for m_v in RE_VAR_DECL.finditer(body_text):
                for part in m_v.group(1).split(","):
                    toks = part.strip().split()
                    if toks and RE_WORD.fullmatch(toks[0]):
                        declared_obj_vars.add(toks[0].lower())
            assigned_so_far: set[str] = set(declared_obj_vars)
            for m_w in RE_WORD.finditer(body_text):
                tok = m_w.group(0)
                tok_lc = tok.lower()
                pos_s = m_w.start()
                pos_e = m_w.end()
                if pos_s > 0 and body_text[pos_s - 1] == ".":
                    continue
                # Skip procedure/function calls
                tail = body_text[pos_e:]
                if re.match(r"\s*\(", tail):
                    continue
                if tok_lc in BSL_CONTROL_WORDS or tok_lc in known_common_modules:
                    continue
                # Detect statement-start LHS assignment (X = ...) or loop variable (Для X = / Для Каждого X Из)
                line_start = body_text.rfind("\n", 0, pos_s) + 1
                before_on_line = body_text[line_start:pos_s]
                if re.search(r"(?:^|[;]|\b(?:Тогда|Иначе|Then|Else)\b)\s*$", before_on_line, re.IGNORECASE) and re.match(
                    r"\s*=(?!=)", tail
                ):
                    assigned_so_far.add(tok_lc)
                    continue
                if re.search(r"\b(?:Для\s+Каждого|For\s+Each)\s+$", before_on_line, re.IGNORECASE) and re.match(
                    r"\s+(?:Из|In)\b", tail, re.IGNORECASE
                ):
                    assigned_so_far.add(tok_lc)
                    continue
                if re.search(r"\b(?:Для|For)\s+$", before_on_line, re.IGNORECASE) and re.match(r"\s*=(?!=)", tail):
                    assigned_so_far.add(tok_lc)
                    continue
                if tok_lc in unadopted_obj_attrs and tok_lc not in assigned_so_far:
                    lineno = offset_to_line(pos_s)
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: unadopted base attribute '{tok}' is undefined in "
                        f"extension ObjectModule of {ext_obj_display} — access via 'ЭтотОбъект.{tok}' "
                        f"(or pass 'ЭтотОбъект' as parameter) or adopt attribute in {ext_obj_display}.xml"
                    )

        # 2.5) Client-side managed form mutation restrictions (FormCommand & form collections)
        if is_form_module and caller_ctx == "client":
            cmd_vars: set[str] = set()
            for m_cv in RE_FORM_CMD_VAR.finditer(body_text):
                vname = (m_cv.group(1) or m_cv.group(2) or "").lower()
                if vname:
                    cmd_vars.add(vname)
            for m_pa in RE_PROP_ASSIGN.finditer(body_text):
                vname = m_pa.group(1).lower()
                if vname in cmd_vars:
                    lineno = offset_to_line(m_pa.start(1))
                    prop = m_pa.group(2)
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: '{m_pa.group(1)}.{prop} = ...' — "
                        f"modifying FormCommand properties is forbidden on client (change button 'Элементы.<Name>.{prop}' or run in &НаСервере)"
                    )
            for m_dc in RE_CLIENT_DIRECT_CMD_PROP_ASSIGN.finditer(body_text):
                lineno = offset_to_line(m_dc.start(1))
                prop = m_dc.group(1)
                errors.append(
                    f"ERROR L{lineno} [{caller_name}]: 'Команды...{prop} = ...' — "
                    f"modifying FormCommand properties is forbidden on client (change button 'Элементы.<Name>.{prop}' or run in &НаСервере)"
                )
            for m_fc in RE_CLIENT_SERVER_ONLY_FORM_COLLECTION_CALL.finditer(body_text):
                lineno = offset_to_line(m_fc.start())
                coll = m_fc.group(1) or m_fc.group(3)
                meth = m_fc.group(2) or m_fc.group(4)
                errors.append(
                    f"ERROR L{lineno} [{caller_name}]: '{coll}.{meth}()' is server-only and cannot be called from &НаКлиенте"
                )

        # 3) Platform API validation (form element properties & system enums)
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

            # Check assignments to read-only 1C global context properties & system enums
            # (e.g. Задачи = ..., Справочники = ..., НаправлениеСортировки = ... -> Поле объекта недоступно для записи)
            readonly_globals = {
                "справочники", "catalogs", "документы", "documents", "перечисления", "enums",
                "отчеты", "reports", "обработки", "dataprocessors", "константы", "constants",
                "планыобмена", "exchangeplans", "планысчетов", "chartsofaccounts",
                "планывидовхарактеристик", "chartsofcharacteristictypes",
                "планывидоврасчета", "chartsofcalculationtypes",
                "регистрысведений", "informationregisters", "регистрынакопления", "accumulationregisters",
                "регистрыбухгалтерии", "accountingregisters", "регистрырасчета", "calculationregisters",
                "бизнеспроцессы", "businessprocesses", "задачи", "tasks",
                "журналыдокументов", "documentjournals", "критерииотбора", "filtercriteria",
                "последовательности", "sequences", "метаданные", "metadata",
                "параметрысеанса", "sessionparameters", "регламентныезадания", "scheduledjobs",
                "фоновыезадания", "backgroundjobs", "хранилищесистемныхнастроек", "systemsettingsstorage",
                "внешниеобработки", "externaldataprocessors", "внешниеотчеты", "externalreports",
                "символы", "chars",
            }
            if papi.available:
                readonly_globals |= papi.global_enum_names()
            explicit_vars = set(module_vars)
            for m_v in RE_VAR_DECL.finditer(body_text):
                for part in m_v.group(1).split(","):
                    tokens = part.strip().split()
                    if tokens and RE_WORD.fullmatch(tokens[0]):
                        explicit_vars.add(tokens[0].lower())
            param_names = {
                p.strip().split("=")[0].strip().split()[-1].lower()
                for p in (s["params"] or "").split(",")
                if p.strip()
            }
            for m_a in RE_LOCAL_ASSIGN.finditer(body_text):
                lhs_raw = m_a.group(1)
                lhs_lc = lhs_raw.lower()
                if lhs_lc in readonly_globals and lhs_lc not in explicit_vars and lhs_lc not in param_names:
                    lineno = offset_to_line(m_a.start(1))
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: '{lhs_raw} = ...' — read-only 1C global context property (Поле объекта недоступно для записи); rename the local variable"
                    )

            # Check system enums on RHS (EnumName.ValueName)
            known_enums = papi.enum_names() - {
                "цветастиля", "stylecolors", "шрифтыстиля", "stylefonts",
                "общиекартинки", "commonpictures",
            }
            local_assigned = set(explicit_vars)
            for m_a in RE_LOCAL_ASSIGN.finditer(body_text):
                local_assigned.add(m_a.group(1).lower())
            for m_fe in RE_FOR_EACH_VAR.finditer(body_text):
                local_assigned.add(m_fe.group(1).lower())
            for m_f in RE_FOR_VAR.finditer(body_text):
                local_assigned.add(m_f.group(1).lower())
            checked_enum_pos: set[tuple[int, str, str]] = set()
            for m in RE_ANY_ENUM_ACCESS.finditer(body_text):
                enum_name = m.group(1)
                val_name = m.group(2)
                enum_lc = enum_name.lower()
                if (
                    enum_lc in known_enums
                    and enum_lc not in local_assigned
                    and enum_lc not in param_names
                    and enum_lc not in known_common_modules
                ):
                    vals = papi.get_type_members(enum_name)["enum_value"]
                    if vals and val_name.lower() not in vals:
                        lineno = offset_to_line(m.start(1))
                        key = (lineno, enum_lc, val_name.lower())
                        if key not in checked_enum_pos:
                            checked_enum_pos.add(key)
                            errors.append(
                                f"ERROR L{lineno} [{caller_name}]: '{enum_name}.{val_name}' — value '{val_name}' not found in system enum {enum_name}"
                            )
            for m in RE_RHS_ENUM.finditer(body_text):
                enum_name = m.group(1)
                val_name = m.group(2)
                enum_lc = enum_name.lower()
                if (
                    enum_lc not in known_enums
                    and RE_ENUM_LIKE_PREFIX.match(enum_name)
                    and enum_lc not in local_assigned
                    and enum_lc not in param_names
                    and enum_lc not in known_common_modules
                ):
                    lineno = offset_to_line(m.start(1))
                    errors.append(
                        f"ERROR L{lineno} [{caller_name}]: '{enum_name}.{val_name}' — unknown system enum '{enum_name}'"
                    )

    # 4) Client<->Server serialization safety for server procs called from client
    for callee_low, call_sites in client_called_server.items():
        s = local_procs[callee_low]
        proc_name = s["name"]
        start_idx = s["header_line"]
        end_idx = min(len(cleaned_lines), s["end_line"])
        # Skip continuation lines of a multiline procedure/function header (until closing ')')
        hdr_depth = 0
        hdr_started = False
        for h_idx in range(s["header_line"] - 1, end_idx):
            for ch in cleaned_lines[h_idx]:
                if ch == "(":
                    hdr_depth += 1
                    hdr_started = True
                elif ch == ")":
                    hdr_depth -= 1
            if hdr_started and hdr_depth <= 0:
                start_idx = h_idx + 1
                break
        body_lines = cleaned_lines[start_idx:end_idx]
        body_text = "\n".join(body_lines)

        offsets: list[int] = []
        pos = 0
        for bl in body_lines:
            offsets.append(pos)
            pos += len(bl) + 1

        def _off_to_line(off: int) -> int:
            lo, hi = 0, len(offsets) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                if offsets[mid] <= off:
                    lo = mid + 1
                else:
                    hi = mid - 1
            return start_idx + hi + 1

        param_specs = _parse_param_specs(s["params"])
        byref_params: dict[str, tuple[str, int, bool]] = {}
        for idx_p, (pname, is_val, has_default) in enumerate(param_specs):
            if not is_val:
                byref_params[pname.lower()] = (pname, idx_p, has_default)

        # Track local variables holding server-only values
        server_only_vars: set[str] = set()
        for m in RE_STMT_ASSIGN.finditer(body_text):
            lhs = m.group(1)
            lhs_lc = lhs.lower()
            rhs = m.group(2).strip()
            if lhs_lc in BSL_CONTROL_WORDS:
                continue
            rhs_is_server_only = bool(RE_SERVER_ONLY_EXPR.search(rhs))
            if not rhs_is_server_only and re.fullmatch(r"[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*", rhs):
                rhs_is_server_only = rhs.lower() in server_only_vars

            if rhs_is_server_only:
                server_only_vars.add(lhs_lc)

            if lhs_lc in byref_params:
                orig_name, idx_p, has_default = byref_params[lhs_lc]
                lineno = _off_to_line(m.start())
                if rhs_is_server_only:
                    errors.append(
                        f"ERROR L{lineno} [{proc_name}]: by-ref parameter '{orig_name}' (without 'Знач') "
                        f"assigned a server-only value in server proc called from client — causes XDTO serialization error; "
                        f"add 'Знач' or use a local variable"
                    )
                elif has_default and not RE_SAFE_LITERAL_RHS.match(rhs):
                    # Optional by-ref param omitted by a client call and reassigned to a non-literal
                    omitted_by_client = any(argc is not None and argc <= idx_p for _, _, argc in call_sites)
                    if omitted_by_client:
                        warnings.append(
                            f"WARNING L{lineno} [{proc_name}]: optional by-ref parameter '{orig_name}' (without 'Знач') "
                            f"is reassigned inside server proc called from client without passing it — "
                            f"1C serializes it back to client (XDTO crash if ValueTable/Object); "
                            f"add 'Знач' or use a local variable"
                        )

        # Check returning clearly server-only values to client
        for m in RE_RETURN_STMT.finditer(body_text):
            expr = m.group(1).strip()
            is_srv = bool(RE_SERVER_ONLY_EXPR.search(expr))
            if not is_srv and re.fullmatch(r"[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*", expr):
                is_srv = expr.lower() in server_only_vars
            if is_srv:
                lineno = _off_to_line(m.start())
                errors.append(
                    f"ERROR L{lineno} [{proc_name}]: returns server-only value to client — causes XDTO serialization error"
                )

    # 5) Form lifecycle check: OnReadAtServer runs BEFORE OnCreateAtServer when opening an existing object.
    # Dynamic form attributes added via ИзменитьРеквизиты() (typically in ПриСозданииНаСервере) do not exist yet
    # during ПриЧтенииНаСервере; unconditional ЗначениеВРеквизитФормы/РеквизитФормыВЗначение/ЭтаФорма["Attr"] crashes.
    if is_form_module:
        for s in syms:
            sname_low = s["name"].lower()
            etarget_low = (s.get("ext_target") or "").lower()
            if sname_low in ("причтениинасервере", "onreadatserver") or etarget_low in (
                "причтениинасервере",
                "onreadatserver",
            ):
                on_read_handlers.add(sname_low)

        re_new_form_attr = re.compile(
            r'(?:Новый\s+РеквизитФормы|New\s+FormAttribute)\s*\(\s*"([^"]+)"(?:\s*,\s*[^,)]+(?:\s*,\s*"([^"]*)")?)?',
            re.IGNORECASE,
        )
        re_change_attrs = re.compile(r"\b(?:ИзменитьРеквизиты|ChangeAttributes)\s*\(", re.IGNORECASE)
        re_val_to_attr = re.compile(
            r'\b(ЗначениеВРеквизитФормы|ValueToFormAttribute)\s*\([^,;\n]+,\s*"([^"]+)"',
            re.IGNORECASE,
        )
        re_attr_to_val = re.compile(
            r'\b(РеквизитФормыВЗначение|FormAttributeToValue)\s*\(\s*"([^"]+)"',
            re.IGNORECASE,
        )
        re_form_bracket_attr = re.compile(
            r'\b(ЭтаФорма|ЭтотОбъект|ThisForm|ThisObject)\s*\[\s*"([^"]+)"\s*\]',
            re.IGNORECASE,
        )
        re_guard_check = re.compile(
            r"\b(?:Элементы\s*\.\s*Найти|Items\s*\.\s*Find|ПолучитьРеквизиты|GetAttributes|ИзменитьРеквизиты|ChangeAttributes)\s*\(",
            re.IGNORECASE,
        )

        # Find all top-level dynamic attributes created via Новый РеквизитФормы("Name", ..., "") + ИзменитьРеквизиты
        dynamic_form_attrs: dict[str, str] = {}
        procs_calling_change_attrs: set[str] = set()
        if on_read_handlers:
            for s in syms:
                s_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
                e_idx = min(len(raw_lines), s["end_line"])
                raw_b = "\n".join(raw_lines[s_idx:e_idx])
                if re_change_attrs.search(raw_b):
                    procs_calling_change_attrs.add(s["name"].lower())
                for m_na in re_new_form_attr.finditer(raw_b):
                    attr_name = m_na.group(1)
                    attr_path = (m_na.group(2) or "").strip()
                    if not attr_path and attr_name.lower() not in static_form_attrs:
                        dynamic_form_attrs.setdefault(attr_name.lower(), attr_name)

        if on_read_handlers and dynamic_form_attrs:
            # BFS from OnReadAtServer handlers without crossing a procedure that calls ИзменитьРеквизиты()
            reachable_from_on_read: dict[str, list[str]] = {}
            queue: list[tuple[str, list[str]]] = []
            for h_low in sorted(on_read_handlers):
                if h_low in local_procs:
                    h_name = local_procs[h_low]["name"]
                    reachable_from_on_read[h_low] = [h_name]
                    queue.append((h_low, [h_name]))
            while queue:
                cur_low, chain = queue.pop(0)
                if cur_low in procs_calling_change_attrs:
                    continue
                for callee_low, _ in local_call_graph.get(cur_low, ()):
                    if callee_low not in reachable_from_on_read and callee_low in local_procs:
                        new_chain = chain + [local_procs[callee_low]["name"]]
                        reachable_from_on_read[callee_low] = new_chain
                        queue.append((callee_low, new_chain))

            for proc_low, chain in reachable_from_on_read.items():
                s = local_procs[proc_low]
                proc_name = s["name"]
                s_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
                e_idx = min(len(raw_lines), s["end_line"])
                raw_b_lines = raw_lines[s_idx:e_idx]
                clean_b_lines = cleaned_lines[s_idx:e_idx]
                raw_b = "\n".join(raw_b_lines)

                raw_offsets: list[int] = []
                rpos = 0
                for rl in raw_b_lines:
                    raw_offsets.append(rpos)
                    rpos += len(rl) + 1

                def _raw_off_to_idx(off: int) -> int:
                    lo, hi = 0, len(raw_offsets) - 1
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        if raw_offsets[mid] <= off:
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    return hi

                # Collect candidate dynamic attribute accesses inside this procedure
                accesses: list[tuple[int, str, str]] = []
                for m_acc in re_val_to_attr.finditer(raw_b):
                    accesses.append((m_acc.start(), f'{m_acc.group(1)}(..., "{m_acc.group(2)}")', m_acc.group(2)))
                for m_acc in re_attr_to_val.finditer(raw_b):
                    accesses.append((m_acc.start(), f'{m_acc.group(1)}("{m_acc.group(2)}")', m_acc.group(2)))
                for m_acc in re_form_bracket_attr.finditer(raw_b):
                    accesses.append((m_acc.start(), f'{m_acc.group(1)}["{m_acc.group(2)}"]', m_acc.group(2)))

                for off, desc, raw_attr in accesses:
                    top_attr_low = raw_attr.split(".", 1)[0].lower()
                    if top_attr_low not in dynamic_form_attrs:
                        continue
                    rel_idx = _raw_off_to_idx(off)
                    # Skip commented-out lines
                    if 0 <= rel_idx < len(clean_b_lines) and not clean_b_lines[rel_idx].strip():
                        continue
                    prefix_clean = "\n".join(clean_b_lines[:rel_idx])
                    # Guarded if existence check or ИзменитьРеквизиты appears earlier in this procedure
                    if re_guard_check.search(prefix_clean):
                        continue
                    # Or if wrapped inside an active Попытка...Исключение block
                    try_depth = len(re.findall(r"\b(?:Попытка|Try)\b", prefix_clean, re.IGNORECASE)) - len(
                        re.findall(r"\b(?:КонецПопытки|EndTry)\b", prefix_clean, re.IGNORECASE)
                    )
                    if try_depth > 0:
                        continue
                    lineno = s_idx + rel_idx + 1
                    chain_str = " -> ".join(chain)
                    errors.append(
                        f"ERROR L{lineno} [{proc_name}]: {desc} accesses dynamic form attribute '{raw_attr}' "
                        f"(created via ИзменитьРеквизиты) on path reachable from ПриЧтенииНаСервере ({chain_str}) — "
                        f"ПриЧтенииНаСервере runs BEFORE ПриСозданииНаСервере when opening an existing object; "
                        f"guard with Элементы.Найти(...)/ПолучитьРеквизиты() check before accessing it"
                    )

    # 6) Unsafe direct Boolean use of variable populated via .Свойство(Key, OutVar).
    # In 1C, .Свойство() overwrites OutVar with the stored property value even if it is
    # Неопределено or non-Boolean; using 'Не OutVar' / 'Если OutVar Тогда' / 'И OutVar'
    # without '= Истина' / '<> Истина' or ТипЗнч(OutVar) = Тип("Булево") throws
    # 'Преобразование значения к типу Булево не может быть выполнено'.
    re_prop_out = re.compile(
        r"\.(?:Свойство|Property)\s*\([^,\n)]+,\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*\)",
        re.IGNORECASE,
    )
    for s in syms:
        proc_name = s["name"]
        s_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
        e_idx = min(len(cleaned_lines), s["end_line"])
        b_lines = cleaned_lines[s_idx:e_idx]
        b_text = "\n".join(b_lines)
        if not re_prop_out.search(b_text):
            continue
        raw_b_text = "\n".join(raw_lines[s_idx:e_idx])
        offsets_6: list[int] = []
        p6 = 0
        for bl in b_lines:
            offsets_6.append(p6)
            p6 += len(bl) + 1

        def _off6_to_line(off: int) -> int:
            lo, hi = 0, len(offsets_6) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                if offsets_6[mid] <= off:
                    lo = mid + 1
                else:
                    hi = mid - 1
            return s_idx + hi + 1

        reported_6: set[tuple[int, str]] = set()
        for m_po in re_prop_out.finditer(b_text):
            var_name = m_po.group(1)
            var_lc = var_name.lower()
            tail = b_text[m_po.end():]
            # Limit scope to before the variable is explicitly reassigned
            m_re = re.search(
                rf"(?:^|[;\n])\s*{re.escape(var_name)}\s*=(?!=)",
                tail,
                re.IGNORECASE,
            )
            seg = tail[: m_re.start()] if m_re else tail
            re_bare_bool = re.compile(
                rf"(?:"
                rf"\b(?:Не|Not)\s+({re.escape(var_name)})\b"
                rf"|\b(?:Если|ИначеЕсли|Пока|If|ElsIf|While)\s+({re.escape(var_name)})\b(?=\s*(?:Тогда|И|Или|Цикл|Then|And|Or|Do)\b)"
                rf"|\b(?:И|Или|And|Or)\s+({re.escape(var_name)})\b(?=\s*(?:Тогда|И|Или|Цикл|Then|And|Or|Do|\)|;|,|$))"
                rf"|\?\s*\(\s*({re.escape(var_name)})\b(?=\s*,)"
                rf")(?!\s*(?:=|<>|<|>|\.|\[|\())",
                re.IGNORECASE,
            )
            re_type_guard = re.compile(
                rf"\b(?:ТипЗнч|TypeOf)\s*\(\s*{re.escape(var_name)}\s*\)\s*(?:=|<>)\s*(?:Тип|Type)\s*\(",
                re.IGNORECASE,
            )
            for m_bb in re_bare_bool.finditer(seg):
                between = seg[: m_bb.start()]
                if re_type_guard.search(between):
                    continue
                abs_off = m_po.end() + m_bb.start()
                lineno = _off6_to_line(abs_off)
                key = (lineno, var_lc)
                if key in reported_6:
                    continue
                reported_6.add(key)
                errors.append(
                    f"ERROR L{lineno} [{proc_name}]: variable '{var_name}' populated by .Свойство() is used directly as Boolean — "
                    f"causes 'Преобразование значения к типу Булево не может быть выполнено' if value is non-Boolean; "
                    f"compare with '= Истина' / '<> Истина' or guard with ТипЗнч({var_name}) = Тип(\"Булево\")"
                )

    # 7) QueryResultSelection field-alias check (Выборка.<Поле> vs SELECT output columns).
    # Catches runtime error 'Поле объекта не обнаружено (<Поле>)' when a static single-SELECT
    # query aliases a field (e.g. 'Автомобили.АС_Синонимы КАК Синонимы') and the loop accesses
    # the unaliased attribute name ('Выборка.АС_Синонимы') or a typo.
    _check_query_selection_fields(raw_lines, cleaned_lines, syms, errors)
    _check_object_uuid_calls(cleaned_lines, syms, errors)

    header = f"# check_bsl: {rel} ({scope}) | {len(errors)} errors, {len(warnings)} warnings ({len(syms)} procs, {calls_checked} calls checked)"
    if not errors and not warnings:
        return header + "\nOK"
    out_lines = [header] + errors[:60] + warnings[:30]
    if len(errors) > 60:
        out_lines.append(f"... +{len(errors) - 60} more errors")
    return "\n".join(out_lines)


_SELECTION_STD_PROPS = frozenset({
    "типзаписи", "recordtype", "уровень", "level", "владелец", "owner",
})
_RE_SELECT_PREFIX = re.compile(
    r"^\s*(?:ВЫБРАТЬ|SELECT)\b(?:\s+(?:РАЗРЕШЕННЫЕ|ALLOWED|РАЗЛИЧНЫЕ|DISTINCT|ПЕРВЫЕ\s+\d+|TOP\s+\d+))*\s*",
    re.IGNORECASE,
)
_RE_COL_ALIAS_END = re.compile(
    r"\b(?:КАК|AS)\s+([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*$",
    re.IGNORECASE,
)
_RE_COL_SIMPLE_REF = re.compile(
    r"^\s*(?:[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*\.)*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*$",
)


def _extract_static_select_columns(sql: str) -> set[str] | None:
    """
    Extract output column names (lowercased) from a single-SELECT 1C query literal.
    Returns None if the query is a batch, uses '*', has complex unaliased expressions,
    or cannot be parsed with 100% certainty.
    """
    cleaned = _strip_sql_comments_and_strings(sql).strip()
    if not cleaned or ";" in cleaned:
        return None
    m_sel = _RE_SELECT_PREFIX.match(cleaned)
    if not m_sel:
        return None

    # Walk from after SELECT modifiers to top-level FROM / INTO / UNION / GROUP / WHERE / ORDER / TOTALS
    pos = m_sel.end()
    n = len(cleaned)
    depth = 0
    case_depth = 0
    cols_raw: list[str] = []
    cur_start = pos

    stop_kw = frozenset({
        "из", "from", "поместить", "into", "где", "where",
        "объединить", "union", "сгруппировать", "group",
        "упорядочить", "order", "итоги", "totals",
    })

    i = pos
    found_from = False
    while i < n:
        ch = cleaned[i]
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if ch == "," and depth == 0 and case_depth == 0:
            cols_raw.append(cleaned[cur_start:i])
            cur_start = i + 1
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            j = i + 1
            while j < n and (cleaned[j].isalnum() or cleaned[j] == "_"):
                j += 1
            word = cleaned[i:j].lower()
            prev_ch = cleaned[i - 1] if i > 0 else " "
            if prev_ch != ".":
                if word in ("выбор", "case"):
                    case_depth += 1
                elif word in ("конец", "end") and case_depth > 0:
                    case_depth -= 1
                elif case_depth == 0 and word in stop_kw:
                    cols_raw.append(cleaned[cur_start:i])
                    found_from = True
                    break
            i = j
            continue
        i += 1

    if not found_from:
        cols_raw.append(cleaned[cur_start:])

    if not cols_raw:
        return None

    columns: set[str] = set()
    for expr in cols_raw:
        e = expr.strip()
        if not e:
            return None
        if "*" in e:
            return None
        m_al = _RE_COL_ALIAS_END.search(e)
        if m_al:
            columns.add(m_al.group(1).lower())
            continue
        m_ref = _RE_COL_SIMPLE_REF.match(e)
        if m_ref:
            columns.add(m_ref.group(1).lower())
            continue
        # Unaliased complex expression — skip this query to avoid false positives
        return None

    return columns if columns else None


def _check_object_uuid_calls(
    cleaned_lines: list[str],
    syms: list[dict[str, Any]],
    errors: list[str],
) -> None:
    """Catch <Obj>.УникальныйИдентификатор() on ДокументОбъект/СправочникОбъект variables.

    In 1C:Enterprise, УникальныйИдентификатор()/UUID() exists on Ref types (ДокументСсылка,
    СправочникСсылка, etc.), NOT on Object types (ДокументОбъект, СправочникОбъект).
    Calling it directly on an Object raises runtime error:
      Метод объекта не обнаружен (УникальныйИдентификатор)
    """
    re_obj_assign = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*.*?"
        r"\.(?:СоздатьДокумент|CreateDocument|СоздатьЭлемент|CreateItem|"
        r"СоздатьГруппу|CreateFolder|ПолучитьОбъект|GetObject)\s*\(\s*\)\s*;?\s*$",
        re.IGNORECASE,
    )
    re_any_assign = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=(?!=)",
    )
    re_ref_only_call = re.compile(
        r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)"
        r"\.(УникальныйИдентификатор|UUID|Пустая|IsEmpty)\s*\(",
        re.IGNORECASE,
    )

    for s in syms:
        proc_name = s["name"]
        s_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
        e_idx = min(len(cleaned_lines), s["end_line"])
        if s_idx >= e_idx:
            continue

        obj_vars: set[str] = set()
        for idx_l in range(s_idx, e_idx):
            lineno = idx_l + 1
            cl = cleaned_lines[idx_l]
            if not cl.strip():
                continue

            for m in re_ref_only_call.finditer(cl):
                vname = m.group(1)
                mname = m.group(2)
                if vname.lower() in obj_vars:
                    errors.append(
                        f"ERROR L{lineno} [{proc_name}]: '{vname}.{mname}()' called on "
                        f"1C Object variable (use '{vname}.Ссылка.{mname}()' instead)"
                    )

            m_obj = re_obj_assign.match(cl)
            if m_obj:
                obj_vars.add(m_obj.group(1).lower())
            else:
                m_any = re_any_assign.match(cl)
                if m_any:
                    obj_vars.discard(m_any.group(1).lower())


def _check_query_selection_fields(
    raw_lines: list[str],
    cleaned_lines: list[str],
    syms: list[dict[str, Any]],
    errors: list[str],
) -> None:
    """Validate Выборка.<Поле> accesses against output columns of static single-SELECT queries."""
    re_q_ctor = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*(?:Новый|New)\s+(?:Запрос|Query)\s*\(\s*\"\s*\"\s*\)\s*;?\s*$",
        re.IGNORECASE,
    )
    re_q_text_assign = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Текст|Text)\s*=\s*\"\s*\"\s*;?\s*$",
        re.IGNORECASE,
    )
    re_q_text_mut = re.compile(
        r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Текст|Text)\s*=(?!=)",
        re.IGNORECASE,
    )
    re_sel_direct = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*"
        r"([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Выполнить|Execute)\s*\(\s*\)\.(?:Выбрать|Select)\s*\([^)]*\)\s*;?\s*$",
        re.IGNORECASE,
    )
    re_res_assign = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*"
        r"([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Выполнить|Execute)\s*\(\s*\)\s*;?\s*$",
        re.IGNORECASE,
    )
    re_sel_from_res = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=\s*"
        r"([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.(?:Выбрать|Select)\s*\([^)]*\)\s*;?\s*$",
        re.IGNORECASE,
    )
    re_any_assign = re.compile(
        r"^\s*([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\s*=(?!=)",
    )
    re_prop_read = re.compile(
        r"(?<![А-Яа-яЁёA-Za-z0-9_.])([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*)(?![А-Яа-яЁёA-Za-z0-9_])(?!\s*\()",
    )

    for s in syms:
        proc_name = s["name"]
        s_idx = _proc_body_start_idx(cleaned_lines, s["header_line"], s["end_line"])
        e_idx = min(len(cleaned_lines), s["end_line"])
        if s_idx >= e_idx:
            continue

        # Map start_line -> string literal content for literals inside this proc
        proc_raw = raw_lines[s_idx:e_idx]
        lit_by_line: dict[int, list[str]] = {}
        for rel_ln, lit_val in _extract_bsl_string_literals(proc_raw):
            abs_ln = s_idx + rel_ln
            lit_by_line.setdefault(abs_ln, []).append(lit_val)

        # Collapse multiline statements (lines where an unclosed string literal spans multiple lines)
        # by indexing statements using cleaned_lines joined on ';'/'\n' boundaries.
        # In cleaned_lines, multiline string contents are spaces and closing '"' is on the final line.
        # Build statement blocks: list of (start_lineno, end_lineno, collapsed_cleaned_stmt)
        stmts: list[tuple[int, int, str]] = []
        buf_parts: list[str] = []
        buf_start = 0
        for idx_l in range(s_idx, e_idx):
            lineno = idx_l + 1
            cl = cleaned_lines[idx_l]
            stripped = cl.strip()
            if not stripped:
                continue
            if not buf_parts:
                buf_start = lineno
            buf_parts.append(stripped)
            # Statement finishes on ';' or on a control-flow line ending without open parens/trailing '+'
            joined = " ".join(buf_parts)
            if stripped.endswith(";") or (
                joined.count("(") <= joined.count(")")
                and not stripped.endswith("+")
                and not stripped.endswith("=")
                and not stripped.endswith("(")
                and not stripped.endswith(",")
                and (joined.count('"') % 2 == 0)
            ):
                stmts.append((buf_start, lineno, joined))
                buf_parts = []
        if buf_parts:
            stmts.append((buf_start, e_idx, " ".join(buf_parts)))

        # Track state sequentially across statements in the procedure
        query_cols: dict[str, set[str] | None] = {}
        result_cols: dict[str, set[str] | None] = {}
        sel_cols: dict[str, tuple[str, set[str]]] = {}  # sel_lc -> (query_orig_name, cols_set)

        for st_start, st_end, st_text in stmts:
            # 1) Query constructor with single static string literal
            m_qc = re_q_ctor.match(st_text)
            if m_qc:
                q_var = m_qc.group(1).lower()
                lits: list[str] = []
                for ln in range(st_start, st_end + 1):
                    lits.extend(lit_by_line.get(ln, ()))
                if len(lits) == 1:
                    query_cols[q_var] = _extract_static_select_columns(lits[0])
                else:
                    query_cols[q_var] = None
                continue

            # 2) Query.Текст = "..." (single static literal)
            m_qt = re_q_text_assign.match(st_text)
            if m_qt:
                q_var = m_qt.group(1).lower()
                lits = []
                for ln in range(st_start, st_end + 1):
                    lits.extend(lit_by_line.get(ln, ()))
                if len(lits) == 1:
                    query_cols[q_var] = _extract_static_select_columns(lits[0])
                else:
                    query_cols[q_var] = None
                continue

            # 3) Any other mutation of Query.Текст invalidates static column knowledge
            m_qmut = re_q_text_mut.search(st_text)
            if m_qmut:
                query_cols[m_qmut.group(1).lower()] = None
                continue

            # 4) Выборка = Запрос.Выполнить().Выбрать(...)
            m_sd = re_sel_direct.match(st_text)
            if m_sd:
                sel_var = m_sd.group(1).lower()
                q_orig = m_sd.group(2)
                cols = query_cols.get(q_orig.lower())
                if cols:
                    sel_cols[sel_var] = (q_orig, cols)
                else:
                    sel_cols.pop(sel_var, None)
                continue

            # 5) РезультатЗапроса = Запрос.Выполнить()
            m_ra = re_res_assign.match(st_text)
            if m_ra:
                res_var = m_ra.group(1).lower()
                q_orig = m_ra.group(2)
                cols = query_cols.get(q_orig.lower())
                result_cols[res_var] = cols
                sel_cols.pop(res_var, None)
                continue

            # 6) Выборка = РезультатЗапроса.Выбрать(...)
            m_sr = re_sel_from_res.match(st_text)
            if m_sr:
                sel_var = m_sr.group(1).lower()
                res_orig = m_sr.group(2)
                cols = result_cols.get(res_orig.lower())
                if cols:
                    sel_cols[sel_var] = (res_orig, cols)
                else:
                    sel_cols.pop(sel_var, None)
                continue

            # 7) Check property accesses on tracked selection variables BEFORE invalidating LHS
            if sel_cols:
                for ln in range(st_start, st_end + 1):
                    cl_line = cleaned_lines[ln - 1]
                    for m_pr in re_prop_read.finditer(cl_line):
                        v_orig = m_pr.group(1)
                        f_orig = m_pr.group(2)
                        v_lc = v_orig.lower()
                        if v_lc not in sel_cols:
                            continue
                        f_lc = f_orig.lower()
                        if f_lc in _SELECTION_STD_PROPS:
                            continue
                        q_src, allowed_cols = sel_cols[v_lc]
                        if f_lc not in allowed_cols:
                            sample_cols = ", ".join(sorted(allowed_cols)[:10])
                            errors.append(
                                f"ERROR L{ln} [{proc_name}]: Query selection '{v_orig}.{f_orig}' "
                                f"not found in SELECT columns of '{q_src}' (available: {sample_cols})"
                            )

            # 8) Reassignment of any tracked variable invalidates its binding
            m_as = re_any_assign.match(st_text)
            if m_as:
                lhs_lc = m_as.group(1).lower()
                query_cols.pop(lhs_lc, None)
                result_cols.pop(lhs_lc, None)
                sel_cols.pop(lhs_lc, None)
