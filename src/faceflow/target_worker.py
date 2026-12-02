import json
import math
import sys
from pathlib import Path


def read_png(path):
    import cv2
    import numpy

    return cv2.imdecode(numpy.frombuffer(path.read_bytes(), numpy.uint8), cv2.IMREAD_COLOR)


def write_png(path, frame):
    import cv2

    encoded, png = cv2.imencode(".png", frame)
    if not encoded:
        raise ValueError("Could not encode demo frame")
    path.write_bytes(png.tobytes())


def init_detector():
    from facefusion import state_manager

    for key, value in {
        "execution_providers": ["cpu"], "device_id": 0, "execution_device_ids": ["0"],
        "download_providers": [], "face_detector_model": "yolo_face",
        "face_detector_size": "640x640", "face_detector_margin": [0, 0, 0, 0],
        "face_detector_angles": [0], "face_detector_score": 0.5,
        "face_landmarker_model": "2dfan4", "face_landmarker_score": 0.5,
    }.items():
        state_manager.init_item(key, value)


def detect(directory, segments, expected_faces=2):
    from facefusion.face_creator import get_static_faces
    from facefusion.face_selector import sort_faces_by_order

    init_detector()
    candidates = []
    issues = []
    for segment in segments:
        frame_number = segment["frame"]
        frame = read_png(directory / segment["image"])
        if frame is None:
            raise ValueError(f"Cannot decode frame {frame_number}")
        faces = sort_faces_by_order(get_static_faces([frame]), "left-right")
        if expected_faces is not None and len(faces) != expected_faces:
            raise ValueError(f"Expected {expected_faces} faces at frame {frame_number}, got {len(faces)}")
        if not faces:
            issues.append({"frame": frame_number, "reason": "no_detected_face"})
        height, width = frame.shape[:2]
        boxes = [list(map(float, face.bounding_box)) for face in faces]
        for position, (left, top, right, bottom) in enumerate(boxes):
            pad = 0.15 * max(right - left, bottom - top)
            crop_left = max(0, math.floor(left - pad))
            crop_top = max(0, math.floor(top - pad))
            crop_right = min(width, math.ceil(right + pad))
            crop_bottom = min(height, math.ceil(bottom + pad))
            if any(
                crop_left < other_right and other_left < crop_right
                and crop_top < other_bottom and other_top < crop_bottom
                for other_left, other_top, other_right, other_bottom in boxes[:position] + boxes[position + 1:]
            ):
                if expected_faces is not None:
                    raise ValueError(f"Crop overlaps another detected face at frame {frame_number}")
                issues.append({"frame": frame_number, "position": position, "reason": "overlapping_faces"})
                continue
            candidate_id = f"frame-{frame_number}-face-{position}"
            crop_name = f"{candidate_id}.png"
            write_png(directory / crop_name, frame[crop_top:crop_bottom, crop_left:crop_right])
            candidates.append({
                "client_id": candidate_id, "segment": segment["segment"],
                "frame": frame_number, "seconds": segment["seconds"],
                "position": position, "crop": crop_name,
                "bounding_box": [left, top, right, bottom],
            })
    (directory / "candidates.json").write_text(json.dumps(candidates, indent=2), encoding="utf-8")
    if expected_faces is None:
        (directory / "face-review-issues.json").write_text(json.dumps(issues, indent=2), encoding="utf-8")


def verify(directory, segments):
    import numpy
    from facefusion.vision import read_static_video_frame

    checks = []
    for segment, expected_position in zip(segments, (0, 1), strict=True):
        frame_number = segment["frame"]
        before = read_png(directory / segment["image"])
        after = read_static_video_frame(str(directory / "output.mp4"), frame_number)
        if before is None or after is None or before.shape != after.shape:
            raise ValueError(f"Cannot compare frame {frame_number}")
        width = before.shape[1]
        difference = numpy.abs(before.astype(numpy.float32) - after)
        sides = [float(difference[:, :width // 2].mean()), float(difference[:, width // 2:].mean())]
        if sides[expected_position] < 3 or sides[1 - expected_position] > 2:
            raise ValueError(f"Unexpected pixel changes at frame {frame_number}: {sides}")
        checks.append({"frame": frame_number, "target_position": expected_position, "mean_pixel_delta": sides})
        write_png(directory / f"comparison-{frame_number}.png", numpy.vstack((before, after)))
    (directory / "selection-check.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")


if __name__ == "__main__":
    engine, directory, action, *options = sys.argv[1:]
    sys.path.insert(0, engine)
    directory = Path(directory)
    shots = json.loads((directory / "shots.json").read_text(encoding="utf-8"))
    {"detect": detect, "review": lambda path, segments: detect(path, segments, None), "verify": verify}[
        action
    ](directory, shots["segments"], *map(int, options))
