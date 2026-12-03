import json
import math
import os
import sys
from pathlib import Path

from target_worker import init_detector, read_png, write_png


PRESET_LOOKS = {
    "asian": "east_asian", "black": "deep", "white": "fair",
    "arabic": "olive", "latino": "olive", "indian": "olive",
}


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
    margin = max(box[2] - box[0], box[3] - box[1]) * 0.20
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

    box = face.bounding_box.tolist()
    crop = face_crop(frame, face, others)
    if crop is None:
        return None
    crop_name = f"frame-{sample['frame']}-face-{position}"
    write_png(directory / f"{crop_name}.png", crop)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    sharpness = min(float(cv2.Laplacian(gray, cv2.CV_32F).var()), 600.0) / 600
    landmarks = face.landmark_set["5"]
    frame_height, frame_width = frame.shape[:2]
    visible = all(0 <= point[0] < frame_width and 0 <= point[1] < frame_height for point in landmarks)
    completeness = 0.15 if visible else -0.3
    quality = float(face.score_set["detector"]) + completeness + 0.2 * sharpness
    age = (face.age.start + face.age.stop - 1) // 2
    age_group = next(label for limit, label in (
        (18, "child"), (40, "young"), (65, "middle"), (101, "older"),
    ) if age < limit)
    return {
        "client_id": crop_name, "crop": f"{crop_name}.png", "position": position,
        "frame": sample["frame"], "seconds": sample["seconds"], "segment": sample["segment"],
        "bounding_box": box, "quality_score": round(quality, 4),
        "landmarks_in_frame": visible,
        "preset_filters": {
            "presentation": face.gender, "age": age_group, "look": PRESET_LOOKS[face.race],
        },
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
            change["pixel_delta_in_expected_range"] = (
                score >= max(3, 2 * outside) if change["target"] else score <= max(4, 2.5 * outside)
            )
        results.append({"frame": check["frame"], "background_delta": round(outside, 3), "faces": changes})
        tiles = [cv2.resize(frame, (width // 2, height // 2)) for frame in (before, after)]
        write_png(directory / f"comparison-frame-{check['frame']}.png", numpy.hstack(tiles))
    (directory / "face-check.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


def render_anchored(anchor_file, arguments):
    os.environ["OMP_NUM_THREADS"] = "1"
    from facefusion import conda, core
    from facefusion.common_helper import get_middle
    from facefusion.face_creator import get_static_faces, scale_face
    from facefusion.face_selector import compare_faces, sort_faces_by_order
    from facefusion.processors.modules.face_swapper import core as swapper

    anchors = json.loads(anchor_file.read_text(encoding="utf-8"))
    identities = []
    original_pre_process = swapper.pre_process

    def pre_process(mode):
        if not original_pre_process(mode):
            return False
        identities.clear()
        for anchor in anchors:
            reference = read_png(Path(anchor["reference"]))
            faces = sort_faces_by_order(get_static_faces([reference]), "left-right")
            expected = anchor["bounding_box"]
            position = anchor["position"]
            if position >= len(faces):
                raise ValueError(f"Missing original anchor for track {anchor['track_id']}")
            reference_face = faces[position]
            actual = reference_face.bounding_box.tolist()
            overlap = intersect(expected, actual)
            if overlap < 0.8 * (area(expected) + area(actual) - overlap):
                raise ValueError(f"Original face box changed for track {anchor['track_id']}")
            source_frame = read_png(Path(anchor["replacement"]))
            source_faces = get_static_faces([source_frame])
            if len(source_faces) != 1:
                raise ValueError(f"Replacement must contain exactly one face for track {anchor['track_id']}")
            identities.append((reference_face, source_faces[0], source_frame))
        return True

    def process_frame(inputs):
        target = get_middle(inputs["target_vision_frames"])
        output = inputs["temp_vision_frame"]
        faces = get_static_faces([target])
        matches = [
            [index for index, face in enumerate(faces) if compare_faces(face, reference, 0.25)]
            for reference, _, _ in identities
        ]
        for (_, source_face, source_frame), indices in zip(identities, matches, strict=True):
            if len(indices) != 1 or sum(indices[0] in other for other in matches) != 1:
                continue
            target_face = scale_face(faces[indices[0]], target, output)
            output = swapper.swap_face(source_face, target_face, source_frame, output)
        return output, inputs["temp_vision_mask"]

    swapper.pre_process = pre_process
    swapper.process_frame = process_frame
    sys.argv[1:] = arguments
    conda.setup()
    core.cli()


if __name__ == "__main__":
    engine, directory, *action = sys.argv[1:]
    sys.path.insert(0, engine)
    if action[:1] == ["render"]:
        render_anchored(Path(directory), action[1:])
    else:
        (verify_faces if action == ["verify"] else scan)(Path(directory))
