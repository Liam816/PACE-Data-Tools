"""Remove one episode from a split-to-KVDB dataset and write a filtered copy."""

from __future__ import annotations

import argparse
import json
import pickle
import shutil
import struct
import tempfile
from contextlib import suppress
from pathlib import Path

import lz4.frame
import numpy as np

from scripts.lerobot_to_kvdb.convert import CONVERSION_META_FILE, KVDB_FILE, LABEL_FILE
from tools.dataset_viewer.adapters import scan_kvdb
from tools.dataset_viewer.media import FileSlice

LZ4_MAGIC = b"\x04\x22\x4d\x18"
LENGTH = struct.Struct("<Q")


def select_labels(payload, removed: int):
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

    if removed not in by_id:
        raise ValueError(f"Episode {removed} does not exist ({len(by_id)} episodes)")
    if len(by_id) == 1:
        raise ValueError("The filtered dataset must contain at least one episode")
    del by_id[removed]

    id_map = {old_id: new_id for new_id, old_id in enumerate(by_id)}
    remaining = []
    for old_id, label in by_id.items():
        frames = len(label.get("pose", ()))
        if not frames or ("index" in label and len(label["index"]) != frames):
            raise ValueError(f"Episode {old_id} has inconsistent pose/frame indices")
        if "episode_index" in label:
            label = dict(label, episode_index=id_map[old_id])
        remaining.append(label)
    return remaining, id_map


def select_videos(path: Path, id_map: dict[int, int], removed: int):
    records = {}
    cameras = set()
    for key, (offset, size) in scan_kvdb(path).items():
        camera, _, episode = key.rpartition("/")
        if not camera or not episode.isascii() or not episode.isdecimal():
            raise ValueError(f"Expected a camera/episode KVDB key, got {key!r}")
        cameras.add(camera)
        old_id = int(episode)
        if old_id == removed:
            continue
        if old_id not in id_map:
            raise ValueError(f"Video {key} has no matching episode label")
        new_key = f"{camera}/{id_map[old_id]:04d}"
        if new_key in records or size == 0:
            raise ValueError(f"Duplicate or empty video record: {key}")
        records[new_key] = (offset, size)

    if not records or len(records) != len(cameras) * len(id_map):
        raise ValueError("Missing camera videos for one or more retained episodes")
    return records


def write_videos(source: Path, destination: Path, records: dict[str, tuple[int, int]]) -> None:
    with destination.open("wb") as output:
        for key, (offset, size) in records.items():
            key_bytes = key.encode("utf-8")
            output.write(LENGTH.pack(len(key_bytes)))
            output.write(key_bytes)
            output.write(LENGTH.pack(size))
            with FileSlice(source, offset, size) as video:
                shutil.copyfileobj(video, output, length=1024 * 1024)
                if video.tell() != size:
                    raise ValueError(f"Incomplete video payload: {key}")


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


def delete_episode(dataset: Path, removed: int, output_dir: Path | None) -> tuple[Path, int]:
    dataset = dataset.expanduser().resolve()
    video_path = dataset / KVDB_FILE
    label_path = dataset / LABEL_FILE
    if not video_path.is_file() or not label_path.is_file():
        raise ValueError(f"Expected {KVDB_FILE} and {LABEL_FILE} in {dataset}")

    if output_dir is None:
        stem = dataset.name.removesuffix("_kvdb")
        output_dir = dataset.with_name(f"{stem}_without_ep{removed:04d}_kvdb")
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
    labels, id_map = select_labels(payload, removed)
    output_labels = dict(payload, episodes=labels) if isinstance(payload, dict) else labels
    records = select_videos(video_path, id_map, removed)

    with tempfile.TemporaryDirectory(prefix=".delete-kvdb-", dir=output_dir.parent) as temp:
        staging = Path(temp) / "dataset"
        staging.mkdir()
        with open_label(staging / LABEL_FILE, "wb") as label_file:
            pickle.dump(output_labels, label_file)
        write_videos(video_path, staging / KVDB_FILE, records)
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

    return output_dir, len(labels)


def main() -> int:
    parser = argparse.ArgumentParser(prog="delete_kvdb_episode.sh", description=__doc__)
    parser.add_argument("dataset_dir", type=Path, help="Dataset containing data.kvdb and label.pkl.")
    parser.add_argument("episode_index", type=int, help="Episode index displayed in the viewer (starts at 0).")
    parser.add_argument("--output-dir", type=Path, help="New directory. Default: a sibling ending in _without_epNNNN_kvdb.")
    args = parser.parse_args()
    try:
        output, count = delete_episode(args.dataset_dir, args.episode_index, args.output_dir)
    except (OSError, ValueError, TypeError, KeyError, EOFError, pickle.UnpicklingError, RuntimeError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"Removed episode {args.episode_index}. Saved {count} episodes to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
