# SolderDemon m68k firmware

This directory contains the rosco_m68k firmware used by SolderDemon m68k.
Its source names and firmware interfaces retain the upstream `rosco_m68k` identifiers.

Depending on where we are in the development cycle, the development
firmware may also be present here (with a name like `rosco_m68k_development`).

Old firmware versions and other legacy, unsupported code can be 
found under the `attic` directory. This code is retained for 
historical interest only, and is not guaranteed to work (or even build!).


## Tests and releases

Every push to `main` or `develop` and every pull request runs [CI](../../.github/workflows/ci.yml):
both ROM variants (XR68C681 and `PHILIPS_DUART`) are built, the XR68C681 ROM boots in the
rosco_m68k emulator and passes the kernel unit tests, and the CPLDs are rebuilt from
`pld/cpld/*.pld`, checked, and compared with the fuse maps tested on the board. The built files
are attached to each run as artifacts.

The same steps run locally (Docker is all they need):

```sh
python3 tools/firmware_release.py build     # ROMs and flash updaters -> dist/firmware/
python3 tools/firmware_release.py cpld      # CPLD images -> dist/cpld/
```

To release:

1. Bump `RELEASE_VER` in `rosco_m68k_firmware/rosco_m68k_private.asm` (both lines) and the
   version in the `SZ_BANNER5` line of `bootstrap.asm`; commit to `main`.
2. Tag and push: `git tag -a v2.43 -m "Firmware 2.43" && git push origin v2.43`.
3. [The release workflow](../../.github/workflows/release.yml) refuses a tag that differs from
   `RELEASE_VER`, repeats every check, and creates a **draft** GitHub release with the ROM zips,
   `updateflash` binaries, the CPLD zip, `SHA256SUMS.txt` and notes listing the commits since the
   previous tag. Read it and press Publish.

A changed CPLD logic stops the release until `tools/package_cpld.py` is updated with the fuse
maps of the newly hardware-tested pair.
