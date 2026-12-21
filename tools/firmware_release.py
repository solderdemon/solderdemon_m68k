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
    # Commits about the build pipeline itself ("CI: ...") mean nothing to someone flashing a board.
    log = '\n'.join(l for l in log.splitlines() if not l.startswith('- CI'))
    return prev, log or '- No firmware changes.'


REPO = 'https://github.com/solderdemon/solderdemon_m68k/blob/main'
DUART = {'xr68c681': 'Exar XR68C681', 'philips': 'Philips/NXP SCN68681 or SCC68692'}

ZIP_README = """SolderDemon m68k firmware {version} for a board whose DUART (IC4) is:
{duart}.

These are images for an external EPROM/Flash programmer (TL866II+, T48...).
The board has two SST39SF040 Flash chips; each holds half of every 16-bit word.

  rosco_m68k_even.rom  ->  U2  (data D8-D15, EVENROMSEL)
  rosco_m68k_odd.rom   ->  U1  (data D0-D7,  ODDROMSEL)

  minipro -p SST39SF040 -s -w rosco_m68k_even.rom      (chip for U2)
  minipro -p SST39SF040 -s -w rosco_m68k_odd.rom       (chip for U1)

Do NOT write rosco_m68k.rom into a chip. It is the same firmware unsplit: it is
for updateflash from an SD card (copy it to the card root under this name) and
for the emulator.

updateflash.bin is the same file as updateflash-{version}-{name}.bin on the release
page: it runs on the board and rewrites the Flash without a programmer.
"""


def release_notes(version, prev, log, cpld):
    fw = lambda n: f'solderdemon_m68k-firmware-{version}-{n}.zip'
    uf = lambda n: f'updateflash-{version}-{n}.bin'
    cpld_row = (f'| `{cpld}` | Logic for the two CPLDs, IC2 and IC3. **Not firmware**: a firmware update '
                f'never needs it. | You are building a new board or fitting blank ATF1502AS chips. |\n'
                if cpld else '')
    cpld_section = f"""## CPLD images

`{cpld}` holds `ic2_decoder.jed` for **IC2** and `ic3_glue.jed` for **IC3**. Both chips are the
same ATF1502AS but do different jobs: label them, and never swap the files.

- They are programmed in the board over JTAG, header **J9** (chain TDI → IC2 → IC3 → TDO), for
  example with a USB-Blaster ([how]({REPO}/docs/USB_BLASTER_ATF1502_PROGRAMMING.md)). A TL866/T48
  cannot program an ATF1502AS.
- Only SolderDemon m68k r1 (rosco_m68k r2.14 and later) has these CPLDs. Boards up to r2.13 use four
  ATF22V10C GALs instead and do not use this zip.
- A board already programmed with CPLD r1.1 needs nothing from this zip.

Details: [CPLD guide]({REPO}/code/firmware/pld/cpld/README.md).
""" if cpld else ''
    # No "# Firmware X" heading: GitHub already shows the release title above the notes.
    return f"""Firmware for the SolderDemon m68k mainboard (rosco_m68k Classic r2.x compatible).

## Start here

1. **Look at the DUART, IC4**, and read the marking on the chip.
   - **XR68C681** (Exar, the part in the BOM): take the files ending in **`-xr68c681`**.
   - **SCN68681** or **SCC68692** (Philips/NXP): take the files ending in **`-philips`**.
2. **Pick how you update.**
   - The board boots and you have a serial console: **`{uf('…')}`**. No programmer needed.
   - You have a TL866/T48 programmer, new blank chips, or the board does not boot:
     **`{fw('…')}`**.
3. **Leave the CPLD zip alone** unless you are building a board. Updating the firmware does not
   touch the CPLDs.

## What each file is

| File | What it is | Use it when |
|---|---|---|
| `{uf('xr68c681')}` | A program that runs **on the board** and rewrites its Flash with firmware {version}. The firmware is inside it. | Board boots, DUART is XR68C681. |
| `{uf('philips')}` | The same, for a Philips/NXP DUART. | Board boots, DUART is SCN68681/SCC68692. |
| `{fw('xr68c681')}` | Images for an **external programmer**: one file per Flash chip, plus a README. | You program the chips out of the board, DUART is XR68C681. |
| `{fw('philips')}` | The same, for a Philips/NXP DUART. | As above, DUART is SCN68681/SCC68692. |
{cpld_row}| `SHA256SUMS.txt` | Checksums of all files above. | To check a download: `sha256sum -c SHA256SUMS.txt`. |
| Source code (zip, tar.gz) | Added by GitHub to every release: the repository at this tag. | Not needed to flash anything. |

## Update without a programmer (`updateflash`)

1. Fit jumper **JP3** (Flash write enable). Without it the program stops with
   "ROMs could not be identified".
2. Power on and open a serial terminal: **115200 8N1**. (A board with a Philips DUART that still runs
   firmware older than 2.43 talks at **2400** baud.)
3. When it prints `Ready for Kermit receive...`, send `updateflash-{version}-….bin` with Kermit, as
   any program ([Kermit settings]({REPO}/code/firmware/rosco_m68k_firmware/README.md#serial-loader-kermit)).
   Or copy it to a FAT SD card as `ROSCODE1.BIN` and boot from the card.
4. It names both Flash chips and says `ROM image indicates version {version}`. Press **Y**.
   **Do not power off** until it reboots by itself. The LEDs stop blinking meanwhile; that is normal.
5. Remove JP3. The banner now ends with `Classic {version}`.

## Program the chips with a programmer

Unzip `{fw('…')}`. The two SST39SF040 chips each hold half of every 16-bit word:

| File | Chip | Data lines |
|---|---|---|
| `rosco_m68k_even.rom` | **U2** | D8–D15 |
| `rosco_m68k_odd.rom` | **U1** | D0–D7 |

```sh
minipro -p SST39SF040 -s -w rosco_m68k_even.rom   # chip for U2
minipro -p SST39SF040 -s -w rosco_m68k_odd.rom    # chip for U1
```

**Do not write `rosco_m68k.rom` into a chip.** It is the same firmware unsplit, for `updateflash`
from an SD card and for the emulator.

## Took the wrong file?

- **Even and odd swapped:** the board does not start. Swap the chips (U1 ↔ U2); nothing is damaged.
- **XR68C681 firmware on a Philips DUART:** the board works, but the console runs at 2400 baud.
  Connect at 2400 and run the `-philips` updateflash.
- **Philips firmware on an XR68C681:** not supported. The serial console may stay silent; then
  reprogram the chips with a programmer.

{cpld_section}
## What changed{f" since {prev}" if prev else ""}

{log}

## Tested in CI

- Every ROM carries version {version} in its header and banner.
- The XR68C681 ROM boots in the rosco_m68k emulator (MC68010), prints `Classic {version}` and
  passes the kernel unit tests. The emulator has no Philips BRG test mode, so the Philips ROM
  is not booted in CI.
- The CPLD sources pass the boot-handoff and fitter-equation checks, and the fuse maps match the
  pair tested on a real board.
"""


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
    for name in VARIANTS:
        src = DIST / 'firmware' / name
        with zipfile.ZipFile(assets / f'solderdemon_m68k-firmware-{version}-{name}.zip', 'w',
                             zipfile.ZIP_DEFLATED) as z:
            z.writestr(f'{name}/README.txt', ZIP_README.format(version=version, name=name,
                                                              duart=DUART[name]))
            for f in sorted(src.iterdir()):
                z.write(f, f'{name}/{f.name}')
        shutil.copy2(src / 'updateflash.bin', assets / f'updateflash-{version}-{name}.bin')
    cpld = sorted((DIST / 'cpld').glob('*.zip')) if (DIST / 'cpld').is_dir() else []
    for f in cpld:
        shutil.copy2(f, assets / f.name)

    sums = [f'{sha256(f)}  {f.name}' for f in sorted(assets.iterdir())]
    (assets / 'SHA256SUMS.txt').write_text('\n'.join(sums) + '\n')

    prev, log = changes(tag)
    notes = release_notes(version, prev, log, cpld[0].name if cpld else None)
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
