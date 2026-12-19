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
import os
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

import pytest


def _load_verify_module():
    module_path = Path(__file__).resolve().parent.parent / "scripts" / "verify_apache_artifacts.py"
    spec = importlib.util.spec_from_file_location("verify_apache_artifacts", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = _load_verify_module()


def _reference_text(filename: str) -> bytes:
    return (Path(__file__).resolve().parent.parent / filename).read_bytes()


def _write_tar_gz(
    path: Path, root: str, files: dict[str, bytes], *, member_mtime: Optional[int] = None
) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for relative_name, content in files.items():
            with tempfile.NamedTemporaryFile(delete=False, dir=path.parent) as temp_file:
                temp_path = Path(temp_file.name)
                temp_path.write_bytes(content)
            if member_mtime is not None:
                os.utime(temp_path, (member_mtime, member_mtime))
            tar.add(temp_path, arcname=f"{root}/{relative_name}")
            temp_path.unlink()


def _write_wheel(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as wheel:
        for name, content in files.items():
            wheel.writestr(name, content)


def test_verify_artifact_contents_passes_for_tarball_and_wheel():
    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts_dir = Path(temp_dir) / "dist"
        artifacts_dir.mkdir()

        tar_path = artifacts_dir / "apache-burr-0.41.0-incubating-src.tar.gz"
        wheel_path = artifacts_dir / "apache_burr-0.41.0-py3-none-any.whl"

        _write_tar_gz(
            tar_path,
            "apache-burr-0.41.0-incubating-src",
            {
                "LICENSE": _reference_text("LICENSE"),
                "NOTICE": _reference_text("NOTICE"),
                "DISCLAIMER": _reference_text("DISCLAIMER"),
                "README.md": b"example",
            },
        )
        _write_wheel(
            wheel_path,
            {
                "apache_burr/__init__.py": b"__version__ = '0.41.0'\n",
                "apache_burr-0.41.0.dist-info/METADATA": b"Metadata-Version: 2.1\n",
                "apache_burr-0.41.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
                "apache_burr-0.41.0.dist-info/licenses/NOTICE": _reference_text("NOTICE"),
                "apache_burr-0.41.0.dist-info/licenses/DISCLAIMER": _reference_text("DISCLAIMER"),
                "apache_burr-0.41.0.dist-info/licenses/LICENSE": _reference_text("LICENSE-wheel"),
            },
        )

        summary = verify.VerificationSummary()
        assert verify.verify_artifact_contents(str(artifacts_dir), summary) is True
        assert summary.ok is True


@pytest.mark.parametrize(
    "artifact_name",
    ["apache_burr-0.43.0.tar.gz", "apache-burr-0.43.0-incubating-sdist.tar.gz"],
)
@pytest.mark.parametrize("license_name", ["LICENSE-sdist", "LICENSE", "LICENSE-wheel", None])
def test_verify_sdist_requires_its_own_license(tmp_path, artifact_name, license_name):
    files = {name: _reference_text(name) for name in ("NOTICE", "DISCLAIMER")}
    if license_name is not None:
        files["LICENSE"] = _reference_text(license_name)
    _write_tar_gz(tmp_path / artifact_name, "apache_burr-0.43.0", files)

    summary = verify.VerificationSummary()
    expected_valid = license_name == "LICENSE-sdist"
    assert verify.verify_artifact_contents(str(tmp_path), summary) is expected_valid
    assert summary.ok is expected_valid
    assert verify._release_artifact_map(str(tmp_path))["sdist"] == [artifact_name]


@pytest.mark.parametrize("license_name", [None, "LICENSE-wheel", "LICENSE"])
def test_verify_artifact_contents_rejects_missing_old_or_source_license(license_name):
    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts_dir = Path(temp_dir) / "dist"
        artifacts_dir.mkdir()

        wheel_path = artifacts_dir / "apache_burr-0.41.0-py3-none-any.whl"
        license_files = {}
        if license_name:
            license_files[
                f"apache_burr-0.41.0.dist-info/licenses/{license_name}"
            ] = _reference_text(license_name)
        _write_wheel(
            wheel_path,
            {
                "apache_burr/__init__.py": b"__version__ = '0.41.0'\n",
                "apache_burr-0.41.0.dist-info/METADATA": b"Metadata-Version: 2.1\n",
                "apache_burr-0.41.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
                "apache_burr-0.41.0.dist-info/licenses/NOTICE": _reference_text("NOTICE"),
                "apache_burr-0.41.0.dist-info/licenses/DISCLAIMER": _reference_text("DISCLAIMER"),
                **license_files,
            },
        )

        summary = verify.VerificationSummary()
        assert verify.verify_artifact_contents(str(artifacts_dir), summary) is False
        assert any(
            result.name.endswith("contains LICENSE") and result.status == verify.FAIL
            for result in summary.results
        )


def test_verify_reproducible_build_compares_rebuilt_outputs(monkeypatch):
    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts_dir = Path(temp_dir) / "dist"
        artifacts_dir.mkdir()

        source_tar = artifacts_dir / "apache-burr-0.41.0-incubating-src.tar.gz"
        release_sdist = artifacts_dir / "apache_burr-0.41.0.tar.gz"
        release_wheel = artifacts_dir / "apache_burr-0.41.0-py3-none-any.whl"

        _write_tar_gz(source_tar, "apache-burr-0.41.0-incubating-src", {"README.md": b"source"})
        _write_tar_gz(release_sdist, "apache_burr-0.41.0", {"README.md": b"rebuilt"})
        _write_wheel(
            release_wheel,
            {
                "apache_burr-0.41.0.dist-info/METADATA": b"Metadata-Version: 2.1\n",
                "apache_burr-0.41.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
            },
        )

        def _fake_build(source_artifact: str, output_dir: str):
            assert Path(source_artifact) == source_tar
            rebuilt_sdist = Path(output_dir) / "apache_burr-0.41.0.tar.gz"
            rebuilt_wheel = Path(output_dir) / release_wheel.name
            rebuilt_sdist.write_bytes(release_sdist.read_bytes())
            rebuilt_wheel.write_bytes(release_wheel.read_bytes())
            return True, "ok"

        monkeypatch.setattr(verify, "_build_reproducible_artifacts", _fake_build)
        # The rebuild itself is stubbed above, so flit need not be installed in
        # the test environment; stub the presence check so the guard passes.
        monkeypatch.setattr(verify.shutil, "which", lambda name: "/usr/bin/flit")

        summary = verify.VerificationSummary()
        assert verify.verify_reproducible_build(str(artifacts_dir), summary) is True
        assert any(
            result.name == "Rebuilt sdist checksum" and result.status == verify.PASS
            for result in summary.results
        )
        assert any(
            result.name == f"Rebuilt wheel contents: {release_wheel.name}"
            and result.status == verify.PASS
            for result in summary.results
        )


def test_render_vote_email_includes_status_counts():
    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts_dir = Path(temp_dir) / "dist"
        artifacts_dir.mkdir()
        (artifacts_dir / "apache-burr-0.41.0-incubating-src.tar.gz").write_bytes(b"artifact")

        summary = verify.VerificationSummary()
        summary.pass_("Signatures")
        summary.fail("Apache RAT", "2 issue(s)")
        summary.skip("Reproducible rebuild", "build tool unavailable")

        email = verify.render_vote_email(str(artifacts_dir), summary)

        assert "Subject: [-1] Release Apache Burr (incubating) 0.41.0" in email
        assert "- PASS: 1" in email
        assert "- FAIL: 1" in email
        assert "- SKIP: 1" in email
        assert "- [FAIL] Apache RAT: 2 issue(s)" in email


def test_load_rat_xml_root_skips_log_preamble():
    with tempfile.TemporaryDirectory() as temp_dir:
        report_path = Path(temp_dir) / "rat.xml"
        report_path.write_text(
            "INFO: Apache Creadur RAT 0.18\n"
            "WARN: deprecated flag\n"
            '<rat-report timestamp="2026-04-18T14:56:12-07:00"></rat-report>\n',
            encoding="utf-8",
        )

        root = verify._load_rat_xml_root(str(report_path))

        assert root.tag == "rat-report"


def test_load_rat_xml_root_ignores_trailing_summary_lines():
    with tempfile.TemporaryDirectory() as temp_dir:
        report_path = Path(temp_dir) / "rat.xml"
        report_path.write_text(
            "INFO: Apache Creadur RAT 0.18 (Apache Software Foundation)\n"
            '<rat-report timestamp="2026-04-18T15:27:12-07:00">\n'
            "  <statistics>\n"
            '    <statistic approval="true" count="0" name="Approved"/>\n'
            "  </statistics>\n"
            "</rat-report>\n"
            "INFO: RAT summary:\n"
            "INFO:   Approved:  0\n",
            encoding="utf-8",
        )

        root = verify._load_rat_xml_root(str(report_path))

        assert root.tag == "rat-report"


def test_rat_license_state_supports_old_and_new_xml_shapes():
    old_resource = verify.ET.fromstring(
        """
        <resource name="/tmp/old">
          <license-approval name="false" />
          <license-family name="Unknown license" />
        </resource>
        """
    )
    new_resource = verify.ET.fromstring(
        """
        <resource name="/tmp/new">
          <license approval="false" family="Unknown license" name="Unknown license" />
        </resource>
        """
    )

    assert verify._rat_license_state(old_resource) == ("false", "Unknown license")
    assert verify._rat_license_state(new_resource) == ("false", "Unknown license")


def test_rat_scan_target_prefers_single_extracted_project_dir():
    with tempfile.TemporaryDirectory() as temp_dir:
        extract_dir = Path(temp_dir) / "extracted"
        extract_dir.mkdir()
        (extract_dir / "apache-burr-0.41.0-incubating-src").mkdir()

        rat_cwd, rat_target = verify._rat_scan_target(str(extract_dir))

        assert rat_cwd == str(extract_dir)
        assert rat_target == "apache-burr-0.41.0-incubating-src"


def test_artifact_files_ignores_unrelated_files(tmp_path):
    artifacts = [
        "apache-burr-0.43.0-incubating-src.tar.gz",
        "apache_burr-0.43.0.tar.gz",
        "apache-burr-0.43.0-incubating-sdist.tar.gz",
        "apache_burr-0.43.0-py3-none-any.whl",
    ]
    unrelated = [
        "KEYS",
        "README.md",
        "rat-report-sample.xml",
        "rat-report-sample.txt",
        "apache-rat-0.18.tar.gz",
        "other_package-1.0-py3-none-any.whl",
    ]
    for name in artifacts + unrelated:
        (tmp_path / name).write_bytes(b"content")
    for name in artifacts:
        for suffix in (".asc", ".sha512"):
            (tmp_path / (name + suffix)).write_bytes(b"companion")
    (tmp_path / "apache_burr-0.42.0-py3-none-any.whl").mkdir()

    assert verify._artifact_files(str(tmp_path)) == sorted(artifacts)


def test_verify_signatures_still_requires_artifact_companions(tmp_path):
    wheel_path = tmp_path / "apache_burr-0.43.0-py3-none-any.whl"
    _write_wheel(
        wheel_path,
        {
            "burr/__init__.py": b"# example\n" * 200,
            "apache_burr-0.43.0.dist-info/METADATA": b"Metadata-Version: 2.1\n",
            "apache_burr-0.43.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
        },
    )
    (tmp_path / "KEYS").write_text("key file", encoding="utf-8")

    summary = verify.VerificationSummary()
    assert verify.verify_signatures(str(tmp_path), summary) is False
    failures = [result for result in summary.results if result.status == verify.FAIL]
    assert {result.details for result in failures} == {"missing .asc", "missing .sha512"}
    assert all(wheel_path.name in result.name for result in failures)


def test_verify_signatures_reports_malformed_checksum_files_as_failures(monkeypatch):
    """An empty or undecodable .sha512 file fails its check instead of aborting verification."""
    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts_dir = Path(temp_dir) / "dist"
        artifacts_dir.mkdir()

        src_name = "apache-burr-0.43.0-incubating-src.tar.gz"
        wheel_name = "apache_burr-0.43.0-py3-none-any.whl"
        _write_tar_gz(artifacts_dir / src_name, "apache-burr-0.43.0-incubating-src", {"a": b"a"})
        _write_wheel(artifacts_dir / wheel_name, {"apache_burr/__init__.py": b""})
        (artifacts_dir / f"{src_name}.sha512").write_text("  \n", encoding="utf-8")
        (artifacts_dir / f"{wheel_name}.sha512").write_bytes(b"\xff\xfe\x00")

        # The fixtures are tiny and unsigned; only the checksum handling is under test.
        monkeypatch.setattr(verify, "_verify_artifact_exists", lambda *args: True)
        monkeypatch.setattr(verify, "_verify_artifact_signature", lambda *args: True)

        summary = verify.VerificationSummary()
        assert verify.verify_signatures(str(artifacts_dir), summary) is False

        checksum_results = {
            result.name: result for result in summary.results if result.name.startswith("SHA512")
        }
        assert set(checksum_results) == {
            f"SHA512 checksum: {src_name}",
            f"SHA512 checksum: {wheel_name}",
        }
        for result in checksum_results.values():
            assert result.status == verify.FAIL
            assert result.details
        # The archive checks after the checksum still ran.
        assert any(result.name == f"Readable tar.gz: {src_name}" for result in summary.results)
        assert summary.ok is False


def test_verify_artifact_checksum_reports_malformed_file_without_exception(tmp_path):
    """Regression: malformed .sha512 must be a structured FAIL, never an exception."""
    payload = b"artifact payload"
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(payload)
    checksum = tmp_path / "sample.bin.sha512"

    for content in ("", "   \n\t\n", b"\xff\xfe1234"):
        if isinstance(content, bytes):
            checksum.write_bytes(content)
        else:
            checksum.write_text(content, encoding="utf-8")

        summary = verify.VerificationSummary()
        assert verify._verify_artifact_checksum(str(artifact), str(checksum), summary) is False
        assert any(
            result.status == verify.FAIL and result.name == "SHA512 checksum: sample.bin"
            for result in summary.results
        )


def test_verify_artifact_checksum_reports_read_failure_without_exception(tmp_path, monkeypatch):
    """Regression: a deterministic OSError while reading .sha512 becomes a FAIL."""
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
    summary = verify.VerificationSummary()

    assert verify._verify_artifact_checksum(str(artifact), str(checksum), summary) is False
    assert any(
        result.status == verify.FAIL and "unreadable checksum file" in result.details
        for result in summary.results
    )


def test_verify_artifact_checksum_accepts_existing_formats_with_real_hashes(tmp_path):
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
        summary = verify.VerificationSummary()
        assert verify._verify_artifact_checksum(str(artifact), str(checksum), summary) is True
        assert summary.ok is True


def test_verify_artifact_checksum_reports_mismatch_with_real_hash(tmp_path):
    """Compatibility: a well-formed but non-matching digest remains a structured FAIL."""
    artifact = tmp_path / "sample.bin"
    artifact.write_bytes(b"artifact payload")
    checksum = tmp_path / "sample.bin.sha512"
    checksum.write_text(f"{'0' * 128}  sample.bin\n", encoding="utf-8")

    summary = verify.VerificationSummary()
    assert verify._verify_artifact_checksum(str(artifact), str(checksum), summary) is False
    assert any(result.status == verify.FAIL for result in summary.results)


def test_wheel_content_hashes_returns_sha256_per_file(tmp_path):
    """Returns a dict mapping each member path to its SHA256 hex digest."""
    import hashlib

    wheel_path = tmp_path / "test-1.0-py3-none-any.whl"
    content = b"hello burr"
    _write_wheel(wheel_path, {"burr/__init__.py": content})

    hashes = verify._wheel_content_hashes(str(wheel_path))

    assert hashes == {"burr/__init__.py": hashlib.sha256(content).hexdigest()}


def test_wheel_content_hashes_excludes_record_file(tmp_path):
    """RECORD (the manifest) is excluded — it lists other files' hashes and
    will legitimately differ between two wheels built from identical source."""
    wheel_path = tmp_path / "test-1.0-py3-none-any.whl"
    _write_wheel(
        wheel_path,
        {
            "burr/__init__.py": b"code",
            "burr-1.0.dist-info/RECORD": b"burr/__init__.py,sha256=abc,4\n",
        },
    )

    hashes = verify._wheel_content_hashes(str(wheel_path))

    assert "burr-1.0.dist-info/RECORD" not in hashes
    assert "burr/__init__.py" in hashes


def test_wheel_content_hashes_excludes_directory_entries(tmp_path):
    """Directory entries (zip members whose name ends with /) have no content."""
    wheel_path = tmp_path / "test-1.0-py3-none-any.whl"
    _write_wheel(
        wheel_path,
        {
            "burr/": b"",
            "burr/__init__.py": b"code",
        },
    )

    hashes = verify._wheel_content_hashes(str(wheel_path))

    assert "burr/" not in hashes
    assert "burr/__init__.py" in hashes


def test_compare_wheel_contents_returns_true_for_identical_content(tmp_path):
    """Two wheels with the same files and byte content compare as equal."""
    files = {"burr/__init__.py": b"code", "burr/core.py": b"more code"}
    wheel_a = tmp_path / "a.whl"
    wheel_b = tmp_path / "b.whl"
    _write_wheel(wheel_a, files)
    _write_wheel(wheel_b, files)

    match, diffs = verify._compare_wheel_contents(str(wheel_a), str(wheel_b))

    assert match is True
    assert diffs == []


def test_compare_wheel_contents_ignores_record_differences(tmp_path):
    """RECORD files that differ between wheels are not reported as differences."""
    wheel_a = tmp_path / "a.whl"
    wheel_b = tmp_path / "b.whl"
    _write_wheel(
        wheel_a,
        {
            "burr/__init__.py": b"code",
            "burr-1.0.dist-info/RECORD": b"burr/__init__.py,sha256=aaa,4\n",
        },
    )
    _write_wheel(
        wheel_b,
        {
            "burr/__init__.py": b"code",
            "burr-1.0.dist-info/RECORD": b"burr/__init__.py,sha256=bbb,4\n",
        },
    )

    match, diffs = verify._compare_wheel_contents(str(wheel_a), str(wheel_b))

    assert match is True
    assert diffs == []


def test_compare_wheel_contents_detects_content_difference(tmp_path):
    """Returns False when a file exists in both wheels but has different bytes."""
    wheel_a = tmp_path / "a.whl"
    wheel_b = tmp_path / "b.whl"
    _write_wheel(wheel_a, {"burr/__init__.py": b"version = '1'"})
    _write_wheel(wheel_b, {"burr/__init__.py": b"version = '2'"})

    match, diffs = verify._compare_wheel_contents(str(wheel_a), str(wheel_b))

    assert match is False
    assert any("burr/__init__.py" in d for d in diffs)


def test_compare_wheel_contents_detects_file_missing_from_second_wheel(tmp_path):
    """Returns False when wheel_a contains a file absent from wheel_b."""
    wheel_a = tmp_path / "a.whl"
    wheel_b = tmp_path / "b.whl"
    _write_wheel(wheel_a, {"burr/__init__.py": b"code", "burr/extra.py": b"bonus"})
    _write_wheel(wheel_b, {"burr/__init__.py": b"code"})

    match, diffs = verify._compare_wheel_contents(str(wheel_a), str(wheel_b))

    assert match is False
    assert any("burr/extra.py" in d for d in diffs)


def test_compare_wheel_contents_detects_file_missing_from_first_wheel(tmp_path):
    """Returns False when wheel_b contains a file absent from wheel_a."""
    wheel_a = tmp_path / "a.whl"
    wheel_b = tmp_path / "b.whl"
    _write_wheel(wheel_a, {"burr/__init__.py": b"code"})
    _write_wheel(wheel_b, {"burr/__init__.py": b"code", "burr/extra.py": b"bonus"})

    match, diffs = verify._compare_wheel_contents(str(wheel_a), str(wheel_b))

    assert match is False
    assert any("burr/extra.py" in d for d in diffs)


def test_extract_project_root_gets_epoch_from_member_not_local_mtime(tmp_path):
    source_tar = tmp_path / "apache-burr-0.43.0-incubating-src.tar.gz"
    _write_tar_gz(source_tar, "source-root", {"README.md": b"source"}, member_mtime=123456789)
    os.utime(source_tar, (987654321, 987654321))

    project_root, source_epoch = verify._extract_project_root_and_epoch(
        str(source_tar), str(tmp_path / "extract")
    )

    assert source_epoch == 123456789
    assert (project_root / "README.md").read_bytes() == b"source"


def test_reproducible_build_reports_invalid_source_archive(tmp_path):
    source_tar = tmp_path / "apache-burr-0.43.0-incubating-src.tar.gz"
    source_tar.write_bytes(b"not a tarball")

    ok, error = verify._build_reproducible_artifacts(str(source_tar), str(tmp_path / "rebuilt"))

    assert ok is False
    assert error.startswith("unable to read source epoch:")


def test_verify_licenses_runs_rat_on_wheel_in_addition_to_tarball(tmp_path, monkeypatch):
    """verify_licenses must run Apache RAT on .whl artifacts as well as .tar.gz tarballs."""
    tar_path = tmp_path / "apache-burr-0.42.0-incubating-src.tar.gz"
    wheel_path = tmp_path / "apache_burr-0.42.0-py3-none-any.whl"
    _write_tar_gz(tar_path, "apache-burr-0.42.0-incubating-src", {"README.md": b"content"})
    _write_wheel(wheel_path, {"burr/__init__.py": b"content"})

    rat_targets = []

    def fake_check_licenses(artifact_path, rat_jar, report_name, summary, report_only=False):
        rat_targets.append(artifact_path)
        summary.pass_(f"RAT: {Path(artifact_path).name}")
        return True

    monkeypatch.setattr(verify, "_check_licenses_with_rat", fake_check_licenses)
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/java")

    real_exists = os.path.exists
    monkeypatch.setattr(
        verify.os.path,
        "exists",
        lambda p: True if p == "/fake/rat.jar" else real_exists(p),
    )

    summary = verify.VerificationSummary()
    result = verify.verify_licenses(str(tmp_path), "/fake/rat.jar", summary)

    assert result is True
    assert str(tar_path) in rat_targets
    assert str(wheel_path) in rat_targets
