"""Normalize on-disk LeRobot and split-to-KVDB datasets without training code."""
from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import pickle
import struct

import av
import lz4.frame
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .catalog import DatasetRef, lerobot_metadata, metadata_directories
from .media import FileSlice, VideoRef, jpeg


def json_safe(value):
    if value is pd.NA or value is pd.NaT: return None
    if hasattr(value, 'as_py'): return json_safe(value.as_py())
    if isinstance(value, np.ndarray): return json_safe(value.tolist())
    if isinstance(value, np.generic): return json_safe(value.item())
    if isinstance(value, float) and not np.isfinite(value): return None
    if isinstance(value, dict): return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [json_safe(v) for v in value]
    if isinstance(value, Path): return str(value)
    return value


def binary(value):
    if value is None or value is pd.NA: return None
    if hasattr(value, 'as_py'): value = value.as_py()
    array = np.asarray(value)
    if array.size != 1: return None
    value = array.reshape(-1)[0]
    if value is pd.NA or value is pd.NaT: return None
    if isinstance(value, (str, np.str_)):
        return {'true': True, 'false': False, 'success': True, 'failed': False}.get(value.lower())
    if value in (True, 1): return True
    if value in (False, 0): return False
    return None


def issue(message, severity='warning', row=None, code='data'):
    return dict(message=message, severity=severity, row=row, code=code)


def safe_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f'Metadata path leaves the dataset directory: {relative}')
    return path


def feature_names(raw, dimension, prefix):
    return [str(name) for name in raw] if isinstance(raw, list) and len(raw) == dimension else [f'{prefix}[{i}]' for i in range(dimension)]


def camera_order(names):
    preferred = {'left_wrist': 0, 'top': 1, 'right_wrist': 2}
    return sorted(names, key=lambda name: (preferred.get(name.rsplit('.',1)[-1],3),name))


def vectors(values, length):
    if values is None: return np.empty((length, 0), dtype=float)
    if not length: return np.empty((0, 0), dtype=float)
    result = np.stack([np.asarray(value, dtype=float).reshape(-1) for value in values])
    if result.ndim != 2 or len(result) != length: raise ValueError('Inconsistent vector dimensions')
    return result


def stats(matrix, names):
    result = []
    for index, name in enumerate(names):
        column = matrix[:, index]
        finite = column[np.isfinite(column)]
        item = dict(name=name, finite=len(finite), nonfinite=int(len(column)-len(finite)),
                    min=None, max=None, mean=None, std=None, histogram=dict(edges=[], counts=[]))
        if len(finite):
            counts, edges = np.histogram(finite, bins=min(24, max(1, int(np.sqrt(len(finite))))))
            item.update(min=float(finite.min()), max=float(finite.max()), mean=float(finite.mean()),
                        std=float(finite.std()), histogram=dict(edges=edges.tolist(), counts=counts.tolist()))
        result.append(item)
    return result


@dataclass
class Episode:
    id: int
    state: np.ndarray
    action: np.ndarray
    state_names: list[str]
    action_names: list[str]
    timestamps: np.ndarray
    frame_indices: np.ndarray
    indices: np.ndarray
    flags: dict
    cameras: list[str]
    videos: dict[str, VideoRef]
    success: bool | None
    task: str
    expected: int
    fps: float
    raw: object = None
    issues: list = field(default_factory=list)
    object_id: object = None
    grounding_views: dict = field(default_factory=dict)
    grounding_by_mode: dict = field(default_factory=dict)

    @property
    def grounding_view(self):
        return self.grounding_views.get('track')

    @property
    def grounding_boxes(self):
        return self.grounding_by_mode.get('track', {})

    @property
    def length(self): return len(self.state)

    def check(self):
        n = self.length
        if n != self.expected: self.issues.append(issue(f'元数据 {self.expected} 帧，实际读取 {n} 帧', 'error'))
        if not n: self.issues.append(issue('空 episode', 'error')); return self
        if not self.state.shape[1]: self.issues.append(issue('未提供状态向量'))
        if not self.action.shape[1]: self.issues.append(issue('未提供独立记录的动作向量'))
        for name, array in [('状态', self.state), ('动作', self.action)]:
            bad = np.argwhere(~np.isfinite(array))
            if len(bad): self.issues.append(issue(f'{name}包含 {len(bad)} 个 NaN/Inf', 'error', int(bad[0, 0]), 'nonfinite'))
        bad = np.flatnonzero(self.frame_indices != np.arange(n))
        if len(bad): self.issues.append(issue('episode 内 frame_index 与从 0 开始的连续帧号不同', 'warning', int(bad[0]), 'frame_index'))
        invalid = np.flatnonzero(~np.isfinite(self.indices) | (self.indices < 0) | (self.indices != np.floor(self.indices)))
        if len(invalid): self.issues.append(issue('视频引用索引含负数、非整数或非有限值', 'error', int(invalid[0]), 'video_index'))
        if len(self.timestamps) > 1 and np.any(np.diff(self.timestamps) < 0):
            self.issues.append(issue('时间戳倒序', 'error', int(np.flatnonzero(np.diff(self.timestamps) < 0)[0] + 1)))
        aliases = [name for name in ['intervene_flag', 'intervention', 'complementary_info.is_intervention', 'is_intervention'] if name in self.flags]
        if len(aliases) > 1:
            first = [binary(v) for v in self.flags[aliases[0]]]
            if any(first != [binary(v) for v in self.flags[name]] for name in aliases[1:]):
                self.issues.append(issue('干预标签的多个别名不一致', 'error', code='intervention'))
        if self.success is None: self.issues.append(issue('缺少有效的 episode 成功标签，显示为未知'))
        common = [name for name in self.state_names if name in self.action_names]
        if common and len(common) == len(self.state_names) == len(self.action_names):
            aligned = self.action[:, [self.action_names.index(name) for name in self.state_names]]
            if np.array_equal(self.state, aligned):
                self.issues.append(issue('整条 action 与同帧 state 精确相同，请核对命令的采集来源', code='action_copy'))
        return self

    def detail(self):
        positions = np.unique(np.linspace(0, self.length-1, min(self.length, 1200), dtype=int)) if self.length else np.array([], dtype=int)
        return dict(id=self.id, frames=self.length, expected_frames=self.expected, fps=self.fps,
                    object_id=self.object_id, grounding_view=self.grounding_view, grounding_views=self.grounding_views,
                    success=self.success, task=self.task, cameras=self.cameras, rows=positions,
                    timestamps=self.timestamps[positions], state=self.state[positions], action=self.action[positions],
                    state_names=self.state_names, action_names=self.action_names,
                    state_stats=stats(self.state, self.state_names), action_stats=stats(self.action, self.action_names),
                    issues=self.issues, flags={name: {'true': sum(binary(v) is True for v in values),
                                                    'false': sum(binary(v) is False for v in values),
                                                    'unknown': sum(binary(v) is None for v in values)}
                                              for name, values in self.flags.items()},
                    curve_sampled=len(positions) != self.length)

    def row(self, position):
        if not 0 <= position < self.length: raise IndexError('Frame row outside episode')
        result = dict(row=position, frame_index=self.frame_indices[position], index=self.indices[position],
                      object_id=self.object_id,
                      timestamp=self.timestamps[position], episode_success=self.success,
                      state=self.state[position], action=self.action[position],
                      flags={name: values[position] for name, values in self.flags.items()})
        if self.grounding_views:
            frame = self.frame_indices[position]
            layers = {mode: boxes.get(frame, []) for mode, boxes in self.grounding_by_mode.items()}
            result['grounding_boxes_by_mode'] = layers
            if 'track' in layers:
                result['grounding_boxes'] = layers['track']
        if isinstance(self.raw, list): result['pose'] = self.raw[position]
        elif isinstance(self.raw, pd.DataFrame):
            result['fields'] = {name: value for name, value in self.raw.iloc[position].items()
                                if not name.startswith('observation.images.') and name not in ['observation.state','action']}
        return result


class Adapter:
    def __init__(self, ref):
        self.ref, self.root = ref, ref.path
        self.watched, self.issues, self.notes = {}, [], []

    def watch(self, path):
        stat = path.stat()
        signature = (stat.st_size, stat.st_mtime_ns)
        if path in self.watched and self.watched[path] != signature:
            raise RuntimeError('源数据已变化，请点击刷新目录后重新选择数据集')
        self.watched[path] = signature
        return path

    def check_unchanged(self):
        for path in list(self.watched): self.watch(path)

    def read_json(self, relative, default=None):
        path = safe_path(self.root, relative)
        return json.loads(self.watch(path).read_text()) if path.exists() else default

    def describe(self):
        return {
            **self.ref.summary(), 'episodes': self.episodes, 'issues': self.issues,
            'notes': self.notes, 'fps': self.fps, 'metadata': self.metadata}

    def frame(self, data, row, camera, cache):
        if not 0 <= row < data.length: raise IndexError('Frame row outside episode')
        if camera not in data.cameras: raise KeyError('Unknown camera')
        if camera not in data.videos: raise FileNotFoundError(f'Missing video for {camera}')
        ref = data.videos[camera]
        self.watch(ref.path)
        if self.ref.format == 'kvdb':
            index = float(data.indices[row])
            if not np.isfinite(index) or index < 0 or not index.is_integer(): raise ValueError('Invalid video index')
            return cache.frame(ref, 0, int(index))
        return cache.frame(ref, float(data.timestamps[row]))


class LeRobotAdapter(Adapter):
    def __init__(self, ref):
        super().__init__(ref)
        meta = lerobot_metadata(self.root)
        self.metadata = json.loads(self.watch(safe_path(meta, 'info.json')).read_text())
        info = self.metadata
        self.fps = float(info.get('fps', 30))
        if self.fps <= 0: raise ValueError('fps must be positive')
        self.features = info.get('features', {})
        self.cameras = camera_order([name for name, feature in self.features.items() if feature.get('dtype') in ['video', 'image']])
        paths = sorted(meta.glob('episodes/chunk-*/file-*.parquet'))
        records = []
        if paths:
            for path in paths:
                self.watch(path)
                schema = pq.read_schema(path).names
                columns = [name for name in schema if not name.startswith('stats/')]
                records.extend(pq.read_table(path, columns=columns).to_pylist())
        else:
            path = self.watch(meta / 'episodes.jsonl')
            records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        self.records = {}
        self.episodes = []
        for record in sorted(records, key=lambda r: int(r['episode_index'])):
            identity = int(record['episode_index'])
            if identity in self.records: raise ValueError(f'Duplicate episode id: {identity}')
            self.records[identity] = record
            tasks = record.get('tasks') or []
            task = ' / '.join(map(str, tasks)) if isinstance(tasks, list) else str(tasks)
            self.episodes.append(dict(id=identity, frames=int(record['length']), task=task,
                                      object_id=record.get('object_id'),
                                      success=binary(record.get('is_success', record.get('episode_success')))))
        if len(records) != info.get('total_episodes', len(records)):
            self.issues.append(issue('info.json 的 episode 数与索引表不同', 'error'))
        if not any(ep['task'].strip() for ep in self.episodes): self.notes.append('任务文本为空；页面不会补造语言任务。')
        self.notes.append('相机按 episode 的视频起始偏移 + 行时间戳定位；多个 episode 可以共享同一 MP4。')
        contract = self.read_json('dataset_contract.json')
        if contract: self.notes.append(json.dumps(contract, ensure_ascii=False))

    def load_grounding(self, episode):
        filename = f'graspable_aabbs_episode_{episode.id:06d}.parquet'
        sources = {
            'track': ('grounding_gt_track.parquet', 'graspable_aabbs_v2.parquet', 'graspable_aabbs.parquet', filename),
            'sf': ('grounding_gt_sf.parquet', 'graspable_aabbs_sf.parquet'),
            'fix': ('grounding_gt_final.parquet', 'graspable_aabbs_fix.parquet'),
        }
        for mode, names in sources.items():
            try:
                self.load_grounding_layer(episode, mode, names, filename)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                episode.issues.append(issue(f'Grounding GT ({mode}) 读取失败：{exc}', code='grounding'))

    def load_grounding_layer(self, episode, mode, names, episode_filename):
        columns = ['frame_index', 'object_id', 'object_class', 'bbox_xyxy', 'is_valid']
        for name in names:
            for directory in metadata_directories(self.root):
                path = safe_path(directory, name)
                if path.is_file():
                    table = pq.read_table(self.watch(path), columns=columns,
                                          filters=[('episode_index', '=', episode.id)])
                    if len(table) or name == episode_filename:
                        break
            else:
                continue
            break
        else:
            return
        table = table.filter(table['is_valid'])
        info = json.loads((table.schema.metadata or {}).get(b'gpp.graspable_aabbs', b'{}'))
        camera = info.get('camera', 'observation.images.top')
        if camera not in episode.cameras:
            raise ValueError(f'标注相机不存在：{camera}')
        shape = self.features[camera].get('shape', [])
        height = info.get('height') or (shape[0] if len(shape) >= 2 else 0)
        width = info.get('width') or (shape[1] if len(shape) >= 2 else 0)
        if not (width > 0 and height > 0):
            raise ValueError('缺少标注原图尺寸')
        boxes = {}
        for row in table.to_pylist():
            x, y, right, bottom = row['bbox_xyxy']
            if 0 <= x < right <= width and 0 <= y < bottom <= height:
                boxes.setdefault(row['frame_index'], []).append(
                    dict(id=row['object_id'], label=row['object_class'], xyxy=row['bbox_xyxy']))
        episode.grounding_by_mode[mode] = boxes
        episode.grounding_views[mode] = dict(camera=camera, width=width, height=height)

    def path_for(self, record, kind, camera=None):
        identity = int(record['episode_index'])
        chunk = identity // int(self.metadata.get('chunks_size', 1000))
        prefix = f'videos/{camera}' if kind == 'video' else 'data'
        values = dict(episode_index=identity, episode_chunk=chunk,
                      chunk_index=int(record.get(prefix+'/chunk_index', chunk)),
                      file_index=int(record.get(prefix+'/file_index', 0)), video_key=camera)
        default = ('data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet' if kind == 'data' else
                   'videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4')
        return safe_path(self.root, self.metadata.get(kind+'_path', default).format(**values))

    def load(self, identity):
        record = self.records[identity]
        path = self.watch(self.path_for(record, 'data'))
        columns = pq.read_schema(path).names
        filters = [('episode_index', '=', identity)] if 'episode_index' in columns else None
        rows = pd.read_parquet(path, filters=filters)
        if 'frame_index' in rows: rows = rows.sort_values('frame_index')
        rows = rows.reset_index(drop=True)
        n = len(rows)
        state = vectors(rows['observation.state'] if 'observation.state' in rows else None, n)
        action = vectors(rows['action'] if 'action' in rows else None, n)
        snames = feature_names(self.features.get('observation.state', {}).get('names'), state.shape[1], 'state')
        anames = feature_names(self.features.get('action', {}).get('names'), action.shape[1], 'action')
        flags = {name: rows[name].to_numpy() for name in rows.columns
                 if name in ['is_success', 'done', 'intervention', 'intervene_flag', 'is_intervention',
                             'complementary_info.is_intervention', 'advantage']}
        videos, problems = {}, []
        for camera in self.cameras:
            if self.features[camera]['dtype'] != 'video': continue
            video = self.path_for(record, 'video', camera)
            if video.is_file(): videos[camera] = VideoRef(video, start=float(record.get(f'videos/{camera}/from_timestamp', 0)))
            else: problems.append(issue(f'缺少视频：{camera}', 'error', code='missing_video'))
        summary = next(ep for ep in self.episodes if ep['id'] == identity)
        success = binary(rows.is_success.iloc[-1]) if n and 'is_success' in rows else summary['success']
        if summary['success'] is not None and success != summary['success']:
            problems.append(issue('episode 元数据与末帧 is_success 不一致', 'warning', n-1, 'success'))
        episode = Episode(identity, state, action, snames, anames,
                       rows.timestamp.to_numpy(dtype=float) if 'timestamp' in rows else np.arange(n)/self.fps,
                       rows.frame_index.to_numpy(dtype=float) if 'frame_index' in rows else np.arange(n),
                       rows['index'].to_numpy(dtype=float) if 'index' in rows else np.arange(n,dtype=float), flags, self.cameras, videos, success,
                       summary['task'], int(record['length']), self.fps, rows, problems,
                       object_id=record.get('object_id')).check()
        self.load_grounding(episode)
        return episode

    def frame(self, data, row, camera, cache):
        if camera in self.features and self.features[camera].get('dtype') == 'image':
            if not 0 <= row < data.length: raise IndexError('Frame row outside episode')
            value = data.raw.iloc[row][camera]
            if isinstance(value, dict):
                source = io.BytesIO(value['bytes']) if value.get('bytes') else str(safe_path(self.root, value['path']))
                with av.open(source) as container: return jpeg(next(container.decode(video=0)))
            image = np.asarray(value, dtype=np.uint8)
            return jpeg(av.VideoFrame.from_ndarray(image, format='rgb24'))
        return super().frame(data, row, camera, cache)


def scan_kvdb(path):
    offsets, size = {}, path.stat().st_size
    with path.open('rb') as handle:
        while handle.tell() < size:
            raw = handle.read(8)
            if len(raw) != 8: raise ValueError('Truncated KVDB key length')
            length = struct.unpack('<Q', raw)[0]
            if not 0 < length <= 65536: raise ValueError('Invalid KVDB key length')
            key_bytes = handle.read(length)
            if len(key_bytes) != length: raise ValueError('Truncated KVDB key')
            key = key_bytes.decode('utf8')
            raw = handle.read(8)
            if len(raw) != 8: raise ValueError('Truncated KVDB payload length')
            value_length = struct.unpack('<Q', raw)[0]
            position = handle.tell()
            if position + value_length > size: raise ValueError(f'Truncated KVDB payload: {key}')
            if key in offsets: raise ValueError(f'Duplicate KVDB key: {key}')
            offsets[key] = (position, value_length)
            handle.seek(value_length, 1)
    return offsets


class KVDBAdapter(Adapter):
    def __init__(self, ref):
        super().__init__(ref)
        self.metadata = self.read_json('conversion_meta.json', {})
        label_path = self.watch(self.root / 'label.pkl')
        payload = label_path.read_bytes()
        if payload.startswith(b'\x04\x22\x4d\x18'): payload = lz4.frame.decompress(payload)
        labels = pickle.loads(payload)
        if isinstance(labels, dict) and 'episodes' in labels: labels = labels['episodes']
        if not isinstance(labels, (list, tuple, np.ndarray)): raise ValueError('label.pkl must contain an episode list')
        self.labels = {int(label.get('episode_index', i)): label for i, label in enumerate(labels)}
        if len(self.labels) != len(labels): raise ValueError('Duplicate label episode id')
        self.video = self.watch(self.root / 'data.kvdb')
        self.offsets = scan_kvdb(self.video)
        self.cameras = camera_order({key.rsplit('/',1)[0] for key in self.offsets if '/' in key})
        if not self.cameras: self.issues.append(issue('KVDB 中没有相机视频键', 'error'))
        fps = self.metadata.get('fps')
        if not fps and self.offsets:
            offset, length = next(iter(self.offsets.values()))
            with FileSlice(self.video, offset, length) as source:
                with av.open(source) as container: fps = float(container.streams.video[0].average_rate or 30)
            self.notes.append('标签没有明确采样率；时间轴按首个视频 FPS 估算，不代表已验证标签时间。')
        self.fps = float(fps or 30)
        if self.fps <= 0: raise ValueError('fps must be positive')
        self.episodes = [dict(id=i, frames=len(label.get('pose', [])), task=str(label.get('task', '')),
                              object_id=label.get('object_id'),
                              success=binary(label.get('is_success'))) for i,label in sorted(self.labels.items())]
        self.notes.append('按 label.index 引用视频帧；joint_state / act_joint_state 优先保留完整维度。')
        semantics = self.metadata.get('pose_labels', {}).get('gripper_scalar_semantics')
        if semantics: self.notes.append(semantics)
        contract = self.read_json('dataset_contract.json')
        if contract: self.notes.append(json.dumps(contract, ensure_ascii=False))

    def load(self, identity):
        label = self.labels[identity]
        poses = label.get('pose', [])
        n = len(poses)
        snames, anames = [], []
        problems = []
        if n and 'joint_state' in poses[0]:
            state = vectors([p['joint_state'] for p in poses], n)
            snames = feature_names(self.metadata.get('feature_layout', {}).get('observation.state'), state.shape[1], 'joint_state')
        else:
            fields = [('left_pos',3),('left_rot',6),('left_claw',1),('right_pos',3),('right_rot',6),('right_claw',1)]
            available = [(key,dim) for key,dim in fields if n and key in poses[0]]
            state = vectors([np.concatenate([np.asarray(p[key]).reshape(-1) for key,_ in available]) for p in poses], n) if available else vectors(None,n)
            snames = [f'{key}[{i}]' for key,dim in available for i in range(dim)]
            problems.append(issue('旧式 EEF 标签：展示原始 pose 字段，夹爪值的实测/指令语义以数据契约为准', 'info'))
        if n and 'act_joint_state' in poses[0]:
            action = vectors([p['act_joint_state'] for p in poses],n)
            anames = feature_names(self.metadata.get('feature_layout', {}).get('action'),action.shape[1],'act_joint_state')
        else:
            fields = ['act_left_pos','act_left_rot','act_right_pos','act_right_rot']
            available = [key for key in fields if n and key in poses[0]]
            action = vectors([np.concatenate([np.asarray(p[key]).reshape(-1) for key in available]) for p in poses],n) if available else vectors(None,n)
            anames = [f'{key}[{i}]' for key in available for i in range(np.asarray(poses[0][key]).size)]
        indices = np.asarray([float(v.as_py() if hasattr(v,'as_py') else v) for v in label.get('index',range(n))])
        if len(indices) != n: raise ValueError('label.index length differs from pose length')
        flags = {}
        for name in ['is_intervention','intervene_flag','intervention','advantage','done']:
            if name in label:
                values = np.asarray(label[name]).reshape(-1)
                if len(values) == n: flags[name] = values
                else: problems.append(issue(f'{name} 长度与 pose 不一致', 'error'))
        videos = {}
        for camera in self.cameras:
            key = f'{camera}/{identity:04d}'
            pair = self.offsets.get(key)
            if pair is None:
                # Accept alternate numeric padding while preserving the stored key.
                matches = [value for name,value in self.offsets.items()
                           if name.rsplit('/',1)[0] == camera and name.rsplit('/',1)[-1].isdigit()
                           and int(name.rsplit('/',1)[-1]) == identity]
                pair = matches[0] if len(matches) == 1 else None
            if pair: videos[camera] = VideoRef(self.video,*pair)
            else: problems.append(issue(f'缺少 {camera} 的 episode {identity} 视频', 'error', code='missing_video'))
        return Episode(identity,state,action,snames,anames,np.arange(n)/self.fps,np.arange(n),indices,
                       flags,self.cameras,videos,binary(label.get('is_success')),str(label.get('task','')),
                       n,self.fps,poses,problems,object_id=label.get('object_id')).check()


def open_adapter(ref: DatasetRef):
    return LeRobotAdapter(ref) if ref.format == 'lerobot' else KVDBAdapter(ref)
