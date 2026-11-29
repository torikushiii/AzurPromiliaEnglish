import argparse
import hashlib
import importlib
import importlib.util
import json
import re
import struct
import sys
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STUFF = ROOT / ".stuff"
sys.path.insert(0, str(STUFF / "scripts"))
sys.path.insert(0, str(ROOT / "patcher"))

spec = importlib.util.spec_from_file_location(
    "build", STUFF / "scripts" / "build-english-gameplay.py"
)
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
archive = importlib.import_module("archive")
engine = importlib.import_module("engine")
bundles = importlib.import_module("bundles")
spec = importlib.util.spec_from_file_location(
    "textbundles", STUFF / "scripts" / "boot-dryrun.py"
)
tb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tb)
SHIPPED_BUNDLES = ("boot", "labels")
TEST_INSTALLS = {"boot": "boot-strings", "labels": "ui-labels"}
AES = importlib.import_module("Crypto.Cipher.AES")
unpad = importlib.import_module("Crypto.Util.Padding").unpad


def sha(data):
    return hashlib.sha256(data).hexdigest()


def seed_of(raw):
    version, keysize = struct.unpack_from("<II", raw)
    assert version == 1 and keysize == 4112 and keysize + 8 == engine.SPAN
    block = raw[8 : 8 + keysize]
    if getattr(archive, "file_seed", None):
        seed = archive.file_seed(block)
    else:
        aes = AES.new(archive.aeskey, AES.MODE_CBC, archive.iv)
        seed = unpad(aes.decrypt(block), 16)
    assert len(seed) == 4096
    return seed


def stock_bundle_file(role, raw):
    """The game file without our own test install (undone from its saved bytes)."""
    saved = STUFF / TEST_INSTALLS[role] / "test-install"
    info_path, orig_path = saved / f"{role}.json", saved / f"{role}.orig"
    if info_path.exists() and orig_path.exists():
        info = bundles.TextBundle(**json.loads(info_path.read_text("utf-8")))
        if sha(raw) == info.patched_sha256:
            raw = bundles.restored_bytes(raw, info, orig_path.read_bytes())
            assert sha(raw) == info.stock_sha256
    return raw


EDITS = STUFF / "bundle-edits"


def edit_config():
    path = EDITS / "edits.json"
    if not path.is_file():
        return {"labels": {}, "edits": []}
    return json.loads(path.read_text("utf-8"))


def text_bundles():
    out = []
    new_labels = edit_config()["labels"]
    for role in SHIPPED_BUNDLES:
        kind, path, marker, strings_file = tb.TARGETS[role]
        stock = stock_bundle_file(role, (tb.GAME / path).read_bytes())
        info = tb.locate(stock, kind, path, marker)
        info.role = role
        info.strings = json.loads((STUFF / strings_file).read_text("utf-8"))
        if role == "labels":
            plain = bundles.table_plain(stock, info)
            known = {key for key, _ in bundles.read_labels(plain)[2]}
            stray = sorted(set(info.strings) - known - set(new_labels))
            if stray:
                raise SystemExit(f"labels: keys not in the table: {stray[:10]}")
            clash = sorted(set(new_labels) & known)
            if clash:
                raise SystemExit(f"labels: new keys already in the table: {clash}")
            info.strings.update(new_labels)
        plan = bundles.build_plan(stock, info)  # the slow search, done once here
        start, end, _ = bundles.changed_range(stock, info, plan)
        patched = bundles._patched(stock, info, plan)  # must work without the fallback
        info.backup_start, info.backup_end = start, end
        info.backup_sha256 = sha(stock[start:end])
        info.patched_sha256 = sha(patched)
        assert bundles.restored_bytes(patched, info, stock[start:end]) == stock
        print(
            f"{role}: {len(info.strings)} strings, stock {info.stock_sha256[:12]}  "
            f"english {info.patched_sha256[:12]}",
            flush=True,
        )
        out.append((info, stock, plan))
    return out


def extra_bundles():
    """[(infos, stock, patched)] per file for the string replacements in edits.json.

    Bundles in one file are edited in order and share the file's stock and patched
    hashes. The stock file is kept next to edits.json, so a later export still works
    while the game holds our install.
    """
    by_file = {}
    for e in edit_config()["edits"]:
        by_file.setdefault(e["file"], []).append(e)
    out, n = [], 0
    for path, edits in by_file.items():
        current = (tb.GAME / path).read_bytes()
        saved = EDITS / "stock" / Path(path).name
        if saved.is_file():
            stock = saved.read_bytes()
        else:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(current)
            stock = current
        data, infos = stock, []
        by_bundle = {}
        for e in edits:
            by_bundle.setdefault(e["bundle"], []).append(e)
        for at, group in sorted(by_bundle.items()):
            starts = [m.start() for m in re.finditer(rb"UnityFS\x00", data)]
            end = (starts + [len(data)])[starts.index(at) + 1]
            sub = data[at:end]
            blocks = bundles.parse_blocks(sub)
            offs = [sum(b.usize for b in blocks[:i]) for i in range(len(blocks))]
            used = {
                max(i for i, o in enumerate(offs) if o <= x)
                for e in group
                for x in (e["at"], e["at"] + len(e["old"]) - 1)
            }
            first, last = min(used), max(used)
            n += 1
            info = bundles.TextBundle(
                f"extra-{n}",
                "replace",
                path,
                at,
                end - at,
                tb.header_key(sub).hex(),
                list(range(first, last + 1)),
                sha(stock),
                "",
                0,
                0,
                "",
                {str(e["at"] - offs[first]): f"{e['old']}>{e['new']}" for e in group},
            )
            plan = bundles.build_plan(data, info)
            start, stop, _ = bundles.changed_range(data, info, plan)
            info.backup_start, info.backup_end = start, stop
            info.backup_sha256 = sha(data[start:stop])
            data = bundles._patched(data, info, plan)
            infos.append((info, plan))
        for info, _ in infos:
            info.patched_sha256 = sha(data)
        if sha(current) not in (sha(stock), sha(data)):
            raise SystemExit(
                f"{Path(path).name} is neither the saved stock copy nor our patched "
                "version: delete the saved copy and check edits.json."
            )
        print(
            f"{Path(path).name}: {len(edits)} edits, stock {sha(stock)[:12]}  "
            f"english {sha(data)[:12]}",
            flush=True,
        )
        out.append((infos, stock, data))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--version", required=True, help="patch version shown to players, e.g. 1.0"
    )
    ap.add_argument(
        "--out", type=Path, default=ROOT / "patcher" / "data" / "patch-data.bin"
    )
    ap.add_argument(
        "--game-version",
        help="game version shown to players (default: read from the launcher config)",
    )
    args = ap.parse_args()
    game_version = args.game_version or engine.installed_game_version(b.GAME)
    if not game_version:
        raise SystemExit("Could not read the game version; pass --game-version.")
    builds = {
        engine.current_build(b.GAME, package.name) for package in (b.BASE, b.STREAM)
    }
    if builds != {b.BUILD}:
        raise SystemExit(
            f"Installed game builds are {sorted(builds)}, expected {b.BUILD}."
        )

    installed = {}
    for line in (b.CORRECTIONS / "installed.sha256").read_text().split("\n"):
        if line.strip():
            digest, name = line.split(maxsplit=1)
            installed[name.strip()] = digest
    roles = {"pool": (b.BASE, b.POOL_NAME), "table": (b.STREAM, b.TABLE_NAME)}
    stock, final, files = {}, {}, {}
    for role, (package, name) in roles.items():
        stock[role] = (b.OUTPUT / "original" / name).read_bytes()
        final[role] = (package / "BundleFiles" / name).read_bytes()
        if sha(final[role]) != installed[name]:
            raise SystemExit(
                f"Installed {name} does not match installed.sha256; "
                "reinstall the corrections batch first."
            )
        assert final[role][: engine.SPAN] == stock[role][: engine.SPAN]
        seed = seed_of(stock[role])
        assert engine.crypt_body(
            memoryview(stock[role])[engine.SPAN :], seed
        ) == b.decrypt(stock[role]), role
        files[role] = engine.FileInfo(
            role, name, package.name, sha(stock[role]), sha(final[role]), seed
        )
        print(
            f"{role}: stock {files[role].stock_sha256[:12]}  "
            f"english {files[role].patched_sha256[:12]}",
            flush=True,
        )

    pool_stock, pool_final = b.decrypt(stock["pool"]), b.decrypt(final["pool"])
    *_, stock_offsets, _, stock_count = engine.parse_pool(pool_stock)
    *_, final_offsets, _, final_count = engine.parse_pool(pool_final)
    new_strings = [
        b.pool_get(pool_final, final_offsets, i).encode("utf-8")
        for i in range(stock_count, final_count)
    ]
    new_hashes = array("Q", (b.spookyhash.hash64(s) for s in new_strings))
    print(f"strings: stock {stock_count}, added {len(new_strings)}", flush=True)

    table_stock, table_final = b.decrypt(stock["table"]), b.decrypt(final["table"])
    locations = b.language_tables(table_stock)
    assert locations == b.language_tables(table_final)
    edits = array("I")
    for offset in locations.values():
        for (key, before, ptr), (key2, after, ptr2) in zip(
            b.table_records(table_stock, offset),
            b.table_records(table_final, offset),
            strict=True,
        ):
            assert key == key2 and ptr == ptr2
            if before != after:
                edits.extend((ptr, before, after))
    print(f"table rows changed: {len(edits) // 3}", flush=True)
    shipped = text_bundles()
    extras = extra_bundles()
    extra_infos = [pair for infos, _, _ in extras for pair in infos]

    data = engine.PatchData(
        args.version,
        b.BUILD,
        files,
        stock_count,
        new_strings,
        new_hashes,
        edits,
        game_version,
        [info for info, _, _ in shipped] + [info for info, _ in extra_infos],
        {info.role: plan for info, _, plan in shipped}
        | {info.role: plan for info, plan in extra_infos},
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    engine.save_patch_data(args.out, data)
    data = engine.load_patch_data(args.out)

    print("simulating install...", flush=True)
    assert (
        sha(engine._patched_pool(stock["pool"], data)) == files["pool"].patched_sha256
    )
    assert (
        sha(engine._swap_table(stock["table"], data, True))
        == files["table"].patched_sha256
    )
    for info, stock, _ in shipped:
        loaded = next(b for b in data.text_bundles if b.role == info.role)
        patched = bundles._patched(stock, loaded, data.bundle_plans[info.role])
        assert sha(patched) == loaded.patched_sha256
        backup = stock[loaded.backup_start : loaded.backup_end]
        assert (
            sha(bundles.restored_bytes(patched, loaded, backup)) == loaded.stock_sha256
        )
    for infos, stock, patched in extras:
        roles = [info.role for info, _ in infos]
        loaded = [next(b for b in data.text_bundles if b.role == r) for r in roles]
        new, backups = stock, []
        for info in loaded:
            backups.append(new[info.backup_start : info.backup_end])
            new = bundles._patched(new, info, data.bundle_plans[info.role])
        assert new == patched and sha(new) == loaded[0].patched_sha256
        for info, backup in zip(reversed(loaded), reversed(backups), strict=True):
            new = bundles.restored_bytes(new, info, backup)
        assert sha(new) == loaded[0].stock_sha256
    print("simulating restore...", flush=True)
    assert sha(engine._stock_pool(final["pool"], data)) == files["pool"].stock_sha256
    assert (
        sha(engine._swap_table(final["table"], data, False))
        == files["table"].stock_sha256
    )
    print(
        f"OK: wrote {args.out} ({args.out.stat().st_size / 1e6:.1f} MB), "
        f"patch {args.version} for {data.game_label}"
    )


if __name__ == "__main__":
    main()
