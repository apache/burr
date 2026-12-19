# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import hashlib
import importlib.util
import subprocess
import sys
import tarfile
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_release_module():
    module_path = Path(__file__).resolve().parent.parent / "scripts" / "apache_release.py"
    spec = importlib.util.spec_from_file_location("apache_release", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = _load_release_module()


def test_wheel_build_stages_license_and_restores_source_on_failure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source_license = b"source archive license\n"
    source_config = b'license-files = ["LICENSE-wheel", "NOTICE", "DISCLAIMER"]\n'
    Path("LICENSE").write_bytes(source_license)
    Path("LICENSE-wheel").write_bytes(b"wheel license\n")
    Path("pyproject.toml").write_bytes(source_config)
    monkeypatch.setattr(release, "_build_ui_artifacts", lambda: None)
    monkeypatch.setattr(release, "_prepare_wheel_contents", lambda: (False, False, None, []))

    def fail_build(command, **kwargs):
        assert command == ["flit", "build", "--format", "wheel"]
        assert Path("LICENSE").read_bytes() == b"wheel license\n"
        assert Path("pyproject.toml").read_bytes() == (
            b'license-files = ["LICENSE", "NOTICE", "DISCLAIMER"]\n'
        )
        raise SystemExit(1)

    monkeypatch.setattr(release, "_run_command", fail_build)
    with pytest.raises(SystemExit):
        release._build_wheel_from_current_dir("0.43.0", source_date_epoch=1700000000)
    assert Path("LICENSE").read_bytes() == source_license
    assert Path("pyproject.toml").read_bytes() == source_config


def test_wheel_build_rejects_unrecognized_license_config(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    source_license = b"source archive license\n"
    source_config = b'license-files = [ "LICENSE-wheel", "NOTICE", "DISCLAIMER" ]\n'
    Path("LICENSE").write_bytes(source_license)
    Path("LICENSE-wheel").write_bytes(b"wheel license\n")
    Path("pyproject.toml").write_bytes(source_config)
    monkeypatch.setattr(release, "_build_ui_artifacts", lambda: None)
    monkeypatch.setattr(release, "_prepare_wheel_contents", lambda: (False, False, None, []))

    def unexpected_build(*args, **kwargs):
        pytest.fail("Flit must not run when license staging fails")

    monkeypatch.setattr(release, "_run_command", unexpected_build)
    with pytest.raises(SystemExit, match="1"):
        release._build_wheel_from_current_dir("0.43.0", source_date_epoch=1700000000)
    assert "expected license-files setting not found" in capsys.readouterr().out
    assert Path("LICENSE").read_bytes() == source_license
    assert Path("pyproject.toml").read_bytes() == source_config


def test_build_sdist_uses_artifact_specific_license(monkeypatch, tmp_path):
    project_files = {
        "LICENSE": "full source license\nwebsite/src/components/ui/\n",
        "LICENSE-sdist": "sdist license\nexamples/deep-researcher\n",
        "pyproject.toml": '[project]\nname = "apache-burr"\n',
    }
    output_dir = tmp_path / "artifacts"

    def fake_check_git_working_tree():
        return None

    def fake_run_command(command, **kwargs):
        if command[:3] == ["git", "archive", "HEAD"]:
            archive_path = Path(command[command.index("--output") + 1])
            with tarfile.open(archive_path, "w") as archive:
                for name, contents in project_files.items():
                    source = tmp_path / name
                    source.write_text(contents, encoding="utf-8")
                    archive.add(source, arcname=name)
        elif command == ["flit", "build", "--format", "sdist"]:
            source_tree = Path(kwargs["cwd"])
            assert (source_tree / "LICENSE").read_text(encoding="utf-8") == project_files[
                "LICENSE-sdist"
            ]
            assert not (source_tree / "LICENSE-sdist").exists()

            built_sdist = source_tree / "dist" / "apache_burr-0.42.0.tar.gz"
            built_sdist.parent.mkdir()
            with tarfile.open(built_sdist, "w:gz") as archive:
                archive.add(source_tree / "LICENSE", arcname="apache_burr-0.42.0/LICENSE")
        else:
            pytest.fail(f"Unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(release, "_check_git_working_tree", fake_check_git_working_tree)
    monkeypatch.setattr(release, "_git_source_date_epoch", lambda: 987654321)
    monkeypatch.setattr(release, "_run_command", fake_run_command)

    artifact = Path(release._build_sdist_from_git("0.42.0", str(output_dir)))

    assert artifact == output_dir / "apache_burr-0.42.0.tar.gz"
    with tarfile.open(artifact, "r:gz") as archive:
        license_text = archive.extractfile("apache_burr-0.42.0/LICENSE").read().decode()
        assert license_text == project_files["LICENSE-sdist"]
        assert all(not name.endswith("/LICENSE-sdist") for name in archive.getnames())


def test_git_source_date_epoch_ignores_ambient_epoch_and_anchors_repo(monkeypatch, capsys):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "123456789")
    calls = []

    def fake_run_command(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="987654321\n")

    monkeypatch.setattr(release, "_run_command", fake_run_command)

    assert release._git_source_date_epoch() == 987654321
    assert calls[0][0] == [
        "git",
        "-C",
        str(release.PROJECT_ROOT),
        "-c",
        "log.showSignature=false",
        "show",
        "-s",
        "--format=%ct",
        "HEAD",
    ]
    assert "Ignoring ambient SOURCE_DATE_EPOCH=123456789" in capsys.readouterr().out


def test_wheel_source_date_epoch_uses_explicit_rebuild_epoch(monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "123456789")

    assert release._wheel_source_date_epoch() == 123456789


def test_wheel_source_date_epoch_treats_blank_as_unset(monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "  ")
    monkeypatch.setattr(release, "_git_source_date_epoch", lambda: 987654321)

    assert release._wheel_source_date_epoch() == 987654321


def test_environment_source_date_epoch_rejects_non_integer(monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "not-an-epoch")

    with pytest.raises(SystemExit):
        release._environment_source_date_epoch()


def _write_artifact_set(directory: Path, version: str, wheel_name: str = None) -> None:
    wheel_name = wheel_name or f"apache_burr-{version}-py3-none-any.whl"
    artifact_names = [
        f"apache-burr-{version}-incubating-src.tar.gz",
        f"apache_burr-{version}.tar.gz",
        wheel_name,
    ]
    for artifact_name in artifact_names:
        artifact_path = directory / artifact_name
        artifact_path.write_bytes(b"artifact")
        artifact_path.with_name(f"{artifact_name}.asc").write_text("sig", encoding="utf-8")
        artifact_path.with_name(f"{artifact_name}.sha512").write_text("sha", encoding="utf-8")


def test_parse_rc_label_accepts_supported_formats():
    assert release._parse_rc_label("0.42.0-RC1") == ("0.42.0", "1")
    assert release._parse_rc_label("0.42.0-incubating-RC1") == ("0.42.0", "1")


def test_parse_rc_label_rejects_invalid_format():
    with pytest.raises(SystemExit):
        release._parse_rc_label("0.42.0")


def test_validate_promotion_artifacts_requires_expected_set(tmp_path):
    wheel_name = "apache_burr-0.42.0-py3-none-any.whl"
    _write_artifact_set(tmp_path, "0.42.0", wheel_name)

    artifacts = release._validate_promotion_artifacts(str(tmp_path), "0.42.0")

    assert len(artifacts) == 9
    assert any(path.endswith("apache-burr-0.42.0-incubating-src.tar.gz") for path in artifacts)
    assert any(path.endswith("apache_burr-0.42.0.tar.gz") for path in artifacts)
    assert any(path.endswith(wheel_name) for path in artifacts)


def test_validate_promotion_artifacts_fails_when_companion_missing(tmp_path):
    _write_artifact_set(tmp_path, "0.42.0")
    (tmp_path / "apache-burr-0.42.0-incubating-src.tar.gz.asc").unlink()

    with pytest.raises(SystemExit):
        release._validate_promotion_artifacts(str(tmp_path), "0.42.0")


def test_promotion_target_url_appends_version_subdir():
    assert (
        release._promotion_target_url(
            "0.42.0", "https://dist.apache.org/repos/dist/release/incubator/burr"
        )
        == "https://dist.apache.org/repos/dist/release/incubator/burr/0.42.0"
    )


def test_twine_upload_command_includes_only_sdist_and_wheel():
    command = release._twine_upload_command(
        [
            "apache-burr-0.42.0-incubating-src.tar.gz",
            "apache-burr-0.42.0-incubating-src.tar.gz.asc",
            "apache_burr-0.42.0.tar.gz",
            "apache_burr-0.42.0.tar.gz.asc",
            "apache_burr-0.42.0.tar.gz.sha512",
            "apache_burr-0.42.0-py3-none-any.whl",
        ]
    )

    assert command == (
        "twine upload apache_burr-0.42.0-py3-none-any.whl " "apache_burr-0.42.0.tar.gz"
    )


def test_cmd_promote_rejects_already_promoted_release(monkeypatch):
    monkeypatch.setattr(release, "_verify_project_root", lambda: None)
    monkeypatch.setattr(release, "_svn_target_exists", lambda url: True)

    args = Namespace(
        rc_label="0.42.0-RC1",
        apache_id="hari",
        dry_run=False,
        dev_svn_root="https://dist.apache.org/repos/dist/dev/incubator/burr",
        release_svn_root="https://dist.apache.org/repos/dist/release/incubator/burr",
    )

    with pytest.raises(SystemExit):
        release.cmd_promote(args)


def test_cmd_promote_dry_run_uses_server_copy_without_committing(monkeypatch, tmp_path):
    calls = {"checkout": [], "promote": None}

    class _TempDir:
        def __enter__(self):
            return str(tmp_path)

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_checkout(url: str, checkout_dir: str):
        calls["checkout"].append((url, checkout_dir))
        Path(checkout_dir).mkdir(parents=True, exist_ok=True)

    def fake_validate(rc_checkout_dir: str, version: str):
        assert version == "0.42.0"
        return [
            f"{rc_checkout_dir}/apache_burr-0.42.0.tar.gz",
            f"{rc_checkout_dir}/apache_burr-0.42.0-py3-none-any.whl",
        ]

    def fake_promote(source_url, target_url, message, apache_id, dry_run=False):
        calls["promote"] = (source_url, target_url, message, apache_id, dry_run)
        return True

    monkeypatch.setattr(release, "_verify_project_root", lambda: None)
    monkeypatch.setattr(release.tempfile, "TemporaryDirectory", lambda prefix=None: _TempDir())
    monkeypatch.setattr(release, "_svn_target_exists", lambda url: False)
    monkeypatch.setattr(release, "_svn_checkout", fake_checkout)
    monkeypatch.setattr(release, "_validate_promotion_artifacts", fake_validate)
    monkeypatch.setattr(release, "_promote_with_server_copy", fake_promote)

    args = Namespace(
        rc_label="0.42.0-RC1",
        apache_id="hari",
        dry_run=True,
        dev_svn_root="https://dist.apache.org/repos/dist/dev/incubator/burr",
        release_svn_root="https://dist.apache.org/repos/dist/release/incubator/burr",
    )

    assert release.cmd_promote(args) is True
    # only the RC is checked out; the release tree is never downloaded
    assert len(calls["checkout"]) == 1

    assert calls["checkout"][0][0].endswith("/0.42.0-incubating-RC1")
    source_url, target_url, message, apache_id, dry_run = calls["promote"]
    assert source_url.endswith("/0.42.0-incubating-RC1")
    assert target_url == "https://dist.apache.org/repos/dist/release/incubator/burr/0.42.0"
    assert apache_id == "hari"
    assert dry_run is True


def test_verify_parser_accepts_skip_signing():
    parser = release._build_parser()
    args = parser.parse_args(["verify", "0.42.0", "0", "--skip-signing"])
    assert args.skip_signing is True


def test_cmd_verify_skip_signing_succeeds_without_asc_files(tmp_path):
    version = "0.42.0"
    content = b"fake artifact content"
    sha = hashlib.sha512(content).hexdigest()

    artifact_name = f"apache-burr-{version}-incubating-src.tar.gz"
    (tmp_path / artifact_name).write_bytes(content)
    (tmp_path / f"{artifact_name}.sha512").write_text(f"{sha}  {artifact_name}\n")
    # No .asc file — simulates a --skip-signing build

    args = Namespace(version=version, rc_num="0", artifacts_dir=str(tmp_path), skip_signing=True)
    assert release.cmd_verify(args) is True


def test_wheel_exclusions_survive_cross_device_temp_dir(monkeypatch, tmp_path):
    """Excluded files must move to and from a temp dir on another filesystem."""
    import errno

    excluded = tmp_path / "burr/tracking/server/s3/deployment/terraform/.gitignore"
    excluded.parent.mkdir(parents=True)
    excluded.write_text("*.tfstate\n")
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples/__init__.py").write_text("")
    monkeypatch.chdir(tmp_path)

    def cross_device(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(release.os, "rename", cross_device)
    monkeypatch.setattr(release.os, "replace", cross_device)

    ok, was_symlink, symlink_target, removed = release._prepare_wheel_contents()
    assert ok
    assert not excluded.exists()

    release._cleanup_wheel_contents(was_symlink, symlink_target, removed)
    assert excluded.read_text() == "*.tfstate\n"


def test_verify_artifact_checksum_rejects_malformed_file_without_exception(tmp_path, capsys):
    """Regression: malformed checksum files are failed checks, not exceptions."""
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(b"artifact payload")
    checksum = tmp_path / "sample.bin.sha512"

    for content in ("", "   \n\t\n", b"\xff\xfe1234"):
        if isinstance(content, bytes):
            checksum.write_bytes(content)
        else:
            checksum.write_text(content, encoding="utf-8")
        assert release._verify_artifact_checksum(str(artifact), str(checksum)) is False

    assert "Checksum file is empty or malformed" in capsys.readouterr().out


def test_verify_artifact_checksum_reports_read_failure_without_exception(
    tmp_path, capsys, monkeypatch
):
    """Regression: a deterministic OSError while reading .sha512 returns False."""
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(b"artifact payload")
    checksum = tmp_path / "sample.bin.sha512"
    checksum.write_text("0" * 128, encoding="utf-8")

    real_open = open

    def failing_open(path, *args, **kwargs):
        if str(path) == str(checksum):
            raise OSError("deterministic read failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing_open)
    assert release._verify_artifact_checksum(str(artifact), str(checksum)) is False
    assert "deterministic read failure" in capsys.readouterr().out


def test_verify_artifact_checksum_still_accepts_existing_formats_with_real_hashes(tmp_path):
    """Compatibility: all currently accepted digest layouts still PASS with real hashes."""
    payload = b"artifact payload"
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(payload)
    checksum = tmp_path / "sample.bin.sha512"
    digest = hashlib.sha512(payload).hexdigest()

    for content in (
        digest,
        f"{digest}  sample.bin\n",
        f"{digest} sample.bin\n",
        f"  {digest}  \n",
        f"{digest}\n",
    ):
        checksum.write_text(content, encoding="utf-8")
        assert release._verify_artifact_checksum(str(artifact), str(checksum)) is True


def test_verify_artifact_checksum_reports_mismatch_with_real_hash(tmp_path, capsys):
    """Compatibility: a well-formed but non-matching digest remains a failed check."""
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(b"artifact payload")
    checksum = tmp_path / "sample.bin.sha512"
    checksum.write_text(f"{'0' * 128}  sample.bin\n", encoding="utf-8")

    assert release._verify_artifact_checksum(str(artifact), str(checksum)) is False
    assert "checksum mismatch" in capsys.readouterr().out
