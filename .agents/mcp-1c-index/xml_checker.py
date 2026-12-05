"""
Fast static validator for 1C:Enterprise extension XML & Form.xml files.
Designed to catch structural issues and 1C 8.5 Designer XML import hang hazards
BEFORE invoking 1cv8.exe /LoadConfigFromFiles.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable

RE_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Mapping of Configuration.xml <ChildObjects> tag names to directory names on disk
CHILD_TAG_TO_DIR = {
    "Language": "Languages",
    "Subsystem": "Subsystems",
    "StyleItem": "StyleItems",
    "CommonPicture": "CommonPictures",
    "SessionParameter": "SessionParameters",
    "Role": "Roles",
    "CommonTemplate": "CommonTemplates",
    "FilterCriterion": "FilterCriteria",
    "CommonModule": "CommonModules",
    "CommonAttribute": "CommonAttributes",
    "ExchangePlan": "ExchangePlans",
    "XDTOPackage": "XDTOPackages",
    "WebService": "WebServices",
    "HTTPService": "HTTPServices",
    "WSReference": "WSReferences",
    "EventSubscription": "EventSubscriptions",
    "ScheduledJob": "ScheduledJobs",
    "SettingsStorage": "SettingsStorages",
    "FunctionalOption": "FunctionalOptions",
    "FunctionalOptionsParameter": "FunctionalOptionsParameters",
    "DefinedType": "DefinedTypes",
    "CommonCommand": "CommonCommands",
    "CommandGroup": "CommandGroups",
    "Constant": "Constants",
    "CommonForm": "CommonForms",
    "Catalog": "Catalogs",
    "Document": "Documents",
    "DocumentNumerator": "DocumentNumerators",
    "Sequence": "Sequences",
    "DocumentJournal": "DocumentJournals",
    "Enum": "Enums",
    "Report": "Reports",
    "DataProcessor": "DataProcessors",
    "InformationRegister": "InformationRegisters",
    "AccumulationRegister": "AccumulationRegisters",
    "AccountingRegister": "AccountingRegisters",
    "CalculationRegister": "CalculationRegisters",
    "ChartOfCharacteristicTypes": "ChartsOfCharacteristicTypes",
    "ChartOfAccounts": "ChartsOfAccounts",
    "ChartOfCalculationTypes": "ChartsOfCalculationTypes",
    "BusinessProcess": "BusinessProcesses",
    "Task": "Tasks",
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _validate_form_xml(
    form_path: Path,
    rel: str,
    is_adopted: bool,
    errors: list[str],
    warnings: list[str],
) -> None:
    try:
        tree = ET.parse(form_path)
    except ET.ParseError as exc:
        errors.append(f"ERROR {rel}: malformed XML ({exc})")
        return

    root = tree.getroot()
    if _local(root.tag) != "Form":
        errors.append(f"ERROR {rel}: root element must be <Form>, got <{_local(root.tag)}>")
        return

    if not root.attrib.get("version"):
        errors.append(f"ERROR {rel}: missing required version attribute on <Form>")

    has_auto_bar = False
    seen_item_ids: set[str] = set()
    seen_attr_ids: set[str] = set()
    seen_cmd_ids: set[str] = set()
    has_typeset = False
    has_choicelist = False
    has_child_items = False

    for elem in root.iter():
        lname = _local(elem.tag)
        if lname == "AutoCommandBar":
            has_auto_bar = True
        elif lname == "TypeSet":
            has_typeset = True
        elif lname == "ChoiceList":
            has_choicelist = True
        elif lname == "ChildItems" and list(elem):
            has_child_items = True

    if has_typeset and not is_adopted:
        errors.append(
            f"ERROR {rel}: contains <v8:TypeSet> in a custom form — known to hang/fail 1C 8.5 "
            f"/LoadConfigFromFiles XDTO loader. Use minimal Form.xml + programmatic ИзменитьРеквизиты() in Module.bsl."
        )

    if has_choicelist and not is_adopted:
        errors.append(
            f"ERROR {rel}: contains <ChoiceList> in a custom form — hand-written ChoiceList XML "
            f"frequently hangs 1C 8.5 /LoadConfigFromFiles. Populate СписокВыбора programmatically in ПриСозданииНаСервере."
        )

    if not has_auto_bar:
        errors.append(f"ERROR {rel}: missing <AutoCommandBar> element inside <Form>")

    # Validate duplicate IDs among direct Attributes / Commands and ChildItems (excluding BaseForm)
    for child in root:
        cname = _local(child.tag)
        if cname == "BaseForm":
            continue
        if cname == "Attributes":
            for attr in child:
                if _local(attr.tag) != "Attribute":
                    continue
                nid = attr.attrib.get("id")
                if nid is not None:
                    if nid in seen_attr_ids:
                        errors.append(f"ERROR {rel}: duplicate Attribute id='{nid}' ({attr.attrib.get('name', '?')})")
                    seen_attr_ids.add(nid)
        elif cname == "Commands":
            for cmd in child:
                if _local(cmd.tag) != "Command":
                    continue
                nid = cmd.attrib.get("id")
                if nid is not None:
                    if nid in seen_cmd_ids:
                        errors.append(f"ERROR {rel}: duplicate Command id='{nid}' ({cmd.attrib.get('name', '?')})")
                    seen_cmd_ids.add(nid)
        elif cname == "ChildItems":
            for node in child.iter():
                nid = node.attrib.get("id")
                if nid is not None and node.attrib.get("name") and _local(node.tag) not in ("ContextMenu", "ExtendedTooltip", "AutoCommandBar"):
                    if nid in seen_item_ids:
                        msg = f"{rel}: duplicate ChildItems element id='{nid}' ({node.attrib.get('name')})"
                        if is_adopted:
                            warnings.append(f"WARNING {msg}")
                        else:
                            errors.append(f"ERROR {msg}")
                    seen_item_ids.add(nid)

    # Check custom CommonForms without BaseForm: if hand-authored Attributes lack proper v8:Type children
    if not is_adopted and has_child_items:
        for child in root:
            if _local(child.tag) == "Attributes":
                for attr in child:
                    if _local(attr.tag) != "Attribute":
                        continue
                    aname = attr.attrib.get("name", "?")
                    type_el = None
                    for sub in attr:
                        if _local(sub.tag) == "Type":
                            type_el = sub
                            break
                    if type_el is None or len(list(type_el)) == 0:
                        errors.append(
                            f"ERROR {rel}: custom Form Attribute '{aname}' has empty or missing <Type> — "
                            f"causes 1C Designer XML import failure/hang"
                        )


def _is_adopted_object_xml(meta_xml: Path) -> bool:
    if not meta_xml.is_file():
        return False
    try:
        root = ET.parse(meta_xml).getroot()
    except ET.ParseError:
        return False
    for elem in root.iter():
        if _local(elem.tag) == "ObjectBelonging":
            return (elem.text or "").strip() == "Adopted"
    return False


def check_extension_xml(
    ext_root: Path,
    files: Iterable[str] | None = None,
    check_config: bool = True,
) -> str:
    """
    Validate extension XML files (all or a subset) plus Configuration.xml / ConfigDumpInfo.xml.
    Returns a compact human/agent-readable report starting with:
      # check_extension_xml: <N> files checked | <E> errors, <W> warnings
    """
    ext_root = Path(ext_root)
    errors: list[str] = []
    warnings: list[str] = []
    checked = 0

    if files is not None:
        target_paths = []
        for f in files:
            p = Path(f)
            full = p if p.is_absolute() else (ext_root / f.replace("\\", "/"))
            if full.is_file() and full.suffix.lower() == ".xml":
                target_paths.append(full)
    else:
        target_paths = sorted(
            p for p in ext_root.rglob("*.xml")
            if ".git" not in p.parts and ".agents" not in p.parts
        )

    seen_meta_uuids: dict[str, str] = {}
    declared_objects: set[str] = set()
    cfg_path = ext_root / "Configuration.xml"
    if cfg_path.is_file():
        try:
            cfg_root_pre = ET.parse(cfg_path).getroot()
            for child_objs in cfg_root_pre.iter():
                if _local(child_objs.tag) != "ChildObjects":
                    continue
                for item in child_objs:
                    folder = CHILD_TAG_TO_DIR.get(_local(item.tag))
                    name = (item.text or "").strip()
                    if folder and name:
                        declared_objects.add(f"{folder}/{name}.xml")
        except ET.ParseError:
            pass

    for path in target_paths:
        rel = path.relative_to(ext_root).as_posix()
        checked += 1

        if rel.lower().endswith("/ext/form.xml"):
            # Determine if owning object is Adopted
            parts = rel.split("/")
            is_adopted = False
            if len(parts) >= 2 and parts[0] == "CommonForms":
                is_adopted = _is_adopted_object_xml(ext_root / "CommonForms" / f"{parts[1]}.xml")
            elif len(parts) >= 4 and parts[2] == "Forms":
                # Form inside a Document/Catalog/etc.: check form descriptor XML
                is_adopted = _is_adopted_object_xml(ext_root / parts[0] / parts[1] / "Forms" / f"{parts[3]}.xml")
            _validate_form_xml(path, rel, is_adopted, errors, warnings)
            continue

        # Parse every XML to catch syntax errors
        try:
            tree = ET.parse(path)
        except ET.ParseError as exc:
            errors.append(f"ERROR {rel}: malformed XML ({exc})")
            continue

        root = tree.getroot()
        rname = _local(root.tag)

        # Metadata descriptor checks
        if rname == "MetaDataObject":
            for child in root:
                cname = _local(child.tag)
                uuid = child.attrib.get("uuid", "")
                if uuid:
                    if not RE_UUID.match(uuid):
                        errors.append(f"ERROR {rel}: invalid uuid='{uuid}' on <{cname}>")
                    elif files is None:
                        prev = seen_meta_uuids.get(uuid.lower())
                        if prev and prev != rel:
                            errors.append(f"ERROR {rel}: duplicate metadata uuid='{uuid}' (also in {prev})")
                        else:
                            seen_meta_uuids[uuid.lower()] = rel

                # Check Adopted objects have valid ExtendedConfigurationObject
                props = None
                for sub in child:
                    if _local(sub.tag) == "Properties":
                        props = sub
                        break
                if props is not None:
                    belonging = ""
                    ext_obj = ""
                    for p in props:
                        pl = _local(p.tag)
                        if pl == "ObjectBelonging":
                            belonging = (p.text or "").strip()
                        elif pl == "ExtendedConfigurationObject":
                            ext_obj = (p.text or "").strip()
                    if belonging == "Adopted" and cname != "Configuration":
                        if not ext_obj or not RE_UUID.match(ext_obj):
                            errors.append(
                                f"ERROR {rel}: Adopted <{cname}> missing valid <ExtendedConfigurationObject> UUID"
                            )

                # Verify companion Ext files exist for top-level extension objects declared in Configuration.xml
                parts = rel.split("/")
                if len(parts) == 2 and parts[1].endswith(".xml") and (not declared_objects or rel in declared_objects):
                    obj_name = parts[1][:-4]
                    obj_dir = ext_root / parts[0] / obj_name
                    if cname == "CommonForm":
                        if not (obj_dir / "Ext" / "Form.xml").is_file():
                            warnings.append(f"WARNING {rel}: no Ext/Form.xml for CommonForm '{obj_name}'")
                    elif cname == "CommonModule":
                        if not (obj_dir / "Ext" / "Module.bsl").is_file():
                            errors.append(f"ERROR {rel}: missing Ext/Module.bsl for CommonModule '{obj_name}'")
                    elif cname == "CommonCommand":
                        if not (obj_dir / "Ext" / "CommandModule.bsl").is_file():
                            warnings.append(f"WARNING {rel}: missing Ext/CommandModule.bsl for CommonCommand '{obj_name}'")
                    elif cname == "Role":
                        if not (obj_dir / "Ext" / "Rights.xml").is_file():
                            errors.append(f"ERROR {rel}: missing Ext/Rights.xml for Role '{obj_name}'")

    # Cross-check Configuration.xml & ConfigDumpInfo.xml when requested
    if check_config:
        cfg_path = ext_root / "Configuration.xml"
        if cfg_path.is_file():
            try:
                cfg_root = ET.parse(cfg_path).getroot()
                for child_objs in cfg_root.iter():
                    if _local(child_objs.tag) != "ChildObjects":
                        continue
                    for item in child_objs:
                        tag = _local(item.tag)
                        name = (item.text or "").strip()
                        folder = CHILD_TAG_TO_DIR.get(tag)
                        if folder and name:
                            expected = ext_root / folder / f"{name}.xml"
                            if not expected.is_file():
                                errors.append(
                                    f"ERROR Configuration.xml: declared {tag}.{name} missing file '{folder}/{name}.xml'"
                                )
            except ET.ParseError as exc:
                errors.append(f"ERROR Configuration.xml: malformed XML ({exc})")

        dump_path = ext_root / "ConfigDumpInfo.xml"
        if dump_path.is_file():
            try:
                dump_root = ET.parse(dump_path).getroot()
                dump_ids: dict[str, str] = {}
                for md in dump_root.iter():
                    if _local(md.tag) != "Metadata":
                        continue
                    mid = md.attrib.get("id", "")
                    mname = md.attrib.get("name", "")
                    if mid:
                        prev = dump_ids.get(mid.lower())
                        if prev and prev != mname:
                            errors.append(
                                f"ERROR ConfigDumpInfo.xml: duplicate id='{mid}' for '{mname}' and '{prev}'"
                            )
                        else:
                            dump_ids[mid.lower()] = mname
            except ET.ParseError as exc:
                errors.append(f"ERROR ConfigDumpInfo.xml: malformed XML ({exc})")

    header = f"# check_extension_xml: {checked} files checked | {len(errors)} errors, {len(warnings)} warnings"
    if not errors and not warnings:
        return header + "\nOK"
    out = [header] + errors[:60] + warnings[:30]
    if len(errors) > 60:
        out.append(f"... +{len(errors) - 60} more errors")
    return "\n".join(out)
