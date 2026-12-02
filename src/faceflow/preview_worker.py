import json
import math
import sys
from pathlib import Path

from target_worker import init_detector, read_png, write_png


def intersect(first, second):
    return (
        max(0, min(first[2], second[2]) - max(first[0], second[0]))
        * max(0, min(first[3], second[3]) - max(first[1], second[1]))
    )


def area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def face_crop(frame, face, other_boxes):
    height, width = frame.shape[:2]
    box = face.bounding_box.tolist()
    margin = max(box[2] - box[0], box[3] - box[1]) * 0.15
    for padding in (margin, margin / 2, 0):
        left = max(0, math.floor(box[0] - padding))
        top = max(0, math.floor(box[1] - padding))
        right = min(width, math.ceil(box[2] + padding))
        bottom = min(height, math.ceil(box[3] + padding))
        bounds = [left, top, right, bottom]
        if right > left and bottom > top and all(
            intersect(bounds, other) <= 0.03 * area(other) for other in other_boxes
        ):
            return frame[top:bottom, left:right]
    return None


def make_candidate(directory, sample, frame, face, position, others):
    import cv2
    import numpy

    box = face.bounding_box.tolist()
    crop = face_crop(frame, face, others)
    if crop is None:
        return None
    height, width = crop.shape[:2]
    scale = 500 / max(height, width)
    resized = cv2.resize(crop, (max(1, round(width * scale)), max(1, round(height * scale))),
                         interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
    resized_height, resized_width = resized.shape[:2]
    canvas = numpy.full((640, 640, 3), 128, dtype=numpy.uint8)
    top, left = (640 - resized_height) // 2, (640 - resized_width) // 2
    canvas[top:top + resized_height, left:left + resized_width] = resized
    crop_name = f"frame-{sample['frame']}-face-{position}"
    write_png(directory / f"{crop_name}.png", canvas)
    gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
    sharpness = min(float(cv2.Laplacian(gray, cv2.CV_32F).var()), 600.0) / 600
    landmarks = face.landmark_set["5"]
    frame_height, frame_width = frame.shape[:2]
    visible = all(0 <= point[0] < frame_width and 0 <= point[1] < frame_height for point in landmarks)
    completeness = 0.15 if visible else -0.3
    quality = float(face.score_set["detector"]) + completeness + 0.2 * sharpness
    return {
        "client_id": crop_name, "crop": f"{crop_name}.png", "position": position,
        "frame": sample["frame"], "seconds": sample["seconds"], "segment": sample["segment"],
        "bounding_box": box, "quality_score": round(quality, 4),
        "landmarks_in_frame": visible,
    }


def match_tracks(tracks, face, sample, used):
    import numpy

    matches = []
    for track in tracks:
        if track["id"] in used:
            continue
        similarities = [float(numpy.dot(face.embedding_norm, anchor)) for anchor in track["anchors"]]
        strongest = max(similarities)
        last = track["observations"][-1]
        if strongest >= 0.55:
            matches.append((strongest, track["id"]))
        elif (
            last["segment"] == sample["segment"]
            and 0 < sample["frame"] - last["frame"] <= 30
            and float(numpy.dot(face.embedding_norm, track["last_embedding"])) >= 0.3
        ):
            current_box = face.bounding_box.tolist()
            overlap = intersect(last["bounding_box"], current_box)
            union = area(last["bounding_box"]) + area(current_box) - overlap
            if union > 0 and overlap / union >= 0.55:
                matches.append((0.45, track["id"]))
    matches.sort(reverse=True)
    if not matches or (len(matches) > 1 and matches[0][0] - matches[1][0] < 0.10):
        return None
    return tracks[matches[0][1] - 1]


def scan(directory):
    from facefusion.face_creator import get_static_faces
    from facefusion.face_selector import sort_faces_by_order

    init_detector()
    shots = json.loads((directory / "shots.json").read_text(encoding="utf-8"))
    tracks, empty_samples = [], []
    for sample in shots["samples"]:
        frame = read_png(directory / sample["image"])
        if frame is None:
            raise ValueError(f"Cannot decode frame {sample['frame']}")
        faces = sort_faces_by_order(get_static_faces([frame]), "left-right")
        boxes = [face.bounding_box.tolist() for face in faces]
        if not faces:
            empty_samples.append(sample["frame"])
        used = set()
        for position, face in enumerate(faces):
            candidate = make_candidate(directory, sample, frame, face, position, boxes[:position] + boxes[position + 1:])
            track = match_tracks(tracks, face, sample, used)
            if track is None:
                track = {"id": len(tracks) + 1, "anchors": [], "observations": []}
                tracks.append(track)
            used.add(track["id"])
            if candidate is None:
                candidate = {
                    "frame": sample["frame"], "seconds": sample["seconds"], "segment": sample["segment"],
                    "position": position, "bounding_box": boxes[position], "issue": "overlapping_faces",
                }
            track["observations"].append(candidate)
            track["last_embedding"] = face.embedding_norm
            if not track["anchors"] or (
                candidate.get("landmarks_in_frame") and len(track["anchors"]) < 4
                and all(float(anchor @ face.embedding_norm) >= 0.55 for anchor in track["anchors"])
            ):
                track["anchors"].append(face.embedding_norm)
    result = {
        "tracks": [{key: track[key] for key in ("id", "observations")} for track in tracks],
        "empty_samples": empty_samples,
    }
    (directory / "tracks.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


def verify_faces(directory):
    import cv2
    import numpy

    checks = json.loads((directory / "face-check-input.json").read_text(encoding="utf-8"))
    results = []
    for check in checks:
        before = read_png(directory / check["source"])
        after = read_png(directory / check["preview"])
        if before is None or after is None or before.shape != after.shape:
            raise ValueError(f"Cannot compare frame {check['frame']}")
        delta = numpy.abs(before.astype(numpy.int16) - after).mean(axis=2)
        height, width = delta.shape
        background = numpy.ones(delta.shape, dtype=bool)
        changes = []
        for face in check["faces"]:
            left, top, right, bottom = face["bounding_box"]
            left, right = max(0, int(left)), min(width, math.ceil(right))
            top, bottom = max(0, int(top)), min(height, math.ceil(bottom))
            if left >= right or top >= bottom:
                raise ValueError(f"Empty face box at frame {check['frame']}")
            changes.append({
                "track_id": face["track_id"], "target": face["target"],
                "mean_pixel_delta": round(float(delta[top:bottom, left:right].mean()), 3),
            })
            background[top:bottom, left:right] = False
        outside = float(delta[background].mean()) if background.any() else 0
        for change in changes:
            score = change["mean_pixel_delta"]
            change["passed"] = score >= max(3, 2 * outside) if change["target"] else score <= max(4, 2.5 * outside)
        results.append({"frame": check["frame"], "background_delta": round(outside, 3), "faces": changes})
        tiles = [cv2.resize(frame, (width // 2, height // 2)) for frame in (before, after)]
        write_png(directory / f"comparison-frame-{check['frame']}.png", numpy.hstack(tiles))
    (directory / "face-check.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    engine, directory, *action = sys.argv[1:]
    sys.path.insert(0, engine)
    (verify_faces if action == ["verify"] else scan)(Path(directory))
