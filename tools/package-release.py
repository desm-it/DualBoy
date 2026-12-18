#!/usr/bin/env python3
"""Package the tested v0.1.0 Linux x86-64 build without rebuilding it.

Run after the release tests with the exact tested commit and binary SHA-256:
    python3 tools/package-release.py --commit FULL_COMMIT \
        --binary-sha256 TESTED_SHA256 --output-dir "/absolute/external/directory"

Requires Python 3, Git, Docker, and the existing reference Linux build and
container image. The CMake install pass may write an ignored install manifest.
No submodules are fetched or updated. Upload both archives together.
"""

import argparse
import gzip
import hashlib
import io
import os
import re
import struct
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.1.0"
BUILD = "build-linux-x86_64"
IMAGE = "dualboy-linux-x86_64:bookworm"
CORE = "dualboy_libretro.so"
INFO = "dualboy_libretro.info"
NAME = f"DualBoy-{VERSION}"
BINARY_ARCHIVE = f"{NAME}-steam-deck-x86_64.zip"
SOURCE_ARCHIVE = f"{NAME}-source.tar.gz"
CHECKSUMS = "SHA256SUMS"
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
OMIT = (
    "third_party/mgba/cinema/",
    "third_party/mgba/src/platform/3ds/bios.wav",
    "third_party/mgba/res/scripts/demos/SourceSans3-Regular.otf",
    "third_party/sameboy/.github/",
    "third_party/sameboy/iOS/",
    "third_party/sameboy/HexFiend/",
)
REQUIRED_LICENSES = {
    "FatFs.txt", "FreeBIOS-BSD-2-Clause.txt", "GLAD-generated-code.txt",
    "Khronos-Apache-2.0.txt", "Khronos-khrplatform.txt", "SameBoy-Expat.txt",
    "Teakra-MIT.txt", "blip-buf-LGPL-2.1.txt", "mGBA-MPL-2.0.txt",
    "melonDS-GPL-3.0.txt", "tiny-AES-c-Unlicense.txt",
}

INSTALL = f"""DualBoy {VERSION} for Steam Deck and Linux x86-64

1. Open RetroArch in Desktop Mode and find Cores and Core Info under
   Settings > Directory. Use the same RetroArch installation as Game Mode.
2. Note the Save Files and Save States paths. Close RetroArch and back up
   both folders. Use separate save folders if different games share a name.
3. Copy {CORE} to Cores and {INFO} to Core Info.
   If Core Info is read-only, see the Steam Deck guide below.
4. Reopen RetroArch, choose Load Core > DualBoy, then Load Content. Start with
   one Game Boy, Game Boy Color or Game Boy Advance cartridge file.

Nintendo DS local wireless is experimental. Disable rewind and runahead
for DS and save in-game. This build still needs testing on a physical Deck.
The Steam Deck guide covers paths, controls and the optional menu settings.
https://github.com/desm-it/DualBoy/blob/v{VERSION}/docs/steam-deck.md

Complete corresponding source is available alongside this ZIP.
https://github.com/desm-it/DualBoy/releases/download/v{VERSION}/{SOURCE_ARCHIVE}
Keep the notices and license texts in this ZIP with the binary.
"""


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], env=GIT_ENV)


def source_trees(repo, commit, prefix=""):
    if Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel")).strip()).resolve() != repo:
        raise ValueError(f"Uninitialized source checkout: {prefix or 'DualBoy'}")
    if git(repo, "rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError(f"Wrong source checkout revision: {prefix or 'DualBoy'}")
    if git(repo, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none"):
        raise ValueError(f"Tracked changes in source checkout: {prefix or 'DualBoy'}")

    blobs = []
    children = []
    for row in git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not row:
            continue
        header, path = row.split(b"\t", 1)
        mode, kind, oid = header.decode().split()
        path = os.fsdecode(path)
        name = f"{prefix}{path}"
        if any(name.startswith(rule) if rule.endswith("/") else name == rule for rule in OMIT):
            continue
        if kind == "commit":
            children.append((repo / path, oid, f"{name}/"))
        elif kind == "blob" and mode in {"100644", "100755", "120000"}:
            if PurePosixPath(name).suffix.lower() in {".gb", ".gbc", ".gba", ".nds", ".rom", ".sav"}:
                raise ValueError(f"Unreviewed tracked cartridge or save file: {name}")
            blobs.append((mode, oid, name))
        else:
            raise ValueError(f"Unsupported source entry: {name}")
    yield repo, commit, prefix, blobs
    for child in children:
        yield from source_trees(*child)


def validate_binary(path, expected):
    data = path.read_bytes()
    if (
        len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01"
        or struct.unpack_from("<HH", data, 16) != (3, 62)
    ):
        raise ValueError(f"Expected a 64-bit little-endian x86-64 ELF shared object: {path}")
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"Binary does not match the SHA-256 from the tested build: {path}")


def stage_install(root, destination):
    subprocess.run(
        [
            "docker", "run", "--rm", "--pull", "never", "--network", "none",
            "--platform", "linux/amd64", "--user", f"{os.getuid()}:{os.getgid()}",
            "--volume", f"{root}:/src", "--volume", f"{destination}:/out",
            "--workdir", "/src", IMAGE, "cmake", "--install", BUILD,
            "--config", "Release", "--prefix", "/out",
        ],
        check=True,
    )


def write_zip(path, stage, info, binary_sha, metadata):
    shared = stage / "lib/libretro" / CORE
    core_info = stage / "share/libretro/info" / INFO
    notices = stage / "share/doc/dualboy"
    validate_binary(shared, binary_sha)
    if core_info.read_bytes() != info:
        raise ValueError("Installed core info does not match the release source")
    if not REQUIRED_LICENSES.issubset({item.name for item in (notices / "licenses").iterdir()}):
        raise ValueError("The CMake install tree is missing required license files")
    for notice in ("LICENSE", "NOTICE", "THIRD_PARTY.md"):
        if not (notices / notice).is_file():
            raise ValueError(f"Missing installed notice: {notice}")

    files = {CORE: shared, INFO: core_info}
    for item in notices.rglob("*"):
        if item.is_symlink():
            raise ValueError(f"Unexpected symlink in the install tree: {item}")
        if item.is_file():
            files[item.relative_to(notices).as_posix()] = item
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, item in sorted(files.items()):
            zip_entry(archive, name, item.read_bytes(), 0o755 if name == CORE else 0o644)
        zip_entry(archive, "INSTALL.txt", INSTALL.encode())
        zip_entry(archive, "BUILD-METADATA.txt", metadata)


def zip_entry(archive, name, data, mode=0o644):
    entry = zipfile.ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100000 | mode) << 16
    archive.writestr(entry, data, zipfile.ZIP_DEFLATED, compresslevel=9)


def write_source(path, trees, metadata):
    with path.open("wb") as target, gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for repo, _, _, blobs in trees:
                write_blobs(repo, blobs, archive)
            entry = tarfile.TarInfo(f"{NAME}/SOURCE-METADATA.txt")
            entry.size = len(metadata)
            archive.addfile(entry, io.BytesIO(metadata))


def write_blobs(repo, blobs, archive):
    command = ["git", "-C", str(repo), "cat-file", "--batch"]
    with subprocess.Popen(command, env=GIT_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git_blobs:
        for mode, oid, name in blobs:
            git_blobs.stdin.write(oid.encode() + b"\n")
            git_blobs.stdin.flush()
            fields = git_blobs.stdout.readline().split()
            if len(fields) != 3 or fields[:2] != [oid.encode(), b"blob"]:
                raise ValueError(f"Missing source blob: {name}")
            entry = tarfile.TarInfo(f"{NAME}/{name}")
            size = int(fields[2])
            if mode == "120000":
                entry.type = tarfile.SYMTYPE
                entry.linkname = os.fsdecode(git_blobs.stdout.read(size))
                archive.addfile(entry)
            else:
                entry.size = size
                entry.mode = 0o755 if mode == "100755" else 0o644
                archive.addfile(entry, git_blobs.stdout)
            if git_blobs.stdout.read(1) != b"\n":
                raise ValueError(f"Invalid source blob: {name}")
        git_blobs.stdin.close()
        if git_blobs.wait():
            raise ValueError(f"Could not read Git objects from {repo}")


def package(root, commit, binary_sha, output):
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not re.fullmatch(r"[a-f0-9]{64}", binary_sha):
        raise ValueError("Supply the full tested Git commit and lowercase binary SHA-256")
    if output == root or root in output.parents:
        raise ValueError("Choose an output directory outside the repository")
    names = (BINARY_ARCHIVE, SOURCE_ARCHIVE, CHECKSUMS)
    if any((output / name).exists() or (output / name).is_symlink() for name in names):
        raise ValueError("The output directory already contains a release artifact")

    trees = list(source_trees(root, commit))
    cache = (root / BUILD / "CMakeCache.txt").read_text(encoding="utf-8")
    if not re.search(rf"^CMAKE_PROJECT_VERSION:[^=]+={re.escape(VERSION)}$", cache, re.M):
        raise ValueError(f"Expected the v{VERSION} CMake build")
    info = (root / INFO).read_bytes()
    if f'display_version = "{VERSION}"'.encode() not in info.splitlines():
        raise ValueError(f"Expected v{VERSION} core info")
    validate_binary(root / BUILD / CORE, binary_sha)
    pins = "\n".join(f"{prefix.rstrip('/')} {rev}" for _, rev, prefix, _ in trees[1:])
    omitted = "\n".join(OMIT)
    metadata = (
        f"DualBoy {VERSION}\nGit commit {commit}\nCore SHA-256 {binary_sha}\n"
        f"Source archive {SOURCE_ARCHIVE}\n\nSubmodule pins\n{pins}\n"
        f"\nSource archive omits unused upstream fixtures and tools\n"
        f"{omitted}\n\n"
        "The pinned sources are already included. Build with make linux-x86_64.\n"
    ).encode()

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dualboy-release-", dir=output) as temp:
        work = Path(temp)
        stage = work / "install"
        stage.mkdir()
        stage_install(root, stage)
        write_zip(work / BINARY_ARCHIVE, stage, info, binary_sha, metadata)
        write_source(work / SOURCE_ARCHIVE, trees, metadata)
        checksums = []
        for name in names[:2]:
            with (work / name).open("rb") as artifact:
                digest = hashlib.sha256()
                for block in iter(lambda: artifact.read(1024 * 1024), b""):
                    digest.update(block)
            checksums.append(f"{digest.hexdigest()}  {name}\n")
        (work / CHECKSUMS).write_text("".join(checksums), encoding="utf-8")
        installed = []
        try:
            for name in names:
                dest = output / name
                os.link(work / name, dest)
                installed.append(dest)
        except OSError:
            for dest in installed:
                dest.unlink()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True, help="full tested Git commit")
    parser.add_argument("--binary-sha256", required=True, help="SHA-256 of the tested core")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        package(ROOT, args.commit, args.binary_sha256, args.output_dir.resolve())
    except (OSError, ValueError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"Could not package DualBoy: {err}\n")
    print(args.output_dir.resolve())


if __name__ == "__main__":
    main()
