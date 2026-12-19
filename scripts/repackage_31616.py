"""Reconstruct the already-tested release from its verified changed files."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import zipfile

REPO = "dani01kh/mask-pos"
TAG = "v3.16.16"
PREVIOUS = "v3.16.15"
METADATA = json.loads(Path(__file__).with_name("release_31616_transport.json").read_text())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def gh(*args):
    return subprocess.check_output(["gh", *args, "--repo", REPO], text=True)


def check_draft():
    info = json.loads(gh("release", "view", TAG, "--json", "isDraft,targetCommitish,assets"))
    assert info["isDraft"] and info["targetCommitish"].startswith("d40b396")
    return info


def safe_name(name):
    path = PurePosixPath(name)
    assert not path.is_absolute() and ".." not in path.parts and path.parts[0] == "MaskPOS"
    return name


def main():
    check_draft()
    with tempfile.TemporaryDirectory(prefix="maskpos-release-") as directory:
        work = Path(directory)
        gh("release", "download", PREVIOUS, "--pattern", "MaskPOS-v3.16.15.zip",
           "--pattern", "MaskPOS-Update-Recovery.cmd", "--dir", str(work))
        gh("release", "download", TAG, "--pattern", "MaskPOS-v3.16.16-transport-*.bin", "--dir", str(work))

        base = work / "MaskPOS-v3.16.15.zip"
        recovery = work / "MaskPOS-Update-Recovery.cmd"
        assert sha(base.read_bytes()) == METADATA["base_sha256"]
        assert sha(recovery.read_bytes()) == METADATA["recovery_sha256"]

        patch_file = work / "patch.zip"
        with patch_file.open("wb") as output:
            for part in METADATA["parts"]:
                chunk = (work / part["name"]).read_bytes()
                assert len(chunk) == part["size"] and sha(chunk) == part["sha256"]
                output.write(chunk)
        assert sha(patch_file.read_bytes()) == METADATA["patch_sha256"]
        package = work / "MaskPOS-v3.16.16.zip"

        with zipfile.ZipFile(base) as old, zipfile.ZipFile(patch_file) as patch:
            manifest = json.loads(patch.read("manifest.json"))
            assert manifest["base_sha256"] == METADATA["base_sha256"]
            assert manifest["release"] == TAG and manifest["target_commit"] == "d40b396"
            assert not manifest["deleted"] and set(manifest["changed"]) == {
                "MaskPOS/MaskPOS.exe", "MaskPOS/_internal/base_library.zip"}
            expected = manifest["files"]
            assert len(expected) == METADATA["files"]
            old_names = {item.filename.replace(chr(92), "/"): item.filename
                         for item in old.infolist() if not item.is_dir()}
            with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as new:
                for name, digest in expected.items():
                    safe_name(name)
                    content = patch.read(name) if name in manifest["changed"] else old.read(old_names[name])
                    assert sha(content) == digest, name
                    new.writestr(name, content)

        with zipfile.ZipFile(package) as result:
            assert result.testzip() is None
            assert set(result.namelist()) == set(expected)
            for name, digest in expected.items():
                assert sha(result.read(name)) == digest, name
        digest = sha(package.read_bytes())
        checksum = work / (package.name + ".sha256")
        checksum.write_text(f"{digest}  {package.name}\n", encoding="ascii")
        print(f"Verified every file ({len(expected)}) matches the locally tested archive. Package SHA-256: {digest}", flush=True)

        check_draft()
        gh("release", "upload", TAG, str(package), str(checksum), str(recovery), "--clobber")
        info = check_draft()
        for path in (package, checksum, recovery):
            asset = next(item for item in info["assets"] if item["name"] == path.name)
            assert asset["size"] == path.stat().st_size and asset["state"] == "uploaded"
            if asset.get("digest"):
                assert asset["digest"] == "sha256:" + sha(path.read_bytes())
        # Remove only the temporary pieces we created on this still-draft release.
        for part in METADATA["parts"]:
            gh("release", "delete-asset", TAG, part["name"], "--yes")
        print("Draft release package, checksum and recovery verified; temporary transport assets removed.", flush=True)


if __name__ == "__main__":
    main()
