"""Delete episodes or frame ranges from a KVDB dataset and write a filtered copy."""

from __future__ import annotations

import argparse
import json
import pickle
import re
import shutil
import struct
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import av
import lz4.frame
import numpy as np
import pyarrow as pa

from scripts.lerobot_to_kvdb.convert import (
    CONVERSION_META_FILE,
    KVDB_FILE,
    LABEL_FILE,
    VideoSegmentEncoder,
)
from tools.dataset_viewer.adapters import scan_kvdb
from tools.dataset_viewer.media import FileSlice

LZ4_MAGIC = b"\x04\x22\x4d\x18"
LENGTH = struct.Struct("<Q")
FRAME_SEQUENCES = (list, tuple, np.ndarray, pa.Array, pa.ChunkedArray)
EPISODE_FIELDS = {"episode_index", "is_success", "episode_success", "task", "tasks", "object_id"}
FRAME_FIELDS = {
    "pose", "index", "frame_index", "is_intervention", "intervene_flag", "intervention",
    "complementary_info.is_intervention", "advantage", "done",
}


@dataclass
class VideoTrim:
    frames: list[int]
    last_source_frame: int
    exact_source_count: bool


def parse_frame_range(text: str) -> tuple[int, int]:
    if re.fullmatch(r"[0-9]+(?::[0-9]+)?", text) is None:
        raise argparse.ArgumentTypeError("expected FRAME or START:END with nonnegative indices")
    first, _, last = text.partition(":")
    start, end = int(first), int(last or first)
    if start > end:
        raise argparse.ArgumentTypeError("range start must be less than or equal to its end")
    return start, end


def index_labels(payload) -> dict[int, dict]:
    labels = payload.get("episodes") if isinstance(payload, dict) else payload
    if not isinstance(labels, (list, tuple, np.ndarray)):
        raise ValueError("label.pkl must contain an episode list")

    by_id = {}
    for position, label in enumerate(labels):
        if not isinstance(label, dict):
            raise ValueError(f"Label {position} must be a dictionary")
        episode_id = int(label.get("episode_index", position))
        if episode_id < 0 or episode_id in by_id:
            raise ValueError(f"Negative or duplicate label episode index: {episode_id}")
        by_id[episode_id] = label

    return by_id


def frame_length(values) -> int | None:
    if isinstance(values, np.ndarray) and values.ndim == 0:
        return None
    return len(values) if isinstance(values, FRAME_SEQUENCES) else None


def take_rows(values, rows: list[int]):
    if isinstance(values, np.ndarray):
        return values[rows]
    if isinstance(values, (pa.Array, pa.ChunkedArray)):
        return values.take(pa.array(rows, type=pa.int64()))
    selected = [values[row] for row in rows]
    return tuple(selected) if isinstance(values, tuple) else selected


def reset_index(values, count: int):
    if isinstance(values, np.ndarray):
        return np.arange(count, dtype=values.dtype)
    if isinstance(values, (pa.Array, pa.ChunkedArray)):
        indices = pa.array(range(count), type=values.type)
        return pa.chunked_array([indices]) if isinstance(values, pa.ChunkedArray) else indices
    indices = list(range(count))
    if isinstance(values[0], pa.Scalar):
        indices = [pa.scalar(index, type=values[0].type) for index in indices]
    return tuple(indices) if isinstance(values, tuple) else indices


def get_video_indices(label: dict, count: int, episode: int) -> list[int]:
    indices = []
    for value in label.get("index", range(count)):
        if isinstance(value, pa.Scalar):
            value = value.as_py()
        try:
            index = int(value)
        except (TypeError, ValueError, OverflowError):
            index = -1
        if index < 0 or index != value or (indices and index <= indices[-1]):
            raise ValueError(f"Episode {episode}: video indices must be strictly increasing nonnegative integers")
        indices.append(index)
    return indices


def trim_label(
    label: dict, episode: int, frame_count: int, ranges: list[tuple[int, int]]
) -> tuple[dict, VideoTrim] | None:
    keep = np.ones(frame_count, dtype=bool)
    for start, end in ranges:
        if not 0 <= start <= end < frame_count:
            raise ValueError(f"Episode {episode}: range {start}:{end} is outside frames 0:{frame_count - 1}")
        keep[start:end + 1] = False
    rows = np.flatnonzero(keep).tolist()
    if not rows:
        return None

    old_indices = get_video_indices(label, frame_count, episode)
    trimmed = label.copy()
    for name, values in label.items():
        if name in EPISODE_FIELDS:
            continue
        size = frame_length(values)
        if name in FRAME_FIELDS and size != frame_count:
            raise ValueError(f"Episode {episode}: {name} length differs from pose length")
        if name in ("index", "frame_index"):
            trimmed[name] = reset_index(values, len(rows))
        elif size == frame_count:
            trimmed[name] = take_rows(values, rows)
    return trimmed, VideoTrim(
        frames=[old_indices[row] for row in rows],
        last_source_frame=old_indices[-1],
        exact_source_count=old_indices[-1] == frame_count - 1,
    )


def select_labels(
    by_id: dict[int, dict], episode: int | None, ranges: list[tuple[int, int]]
) -> tuple[list[dict], dict[int, int], dict[int, VideoTrim]]:
    if episode is not None and episode not in by_id:
        raise ValueError(f"Episode {episode} does not exist ({len(by_id)} episodes)")
    if not by_id and ranges:
        raise ValueError("The source dataset contains no episodes to trim")

    retained, trims = {}, {}
    for old_id, label in by_id.items():
        selected = episode is None or old_id == episode
        if selected and not ranges:
            continue
        frame_count = frame_length(label.get("pose"))
        if not frame_count or ("index" in label and frame_length(label["index"]) != frame_count):
            raise ValueError(f"Episode {old_id} has inconsistent pose/frame indices")
        if selected:
            result = trim_label(label, old_id, frame_count, ranges)
            if result is None:
                continue
            label, trims[old_id] = result
        retained[old_id] = label
    if len(retained) == len(by_id):
        return list(retained.values()), {old_id: old_id for old_id in retained}, trims

    id_map = {old_id: new_id for new_id, old_id in enumerate(retained)}
    labels = [
        dict(label, episode_index=id_map[old_id]) if "episode_index" in label else label
        for old_id, label in retained.items()
    ]
    return labels, id_map, trims


def select_videos(
    path: Path, id_map: dict[int, int], source_labels: dict[int, dict]
) -> dict[str, tuple[int, int, int]]:
    records = {}
    cameras = set()
    for key, (offset, size) in scan_kvdb(path).items():
        camera, _, episode = key.rpartition("/")
        if not camera or not episode.isascii() or not episode.isdecimal():
            raise ValueError(f"Expected a camera/episode KVDB key, got {key!r}")
        cameras.add(camera)
        old_id = int(episode)
        if old_id not in source_labels:
            raise ValueError(f"Video {key} has no matching episode label")
        if old_id not in id_map:
            continue
        new_key = f"{camera}/{id_map[old_id]:04d}"
        if new_key in records or size == 0:
            raise ValueError(f"Duplicate or empty video record: {key}")
        records[new_key] = (old_id, offset, size)

    if id_map and (not records or len(records) != len(cameras) * len(id_map)):
        raise ValueError("Missing camera videos for one or more retained episodes")
    return records


def trim_video(
    source: FileSlice, destination: Path, trim: VideoTrim, key: str
) -> None:
    with av.open(source, "r") as container:
        if not container.streams.video:
            raise ValueError(f"{key}: MP4 contains no video stream")
        stream = container.streams.video[0]
        fps = stream.average_rate or stream.base_rate
        if fps is None or fps <= 0:
            raise ValueError(f"{key}: MP4 has no valid frame rate")
        encoder = VideoSegmentEncoder(
            destination, fps=fps, codec="libx264", crf=14, gop=15, preset="medium"
        )
        positions = iter(trim.frames)
        keep = next(positions, None)
        decoded = 0
        try:
            for position, frame in enumerate(container.decode(stream)):
                decoded += 1
                if position == keep:
                    encoder.write(frame)
                    keep = next(positions, None)
        finally:
            encoder.close()
        expected = trim.last_source_frame + 1
        if decoded < expected or (trim.exact_source_count and decoded != expected):
            requirement = str(expected) if trim.exact_source_count else f"at least {expected}"
            raise ValueError(f"{key}: decoded {decoded} frames, but labels require {requirement}")
        if encoder.count != len(trim.frames):
            raise ValueError(f"{key}: wrote {encoder.count} frames, expected {len(trim.frames)}")


def write_videos(
    source: Path,
    destination: Path,
    records: dict[str, tuple[int, int, int]],
    trims: dict[int, VideoTrim],
) -> None:
    temporary_video = destination.parent.parent / "trimmed.mp4"
    with destination.open("wb") as output:
        for key, (old_id, offset, size) in records.items():
            video_path = source
            if old_id in trims:
                with FileSlice(source, offset, size) as video:
                    trim_video(video, temporary_video, trims[old_id], key)
                video_path, offset, size = temporary_video, 0, temporary_video.stat().st_size

            key_bytes = key.encode("utf-8")
            output.write(LENGTH.pack(len(key_bytes)))
            output.write(key_bytes)
            output.write(LENGTH.pack(size))
            with FileSlice(video_path, offset, size) as video:
                shutil.copyfileobj(video, output, length=1024 * 1024)
                if video.tell() != size:
                    raise ValueError(f"Incomplete video payload: {key}")
            if old_id in trims:
                temporary_video.unlink()


def update_counts(metadata: dict, labels: list[dict]) -> None:
    metadata["converted_episode_count"] = len(labels)
    metadata["converted_frame_count"] = sum(len(label["pose"]) for label in labels)

    success = metadata.get("episode_labels", {}).get("is_success")
    if success is not None:
        values = [bool(label["is_success"]) for label in labels if "is_success" in label]
        success.update(true_episode_count=sum(values), false_episode_count=len(values) - sum(values))

    intervention = metadata.get("frame_labels", {}).get("is_intervention")
    if intervention is not None:
        flags = [np.asarray(label["is_intervention"], dtype=np.bool_) for label in labels]
        true_frames = sum(int(values.sum()) for values in flags)
        intervention.update(
            true_frame_count=true_frames,
            false_frame_count=sum(values.size for values in flags) - true_frames,
            episodes_with_intervention=sum(bool(values.any()) for values in flags),
            episodes_all_intervention=sum(bool(values.all()) for values in flags),
        )


def revision(paths: list[Path]) -> list[tuple[int, int, int, int, int]]:
    stats = (path.stat() for path in paths)
    return [(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in stats]


def delete_frames(
    dataset: Path,
    episode: int | None,
    ranges: list[tuple[int, int]],
    output_dir: Path | None,
    *,
    allow_empty: bool = True,
) -> tuple[Path, int, int]:
    dataset = dataset.expanduser().resolve()
    video_path = dataset / KVDB_FILE
    label_path = dataset / LABEL_FILE
    if not video_path.is_file() or not label_path.is_file():
        raise ValueError(f"Expected {KVDB_FILE} and {LABEL_FILE} in {dataset}")

    if output_dir is None:
        stem = dataset.name.removesuffix("_kvdb")
        if ranges:
            selection = "all" if episode is None else f"ep{episode:04d}"
            suffix = f"frames_{selection}"
        else:
            suffix = "all_episodes" if episode is None else f"ep{episode:04d}"
        output_dir = dataset.with_name(f"{stem}_without_{suffix}_kvdb")
    output_dir = output_dir.expanduser()
    if output_dir.exists() or output_dir.is_symlink():
        raise FileExistsError(f"Output already exists: {output_dir}")
    output_dir = output_dir.resolve()
    if output_dir.is_relative_to(dataset):
        raise ValueError("Output must be outside the source dataset directory")

    sidecars = [dataset / name for name in (CONVERSION_META_FILE, "dataset_contract.json")]
    sidecars = [path for path in sidecars if path.is_file()]
    urdfs = [path for path in dataset.glob("*.urdf") if path.is_file()]
    inputs = [video_path, label_path, *sidecars, *urdfs]
    original_revision = revision(inputs)

    with label_path.open("rb") as label_file:
        compressed = label_file.read(4) == LZ4_MAGIC
    open_label = lz4.frame.open if compressed else open
    with open_label(label_path, "rb") as label_file:
        payload = pickle.load(label_file)
    source_labels = index_labels(payload)
    labels, id_map, trims = select_labels(source_labels, episode, ranges)
    if not allow_empty and not labels:
        raise ValueError("The filtered dataset must contain at least one episode")
    output_labels = dict(payload, episodes=labels) if isinstance(payload, dict) else labels
    records = select_videos(video_path, id_map, source_labels)

    with tempfile.TemporaryDirectory(prefix=".delete-kvdb-", dir=output_dir.parent) as temp:
        staging = Path(temp) / "dataset"
        staging.mkdir()
        with open_label(staging / LABEL_FILE, "wb") as label_file:
            pickle.dump(output_labels, label_file)
        write_videos(video_path, staging / KVDB_FILE, records, trims)
        for path in sidecars:
            metadata = json.loads(path.read_text(encoding="utf-8"))
            if path.name == CONVERSION_META_FILE:
                update_counts(metadata, labels)
            elif "root" in metadata:
                metadata["root"] = str(output_dir)
            (staging / path.name).write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        for path in urdfs:
            shutil.copy2(path, staging / path.name)

        if revision(inputs) != original_revision:
            raise ValueError("Source dataset changed during the operation")

        # Claim the destination before publishing. A concurrent invocation
        # cannot overwrite a directory it did not create.
        output_dir.mkdir()
        try:
            staging.rename(output_dir)
        except BaseException:
            with suppress(OSError):
                output_dir.rmdir()
            raise

    return output_dir, len(labels), sum(len(label["pose"]) for label in labels)


def main() -> int:
    parser = argparse.ArgumentParser(prog="delete_kvdb_frames.sh", description=__doc__)
    parser.add_argument("dataset_dir", type=Path, help="Dataset containing data.kvdb and label.pkl.")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--episode", type=int, help="Target one episode by its viewer index (starts at 0).")
    scope.add_argument("--all", action="store_true", help="Target every episode.")
    parser.add_argument(
        "--frames", action="append", type=parse_frame_range, default=[], metavar="FRAME|START:END",
        help="Delete this frame or inclusive range (starts at 0). Repeat for multiple ranges. "
        "Omit to delete the selected episodes in full.",
    )
    parser.add_argument("--output-dir", type=Path, help="New directory. Default: a sibling of the source.")
    args = parser.parse_args()
    try:
        output, episodes, frames = delete_frames(args.dataset_dir, args.episode, args.frames, args.output_dir)
    except (OSError, ValueError, TypeError, KeyError, EOFError, pickle.UnpicklingError, RuntimeError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"Saved {episodes} episodes and {frames} frames to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
