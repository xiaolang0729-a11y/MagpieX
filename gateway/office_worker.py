"""Offline validation of newly-created documents, pictures and media files."""

import io
import os
import posixpath
import re
import resource
import stat
import sys
import zipfile
from pathlib import Path

MIB = 1024 * 1024
TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
ID = "{" + R[:-1] + "}id"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
MAIN = {
    "docx": ("word/document.xml", W + "document", "wordprocessingml.document"),
    "xlsx": ("xl/workbook.xml", X + "workbook", "spreadsheetml.sheet"),
    "pptx": ("ppt/presentation.xml", P + "presentation", "presentationml.presentation"),
}
ACTIVE = re.compile(
    r"activex|macro|vba|oleobject|embeddedpackage|external(link|data)|connection|querytable|ctrlprop|"
    r"attachedtemplate|webextension|altchunk|afchunk|customui|/embeddings/|dialogsheet|javascript",
    re.IGNORECASE,
)
# Only declarative arithmetic and common local worksheet functions.
FUNCTIONS = frozenset(
    "ABS AND AVERAGE AVERAGEIF AVERAGEIFS CEILING CHOOSE CONCAT CONCATENATE COUNT COUNTA COUNTBLANK "  # noqa: SIM905
    "COUNTIF COUNTIFS DATE DAY DAYS EOMONTH FLOOR HLOOKUP IF IFERROR IFNA IFS INDEX INT ISBLANK "
    "ISERROR ISNUMBER LARGE LEFT LEN LOOKUP MATCH MAX MEDIAN MID MIN MOD MONTH NOT NOW OR PRODUCT "
    "RANK RIGHT ROUND ROUNDDOWN ROUNDUP SMALL SQRT SUBTOTAL SUM SUMIF SUMIFS SUMPRODUCT TEXT TODAY "
    "TRIM VALUE VLOOKUP WEEKDAY XLOOKUP YEAR".split()
)


def require(ok):
    if not ok:
        raise ValueError("Unsupported Office package")


def check_formula(text):
    for char in "[]|\\@;\r\n":
        require(char not in text)
    require(len(text) <= 8192 and "://" not in text)
    # Preserve quoted text within arithmetic expressions, but do not allow
    # arbitrary function invocations, external data functions or named macros.
    text = re.sub(r'"(?:[^"]|"")*"', '""', text.upper())
    for fragment in text.split("(")[:-1]:
        name = re.search(r"([\w.]+)\s*$", fragment)
        if name:
            require(name[1] in FUNCTIONS)
        else:
            require(not fragment.strip() or fragment.strip()[-1] in "+-*/<>=^,%")


def check_xml(root, looks_sensitive):
    for element in root.iter():
        local = element.tag.split("}")[-1].lower()
        require(
            local
            not in {
                "object",
                "oleobject",
                "control",
                "altchunk",
                "attachedtemplate",
                "externalreference",
                "externallink",
                "externalbook",
                "ddelink",
                "olelink",
                "webextension",
                "embeddedobject",
                "externaldata",
                "connection",
                "querytable",
                "customui",
                "script",
                "binarydata",
                "bindata",
            }
        )
        if local in (
            "f",
            "formula",
            "formula1",
            "formula2",
            "definedname",
            "calculatedcolumnformula",
            "totalsrowformula",
        ):
            check_formula("".join(element.itertext()))
        if local in ("instrtext", "delinstrtext", "fldsimple"):
            # Do not assemble field instructions from untrusted runs.
            command = element.get(W + "instr", element.text or "")
            require(re.fullmatch(r"\s*(PAGE|NUMPAGES)\s*", command, re.IGNORECASE))
        if local in ("t", "v", "si", "is", "title", "description", "subject", "creator", "p"):
            # Check runs together where a secret may have been split for formatting.
            require(not looks_sensitive("".join(element.itertext())))
        for key, value in element.attrib.items():
            key = key.split("}")[-1].lower()
            if key in ("href", "src", "action", "macro", "link", "onaction", "codebase"):
                require(not value)
            if key in ("description", "descr", "title", "name", "author", "tooltip"):
                require(not looks_sensitive(value))


def relationships(path, root, names):
    require(root.tag == RELS + "Relationships")
    base = posixpath.dirname(posixpath.dirname(path))
    links = {}
    for rel in root:
        require(rel.tag == RELS + "Relationship")
        kind, target, rid = rel.attrib["Type"], rel.attrib["Target"], rel.attrib["Id"]
        require(rid and rid not in links and rel.get("TargetMode", "Internal") == "Internal")
        require(not ACTIVE.search(kind) and not kind.lower().endswith(("/package", "/hyperlink")))
        require(re.fullmatch(r"[A-Za-z0-9_./-]+", target) and not target.startswith("//"))
        resolved = posixpath.normpath(posixpath.join(base, target)).lstrip("/")
        require(resolved in names)
        links[rid] = (kind, resolved)
    return links


def check_manifest(root, main, mime):
    require(root.tag == TYPES + "Types")
    defaults, overrides = {}, {}
    for entry in root:
        kind = entry.attrib["ContentType"]
        require(not ACTIVE.search(kind))
        if entry.tag == TYPES + "Default":
            ext = entry.attrib["Extension"].casefold()
            require(ext not in defaults)
            defaults[ext] = kind
        else:
            require(entry.tag == TYPES + "Override")
            path = entry.attrib["PartName"]
            require(path.startswith("/") and path[1:] not in overrides)
            overrides[path[1:]] = kind
    require(overrides[main] == "application/vnd.openxmlformats-officedocument." + mime + ".main+xml")
    return defaults, overrides


def validate(data, ext):
    from gateway.documents import _check_package, _xml
    from gateway.policy import looks_sensitive

    main, root_tag, mime = MAIN[ext]
    require(len(data) <= 8 * MIB and data.startswith(b"PK\x03\x04") and data[-22:-18] == b"PK\x05\x06")
    # Bound the central directory before zipfile constructs any member objects.
    require(data[-2:] == b"\0\0" and int.from_bytes(data[-12:-10], "little") <= 512)
    require(int.from_bytes(data[-10:-6], "little") <= MIB and data[-42:-38] != b"PK\x06\x07")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        _check_package(archive)
        require(min(entry.header_offset for entry in archive.infolist()) == 0)
        names = set(archive.namelist())
        manifest = "[Content_Types].xml"
        defaults, overrides = check_manifest(_xml(archive, manifest), main, mime)
        require(set(overrides) <= names)
        relationships_by_id = {}
        parts = {}
        references = []
        for entry in archive.infolist():
            name = entry.filename
            if name == manifest:
                continue
            require(re.fullmatch(r"[A-Za-z0-9_./-]+", name) and "//" not in name)
            require(name.startswith(("_rels/", "docProps/", "customXml/", main.split("/")[0] + "/")))
            # PptxGenJS emits empty directory placeholders, e.g. ppt/embeddings/.
            if entry.is_dir():
                require(entry.file_size == 0 and not archive.read(entry))
                continue
            require(not ACTIVE.search(name) and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG))
            suffix = name.rsplit(".", 1)[-1].lower()
            content_type = overrides.get(name, defaults.get(suffix, ""))
            if suffix in ("png", "jpeg", "jpg", "gif"):
                picture = archive.read(entry)
                if suffix == "png":
                    require(content_type == "image/png" and picture.startswith(b"\x89PNG\r\n\x1a\n"))
                elif suffix == "gif":
                    require(content_type == "image/gif" and picture.startswith((b"GIF87a", b"GIF89a")))
                else:
                    require(content_type == "image/jpeg" and picture.startswith(b"\xff\xd8\xff"))
                continue
            if name == "ppt/printerSettings/printerSettings1.bin":
                # Default python-pptx includes a print-ticket part, never an executable.
                require(
                    content_type
                    == "application/vnd.openxmlformats-officedocument.presentationml.printerSettings"
                )
                require(
                    entry.file_size <= 64 * 1024 and archive.read(entry).startswith(b"\2\0\0\0\1\0\0\0")
                )
                continue
            require(
                suffix in ("xml", "rels")
                and (content_type == "application/xml" or content_type.endswith("+xml"))
            )
            tree = _xml(archive, name)
            check_xml(tree, looks_sensitive)
            if suffix == "rels":
                links = relationships(name, tree, names)
                if name == "_rels/.rels":
                    require([p for t, p in links.values() if t == R + "officeDocument"] == [main])
                if name == posixpath.join(
                    posixpath.dirname(main), "_rels", posixpath.basename(main) + ".rels"
                ):
                    relationships_by_id = links
            elif name == main:
                require(tree.tag == root_tag)
                if ext == "docx":
                    require(tree.find(W + "body") is not None)
                else:
                    section = (
                        X + "sheets/" + X + "sheet" if ext == "xlsx" else P + "sldIdLst/" + P + "sldId"
                    )
                    references = [item.attrib[ID] for item in tree.findall(section)]
                    require(references and len(set(references)) == len(references))
            parts[name] = tree.tag
        require({"_rels/.rels", main} <= parts.keys())
        for rid in references:
            kind, part = relationships_by_id[rid]
            if ext == "xlsx":
                require(kind == R + "worksheet" and parts[part] == X + "worksheet")
            else:
                require(kind == R + "slide" and parts[part] == P + "sld")


def main():
    ext = sys.argv[1]
    # Retain the smaller existing Office budget. Media decoders need more address space.
    memory = (224 if ext in MAIN else 300) * MIB
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 12))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from gateway.media_worker import restrict

    restrict()
    from gateway.result_formats import AV, OFFICE, file_limit, plausible_file

    name = "result." + ext
    raw = sys.stdin.buffer.read(file_limit(name) + 1)
    require(plausible_file(name, raw))
    if ext in OFFICE:
        validate(raw, ext)
    elif ext in AV:
        from gateway.av_output import validate_av

        require(validate_av(raw, ext))
    else:
        from gateway.document_output import validate_document

        require(validate_document(raw, ext))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - never expose validation, document or decoder details
        sys.exit(1)
