"""`demo/gif_to_mp4.py`, the GIF-to-MP4 converter, with a scripted ffmpeg that records its argv.

``main()`` runs in process with ffmpeg faked on an isolated PATH: the fake
logs its argv and creates the output file, so no encoder is needed. Covered:
the usage text (no arguments, ``-h``, ``--help``: exit 2), a missing ffmpeg,
a missing input, an input that is not a ``.gif``, identical input and output
paths, a non-numeric MP4_FPS, the default ``.mp4`` path beside the GIF, an
explicit output, the compatibility flags in the ffmpeg argv, MP4_FPS, and an
ffmpeg or size failure ending the run with its status.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._demo_scripts import DEMO_DIR, isolated_path, load_demo_script, write_program

lib = load_demo_script("lib_demo")
converter = load_demo_script("gif_to_mp4")

FAKE_FFMPEG = """
import os, sys
with open(os.environ["FFMPEG_LOG"], "a", encoding="utf-8") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FFMPEG_STATUS"):
    sys.exit(int(os.environ["FFMPEG_STATUS"]))
open(sys.argv[-1], "w").close()
"""


@pytest.fixture
def gif(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fakes = tmp_path / "fakes"
    write_program(fakes / "ffmpeg", FAKE_FFMPEG)
    monkeypatch.setenv("PATH", isolated_path(fakes, tmp_path / "tools"))
    monkeypatch.setenv("FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    monkeypatch.delenv("MP4_FPS", raising=False)
    clip = tmp_path / "work" / "clip.gif"
    clip.parent.mkdir()
    clip.write_bytes(b"GIF89a")
    return clip


def convert(capfd: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    status = converter.main(list(argv))
    captured = capfd.readouterr()
    return status, captured.out + captured.err


def ffmpeg_calls(gif: Path) -> list[str]:
    log = gif.parent.parent / "ffmpeg.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.mark.parametrize("argv", [[], ["-h"], ["--help"]])
def test_the_usage_text_exits_2(
    argv: list[str], gif: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    status, output = convert(capfd, *argv)
    assert status == 2
    assert "Usage:" in output
    assert "python3 demo/gif_to_mp4.py <input.gif> [output.mp4]" in output
    assert ffmpeg_calls(gif) == []


def test_the_usage_text_is_the_docstring_when_run_without_arguments(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(converter.sys, "argv", ["gif_to_mp4.py"])
    assert converter.main() == 2
    assert capfd.readouterr().out.startswith("Convert a demo GIF to an MP4")


def test_a_missing_ffmpeg_fails_with_install_guidance(
    gif: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", isolated_path(tmp_path / "none", tmp_path / "tools"))
    status, output = convert(capfd, str(gif))
    assert status == 1
    assert "error: ffmpeg is not installed." in output
    assert "brew install ffmpeg" in output


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["{dir}/nope.gif"], "error: input GIF not found: {dir}/nope.gif"),
        (["{dir}/clip.mov"], "error: input must be a .gif file, got: {dir}/clip.mov"),
        (
            ["{dir}/clip.gif", "{dir}/clip.gif"],
            "error: input and output are the same path: {dir}/clip.gif",
        ),
    ],
)
def test_bad_paths_are_refused_before_ffmpeg(
    arguments: list[str], message: str, gif: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    (gif.parent / "clip.mov").write_text("x", encoding="utf-8")
    status, output = convert(capfd, *(argument.format(dir=gif.parent) for argument in arguments))
    assert status == 1
    assert message.format(dir=gif.parent) in output
    assert ffmpeg_calls(gif) == []


@pytest.mark.parametrize("fps", ["fast", "12.5", "-1", "١٢"])
def test_a_non_numeric_frame_rate_is_refused(
    fps: str, gif: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MP4_FPS", fps)
    status, output = convert(capfd, str(gif))
    assert status == 1
    assert f"error: MP4_FPS must be a positive integer, got: {fps}" in output


def test_the_default_output_replaces_gif_with_mp4_and_carries_the_compatibility_flags(
    gif: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    status, output = convert(capfd, str(gif))
    assert status == 0, output
    target = gif.with_suffix(".mp4")
    assert target.exists()
    assert f"✓ MP4 written: {target} (" in output
    assert ", 12 fps)" in output
    assert "Note: MP4s are gitignored on purpose" in output
    assert ffmpeg_calls(gif) == [
        f"-hide_banner -loglevel error -y -i {gif} -vf scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos "
        f"-pix_fmt yuv420p -movflags +faststart -r 12 {target}"
    ]


def test_an_explicit_output_and_frame_rate_are_honoured(
    gif: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MP4_FPS", "24")
    target = gif.parent / "elsewhere.mp4"
    status, output = convert(capfd, str(gif), str(target))
    assert status == 0, output
    assert target.exists()
    assert "24 fps" in output
    assert ffmpeg_calls(gif)[0].endswith(f"-r 24 {target}")
    # An empty second argument means the default, as ${2:-...} did.
    status, _ = convert(capfd, str(gif), "")
    assert status == 0
    assert gif.with_suffix(".mp4").exists()


def test_an_ffmpeg_or_size_failure_ends_the_run_with_its_status(
    gif: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FFMPEG_STATUS", "3")
    status, output = convert(capfd, str(gif))
    assert status == 3
    assert "MP4 written" not in output
    monkeypatch.delenv("FFMPEG_STATUS")
    monkeypatch.setattr(lib, "human_size", lambda path: (1, ""))
    status, output = convert(capfd, str(gif))
    assert status == 1
    assert "MP4 written" not in output


def test_the_converter_is_an_executable_python_program() -> None:
    import os

    script = DEMO_DIR / "gif_to_mp4.py"
    assert os.access(script, os.X_OK)
    assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
