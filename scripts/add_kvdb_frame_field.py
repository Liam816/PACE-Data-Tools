"""Add a constant field to every pose row in a KVDB dataset's label.pkl."""

from __future__ import annotations

import argparse
import fcntl
import os
import pickle
import re
import stat
import tempfile
from pathlib import Path

import lz4.frame
import numpy as np

LABEL_FILE = "label.pkl"
LZ4_MAGIC = b"\x04\x22\x4d\x18"


def parse_extra_key(spec: str) -> tuple[str, int | str]:
    key, separator, value = spec.partition(":")
    key = key.strip()
    if not separator or not key:
        raise argparse.ArgumentTypeError("expected KEY:VALUE with a nonempty key")
    number = value.strip()
    if re.fullmatch(r"[+-]?[0-9]+", number):
        return key, int(number)
    return key, value


def add_to_poses(payload, key: str, value: int | str) -> tuple[int, int, int]:
    episodes = payload.get("episodes") if isinstance(payload, dict) else payload
    sequences = (list, tuple, np.ndarray)
    if not isinstance(episodes, sequences):
        raise ValueError(f"{LABEL_FILE} must contain an episode list")

    total = added = 0
    for episode_index, episode in enumerate(episodes):
        if not isinstance(episode, dict) or not isinstance(episode.get("pose"), sequences):
            raise ValueError(f"Episode {episode_index} must contain a pose list")
        poses = episode["pose"]
        if "index" in episode and len(episode["index"]) != len(poses):
            raise ValueError(f"Episode {episode_index} has mismatched pose and index lengths")
        total += len(poses)
        for frame_index, pose in enumerate(poses):
            if not isinstance(pose, dict):
                raise ValueError(f"Episode {episode_index}, pose row {frame_index} must be a dictionary")
            if key in pose:
                if type(pose[key]) is not type(value) or pose[key] != value:
                    raise ValueError(f"Episode {episode_index}, pose row {frame_index}: "
                                     f"{key!r} already has a different value or type")
            else:
                pose[key] = value
                added += 1
    if total == 0:
        raise ValueError(f"{LABEL_FILE} contains no pose rows")
    return len(episodes), total, added


def revision(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def add_frame_field(dataset: Path, key: str, value: int | str) -> tuple[int, int, int, Path | None]:
    dataset = dataset.expanduser().resolve()
    label = dataset / LABEL_FILE
    if not label.is_file() or label.is_symlink() or not (dataset / "data.kvdb").is_file():
        raise ValueError(f"Expected data.kvdb and a regular {LABEL_FILE} in {dataset}")

    with label.open("r+b") as source:
        try:
            fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Another process is editing {label}") from error
        original = os.fstat(source.fileno())
        if revision(label.lstat()) != revision(original):
            raise RuntimeError(f"{label} changed while opening it. Run the command again.")

        data = source.read()
        compressed = data.startswith(LZ4_MAGIC)
        payload = pickle.loads(lz4.frame.decompress(data) if compressed else data)
        episodes, frames, added = add_to_poses(payload, key, value)
        if not added:
            return episodes, frames, added, None
        encoded = pickle.dumps(payload)
        if compressed:
            encoded = lz4.frame.compress(encoded)

        # Stage on the same filesystem so publication is atomic. Keep the old
        # inode under a unique backup name before replacing the dataset path.
        with tempfile.TemporaryDirectory(prefix=".frame-field-", dir=dataset) as temp:
            staging = Path(temp) / LABEL_FILE
            with staging.open("wb") as output:
                output.write(encoded)
                output.flush()
                os.fchmod(output.fileno(), stat.S_IMODE(original.st_mode))
                os.fsync(output.fileno())
            if revision(label.lstat()) != revision(original):
                raise RuntimeError(f"{label} changed during the edit. Run the command again.")
            backup = label.with_name(f"{LABEL_FILE}.bak.{Path(temp).name.removeprefix('.frame-field-')}")
            os.link(label, backup, follow_symlinks=False)
            staging.replace(label)

    return episodes, frames, added, backup


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Example: %(prog)s /path/to/dataset_kvdb --extra-key object_id:0. "
               "A successful edit leaves a label.pkl.bak.* backup.",
    )
    parser.add_argument("dataset_dir", type=Path, help="Directory containing data.kvdb and label.pkl.")
    parser.add_argument("--extra-key", required=True, type=parse_extra_key, metavar="KEY:VALUE",
                        help="Signed decimal integers become int. Other values remain strings.")
    args = parser.parse_args()
    key, value = args.extra_key
    try:
        episodes, frames, added, backup = add_frame_field(args.dataset_dir, key, value)
    except (OSError, RuntimeError, ValueError, TypeError, pickle.UnpicklingError, EOFError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"{args.dataset_dir}: {episodes} episodes, {frames} frames, "
          f"{key}={value!r} ({type(value).__name__}), added to {added} frames")
    if backup is not None:
        print(f"Original labels: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
