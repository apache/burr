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
import shutil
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


def _sdist_fixture(
    tmp_path, *, with_source=True, sdist_name="apache-burr-0.41.0-incubating-sdist.tar.gz"
):
    """Create a valid release/rebuilt sdist pair that is byte-identical."""
    artifacts = tmp_path / "dist"
    artifacts.mkdir()
    rebuilt = tmp_path / "rebuilt"
    rebuilt.mkdir()
    sdist = artifacts / sdist_name
    _write_tar_gz(sdist, "sdist-root", {"README.md": b"release sdist"})
    rebuilt_sdist = rebuilt / "apache_burr-0.41.0.tar.gz"
    shutil.copy2(sdist, rebuilt_sdist)
    assert (
        hashlib.sha512(sdist.read_bytes()).hexdigest()
        == hashlib.sha512(rebuilt_sdist.read_bytes()).hexdigest()
    )
    if with_source:
        _write_tar_gz(
            artifacts / "apache-burr-0.41.0-incubating-src.tar.gz",
            "src-root",
            {"README.md": b"source archive"},
        )
    return artifacts, sdist, rebuilt, rebuilt_sdist


def _stub_copy_build(rebuilt):
    def fake_build(source_artifact, output_dir):
        for name in os.listdir(rebuilt):
            shutil.copy2(os.path.join(rebuilt, name), os.path.join(output_dir, name))
        return True, "ok"

    return fake_build


def _unexpected_build(*args, **kwargs):
    raise AssertionError("rebuild must not run for ambiguous input")


@pytest.mark.parametrize(
    "first_name,second_name,copy_first",
    [
        (
            "apache-burr-0.41.0-incubating-sdist.tar.gz",
            "apache-burr-0.42.0-incubating-sdist.tar.gz",
            False,
        ),
        ("apache_burr-0.41.0.tar.gz", "apache_burr-0.42.0.tar.gz", False),
        ("apache-burr-0.41.0-incubating-sdist.tar.gz", "apache_burr-0.41.0.tar.gz", True),
    ],
)
def test_verify_reproducible_build_rejects_multiple_release_sdists_before_build(
    tmp_path, monkeypatch, first_name, second_name, copy_first
):
    """Regression: a second release sdist fails before the expensive rebuild."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=True, sdist_name=first_name)
    if copy_first:
        shutil.copy2(artifacts / first_name, artifacts / second_name)
    else:
        _write_tar_gz(artifacts / second_name, "other-root", {"README.md": b"corrupt"})

    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _unexpected_build)
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is False
    assert any(
        result.name == "Release sdist"
        and result.status == verify.FAIL
        and "exactly one release sdist" in result.details
        for result in summary.results
    )


def test_compare_rebuilt_artifacts_rejects_ambiguous_rebuilt_sdists(tmp_path):
    """Regression: two rebuilt sdists fail instead of silently taking [0]."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=False)
    _write_tar_gz(rebuilt / "apache_burr-0.42.0.tar.gz", "other-root", {"README.md": b"corrupt"})

    summary = verify.VerificationSummary()
    assert (
        verify._compare_rebuilt_artifacts(
            str(artifacts), str(rebuilt), verify._release_artifact_map(str(artifacts)), summary
        )
        is False
    )
    assert any(
        result.status == verify.FAIL and "exactly one rebuilt sdist" in result.details
        for result in summary.results
    )


def test_verify_reproducible_build_rejects_multiple_source_archives(tmp_path, monkeypatch):
    """Regression: two source archives are ambiguous even if the sdist pair matches."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=True)
    _write_tar_gz(
        artifacts / "apache-burr-0.42.0-incubating-src.tar.gz",
        "other-root",
        {"README.md": b"other source"},
    )

    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _unexpected_build)
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is False
    assert any(
        result.status == verify.FAIL and "exactly one source archive" in result.details
        for result in summary.results
    )


@pytest.mark.parametrize(
    "first_name,second_name,copy_first",
    [
        (
            "apache-burr-0.41.0-incubating-sdist.tar.gz",
            "apache-burr-0.42.0-incubating-sdist.tar.gz",
            False,
        ),
        ("apache_burr-0.41.0.tar.gz", "apache_burr-0.42.0.tar.gz", False),
        ("apache-burr-0.41.0-incubating-sdist.tar.gz", "apache_burr-0.41.0.tar.gz", True),
    ],
)
def test_verify_reproducible_build_rejects_multiple_fallback_sdists(
    tmp_path, monkeypatch, first_name, second_name, copy_first
):
    """Regression: without a source archive, two sdist fallbacks are ambiguous."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=False, sdist_name=first_name)
    if copy_first:
        shutil.copy2(artifacts / first_name, artifacts / second_name)
    else:
        _write_tar_gz(artifacts / second_name, "other-root", {"README.md": b"other sdist"})

    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _unexpected_build)
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is False
    assert any(
        result.status == verify.FAIL and "exactly one source archive or sdist" in result.details
        for result in summary.results
    )


def test_verify_reproducible_build_accepts_single_fallback_sdist(tmp_path, monkeypatch):
    """Compatibility: a single sdist remains a valid fallback rebuild source."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=False)
    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _stub_copy_build(rebuilt))
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is True
    assert any(
        result.name == "Rebuilt sdist checksum" and result.status == verify.PASS
        for result in summary.results
    )


def test_verify_reproducible_build_accepts_normal_source_and_sdist(tmp_path, monkeypatch):
    """Compatibility: the normal one-source/one-sdist/one-wheel set still passes."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=True)
    wheel = artifacts / "apache_burr-0.41.0-py3-none-any.whl"
    _write_wheel(
        wheel,
        {
            "apache_burr-0.41.0.dist-info/METADATA": b"Metadata-Version: 2.4\nName: apache-burr\n",
            "apache_burr-0.41.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
        },
    )
    shutil.copy2(wheel, rebuilt / wheel.name)

    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _stub_copy_build(rebuilt))
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is True
    assert {result.status for result in summary.results} == {verify.PASS}


def test_verify_reproducible_build_rejects_multiple_release_wheels_before_build(
    tmp_path, monkeypatch
):
    """Regression: two recognized release wheels are ambiguous input, rejected before rebuild."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=True)
    for version in ("0.41.0", "0.42.0"):
        wheel = artifacts / f"apache_burr-{version}-py3-none-any.whl"
        _write_wheel(
            wheel,
            {
                f"apache_burr-{version}.dist-info/METADATA": b"Metadata-Version: 2.4\n",
                f"apache_burr-{version}.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
            },
        )
        shutil.copy2(wheel, rebuilt / wheel.name)

    monkeypatch.setattr(verify, "_build_reproducible_artifacts", _unexpected_build)
    monkeypatch.setattr(verify.shutil, "which", lambda _: "/usr/bin/flit")
    summary = verify.VerificationSummary()

    assert verify.verify_reproducible_build(str(artifacts), summary) is False
    assert summary.ok is False
    assert any(
        result.name == "Release wheel"
        and result.status == verify.FAIL
        and "expected at most one release wheel, found 2" in result.details
        for result in summary.results
    )


@pytest.mark.parametrize("kind", ["count", "missing_name", "content"])
def test_compare_rebuilt_artifacts_wheel_mismatch(tmp_path, kind):
    """Coverage replacement: single-wheel count, basename and content mismatches still fail."""
    artifacts, _, rebuilt, _ = _sdist_fixture(tmp_path, with_source=False)
    wheel = artifacts / "apache_burr-0.41.0-py3-none-any.whl"
    content = {
        "apache_burr-0.41.0.dist-info/METADATA": b"Metadata-Version: 2.4\n",
        "apache_burr-0.41.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
    }
    _write_wheel(wheel, content)
    if kind == "missing_name":
        other = rebuilt / "apache_burr-0.42.0-py3-none-any.whl"
    else:
        other = rebuilt / wheel.name
    if kind != "count":
        payload = dict(content)
        if kind == "content":
            payload["apache_burr-0.41.0.dist-info/METADATA"] = b"Metadata-Version: 2.5\n"
        _write_wheel(other, payload)

    summary = verify.VerificationSummary()
    assert (
        verify._compare_rebuilt_artifacts(
            str(artifacts), str(rebuilt), verify._release_artifact_map(str(artifacts)), summary
        )
        is False
    )
    assert summary.ok is False
    assert any(
        result.status == verify.FAIL
        and (
            "expected 1 wheel(s)" in result.details
            or "matching rebuilt wheel not found" in result.details
            or "file(s) differ" in result.details
        )
        for result in summary.results
    )
