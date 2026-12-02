import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from .presets import resolve_preset


class LocalRuntime:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.manifest = json.loads((self.root / "config/runtime.json").read_text(encoding="utf-8"))
        self.directory = self.root / ".runtime"
        self.engine = self.directory / self.manifest["archives"]["facefusion"]["directory"]
        self.bin = self.directory / self.manifest["archives"]["ffmpeg"]["directory"] / "bin"
        self.python = (
            self.directory / "python" /
            f"cpython-{self.manifest['python_version']}-windows-x86_64-none" / "python.exe"
        )
        self.packages = self.directory / "packages"

    def missing(self):
        files = [
            self.python, self.engine / "facefusion.py", self.bin / "ffmpeg.exe",
            self.bin / "ffprobe.exe", self.packages / "onnxruntime/__init__.py",
            self.packages / "cv2/__init__.py",
        ]
        for _, name, _, _ in self.manifest["models"]:
            files.extend([
                self.engine / ".assets/models" / f"{name}.onnx",
                self.engine / ".assets/models" / f"{name}.hash",
            ])
        return [str(path.relative_to(self.root)) for path in files if not path.is_file()]

    def environment(self):
        environment = os.environ.copy()
        environment["PATH"] = str(self.bin) + os.pathsep + environment.get("PATH", "")
        environment["PYTHONPATH"] = str(self.packages)
        environment["PYTHONNOUSERSITE"] = "1"
        environment.pop("PYTHONHOME", None)
        return environment

    def run(self, command, log, timeout):
        completed = subprocess.run(
            [str(argument) for argument in command],
            cwd=self.engine,
            env=self.environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        log.write_bytes(completed.stdout)
        if completed.returncode:
            raise ValueError(f"Local command exited with {completed.returncode}; see {log}")


DEMO_IMAGES = {
    "synthetic_actor.png": "8227935f1cd78013992f4f55b90dcc7ef6309802416e86ae64a1efa155edd0be",
    "synthetic_default.png": "1e77396252af29e057d0e5c06dfd72d20fc46703cf5b2f31a519871a9993defa",
}


def prepare_demo_runtime(root):
    runtime = LocalRuntime(root)
    if runtime.missing():
        raise ValueError("Local runtime incomplete. Run setup.ps1 first.")
    fixtures = runtime.root / "fixtures/demo"
    for name, expected in DEMO_IMAGES.items():
        if hashlib.sha256((fixtures / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Synthetic fixture checksum mismatch: {name}")
    return runtime, fixtures


def render_demo(runtime, directory, target, source, selection=()):
    output = directory / "output.mp4"
    runtime.run([
        runtime.python, "-X", "utf8", "-B", "-s", runtime.engine / "facefusion.py", "headless-run",
        "--source-paths", source,
        "--target-path", target, "--output-path", output,
        "--temp-path", directory / "temp", "--jobs-path", directory / "jobs",
        "--processors", "face_swapper", "--face-swapper-model", "hyperswap_1a_256",
        "--execution-providers", "cpu", "--execution-thread-count", "1",
        "--workflow-strategy", "disk", "--log-level", "info", *selection,
    ], directory / "facefusion.log", 900)
    if not output.is_file() or not output.stat().st_size:
        raise ValueError(f"FaceFusion did not produce a video; see {directory}")
    return output


def run_media_demo(root, preset_id="default"):
    runtime, fixtures = prepare_demo_runtime(root)
    from .engine import run_demo

    replacement, replacement_info = resolve_preset(runtime.root, preset_id)
    simulation = run_demo(runtime.root / "runs/demo")
    parent = runtime.root / "runs/demo/media"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="SIM-001-", dir=parent))
    request = {
        "id": "SIM-001",
        "description": "为单人虚构测试视频执行本地媒体处理试验，使用内置虚构素材。",
        "input": "input.mp4",
        "replacement": replacement_info["image"],
        "simulation": True,
        "real_publication": False,
    }
    (directory / "request.json").write_text(
        json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    target = directory / "input.mp4"
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", "12", "-i", fixtures / "synthetic_actor.png",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", "1", "-vf", "scale=384:384", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", target,
    ], directory / "fixture.log", 60)
    output = render_demo(runtime, directory, target, replacement)
    runtime.run([
        runtime.bin / "ffprobe.exe", "-v", "error", "-show_streams",
        "-show_format", "-of", "json", output,
    ], directory / "probe.json", 60)
    result = json.loads((directory / "probe.json").read_text(encoding="utf-8"))
    streams = result["streams"]
    if not all(any(stream["codec_type"] == kind for stream in streams) for kind in ("video", "audio")):
        raise ValueError(f"Demo must have both video and audio; see {directory}")
    receipt = {
        "requirement_id": request["id"],
        "simulation": True,
        "facefusion_execution": "succeeded",
        "status": "local_preview_created",
        "quality_reviewed": False,
        "real_publication": False,
        "input": target.name,
        "artifact": output.name,
        "replacement": replacement_info,
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "duration_seconds": float(result["format"]["duration"]),
        "mock_receipt": simulation["mock_receipt"],
    }
    (directory / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return {**receipt, "directory": str(directory), "preview": str(output)}
