"""Порядок обновления карты. Docker подменён сценарием, который пишет файлы вместо OSRM."""

import hashlib
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "prepare_osrm.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$LOG"
live() { cat "$DATA/foot/region.osrm" "$DATA/car/region.osrm" 2>/dev/null | tr '\\n' ' '; }
case "$1" in
  run)
    # Что видит работающий OSRM, пока строится новый граф.
    echo "live: $(live)" >> "$LOG"
    [[ "$*" == *"$FAIL_ON"* ]] && [ -n "$FAIL_ON" ] && exit 1
    dir="${4%:/data}"
    [[ "$*" == *osrm-extract* ]] && echo new > "$dir/region.osrm"
    ;;
  ps) echo "$RUNNING" ;;
  # Чужой OSRM работает с другим каталогом.
  inspect) [ "${@: -1}" = other ] && echo /elsewhere/osrm-data || echo "$DATA" ;;
  restart) echo "live: $(live)" >> "$LOG" ;;
esac
exit 0
"""


@pytest.fixture
def project(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts")
    data = tmp_path / "osrm-data"
    data.mkdir()
    (data / "region.osm.pbf").write_text("map")
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return tmp_path


def old_graphs(project: Path) -> None:
    for profile in ("foot", "car"):
        (project / "osrm-data" / profile).mkdir()
        (project / "osrm-data" / profile / "region.osrm").write_text("old\n")


def run(project: Path, *args: str, running: str = "", fail_on: str = "", url: str = "file:///nowhere"):
    log = project / "log"
    env = {
        "PATH": f"{project / 'bin'}:{os.environ['PATH']}",
        "LOG": str(log),
        "DATA": str(project / "osrm-data"),
        "RUNNING": running,
        "FAIL_ON": fail_on,
        "REGION_URL": url,
    }
    script = project / "scripts" / SCRIPT.name
    return subprocess.run(["bash", script, *args], env=env, capture_output=True, text=True)


def prepare(project: Path, running: str = "", fail_on: str = "") -> tuple[int, list[str]]:
    result = run(project, running=running, fail_on=fail_on)
    return result.returncode, (project / "log").read_text().splitlines()


def graphs(project: Path) -> list[str]:
    return [(project / "osrm-data" / p / "region.osrm").read_text().strip() for p in ("foot", "car")]


def test_running_osrm_keeps_its_files_until_both_graphs_are_ready(project):
    old_graphs(project)
    code, log = prepare(project, running="osrm1 other osrm2")
    assert code == 0
    seen = [line for line in log if line.startswith("live:")]
    assert seen == ["live: old old "] * 6 + ["live: new new "]
    assert "restart osrm1 osrm2" in log
    assert graphs(project) == ["new", "new"]
    assert sorted(p.name for p in (project / "osrm-data").iterdir()) == ["car", "foot", "region.osm.pbf"]


def test_graphs_carry_one_version(project):
    code, log = prepare(project)
    assert code == 0
    extract = [line.split() for line in log if "osrm-extract" in line]
    versions = {words[words.index("-d") + 1] for words in extract}
    assert len(extract) == 2
    assert len(versions) == 1
    assert not any(line.startswith("restart") for line in log)


def test_failed_build_leaves_old_graphs(project):
    old_graphs(project)
    code, log = prepare(project, running="osrm1", fail_on="/opt/car.lua")
    assert code != 0
    assert graphs(project) == ["old", "old"]
    assert not any(line.startswith("restart") for line in log)


def test_interrupted_swap_is_recovered(project):
    old_graphs(project)
    data = project / "osrm-data"
    (data / "previous").mkdir()
    (data / "car").rename(data / "previous" / "car")
    code, _ = prepare(project, fail_on="osrm-extract")
    assert code != 0
    assert graphs(project) == ["old", "old"]


def block(kind: bytes, body: bytes) -> bytes:
    """Блок карты: длина заголовка, заголовок с видом и размером содержимого, содержимое."""
    header = b"\x0a" + bytes([len(kind)]) + kind + b"\x18" + bytes([len(body) & 0x7F | 0x80, len(body) >> 7])
    return len(header).to_bytes(4, "big") + header + body


FRESH_MAP = block(b"OSMHeader", b"h" * 200) + block(b"OSMData", b"d" * 5000) + block(b"OSMData", b"e" * 300)


def test_plain_run_says_that_the_map_is_old(project):
    pbf = project / "osrm-data" / "region.osm.pbf"
    os.utime(pbf, (1764331200, 1764331200))  # 28.11.2025
    result = run(project)
    assert result.returncode == 0
    assert pbf.read_text() == "map"
    assert "make osrm-update" in result.stdout
    assert "28.11.2025" in result.stdout.splitlines()[-1]


def test_update_downloads_a_fresh_map(project):
    source = project / "fresh.osm.pbf"
    source.write_bytes(FRESH_MAP)
    result = run(project, "--update", url=source.as_uri())
    assert result.returncode == 0, result.stderr
    assert (project / "osrm-data" / "region.osm.pbf").read_bytes() == FRESH_MAP
    assert graphs(project) == ["new", "new"]


@pytest.mark.parametrize("content", [None, "<html>maintenance</html>"])
def test_failed_download_keeps_the_map_and_graphs(project, content):
    old_graphs(project)
    source = project / "fresh.osm.pbf"
    if content is not None:
        source.write_text(content)
    result = run(project, "--update", url=source.as_uri())
    assert result.returncode != 0
    assert graphs(project) == ["old", "old"]
    data = project / "osrm-data"
    assert (data / "region.osm.pbf").read_text() == "map"
    assert sorted(p.name for p in data.iterdir()) == ["car", "foot", "region.osm.pbf"]


@pytest.fixture
def site() -> Iterator[tuple[str, dict[str, bytes | str]]]:
    """Сайт с картами: путь — содержимое или адрес, куда он перенаправляет. Размер файла сервер не
    называет, поэтому обрыв для curl выглядит как обычный конец."""
    pages: dict[str, bytes | str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            page = pages.get(self.path)
            self.send_response(404 if page is None else 302 if isinstance(page, str) else 200)
            if isinstance(page, str):
                self.send_header("Location", page)
            self.end_headers()
            if isinstance(page, bytes):
                self.wfile.write(page)

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", pages
    server.shutdown()
    server.server_close()


def checksum(content: bytes) -> bytes:
    return f"{hashlib.md5(content).hexdigest()}  map.osm.pbf\n".encode()


@pytest.mark.parametrize("size", [100, 230, 3000, len(FRESH_MAP) - 1])
@pytest.mark.parametrize("with_checksum", [True, False])
def test_cut_off_download_keeps_the_map_and_graphs(project, site, size, with_checksum):
    old_graphs(project)
    address, pages = site
    pages["/map.osm.pbf"] = FRESH_MAP[:size]
    if with_checksum:
        pages["/map.osm.pbf.md5"] = checksum(FRESH_MAP)
    result = run(project, "--update", url=f"{address}/map.osm.pbf")
    assert result.returncode != 0
    assert "не целиком" in result.stderr
    assert graphs(project) == ["old", "old"]
    data = project / "osrm-data"
    assert (data / "region.osm.pbf").read_text() == "map"
    assert sorted(p.name for p in data.iterdir()) == ["car", "foot", "region.osm.pbf"]


# Суммы нет вовсе либо вместо неё страница с кодом 200.
@pytest.mark.parametrize("answer", [None, b"<html>no such file, sorry, try again later</html>"])
def test_map_without_checksum_is_accepted(project, site, answer):
    address, pages = site
    pages["/map.osm.pbf"] = FRESH_MAP
    if answer is not None:
        pages["/map.osm.pbf.md5"] = answer
    result = run(project, "--update", url=f"{address}/map.osm.pbf")
    assert result.returncode == 0, result.stderr
    assert (project / "osrm-data" / "region.osm.pbf").read_bytes() == FRESH_MAP


def test_checksum_belongs_to_the_dated_map(project, site):
    """Пока карта скачивалась, latest стал указывать на следующую выгрузку."""
    address, pages = site
    pages["/latest.osm.pbf"] = "/261225.osm.pbf"
    pages["/latest.osm.pbf.md5"] = checksum(b"next map")
    pages["/261225.osm.pbf"] = FRESH_MAP
    pages["/261225.osm.pbf.md5"] = checksum(FRESH_MAP)
    result = run(project, "--update", url=f"{address}/latest.osm.pbf")
    assert result.returncode == 0, result.stderr
    assert "проверяется сам файл" not in result.stdout


def test_unknown_argument_is_refused(project):
    assert run(project, "--updat").returncode == 2
    assert not (project / "log").exists()
