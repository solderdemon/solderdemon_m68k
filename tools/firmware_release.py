#!/usr/bin/env python3
"""Build, test and package a SolderDemon m68k firmware release.

The same script runs in GitHub Actions (.github/workflows/ci.yml, release.yml)
and on a workstation with Docker:

    python3 tools/firmware_release.py build              # ROMs + emulator tests -> dist/
    python3 tools/firmware_release.py cpld               # .pld -> .jed, logic gates, fuse identity
    python3 tools/firmware_release.py package v2.43      # zips, SHA256SUMS, release notes

Every compiler and emulator comes from a Docker image, so a local run builds the
same bytes as CI. `package` refuses a tag that disagrees with RELEASE_VER in the
firmware source.
"""
from pathlib import Path
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / 'code/firmware/rosco_m68k_firmware'
LIBS = ROOT / 'code/software/libs'
FLASH = ROOT / 'code/software/updateflash'
KTESTS = FW / 'kernel/tests'
CPLD = ROOT / 'code/firmware/pld/cpld'
DIST = ROOT / 'dist'

TOOLCHAIN = os.environ.get('ROSCO_TOOLCHAIN_IMAGE', 'solderdemon/rosco_m68k:latest')
EMULATOR = os.environ.get('ROSCO_EMULATOR_IMAGE', 'solderdemon/rosco-emulator:latest')
MACHINE = 'rosco_m68k_010'

# name -> (make variables, what it is for, runs in the emulator)
# The emulator models the XR68C681 only: after the Philips build enters BRG test
# mode its console prints nothing but NULs, so that ROM is built and checked
# statically (version word and banner in the image), not booted.
VARIANTS = {
    'xr68c681': ({}, 'Exar XR68C681 DUART (the part in the BOM)', True),
    'philips': ({'PHILIPS_DUART': 'true'}, 'Philips/NXP SCN68681 or SCC68692 DUART, console at 115200', False),
}


def run(cmd, **kw):
    print('+', ' '.join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def docker(image, workdir, args, env=None, entrypoint=None):
    """Run in `image` with the repository mounted at /workspace, as the calling user."""
    cmd = ['docker', 'run', '--rm', '-v', f'{ROOT}:/workspace',
           '-w', '/workspace/' + str(workdir.relative_to(ROOT))]
    if hasattr(os, 'getuid'):
        cmd += ['--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/tmp']
    for k, v in (env or {}).items():
        cmd += ['-e', f'{k}={v}']
    if entrypoint:
        cmd += ['--entrypoint', entrypoint]
    run(cmd + [image] + list(args))


def make(workdir, target, env=None):
    docker(TOOLCHAIN, workdir, ['make'] + target.split(), env)


def emulate(workdir, args):
    docker(EMULATOR, workdir, ['-m', MACHINE] + args, entrypoint='rosco-test')


def firmware_version():
    """'2.43' from RELEASE_VER in rosco_m68k_private.asm (low word is BCD major.minor)."""
    src = (FW / 'rosco_m68k_private.asm').read_text()
    words = set(re.findall(r'^RELEASE_VER\s+equ\s+\$([0-9A-Fa-f]{8})', src, flags=re.M))
    low = {w[-4:] for w in words}
    assert len(low) == 1, f'RELEASE_VER differs between ROM sizes: {words}'
    v = low.pop()
    return f'{int(v[:2])}.{v[2:]}'


def check_image(rom, version):
    """The 1 MB ROM carries RELEASE_VER right after the 256 vectors, and the banner text."""
    data = rom.read_bytes()
    major, minor = version.split('.')
    word = int(data[1024:1028].hex(), 16)
    assert f'{word & 0xFFFF:04x}' == f'{int(major):02d}{minor}', f'{rom}: RELEASE_VER {word:08x} is not {version}'
    assert f'm{version}'.encode() in data, f'{rom}: banner does not say {version}'


def cmd_build(_):
    version = firmware_version()
    out = DIST / 'firmware'
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)

    make(LIBS, 'clean install')

    for name, (env, _, emulated) in VARIANTS.items():
        make(FW, 'clean all', env)
        check_image(FW / 'rosco_m68k.rom', version)
        if emulated:
            # The ROM must come up and print its own version: catches a broken
            # build, a wrong load address and a forgotten version bump at once.
            emulate(FW, ['-t', '4', '-e', f'Classic {version}', 'rosco_m68k.rom'])
        dest = out / name
        dest.mkdir()
        for f in ('rosco_m68k.rom', 'rosco_m68k_even.rom', 'rosco_m68k_odd.rom'):
            shutil.copy2(FW / f, dest / f)
        if emulated:
            # Kernel unit tests on this very ROM, not on the emulator's bundled one.
            # (Built here: the firmware's `make clean` also wipes kernel/tests.)
            make(KTESTS, 'units.bin')
            shutil.copy2(FW / 'rosco_m68k.rom', KTESTS / 'rosco_m68k.rom')
            emulate(KTESTS, ['-q', 'units.bin', '-t', '20', '-e', '0 failed', 'rosco_m68k.rom'])
        make(FLASH, 'clean all', {'ROM_BIN': '../../firmware/rosco_m68k_firmware/rosco_m68k.rom'})
        shutil.copy2(FLASH / 'updateflash.bin', dest / 'updateflash.bin')

    (out / 'VERSION').write_text(version + '\n')
    print(f'firmware {version}: {", ".join(VARIANTS)} built and tested -> {out}')


def cmd_cpld(_):
    run(['bash', str(CPLD / 'build.sh')])
    # Fails unless the rebuilt fuse maps equal the pair proven on hardware.
    run([sys.executable, str(ROOT / 'tools/package_cpld.py')])
    out = DIST / 'cpld'
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    for f in (CPLD / 'release').glob('*.zip'):
        shutil.copy2(f, out / f.name)


def sha256(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, check=True, capture_output=True,
                          text=True).stdout.strip()


def previous_release(tag):
    """(label, commit) of the release before `tag`: the previous tag, or else the commit
    that set the previous RELEASE_VER (origin carries no upstream rosco tags)."""
    try:
        prev = git('describe', '--tags', '--abbrev=0', f'{tag}^')
        return prev, prev
    except subprocess.CalledProcessError:
        pass
    asm = str((FW / 'rosco_m68k_private.asm').relative_to(ROOT))
    bumps = git('log', '--format=%H', '-G^RELEASE_VER[[:space:]]+equ', tag, '--', asm).split()
    current = firmware_version()
    for c in bumps:
        src = git('show', f'{c}:{asm}')
        v = re.search(r'^RELEASE_VER\s+equ\s+\$[0-9A-Fa-f]{4}([0-9A-Fa-f]{4})', src, flags=re.M)
        if v and f'{int(v.group(1)[:2])}.{v.group(1)[2:]}' != current:
            return f'{int(v.group(1)[:2])}.{v.group(1)[2:]}', c
    return None, None


def changes(tag):
    prev, base = previous_release(tag)
    rng = f'{base}..{tag}' if base else tag
    log = subprocess.run(['git', 'log', '--no-merges', '--format=- %s (%h)', rng, '--',
                          'code/firmware', 'code/software/libs', 'code/software/updateflash'],
                         cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
    return prev, log or '- No firmware changes.'


def cmd_package(a):
    tag = a.tag
    version = firmware_version()
    if tag.lstrip('v') != version:
        sys.exit(f'tag {tag} does not match RELEASE_VER {version} in rosco_m68k_private.asm')
    built = (DIST / 'firmware/VERSION').read_text().strip()
    if built != version:
        sys.exit(f'dist/firmware was built for {built}, not {version}; run build first')

    assets = DIST / 'release'
    shutil.rmtree(assets, ignore_errors=True)
    assets.mkdir(parents=True)
    rows = []
    for name, (_, what, _) in VARIANTS.items():
        src = DIST / 'firmware' / name
        zname = f'solderdemon_m68k-firmware-{version}-{name}.zip'
        with zipfile.ZipFile(assets / zname, 'w', zipfile.ZIP_DEFLATED) as z:
            for f in sorted(src.iterdir()):
                z.write(f, f'{name}/{f.name}')
        shutil.copy2(src / 'updateflash.bin', assets / f'updateflash-{version}-{name}.bin')
        rows.append(f'| {what} | `{zname}` | `updateflash-{version}-{name}.bin` |')
    cpld = sorted((DIST / 'cpld').glob('*.zip')) if (DIST / 'cpld').is_dir() else []
    for f in cpld:
        shutil.copy2(f, assets / f.name)

    sums = [f'{sha256(f)}  {f.name}' for f in sorted(assets.iterdir())]
    (assets / 'SHA256SUMS.txt').write_text('\n'.join(sums) + '\n')

    prev, log = changes(tag)
    cpld_text = (f'`{cpld[0].name}` holds the IC2/IC3 images for the ATF1502AS, rebuilt from '
                 'source in CI and checked against the fuse maps tested on the board. '
                 'Program it over JTAG (J9), see '
                 '[the CPLD guide](https://github.com/solderdemon/solderdemon_m68k/blob/main/'
                 'code/firmware/pld/cpld/README.md). Chips already programmed with it need no rewrite.'
                 if cpld else 'This release has no CPLD images.')
    notes = f'''# Firmware {version}

## What changed{f" since {prev}" if prev else ""}

{log}

## Which file do I need?

| Board has | ROM images for a programmer | Update from SD card or Kermit |
|---|---|---|
{chr(10).join(rows)}

Each zip holds `rosco_m68k_even.rom` and `rosco_m68k_odd.rom`, one per Flash chip (even/odd byte) for a
TL866/T48, and `rosco_m68k.rom`, the same image unsplit. Without a programmer, use
`updateflash-*.bin`: it already contains the ROM. Send it with Kermit or boot it from SD, open a
serial terminal and confirm.

### CPLD

{cpld_text}

## Tested in CI

- Every ROM carries version {version} in its header and banner.
- The XR68C681 ROM boots in the rosco_m68k emulator (MC68010), prints `Classic {version}` and
  passes the kernel unit tests. The emulator has no Philips BRG test mode, so the Philips ROM
  is not booted in CI.
- The CPLD sources pass the boot-handoff and fitter-equation checks.

Check downloads with `sha256sum -c SHA256SUMS.txt`.
'''
    (DIST / 'RELEASE_NOTES.md').write_text(notes)
    print(notes)
    print('\n'.join(sums))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('build').set_defaults(fn=cmd_build)
    sub.add_parser('cpld').set_defaults(fn=cmd_cpld)
    s = sub.add_parser('package')
    s.add_argument('tag', help='release tag, e.g. v2.43')
    s.set_defaults(fn=cmd_package)
    sub.add_parser('version').set_defaults(fn=lambda _: print(firmware_version()))
    a = p.parse_args()
    a.fn(a)


if __name__ == '__main__':
    main()
