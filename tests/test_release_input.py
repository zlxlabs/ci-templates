"""TDD contract for the multi-image release declaration normalizer."""
import hashlib
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "normalize_release.py"


def run_normalizer(
    tmp_path, images, probes=None, files=None, repo_root=None, files_tar_out=None,
    build_args_dir=None,
):
    manifest = tmp_path / "release.manifest"
    builds = tmp_path / "builds.manifest"
    cmd = [
        sys.executable,
        str(SCRIPT),
        "--images-json",
        json.dumps(images),
        "--manifest-out",
        str(manifest),
        "--builds-out",
        str(builds),
    ]
    if probes is None:
        probes = [{"url": "http://localhost/health", "expect_status": 200}]
    cmd += ["--probes-json", json.dumps(probes)]
    if files is not None:
        cmd += ["--files-json", json.dumps(files)]
    if repo_root is not None:
        cmd += ["--repo-root", str(repo_root)]
    if files_tar_out is not None:
        cmd += ["--files-tar-out", str(files_tar_out)]
    if build_args_dir is not None:
        cmd += ["--build-args-dir", str(build_args_dir)]
    return subprocess.run(cmd, capture_output=True, text=True), manifest, builds


def valid_images():
    return [
        {"image_name": "frontend", "build_context": ".", "dockerfile": "Dockerfile"},
        {"image_name": "backend", "build_context": "services/api", "dockerfile": "Dockerfile"},
    ]


def test_normalizes_images_and_multiple_probes(tmp_path):
    probes = [
        {"url": "http://127.0.0.1:8080/", "expect_status": 200},
        {"url": "http://127.0.0.1:8000/healthz", "expect_status": 204},
    ]
    result, manifest, builds = run_normalizer(tmp_path, valid_images(), probes)
    assert result.returncode == 0, result.stderr
    assert "image\tfrontend\tfrontend" in manifest.read_text()
    assert "image\tbackend\tbackend" in manifest.read_text()
    assert "probe\thttp://127.0.0.1:8000/healthz\t204" in manifest.read_text()
    assert builds.read_text().count("build\t") == 2


def test_rejects_unknown_fields_and_duplicate_names(tmp_path):
    unknown = [{"image_name": "a", "build_context": ".", "dockerfile": "Dockerfile", "run": "x"}]
    result, _, _ = run_normalizer(tmp_path, unknown)
    assert result.returncode != 0
    assert "unknown" in result.stderr.lower()
    duplicate = [
        {"image_name": "a", "build_context": ".", "dockerfile": "Dockerfile"},
        {"image_name": "a", "build_context": "other", "dockerfile": "Dockerfile"},
    ]
    result, _, _ = run_normalizer(tmp_path, duplicate)
    assert result.returncode != 0
    assert "unique" in result.stderr.lower()


def test_rejects_control_chars_and_dangerous_paths(tmp_path):
    bad = [
        {"image_name": "bad\nname", "build_context": ".", "dockerfile": "Dockerfile"},
        {"image_name": "ok", "build_context": "../../etc", "dockerfile": "Dockerfile"},
        {"image_name": "ok2", "build_context": ".", "dockerfile": "/tmp/Dockerfile"},
    ]
    for item in bad:
        result, _, _ = run_normalizer(tmp_path, [item])
        assert result.returncode != 0, item


def test_build_alias_deduplicates_build_and_requires_same_source(tmp_path):
    images = [
        {"image_name": "worker", "build_alias": "worker", "build_context": ".", "dockerfile": "Dockerfile"},
        {"image_name": "worker-cron", "build_alias": "worker", "build_context": ".", "dockerfile": "Dockerfile"},
    ]
    result, _, builds = run_normalizer(tmp_path, images)
    assert result.returncode == 0, result.stderr
    assert builds.read_text().count("build\t") == 1
    assert "worker-cron" in builds.read_text()
    conflicting = [
        {"image_name": "a", "build_alias": "same", "build_context": ".", "dockerfile": "Dockerfile"},
        {"image_name": "b", "build_alias": "same", "build_context": "sub", "dockerfile": "Dockerfile"},
    ]
    result, _, _ = run_normalizer(tmp_path, conflicting)
    assert result.returncode != 0
    assert "build_alias" in result.stderr


def test_build_args_are_sorted_and_written_only_for_the_canonical_image(tmp_path):
    frontend, backend = valid_images()
    args = {"Z_EMPTY": "", "NEXT_PUBLIC_API_KEY": "public", "_LIMIT": "x" * 2048}
    frontend.update(build_alias="shared", build_args=args)
    alias = dict(frontend, image_name="frontend-alias", build_args=dict(reversed(args.items())))
    images = [frontend, alias, backend]

    result, manifest, builds = run_normalizer(
        tmp_path, [{key: value for key, value in image.items() if key != "build_args"} for image in images]
    )
    assert result.returncode == 0, result.stderr
    before = manifest.read_bytes(), builds.read_bytes()
    assert not list(tmp_path.rglob("*.args"))

    directory = tmp_path / "args"
    result, manifest, builds = run_normalizer(tmp_path, images, build_args_dir=directory)
    assert result.returncode == 0, result.stderr
    assert (manifest.read_bytes(), builds.read_bytes()) == before
    assert list(directory.iterdir()) == [directory / "frontend.args"]
    assert (directory / "frontend.args").read_bytes() == (
        b"NEXT_PUBLIC_API_KEY=public\nZ_EMPTY=\n_LIMIT=" + b"x" * 2048 + b"\n"
    )


@pytest.mark.parametrize(
    "args, error",
    [
        (None, "must be an object"),
        ([], "must be an object"),
        ({"1ARG": "x"}, "invalid key name"),
        ({"ARG\n": "x"}, "invalid key name"),
        ({"GIT_SHA": "x"}, "is reserved"),
        *[({key: "x"}, "looks sensitive") for key in (
            "NPM_TOKEN", "Db_Password", "APP_PASSWD", "my_secret", "PRIVATE_KEY", "API_KEY",
            "next_public_token",
        )],
        *[({"ARG": value}, "must be a string of at most 2048 characters")
          for value in (42, "x\ny", "x\x7f", "x" * 2049)],
    ],
)
def test_invalid_build_args_are_rejected_even_without_an_output_dir(tmp_path, args, error):
    images = valid_images()
    images[0]["build_args"] = args
    result, manifest, builds = run_normalizer(tmp_path, images)
    assert result.returncode == 2
    assert "invalid-release-build-args: image 0.build_args" in result.stderr
    assert error in result.stderr
    assert not manifest.exists() and not builds.exists()


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_rejects_unicode_controls_and_line_separators_in_build_args(tmp_path, separator):
    images = valid_images()
    images[0]["build_args"] = {"ARG": f"before{separator}after"}
    args_dir = tmp_path / "args"
    result, manifest, builds = run_normalizer(tmp_path, images, build_args_dir=args_dir)
    assert result.returncode == 2
    assert "invalid-release-build-args: image 0.build_args.ARG" in result.stderr
    assert not manifest.exists() and not builds.exists() and not args_dir.exists()


def test_nonempty_build_args_require_an_output_dir(tmp_path):
    images = valid_images()
    images[1]["build_args"] = {"ARG": ""}
    result, manifest, builds = run_normalizer(tmp_path, images)
    assert result.returncode == 2
    assert "invalid-release-build-args: --build-args-dir is required" in result.stderr
    assert not manifest.exists() and not builds.exists()


def test_build_alias_requires_identical_build_args_and_treats_empty_as_omitted(tmp_path):
    frontend = valid_images()[0]
    images = [frontend, dict(frontend, image_name="frontend-alias", build_alias="frontend")]
    result, manifest, builds = run_normalizer(tmp_path, images)
    assert result.returncode == 0, result.stderr
    before = manifest.read_bytes(), builds.read_bytes()

    directory = tmp_path / "args"
    images[1]["build_args"] = {}
    result, manifest, builds = run_normalizer(tmp_path, images, build_args_dir=directory)
    assert result.returncode == 0, result.stderr
    assert (manifest.read_bytes(), builds.read_bytes()) == before
    assert not directory.exists()

    images[1]["build_args"] = {"ARG": "value"}
    result, _, _ = run_normalizer(tmp_path, images, build_args_dir=directory)
    assert result.returncode == 2
    assert "invalid-release-build-args: build_alias 'frontend' has different build_args" in result.stderr
    assert not directory.exists()


def test_rejects_probe_injection_and_bad_status(tmp_path):
    result, _, _ = run_normalizer(
        tmp_path,
        valid_images(),
        [{"url": "http://localhost/health;touch /tmp/pwn", "expect_status": 200}],
    )
    assert result.returncode != 0


def test_release_requires_at_least_one_probe(tmp_path):
    result, _, _ = run_normalizer(tmp_path, valid_images(), [])
    assert result.returncode != 0
    assert "probe" in result.stderr.lower()
    result, _, _ = run_normalizer(
        tmp_path, valid_images(), [{"url": "http://localhost/health", "expect_status": 999}]
    )
    assert result.returncode != 0


def test_image_name_follows_docker_path_component_syntax(tmp_path):
    # P2-3 (codex review round 3): the old regex `^[a-z0-9][a-z0-9._-]{0,127}$`
    # allows any character from the class anywhere after the first, which lets
    # separators repeat or land at the very end -- names docker itself will
    # never accept as a repository path component (a trailing/leading
    # separator or a doubled `.` is not a valid path-component per Docker's
    # distribution reference grammar). Those invalid names slipped through
    # normalize_release.py's supposedly fail-fast validation and only blew up
    # much later, as an opaque "invalid reference format" from `docker build`/
    # `docker tag`. image_name (and build_alias, which reuses the same regex)
    # must be validated against the real path-component grammar:
    # alpha-numeric [separator alpha-numeric]*, separator = . | _ | __ | -+.
    for bad_name in ("frontend-", "-frontend", "frontend.", ".frontend", "foo..bar", "Frontend"):
        result, _, _ = run_normalizer(
            tmp_path, [{"image_name": bad_name, "build_context": ".", "dockerfile": "Dockerfile"}]
        )
        assert result.returncode != 0, f"{bad_name!r} must be rejected: {result.stderr}"
        assert "image_name" in result.stderr, result.stderr

    for good_name in ("front-end", "foo.bar", "foo_bar", "frontend", "a", "foo__bar"):
        result, _, _ = run_normalizer(
            tmp_path, [{"image_name": good_name, "build_context": ".", "dockerfile": "Dockerfile"}]
        )
        assert result.returncode == 0, f"{good_name!r} must be accepted: {result.stderr}"


def test_image_name_length_matches_remote_128_char_limit(tmp_path):
    # P2-A (codex review round 5): the remote load_manifest() in
    # release_deploy.sh validates image names against
    # `^[a-z0-9][a-z0-9._-]{0,127}$` -- a first char plus up to 127 more, 128
    # characters total. normalize_release.py's IMAGE_RE had no length limit at
    # all, so the build lane would accept, build, and push an image name over
    # 128 chars, only for the remote deploy script to reject it once the
    # deploy step ran -- burning a full CI cycle before the build/deploy
    # length mismatch surfaced. build_alias is not subject to this remote
    # grammar (it never appears in the manifest scp'd to the host -- it is a
    # purely local grouping key in d3-release.builds, which stays on the
    # runner), so it deliberately gets no length cap here.
    for good_len in (127, 128):
        name = "a" * good_len
        result, _, _ = run_normalizer(
            tmp_path, [{"image_name": name, "build_context": ".", "dockerfile": "Dockerfile"}]
        )
        assert result.returncode == 0, f"{good_len}-char name must be accepted: {result.stderr}"

    for bad_len in (129, 200):
        name = "a" * bad_len
        result, _, _ = run_normalizer(
            tmp_path, [{"image_name": name, "build_context": ".", "dockerfile": "Dockerfile"}]
        )
        assert result.returncode != 0, f"{bad_len}-char name must be rejected"
        assert "image_name" in result.stderr, result.stderr


def test_empty_file_list_preserves_legacy_output_bytes_and_writes_no_tar(tmp_path):
    probes = [{"url": "http://localhost/health", "expect_status": 200}]
    legacy_dir = tmp_path / "legacy"
    empty_dir = tmp_path / "empty"
    legacy_dir.mkdir()
    empty_dir.mkdir()
    legacy, legacy_manifest, legacy_builds = run_normalizer(legacy_dir, valid_images(), probes)
    empty, empty_manifest, empty_builds = run_normalizer(
        empty_dir, valid_images(), probes, files=[]
    )
    assert legacy.returncode == 0, legacy.stderr
    assert empty.returncode == 0, empty.stderr

    expected_manifest = (
        b"D3_RELEASE_MANIFEST=1\n"
        b"image\tfrontend\tfrontend\n"
        b"image\tbackend\tbackend\n"
        b"probe\thttp://localhost/health\t200\n"
    )
    expected_builds = (
        b"D3_RELEASE_BUILDS=1\n"
        b"build\tfrontend\t.\tDockerfile\tfrontend\tfrontend\n"
        b"build\tbackend\tservices/api\tDockerfile\tbackend\tbackend\n"
    )
    assert legacy_manifest.read_bytes() == expected_manifest
    assert empty_manifest.read_bytes() == expected_manifest
    assert legacy_builds.read_bytes() == expected_builds
    assert empty_builds.read_bytes() == expected_builds
    assert not list(tmp_path.rglob("*.tar"))


def test_files_json_rejects_bad_shapes_and_duplicates(tmp_path):
    for invalid in ("not-an-array", ["docker-compose.yml", 7], ["docker-compose.yml", "docker-compose.yml"]):
        result, _, _ = run_normalizer(
            tmp_path, valid_images(), files=invalid, repo_root=tmp_path,
            files_tar_out=tmp_path / "files.tar",
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "release input invalid:" in result.stderr


def test_nonempty_files_require_root_and_tar_output(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services: {}\n")
    compose.chmod(0o644)
    missing_root, _, _ = run_normalizer(
        tmp_path, valid_images(), files=["docker-compose.yml"],
        files_tar_out=tmp_path / "files.tar",
    )
    missing_tar, _, _ = run_normalizer(
        tmp_path, valid_images(), files=["docker-compose.yml"], repo_root=tmp_path,
    )
    for result in (missing_root, missing_tar):
        assert result.returncode == 2, result.stdout + result.stderr
        assert "release input invalid:" in result.stderr


def test_files_reject_unsafe_paths_and_denylisted_names(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    existing = (
        ".env", "x.env", "ops.env", ".d3-release.env",
        "docker-compose.override.yml", "docker-compose.override.yaml",
        "compose.override.yml", "compose.override.yaml",
        ".git/config", "nested/.deploy-state/file", "nested/.git/config",
    )
    for name in existing:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("sensitive\n")
    cases = (
        "../secret", "/etc/passwd", *existing,
    )
    for declared in cases:
        result, _, _ = run_normalizer(
            tmp_path, valid_images(), files=["docker-compose.yml", declared],
            repo_root=tmp_path, files_tar_out=tmp_path / "files.tar",
        )
        assert result.returncode == 2, f"{declared}: {result.stdout}{result.stderr}"
        assert "release input invalid:" in result.stderr


def test_files_reject_nested_compose_even_with_root_compose(tmp_path):
    root_compose = tmp_path / "docker-compose.yml"
    nested_compose = tmp_path / "deploy" / "docker-compose.yml"
    root_compose.write_text("services: {}\n")
    nested_compose.parent.mkdir()
    nested_compose.write_text("services: {}\n")

    result, _, _ = run_normalizer(
        tmp_path,
        valid_images(),
        files=["docker-compose.yml", "deploy/docker-compose.yml"],
        repo_root=tmp_path,
        files_tar_out=tmp_path / "files.tar",
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "must be at repository root" in result.stderr
    assert "deploy/docker-compose.yml" in result.stderr


def test_files_allow_root_compose_with_nested_config(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "docker-compose.yml").chmod(0o644)
    (tmp_path / "nginx").mkdir()
    (tmp_path / "nginx" / "nginx.conf").write_text("worker_processes 1;\n")
    (tmp_path / "nginx" / "nginx.conf").chmod(0o644)

    result, _, _ = run_normalizer(
        tmp_path,
        valid_images(),
        files=["docker-compose.yml", "nginx/nginx.conf"],
        repo_root=tmp_path,
        files_tar_out=tmp_path / "files.tar",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_nonempty_files_require_exactly_one_compose_file(tmp_path):
    (tmp_path / "nginx.conf").write_text("worker_processes 1;\n")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    for declared in (["nginx.conf"], ["docker-compose.yml", "compose.yaml"]):
        result, _, _ = run_normalizer(
            tmp_path, valid_images(), files=declared, repo_root=tmp_path,
            files_tar_out=tmp_path / "files.tar",
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "compose" in result.stderr.lower()


def test_files_reject_missing_directories_and_symlinks(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "nginx.conf").write_text("worker_processes 1;\n")
    (tmp_path / "link.conf").symlink_to(tmp_path / "dir" / "nginx.conf")
    (tmp_path / "linked-dir").symlink_to(tmp_path / "dir", target_is_directory=True)
    cases = (
        ["docker-compose.yml", "missing.conf"],
        ["docker-compose.yml", "dir"],
        ["docker-compose.yml", "link.conf"],
        ["docker-compose.yml", "linked-dir/nginx.conf"],
    )
    for declared in cases:
        result, _, _ = run_normalizer(
            tmp_path, valid_images(), files=declared, repo_root=tmp_path,
            files_tar_out=tmp_path / "files.tar",
        )
        assert result.returncode == 2, f"{declared}: {result.stdout}{result.stderr}"
        assert "release input invalid:" in result.stderr


def test_files_reject_size_and_count_limits(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services: {}\n")
    compose.chmod(0o644)
    large = tmp_path / "large.bin"
    large.write_bytes(b"x" * (1024 * 1024 + 1))
    large.chmod(0o644)
    for name in ("a.bin", "b.bin", "c.bin", "d.bin"):
        chunk = tmp_path / name
        chunk.write_bytes(name.encode() * (1024 * 1024 // len(name)))
        chunk.chmod(0o644)
    for declared in (
        ["docker-compose.yml", "large.bin"],
        ["docker-compose.yml", "a.bin", "b.bin", "c.bin", "d.bin"],
        ["docker-compose.yml"] + [f"file-{index}.conf" for index in range(32)],
    ):
        result, _, _ = run_normalizer(
            tmp_path, valid_images(), files=declared, repo_root=tmp_path,
            files_tar_out=tmp_path / "files.tar",
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "release input invalid:" in result.stderr


def test_files_manifest_tar_contents_and_bytes_are_reproducible(tmp_path):
    root = tmp_path / "checkout"
    (root / "bin").mkdir(parents=True)
    compose = b"services:\n  app:\n    image: example/app\n"
    config = b"worker_processes 1;\n"
    entrypoint = b"#!/bin/sh\nexec app \"$@\"\n"
    specs = (
        ("docker-compose.yml", compose, 0o644),
        ("nginx.conf", config, 0o644),
        ("bin/entrypoint.sh", entrypoint, 0o755),
    )
    for relpath, content, mode in specs:
        target = root / relpath
        target.write_bytes(content)
        target.chmod(mode)
    declared = [relpath for relpath, _, _ in specs]
    runs = []
    for name in ("first", "second"):
        out = tmp_path / name
        result, manifest, _ = run_normalizer(
            out, valid_images(), files=declared, repo_root=root,
            files_tar_out=out / "files.tar",
        )
        assert result.returncode == 0, result.stderr
        expected = (
            b"D3_RELEASE_MANIFEST=1\n"
            b"image\tfrontend\tfrontend\n"
            b"image\tbackend\tbackend\n"
            b"probe\thttp://localhost/health\t200\n"
            + "".join(
                f"file\t{relpath}\t{hashlib.sha256(content).hexdigest()}\t{mode:04o}\n"
                for relpath, content, mode in specs
            ).encode()
        )
        assert manifest.read_bytes() == expected
        tar_path = out / "files.tar"
        raw_tar = tar_path.read_bytes()
        assert raw_tar[257:262] == b"ustar"
        with tarfile.open(tar_path, "r:") as archive:
            members = archive.getmembers()
            assert [member.name for member in members] == declared
            for member, (_, content, mode) in zip(members, specs):
                assert member.uid == 0 and member.gid == 0
                assert member.uname == "" and member.gname == ""
                assert member.mtime == 0 and member.mode == mode
                assert archive.extractfile(member).read() == content
        runs.append((manifest.read_bytes(), (out / "files.tar").read_bytes()))
    assert runs[0] == runs[1]


@pytest.mark.parametrize("bad_mode", [0o600, 0o700, 0o666, 0o664, 0o775])
def test_files_reject_unsupported_modes(tmp_path, bad_mode):
    root = tmp_path / "checkout"
    root.mkdir()
    compose = root / "docker-compose.yml"
    compose.write_text("services: {}\n")
    compose.chmod(0o644)
    script = root / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(bad_mode)
    result, manifest, _ = run_normalizer(
        tmp_path, valid_images(), files=["docker-compose.yml", "run.sh"],
        repo_root=root, files_tar_out=tmp_path / "files.tar",
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "release input invalid:" in result.stderr
    assert "mode" in result.stderr.lower()
    assert not manifest.exists()


def test_probe_url_nfkc_urlsplit_valueerror_becomes_validation_error(tmp_path):
    # A probe URL containing a fullwidth solidus (U+FF0F) survives the
    # FORBIDDEN_URL_RE character check (it is not one of the forbidden ASCII
    # shell metacharacters) but makes urlsplit() raise a bare ValueError
    # during its internal NFKC-normalization safety check on the netloc. That
    # ValueError is not a ValidationError, so main()'s
    # `except (json.JSONDecodeError, ValidationError, OSError)` does not catch
    # it: it must not propagate as an uncaught Python traceback (rc=1,
    # unstructured output) -- it must be surfaced through this file's uniform
    # "release input invalid: ..." ValidationError format (rc=2), exactly like
    # every other rejected probe URL.
    result, _, _ = run_normalizer(
        tmp_path,
        valid_images(),
        [{"url": "http://example.com／foo", "expect_status": 200}],
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "release input invalid" in result.stderr
    assert "Traceback" not in result.stderr
    assert "probe 0.url" in result.stderr
