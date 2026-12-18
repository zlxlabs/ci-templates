import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "scripts" / "release_files.sh"


def test_managed_nested_compose_project_directory_and_empty_rejected(tmp_path):
    deploy = tmp_path / "project with spaces"
    deploy.mkdir()
    (deploy / "compose.override.yml").write_text("services: {}\n")
    script = '''source "$1"
release_files_init
DEPLOY_DIR="$2"
FILE_PATHS=(deploy/docker-compose.yml)
args=(compose)
compose_with_managed_file args || exit $?
printf '%s\\0' "${args[@]}"
'''
    def invoke(directory):
        return subprocess.run(["bash", "-c", script, "bash", str(LIB), directory], capture_output=True)

    result = invoke(str(deploy))
    assert result.returncode == 0, result.stderr
    assert result.stdout.split(b"\0") == [b"compose", b"--project-directory", str(deploy).encode(),
                                          b"-f", b"deploy/docker-compose.yml", b"-f",
                                          b"compose.override.yml", b""]
    empty = invoke("")
    assert empty.returncode != 0
    assert empty.stdout == b""
