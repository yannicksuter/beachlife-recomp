"""Build and compare small x86 matching targets with the verified VC6 toolchain."""
import argparse
import bisect
import csv
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import struct
import subprocess
import sys

if __package__:
    from .matching_imports import (coff_import_symbols, stdcall_export_names,
                                  stdcall_import_library, validate_stdcall_imports,
                                  vc6_exception_abi_object, vc6_old_name_alias_object)
    from .prepare_sources import no_symlinks, prepare
else:
    from matching_imports import (coff_import_symbols, stdcall_export_names,
                                 stdcall_import_library, validate_stdcall_imports,
                                 vc6_exception_abi_object, vc6_old_name_alias_object)
    from prepare_sources import no_symlinks, prepare

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / 'decomp/targets/beachlife-uk-1.1.json'
SOURCE_PIN = ROOT / 'patches/beachlife-decomp/source.json'
STLPORT_PIN = ROOT / 'tools/stlport.json'
STLPORT_DEFAULT = ROOT / 'build/thirdparty-stlport/src/STLport-4.5.3/STLport-4.5.3'


def digest(path, algorithm='sha256'):
    result = hashlib.new(algorithm)
    with Path(path).open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(data)
    return result.hexdigest()


def verify_original(path, target):
    path = Path(path)
    if path.stat().st_size != target['size']:
        raise ValueError('Original executable size does not match the target.')
    for name in ('sha1', 'sha256'):
        if digest(path, name) != target[name]:
            raise ValueError(f'Original executable {name} does not match the target.')
    return path.resolve()


def verify_stlport(root):
    """Verify the entire external include tree against the archive-derived pin."""
    root = Path(root).resolve()
    include = root / 'stlport'
    if not include.is_dir():
        raise ValueError('Set --stlport or BEACHLIFE_STLPORT to the extracted STLport 4.5.3 root.')
    pin = json.loads(STLPORT_PIN.read_text())
    headers = {}
    no_symlinks(include, root)
    for path in sorted(include.rglob('*')):
        no_symlinks(path, root)
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f'Not a regular STLport header: {path}')
        headers[path.relative_to(include).as_posix()] = digest(path)
    fingerprint = hashlib.sha256(''.join(
        f'{name}\0{headers[name]}\n' for name in sorted(headers)).encode('utf-8')).hexdigest()
    if (len(headers), fingerprint) != (pin['header_files'], pin['headers_sha256']):
        raise ValueError('STLport header tree does not match the pinned 4.5.3 archive.')
    return include, {include / name: value for name, value in headers.items()}


def section(path, name):
    """Read a section from our generated PE32 fixture; reject truncated layouts."""
    data = Path(path).read_bytes()
    if len(data) < 64 or data[:2] != b'MZ':
        raise ValueError('Not a PE executable.')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if pe+24 > len(data) or data[pe:pe+4] != b'PE\0\0':
        raise ValueError('Invalid PE header.')
    machine, count = struct.unpack_from('<HH', data, pe+4)
    if machine != 0x14c:
        raise ValueError('The matching fixture must be 32-bit x86.')
    headers = pe+24+struct.unpack_from('<H', data, pe+20)[0]
    if headers+count*40 > len(data):
        raise ValueError('Truncated PE sections.')
    for index in range(count):
        entry = headers+index*40
        if data[entry:entry+8].rstrip(b'\0') == name:
            size, start = struct.unpack_from('<II', data, entry+16)
            if start+size > len(data):
                raise ValueError('Truncated PE section data.')
            return data[start:start+size]
    raise ValueError(f'Missing section {name!r}.')


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + '\n')


def read_va(path, address, size):
    if address < 0 or size < 0:
        raise ValueError('Invalid PE address range.')
    data = Path(path).read_bytes()
    if len(data) < 64 or data[:2] != b'MZ':
        raise ValueError('Truncated PE image.')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if pe+56 > len(data) or data[pe:pe+4] != b'PE\0\0':
        raise ValueError('Invalid PE header.')
    if struct.unpack_from('<H', data, pe+4)[0] != 0x14c:
        raise ValueError('Expected a 32-bit x86 matching image.')
    if struct.unpack_from('<H', data, pe+24)[0] != 0x10b:
        raise ValueError('Expected a PE32 matching image.')
    base = struct.unpack_from('<I', data, pe+52)[0]
    headers = pe+24+struct.unpack_from('<H', data, pe+20)[0]
    count = struct.unpack_from('<H', data, pe+6)[0]
    if headers+count*40 > len(data):
        raise ValueError('Truncated PE sections.')
    for index in range(count):
        entry = headers+40*index
        rva, length, offset = struct.unpack_from('<III', data, entry+12)
        relative = address-base-rva
        if 0 <= relative and relative+size <= length and offset+length <= len(data):
            return data[offset+relative:offset+relative+size]
    raise ValueError('Address is outside initialized PE sections.')


class Toolchain:
    def __init__(self, args):
        if not args.compiler:
            raise ValueError('Set --compiler or BEACHLIFE_MSVC6 to the VC6 SP4 directory.')
        self.compiler = Path(args.compiler).resolve() / 'Bin'
        self.decomp_root = getattr(args, 'decomp_root', ROOT / 'decomp')
        self.output = args.output.resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.environment = os.environ.copy()
        self.timeout = getattr(args, 'timeout', 60)
        self.prefix = args.prefix.resolve()
        if os.name != 'nt':
            self.environment.update(WINEPREFIX=str(self.prefix), WINEDEBUG='-all',
                                    WINEDLLOVERRIDES='mscoree,mshtml=;winedbg.exe=d')
        pins = json.loads((self.decomp_root / 'msvc6-sp4.json').read_text())
        for component in pins['components']:
            if digest(self.compiler / component['file']) != component['sha256']:
                raise ValueError(f"Compiler component mismatch: {component['file']}")
        program = shutil.which(args.reccmp)
        if not program:
            raise ValueError('Install decomp/requirements.txt and set --reccmp to reccmp-reccmp.')
        self.reccmp = str(Path(program).resolve())
        version = self.run([self.reccmp, '--version'], self.output)
        if version.strip() != 'reccmp-reccmp 0.1.7':
            raise ValueError(f'Expected reccmp 0.1.7, got {version.strip()}')

    def run(self, command, cwd):
        result = subprocess.run(command, cwd=cwd, env=self.environment, capture_output=True,
                                text=True, errors='replace', timeout=self.timeout)
        output = result.stdout + result.stderr
        if result.returncode:
            raise RuntimeError(f"Command failed ({result.returncode}): {command[0]}\n{output}")
        return output

    def native(self, path):
        path = Path(path).resolve()
        if os.name == 'nt':
            return str(path)
        # The dedicated Wine prefix uses Wine's standard Z: mapping to /.
        if (self.prefix / 'dosdevices/z:').resolve() != Path('/'):
            raise ValueError('Initialize the dedicated Wine prefix with wineboot before building.')
        return 'Z:' + str(path).replace('/', '\\')

    @staticmethod
    def response(path, arguments):
        if any('"' in arg or '\n' in arg or '\r' in arg for arg in arguments):
            raise ValueError('Unsupported quote/newline in compiler argument.')
        path.write_text('\n'.join('"' + arg + '"' for arg in arguments) + '\n')

    def runtime_library(self, folder, exports=()):
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.decomp_root / 'msvcrt.def', folder / 'msvcrt.def')
        if exports:
            (folder / 'msvcrt.def').write_text(runtime_definition(
                (self.decomp_root / 'msvcrt.def').read_text(), exports))
        command = [str(self.compiler / 'LIB.EXE'), '/nologo', '/machine:IX86',
                   '/def:msvcrt.def', '/out:msvcrt-import.lib']
        log = self.run(command if os.name == 'nt' else ['wine', *command], folder)
        (folder / 'imports.log').write_text(log)
        return 'msvcrt-import.lib'

    def build(self, folder, sources, name, extra_link=(), extra_compile=(), source_flags=None,
              anchor_symbols=None, source_includes=None):
        folder.mkdir(parents=True, exist_ok=True)
        objects, logs = [], []
        for source in sources:
            obj = source.stem + '.obj'
            if obj in objects:
                raise ValueError('Matching source basenames must be unique.')
            objects.append(obj)
            options = list((source_flags or {}).get(source, ()))
            packaged = '/Gy-' not in options
            # VC6 does not accept /Gy-, and /O2 implicitly enables /Gy.
            # /Ox retains speed optimization without packaging functions into
            # COMDATs, so an audited identity can remain distinct under /OPT:ICF.
            if not packaged:
                options.remove('/Gy-')
            flags = ['/nologo', '/c', '/O2' if packaged else '/Ox', '/Ob0', '/Zi', '/Gd',
                     *(['/Gy'] if packaged else []),
                     '/Fdcompile.pdb', '/Fo' + obj,
                     *('/I' + self.native(path) for path in (source_includes or {}).get(source, ())),
                     *extra_compile,
                     *options, self.native(source)]
            self.response(folder / 'compile.rsp', flags)
            command = [str(self.compiler / 'CL.EXE'), '@compile.rsp']
            logs.append(self.run(command if os.name == 'nt' else ['wine', *command], folder))
            if source in (anchor_symbols or {}):
                expected = anchor_symbols[source]
                for symbol in ([expected] if isinstance(expected, str) else expected):
                    verify_comparison_anchor_object(folder / obj, symbol)
        flags = ['/nologo', '/out:' + name + '.exe', '/pdb:' + name + '.pdb', '/debug',
                 '/pdbtype:sept', '/incremental:no', '/opt:ref', '/opt:icf',
                 '/entry:fixture_entry', '/subsystem:console', '/machine:I386',
                 '/nodefaultlib', '/map:' + name + '.map', *extra_link, *objects]
        self.response(folder / 'link.rsp', flags)
        command = [str(self.compiler / 'LINK.EXE'), '@link.rsp']
        logs.append(self.run(command if os.name == 'nt' else ['wine', *command], folder))
        (folder / 'build.log').write_text(''.join(logs))
        return folder / (name + '.exe'), folder / (name + '.pdb')

    def compare(self, original, binary, pdb, source, report):
        report.parent.mkdir(parents=True, exist_ok=True)
        output = self.run([self.reccmp, '--paths', str(original), str(binary), str(pdb),
                           str(source), '--json', str(report), '--no-color'], ROOT)
        report.with_suffix('.log').write_text(output)
        return json.loads(report.read_text())


def pe_imports(path):
    data = Path(path).read_bytes()
    # Reuse the bounded PE reader before following the import directory.
    section(path, b'.text')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if pe+132 > len(data) or struct.unpack_from('<H', data, pe+24)[0] != 0x10b:
        raise ValueError('Expected a complete PE32 optional header.')
    base = struct.unpack_from('<I', data, pe+52)[0]
    directory = struct.unpack_from('<I', data, pe+128)[0]
    if not directory:
        return {}
    def read(rva, count):
        return read_va(path, base+rva, count)
    def string(rva):
        value = bytearray()
        for index in range(4096):
            char = read(rva+index, 1)
            if char == b'\0':
                return value.decode('ascii')
            value.extend(char)
        raise ValueError('Unterminated PE import name.')
    result = {}
    for index in range(4096):
        lookup, timestamp, chain, name, address = struct.unpack('<5I', read(directory+index*20, 20))
        if not any((lookup, timestamp, chain, name, address)):
            return result
        symbols = result.setdefault(string(name), {})
        for slot in range(65536):
            value, = struct.unpack('<I', read((lookup or address)+slot*4, 4))
            if not value:
                break
            symbol = f'ordinal:{value & 0xffff}' if value & 0x80000000 else string(value+2)
            symbols[symbol] = hex(base+address+slot*4)
        else:
            raise ValueError('Unterminated PE import table.')
    raise ValueError('Unterminated PE import directory.')


def pe_base_relocations(path):
    """Sorted virtual addresses of the 32-bit operands a PE32 image relocates."""
    data = Path(path).read_bytes()
    section(path, b'.text')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if pe+168 > len(data) or struct.unpack_from('<H', data, pe+24)[0] != 0x10b:
        raise ValueError('Expected a complete PE32 optional header.')
    base = struct.unpack_from('<I', data, pe+52)[0]
    rva, size = struct.unpack_from('<II', data, pe+160)
    if struct.unpack_from('<I', data, pe+116)[0] <= 5 or not rva or not size:
        return []
    table = read_va(path, base+rva, size)
    result, position = [], 0
    while position < size:
        if position+8 > size:
            raise ValueError('Truncated PE base relocation block.')
        page, length = struct.unpack_from('<II', table, position)
        if length < 8 or length % 2 or position+length > size:
            raise ValueError('Invalid PE base relocation block.')
        for offset in range(position+8, position+length, 2):
            entry, = struct.unpack_from('<H', table, offset)
            if entry >> 12 == 3:
                result.append(base+page+(entry & 0xfff))
            elif entry >> 12:
                raise ValueError(f'Unsupported PE base relocation type {entry >> 12}.')
        position += length
    return sorted(result)


def map_public_names(path):
    """Every public and static name of a LINK map, by rebuilt virtual address."""
    names = {}
    for line in Path(path).read_text(errors='replace').splitlines():
        parts = line.split()
        if len(parts) >= 3 and ':' in parts[0] and re.fullmatch(r'[0-9a-fA-F]{8}', parts[2]):
            names.setdefault(int(parts[2], 16), set()).add(parts[1])
    return names


# Code identities that may be credited through a folded alias, and the data or
# code identities a relocated operand of such an alias may name.
FOLDED_ALIAS_TYPES = ('function', 'library')
OPERAND_IDENTITY_TYPES = ('function', 'library', 'global')


def relocated_operand_identities(original, binary, rows, publics):
    """Name the targets of absolute operands: an import slot by DLL and symbol,
    otherwise the exact CSV identity (original) or LINK map names (rebuilt)."""
    def slots(path):
        return {int(slot, 16): f'import:{dll.lower()}!{name}'
                for dll, names in pe_imports(path).items() for name, slot in names.items()}
    original_slots, rebuilt_slots = slots(original), slots(binary)
    original_symbols = {int(row['address'], 16): 'symbol:' + row['symbol'] for row in rows
                        if row.get('type') in OPERAND_IDENTITY_TYPES and row.get('symbol')}
    def original_identity(value):
        return original_slots.get(value) or original_symbols.get(value)
    def rebuilt_identities(value):
        found = {'symbol:' + name for name in publics.get(value, ())}
        if value in rebuilt_slots:
            found.add(rebuilt_slots[value])
        return found
    return original_identity, rebuilt_identities


def compare_relocated_alias(original_code, rebuilt_code, original_address, rebuilt_address,
                            relocations, relative, original_identity, rebuilt_identities):
    """Relocation-normalized comparison of one folded alias body.

    Every byte outside the operands that LINK resolves must be identical, so both
    sides decode to the same instructions. Absolute operands are the 32-bit
    operands the rebuilt image relocates; relative call or jump operands are the
    REL32 relocations of the alias's own COFF function. Each operand must name the
    same identity on both sides (the original has no relocations; its operand is
    resolved by value). Returns the operand list, or None when anything differs
    or cannot be identified."""
    size = len(rebuilt_code)
    if len(original_code) != size:
        return None
    first = bisect.bisect_left(relocations, rebuilt_address-3)
    last = bisect.bisect_left(relocations, rebuilt_address+size)
    sites = sorted([(site-rebuilt_address, False) for site in relocations[first:last]] +
                   [(offset, True) for offset in relative])
    operands, position = [], 0
    for offset, is_relative in sites:
        # An operand that crosses the extent or another operand is not comparable.
        if offset < position or offset+4 > size:
            return None
        if original_code[position:offset] != rebuilt_code[position:offset]:
            return None
        values = [struct.unpack_from('<i' if is_relative else '<I', code, offset)[0]
                  for code in (original_code, rebuilt_code)]
        if is_relative:
            values = [(start+offset+4+value) & 0xffffffff
                      for start, value in zip((original_address, rebuilt_address), values)]
        identity = original_identity(values[0])
        if identity is None or identity not in rebuilt_identities(values[1]):
            return None
        operands.append({'offset': offset, 'identity': identity, **({'relative': True} if is_relative else {})})
        position = offset+4
    if original_code[position:] != rebuilt_code[position:]:
        return None
    return operands


def folded_relative_operands(path, symbol, rebuilt_code):
    """REL32 operand offsets of one folded alias, read from its own COFF function.

    Identical-code folding merges only identical sections with identical
    relocations, so that function must be the rebuilt body byte for byte apart
    from its relocated operands; otherwise nothing is returned."""
    code, relocations = comparison_operand_coff(path, symbol)
    if len(code) < len(rebuilt_code):
        return []
    masked = [bytearray(code[:len(rebuilt_code)]), bytearray(rebuilt_code)]
    for offset, _, _, _ in relocations:
        for data in masked:
            data[offset:offset+4] = bytes(len(data[offset:offset+4]))
    if masked[0] != masked[1]:
        return []
    return [offset for offset, kind, _, _ in relocations if kind == 0x14 and offset < len(rebuilt_code)]


def folded_alias_objects(folder, linked, mapped, symbol):
    """Linked objects that define a folded alias's own symbol as a code function.

    The LINK map names the object whose section identical-code folding kept,
    which can be another folded symbol's object; then every linked object that
    defines this symbol is a candidate instead."""
    objects = [line.strip('"') for line in linked if re.fullmatch(r'"[^\\/:"]+\.obj"', line)]
    def defines(name):
        try:
            verify_comparison_anchor_object(folder / name, symbol)
        except (OSError, ValueError):
            return False
        return True
    if objects.count(mapped) == 1 and defines(mapped):
        return [mapped]
    return [name for name in objects if name != mapped and defines(name)]


def stdio_fixture(tool):
    folder = tool.output / 'stdio'
    library = tool.runtime_library(folder)
    binary, pdb = tool.build(folder, [ROOT / 'decomp/fixtures/stdio.cpp'], 'stdio',
                            [library], ['/MD', '/I' + tool.native(tool.compiler.parent / 'Include')])
    imports = pe_imports(binary)
    expected = {'fopen', 'fclose', 'fseek', 'fgetpos'}
    if set(imports) != {'MSVCRT.dll'} or set(imports['MSVCRT.dll']) != expected:
        raise ValueError(f'Unexpected stdio imports: {imports}')
    obj = (folder / 'stdio.obj').read_bytes()
    if any(('__imp__' + name + '\0').encode() not in obj for name in expected):
        raise ValueError('The stdio fixture does not use the expected x86 cdecl imports.')
    result = {'imports': imports, 'fpos_t_bytes': 8, 'pdb_created': pdb.is_file(),
              'calling_convention': 'x86 cdecl imports from pinned STDIO.H; COFF names verified',
              'library': 'Generated by pinned LIB.EXE from decomp/msvcrt.def',
              'scope': 'Generated linkage fixture; no retail binary or SDK library copied.'}
    save(tool.output / 'stdio-result.json', result)
    print(json.dumps(result, indent=2))


def platform_fixture(tool):
    """Compile SDK declarations and verify both stdcall ABI and PE export names."""
    specification = json.loads((ROOT / 'decomp/win32-imports.json').read_text())
    if (specification['schema'], specification['architecture'],
            specification['calling_convention']) != (1, 'x86', 'stdcall'):
        raise ValueError('Unsupported platform import specification.')
    headers = specification['headers_sha256']
    for name, expected in headers.items():
        if digest(tool.compiler.parent / 'Include' / name) != expected:
            raise ValueError(f'Platform header mismatch: {name}')
    folder = tool.output / 'platform'
    libraries = []
    adjustments = {}
    for dll, symbols in specification['libraries'].items():
        library, changed = stdcall_import_library(tool, folder, dll, symbols)
        libraries.append(library.name)
        adjustments[dll] = changed
    source = ROOT / 'decomp/fixtures/platform.cpp'
    binary, pdb = tool.build(folder, [source], 'platform', libraries,
                            ['/MD', '/G6', '/I' + tool.native(tool.compiler.parent / 'Include')])
    symbols = coff_import_symbols(folder / 'platform.obj')
    expected_symbols = sorted(f'__imp__{name}@{size}'
                              for functions in specification['libraries'].values()
                              for name, size in functions.items())
    if symbols != expected_symbols:
        raise ValueError(f'Platform fixture has unexpected stdcall references: {symbols}')
    imports = pe_imports(binary)
    expected_imports = sorted((dll, name) for dll, names in specification['libraries'].items()
                              for name in names)
    actual_imports = sorted((dll, name) for dll, names in imports.items() for name in names)
    if actual_imports != expected_imports:
        raise ValueError(f'Platform fixture has unexpected PE imports: {imports}')
    result = {'imports': imports, 'coff_import_symbols': symbols,
              'headers_sha256': headers, 'pdb_created': pdb.is_file(),
              'name_mode_adjustments': adjustments,
              'fixture_sha256': digest(source), 'binary_sha256': digest(binary),
              'scope': 'Generated compile/link fixture only; never executed. No SDK library code copied.'}
    save(tool.output / 'platform-result.json', result)
    print(json.dumps(result, indent=2))


def fixture(tool):
    folder = tool.output / 'fixture'
    folder.mkdir(exist_ok=True)
    source = folder / 'fixture.cpp'
    shutil.copy2(ROOT / 'decomp/fixtures/fixture.cpp', source)
    binary, pdb = tool.build(folder, [source], 'fixture')
    first = section(binary, b'.text')
    tool.build(folder, [source], 'fixture')
    if first != section(binary, b'.text'):
        raise ValueError('Repeated compilation changed the fixture machine code.')
    same = tool.compare(binary, binary, pdb, folder, folder / 'self.json')
    changed = tool.output / 'changed'
    changed.mkdir(exist_ok=True)
    altered = changed / 'fixture.cpp'
    altered.write_text(source.read_text().replace('0x51a9u', '0x51aau'))
    different, other_pdb = tool.build(changed, [altered], 'fixture')
    report = tool.compare(binary, different, other_pdb, changed, changed / 'different.json')
    original_matches = {row['name']: row['matching'] for row in same['data']}
    changed_matches = {row['name']: row['matching'] for row in report['data']}
    if original_matches.get('fixture_mix') != 1 or original_matches.get('fixture_entry') != 1:
        raise ValueError('Synthetic fixture does not self-match.')
    if not 0 < changed_matches.get('fixture_mix', 1) < 1:
        raise ValueError('Comparator did not detect the deliberate code change.')
    result = {'compiler': 'VC6 SP4 / C2 12.0.8799.0', 'reccmp': '0.1.7',
              'repeat_text_identical': True, 'text_sha256': hashlib.sha256(first).hexdigest(),
              'self_match': original_matches, 'changed_match': changed_matches,
              'scope': 'Generated fixture only; not a game matching result.'}
    save(tool.output / 'fixture-result.json', result)
    print(json.dumps(result, indent=2))


def prepare_game_source(args):
    pin = json.loads(SOURCE_PIN.read_text())
    if not isinstance(pin, dict) or set(pin) != {'revision'}:
        raise ValueError('The reconstructed source pin must contain only a revision.')
    output = args.output.resolve() / 'prepared'
    prepare(ROOT, output, names=(), decomp_revision=pin['revision'], decomp_profile='matching')
    args.decomp_root = output / 'beachlife-decomp'
    args.prepared_manifest = output / 'beachlife-decomp.json'
    args.decomp_revision = pin['revision']
    if args.source is None:
        args.source = args.decomp_root / 'src'


def registration_files(metadata, directory, pattern):
    """Keep legacy inputs first, then address-keyed additions in filename order."""
    folder = metadata / directory
    no_symlinks(folder, metadata)
    if not folder.exists():
        return []
    if not folder.is_dir():
        raise ValueError(f'Invalid matching registration directory: {folder}')
    files = sorted(folder.iterdir())
    for path in files:
        no_symlinks(path, metadata)
        if not path.is_file() or not re.fullmatch(pattern, path.name):
            raise ValueError(f'Invalid matching registration file: {path}')
    return files


def game_metadata_paths(metadata):
    return [metadata / 'metadata.csv',
            *registration_files(metadata, 'metadata.d', r'[0-9a-f]{8}\.csv')]


def game_metadata_rows(metadata):
    rows, seen = [], {}
    paths = game_metadata_paths(metadata)
    for index, path in enumerate(paths):
        with path.open(newline='') as stream:
            reader = csv.DictReader(stream)
            if index and reader.fieldnames != ['address', 'type', 'size', 'symbol']:
                raise ValueError(f'Matching metadata fragment needs address,type,size,symbol: {path}')
            for row in reader:
                address = int(row['address'], 16)
                if len(paths) > 1 and address in seen:
                    # Parallel registrations can each name a callee they share;
                    # only the same identity may appear twice.
                    if (seen[address]['type'], seen[address]['size'], seen[address]['symbol']) != (
                            row['type'], row['size'], row['symbol']):
                        raise ValueError(f'Duplicate matching metadata address: {row["address"]}')
                    continue
                seen[address] = row
                rows.append(row)
    return rows


def merge_target_fragments(metadata, target):
    lists = ('functions', 'library_functions', 'unclassified_functions', 'comparison_anchors',
             'comparison_lifetime_anchors', 'comparison_data_anchors', 'comparison_global_operands',
             'comparison_equivalent_copies', 'comparison_vendor_identities', 'comparison_literal_copies', 'stlport_sources',
             'runtime_cdecl_imports', 'runtime_old_names')
    mappings = ('source_compile_options', 'stdcall_imports', 'runtime_stdcall_imports')
    # An empty option list in the base target pins nothing: one registration
    # crediting a body of that shared source may set its options once.
    options = target.get('source_compile_options', {})
    open_options = {name for name, flags in options.items() if flags == []} if isinstance(options, dict) else set()
    for path in registration_files(metadata, 'targets/beachlife-uk-1.1.d', r'[0-9a-f]{8}\.json'):
        fragment = json.loads(path.read_text())
        if not isinstance(fragment, dict) or not fragment or set(fragment) - set(lists + mappings):
            raise ValueError(f'Unsupported matching target fragment: {path}')
        for key, value in fragment.items():
            if key in lists:
                if not isinstance(value, list) or not isinstance(target.get(key, []), list):
                    raise ValueError(f'{key} must be a list in matching target fragment: {path}')
                existing = target.setdefault(key, [])
                if key in ('comparison_anchors', 'comparison_lifetime_anchors', 'comparison_data_anchors', 'comparison_equivalent_copies',
                           'comparison_vendor_identities', 'runtime_cdecl_imports', 'runtime_old_names'):
                    # A callee anchor or CRT import shared by parallel registrations
                    # is kept once; a different anchor at its address still fails later.
                    value = [item for index, item in enumerate(value)
                             if item not in existing and item not in value[:index]]
                existing.extend(value)
            else:
                if not isinstance(value, dict) or not isinstance(target.get(key, {}), dict):
                    raise ValueError(f'{key} must be a mapping in matching target fragment: {path}')
                existing = target.setdefault(key, {})
                duplicates = existing.keys() & value.keys()
                if key == 'source_compile_options':
                    duplicates -= open_options
                    open_options -= value.keys()
                if duplicates:
                    raise ValueError(f'Duplicate {key} entries in matching target fragment: {path}')
                existing.update(value)
    drop_superseded_anchors(metadata, target)


def drop_superseded_anchors(metadata, target):
    """Let a matched body replace an anchor that a parallel registration kept for it."""
    for key in ('comparison_anchors', 'comparison_lifetime_anchors'):
        drop_superseded(metadata, target, key)


def drop_superseded(metadata, target, key):
    anchors = target.get(key)
    if not isinstance(anchors, list) or not anchors:
        return
    def identity(item):
        if isinstance(item, dict) and re.fullmatch(r'0x[0-9a-fA-F]{1,8}', str(item.get('address'))):
            return int(item['address'], 16), item.get('size')
        return None
    credited = {identity(item) for group in ('functions', 'library_functions', 'unclassified_functions')
                for item in (target.get(group) if isinstance(target.get(group), list) else [])} - {None}
    symbols = {(int(row['address'], 16), row['symbol']) for row in game_metadata_rows(metadata)}
    def superseded(item):
        # Only the same address, extent and symbol; anything else still fails validation.
        found = identity(item)
        return found in credited and (found[0], item.get('symbol')) in symbols
    target[key] = [item for item in anchors if not superseded(item)]


def game_source_compile_options(target, sources):
    """Resolve qualified options to unique game or support source files."""
    configured = target.get('source_compile_options', {})
    if not isinstance(configured, dict):
        raise ValueError('source_compile_options must be a source-basename mapping.')
    available = {}
    for source in sources:
        if source.name in available or not source.is_file():
            raise ValueError('Matching source basenames must identify unique files.')
        available[source.name] = source
    result = {}
    for name, flags in configured.items():
        if (not isinstance(name, str) or
                not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*\.cpp', name) or
                name not in available):
            raise ValueError('Compiler options must name an existing game or support source basename.')
        if (not isinstance(flags, list) or any(not isinstance(flag, str) for flag in flags) or
                len(flags) != len(set(flags)) or any(flag not in ('/GX', '/Ob1', '/Gy-') for flag in flags)):
            raise ValueError('Source compiler options must be unique entries from /GX, /Ob1 and /Gy-.')
        result[available[name]] = flags.copy()
    return result


def game_stlport_sources(target, sources):
    """Opt in complete translation units, including their retention fixtures."""
    configured = target.get('stlport_sources', [])
    if (not isinstance(configured, list) or any(not isinstance(name, str) for name in configured) or
            len(configured) != len(set(configured))):
        raise ValueError('stlport_sources must be a list of unique source basenames.')
    available = {}
    for source in sources:
        if source.name in available or not source.is_file():
            raise ValueError('Matching source basenames must identify unique files.')
        available[source.name] = source
    for name in configured:
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*\.cpp', name) or name not in available:
            raise ValueError('STLport must name an existing game, support or fixture source basename.')
    return [available[name] for name in sorted(configured)]


# VC6's program database accepts a limited number of modules (LNK1140), and
# every registration adds a retention fixture object. Fixtures with the same
# compile profile, the same #include lines (so every member preprocesses
# exactly as it would alone: a <windows.h> macro such as FindText cannot rename
# another member's call) and one 64 KiB range of original addresses therefore
# share a generated unit that #includes them. A new registration changes only
# its own group, and compile errors still name the fixture.
FIXTURE_GROUP_SPAN = 0x10000
FIXTURE_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*([<"][^>"]+[>"])', re.M)
# A fixture that declares anything at file scope (types, typedefs, statics,
# namespaces, macros or pragmas) could clash with another fixture of its
# group, so it keeps its own object.
FIXTURE_STANDALONE = re.compile(
    r'^[ \t]*(?:static|namespace|using|struct|class|union|enum|typedef|template|#[ \t]*(?:define|undef|pragma))\b',
    re.M)


def fixture_groups(fixtures, stlport_units, folder):
    """Return (standalone fixtures, generated group units, STLport group units, records).

    A unit includes its fixtures by name; compile it with their folder as an
    include directory, so the generated text does not depend on the checkout.
    """
    stlport = set(stlport_units)
    standalone, buckets = [], {}
    for path in fixtures:
        address = re.fullmatch(r'fixture_([0-9a-f]{8})\.cpp', path.name)
        if not address:
            raise ValueError(f'Unexpected retention fixture name: {path.name}')
        text = path.read_text(encoding='utf-8')
        if FIXTURE_STANDALONE.search(text):
            standalone.append(path)
            continue
        key = ('stlport' if path in stlport else 'plain', int(address[1], 16) // FIXTURE_GROUP_SPAN,
               tuple(FIXTURE_INCLUDE.findall(text)))
        buckets.setdefault(key, []).append(path)
    group_folder = folder / 'fixture-groups'
    group_folder.mkdir(parents=True, exist_ok=True)
    expected = set()
    units, stlport_groups, records = [], [], []
    for (profile, bucket, includes), members in sorted(buckets.items()):
        tag = hashlib.sha256('\n'.join(includes).encode()).hexdigest()[:8]
        unit = group_folder / f'fixture_group_{profile}_{bucket * FIXTURE_GROUP_SPAN:08x}_{tag}.cpp'
        members = sorted(members, key=lambda path: path.name)
        text = ('// Generated retention fixture group; one #include per fixture.\n' +
                ''.join(f'#include "{path.name}"\n' for path in members))
        # Rewrite only on change, so an unchanged group keeps its timestamp.
        if not unit.is_file() or unit.read_text(encoding='utf-8') != text:
            unit.write_text(text, encoding='utf-8')
        expected.add(unit.name)
        units.append(unit)
        if profile == 'stlport':
            stlport_groups.append(unit)
        records.append({'unit': unit.name, 'includes': list(includes), 'fixtures': [path.name for path in members]})
    for stale in group_folder.glob('*.cpp'):
        if stale.name not in expected:
            stale.unlink()
    return standalone, units, stlport_groups, records


def game_stdcall_imports(target):
    """Resolve opt-in DLL export policies without changing the CRT import route."""
    configured = target.get('stdcall_imports', {})
    if not isinstance(configured, dict):
        raise ValueError('stdcall_imports must be a DLL mapping.')
    result = {}
    names = {'msvcrt.dll'}
    for dll, policy in configured.items():
        # Ordinal imports (export_names "ordinal") also map each symbol to its ordinal.
        keys = {'export_names', 'symbols'} | ({'ordinals'} if isinstance(policy, dict) and
                                              policy.get('export_names') == 'ordinal' else set())
        if not isinstance(policy, dict) or set(policy) != keys:
            raise ValueError('Each stdcall DLL requires export_names and symbols only '
                             '(and ordinals for ordinal imports).')
        validate_stdcall_imports(dll, policy['symbols'], policy['export_names'], policy.get('ordinals'))
        if dll.lower() in names:
            raise ValueError('Duplicate or reserved stdcall DLL basename.')
        names.add(dll.lower())
        result[dll] = {'export_names': policy['export_names'],
                       'symbols': dict(sorted(policy['symbols'].items()))}
        if 'ordinals' in policy:
            result[dll]['ordinals'] = dict(sorted(policy['ordinals'].items()))
    return dict(sorted(result.items()))


def verify_stdcall_pe_imports(binary, configured, exact):
    """Check actual PE names, not only matching tool labels or COFF symbols."""
    if not configured:
        return {}
    imports = pe_imports(binary)
    verified = {}
    for dll, policy in configured.items():
        expected = stdcall_export_names(policy['symbols'], policy['export_names'], policy.get('ordinals'))
        actual = imports.get(dll, {})
        if not expected <= set(actual) or (exact and set(actual) != expected):
            raise ValueError(f'Stdcall PE import identity mismatch for {dll}.')
        verified[dll] = {name: actual[name] for name in sorted(expected)}
    return verified


def game_runtime_stdcall_imports(target):
    """Opt into the evidenced VC6 throw ABI without changing the cdecl CRT route."""
    configured = target.get('runtime_stdcall_imports', {})
    if (not isinstance(configured, dict) or
            any(name != '_CxxThrowException' or type(count) is not int or count != 8
                for name, count in configured.items())):
        raise ValueError('Only the observed _CxxThrowException runtime stdcall import is supported.')
    return dict(configured)


def game_runtime_cdecl_imports(target):
    """Undecorated CRT functions a registration needs from the generated import library."""
    configured = target.get('runtime_cdecl_imports', [])
    if (not isinstance(configured, list) or
            any(not isinstance(name, str) or not re.fullmatch(r'_{0,2}[A-Za-z][A-Za-z0-9_]*', name)
                for name in configured) or len(configured) != len(set(configured))):
        raise ValueError('runtime_cdecl_imports must list unique undecorated MSVCRT function names.')
    return sorted(configured)


def game_runtime_old_names(target):
    """VC6 old CRT names (oldnames.lib aliases) a registration calls, such as stricmp for _stricmp."""
    configured = target.get('runtime_old_names', [])
    if (not isinstance(configured, list) or
            any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', name)
                for name in configured) or len(configured) != len(set(configured))):
        raise ValueError('runtime_old_names must list unique undecorated old CRT names.')
    return sorted(configured)


def verify_runtime_old_names(original, configured):
    """An old name only aliases an export the retail image imports as _<name> from MSVCRT.dll."""
    if not configured:
        return {}
    actual = pe_imports(original).get('MSVCRT.dll', {})
    missing = [name for name in configured if '_' + name not in actual or name in actual]
    if missing:
        raise ValueError(f'The original does not import only the underscore form of {", ".join(missing)}.')
    return {name: {'_' + name: actual['_' + name]} for name in configured}


def verify_runtime_cdecl_imports(original, configured):
    """Never invent an import: the retail image must import each name from MSVCRT.dll."""
    if not configured:
        return {}
    actual = pe_imports(original).get('MSVCRT.dll', {})
    missing = [name for name in configured if name not in actual]
    if missing:
        raise ValueError(f'The original does not import {", ".join(missing)} from MSVCRT.dll.')
    return {name: actual[name] for name in configured}


def runtime_definition(text, exports):
    """Append missing names to the EXPORTS of the prepared module definition."""
    lines = text.splitlines()
    if 'EXPORTS' not in (line.strip() for line in lines):
        raise ValueError('The prepared msvcrt.def has no EXPORTS section.')
    present = {line.split()[0] for line in lines[[line.strip() for line in lines].index('EXPORTS') + 1:]
               if line.strip()}
    return '\n'.join([*lines, *('    ' + name for name in exports if name not in present)]) + '\n'


def verify_runtime_original_imports(binary, configured):
    if not configured:
        return {}
    actual = pe_imports(binary).get('MSVCRT.dll', {})
    if not set(configured) <= set(actual):
        raise ValueError('Original runtime PE import identity mismatch.')
    return actual


def verify_runtime_compiled_imports(binary, configured, original):
    if not configured:
        return {}
    actual = pe_imports(binary).get('MSVCRT.dll', {})
    if not set(actual) <= set(original):
        raise ValueError('Rebuilt runtime PE imports contain an unverified identity.')
    # VC6 can retain an undefined COFF throw symbol after removing its catch
    # code. LINK resolves that symbol but discards the unused import. Absence
    # here is recorded; it is not evidence of an executed runtime dependency.
    return {'linked': {name: actual[name] for name in sorted(configured) if name in actual},
            'omitted': sorted(set(configured) - set(actual))}


ANCHOR_IDENTIFIER = r'[A-Za-z_][A-Za-z_0-9]*'
ANCHOR_NAME = ANCHOR_IDENTIFIER + r'(?:::' + ANCHOR_IDENTIFIER + r')*'
ANCHOR_INTEGERS = ('char', 'signed char', 'unsigned char', 'short', 'unsigned short',
                   'int', 'unsigned int', 'long', 'unsigned long')
ANCHOR_SCALARS = (*ANCHOR_INTEGERS, 'bool', 'float', 'double')
# These tokens cannot be a typedef/class name in the deliberately small grammar.
ANCHOR_KEYWORDS = set(('void bool char short int long signed unsigned float double const volatile '
                       'auto class struct union enum typename template decltype static extern register '
                       'mutable inline virtual friend typedef operator new delete return __cdecl '
                       '__stdcall __fastcall __thiscall').split())


def anchor_named_type(value):
    return (isinstance(value, str) and re.fullmatch(ANCHOR_NAME, value) is not None and
            not (set(value.split('::')) & ANCHOR_KEYWORDS))


def anchor_type(value):
    """Allow scalar/named values, const, up to two pointers, and lvalue references.

    Callback parameters use a header typedef or the separate structured shape.
    Declarators, templates, arrays, defaults and expressions are intentionally
    excluded; this is not a C++ parser.
    """
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(const )?(' + ANCHOR_NAME + r'|unsigned (?:char|short|int|long)|signed char)'
                         r'((?:\*(?: const)?){0,2})(&?)', value)
    if not match:
        return None
    base, pointers, reference = match[2], match[3], match[4]
    if base not in (*ANCHOR_SCALARS, 'void') and not anchor_named_type(base):
        return None
    if base == 'void' and not pointers:
        return None
    return base, pointers, reference


def anchor_parameter(parameter, name=''):
    """Render only a simple type or a bounded, non-nested callback declarator."""
    if anchor_type(parameter) is not None:
        return parameter + (' ' + name if name else '')
    if (not isinstance(parameter, dict) or
            set(parameter) != {'return_type', 'parameters', 'calling_convention'} or
            parameter['calling_convention'] not in ('__cdecl', '__stdcall') or
            not isinstance(parameter['parameters'], list) or len(parameter['parameters']) > 16 or
            not all(anchor_type(value) is not None for value in parameter['parameters'])):
        return None
    result = parameter['return_type']
    parsed = anchor_type(result)
    if not (result == 'void' or result in ANCHOR_SCALARS or
            (parsed is not None and parsed[1] and not parsed[2])):
        return None
    return (f'{result} ({parameter["calling_convention"]} *{name})'
            f'({", ".join(parameter["parameters"])})')


def anchor_declaration(item):
    """Validate the signature shape; the compiler checks the shared declaration."""
    required = {'address', 'size', 'name', 'symbol', 'header', 'kind', 'return_type', 'parameters'}
    # stlport: true compiles the anchor like an stlport_sources translation
    # unit, for a header whose closure reaches the STLport allocator.
    optional = {'calling_convention', 'qualifier', 'stlport', 'aliases'}
    if (not isinstance(item, dict) or not required <= set(item) or set(item) - required - optional or
            item.get('stlport', True) is not True or not isinstance(item['kind'], str) or
            not anchor_named_type(item['name']) or not isinstance(item['return_type'], str)):
        return False
    kinds = ('void', 'null-pointer', 'false', 'integer', 'float', 'double', 'aggregate', 'null-callback')
    shape, separator, owner = item['kind'].rpartition('-')
    if not separator or shape not in kinds or owner not in ('member', 'function'):
        return False
    parts = item['name'].split('::')
    if owner == 'member':
        if (len(parts) < 2 or parts[-1] == parts[-2] or 'calling_convention' in item or
                item.get('qualifier', '') not in ('', 'const')):
            return False
    elif ('qualifier' in item or
          item.get('calling_convention', '__cdecl') not in ('__cdecl', '__stdcall', '__fastcall')):
        # Free anchors keep their header's convention; VC6 game callbacks
        # such as the scenery light updates are __fastcall.
        return False
    aliases = item.get('aliases', [])
    if (not isinstance(aliases, list) or ('aliases' in item and not aliases) or
            (aliases and owner != 'function') or
            any(not isinstance(alias, dict) or set(alias) != {'name', 'symbol'} or
                not anchor_named_type(alias['name']) or '::' in alias['name'] or
                not isinstance(alias['symbol'], str) or
                not re.fullmatch(r'(?:\?[^,\s]+|_[A-Za-z_][A-Za-z_0-9]*(?:@[0-9]+)?)', alias['symbol'])
                for alias in aliases)):
        return False
    result = item['return_type']
    parsed = anchor_type(result)
    returns = {'void': result == 'void',
               'null-pointer': parsed is not None and bool(parsed[1]) and not parsed[2],
               'false': result in ('bool', 'unsigned char'),
               'integer': result in ANCHOR_INTEGERS,
               'float': result == 'float', 'double': result == 'double',
               'aggregate': anchor_named_type(result),
               'null-callback': anchor_named_type(result)}
    return (returns[shape] and isinstance(item['parameters'], list) and
            len(item['parameters']) <= 16 and
            all(anchor_parameter(parameter) is not None for parameter in item['parameters']))


def verify_comparison_anchor_object(path, expected):
    """Require the exact defined function identity, not an undefined reference."""
    data = path.read_bytes()
    if len(data) < 20 or struct.unpack_from('<H', data)[0] != 0x14c:
        raise ValueError('Comparison anchor needs an x86 COFF object.')
    count_sections, = struct.unpack_from('<H', data, 2)
    offset, count = struct.unpack_from('<II', data, 8)
    optional_size, = struct.unpack_from('<H', data, 16)
    sections = 20 + optional_size
    strings = offset + count * 18
    if (optional_size or sections + count_sections * 40 > len(data) or
            offset < sections + count_sections * 40 or strings + 4 > len(data)):
        raise ValueError('Truncated comparison anchor COFF tables.')
    string_size, = struct.unpack_from('<I', data, strings)
    if string_size < 4 or strings + string_size > len(data):
        raise ValueError('Truncated comparison anchor COFF strings.')
    definitions, index = [], 0
    while index < count:
        entry = offset + index * 18
        auxiliary = data[entry + 17]
        if index + 1 + auxiliary > count:
            raise ValueError('Truncated comparison anchor COFF auxiliary records.')
        name = data[entry:entry + 8]
        if name[:4] == b'\0' * 4:
            start, = struct.unpack_from('<I', name, 4)
            if not 4 <= start < string_size:
                raise ValueError('Invalid comparison anchor COFF name offset.')
            end = data.find(b'\0', strings + start, strings + string_size)
            if end == -1:
                raise ValueError('Unterminated comparison anchor COFF name.')
            name = data[strings + start:end]
        else:
            name = name.rstrip(b'\0')
        section_number, symbol_type, storage = struct.unpack_from('<hHB', data, entry + 12)
        if name == expected.encode('ascii') and storage == 2 and section_number > 0:
            if section_number > count_sections:
                raise ValueError('Invalid comparison anchor COFF section.')
            section_header = sections + (section_number - 1) * 40
            flags, = struct.unpack_from('<I', data, section_header + 36)
            size, = struct.unpack_from('<I', data, section_header + 16)
            value, = struct.unpack_from('<I', data, entry + 8)
            if symbol_type != 0x20 or not flags & 0x20 or value >= size:
                raise ValueError('Comparison anchor symbol is not a defined code function.')
            definitions.append(name)
        index += 1 + auxiliary
    if len(definitions) != 1:
        raise ValueError(f'Comparison anchor must define exactly the declared symbol: {expected}')


def comparison_anchor_specs(metadata, target):
    """Validate unqualified address anchors separately from credited functions."""
    specs = target.get('comparison_anchors', [])
    if not isinstance(specs, list):
        raise ValueError('comparison_anchors must be a list.')
    if not specs:
        return []
    credited = [item for key in ('functions', 'library_functions', 'unclassified_functions')
                for item in target.get(key, [])]
    ranges = [(int(item['address'], 16), int(item['address'], 16) + item['size'])
              for item in credited]
    names = {item['name'] for item in credited}
    signatures = set()
    rows = game_metadata_rows(metadata)
    credited_addresses = {int(item['address'], 16) for item in credited}
    symbols = {row['symbol'] for row in rows if int(row['address'], 16) in credited_addresses}
    for item in specs:
        if (not anchor_declaration(item) or
                not isinstance(item.get('address'), str) or
                not re.fullmatch(r'0x[0-9a-fA-F]{1,8}', item['address']) or
                type(item.get('size')) is not int or item['size'] <= 0 or
                not isinstance(item.get('symbol'), str) or
                not re.fullmatch(r'(?:\?[^,\s]+|_[A-Za-z_][A-Za-z_0-9]*(?:@[0-9]+)?)', item['symbol']) or
                not isinstance(item.get('header'), str) or
                not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.h', item['header'])):
            raise ValueError('Unsupported comparison-only anchor declaration.')
        start, end = int(item['address'], 16), int(item['address'], 16) + item['size']
        # Overloads share a qualified name, but never a decorated identity or
        # range. Return types do not distinguish C++ overloads. The compiler
        # and the exact COFF symbol check remain authoritative for typedefs.
        signature = (item['name'], tuple(anchor_parameter(value) for value in item['parameters']),
                     item.get('qualifier', ''))
        if (end > 0x100000000 or item['name'] in names or item['symbol'] in symbols or
                signature in signatures or
                any(start < right and left < end for left, right in ranges)):
            raise ValueError('Comparison-only anchors must be distinct from credited functions and each other.')
        rows_at_address = [row for row in rows if int(row['address'], 16) == start]
        if (len(rows_at_address) != 1 or rows_at_address[0]['type'] != 'function' or
                rows_at_address[0]['size'] != str(item['size']) or
                rows_at_address[0]['symbol'] != item['symbol']):
            raise ValueError('Comparison-only anchor must match one explicit CSV identity.')
        ranges.append((start, end))
        signatures.add(signature)
        symbols.add(item['symbol'])
        for alias in item.get('aliases', []):
            alias_signature = (alias['name'], signature[1], signature[2])
            if (alias['name'] in names or alias['symbol'] in symbols or
                    alias_signature in signatures or
                    any(row['symbol'] == alias['symbol'] for row in rows)):
                raise ValueError('Comparison anchor aliases must have distinct unregistered identities.')
            signatures.add(alias_signature)
            symbols.add(alias['symbol'])
    return specs


def comparison_global_operand_specs(metadata, target):
    """Allow only explicit, instruction-scoped one-past-the-end array operands.

    The CSV keeps the real array extent: neither the array nor the entity that
    starts at its end address is renamed or resized. The addend is that extent,
    plus an optional member offset inside the element one past the end (a loop
    over &array[i].member); element_size must divide the extent and exceed the
    member offset. COFF and linked-image checks follow in the comparator,
    before the operand can affect a score.
    """
    specs = target.get('comparison_global_operands', [])
    if not isinstance(specs, list):
        raise ValueError('comparison_global_operands must be a list.')
    functions = {int(item['address'], 16): item
                 for key in ('functions', 'library_functions', 'unclassified_functions')
                 for item in target.get(key, [])}
    rows = game_metadata_rows(metadata)
    result, seen = [], set()
    for item in specs:
        required = {'function', 'instruction_offset', 'global', 'source'}
        if (not isinstance(item, dict) or
                set(item) not in (required, required | {'member_offset', 'element_size'}) or
                any(type(item.get(key, 0)) is not int
                    for key in ('member_offset', 'element_size')) or
                any(not isinstance(item[key], str) or
                    not re.fullmatch(r'0x[0-9a-fA-F]{1,8}', item[key])
                    for key in ('function', 'global')) or
                type(item['instruction_offset']) is not int or item['instruction_offset'] < 0 or
                not isinstance(item['source'], str) or
                not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.cpp', item['source'])):
            raise ValueError('Unsupported comparison global operand.')
        function, address = int(item['function'], 16), int(item['global'], 16)
        key = function, item['instruction_offset']
        if (function not in functions or key in seen or
                item['instruction_offset'] + 5 > functions[function]['size']):
            raise ValueError('Global operand needs a unique instruction in a registered function.')
        seen.add(key)
        identities = []
        for start, kind in ((function, 'function'), (address, 'global')):
            selected = [row for row in rows if int(row['address'], 16) == start]
            if (len(selected) != 1 or selected[0]['type'] != kind or
                    not re.fullmatch(r'[1-9][0-9]*', selected[0]['size']) or
                    not re.fullmatch(r'(?:\?[^,\s]+|_[A-Za-z_][A-Za-z_0-9]*)', selected[0]['symbol']) or
                    start + int(selected[0]['size']) >= 0x100000000):
                raise ValueError('Global operand needs exact explicit function and global CSV identities.')
            identities.append(selected[0])
        # A switch body's CSV identity covers its inline jump tables after the
        # registered code (at least one address entry); the comparator audits
        # that tail as tables and alignment only.
        tail = int(identities[0]['size']) - functions[function]['size']
        if tail < 0 or 0 < tail < 4:
            raise ValueError('Global operand function extent disagrees with its CSV identity.')
        size, member = int(identities[1]['size']), item.get('member_offset', 0)
        element = item.get('element_size', size)
        if not (0 < element <= size and size % element == 0 and 0 <= member < element):
            raise ValueError('Global operand member offset must lie inside one real element.')
        result.append(dict(item, function_symbol=identities[0]['symbol'],
                           function_size=int(identities[0]['size']), code_size=functions[function]['size'],
                           global_symbol=identities[1]['symbol'], size=size, addend=size + member))
    return result


INLINE_TABLE_PADDING = (0x90, 0xcc)


def inline_table_tail(sections, raw, start, code_size, size):
    """Audit the bytes a CSV identity adds after the registered code extent.

    sections lists ('code', [(address, length), ...]) and ('address', ...) or
    ('data', ...) table entries as the disassembler split the full extent. The
    code must end inside the registered extent; the tail may hold only table
    entries and nop/int3 alignment, at least one address table, and every
    address entry must point into the registered code.
    """
    code_end, end = start + code_size, start + size
    if size == code_size:
        return []
    covered, entries = set(), []
    for kind, contents in sections:
        for address, length in contents:
            span = range(address, address + length)
            if kind == 'code':
                if address < code_end:
                    if address + length > code_end:
                        raise ValueError('Inline table tail starts inside an instruction.')
                    continue
                if any(raw[offset - start] not in INLINE_TABLE_PADDING for offset in span):
                    raise ValueError('Inline table tail holds code after the registered extent.')
                continue
            if address < code_end or address + length > end:
                raise ValueError('Inline table entry lies outside the CSV tail.')
            covered.update(span)
            entries.append((kind, address, length))
    for offset in range(code_end, end):
        if offset not in covered and raw[offset - start] not in INLINE_TABLE_PADDING:
            raise ValueError('Inline table tail holds bytes that are no table entry.')
    addresses = [item for item in entries if item[0] == 'address']
    if not addresses:
        raise ValueError('Inline table tail has no address table.')
    for _, address, length in addresses:
        value = int.from_bytes(raw[address - start:address - start + length], 'little')
        if length != 4 or not start <= value < code_end:
            raise ValueError('Inline jump table entry leaves the registered code.')
    return entries


def comparison_operand_coff(path, expected):
    """Return one defined function's COFF bytes and its bounded relocations.

    Each relocation is (function offset, type, target symbol, stored addend).
    """
    verify_comparison_anchor_object(path, expected)
    data = path.read_bytes()
    count_sections, = struct.unpack_from('<H', data, 2)
    offset, count = struct.unpack_from('<II', data, 8)
    strings = offset + count * 18
    symbols, index = {}, 0
    while index < count:
        entry = offset + index * 18
        name = data[entry:entry + 8]
        if name[:4] == b'\0' * 4:
            start = strings + struct.unpack_from('<I', name, 4)[0]
            name = data[start:data.index(b'\0', start)]
        value, section_number, kind, storage, auxiliary = struct.unpack_from('<IhHBB', data, entry + 8)
        symbols[index] = (name.rstrip(b'\0').decode('ascii'), value, section_number, kind, storage)
        index += auxiliary + 1
    name, value, section_number, _, _ = next(
        item for item in symbols.values() if item[0] == expected and item[2] > 0 and item[4] == 2)
    header = 20 + (section_number - 1) * 40
    length, raw, relocs = struct.unpack_from('<III', data, header + 16)
    count_relocs, = struct.unpack_from('<H', data, header + 32)
    flags, = struct.unpack_from('<I', data, header + 36)
    if (section_number > count_sections or raw < 20 + count_sections * 40 or raw + length > offset or
            count_relocs == 0xffff or flags & 0x01000000 or
            (count_relocs and (relocs < raw + length or relocs + count_relocs * 10 > offset))):
        raise ValueError('Invalid comparison operand COFF data or relocations.')
    end = min([length, *(item[1] for item in symbols.values()
                        if item[2] == section_number and item[3] == 0x20 and item[1] > value)])
    result = []
    for index in range(count_relocs):
        position, symbol, kind = struct.unpack_from('<IIH', data, relocs + index * 10)
        if position + 4 > length or symbol not in symbols:
            raise ValueError('Invalid comparison operand COFF relocation.')
        if value <= position < end:
            if position + 4 > end:
                raise ValueError('Comparison operand relocation crosses a function boundary.')
            result.append((position - value, kind, symbols[symbol][0],
                           struct.unpack_from('<I', data, raw + position)[0]))
    return data[raw + value:raw + end], result


ONE_PAST_REGISTERS = ('eax', 'ecx', 'edx', 'ebx', 'esp', 'ebp', 'esi', 'edi')


def comparison_array_end_instruction(raw, value):
    """Only CMP r32, imm32: never a dereference, branch or arbitrary literal."""
    if len(raw) == 5 and raw[0] == 0x3d:
        immediate, register = 1, 'eax'
    elif len(raw) == 6 and raw[0] == 0x81 and 0xf8 <= raw[1] <= 0xff:
        immediate, register = 2, ONE_PAST_REGISTERS[raw[1] - 0xf8]
    else:
        raise ValueError('One-past global operand must be CMP register, imm32.')
    if struct.unpack_from('<I', raw, immediate)[0] != value:
        raise ValueError('One-past global operand has the wrong address or addend.')
    return immediate, register


def comparison_array_end_sites(instructions, function, code, relocations, symbol, addend, value):
    """Rebuilt one-past comparisons, identified by their COFF relocation.

    instructions are the disassembled (address, bytes) of the linked function.
    A site needs CMP r32, imm32 equal to the linked global + addend, and its
    immediate must be the object's DIR32 relocation to that exact global with
    that exact stored addend. Returns (function offset, register) pairs.
    """
    sites = []
    for address, raw in instructions:
        offset = address - function
        try:
            immediate, register = comparison_array_end_instruction(raw, value)
        except ValueError:
            continue
        if (code[offset:offset + immediate] == raw[:immediate] and
                (offset + immediate, 6, symbol, addend) in relocations):
            sites.append((offset, register))
    return sites


def folded_identity_specs(metadata_rows, rebuilt, publics):
    """CSV code identities whose own symbol LINK placed at a folded address.

    After identical-code folding the PDB keeps one public per rebuilt address,
    so only one of the folded symbols can bind its original address by symbol.
    Every code identity at such an address is listed with the rebuilt address
    and every name that the LINK map gives it; a fold is proven only when the
    address carries another map name as well.
    """
    result = []
    for row in metadata_rows:
        symbol = row.get('symbol')
        if row.get('type') not in FOLDED_ALIAS_TYPES or not symbol:
            continue
        address = rebuilt.get(symbol)
        if address is not None and publics.get(address, set()) - {symbol}:
            result.append({'address': f"0x{int(row['address'], 16):08x}", 'symbol': symbol,
                           'recomp': f'0x{address:08x}', 'names': sorted(publics[address])})
    return result


def bind_folded_identities(specs, pdb_publics, original_match, rebuilt_match):
    """Choose the folded identities to bind at their LINK map address.

    pdb_publics maps rebuilt addresses to the PDB public names there;
    original_match and rebuilt_match return the address an original or rebuilt
    address is already matched to, or None. An identity is bound only when its
    original address is still unmatched after reccmp's own matching, the LINK
    map names its symbol and another name at that rebuilt address, the PDB
    public that reccmp kept there is one of those map names, and no other
    original address holds the address. Returns one record per identity and
    the pairs to match. Unmatched groups choose the lowest original address,
    independently of metadata input order.
    """
    records, pairs, used = [], [], set()
    for item in sorted(specs, key=lambda item: (int(item['address'], 16), item['symbol'])):
        original, recomp = int(item['address'], 16), int(item['recomp'], 16)
        names, kept = set(item['names']), pdb_publics.get(recomp, set())
        matched = original_match(original)
        if matched is not None:
            bound = 'reccmp' if matched == recomp else 'other'
        elif item['symbol'] not in names or not names - {item['symbol']} or not kept or not kept <= names:
            bound = False
        elif rebuilt_match(recomp) is not None or recomp in used:
            bound = False
        else:
            used.add(recomp)
            pairs.append((original, recomp))
            bound = 'map'
        records.append(dict(item, bound=bound))
    return records, pairs


def folded_operand_aliases(records, pdb_publics, rebuilt_match):
    """Bind every proven folded original operand to its shared rebuilt address.

    /OPT:ICF can give several registered originals one rebuilt address, and
    reccmp matches that address to one of them only; bind_folded_identities
    then leaves the others unbound. An operand naming any of those originals
    (a call, or a pushed function address) is compared as that rebuilt
    address: the LINK map names the identity's own symbol there beside
    another name, the PDB public reccmp kept is one of those names, and the
    address is matched. Include the original that currently holds that address
    too, so the operand bindings do not depend on which original reccmp kept.
    Originals already matched elsewhere are never redirected.
    Returns {original: rebuilt}.
    """
    aliases = {}
    for record in records:
        if record['bound'] not in (False, 'map', 'reccmp'):
            continue
        original, recomp = int(record['address'], 16), int(record['recomp'], 16)
        names, kept = set(record['names']), pdb_publics.get(recomp, set())
        holder = rebuilt_match(recomp)
        if (record['symbol'] in names and names - {record['symbol']} and kept and kept <= names and
                holder is not None):
            aliases[original] = recomp
    return aliases


def folded_operand_lookup(original_lookup, rebuilt_lookup, aliases):
    """Name an aliased original address as the rebuilt address it folded into."""
    def lookup(address, exact=False, indirect=False):
        if not indirect and address in aliases:
            return rebuilt_lookup(aliases[address], exact=True)
        return original_lookup(address, exact=exact, indirect=indirect)
    return lookup


# A code identity of a translation-unit static, such as a dynamic initializer
# thunk _$E1/_$E2, written OBJECT:NAME because every unit has its own copy.
STATIC_IDENTITY = re.compile(r'([A-Za-z0-9_][A-Za-z0-9_.-]*\.obj):([A-Za-z_$?@][^\s:]*)')


def map_static_symbols(path):
    """The LINK map's static symbols by (object, name), with each rebuilt address."""
    found, active = {}, False
    for line in Path(path).read_text(errors='replace').splitlines():
        if line.strip() == 'Static symbols':
            active = True
            continue
        parts = line.split()
        if active and len(parts) >= 4 and ':' in parts[0] and re.fullmatch(r'[0-9a-fA-F]{8}', parts[2]):
            found.setdefault((parts[-1], parts[1]), []).append(int(parts[2], 16))
    return found


def static_identity_specs(metadata_rows, statics):
    """Code rows whose symbol names one static of one linked object.

    The name alone cannot bind an original address: reccmp would choose any
    unit's copy. The row binds only when the map lists exactly one static of
    that name for that object."""
    result = []
    for row in metadata_rows:
        match = STATIC_IDENTITY.fullmatch(row.get('symbol') or '')
        if row.get('type') not in FOLDED_ALIAS_TYPES or not match:
            continue
        addresses = statics.get((match[1], match[2]), [])
        if len(addresses) != 1:
            raise ValueError(f"Static identity {row['symbol']} does not name exactly one linked static.")
        result.append({'address': f"0x{int(row['address'], 16):08x}", 'symbol': row['symbol'],
                       'recomp': f'0x{addresses[0]:08x}'})
    return result


def bind_static_identities(specs, original_match, rebuilt_match):
    """Match each static identity at its map address when both sides are free.

    Returns one record per identity ('map' when bound here, 'reccmp' when
    reccmp already chose the same address, 'other' or False otherwise) and the
    pairs to match."""
    records, pairs, used = [], [], set()
    for item in sorted(specs, key=lambda item: int(item['address'], 16)):
        original, recomp = int(item['address'], 16), int(item['recomp'], 16)
        matched = original_match(original)
        if matched is not None:
            bound = 'reccmp' if matched == recomp else 'other'
        elif rebuilt_match(recomp) is not None or recomp in used:
            bound = False
        else:
            used.add(recomp)
            pairs.append((original, recomp))
            bound = 'map'
        records.append(dict(item, bound=bound))
    return records, pairs


# A data identity of a translation-unit static, such as the guard byte of a
# function-local static (_?$S1@...), written OBJECT:NAME with the static's COFF
# name. LINK lists no data statics in its map: the comparator finds the rebuilt
# address in the PDB instead (static_data_identity_addresses).
STATIC_DATA_TYPES = ('global',)
IMAGE_SCN_CNT_CODE = 0x20
IMAGE_SCN_CNT_DATA = 0x40 | 0x80


def coff_static_data_symbols(path):
    """Static (storage class 3) symbols of an x86 COFF object's data sections.

    Returns {name: [(offset in its section, section size)]}; section and other
    auxiliary-record symbols are not statics of the source."""
    data = Path(path).read_bytes()
    if len(data) < 20 or struct.unpack_from('<H', data)[0] != 0x14c:
        raise ValueError(f'Expected an x86 COFF object: {path}')
    count_sections, = struct.unpack_from('<H', data, 2)
    offset, count = struct.unpack_from('<II', data, 8)
    strings = offset + count * 18
    if offset < 20 + count_sections * 40 or strings + 4 > len(data):
        raise ValueError(f'Truncated COFF symbol table: {path}')
    string_size, = struct.unpack_from('<I', data, strings)
    if string_size < 4 or strings + string_size > len(data):
        raise ValueError(f'Truncated COFF string table: {path}')
    found, index = {}, 0
    while index < count:
        entry = offset + index * 18
        value, section, _, storage, auxiliary = struct.unpack_from('<IhHBB', data, entry + 8)
        if index + 1 + auxiliary > count:
            raise ValueError(f'Truncated COFF auxiliary records: {path}')
        if storage == 3 and auxiliary == 0 and 0 < section <= count_sections:
            size, = struct.unpack_from('<I', data, 20 + (section - 1) * 40 + 16)
            flags, = struct.unpack_from('<I', data, 20 + (section - 1) * 40 + 36)
            if flags & IMAGE_SCN_CNT_DATA and not flags & IMAGE_SCN_CNT_CODE and value < size:
                name = data[entry:entry + 8]
                if name[:4] == b'\0' * 4:
                    start, = struct.unpack_from('<I', name, 4)
                    end = data.find(b'\0', strings + start, strings + string_size)
                    if not 4 <= start < string_size or end == -1:
                        raise ValueError(f'Invalid COFF symbol name: {path}')
                    name = data[strings + start:end]
                else:
                    name = name.rstrip(b'\0')
                found.setdefault(name.decode('ascii', 'replace'), []).append((value, size))
        index += 1 + auxiliary
    return found


def static_data_identity_specs(metadata_rows, folder, linked):
    """Data rows whose symbol names one data static of one linked object.

    The object must be linked once and define exactly one static of that COFF
    name in a data section, with the row's extent inside that section. Its
    offset and the section size identify the static in the PDB."""
    result = []
    for row in metadata_rows:
        match = STATIC_IDENTITY.fullmatch(row.get('symbol') or '')
        if row.get('type') not in STATIC_DATA_TYPES or not match:
            continue
        if linked.count(f'"{match[1]}"') != 1 or not (Path(folder) / match[1]).is_file():
            raise ValueError(f"Static data identity {row['symbol']} does not name one linked object.")
        found = coff_static_data_symbols(Path(folder) / match[1]).get(match[2], [])
        if len(found) != 1:
            raise ValueError(f"Static data identity {row['symbol']} does not name exactly one data static.")
        offset, size = found[0]
        if not 0 < int(row['size']) <= size - offset:
            raise ValueError(f"Static data identity {row['symbol']} extends past its section.")
        result.append({'address': f"0x{int(row['address'], 16):08x}", 'symbol': row['symbol'],
                       'object': match[1], 'name': match[2], 'offset': offset, 'section_size': size})
    return result


PDB_MODULE_LINE = re.compile(r'\*\* Module: "([^"]+)"')
PDB_LOCAL_DATA_LINE = re.compile(r'S_LDATA32: \[([0-9A-Fa-f]{4}):([0-9A-Fa-f]{8})\], Type:\s*\S+, (.+)$')


def static_data_identity_addresses(specs, module_statics, contributions, absolute):
    """Rebuilt addresses of OBJECT:NAME data identities, from the PDB.

    module_statics lists the module-level S_LDATA32 records as (module, section,
    offset, name); contributions are the PDB section contributions as (section,
    start, size). VC6 names a static in the PDB without the leading underscore
    of its COFF name. A record counts only in the named object's module, under
    that name, at the static's COFF offset of a contribution as large as the
    static's COFF section. Returns {symbol: sorted rebuilt addresses}."""
    result = {}
    for item in specs:
        names = {item['name'], *([item['name'][1:]] if item['name'].startswith('_') else [])}
        found = set()
        for module, section, offset, name in module_statics:
            if PureWindowsPath(module).name.lower() != item['object'].lower() or name not in names:
                continue
            if any(start_section == section and offset - start == item['offset'] and
                   size == item['section_size'] for start_section, start, size in contributions):
                found.add(absolute(section, offset))
        result[item['symbol']] = sorted(found)
    return result


def bind_static_data_identities(specs, addresses, original_match, rebuilt_match):
    """Bind each data identity at its one PDB address, as bind_static_identities.

    An identity without exactly one rebuilt address is recorded unbound."""
    resolved, records = [], []
    for item in specs:
        found = addresses.get(item['symbol'], [])
        if len(found) == 1:
            resolved.append(dict(item, recomp=f'0x{found[0]:08x}'))
        else:
            records.append(dict(item, recomp=None, bound=False))
    bound, pairs = bind_static_identities(resolved, original_match, rebuilt_match)
    records += [dict(record, bound='pdb' if record['bound'] == 'map' else record['bound']) for record in bound]
    return sorted(records, key=lambda record: int(record['address'], 16)), pairs


def equivalent_copy_specs(target, metadata_rows, rebuilt, objects, folder, linked=()):
    """Unfolded linked copies of a registered code identity, proven identical.

    LINK folds identical functions only when their COMDAT selections allow it,
    so a pick-any vendor instantiation can stay apart from a no-duplicates
    function with the same code. A listed copy is a different linked function
    whose COFF code and relocations (offset, type, target symbol, stored
    addend) equal those of the identity's own function; operands naming the
    copy are then compared as the identity.

    A copy that identical-code folding merged into a group of other empty or
    identical bodies shares its rebuilt address with their identities. It may
    only be listed with "function", the registered original function whose
    operands alone are compared as the identity; every other operand naming
    that shared address keeps its ordinary name."""
    configured = target.get('comparison_equivalent_copies', [])
    if not isinstance(configured, list):
        raise ValueError('comparison_equivalent_copies must be a list.')
    symbols = {int(row['address'], 16): row['symbol'] for row in metadata_rows
               if row.get('type') in FOLDED_ALIAS_TYPES and row.get('symbol')}
    registered = {int(item['address'], 16) for item in target.get('functions', [])
                  if isinstance(item, dict) and isinstance(item.get('address'), str)}
    result, seen = [], set()
    for item in configured:
        if (not isinstance(item, dict) or set(item) - {'function'} != {'address', 'symbol'} or
                not all(isinstance(value, str) and value for value in item.values()) or
                (item['symbol'], item.get('function')) in seen):
            raise ValueError(f'Invalid comparison equivalent copy: {item}')
        seen.add((item['symbol'], item.get('function')))
        scope = None
        if 'function' in item:
            scope = int(item['function'], 16)
            if scope not in registered:
                raise ValueError(f"Equivalent copy {item['symbol']} names no registered function.")
        address = int(item['address'], 16)
        identity = symbols.get(address)
        if identity is None or identity == item['symbol']:
            raise ValueError(f"Equivalent copy {item['symbol']} names no other code identity.")
        recomp, copy = rebuilt.get(identity), rebuilt.get(item['symbol'])
        if recomp is None or copy is None or recomp == copy:
            raise ValueError(f"Equivalent copy {item['symbol']} is not a separate linked function.")
        # The map names the kept section's object, which after folding can
        # define another symbol; every linked object defining one is compared.
        bodies, owners = set(), []
        for symbol in (identity, item['symbol']):
            names = folded_alias_objects(folder, linked, objects.get(symbol, ''), symbol)
            owners.append(names)
            for name in names:
                code, relocations = comparison_operand_coff(folder / name, symbol)
                bodies.add((code, tuple(relocations)))
        if not all(owners) or len(bodies) != 1:
            raise ValueError(f"Equivalent copy {item['symbol']} differs from {identity}.")
        result.append({'address': f'0x{address:08x}', 'symbol': item['symbol'], 'identity_symbol': identity,
                       'recomp': f'0x{copy:08x}', 'identity_recomp': f'0x{recomp:08x}',
                       **({'function': f'0x{scope:08x}'} if scope is not None else {})})
    return result


def vendor_code_identity(identity, alias, rebuilt, objects, folder, linked, read):
    """Prove a vendor call graph identical without erasing relocation targets.

    Distinct bodies must have equal complete COFF bytes, relocation positions,
    kinds and addends. Different REL32 targets must either share their actual
    LINK address or satisfy the same proof recursively. Distinct data targets
    are never interchangeable. Every examined COFF definition must also agree
    with the linked bytes after applying its own relocations. A worklist closes
    recursive call graphs only after all reachable pairs have been checked.
    """
    pending, seen, records, cache = [(identity, alias)], set(), [], {}

    def address(symbol):
        value = rebuilt.get(symbol)
        if value is None:
            raise ValueError(f'Vendor identity target is not uniquely linked: {symbol}')
        return value

    def bodies(symbol):
        if symbol not in cache:
            owners = folded_alias_objects(folder, linked, objects.get(symbol, ''), symbol)
            if not owners:
                raise ValueError(f'Vendor identity has no linked COFF function: {symbol}')
            result = []
            for owner in owners:
                code, relocations = comparison_operand_coff(folder / owner, symbol)
                expected, start = bytearray(code), address(symbol)
                previous = 0
                for offset, kind, target, addend in sorted(relocations):
                    if kind not in (6, 0x14) or offset < previous:
                        raise ValueError(f'Unsupported vendor identity relocation: {symbol}')
                    value = address(target) + addend
                    if kind == 0x14:
                        value -= start + offset + 4
                    struct.pack_into('<I', expected, offset, value & 0xffffffff)
                    previous = offset + 4
                if read(start, len(code)) != expected:
                    raise ValueError(f'Vendor COFF function differs from linked bytes: {symbol} ({owner})')
                result.append((owner, code, tuple(sorted(relocations))))
            cache[symbol] = result
        return cache[symbol]

    while pending:
        left, right = pending.pop()
        pair = tuple(sorted((left, right)))
        if pair in seen:
            continue
        seen.add(pair)
        first, second = address(left), address(right)
        record = {'identity_symbol': left, 'symbol': right,
                  'identity_recomp': f'0x{first:08x}', 'recomp': f'0x{second:08x}'}
        if first == second:
            records.append(dict(record, folded=True))
            continue
        definitions = [*bodies(left), *bodies(right)]
        _, code, relocations = definitions[0]
        for _, other_code, other_relocations in definitions[1:]:
            if (code != other_code or len(relocations) != len(other_relocations) or
                    any((a[0], a[1], a[3]) != (b[0], b[1], b[3])
                        for a, b in zip(relocations, other_relocations))):
                raise ValueError(f'Vendor identity bodies differ: {left} / {right}')
            for (_, kind, target, _), (_, _, other_target, _) in zip(relocations, other_relocations):
                if target == other_target:
                    continue
                if address(target) == address(other_target):
                    pending.append((target, other_target))
                elif kind == 0x14:
                    pending.append((target, other_target))
                else:
                    raise ValueError(f'Vendor identity has distinct data targets: {target} / {other_target}')
        records.append(dict(record, folded=False, bytes=len(code),
                            coff_sha256=hashlib.sha256(code).hexdigest(),
                            identity_objects=[item[0] for item in bodies(left)],
                            objects=[item[0] for item in bodies(right)]))
    return records


def vendor_identity_specs(target, metadata_rows, publics, objects, folder, linked, read):
    """Caller-scoped identities for vendor instantiations retail folded.

    Unlike an equivalent-copy registration, this identity remains valid when
    LINK folds the symbols together. It grants no additional library credit.
    An unfolded body is accepted only with a complete code/callee graph proof;
    no symbol spelling, pointer type or instruction similarity is sufficient.
    """
    configured = target.get('comparison_vendor_identities', [])
    if not isinstance(configured, list):
        raise ValueError('comparison_vendor_identities must be a list.')
    if not configured:
        return []
    functions = {int(item['address'], 16)
                 for key in ('functions', 'library_functions', 'unclassified_functions')
                 for item in target.get(key, [])}
    symbols = {int(row['address'], 16): row['symbol'] for row in metadata_rows
               if row.get('type') == 'library' and row.get('symbol')}
    addresses = {}
    for address, names in publics.items():
        for name in names:
            addresses.setdefault(name, set()).add(address)
    rebuilt = {name: next(iter(values)) for name, values in addresses.items() if len(values) == 1}
    result, seen, bindings = [], set(), {}
    for item in configured:
        if (not isinstance(item, dict) or set(item) != {'function', 'address', 'symbol'} or
                not all(isinstance(value, str) and value for value in item.values())):
            raise ValueError(f'Invalid comparison vendor identity: {item}')
        scope, address = int(item['function'], 16), int(item['address'], 16)
        identity, alias = symbols.get(address), item['symbol']
        if (scope not in functions or identity is None or identity == alias or
                '@_STL@@' not in identity or '@_STL@@' not in alias or
                (scope, alias) in seen):
            raise ValueError(f'Vendor identity needs a unique scope and another registered STLport library: {item}')
        seen.add((scope, alias))
        proof = vendor_code_identity(identity, alias, rebuilt, objects, folder, linked, read)
        first, second = rebuilt[identity], rebuilt[alias]
        key = scope, second
        if key in bindings and bindings[key] != first:
            raise ValueError(f'Vendor identity gives one scoped address different identities: {item}')
        bindings[key] = first
        result.append({'function': f'0x{scope:08x}', 'address': f'0x{address:08x}',
                       'symbol': alias, 'identity_symbol': identity,
                       'recomp': f'0x{second:08x}', 'identity_recomp': f'0x{first:08x}',
                       'folded': first == second, 'proof': proof})
    return result


# A compiler float literal: __real@4@ (single) or __real@8@ (double), then
# the 80-bit extended value in hex.
FLOAT_LITERAL = re.compile(r'__real@([48])@[0-9a-f]{20}')


def literal_copy_specs(target, publics, read):
    """Named read-only constants compared, in one function, as a float literal.

    VC6 widens a float literal in a double expression to a double literal, so a
    source can load retail's single-precision literal only through a named
    constant. Within the listed registered function, the operand naming that
    constant is compared as the linked compiler literal "literal": both must
    be distinct linked data of the literal's width with identical bytes. Every
    other operand keeps its ordinary name. publics maps rebuilt addresses to
    LINK map names; read(address, size) returns rebuilt image bytes."""
    configured = target.get('comparison_literal_copies', [])
    if not isinstance(configured, list):
        raise ValueError('comparison_literal_copies must be a list.')
    registered = {int(item['address'], 16) for item in target.get('functions', [])
                  if isinstance(item, dict) and isinstance(item.get('address'), str)}
    addresses = {}
    for address, names in publics.items():
        for name in names:
            addresses.setdefault(name, set()).add(address)
    result, seen = [], set()
    for item in configured:
        if (not isinstance(item, dict) or set(item) != {'function', 'symbol', 'literal'} or
                not all(isinstance(value, str) and value for value in item.values()) or
                (item['function'], item['symbol']) in seen):
            raise ValueError(f'Invalid comparison literal copy: {item}')
        seen.add((item['function'], item['symbol']))
        function = int(item['function'], 16)
        literal = FLOAT_LITERAL.fullmatch(item['literal'])
        if function not in registered or literal is None or FLOAT_LITERAL.fullmatch(item['symbol']):
            raise ValueError(f"Literal copy {item['symbol']} needs a registered function and a float literal.")
        copy, identity = addresses.get(item['symbol'], set()), addresses.get(item['literal'], set())
        if len(copy) != 1 or len(identity) != 1 or copy == identity:
            raise ValueError(f"Literal copy {item['symbol']} is not a separate linked constant.")
        # The address sets are shared by every item naming the same constant: read, never pop.
        copy, identity, size = next(iter(copy)), next(iter(identity)), int(literal[1])
        if read(copy, size) != read(identity, size):
            raise ValueError(f"Literal copy {item['symbol']} differs from {item['literal']}.")
        result.append({'function': f'0x{function:08x}', 'symbol': item['symbol'],
                       'identity_symbol': item['literal'], 'recomp': f'0x{copy:08x}',
                       'identity_recomp': f'0x{identity:08x}', 'size': size})
    return result


def equivalent_copy_lookup(rebuilt_lookup, copies, scoped=None):
    """Name a rebuilt copy's address as the identity function it duplicates.

    scoped maps a copy only while the function in scoped['current'] is compared."""
    def lookup(address, exact=False, indirect=False):
        if not indirect:
            if scoped is not None and address in scoped['current']:
                return rebuilt_lookup(scoped['current'][address], exact=True)
            if address in copies:
                return rebuilt_lookup(copies[address], exact=True)
        return rebuilt_lookup(address, exact=exact, indirect=indirect)
    return lookup


# x86 encodes a 32-bit immediate in an instruction's last four bytes.
PLAIN_IMMEDIATE = re.compile(r'(?:^|, )(0x[0-9a-f]+)$')
PLAIN_IMMEDIATE_TOKEN = '<PLAIN>'


def plain_immediate(instruction, operand, relocations):
    """The text of a decoded instruction's trailing 32-bit immediate when the
    image does not relocate it, else None.

    instruction is reccmp's (address, size, mnemonic, operands) tuple and
    operand its last four bytes. Relative call and branch targets and narrower
    immediates never qualify."""
    address, size, mnemonic, operands = instruction
    if mnemonic == 'call' or mnemonic.startswith(('j', 'loop')) or size < 5 or len(operand) != 4:
        return None
    found = PLAIN_IMMEDIATE.search(operands)
    if found is None or int(found.group(1), 16) != struct.unpack('<I', operand)[0]:
        return None
    return None if address + size - 4 in relocations else found.group(1)


def plain_immediate_rules(original_relocations, rebuilt_relocations, original_read, rebuilt_read,
                          rebuilt_instructions, original_name):
    """Per-image predicates naming the trailing immediates of one compared
    function that stay numbers instead of address names or placeholders.

    reccmp names an immediate whenever its value falls inside a known image
    range, so a constant that collides with an address on one side only differs.
    The rebuilt image relocates every address operand (LINK /fixed:no), so an
    immediate it does not relocate is a constant; an original with relocations
    is judged the same way. A relocation-free original (retail) keeps an
    immediate a number only when the rebuilt function has the same unrelocated
    constant and no original identity starts at that value (original_name is an
    exact lookup), so an identity's address or a changed constant still
    compares as before."""
    if not rebuilt_relocations:
        raise ValueError('Plain immediates need the base relocations of the rebuilt image.')
    def rebuilt(instruction):
        return plain_immediate(instruction, rebuilt_read(instruction[0] + instruction[1] - 4),
                               rebuilt_relocations)
    constants = {text for text in map(rebuilt, rebuilt_instructions) if text is not None}
    def original(instruction):
        text = plain_immediate(instruction, original_read(instruction[0] + instruction[1] - 4),
                               original_relocations)
        if text is None or original_relocations:
            return text
        return text if text in constants and original_name(int(text, 16)) is None else None
    return original, rebuilt


def keep_plain_immediates(sanitize, plain):
    """reccmp's sanitizer, except that the trailing immediate plain(instruction)
    returns stays that number."""
    def sanitized(instruction):
        text = plain(instruction)
        if text is None:
            return sanitize(instruction)
        address, size, mnemonic, operands = instruction
        mnemonic, operands = sanitize((address, size, mnemonic,
                                       operands[:-len(text)] + PLAIN_IMMEDIATE_TOKEN))
        return mnemonic, operands.replace(PLAIN_IMMEDIATE_TOKEN, text)
    return sanitized


def compare_global_operands(configuration, arguments):
    """Run pinned reccmp with instruction-scoped operand names, folded code
    identities bound at their LINK map address, operands naming a folded
    identity whose address another original holds and unrelocated immediates
    kept as numbers (plain_immediate_rules); images stay unchanged."""
    import reccmp
    import reccmp.compare.core as reccmp_core
    from reccmp.compare.functions import FunctionComparator
    from reccmp.compare.asm.instgen import InstructGen, SectionType
    from reccmp.types import EntityType, ImageId
    from reccmp.tools.asmcmp import main as compare_main
    from reccmp.cvdump.symbols import CvdumpSymbolsParser
    if reccmp.VERSION != '0.1.7':
        raise ValueError('Global operand comparison requires reccmp 0.1.7.')
    config = json.loads(Path(configuration).read_text())
    original_compare = FunctionComparator.compare_function
    original_load_cvdump, original_match_lines = reccmp_core.load_cvdump, reccmp_core.match_lines
    original_load_markers = reccmp_core.load_markers
    original_read_line = CvdumpSymbolsParser.read_line
    applied = {}
    folded = {'publics': {}, 'records': None, 'aliases': {}, 'statics': None, 'unfolded': None,
              'static_data': None, 'data_addresses': {}}
    data_specs = config.get('static_data_identities', [])
    module_statics, module = [], {'name': None}

    def read_line(self, line):
        # reccmp keeps only S_LDATA32 records inside functions; a module-level
        # record is the PDB entry of a translation-unit data static.
        text = line.rstrip('\r\n')
        found = PDB_MODULE_LINE.match(text)
        if found:
            module['name'] = found[1]
        elif module['name'] is not None and self.current_function is None:
            found = PDB_LOCAL_DATA_LINE.search(text)
            if found:
                module_statics.append((module['name'], int(found[1], 16), int(found[2], 16), found[3]))
        return original_read_line(self, line)
    copies = {int(item['recomp'], 16): int(item['identity_recomp'], 16)
              for item in config.get('equivalent_copies', []) if 'function' not in item}
    scoped = {'current': {}, 'functions': {}}
    for item in config.get('equivalent_copies', []):
        if 'function' in item:
            scoped['functions'].setdefault(int(item['function'], 16), {})[
                int(item['recomp'], 16)] = int(item['identity_recomp'], 16)

    def load_cvdump(analysis, db, recomp_bin):
        for public in analysis.parser.publics:
            if recomp_bin.is_valid_section(public.section):
                folded['publics'].setdefault(recomp_bin.get_abs_addr(public.section, public.offset),
                                             set()).add(public.name)
        if data_specs:
            folded['data_addresses'] = static_data_identity_addresses(
                data_specs, [item for item in module_statics if recomp_bin.is_valid_section(item[1])],
                [(item.section, item.offset, item.size) for item in analysis.parser.sizerefs],
                recomp_bin.get_abs_addr)
        return original_load_cvdump(analysis, db, recomp_bin)

    def load_markers(code_files, lines_db, orig_bin, target_id, db, *args, **kwargs):
        # An unfolded CSV identity is bound before any annotation line can
        # give its original address to a folded copy (unfolded_identity_pairs).
        pairs = unfolded_identity_pairs(config.get('unfolded_identities', []))
        if pairs:
            with db.batch() as batch:
                for original, recomp in pairs:
                    batch.match(original, recomp)
        result = original_load_markers(code_files, lines_db, orig_bin, target_id, db, *args, **kwargs)
        folded['unfolded'] = unfolded_identity_results(
            config.get('unfolded_identities', []),
            lambda address: None if db.get(ImageId.ORIG, address) is None
            else db.get(ImageId.ORIG, address).recomp_addr)
        return result

    def match_lines(db, *args, **kwargs):
        # reccmp's own symbol, name and line matches come first.
        result = original_match_lines(db, *args, **kwargs)
        def matched(image, address):
            entity = db.get(image, address)
            return None if entity is None else (
                entity.recomp_addr if image == ImageId.ORIG else entity.orig_addr)
        folded['statics'], static_pairs = bind_static_identities(
            config.get('static_identities', []),
            lambda address: matched(ImageId.ORIG, address), lambda address: matched(ImageId.RECOMP, address))
        if static_pairs:
            with db.batch() as batch:
                for original, recomp in static_pairs:
                    batch.match(original, recomp)
        folded['static_data'], data_pairs = bind_static_data_identities(
            data_specs, folded['data_addresses'],
            lambda address: matched(ImageId.ORIG, address), lambda address: matched(ImageId.RECOMP, address))
        if data_pairs:
            with db.batch() as batch:
                for original, recomp in data_pairs:
                    batch.match(original, recomp)
        folded['records'], pairs = bind_folded_identities(
            config.get('folded_identities', []), folded['publics'],
            lambda address: matched(ImageId.ORIG, address), lambda address: matched(ImageId.RECOMP, address))
        if pairs:
            with db.batch() as batch:
                for original, recomp in pairs:
                    batch.match(original, recomp)
        folded['aliases'] = folded_operand_aliases(
            folded['records'], folded['publics'], lambda address: matched(ImageId.RECOMP, address))
        for record in folded['records']:
            if record['bound'] is False and int(record['address'], 16) in folded['aliases']:
                record['bound'] = 'operand'
        return result

    def instructions(image, start, size):
        return [(inst[0], image.read(inst[0], inst[1]))
                for section in InstructGen(image.read(start, size), start, True).sections
                if section.type == SectionType.CODE for inst in section.contents]

    def compare(self, match):
        if folded['aliases'] and not getattr(self, 'folded_operand_lookup', False):
            self.orig_sanitize.name_lookup = folded_operand_lookup(
                self.orig_sanitize.name_lookup, self.recomp_sanitize.name_lookup, folded['aliases'])
            self.folded_operand_lookup = True
        if (copies or scoped['functions']) and not getattr(self, 'equivalent_copy_lookup', False):
            self.recomp_sanitize.name_lookup = equivalent_copy_lookup(
                self.recomp_sanitize.name_lookup, copies, scoped)
            self.equivalent_copy_lookup = True
        scoped['current'] = scoped['functions'].get(match.orig_addr, {})
        rules = plain_immediate_rules(
            self.orig_bin.relocations, self.recomp_bin.relocations,
            lambda address: self.orig_bin.read(address, 4), lambda address: self.recomp_bin.read(address, 4),
            [inst for section in InstructGen(self.recomp_bin.read(match.recomp_addr, match.size(ImageId.RECOMP)),
                                             match.recomp_addr, True).sections
             if section.type == SectionType.CODE for inst in section.contents],
            lambda value: self.orig_sanitize.lookup(value, exact=True))
        sanitizers = (self.orig_sanitize, self.recomp_sanitize)
        previous = [sanitizer.sanitize for sanitizer in sanitizers]
        for sanitizer, rule, default in zip(sanitizers, rules, previous):
            sanitizer.sanitize = keep_plain_immediates(default, rule)
        try:
            return compare_scoped(self, match)
        finally:
            scoped['current'] = {}
            for sanitizer, default in zip(sanitizers, previous):
                sanitizer.sanitize = default

    def compare_scoped(self, match):
        rules = sorted((item for item in config['operands'] if int(item['function'], 16) == match.orig_addr),
                       key=lambda item: item['instruction_offset'])
        if not rules:
            return original_compare(self, match)
        replacements = ({}, {})
        if rules[0]['function_size'] != rules[0]['code_size']:
            raw = self.orig_bin.read(match.orig_addr, rules[0]['function_size'])
            sections = []
            for section in InstructGen(raw, match.orig_addr, True).sections:
                if section.type == SectionType.CODE:
                    sections.append(('code', [(inst[0], inst[1]) for inst in section.contents]))
                else:
                    width = 4 if section.type == SectionType.ADDR_TAB else 1
                    sections.append(('address' if width == 4 else 'data',
                                     [(address, width) for address, _ in section.contents]))
            inline_table_tail(sections, raw, match.orig_addr, rules[0]['code_size'], rules[0]['function_size'])
        original_code = dict(instructions(self.orig_bin, match.orig_addr, rules[0]['function_size']))
        rebuilt_code = instructions(self.recomp_bin, match.recomp_addr, match.size(ImageId.RECOMP))
        for global_symbol, addend in sorted({(item['global_symbol'], item['addend']) for item in rules}):
            group = [item for item in rules if (item['global_symbol'], item['addend']) == (global_symbol, addend)]
            item = group[0]
            entity = self.db.get_one_match(int(item['global'], 16))
            # The addend derives from the audited CSV extent of the matched
            # global, so only its one-past-the-end element can be expressed.
            if (match.get('symbol') != item['function_symbol'] or
                    match.size(ImageId.ORIG) != item['function_size'] or
                    entity is None or entity.entity_type != EntityType.DATA or
                    entity.get('symbol') != global_symbol or
                    entity.size(ImageId.ORIG) != item['size']):
                raise ValueError('Global operand does not resolve to its explicit matched identity.')
            path = Path(item['object'])
            if digest(path) != item['object_sha256']:
                raise ValueError('Global operand object changed during comparison.')
            code, relocations = comparison_operand_coff(path, item['function_symbol'])
            name = global_symbol + ''.join(f'+{value}' for value in (item['size'], item.get('member_offset'))
                                           if value) + ' (ONE_PAST)'
            # The audited original instruction must be exactly this comparison.
            original = []
            for rule in group:
                address = match.orig_addr + rule['instruction_offset']
                if address not in original_code:
                    raise ValueError('Global operand offset is not an original instruction boundary.')
                _, register = comparison_array_end_instruction(original_code[address],
                                                              entity.orig_addr + addend)
                replacements[0][address] = ('cmp', f'{register}, {name}')
                original.append(register)
            # Rebuilt sites come from relocations, so a changed body is still
            # compared as a mismatch instead of borrowing the original offset.
            sites = comparison_array_end_sites(rebuilt_code, match.recomp_addr, code, relocations,
                                               global_symbol, addend, entity.recomp_addr + addend)
            paired = len(sites) == len(group)
            for index, rule in enumerate(group):
                offset, register = sites[index] if paired else (None, None)
                if paired:
                    replacements[1][match.recomp_addr + offset] = ('cmp', f'{register}, {name}')
                applied[(match.orig_addr, rule['instruction_offset'])] = {
                    'function': rule['function'], 'function_symbol': rule['function_symbol'],
                    'instruction_offset': rule['instruction_offset'], 'register': original[index],
                    'recomp_function': hex(match.recomp_addr), 'recomp_instruction_offset': offset,
                    'recomp_register': register, 'global': rule['global'], 'global_symbol': global_symbol,
                    'size': rule['size'], 'addend': addend, 'recomp_global': hex(entity.recomp_addr),
                    'source': rule['source'], 'object': rule['object'],
                    'object_sha256': rule['object_sha256']}
        sanitizers = (self.orig_sanitize, self.recomp_sanitize)
        previous = [sanitizer.sanitize for sanitizer in sanitizers]
        try:
            for sanitizer, replace, default in zip(sanitizers, replacements, previous):
                sanitizer.sanitize = lambda inst, replace=replace, default=default: (
                    replace[inst[0]] if inst[0] in replace else default(inst))
            return original_compare(self, match)
        finally:
            for sanitizer, default in zip(sanitizers, previous):
                sanitizer.sanitize = default

    FunctionComparator.compare_function = compare
    reccmp_core.load_cvdump, reccmp_core.match_lines = load_cvdump, match_lines
    reccmp_core.load_markers = load_markers
    if data_specs:
        CvdumpSymbolsParser.read_line = read_line
    previous_arguments = sys.argv
    try:
        sys.argv = ['reccmp-reccmp', *arguments]
        result = compare_main()
        if len(applied) != len(config['operands']):
            raise ValueError('Comparator did not validate every configured global operand.')
        if config.get('folded_identities') and folded['records'] is None:
            raise ValueError('Comparator did not reach the folded identity binding.')
        save(config['validation'], [applied[key] for key in sorted(applied)])
        if 'folded_validation' in config:
            save(config['folded_validation'], folded['records'] or [])
        if 'unfolded_validation' in config:
            if folded['unfolded'] is None or not all(item['bound'] for item in folded['unfolded']):
                raise ValueError('An unfolded identity did not keep its own rebuilt address.')
            save(config['unfolded_validation'], folded['unfolded'])
        if 'static_validation' in config:
            if folded['statics'] is None:
                raise ValueError('Comparator did not reach the static identity binding.')
            save(config['static_validation'], folded['statics'])
        if 'static_data_validation' in config:
            if folded['static_data'] is None:
                raise ValueError('Comparator did not reach the static data identity binding.')
            save(config['static_data_validation'], folded['static_data'])
        return result
    finally:
        FunctionComparator.compare_function = original_compare
        reccmp_core.load_cvdump, reccmp_core.match_lines = original_load_cvdump, original_match_lines
        reccmp_core.load_markers = original_load_markers
        CvdumpSymbolsParser.read_line = original_read_line
        sys.argv = previous_arguments


def global_operand_command(tool, metadata, target, source, sources, folder, command, folded=(),
                           statics=(), copies=(), unfolded=(), static_data=()):
    """Without configured operands, folded or static identities or equivalent
    copies, return the ordinary reccmp command unchanged. Otherwise also return
    the validation paths."""
    specs = comparison_global_operand_specs(metadata, target)
    if not specs and not folded and not statics and not copies and not unfolded and not static_data:
        return command, None, None
    linked = (folder / 'link.rsp').read_text().splitlines() if specs else []
    for item in specs:
        path = source / item['source']
        obj = folder / (path.stem + '.obj')
        if path not in sources or linked.count('"' + obj.name + '"') != 1:
            raise ValueError('Global operand must name a compiled and linked game source.')
        item.update(object=str(obj), object_sha256=digest(obj))
    config, validation = folder / 'global-operands.json', folder / 'global-operands-validated.json'
    folded_validation = folder / 'folded-identities-validated.json'
    static_validation = folder / 'static-identities-validated.json'
    static_data_validation = folder / 'static-data-identities-validated.json'
    unfolded_validation = folder / 'unfolded-identities-validated.json'
    unfolded_validation.unlink(missing_ok=True)
    validation.unlink(missing_ok=True)
    folded_validation.unlink(missing_ok=True)
    static_validation.unlink(missing_ok=True)
    static_data_validation.unlink(missing_ok=True)
    save(config, {'operands': specs, 'validation': str(validation),
                  **({'folded_identities': list(folded), 'folded_validation': str(folded_validation)}
                     if folded else {}),
                  **({'static_identities': list(statics), 'static_validation': str(static_validation)}
                     if statics else {}),
                  **({'static_data_identities': list(static_data),
                      'static_data_validation': str(static_data_validation)} if static_data else {}),
                  **({'equivalent_copies': list(copies)} if copies else {}),
                  **({'unfolded_identities': list(unfolded), 'unfolded_validation': str(unfolded_validation)}
                     if unfolded else {})})
    interpreter = Path(tool.reccmp).parent / ('python.exe' if os.name == 'nt' else 'python')
    if not interpreter.is_file():
        raise ValueError('Comparator policies require the Python interpreter beside reccmp-reccmp.')
    return ([str(interpreter), str(Path(__file__).resolve()), 'compare-global-operands',
             str(config), *command[1:]], validation if specs else None,
            folded_validation if folded else None)


FUNCTION_ANNOTATION = re.compile(r'^[ \t]*//[ \t]*(?:FUNCTION|LIBRARY|SYNTHETIC|TEMPLATE|STUB):[ \t]*'
                                 r'BEACHLIFE[ \t]+0x([0-9a-fA-F]{1,8})\b', re.M)


def annotated_function_addresses(paths):
    """Original function addresses that prepared source bodies already annotate."""
    found = {}
    for path in paths:
        for match in FUNCTION_ANNOTATION.finditer(path.read_text(errors='replace')):
            found.setdefault(int(match[1], 16), path)
    return found


def unfolded_annotations(paths, metadata_rows, rebuilt, publics):
    """Original addresses that several prepared bodies annotate but LINK kept apart.

    Several annotations name one original address when the original shares a
    body by identical-code folding (FOLDED copies). If the rebuilt copies
    differ, for example through different inlining options, LINK cannot fold
    them and callers of a copy name another function than the original. Each
    record names the CSV identity at the address, the rebuilt address LINK gave
    it, the only name there, and the annotating sources.
    """
    bodies = {}
    for path in paths:
        text = path.read_text(errors='replace')
        for match in FUNCTION_ANNOTATION.finditer(text):
            # Annotations stacked over one definition name one body.
            body = re.compile(r'^[ \t]*(?!//)\S', re.M).search(text, match.end())
            bodies.setdefault(int(match[1], 16), set()).add((path.name, body.start() if body else -1))
    symbols = {int(row['address'], 16): row['symbol'] for row in metadata_rows
               if row.get('type') in FOLDED_ALIAS_TYPES and row.get('symbol')}
    result = []
    for address, found in sorted(bodies.items()):
        symbol = symbols.get(address)
        recomp = rebuilt.get(symbol) if symbol else None
        if len(found) < 2 or recomp is None or publics.get(recomp, set()) - {symbol}:
            continue
        result.append({'address': f'0x{address:08x}', 'symbol': symbol, 'recomp': f'0x{recomp:08x}',
                       'sources': sorted(name for name, _ in found)})
    return result


FUNCTION_FOLDED_ANNOTATION = re.compile(r'^[ \t]*//[ \t]*FUNCTION:[ \t]*BEACHLIFE[ \t]+'
                                        r'0x([0-9a-fA-F]{1,8})\b([^\n]*)$', re.M)


def unmarked_folded_annotations(paths, functions, metadata_rows, rebuilt, publics):
    """Credited rows that LINK folds with other code under plain annotations only.

    ICF keeps the PDB lines of one copy of a folded group, and which copy it
    keeps can change whenever a new body joins the group. A row whose
    annotations are all plain then loses its lines and reccmp no longer finds
    it; a FOLDED annotation makes the comparator bind it at its map address.
    Diagnostic only: each record names the row, its rebuilt address, the
    other map names there and the annotating sources.
    """
    plain, marked = {}, set()
    for path in paths:
        for match in FUNCTION_FOLDED_ANNOTATION.finditer(path.read_text(errors='replace')):
            address = int(match[1], 16)
            if 'FOLDED' in match[2].split():
                marked.add(address)
            else:
                plain.setdefault(address, set()).add(path.name)
    symbols = {int(row['address'], 16): row['symbol'] for row in metadata_rows
               if row.get('type') in FOLDED_ALIAS_TYPES and row.get('symbol')}
    result = []
    for item in functions:
        address = int(item['address'], 16)
        symbol = symbols.get(address)
        recomp = rebuilt.get(symbol) if symbol else None
        if address not in plain or address in marked or recomp is None:
            continue
        others = sorted(publics.get(recomp, set()) - {symbol})
        if others:
            result.append({'address': f'0x{address:08x}', 'symbol': symbol, 'recomp': f'0x{recomp:08x}',
                           'other_names': others, 'sources': sorted(plain[address])})
    return result


def unfolded_identity_pairs(records):
    """Original/rebuilt pairs that bind each unfolded CSV identity first.

    reccmp resolves a FUNCTION annotation through the PDB lines of its body.
    LINK keeps the lines of only one copy of a folded group, so when several
    bodies annotate one original address, the annotation that happens to own
    the surviving copy can claim the address before the CSV symbol does, and
    which copy survives changes with every linked object. Binding the CSV
    identity that LINK left alone at its own address keeps the pairing fixed.
    """
    return [(int(item['address'], 16), int(item['recomp'], 16)) for item in records]


def unfolded_identity_results(records, original_match):
    """Validation records: whether each unfolded identity kept its own address."""
    return [dict(item, bound=original_match(int(item['address'], 16)) == int(item['recomp'], 16))
            for item in records]


def verify_comparison_anchor_alias_links(records, publics):
    """An alternate anchor name must be the same linked code, never a lookup rewrite."""
    addresses = {}
    for address, names in publics.items():
        for name in names:
            addresses.setdefault(name, set()).add(address)
    for record in records:
        if not record.get('aliases'):
            continue
        primary = addresses.get(record['symbol'], set())
        if len(primary) != 1 or any(addresses.get(alias['symbol'], set()) != primary
                                    for alias in record['aliases']):
            raise ValueError('Comparison anchor aliases must fold to their primary LINK address.')
        record['alias_recomp'] = f'0x{next(iter(primary)):08x}'


def generate_comparison_anchors(metadata, source, folder, specs):
    """Generate ignored matching-only definitions; never add them to an export."""
    if not specs:
        return [], []
    destination = (folder / 'comparison-only').resolve()
    if (not destination.is_relative_to(ROOT.resolve()) or
            destination.is_relative_to(metadata.resolve()) or
            destination.is_relative_to(source.resolve())):
        raise ValueError('Comparison anchors require output outside reconstructed source.')
    ignored = subprocess.run(['git', 'check-ignore', '--quiet', str(destination)], cwd=ROOT,
                             capture_output=True, text=True, check=False)
    if ignored.returncode != 0:
        raise ValueError('Comparison anchors require ignored output inside this repository.')
    paths = [destination / ('anchor_' + item['address'][2:].lower() + '.cpp') for item in specs]
    if destination.exists() and any(path not in paths for path in destination.iterdir()):
        raise ValueError('Unexpected files in comparison-only output; use a fresh build directory.')
    for item in specs:
        header = (source / item['header']).resolve()
        if not header.is_relative_to(source.resolve()) or not header.is_file():
            raise ValueError('Comparison anchor header is not an actual source input.')
    # A callee whose real body is already in the export (matched or not) keeps
    # that body: a CSV identity names it. An anchor would add a second
    # annotation for the address and a duplicate definition.
    annotated = annotated_function_addresses(
        [*sorted(source.rglob('*.cpp')), *sorted((metadata / 'support').glob('*.cpp'))])
    for item in specs:
        if int(item['address'], 16) in annotated:
            raise ValueError(f'Comparison anchor {item["address"]} duplicates the prepared body in '
                             f'{annotated[int(item["address"], 16)].name}; use its CSV identity instead.')
    destination.mkdir(parents=True, exist_ok=True)
    records = []
    for item, path in zip(specs, paths):
        names = (['argument'] if len(item['parameters']) == 1 else
                 ['argument' + str(index) for index in range(1, len(item['parameters']) + 1)])
        parameters = ', '.join(anchor_parameter(parameter, name)
                               for parameter, name in zip(item['parameters'], names))
        shape, _, owner = item['kind'].rpartition('-')
        if shape == 'void':
            statement = ''.join('    (void)' + name + ';\n' for name in names)
        else:
            value = {'null-pointer': '0', 'false': 'false', 'integer': '0',
                     'float': '0.0f', 'double': '0.0', 'aggregate': item['return_type'] + '()',
                     'null-callback': '0'}[shape]
            statement = f'    return {value};\n'
        declaration, convention = '', ''
        if owner == 'function':
            convention = item.get('calling_convention', '__cdecl') + ' '
            # A free definition alone could invent a missing declaration. Resolve
            # the precise typed address BEFORE defining it, against the header.
            declaration = (f'typedef {item["return_type"]} ({convention}*comparison_anchor_signature)'
                           f'({", ".join(anchor_parameter(parameter) for parameter in item["parameters"])});\n'
                           'static comparison_anchor_signature const comparison_anchor_declaration = '
                           f'&{item["name"]};\n\n')
        qualifier = ' ' + item['qualifier'] if item.get('qualifier') else ''
        # A file-local marker keeps identical-COMDAT folding from merging an
        # anchor with another anchor or with a credited body of the same code.
        body = (f'#include "{item["header"]}"\n\n'
                '// GENERATED COMPARISON-ONLY ANCHOR. Never execute this image.\n'
                '// This is no implementation or qualification of the original dependency.\n'
                'static volatile unsigned int comparison_anchor_marker;\n\n' + declaration +
                f'// FUNCTION: BEACHLIFE {item["address"]}\n'
                f'{item["return_type"]} {convention}{item["name"]}({parameters}){qualifier}\n'
                '{\n'
                f'    comparison_anchor_marker = {item["address"]};\n' + statement + '}\n')
        for index, alias in enumerate(item.get('aliases', []), 1):
            body += ('\n// Alternate name of the same unqualified dependency; LINK must fold it.\n'
                     f'static comparison_anchor_signature const comparison_anchor_alias_{index} = '
                     f'&{alias["name"]};\n\n'
                     f'{item["return_type"]} {convention}{alias["name"]}({parameters}){qualifier}\n'
                     '{\n'
                     f'    comparison_anchor_marker = {item["address"]};\n' + statement + '}\n')
        if item.get('aliases'):
            # VC6 ICF does not fold relocations to a file-local data symbol,
            # even within one object. Give this anchor's shared marker one
            # address-specific external identity; other anchors stay distinct.
            body = body.replace('static volatile unsigned int comparison_anchor_marker;',
                                'volatile unsigned int comparison_anchor_marker;')
            body = body.replace('comparison_anchor_marker',
                                'comparison_anchor_marker_' + item['address'][2:].lower())
            # LINK retains lines for only one folded definition. The explicit
            # CSV identity and checked LINK address bind this dependency;
            # a line annotation on the discarded definition would be invalid.
            body = body.replace(f'// FUNCTION: BEACHLIFE {item["address"]}\n',
                                '// Folded dependency bound by its CSV identity and LINK address.\n')
        if path.exists() and path.read_text() != body:
            raise ValueError('Comparison-only source changed; use a fresh build directory.')
        if not path.exists():
            path.write_text(body)
        records.append({'address': item['address'], 'original_bytes': item['size'],
                        'name': item['name'], 'symbol': item['symbol'],
                        **({'aliases': item['aliases']} if item.get('aliases') else {}),
                        'source': str(path.relative_to(ROOT)), 'sha256': digest(path),
                        **({'stlport': True} if item.get('stlport') else {}),
                        'qualified': False, 'image_execution_permitted': False})
    return paths, records


# VC6 calls these exception-aware array helpers for `new T[n]` and `delete[]`
# of a class with a destructor, and for local arrays of one, under /GX. They are
# static runtime-library code; the comparison link has only an import library,
# so a caller needs an identity. The non-EH `vector constructor/destructor
# iterator' (??_H, ??_I) are COMDATs each calling object defines: they need
# only their CSV row and never an identity object.
VECTOR_ITERATORS = {"`eh vector constructor iterator'": '??_L@YGXPAXIHP6EX0@Z1@Z',
                    "`eh vector destructor iterator'": '??_M@YGXPAXIHP6EX0@Z@Z'}
# Static arithmetic helpers the compiler calls by name, such as the signed
# 64-bit division of `total / 10`. The retail image links the runtime body; the
# comparison link has no static runtime library, so a caller needs an identity.
RUNTIME_HELPERS = {'_alldiv': '__alldiv'}


def comparison_data_specs(metadata, target):
    """Typed, initialized retail data for the ignored comparison link only."""
    specs = target.get('comparison_data_anchors', [])
    if not isinstance(specs, list):
        raise ValueError('comparison_data_anchors must be a list.')
    rows = game_metadata_rows(metadata)
    ranges = [(int(item['address'], 16), int(item['address'], 16) + item['size'])
              for key in ('functions', 'library_functions', 'unclassified_functions')
              for item in target.get(key, [])]
    names, symbols = set(), set()
    required = {'address', 'size', 'name', 'symbol', 'header', 'type', 'count'}
    for item in specs:
        if (not isinstance(item, dict) or set(item) != required or
                not isinstance(item['address'], str) or
                not re.fullmatch(r'0x[0-9a-fA-F]{1,8}', item['address']) or
                type(item['size']) is not int or item['size'] <= 0 or
                type(item['count']) is not int or item['count'] <= 0 or
                item['size'] % item['count'] or
                not anchor_named_type(item['name']) or
                not isinstance(item['symbol'], str) or
                not re.fullmatch(r'(?:\?[^,\s]+|_[A-Za-z_][A-Za-z_0-9]*)', item['symbol']) or
                not isinstance(item['header'], str) or
                not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.h', item['header']) or
                not isinstance(item['type'], str) or
                not (item['type'] in ANCHOR_SCALARS or anchor_named_type(item['type']))):
            raise ValueError('Unsupported comparison-only data declaration.')
        start, end = int(item['address'], 16), int(item['address'], 16) + item['size']
        identity = [row for row in rows if int(row['address'], 16) == start]
        if (len(identity) != 1 or identity[0]['type'] != 'global' or
                identity[0]['size'] != str(item['size']) or identity[0]['symbol'] != item['symbol']):
            raise ValueError('Comparison data must match one explicit global CSV identity.')
        if (end > 0x100000000 or item['name'] in names or item['symbol'] in symbols or
                any(start < right and left < end for left, right in ranges)):
            raise ValueError('Comparison data must be distinct from code and other data providers.')
        names.add(item['name'])
        symbols.add(item['symbol'])
        ranges.append((start, end))
    return specs


def read_initialized_data(path, address, size):
    """Read one initialized, non-executable PE data section; never original code."""
    data = path.read_bytes()
    payload = read_va(path, address, size)  # Validates the PE32/x86 header and file bounds.
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    base = struct.unpack_from('<I', data, pe + 52)[0]
    headers = pe + 24 + struct.unpack_from('<H', data, pe + 20)[0]
    for index in range(struct.unpack_from('<H', data, pe + 6)[0]):
        entry = headers + index * 40
        rva, length = struct.unpack_from('<II', data, entry + 12)
        flags = struct.unpack_from('<I', data, entry + 36)[0]
        if base + rva <= address and address + size <= base + rva + length:
            if not flags & 0x40 or flags & (0x20 | 0x20000000):
                raise ValueError('Comparison data cannot copy code or an executable section.')
            return payload
    raise ValueError('Comparison data must fit within one initialized data section.')


def comparison_data_object(symbol, payload):
    """One writable data symbol and its bytes; no code, relocations or helpers."""
    name = symbol.encode('ascii') + b'\0'
    table = 60 + len(payload)
    header = struct.pack('<HHIIIHH', 0x14c, 1, 0, table, 1, 0, 0)
    section = struct.pack('<8sIIIIIIHHI', b'.data', 0, 0, len(payload), 60,
                          0, 0, 0, 0, 0xc0300040)
    entry = struct.pack('<IIIhHBB', 0, 4, 0, 1, 0, 2, 0)
    return header + section + payload + entry + struct.pack('<I', 4 + len(name)) + name


def generate_comparison_data(metadata, source, folder, original, specs):
    """Materialize pinned original data outside exports and all tracked sources."""
    if not specs:
        return [], [], []
    destination = (folder / 'comparison-data').resolve()
    if (not destination.is_relative_to(ROOT.resolve()) or
            destination.is_relative_to(metadata.resolve()) or
            destination.is_relative_to(source.resolve())):
        raise ValueError('Comparison data requires output outside reconstructed source.')
    ignored = subprocess.run(['git', 'check-ignore', '--quiet', str(destination)], cwd=ROOT,
                             capture_output=True, text=True, check=False)
    if ignored.returncode != 0:
        raise ValueError('Comparison data requires ignored output inside this repository.')
    sources, objects, records = [], [], []
    destination.mkdir(parents=True, exist_ok=True)
    for item in specs:
        header = (source / item['header']).resolve()
        if not header.is_relative_to(source.resolve()) or not header.is_file():
            raise ValueError('Comparison data header is not an actual source input.')
        address = item['address'][2:].lower()
        declaration = destination / ('data_declaration_' + address + '.cpp')
        obj = destination / ('data_' + address + '.obj')
        payload = read_initialized_data(original, int(item['address'], 16), item['size'])
        body = (f'#include "{item["header"]}"\n\n'
                '// GENERATED COMPARISON-ONLY DATA REFERENCE. Never execute this image.\n'
                '// The original bytes stay in ignored build output, never the source export.\n'
                f'typedef {item["type"]} comparison_data_array[{item["count"]}];\n'
                f'typedef char comparison_data_size[sizeof(comparison_data_array) == {item["size"]} ? 1 : -1];\n'
                f'extern "C" __declspec(dllexport) comparison_data_array* comparison_data_reference_{address}'
                f' = &{item["name"]};\n')
        encoded = comparison_data_object(item['symbol'], payload)
        for path, contents in ((declaration, body.encode()), (obj, encoded)):
            if path.exists() and path.read_bytes() != contents:
                raise ValueError('Comparison-only data input changed; use a fresh build directory.')
            if not path.exists():
                path.write_bytes(contents)
        sources.append(declaration)
        objects.append(obj)
        records.append({'address': item['address'], 'original_bytes': item['size'],
                        'name': item['name'], 'symbol': item['symbol'],
                        'source': str(declaration.relative_to(ROOT)), 'source_sha256': digest(declaration),
                        'object': str(obj.relative_to(ROOT)), 'sha256': digest(obj),
                        'data_sha256': hashlib.sha256(payload).hexdigest(), 'code_bytes': 0,
                        'qualified': False, 'image_execution_permitted': False})
    if any(path not in sources + objects for path in destination.iterdir()):
        raise ValueError('Unexpected files in comparison-data output; use a fresh build directory.')
    return sources, objects, records


def verify_comparison_data_links(folder, records, binary):
    """Require the typed header reference, sole provider, and exact linked data bytes."""
    if not records:
        return
    publics = map_public_names(binary.with_suffix('.map'))
    for record in records:
        declaration = ROOT / record['source']
        provider = ROOT / record['object']
        defined, undefined = coff_external_symbols(folder / (declaration.stem + '.obj'))
        if record['symbol'] not in undefined or record['symbol'] in defined:
            raise ValueError('Comparison data must resolve the exact typed header reference.')
        if (digest(provider) != record['sha256'] or digest(declaration) != record['source_sha256'] or
                coff_external_symbols(provider) != ({record['symbol']}, set())):
            raise ValueError('Comparison data provider changed during the build.')
        addresses = [address for address, names in publics.items() if record['symbol'] in names]
        if len(addresses) != 1:
            raise ValueError('Comparison data must have one LINK address.')
        payload = read_initialized_data(binary, addresses[0], record['original_bytes'])
        if hashlib.sha256(payload).hexdigest() != record['data_sha256']:
            raise ValueError('Linked comparison data differs from the pinned original bytes.')
        record['recomp'] = f'0x{addresses[0]:08x}'



def lifetime_identity_kind(name, symbol):
    """Constructor, destructor or array-helper identity, from its exact decoration.

    VC6 decorates a constructor ??0Class@@<access>AE@<parameters>Z and a
    destructor ??1Class@@<access>AE@XZ; only the class name is taken from it.
    A scalar deleting destructor needs no identity: VC6 generates it as a
    COMDAT wherever the class vtable is emitted. A nested class is decorated
    innermost scope first: Outer::Inner::~Inner is ??1Inner@Outer@@QAE@XZ.
    The runtime's two exception-aware vector iterators and its static
    arithmetic helpers are identified by their exact name and symbol only.
    """
    if isinstance(name, str) and name in VECTOR_ITERATORS:
        return 'vector-iterator' if VECTOR_ITERATORS[name] == symbol else None
    if isinstance(name, str) and name in RUNTIME_HELPERS:
        return 'runtime-helper' if RUNTIME_HELPERS[name] == symbol else None
    parts = name.split('::') if isinstance(name, str) else []
    scopes = parts[:-1]
    if (len(parts) < 2 or not isinstance(symbol, str) or
            any(not re.fullmatch(ANCHOR_IDENTIFIER, scope) or scope in ANCHOR_KEYWORDS for scope in scopes)):
        return None
    owner = '@'.join(re.escape(scope) for scope in reversed(scopes))
    if parts[-1] == scopes[-1] and re.fullmatch(r'\?\?0' + owner + r'@@[AIQ]AE@(?:XZ|[^,\s@?][^,\s]*@Z)',
                                                symbol):
        return 'constructor'
    if parts[-1] == '~' + scopes[-1] and re.fullmatch(r'\?\?1' + owner + r'@@[AIQEMU]AE@XZ', symbol):
        return 'destructor'
    return None


def comparison_lifetime_specs(metadata, target):
    """Validate constructor/destructor and array-helper identities kept apart from credited code."""
    specs = target.get('comparison_lifetime_anchors', [])
    if not isinstance(specs, list):
        raise ValueError('comparison_lifetime_anchors must be a list.')
    if not specs:
        return []
    credited = [item for key in ('functions', 'library_functions', 'unclassified_functions')
                for item in target.get(key, [])]
    anchors = target.get('comparison_anchors', [])
    ranges = [(int(item['address'], 16), int(item['address'], 16) + item['size'])
              for item in (*credited, *anchors)]
    names = {item['name'] for item in (*credited, *anchors)}
    rows = game_metadata_rows(metadata)
    taken = {int(item['address'], 16) for item in (*credited, *anchors)}
    symbols = {row['symbol'] for row in rows if int(row['address'], 16) in taken}
    for item in specs:
        # A runtime array helper has no declaration in any header.
        helper = isinstance(item, dict) and lifetime_identity_kind(
            item.get('name'), item.get('symbol')) in ('vector-iterator', 'runtime-helper')
        if (not isinstance(item, dict) or
                set(item) != {'address', 'size', 'name', 'symbol', *(() if helper else ('header',))} or
                not isinstance(item['address'], str) or
                not re.fullmatch(r'0x[0-9a-fA-F]{1,8}', item['address']) or
                type(item['size']) is not int or item['size'] <= 0 or
                lifetime_identity_kind(item['name'], item['symbol']) is None or
                (not helper and (not isinstance(item['header'], str) or
                                 not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.h', item['header'])))):
            raise ValueError('Unsupported comparison-only lifetime identity.')
        start, end = int(item['address'], 16), int(item['address'], 16) + item['size']
        if (end > 0x100000000 or item['name'] in names or item['symbol'] in symbols or
                any(start < right and left < end for left, right in ranges)):
            raise ValueError('Comparison-only lifetime identities must be distinct from credited '
                             'functions, anchors and each other.')
        rows_at_address = [row for row in rows if int(row['address'], 16) == start]
        if (len(rows_at_address) != 1 or rows_at_address[0]['type'] != ('library' if helper else 'function') or
                rows_at_address[0]['size'] != str(item['size']) or
                rows_at_address[0]['symbol'] != item['symbol']):
            raise ValueError('Comparison-only lifetime identity must match one explicit CSV identity.')
        ranges.append((start, end))
        names.add(item['name'])
        symbols.add(item['symbol'])
    return specs


def lifetime_identity_object(address, symbol):
    """An x86 COFF object defining only the decorated symbol, as a trap.

    It carries no constructor or destructor semantics (no base or member
    calls, vptr stores or vtable), so it cannot stand in for the original
    body: `mov eax, <original address>` names it, then int3 traps.
    """
    code = b'\xb8' + struct.pack('<I', address) + b'\xcc' * 3
    name = symbol.encode('ascii') + b'\0'
    raw = 20 + 40
    table = raw + len(code)
    header = struct.pack('<HHIIIHH', 0x14c, 1, 0, table, 1, 0, 0)
    # .text: code, 16-byte alignment, execute and read; not a COMDAT, so
    # /OPT:ICF never folds one identity into another.
    section = struct.pack('<8sIIIIIIHHI', b'.text', 0, 0, len(code), raw, 0, 0, 0, 0, 0x60500020)
    entry = struct.pack('<IIIhHBB', 0, 4, 0, 1, 0x20, 2, 0)
    return header + section + code + entry + struct.pack('<I', 4 + len(name)) + name


def generate_lifetime_identities(metadata, source, folder, specs):
    """Write ignored comparison-only identity objects; never part of an export."""
    if not specs:
        return [], []
    destination = (folder / 'comparison-lifetime').resolve()
    if (not destination.is_relative_to(ROOT.resolve()) or
            destination.is_relative_to(metadata.resolve()) or
            destination.is_relative_to(source.resolve())):
        raise ValueError('Lifetime identities require output outside reconstructed source.')
    ignored = subprocess.run(['git', 'check-ignore', '--quiet', str(destination)], cwd=ROOT,
                             capture_output=True, text=True, check=False)
    if ignored.returncode != 0:
        raise ValueError('Lifetime identities require ignored output inside this repository.')
    paths = [destination / ('lifetime_' + item['address'][2:].lower() + '.obj') for item in specs]
    if destination.exists() and any(path not in paths for path in destination.iterdir()):
        raise ValueError('Unexpected files in comparison-lifetime output; use a fresh build directory.')
    annotated = annotated_function_addresses(
        [*sorted(source.rglob('*.cpp')), *sorted((metadata / 'support').glob('*.cpp'))])
    for item in specs:
        address = int(item['address'], 16)
        if address in annotated:
            raise ValueError(f'Lifetime identity {item["address"]} duplicates the prepared body in '
                             f'{annotated[address].name}; use its CSV identity instead.')
        if lifetime_identity_kind(item['name'], item['symbol']) in ('vector-iterator', 'runtime-helper'):
            continue
        # The shared declaration must exist; LINK then proves the decoration
        # against the callers' undefined references.
        header = (source / item['header']).resolve()
        if not header.is_relative_to(source.resolve()) or not header.is_file():
            raise ValueError('Lifetime identity header is not an actual source input.')
        text = header.read_text(errors='replace')
        scopes = item['name'].split('::')[:-1]
        declaration = {'constructor': r'(?<![A-Za-z_0-9~])', 'destructor': r'~'}[
                           lifetime_identity_kind(item['name'], item['symbol'])] + scopes[-1] + r'[ \t]*\('
        # Every enclosing class of a nested one is defined in the same header.
        if (any(not re.search(r'\b(?:struct|class)[ \t]+' + scope + r'\b[^;]*?\{', text) for scope in scopes) or
                not re.search(declaration, text)):
            raise ValueError(f'{item["header"]} does not declare {item["name"]}.')
    destination.mkdir(parents=True, exist_ok=True)
    records = []
    for item, path in zip(specs, paths):
        body = lifetime_identity_object(int(item['address'], 16), item['symbol'])
        if path.exists() and path.read_bytes() != body:
            raise ValueError('Comparison-only lifetime object changed; use a fresh build directory.')
        if not path.exists():
            path.write_bytes(body)
        verify_comparison_anchor_object(path, item['symbol'])
        records.append({'address': item['address'], 'original_bytes': item['size'],
                        'name': item['name'], 'symbol': item['symbol'],
                        'kind': lifetime_identity_kind(item['name'], item['symbol']),
                        'object': str(path.relative_to(ROOT)), 'sha256': digest(path),
                        'code_bytes': len(body) - 20 - 40 - 18 - 4 - len(item['symbol']) - 1,
                        'qualified': False, 'image_execution_permitted': False})
    return paths, records


def coff_external_symbols(path):
    """Defined and undefined external names of an x86 COFF object."""
    data = Path(path).read_bytes()
    if len(data) < 20 or struct.unpack_from('<H', data)[0] != 0x14c:
        raise ValueError(f'Expected an x86 COFF object: {path}')
    offset, count = struct.unpack_from('<II', data, 8)
    strings = offset + count * 18
    if offset < 20 or strings + 4 > len(data):
        raise ValueError(f'Truncated COFF symbol table: {path}')
    string_size, = struct.unpack_from('<I', data, strings)
    if string_size < 4 or strings + string_size > len(data):
        raise ValueError(f'Truncated COFF string table: {path}')
    defined, undefined, index = set(), set(), 0
    while index < count:
        entry = offset + index * 18
        auxiliary = data[entry + 17]
        if index + 1 + auxiliary > count:
            raise ValueError(f'Truncated COFF auxiliary records: {path}')
        section, = struct.unpack_from('<h', data, entry + 12)
        if data[entry + 16] == 2:
            name = data[entry:entry + 8]
            if name[:4] == b'\0' * 4:
                start, = struct.unpack_from('<I', name, 4)
                end = data.find(b'\0', strings + start, strings + string_size)
                if not 4 <= start < string_size or end == -1:
                    raise ValueError(f'Invalid COFF symbol name: {path}')
                name = data[strings + start:end]
            else:
                name = name.rstrip(b'\0')
            name = name.decode('ascii', 'replace')
            if section > 0:
                defined.add(name)
            elif section == 0 and struct.unpack_from('<I', data, entry + 8)[0] == 0:
                undefined.add(name)
        index += 1 + auxiliary
    return defined, undefined


def verify_lifetime_identity_links(folder, records, map_path):
    """Each identity must resolve a real caller reference and nothing else."""
    if not records:
        return
    arguments = [line.strip().strip('"') for line in (folder / 'link.rsp').read_text().splitlines()]
    compiled = [folder / name for name in arguments if re.fullmatch(r'[^\\/:"]+\.obj', name)]
    references, definitions = set(), set()
    for path in compiled:
        defined, undefined = coff_external_symbols(path)
        references |= undefined
        definitions |= defined
    owners = {}
    for line in map_path.read_text(errors='replace').splitlines():
        parts = line.split()
        if len(parts) >= 4 and re.fullmatch(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{8}', parts[0]):
            owners.setdefault(parts[1], set()).add(parts[-1])
    for record in records:
        obj = Path(record['object']).name
        if record['symbol'] not in references:
            raise ValueError(f'No compiled object calls lifetime identity {record["symbol"]}.')
        if record['symbol'] in definitions or owners.get(record['symbol']) != {obj}:
            raise ValueError(f'Lifetime identity {record["symbol"]} is not defined only by {obj}.')
        if sum(Path(argument.replace('\\', '/')).name == obj for argument in arguments) != 1:
            raise ValueError(f'Lifetime identity object {obj} is not linked exactly once.')


def game_target(metadata):
    """Validate every registered group before invoking matching build tools."""
    path = metadata / 'targets/beachlife-uk-1.1.json'
    target = json.loads(path.read_text())
    if not isinstance(target, dict) or 'functions' not in target:
        raise ValueError('The matching target requires a functions list.')
    merge_target_fragments(metadata, target)
    game_metadata_rows(metadata)
    seen = set()
    for key in ('functions', 'library_functions', 'unclassified_functions'):
        items = target.get(key, [])
        if not isinstance(items, list):
            raise ValueError(f'{key} must be a function list.')
        for item in items:
            if (not isinstance(item, dict) or
                    not isinstance(item.get('name'), str) or not item['name'].strip() or
                    not isinstance(item.get('address'), str) or
                    not re.fullmatch(r'0x[0-9a-fA-F]{1,8}', item['address']) or
                    type(item.get('size')) is not int or item['size'] <= 0):
                raise ValueError(f'{key} needs named functions with a 32-bit address and positive integer size.')
            start = int(item['address'], 16)
            if start + item['size'] > 0x100000000:
                raise ValueError('A registered function extends outside the 32-bit image.')
            if start in seen:
                raise ValueError(f'Duplicate function address across matching groups: {item["address"]}')
            seen.add(start)
    comparison_anchor_specs(metadata, target)
    comparison_lifetime_specs(metadata, target)
    comparison_data_specs(metadata, target)
    comparison_global_operand_specs(metadata, target)
    game_runtime_cdecl_imports(target)
    game_runtime_old_names(target)
    return path, target


def verify_sdk_headers(metadata, include):
    """Check the declared SDK inputs without copying any SDK contents."""
    specification = json.loads((metadata / 'win32-imports.json').read_text())
    if not isinstance(specification, dict) or (
            specification.get('schema'), specification.get('architecture'),
            specification.get('calling_convention')) != (1, 'x86', 'stdcall'):
        raise ValueError('Unsupported platform import specification.')
    headers = specification.get('headers_sha256')
    if not isinstance(headers, dict) or not headers:
        raise ValueError('The platform specification needs pinned SDK headers.')
    seen = set()
    for name, expected in headers.items():
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.[Hh]', name) or
                not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected) or
                name.casefold() in seen):
            raise ValueError('SDK pins need unique header basenames and SHA-256 digests.')
        seen.add(name.casefold())
    for name, expected in headers.items():
        if digest(include / name) != expected:
            raise ValueError(f'Platform header mismatch: {name}')
    return headers


def game(tool, args):
    metadata = tool.decomp_root
    target_path, target = game_target(metadata)
    stlport_include, stlport_headers = verify_stlport(args.stlport)
    sdk_headers = verify_sdk_headers(metadata, tool.compiler.parent / 'Include')
    original = verify_original(args.original, target)
    source = args.source.resolve()
    sources = sorted(source.rglob('*.cpp'))
    support = metadata / 'support'
    support_sources = sorted(support.glob('*.cpp'))
    if not sources:
        raise ValueError('No matching source files found.')
    compile_options = game_source_compile_options(target, [*sources, *support_sources])
    stdcall_imports = game_stdcall_imports(target)
    runtime_imports = game_runtime_stdcall_imports(target)
    cdecl_imports = game_runtime_cdecl_imports(target)
    old_names = game_runtime_old_names(target)
    original_stdcall_imports = verify_stdcall_pe_imports(original, stdcall_imports, exact=False)
    original_runtime_imports = verify_runtime_original_imports(original, runtime_imports)
    original_cdecl_imports = verify_runtime_cdecl_imports(original, cdecl_imports)
    original_old_names = verify_runtime_old_names(original, old_names)
    # The fixture is part of the patchable source export, never a game driver.
    entry = metadata / 'fixtures/game.cpp'
    if not entry.is_file():
        raise ValueError('Prepared source has no comparison retention fixture.')
    fixtures = registration_files(metadata, 'fixtures/game.d', r'fixture_[0-9a-f]{8}\.cpp')
    stlport_sources = game_stlport_sources(target, [*sources, *support_sources, entry, *fixtures])
    folder = tool.output / 'game'
    # Report consumers use one fingerprinted target, including fragment entries.
    # Keep the legacy target path and bytes unchanged when no fragments exist.
    if registration_files(metadata, 'targets/beachlife-uk-1.1.d', r'[0-9a-f]{8}\.json'):
        folder.mkdir(parents=True, exist_ok=True)
        target_path = folder / 'target.json'
        save(target_path, target)
    anchor_specs = comparison_anchor_specs(metadata, target)
    anchors, anchor_records = generate_comparison_anchors(metadata, source, folder, anchor_specs)
    # Opted-in anchors compile with the same STLport include and define.
    stlport_units = [*stlport_sources, *(path for path, item in zip(anchors, anchor_specs) if item.get('stlport'))]
    standalone_fixtures, fixture_units, stlport_fixture_units, fixture_group_records = fixture_groups(
        fixtures, stlport_units, folder)
    stlport_units.extend(stlport_fixture_units)
    lifetime_objects, lifetime_records = generate_lifetime_identities(
        metadata, source, folder, comparison_lifetime_specs(metadata, target))
    data_sources, data_objects, data_records = generate_comparison_data(
        metadata, source, folder, original, comparison_data_specs(metadata, target))
    inputs = set([target_path, *sources, *anchors, *lifetime_objects, *fixture_units,
                  *data_sources, *data_objects, *source.rglob('*.h'),
                  *(path for path in metadata.rglob('*') if path.is_file()),
                  ROOT / 'tools/matching_imports.py', ROOT / 'tools/prepare_sources.py',
                  STLPORT_PIN, *stlport_headers,
                  Path(__file__).resolve()])
    manifest_path = getattr(args, 'prepared_manifest', None)
    if manifest_path is not None:
        manifest = json.loads(manifest_path.read_text())
        inputs.update([manifest_path, SOURCE_PIN])
        inputs.update(ROOT / item['path'] for item in manifest['identity']['patches'])
        inputs.update(ROOT / item['path'] for item in manifest['identity']['series']
                      if item['sha256'] is not None)
    inputs = sorted(inputs)
    def input_hashes():
        return {str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path): digest(path)
                for path in inputs}
    fingerprints = input_hashes()
    folder.mkdir(parents=True, exist_ok=True)
    runtime_exports = sorted({*cdecl_imports, *('_' + name for name in old_names)})
    library = tool.runtime_library(folder, runtime_exports) if runtime_exports else tool.runtime_library(folder)
    link_flags = ['/fixed:no', library, *(tool.native(path) for path in [*lifetime_objects, *data_objects])]
    import_libraries = []
    for dll, policy in stdcall_imports.items():
        library_path, adjustments = stdcall_import_library(
            tool, folder / 'imports' / dll[:-4].lower(), dll,
            policy['symbols'], policy['export_names'], *([policy['ordinals']] if 'ordinals' in policy else []))
        link_flags.append(tool.native(library_path))
        import_libraries.append({
            'dll': dll, 'export_names': policy['export_names'],
            'symbols': policy['symbols'],
            **({'ordinals': policy['ordinals']} if 'ordinals' in policy else {}),
            'library': str(library_path.relative_to(ROOT) if library_path.is_relative_to(ROOT) else library_path),
            'sha256': digest(library_path), 'name_mode_adjustments': adjustments})
    runtime_libraries = []
    if runtime_imports:
        library_path, adjustments = stdcall_import_library(
            tool, folder / 'imports/runtime', 'MSVCRT.dll', runtime_imports, 'undecorated')
        link_flags.append(tool.native(library_path))
        runtime_libraries.append({
            'dll': 'MSVCRT.dll', 'export_names': 'undecorated', 'symbols': runtime_imports,
            'library': str(library_path.relative_to(ROOT) if library_path.is_relative_to(ROOT) else library_path),
            'sha256': digest(library_path), 'name_mode_adjustments': adjustments})
    abi_support = []
    if any('/GX' in flags for flags in compile_options.values()):
        abi_object = folder / 'abi/vc6-except-list.obj'
        abi_object.parent.mkdir(exist_ok=True)
        abi_bytes = vc6_exception_abi_object()
        abi_object.write_bytes(abi_bytes)
        link_flags.append(tool.native(abi_object))
        abi_support.append({'object': str(abi_object.relative_to(ROOT) if abi_object.is_relative_to(ROOT) else abi_object),
                            'sha256': digest(abi_object), 'absolute_symbols': {'__except_list': 0},
                            'sections': 0, 'code_bytes': 0, 'data_bytes': 0})
    generated_objects = [(abi_object, abi_bytes)] if abi_support else []
    if old_names:
        alias_object = folder / 'abi/vc6-old-names.obj'
        alias_object.parent.mkdir(exist_ok=True)
        alias_bytes = vc6_old_name_alias_object(old_names)
        alias_object.write_bytes(alias_bytes)
        link_flags.append(tool.native(alias_object))
        generated_objects.append((alias_object, alias_bytes))
        abi_support.append({'object': str(alias_object.relative_to(ROOT) if alias_object.is_relative_to(ROOT) else alias_object),
                            'sha256': digest(alias_object),
                            'weak_aliases': {'__imp__' + name: '__imp___' + name for name in old_names},
                            'sections': 0, 'code_bytes': 0, 'data_bytes': 0})
    source_flags = {support / 'operator_delete.cpp': ['/O1']}
    for path, flags in compile_options.items():
        source_flags.setdefault(path, []).extend(flags)
    for path in stlport_units:
        source_flags.setdefault(path, []).append('/D_STLP_NO_OWN_IOSTREAMS=1')
    source_includes = {path: [stlport_include] for path in stlport_units}
    for unit in fixture_units:
        source_includes.setdefault(unit, []).append(metadata / 'fixtures/game.d')
    binary, pdb = tool.build(folder, [*sources, *support_sources, *anchors, *data_sources, entry, *standalone_fixtures,
                                      *fixture_units], 'BeachLife', link_flags,
                            ['/MD', '/G6', '/I' + tool.native(tool.compiler.parent / 'Include'),
                             '/I' + tool.native(source)],
                            source_flags=source_flags,
                            **({'source_includes': source_includes} if source_includes else {}),
                            **({'anchor_symbols': {path: ([record['symbol'], *(alias['symbol'] for alias in record['aliases'])]
                                                          if record.get('aliases') else record['symbol'])
                                                  for path, record in
                                                   zip(anchors, anchor_records)}} if anchors else {}))
    if verify_sdk_headers(metadata, tool.compiler.parent / 'Include') != sdk_headers:
        raise ValueError('SDK header pins changed during the build.')
    if any(path.read_bytes() != data for path, data in generated_objects):
        raise ValueError('Generated VC6 ABI object changed during the build.')
    for library_record in [*import_libraries, *runtime_libraries]:
        library_path = ROOT / library_record['library']
        if digest(library_path) != library_record['sha256']:
            raise ValueError('Generated stdcall import library changed during the build.')
    compiled_stdcall_imports = verify_stdcall_pe_imports(binary, stdcall_imports, exact=True)
    compiled_runtime_imports = verify_runtime_compiled_imports(binary, runtime_imports, original_runtime_imports)
    compiled_cdecl_imports = {}
    if old_names:
        linked_imports = pe_imports(binary).get('MSVCRT.dll', {})
        if any(name in linked_imports for name in old_names):
            raise ValueError('An old CRT name was imported instead of its MSVCRT alias.')
    if cdecl_imports:
        linked_imports = pe_imports(binary).get('MSVCRT.dll', {})
        if not set(linked_imports) <= set(pe_imports(original).get('MSVCRT.dll', {})):
            raise ValueError('Rebuilt runtime PE imports contain an unverified identity.')
        compiled_cdecl_imports = {'linked': {name: linked_imports[name] for name in cdecl_imports
                                             if name in linked_imports},
                                  'omitted': [name for name in cdecl_imports if name not in linked_imports]}
    verify_lifetime_identity_links(folder, lifetime_records, binary.with_suffix('.map'))
    verify_comparison_data_links(folder, data_records, binary)
    if any(digest(ROOT / record['object']) != record['sha256'] for record in lifetime_records):
        raise ValueError('Generated lifetime identity object changed during the build.')
    # The report ignore list works by name. reccmp names a credited overload
    # by its qualified name without parameters, so an anchor of the other
    # overload must not hide it; lifetime identities appear under their symbol.
    credited_names = {item['name'].split('(')[0] for key in ('functions', 'library_functions',
                                                              'unclassified_functions')
                      for item in target.get(key, [])}
    anchor_names = [name for item in anchor_records
                    for name in [item['name'], *(alias['name'] for alias in item.get('aliases', []))]]
    ignored = ['fixture_entry', *(name for name in anchor_names if name not in credited_names),
               *(item['symbol'] for item in lifetime_records)]
    # CSV metadata supplies the known float in the original, whose relocations
    # were stripped. Relocations in our comparison build identify its literal.
    save(folder / 'reccmp-project.yml', {'targets': {'BEACHLIFE': {
        'filename': 'BeachLife.exe', 'source-root': [str(source), str(support)] +
        ([str(anchors[0].parent)] if anchors else []),
        'hash': {'sha256': target['sha256']},
        'data-sources': [str(path) for path in game_metadata_paths(metadata)],
        'report': {'ignore-functions': ignored}}}})
    save(folder / 'reccmp-user.yml', {'targets': {'BEACHLIFE': {'path': str(original)}}})
    save(folder / 'reccmp-build.yml', {'project': '.', 'targets': {'BEACHLIFE': {
        'path': str(binary), 'pdb': str(pdb)}}})
    reports = args.reports.resolve()
    reports.mkdir(parents=True, exist_ok=True)
    # Identical-code folding gives several symbols one rebuilt address and the
    # comparator keeps only one of their names. A folded function or library
    # identity binds its original address through its own CSV symbol, at the
    # rebuilt address that LINK gave that symbol and shares with another name,
    # so callers keep its identity; a row that still cannot be compared counts
    # only over its own original extent, when the bytes are equal or differ only
    # in absolute or relative operands that LINK resolved and that name the
    # same identities on both sides.
    map_path = binary.with_suffix('.map')
    rebuilt, objects = {}, {}
    for line in map_path.read_text(errors='replace').splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1].startswith('?') and re.fullmatch(r'[0-9a-fA-F]{8}', parts[2]):
            rebuilt.setdefault(parts[1], int(parts[2], 16))
            objects.setdefault(parts[1], parts[-1])
    linked = (folder / 'link.rsp').read_text().splitlines() if (folder / 'link.rsp').is_file() else []
    metadata_rows = game_metadata_rows(metadata)
    symbol_at = {int(row['address'], 16): row['symbol'] for row in metadata_rows
                 if row.get('type') in FOLDED_ALIAS_TYPES and row.get('symbol')}
    folding = {'publics': map_public_names(map_path)}
    verify_comparison_anchor_alias_links(anchor_records, folding['publics'])
    folded_specs = folded_identity_specs(metadata_rows, rebuilt, folding['publics'])
    unfolded = unfolded_annotations([*sources, *support_sources], metadata_rows, rebuilt, folding['publics'])
    unmarked = unmarked_folded_annotations([*sources, *support_sources], target['functions'], metadata_rows,
                                           rebuilt, folding['publics'])
    static_specs = static_identity_specs(metadata_rows, map_static_symbols(map_path))
    static_data_specs = static_data_identity_specs(metadata_rows, folder, linked)
    copy_specs = equivalent_copy_specs(target, metadata_rows, rebuilt, objects, folder, linked)
    vendor_specs = vendor_identity_specs(target, metadata_rows, folding['publics'], objects, folder, linked,
                                         lambda address, size: read_va(binary, address, size))
    literal_specs = literal_copy_specs(target, folding['publics'],
                                       lambda address, size: read_va(binary, address, size))
    command, operand_validation, folded_validation = global_operand_command(
        tool, metadata, target, source, sources, folder,
        [tool.reccmp, '--target', 'BEACHLIFE', '--json', str(reports / 'comparison.json'), '--no-color'],
        folded_specs, static_specs, [*copy_specs, *literal_specs,
                                    *(item for item in vendor_specs if not item['folded'])], unfolded,
        static_data_specs)
    output = tool.run(command, folder)
    (reports / 'comparison.log').write_text(output)
    if any(re.match(r'^\s*\[(?:ERROR|CRITICAL)\]', line) for line in output.splitlines()):
        raise ValueError('Comparator reported an error; inspect comparison.log.')
    static_records = []
    if static_specs:
        static_validation = folder / 'static-identities-validated.json'
        if not static_validation.is_file():
            raise ValueError('Comparator did not validate the static identities.')
        static_records = json.loads(static_validation.read_text())
        if any(record['bound'] not in ('map', 'reccmp') for record in static_records):
            raise ValueError('A static identity was not bound at its own map address.')
    static_data_records = []
    if static_data_specs:
        static_data_validation = folder / 'static-data-identities-validated.json'
        if not static_data_validation.is_file():
            raise ValueError('Comparator did not validate the static data identities.')
        static_data_records = json.loads(static_data_validation.read_text())
        if (len(static_data_records) != len(static_data_specs) or
                any(record['bound'] not in ('pdb', 'reccmp') for record in static_data_records)):
            raise ValueError('A static data identity was not bound at its own PDB address.')
    report = json.loads((reports / 'comparison.json').read_text())
    def folded_function(item):
        start, size = int(item['address'], 16), item['size']
        symbol = symbol_at.get(start, '')
        address = rebuilt.get(symbol)
        if address is None or not folding['publics'].get(address, set()) - {symbol}:
            raise ValueError(f"Comparator did not find {item['name']}.")
        found = {'name': item['name'], 'address': item['address'], 'bytes': size,
                 'normalized_match': 1.0, 'exact_bytes': True, 'folded': True}
        original_code, rebuilt_code = read_va(original, start, size), read_va(binary, address, size)
        if original_code == rebuilt_code:
            return found
        if 'relocations' not in folding:
            folding['relocations'] = pe_base_relocations(binary)
            folding['identities'] = relocated_operand_identities(
                original, binary, metadata_rows, folding['publics'])
        # A relative operand comes only from the alias's own linked COFF function.
        candidates = folded_alias_objects(folder, linked, objects.get(symbol, ''), symbol)
        relative = next((found for found in (folded_relative_operands(folder / name, symbol, rebuilt_code)
                                             for name in candidates) if found), [])
        operands = compare_relocated_alias(original_code, rebuilt_code, start, address, folding['relocations'],
                                           relative, *folding['identities'])
        if not operands:
            raise ValueError(f"Comparator did not find {item['name']}; its folded alias differs.")
        return found | {'exact_bytes': False, 'relocated_operands': operands}
    def compare_functions(items):
        functions = []
        for item in items:
            row = next((row for row in report['data'] if int(row['address'], 16) == int(item['address'], 16)), None)
            if row is None:
                functions.append(folded_function(item))
                continue
            exact = read_va(original, int(item['address'], 16), item['size']) == read_va(binary, int(row['recomp'], 16), item['size'])
            functions.append({'name': item['name'], 'address': item['address'], 'bytes': item['size'],
                              'normalized_match': row['matching'], 'exact_bytes': exact})
        return functions
    functions = compare_functions(target['functions'])
    library_functions = compare_functions(target.get('library_functions', []))
    unclassified_functions = compare_functions(target.get('unclassified_functions', []))
    if manifest_path is not None:
        prepare(ROOT, manifest_path.parent, names=(), verify=True,
                decomp_revision=args.decomp_revision, decomp_profile='matching')
    if input_hashes() != fingerprints:
        raise ValueError('Matching inputs changed during comparison; rerun the comparison.')
    if verify_stlport(args.stlport)[1] != stlport_headers:
        raise ValueError('STLport headers changed during comparison.')
    if verify_sdk_headers(metadata, tool.compiler.parent / 'Include') != sdk_headers:
        raise ValueError('SDK header pins changed during comparison.')
    result = {'target': target['id'], 'original_sha256': target['sha256'],
              'compiler': 'VC6 SP4 / C2 12.0.8799.0', 'reccmp': '0.1.7',
              'functions': functions, 'scope': 'Only listed functions; whole-game denominator unknown.',
              'library_functions': library_functions,
              'unclassified_functions': unclassified_functions,
              'source_compile_options': {path.name: flags for path, flags in sorted(compile_options.items())},
              'sdk_headers_sha256': sdk_headers,
              'stlport_root': str(stlport_include.parent),
              'stlport_sources': [path.name for path in stlport_sources],
              'retention_fixture_groups': fixture_group_records,
              'link_abi_support': abi_support,
              'stdcall_import_libraries': import_libraries,
              'original_stdcall_imports': original_stdcall_imports,
              'compiled_stdcall_imports': compiled_stdcall_imports,
              'runtime_stdcall_import_libraries': runtime_libraries,
              'original_runtime_stdcall_imports': {
                  name: original_runtime_imports[name] for name in sorted(runtime_imports)},
              'compiled_runtime_stdcall_imports': compiled_runtime_imports,
              'input_sha256': fingerprints,
              'target_config': str(target_path.relative_to(ROOT) if target_path.is_relative_to(ROOT) else target_path),
              'source_root': str(source.relative_to(ROOT) if source.is_relative_to(ROOT) else source),
              'source_revision': getattr(args, 'decomp_revision', None),
              'comparison_layout': 'Relocations enabled in rebuilt comparison image; original remains unchanged.'}
    if anchor_records:
        result['comparison_anchors'] = anchor_records
        result['image_execution_permitted'] = False
    if lifetime_records:
        result['comparison_lifetime_anchors'] = lifetime_records
        result['image_execution_permitted'] = False
    if data_records:
        result['comparison_data_anchors'] = data_records
        result['image_execution_permitted'] = False
    if cdecl_imports:
        result['runtime_cdecl_imports'] = {'original': original_cdecl_imports,
                                           'compiled': compiled_cdecl_imports}
    if old_names:
        result['runtime_old_names'] = original_old_names
    if operand_validation is not None:
        result['comparison_global_operands'] = json.loads(operand_validation.read_text())
        result['image_execution_permitted'] = False
    if folded_validation is not None:
        if not folded_validation.is_file():
            raise ValueError('Comparator did not validate the folded identities.')
        result['comparison_folded_identities'] = json.loads(folded_validation.read_text())
    if static_records:
        result['comparison_static_identities'] = static_records
    if static_data_records:
        result['comparison_static_data_identities'] = static_data_records
    if copy_specs:
        result['comparison_equivalent_copies'] = copy_specs
    if vendor_specs:
        result['comparison_vendor_identities'] = vendor_specs
    if literal_specs:
        result['comparison_literal_copies'] = literal_specs
    if unfolded:
        # Diagnostic only: such a copy shows up as a mismatching call operand.
        result['comparison_unfolded_annotations'] = unfolded
    if unmarked:
        # Diagnostic only: an ICF representative flip would hide these rows.
        result['comparison_unmarked_folds'] = unmarked
        print(f'Folded rows without a FOLDED annotation: {len(unmarked)} (comparison_unmarked_folds).',
              file=sys.stderr)
    save(reports / 'result.json', result)
    print(json.dumps(result, indent=2))
    if any(item['normalized_match'] != 1 for item in functions):
        raise ValueError('One or more annotated functions do not match.')
    if any(item['normalized_match'] != 1 for item in library_functions):
        raise ValueError('One or more library support functions do not match.')
    if any(item['normalized_match'] != 1 for item in unclassified_functions):
        raise ValueError('One or more unclassified functions do not match.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['verify', 'fixture', 'stdio-fixture', 'platform-fixture', 'game'])
    parser.add_argument('--compiler', default=os.environ.get('BEACHLIFE_MSVC6'))
    parser.add_argument('--stlport', type=Path, default=os.environ.get('BEACHLIFE_STLPORT', STLPORT_DEFAULT),
                        help='extracted, pinned STLport 4.5.3 root (containing stlport/); matching only')
    parser.add_argument('--original', type=Path, default=ROOT / 'orig/analysis/disc/BeachLife.exe')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/matching')
    parser.add_argument('--prefix', type=Path, default=ROOT / 'build/matching/wine')
    parser.add_argument('--reccmp', default='reccmp-reccmp')
    parser.add_argument('--source', type=Path, help='experimental source override; default is the matching export')
    parser.add_argument('--reports', type=Path, default=ROOT / 'orig/analysis/matching')
    parser.add_argument('--timeout', type=int, default=int(os.environ.get('BEACHLIFE_MATCHING_TIMEOUT', 60)),
                        help='seconds allowed per compiler, linker or reccmp command (default 60)')
    args = parser.parse_args()
    try:
        if args.command == 'verify':
            target = json.loads(TARGET.read_text())
            path = verify_original(args.original, target)
            print(json.dumps({'target': target['id'], 'original': str(path), 'verified': True}))
        elif args.command == 'fixture':
            fixture(Toolchain(args))
        elif args.command == 'stdio-fixture':
            stdio_fixture(Toolchain(args))
        elif args.command == 'platform-fixture':
            platform_fixture(Toolchain(args))
        else:
            prepare_game_source(args)
            game_target(args.decomp_root)
            game(Toolchain(args), args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == 'compare-global-operands':
        sys.exit(compare_global_operands(sys.argv[2], sys.argv[3:]))
    else:
        main()
