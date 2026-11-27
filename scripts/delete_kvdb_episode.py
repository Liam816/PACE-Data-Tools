"""Remove one episode from a split-to-KVDB dataset and write a filtered copy."""

from __future__ import annotations

import argparse
import pickle
from pathlib import Path

from scripts.delete_kvdb_frames import delete_frames


def delete_episode(dataset: Path, removed: int, output_dir: Path | None) -> tuple[Path, int]:
    output, count, _ = delete_frames(dataset, removed, [], output_dir, allow_empty=False)
    return output, count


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
