"""Fast dataset discovery; never walk inside detected datasets or follow symlinks."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path


def metadata_directories(root: Path):
    mounted = root / 'meta'
    dataset = os.environ.get('PACE_GROUNDING_DATASET')
    directory = os.environ.get('PACE_GROUNDING_META')
    if dataset and directory and root == Path(dataset).expanduser().resolve():
        external = Path(directory).expanduser().resolve()
        if (external / 'info.json').is_file():
            # A metadata mirror stays readable even if the OSS mount shadows meta/.
            yield external
            yield mounted
        else:
            yield mounted
            yield external
    else:
        yield mounted



def lerobot_metadata(root: Path):
    return next((p for p in metadata_directories(root) if (p / 'info.json').is_file()), root / 'meta')


@dataclass(frozen=True)
class DatasetRef:
    id: str
    path: Path
    format: str
    relative: str

    def summary(self):
        result = dict(id=self.id, name=self.path.name, path=str(self.path),
                      relative=self.relative, format=self.format, episodes=None,
                      frames=None, fps=None, robot=None, error=None)
        try:
            if self.format == 'lerobot':
                info = json.loads((lerobot_metadata(self.path) / 'info.json').read_text())
                result.update(episodes=info.get('total_episodes'), frames=info.get('total_frames'),
                              fps=info.get('fps'), robot=info.get('robot_type'),
                              version=info.get('codebase_version', 'unknown'))
            elif (self.path / 'conversion_meta.json').is_file():
                info = json.loads((self.path / 'conversion_meta.json').read_text())
                label = info.get('frame_labels', {}).get('is_intervention', {})
                frames = (label['true_frame_count'] + label['false_frame_count']
                          if 'true_frame_count' in label and 'false_frame_count' in label else None)
                result.update(episodes=info.get('converted_episode_count'), frames=frames,
                              fps=info.get('fps'), robot=info.get('robot_profile'))
        except (OSError, ValueError, TypeError) as exc:
            result['error'] = str(exc)
        return result


def detect(path: Path):
    if (path / 'data.kvdb').is_file() and (path / 'label.pkl').is_file():
        return 'kvdb'
    if (lerobot_metadata(path) / 'info.json').is_file():
        return 'lerobot'
    return None


def discover(root: Path, max_depth=6):
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f'Dataset directory does not exist: {root}')
    found, errors = [], []
    skip = {'.git', '.venv', 'venv', '__pycache__', '.pytest_cache', 'node_modules'}
    def onerror(exc):
        errors.append(str(exc))
    for directory, children, _ in os.walk(root, followlinks=False, onerror=onerror):
        path = Path(directory)
        relative = path.relative_to(root)
        kind = detect(path)
        if kind:
            identity = hashlib.sha256(str(path).encode()).hexdigest()[:16]
            found.append(DatasetRef(identity, path, kind, str(relative)))
            children[:] = []
        elif len(relative.parts) >= max_depth:
            if children:
                errors.append(f'Maximum discovery depth {max_depth} reached: {path}')
            children[:] = []
        else:
            children[:] = sorted(n for n in children if n not in skip and not n.startswith('.'))
    return sorted(found, key=lambda item: str(item.path)), errors
