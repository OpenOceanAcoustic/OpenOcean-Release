"""Inspect OpenOcean build records locally, without loading or executing the file."""
from __future__ import annotations

import argparse
import json
import mmap
from pathlib import Path
import re
import sys
import struct

_PREFIX = b'OpenOcean.Build/1:'
_IDENT = re.compile(r'[a-z0-9_]{1,160}')
_BINARY = ('.dll', '.so', '.dylib', '.pyd')


def _valid(item):
    if not isinstance(item, dict) or item.get('schema') != 1:
        return False
    if not all(isinstance(item.get(key), str) and item[key].isprintable()
               for key in ('product', 'id', 'component', 'version', 'built', 'linkage',
                           'commit', 'compiler', 'platform', 'owner', 'url')):
        return False
    return (_IDENT.fullmatch(item['id']) and item['product'].startswith('OpenOcean-Field-')
            and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', item['version'])
            and all(isinstance(item.get(key), list) and
                    all(isinstance(x, str) and _IDENT.fullmatch(x) for x in item[key])
                    for key in ('models', 'devices', 'dependencies')))


def records(path: Path) -> list[dict]:
    """Read bounded NUL-terminated records, including archive members and stripped binaries."""
    result = []
    with path.open('rb') as file:
        if not file.read(1):
            return []
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            cursor = 0
            while (start := data.find(_PREFIX, cursor)) >= 0:
                cursor = start + len(_PREFIX)
                end = data.find(b'\0', cursor, cursor + 16384)
                if end < 0:
                    continue
                try:
                    item = json.loads(data[cursor:end].decode('ascii'))
                except (ValueError, RecursionError):
                    continue
                if _valid(item) and item not in result:
                    result.append(item)
    return result


def _elf_imports(data) -> set[str]:
    """Read DT_NEEDED names from the dynamic section of a little-endian ELF."""
    if data[5] != 1 or data[4] not in (1, 2):
        return set()
    wide = data[4] == 2
    word = 'Q' if wide else 'I'
    start = struct.unpack_from('<'+word, data, 40 if wide else 32)[0]
    stride, count = struct.unpack_from('<HH', data, 58 if wide else 46)
    if not 0 < count <= 4096 or stride < (64 if wide else 40):
        return set()

    def section(i):
        pos = start + stride*i
        kind = struct.unpack_from('<I', data, pos+4)[0]
        return (kind, *struct.unpack_from('<'+word*2+'I', data, pos+(24 if wide else 16)))

    for i in range(count):
        kind, offset, length, link = section(i)
        if kind != 6 or link >= count:
            continue
        stype, strings, size, _ = section(link)
        if stype != 3 or strings+size > len(data) or offset+length > len(data):
            return set()
        result = set()
        entry = struct.Struct('<'+word*2)
        for pos in range(offset, offset+min(length, 65536), entry.size):
            tag, index = entry.unpack_from(data, pos)
            if tag == 0:
                break
            if tag == 1 and index < size:
                name = strings+index
                end = data.find(b'\0', name, min(strings+size, name+512))
                if end > name:
                    result.add(data[name:end].decode('ascii'))
        return result
    return set()


def _imports(path: Path) -> set[str]:
    """Resolve ordinary PE/ELF import names against local files, never PATH."""
    if path.stat().st_size < 64:
        return set()
    with path.open('rb') as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        try:
            if data[:4] == b'\x7fELF':
                return _elf_imports(data)
            if data[:2] != b'MZ':
                return set()
            pe = struct.unpack_from('<I', data, 60)[0]
            if data[pe:pe+4] != b'PE\0\0':
                return set()
            count, size = struct.unpack_from('<H12xH', data, pe+6)
            opt = pe + 24
            magic = struct.unpack_from('<H', data, opt)[0]
            offset = {0x10b: 104, 0x20b: 120}[magic]
            if count > 96 or size < offset + 8:
                return set()
            rva, length = struct.unpack_from('<II', data, opt+offset)
            sections = [struct.unpack_from('<III', data, opt+size+40*i+12) for i in range(count)]

            def file_offset(address):
                for base, span, raw in sections:
                    if base <= address < base+span:
                        return raw + address-base
                raise ValueError("unmapped import")

            names = set()
            start = file_offset(rva)
            for i in range(min(length // 20, 4096)):
                name = struct.unpack_from('<I', data, start+i*20+12)[0]
                if not name:
                    break
                pos = file_offset(name)
                end = data.find(b'\0', pos, pos+256)
                if end > pos:
                    names.add(data[pos:end].decode('ascii').lower())
            return names
        except (struct.error, ValueError, KeyError):
            return set()


def inspect_binary(path: Path, search_dirs=()) -> dict:
    """Prefer records in the named file. Other files are candidates, never proof of loading."""
    embedded = records(path)
    nodes = [dict(row, file=str(path), origin='embedded') for row in embedded]
    imports = _imports(path)
    candidates = {}
    imported = {}
    archives = path.suffix.lower() in ('.a', '.lib')
    if imports or any(row['dependencies'] for row in nodes):
        for directory in dict.fromkeys([path.parent, *search_dirs]):
            for other in directory.iterdir():
                suffix = other.suffix.lower()
                is_static = archives and suffix in ('.a', '.lib')
                if not (is_static or suffix in _BINARY or '.so.' in other.name):
                    continue
                if other == path or other.is_symlink() or not other.is_file():
                    continue
                direct = (other.name.lower() if suffix == ".dll" else other.name) in imports
                if not direct and not embedded and "openocean" not in other.name.lower():
                    continue
                try:
                    rows = records(other)
                except OSError:
                    continue
                for row in rows:
                    if embedded and not any(x['platform'] == row['platform'] for x in embedded):
                        continue
                    if row['linkage'] != ('static' if is_static else 'shared'):
                        continue
                    entry = dict(row, file=str(other), origin='candidate')
                    candidates.setdefault(row['id'], []).append(entry)
                    if direct:
                        imported.setdefault(row['id'], []).append(entry)
    known = {row['id'] for row in nodes}
    pending = ({dep for row in nodes for dep in row['dependencies']} | set(imported)) - known
    unresolved = {}
    while pending:
        key = pending.pop()
        if key in known:
            continue
        known.add(key)
        choices = imported.get(key, candidates.get(key, []))
        if len(choices) != 1:
            unresolved[key] = [c['file'] for c in choices]
            continue
        nodes.append(choices[0])
        pending.update(choices[0]['dependencies'])
    return dict(file=str(path), components=nodes, unresolved=unresolved)


def summary(report):
    yield report['file']
    rows = report['components']
    if not rows:
        yield "  No OpenOcean build record found"
    child_ids = {d for row in rows for d in row['dependencies']}
    seen = set()
    roots = [row for row in rows if row['id'] not in child_ids]
    for root in roots + rows:
        stack = [(root, 1)]
        while stack:
            row, depth = stack.pop()
            if id(row) in seen:
                continue
            seen.add(id(row))
            indent = '  ' * depth
            source = '' if row['origin'] == 'embedded' else f"  [candidate: {row['file']}]"
            yield (f"{indent}{row['product']} {row['version']}  {row['id']}  "
                   f"{row['linkage']}  {', '.join(row['models'])}  {'+'.join(row['devices'])}{source}")
            yield f"{indent}  {row['built']}  {row['platform']}  {row['compiler']}  {row['commit']}"
            stack.extend((sub, depth + 1) for sub in reversed(rows) if sub['id'] in row['dependencies'])
    for key, choices in sorted(report['unresolved'].items()):
        yield f"  {key}: " + ("ambiguous: " + ", ".join(choices) if choices else "unresolved")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="openocean-inspect", description=__doc__)
    stamp = Path(__file__).resolve().parent / "VERSION"
    if not stamp.is_file():
        stamp = stamp.parent.parent / "VERSION"
    if stamp.is_file():
        version = stamp.read_text(encoding="ascii").strip()
    else:
        from importlib.metadata import version as installed_version
        version = installed_version("openocean-release")
    parser.add_argument("--version", action="version", version=f"OpenOcean Release Inspector {version}")
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--search-dir", action="append", default=[], type=Path,
                        help="additional directory with companion DLLs or shared objects")
    parser.add_argument("--json", action="store_true", help="emit the component graph and source paths")
    args = parser.parse_args(argv)
    try:
        reports = [inspect_binary(path.resolve(), [d.resolve() for d in args.search_dir]) for path in args.files]
    except (OSError, ValueError) as exc:
        print(f"openocean-inspect: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print(*summary(report), sep='\n')
    return 0 if all(report['components'] for report in reports) else 1


if __name__ == '__main__':
    raise SystemExit(main())
