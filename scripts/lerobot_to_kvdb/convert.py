#!/usr/bin/env python3
"""Convert an ATOM or OpenArm LeRobot v3 dataset to split_to_kvdb-style KVDB.

The output layout matches the existing QRDF conversion tooling:

    output_dir/
      data.kvdb
      label.pkl
      conversion_meta.json
      segments/{top,left_wrist,right_wrist}/{episode:04d}.mp4

`data.kvdb` stores one length-prefixed mp4 value for each
`{camera}/{episode:04d}` key. `label.pkl` is an lz4-compressed pickle whose
episodes contain local frame indices, per-frame robot pose dictionaries, a
frame-level ``is_intervention`` boolean array, and an episode-level
``is_success`` boolean.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import pickle
import shutil
import struct
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import lz4.frame
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

KVDB_FILE = "data.kvdb"
LABEL_FILE = "label.pkl"
CONVERSION_META_FILE = "conversion_meta.json"
URDF_DIR = Path(__file__).resolve().parent / "urdf"
PIPER_LINK6_URDF = "piperx_bimanual_gyh.urdf"
SEGMENTS_DIR = "segments"
KVDB_CAMERAS = ["top", "left_wrist", "right_wrist"]
O6_DIGITS = ("thumb_flex", "thumb_sway", "index", "middle", "ring", "little")
SUCCESS_COLUMN = "is_success"
INTERVENTION_COLUMN = "is_intervention"
INTERVENTION_SOURCE_COLUMNS = (
    "intervene_flag",
    "intervention",
    "complementary_info.is_intervention",
)
HUMAN_DEMO_SUCCESS_POLICY = "human_demo_success"
HUMAN_DEMO_INTERVENTION_POLICY = "human_demo_no_policy_takeover"
MISSING_SUCCESS_POLICIES = (HUMAN_DEMO_SUCCESS_POLICY, "error")
MISSING_INTERVENTION_POLICIES = (HUMAN_DEMO_INTERVENTION_POLICY, "error")
CONVERSION_SCHEMA_VERSION = 2
EXPECTED_POSE_KEYS = {
    "left_pos",
    "left_rot",
    "left_claw",
    "right_pos",
    "right_rot",
    "right_claw",
    "act_left_pos",
    "act_left_rot",
    "act_right_pos",
    "act_right_rot",
    "joint_state",
    "act_joint_state",
}
POSE_SHAPES = {
    "left_pos": 3,
    "left_rot": 6,
    "right_pos": 3,
    "right_rot": 6,
    "act_left_pos": 3,
    "act_left_rot": 6,
    "act_right_pos": 3,
    "act_right_rot": 6,
}


@dataclass(frozen=True)
class ArmProfile:
    input_joint_features: tuple[str, ...]
    gripper_feature: str
    urdf_joint_names: tuple[str, ...]
    base_link: str
    end_link: str


@dataclass(frozen=True)
class RobotProfile:
    name: str
    robot_types: tuple[str, ...]
    joint_unit: str
    gripper_label_source: str
    left: ArmProfile
    right: ArmProfile
    camera_map: dict[str, str]
    camera_map_alternatives: tuple[dict[str, str], ...] = ()

    @property
    def radians_per_input_unit(self) -> float:
        if self.joint_unit == "radians":
            return 1.0
        if self.joint_unit == "degrees":
            return float(np.pi / 180.0)
        raise ValueError(f"Unsupported joint unit: {self.joint_unit}")


ATOM_PROFILE = RobotProfile(
    name="atom",
    robot_types=("atom", "atom_follower", "bi_atom_follower"),
    joint_unit="radians",
    gripper_label_source="action",
    left=ArmProfile(
        input_joint_features=(
            "left_shoulder_pitch_joint.pos",
            "left_shoulder_roll_joint.pos",
            "left_shoulder_yaw_joint.pos",
            "left_elbow_pitch_joint.pos",
            "left_elbow_roll_joint.pos",
            "left_wrist_pitch_joint.pos",
            "left_wrist_roll_joint.pos",
        ),
        gripper_feature="left_gripper.pos",
        urdf_joint_names=(
            "left_shoulder_pitch_joint",
            "left_shoulder_roll_joint",
            "left_shoulder_yaw_joint",
            "left_elbow_pitch_joint",
            "left_elbow_roll_joint",
            "left_wirst_pitch_joint",
            "left_wirst_yaw_joint",
        ),
        base_link="torso_yaw_Link",
        end_link="left_wirst_yaw_Link",
    ),
    right=ArmProfile(
        input_joint_features=(
            "right_shoulder_pitch_joint.pos",
            "right_shoulder_roll_joint.pos",
            "right_shoulder_yaw_joint.pos",
            "right_elbow_pitch_joint.pos",
            "right_elbow_roll_joint.pos",
            "right_wrist_pitch_joint.pos",
            "right_wrist_roll_joint.pos",
        ),
        gripper_feature="right_gripper.pos",
        urdf_joint_names=(
            "right_shoulder_pitch_joint",
            "right_shoulder_roll_joint",
            "right_shoulder_yaw_joint",
            "right_elbow_pitch_joint",
            "right_elbow_roll_joint",
            "right_wirst_pitch_joint",
            "right_wirst_yaw_joint",
        ),
        base_link="torso_yaw_Link",
        end_link="right_wirst_yaw_Link",
    ),
    camera_map={
        "observation.images.top": "top",
        "observation.images.left_wrist": "left_wrist",
        "observation.images.right_wrist": "right_wrist",
    },
)

OPENARM_PROFILE = RobotProfile(
    name="openarm",
    robot_types=("openarm", "openarm_follower", "bi_openarm_follower"),
    joint_unit="degrees",
    gripper_label_source="action",
    left=ArmProfile(
        input_joint_features=tuple(f"left_joint_{index}.pos" for index in range(1, 8)),
        gripper_feature="left_gripper.pos",
        urdf_joint_names=tuple(f"openarm_left_joint{index}" for index in range(1, 8)),
        base_link="openarm_body_link0",
        end_link="openarm_left_link7",
    ),
    right=ArmProfile(
        input_joint_features=tuple(f"right_joint_{index}.pos" for index in range(1, 8)),
        gripper_feature="right_gripper.pos",
        urdf_joint_names=tuple(f"openarm_right_joint{index}" for index in range(1, 8)),
        base_link="openarm_body_link0",
        end_link="openarm_right_link7",
    ),
    camera_map={
        "observation.images.head": "top",
        "observation.images.left": "left_wrist",
        "observation.images.right": "right_wrist",
    },
)

PIPER_NATIVE_CAMERA_MAP = {
    "observation.images.head": "top",
    "observation.images.left_wrist": "left_wrist",
    "observation.images.right_wrist": "right_wrist",
}

PIPERX_PROFILE = RobotProfile(
    name="piperx",
    robot_types=(
        "bi_piper_follower",
        "bi_piperx_follower",
    ),
    joint_unit="degrees",
    gripper_label_source="action",
    left=ArmProfile(
        input_joint_features=tuple(f"left_joint_{index}.pos" for index in range(1, 7)),
        gripper_feature="left_gripper.pos",
        urdf_joint_names=tuple(f"left_joint_{index}" for index in range(1, 7)),
        base_link="piperx_dual_root",
        end_link="left_ee_link",
    ),
    right=ArmProfile(
        input_joint_features=tuple(f"right_joint_{index}.pos" for index in range(1, 7)),
        gripper_feature="right_gripper.pos",
        urdf_joint_names=tuple(f"right_joint_{index}" for index in range(1, 7)),
        base_link="piperx_dual_root",
        end_link="right_ee_link",
    ),
    camera_map={
        "observation.images.head_cam": "top",
        "observation.images.left_cam": "left_wrist",
        "observation.images.right_cam": "right_wrist",
    },
    camera_map_alternatives=(PIPER_NATIVE_CAMERA_MAP,),
)

# Both profiles read the same recorder fields. The URDF selects the FK chain.
# 两份配置读取相同的录制字段，所选 URDF 决定使用哪条正运动学链。
PIPER_LINK6_PROFILE = replace(
    PIPERX_PROFILE,
    name="piper",
    robot_types=("bi_piper_native",),
    left=replace(
        PIPERX_PROFILE.left,
        urdf_joint_names=tuple(f"left_joint{index}" for index in range(1, 7)),
        base_link="world",
        end_link="left_Link6",
    ),
    right=replace(
        PIPERX_PROFILE.right,
        urdf_joint_names=tuple(f"right_joint{index}" for index in range(1, 7)),
        base_link="world",
        end_link="right_Link6",
    ),
    camera_map=PIPER_NATIVE_CAMERA_MAP,
    camera_map_alternatives=(),
)

ROBOT_PROFILES = {profile.name: profile for profile in (ATOM_PROFILE, OPENARM_PROFILE, PIPERX_PROFILE)}


def rot_x(angle: float) -> np.ndarray:
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]], dtype=np.float64)


def rot_y(angle: float) -> np.ndarray:
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]], dtype=np.float64)


def rot_z(angle: float) -> np.ndarray:
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]], dtype=np.float64)


def rpy_to_rot(roll: float, pitch: float, yaw: float) -> np.ndarray:
    return rot_z(yaw) @ rot_y(pitch) @ rot_x(roll)


def make_transform(xyz: list[float], rpy: list[float]) -> np.ndarray:
    transform = np.eye(4, dtype=np.float64)
    transform[:3, :3] = rpy_to_rot(*rpy)
    transform[:3, 3] = xyz
    return transform


def rot_axis_angle(axis: list[float], angle: float) -> np.ndarray:
    axis_arr = np.asarray(axis, dtype=np.float64)
    axis_arr = axis_arr / np.linalg.norm(axis_arr)
    k = np.array(
        [
            [0, -axis_arr[2], axis_arr[1]],
            [axis_arr[2], 0, -axis_arr[0]],
            [-axis_arr[1], axis_arr[0], 0],
        ],
        dtype=np.float64,
    )
    return np.eye(3, dtype=np.float64) + np.sin(angle) * k + (1 - np.cos(angle)) * (k @ k)


@dataclass(frozen=True)
class Joint:
    name: str
    joint_type: str
    parent: str
    child: str
    origin: np.ndarray
    axis: list[float]


class URDFFK:
    """Minimal URDF tree FK engine for revolute, continuous, and fixed joints."""

    def __init__(self, urdf_path: Path) -> None:
        self.joints: dict[str, Joint] = {}
        self.joint_by_child: dict[str, Joint] = {}
        self._parse_urdf(urdf_path)

    def _parse_urdf(self, urdf_path: Path) -> None:
        root = ET.parse(urdf_path).getroot()
        for joint_elem in root.iter("joint"):
            name = str(joint_elem.get("name"))
            joint_type = str(joint_elem.get("type"))
            parent_elem = joint_elem.find("parent")
            child_elem = joint_elem.find("child")
            origin_elem = joint_elem.find("origin")
            axis_elem = joint_elem.find("axis")
            xyz = (
                [float(value) for value in origin_elem.get("xyz", "0 0 0").split()]
                if origin_elem is not None
                else [0.0, 0.0, 0.0]
            )
            rpy = (
                [float(value) for value in origin_elem.get("rpy", "0 0 0").split()]
                if origin_elem is not None
                else [0.0, 0.0, 0.0]
            )
            axis = (
                [float(value) for value in axis_elem.get("xyz", "0 0 1").split()]
                if axis_elem is not None
                else [0.0, 0.0, 1.0]
            )
            joint = Joint(
                name=name,
                joint_type=joint_type,
                parent=parent_elem.get("link") if parent_elem is not None else "",
                child=child_elem.get("link") if child_elem is not None else "",
                origin=make_transform(xyz, rpy),
                axis=axis,
            )
            if joint.child in self.joint_by_child:
                raise ValueError(f"URDF child link {joint.child!r} has more than one parent joint")
            self.joints[name] = joint
            self.joint_by_child[joint.child] = joint

    def link_chain(self, base_link: str, end_link: str) -> list[Joint]:
        chain = []
        current_link = end_link
        visited = set()
        while current_link != base_link:
            if current_link in visited:
                raise ValueError(f"URDF cycle while resolving {base_link!r} -> {end_link!r}")
            visited.add(current_link)
            joint = self.joint_by_child.get(current_link)
            if joint is None:
                raise ValueError(
                    f"No URDF chain from {base_link!r} to {end_link!r}; stopped at {current_link!r}"
                )
            chain.append(joint)
            current_link = joint.parent
        return list(reversed(chain))

    def link_fk(self, base_link: str, end_link: str, values: dict[str, float]) -> np.ndarray:
        transform = np.eye(4, dtype=np.float64)
        for joint in self.link_chain(base_link, end_link):
            transform = transform @ joint.origin
            if joint.joint_type in {"revolute", "continuous"}:
                if joint.name not in values:
                    raise ValueError(f"Missing value for movable URDF joint {joint.name!r}")
                angle = float(values[joint.name])
                rot = np.eye(4, dtype=np.float64)
                rot[:3, :3] = rot_axis_angle(joint.axis, angle)
                transform = transform @ rot
            elif joint.joint_type == "prismatic":
                if joint.name not in values:
                    raise ValueError(f"Missing value for movable URDF joint {joint.name!r}")
                translation = np.eye(4, dtype=np.float64)
                translation[:3, 3] = np.asarray(joint.axis, dtype=np.float64) * float(values[joint.name])
                transform = transform @ translation
            elif joint.joint_type != "fixed":
                raise ValueError(f"Unsupported URDF joint type {joint.joint_type!r} for {joint.name!r}")
        return transform


@dataclass(frozen=True)
class VideoJob:
    episode_index: int
    source_video: Path
    start_frame: int
    length: int
    output_video: Path

    @property
    def end_frame(self) -> int:
        return self.start_frame + self.length


class VideoSegmentEncoder:
    def __init__(
        self,
        output_path: Path,
        *,
        fps: int | Fraction,
        codec: str,
        crf: int,
        gop: int,
        preset: str,
    ) -> None:
        self.output_path = output_path
        self.fps = fps
        self.codec = codec
        self.crf = crf
        self.gop = gop
        self.preset = preset
        self.container: av.container.OutputContainer | None = None
        self.stream: av.video.stream.VideoStream | None = None
        self.count = 0

    def write(self, frame: av.VideoFrame) -> None:
        if self.container is None:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            self.container = av.open(str(self.output_path), "w", format="mp4")
            self.stream = self.container.add_stream(self.codec, rate=self.fps)
            self.stream.width = frame.width
            self.stream.height = frame.height
            self.stream.pix_fmt = "yuv420p"
            if self.codec in {"libx264", "h264"}:
                self.stream.options = {
                    "crf": str(self.crf),
                    "preset": self.preset,
                    "g": str(self.gop),
                    "keyint_min": str(self.gop),
                    "scenecut": "0",
                }
        assert self.container is not None
        assert self.stream is not None
        encoded_frame = av.VideoFrame.from_ndarray(frame.to_ndarray(format="rgb24"), format="rgb24")
        encoded_frame.pts = None
        for packet in self.stream.encode(encoded_frame):
            self.container.mux(packet)
        self.count += 1

    def close(self) -> None:
        if self.container is None:
            return
        assert self.stream is not None
        for packet in self.stream.encode():
            self.container.mux(packet)
        self.container.close()
        self.container = None
        self.stream = None


def resolve_robot_profile(
    info: dict[str, Any], requested: str, *, urdf_path: Path | None = None
) -> RobotProfile:
    robot_type = str(info.get("robot_type", "")).strip().lower()
    if urdf_path is not None and urdf_path.name == PIPER_LINK6_URDF:
        if requested not in ("auto", "piperx"):
            raise ValueError(f"{PIPER_LINK6_URDF} requires --robot auto or piperx")
        if robot_type not in PIPER_LINK6_PROFILE.robot_types:
            raise ValueError(f"{PIPER_LINK6_URDF} requires bi_piper_native data, got {robot_type!r}")
        return PIPER_LINK6_PROFILE
    if requested != "auto":
        return ROBOT_PROFILES[requested]
    for profile in ROBOT_PROFILES.values():
        if robot_type in profile.robot_types:
            return profile
    if "openarm" in robot_type:
        return OPENARM_PROFILE
    if "piper" in robot_type and (robot_type.startswith("bi_") or "bimanual" in robot_type):
        return PIPERX_PROFILE
    if "atom" in robot_type:
        return ATOM_PROFILE
    raise ValueError(
        f"Cannot infer robot profile from metadata robot_type={robot_type!r}; "
        f"pass --robot with one of {sorted(ROBOT_PROFILES)}"
    )


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_episode_metadata(root: Path) -> pd.DataFrame:
    paths = sorted((root / "meta" / "episodes").glob("chunk-*/file-*.parquet"))
    if not paths:
        raise FileNotFoundError(f"No episode metadata parquet files under {root / 'meta' / 'episodes'}")
    episodes = pd.concat([pd.read_parquet(path) for path in paths], ignore_index=True)
    return episodes.sort_values("episode_index").reset_index(drop=True)


def data_file_path(root: Path, info: dict[str, Any], chunk_index: int, file_index: int) -> Path:
    return root / str(info["data_path"]).format(chunk_index=chunk_index, file_index=file_index)


def video_file_path(
    root: Path, info: dict[str, Any], video_key: str, chunk_index: int, file_index: int
) -> Path:
    return root / str(info["video_path"]).format(
        video_key=video_key,
        chunk_index=chunk_index,
        file_index=file_index,
    )


def load_episode_rows(
    root: Path, info: dict[str, Any], episodes: pd.DataFrame
) -> tuple[dict[int, pd.DataFrame], bool, tuple[str, ...]]:
    base_columns = ["observation.state", "action", "episode_index", "frame_index"]
    rows_by_episode: dict[int, pd.DataFrame] = {}
    success_column_presence: set[bool] = set()
    intervention_columns_seen: set[tuple[str, ...]] = set()
    for (chunk_index, file_index), group in episodes.groupby(["data/chunk_index", "data/file_index"]):
        path = data_file_path(root, info, int(chunk_index), int(file_index))
        if not path.is_file():
            raise FileNotFoundError(f"Missing LeRobot data file: {path}")
        schema_names = pq.ParquetFile(path).schema_arrow.names
        has_success_column = SUCCESS_COLUMN in schema_names
        success_column_presence.add(has_success_column)
        intervention_columns = tuple(
            column for column in INTERVENTION_SOURCE_COLUMNS if column in schema_names
        )
        intervention_columns_seen.add(intervention_columns)
        columns = [
            *base_columns,
            *([SUCCESS_COLUMN] if has_success_column else []),
            *intervention_columns,
        ]
        data = pd.read_parquet(path, columns=columns)
        needed = {int(value) for value in group["episode_index"].tolist()}
        data = data[data["episode_index"].isin(needed)]
        for episode_index, episode_rows in data.groupby("episode_index"):
            rows_by_episode[int(episode_index)] = episode_rows.sort_values("frame_index").reset_index(
                drop=True
            )
    if len(success_column_presence) > 1:
        raise ValueError(
            f"Dataset has inconsistent {SUCCESS_COLUMN!r} presence across referenced parquet files"
        )
    if len(intervention_columns_seen) > 1:
        raise ValueError(
            "Dataset has inconsistent intervention-label columns across referenced parquet files: "
            f"{sorted(intervention_columns_seen)}"
        )
    available_intervention_columns = (
        next(iter(intervention_columns_seen)) if intervention_columns_seen else ()
    )
    return (
        rows_by_episode,
        bool(success_column_presence and True in success_column_presence),
        available_intervention_columns,
    )


def resolve_episode_success(
    rows: pd.DataFrame, *, episode_index: int, missing_policy: str
) -> tuple[bool, bool]:
    """Resolve an episode label from its terminal frame.

    Returns the success value and whether non-null source values changed within
    the episode. A changing source column is valid: LeRobot collectors may keep
    it false until a successful terminal frame.
    """
    if missing_policy not in MISSING_SUCCESS_POLICIES:
        raise ValueError(
            f"Unsupported missing is_success policy {missing_policy!r}; "
            f"expected one of {MISSING_SUCCESS_POLICIES}"
        )

    if SUCCESS_COLUMN not in rows:
        if missing_policy == "error":
            raise ValueError(
                f"Episode {episode_index}: source parquet has no {SUCCESS_COLUMN!r} column; "
                "use the human-demo policy only for complete, successful human demonstrations"
            )
        return True, False

    values = rows[SUCCESS_COLUMN]
    if values.isna().any():
        raise ValueError(f"Episode {episode_index}: {SUCCESS_COLUMN!r} contains null values")
    invalid_types = [value for value in values.tolist() if not isinstance(value, (bool, np.bool_))]
    if invalid_types:
        raise ValueError(
            f"Episode {episode_index}: {SUCCESS_COLUMN!r} must be boolean, "
            f"got {type(invalid_types[0]).__name__}"
        )
    bool_values = [bool(value) for value in values.tolist()]
    return bool_values[-1], len(set(bool_values)) > 1


def _as_binary_intervention_values(values: pd.Series, *, episode_index: int, column: str) -> np.ndarray:
    if values.isna().any():
        raise ValueError(f"Episode {episode_index}: {column!r} contains null values")
    result = np.empty(len(values), dtype=np.bool_)
    for index, value in enumerate(values.tolist()):
        if isinstance(value, (bool, np.bool_)) or (
            isinstance(value, (int, float, np.integer, np.floating)) and float(value) in (0.0, 1.0)
        ):
            result[index] = bool(value)
        else:
            raise ValueError(
                f"Episode {episode_index}: {column!r} must contain boolean/0/1 values, got {value!r}"
            )
    return result


def resolve_frame_interventions(
    rows: pd.DataFrame,
    *,
    episode_index: int,
    source_columns: tuple[str, ...],
    missing_policy: str,
) -> np.ndarray:
    """Resolve and cross-check the per-frame human-correction label."""
    if missing_policy not in MISSING_INTERVENTION_POLICIES:
        raise ValueError(
            f"Unsupported missing intervention policy {missing_policy!r}; "
            f"expected one of {MISSING_INTERVENTION_POLICIES}"
        )
    if not source_columns:
        if missing_policy == "error":
            raise ValueError(
                f"Episode {episode_index}: source parquet has none of the intervention columns "
                f"{INTERVENTION_SOURCE_COLUMNS!r}"
            )
        return np.zeros(len(rows), dtype=np.bool_)

    resolved = [
        _as_binary_intervention_values(rows[column], episode_index=episode_index, column=column)
        for column in source_columns
    ]
    canonical = resolved[0]
    for column, values in zip(source_columns[1:], resolved[1:], strict=True):
        if not np.array_equal(values, canonical):
            mismatch = int(np.flatnonzero(values != canonical)[0])
            raise ValueError(
                f"Episode {episode_index}: intervention aliases disagree at frame {mismatch}: "
                f"{source_columns[0]!r}={bool(canonical[mismatch])}, "
                f"{column!r}={bool(values[mismatch])}"
            )
    return canonical


def as_vector(value: Any, *, dim: int, label: str) -> np.ndarray:
    arr = np.asarray(value, dtype=np.float64)
    if arr.shape != (dim,):
        raise ValueError(f"{label}: expected shape ({dim},), got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{label}: contains NaN/Inf")
    return arr


@dataclass(frozen=True)
class VectorLayout:
    left_joints: tuple[int, ...]
    left_gripper: int
    right_joints: tuple[int, ...]
    right_gripper: int
    all_features: tuple[int, ...] = ()
    hand_features: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class FeatureLayout:
    state: VectorLayout
    action: VectorLayout


def vector_layout(names: Any, profile: RobotProfile, label: str) -> VectorLayout:
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError(f"Dataset feature {label} must define an ordered string names list")
    is_o6 = profile.name == "atom" and any(
        name.startswith(("left_hand.", "right_hand.")) for name in names
    )
    left_hand = (
        tuple(f"left_hand.{digit}.raw" for digit in O6_DIGITS)
        if is_o6
        else (profile.left.gripper_feature,)
    )
    right_hand = (
        tuple(f"right_hand.{digit}.raw" for digit in O6_DIGITS)
        if is_o6
        else (profile.right.gripper_feature,)
    )
    expected = (
        *profile.left.input_joint_features,
        *left_hand,
        *profile.right.input_joint_features,
        *right_hand,
    )
    if len(names) != len(expected) or len(set(names)) != len(names):
        raise ValueError(
            f"Dataset feature {label} must contain {len(expected)} unique names for "
            f"{profile.name}, got {names!r}"
        )
    index = {name: position for position, name in enumerate(names)}
    missing = [name for name in expected if name not in index]
    if missing:
        raise ValueError(f"Dataset feature {label} is incompatible with {profile.name}: missing {missing}")
    return VectorLayout(
        left_joints=tuple(index[name] for name in profile.left.input_joint_features),
        left_gripper=index[left_hand[0]],
        right_joints=tuple(index[name] for name in profile.right.input_joint_features),
        right_gripper=index[right_hand[0]],
        all_features=tuple(index[name] for name in expected),
        hand_features=tuple((name, index[name]) for name in (*left_hand, *right_hand)) if is_o6 else (),
    )


def resolve_feature_layout(info: dict[str, Any], profile: RobotProfile) -> FeatureLayout:
    features = info.get("features", {})
    state_names = features.get("observation.state", {}).get("names")
    action_names = features.get("action", {}).get("names")
    return FeatureLayout(
        state=vector_layout(state_names, profile, "observation.state"),
        action=vector_layout(action_names, profile, "action"),
    )


def action_state_issues(
    states: np.ndarray,
    actions: np.ndarray,
    layout: FeatureLayout,
    *,
    episode_index: int,
) -> list[dict[str, Any]]:
    """Find exact state copies, matching features by name within each episode."""

    def ordered_indices(vector: VectorLayout) -> list[int]:
        if vector.all_features:
            return list(vector.all_features)
        return [*vector.left_joints, vector.left_gripper, *vector.right_joints, vector.right_gripper]

    aligned_state = states[:, ordered_indices(layout.state)]
    aligned_action = actions[:, ordered_indices(layout.action)]
    issues = []
    signals = [("all_features", aligned_state, aligned_action)]
    if layout.state.hand_features:
        action_hand = dict(layout.action.hand_features)
        signals.extend(
            (name, states[:, index], actions[:, action_hand[name]])
            for name, index in layout.state.hand_features
        )
    else:
        signals.extend(
            [
                ("left_gripper", states[:, layout.state.left_gripper], actions[:, layout.action.left_gripper]),
                ("right_gripper", states[:, layout.state.right_gripper], actions[:, layout.action.right_gripper]),
            ]
        )
    for feature, state, action in signals:
        # A held gripper alone cannot establish whether a command was recorded.
        if feature != "all_features" and np.all(state == state[0]) and np.all(action == action[0]):
            continue
        if np.array_equal(action, state):
            relation = "action[t] == observation.state[t]"
            matched_frames = len(state)
        elif len(state) >= 3 and np.any(state[1:] != state[1]) and np.array_equal(action[:-1], state[1:]):
            relation = "action[t] == observation.state[t + 1]"
            matched_frames = len(state) - 1
        else:
            continue
        issues.append(
            {
                "episode_index": episode_index,
                "feature": feature,
                "relation": relation,
                "matched_frames": matched_frames,
            }
        )
    return issues


def hand_pose(
    fk: URDFFK,
    profile: RobotProfile,
    arm: ArmProfile,
    end_link: str,
    joint7: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    joint_radians = joint7 * profile.radians_per_input_unit
    values = {name: float(value) for name, value in zip(arm.urdf_joint_names, joint_radians, strict=True)}
    transform = fk.link_fk(arm.base_link, end_link, values)
    rotation = transform[:3, :3]
    rot6 = np.concatenate([rotation[:, 0], rotation[:, 1]])
    return transform[:3, 3].copy(), rot6


def frame_pose(
    fk: URDFFK,
    profile: RobotProfile,
    layout: FeatureLayout,
    state: np.ndarray,
    action: np.ndarray,
    left_end_link: str,
    right_end_link: str,
) -> dict[str, Any]:
    left_pos, left_rot = hand_pose(
        fk, profile, profile.left, left_end_link, state[list(layout.state.left_joints)]
    )
    right_pos, right_rot = hand_pose(
        fk, profile, profile.right, right_end_link, state[list(layout.state.right_joints)]
    )
    act_left_pos, act_left_rot = hand_pose(
        fk, profile, profile.left, left_end_link, action[list(layout.action.left_joints)]
    )
    act_right_pos, act_right_rot = hand_pose(
        fk, profile, profile.right, right_end_link, action[list(layout.action.right_joints)]
    )
    if profile.gripper_label_source == "observation.state":
        gripper_vector = state
        gripper_layout = layout.state
    elif profile.gripper_label_source == "action":
        gripper_vector = action
        gripper_layout = layout.action
    else:
        raise ValueError(
            f"Unsupported gripper label source for {profile.name}: {profile.gripper_label_source!r}"
        )
    return {
        "left_pos": left_pos,
        "left_rot": left_rot,
        "left_claw": np.float64(gripper_vector[gripper_layout.left_gripper]),
        "right_pos": right_pos,
        "right_rot": right_rot,
        "right_claw": np.float64(gripper_vector[gripper_layout.right_gripper]),
        "act_left_pos": act_left_pos,
        "act_left_rot": act_left_rot,
        "act_right_pos": act_right_pos,
        "act_right_rot": act_right_rot,
        "joint_state": state.copy(),
        "act_joint_state": action.copy(),
    }


def build_label(
    *,
    root: Path,
    info: dict[str, Any],
    episodes: pd.DataFrame,
    fk: URDFFK,
    profile: RobotProfile,
    layout: FeatureLayout,
    left_end_link: str,
    right_end_link: str,
    missing_is_success: str,
    missing_is_intervention: str,
    skip_action_state_check: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], dict[str, Any]]:
    (
        rows_by_episode,
        source_column_present,
        intervention_source_columns,
    ) = load_episode_rows(root, info, episodes)
    if not source_column_present and missing_is_success == "error":
        raise ValueError(f"Source dataset has no {SUCCESS_COLUMN!r} column and --missing-is-success=error")
    if not intervention_source_columns and missing_is_intervention == "error":
        raise ValueError("Source dataset has no intervention column and --missing-is-intervention=error")
    label: list[dict[str, Any]] = []
    nonconstant_source_episodes = 0
    source_action_issues: list[dict[str, Any]] = []
    vector_dim = len(info["features"]["observation.state"]["names"])
    for _, episode in episodes.iterrows():
        episode_index = int(episode["episode_index"])
        expected_length = int(episode["length"])
        rows = rows_by_episode.get(episode_index)
        if rows is None:
            raise ValueError(f"Episode {episode_index}: missing parquet rows")
        if len(rows) != expected_length:
            raise ValueError(
                f"Episode {episode_index}: metadata length {expected_length} != parquet rows {len(rows)}"
            )
        if expected_length <= 0:
            raise ValueError(f"Episode {episode_index}: no frames to convert")
        states = np.stack(
            [
                as_vector(value, dim=vector_dim, label=f"episode {episode_index} state frame {i}")
                for i, value in enumerate(rows["observation.state"])
            ]
        )
        actions = np.stack(
            [
                as_vector(value, dim=vector_dim, label=f"episode {episode_index} action frame {i}")
                for i, value in enumerate(rows["action"])
            ]
        )
        issues = action_state_issues(states, actions, layout, episode_index=episode_index)
        if issues:
            details = "; ".join(
                f"{issue['feature']}: {issue['relation']} on all {issue['matched_frames']} compared frames"
                for issue in issues
            )
            message = (
                f"Episode {episode_index}: state-derived action detected ({details}). "
                "These labels do not establish independently recorded commands. "
                "Restore recorded actions or explicitly model the measured command-to-state delay; "
                "a one-frame state shift is not a real-action repair. "
                "Pass --skip-action-state-check to explicitly bypass this gate."
            )
            if not skip_action_state_check:
                raise ValueError(message)
            logging.warning("[action-state] BYPASSED: %s", message)
            source_action_issues.extend(issues)
        is_success, source_values_changed = resolve_episode_success(
            rows,
            episode_index=episode_index,
            missing_policy=missing_is_success,
        )
        nonconstant_source_episodes += int(source_values_changed)
        is_intervention = resolve_frame_interventions(
            rows,
            episode_index=episode_index,
            source_columns=intervention_source_columns,
            missing_policy=missing_is_intervention,
        )
        poses = []
        for local_index, row in rows.iterrows():
            poses.append(
                frame_pose(
                    fk,
                    profile,
                    layout,
                    states[local_index],
                    actions[local_index],
                    left_end_link,
                    right_end_link,
                )
            )
            if int(row["frame_index"]) != int(local_index):
                raise ValueError(
                    f"Episode {episode_index}: frame_index {row['frame_index']} != local index {local_index}"
                )
        label.append(
            {
                "index": [pa.scalar(i, type=pa.int64()) for i in range(expected_length)],
                "pose": poses,
                "is_success": is_success,
                INTERVENTION_COLUMN: is_intervention,
            }
        )
    true_episode_count = sum(episode["is_success"] for episode in label)
    success_summary = {
        "label_key": SUCCESS_COLUMN,
        "source_column": SUCCESS_COLUMN,
        "source_feature_declared": SUCCESS_COLUMN in info.get("features", {}),
        "source_column_present": source_column_present,
        "value_source": ("terminal_frame" if source_column_present else "complete_human_demonstration"),
        "missing_policy": missing_is_success,
        "true_episode_count": int(true_episode_count),
        "false_episode_count": len(label) - int(true_episode_count),
        "nonconstant_source_episode_count": nonconstant_source_episodes,
    }
    true_intervention_frames = sum(
        int(np.asarray(episode[INTERVENTION_COLUMN], dtype=np.bool_).sum()) for episode in label
    )
    total_frames = sum(len(episode["pose"]) for episode in label)
    intervention_summary = {
        "label_key": INTERVENTION_COLUMN,
        "source_columns": list(intervention_source_columns),
        "canonical_source_column": (intervention_source_columns[0] if intervention_source_columns else None),
        "source_features_declared": [
            column for column in intervention_source_columns if column in info.get("features", {})
        ],
        "source_column_present": bool(intervention_source_columns),
        "value_source": (
            intervention_source_columns[0] if intervention_source_columns else "not_a_policy_takeover_dataset"
        ),
        "missing_policy": missing_is_intervention,
        "true_frame_count": true_intervention_frames,
        "false_frame_count": total_frames - true_intervention_frames,
        "episodes_with_intervention": sum(
            bool(np.asarray(episode[INTERVENTION_COLUMN], dtype=np.bool_).any()) for episode in label
        ),
        "episodes_all_intervention": sum(
            bool(np.asarray(episode[INTERVENTION_COLUMN], dtype=np.bool_).all()) for episode in label
        ),
        "source_aliases_consistent": True,
    }
    action_state_summary = {
        "policy": "warn" if skip_action_state_check else "error",
        "bypass_requested": skip_action_state_check,
        "comparison": "exact_equality_after_feature_name_alignment",
        "checked_episode_count": len(label),
        "constant_grippers_excluded": True,
        "suspicious_episode_count": len({issue["episode_index"] for issue in source_action_issues}),
        "issues": source_action_issues,
    }
    return label, success_summary, intervention_summary, action_state_summary


def write_label(label: list[dict[str, Any]], out_dir: Path) -> Path:
    path = out_dir / LABEL_FILE
    temporary_path = path.with_name(f".{path.name}.tmp")
    with temporary_path.open("wb") as handle:
        handle.write(lz4.frame.compress(pickle.dumps(label)))
    temporary_path.replace(path)
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_conversion_metadata(
    *,
    out_dir: Path,
    input_dir: Path,
    info: dict[str, Any],
    profile: RobotProfile,
    urdf_path: Path,
    left_end_link: str,
    right_end_link: str,
    camera_map: dict[str, str],
    converted_episode_count: int,
    success_summary: dict[str, Any],
    intervention_summary: dict[str, Any],
    action_state_summary: dict[str, Any],
) -> Path:
    metadata = {
        "schema_version": CONVERSION_SCHEMA_VERSION,
        "source_dataset": str(input_dir),
        "source_robot_type": info.get("robot_type"),
        "fps": info.get("fps"),
        "robot_profile": profile.name,
        "converted_episode_count": converted_episode_count,
        "kinematics": {
            "urdf_path": str(urdf_path),
            "urdf_sha256": file_sha256(urdf_path),
            "input_joint_angle_unit": profile.joint_unit,
            "left": {
                "base_link": profile.left.base_link,
                "end_link": left_end_link,
                "joint_names": list(profile.left.urdf_joint_names),
            },
            "right": {
                "base_link": profile.right.base_link,
                "end_link": right_end_link,
                "joint_names": list(profile.right.urdf_joint_names),
            },
        },
        "pose_labels": {
            "position_unit": "meters",
            "rotation_representation": "rotation_6d_first_two_columns",
            "transform_direction": "base_link_to_end_link",
            "gripper_source_feature": profile.gripper_label_source,
        },
        "episode_labels": {SUCCESS_COLUMN: success_summary},
        "frame_labels": {INTERVENTION_COLUMN: intervention_summary},
        "source_action_check": action_state_summary,
        "camera_map": camera_map,
    }
    if profile is PIPER_LINK6_PROFILE:
        # Native gripper goals are millimeters and FK ends directly at Link6.
        # 原生夹爪目标以毫米记录，FK 直接取 Link6，不再叠加工具偏移。
        metadata["pose_labels"].update(gripper_unit="millimeters", tcp_offset_applied=False)

    state_names = info.get("features", {}).get("observation.state", {}).get("names") or []
    if profile.name == "atom" and any(
        isinstance(name, str) and name.startswith(("left_hand.", "right_hand.")) for name in state_names
    ):
        layout = resolve_feature_layout(info, profile)
        source = profile.gripper_label_source
        source_layout = layout.action if source == "action" else layout.state
        source_names = info["features"][source]["names"]
        metadata["pose_labels"]["gripper_feature_names"] = {
            "left_claw": source_names[source_layout.left_gripper],
            "right_claw": source_names[source_layout.right_gripper],
        }
        metadata["pose_labels"]["gripper_scalar_semantics"] = (
            "O6 thumb_flex raw compatibility scalars; not a reduction of all six hand channels. "
            "All 26 original values are retained in joint_state and act_joint_state."
        )
        metadata["feature_layout"] = {
            key: info["features"][key]["names"] for key in ("observation.state", "action")
        }
        metadata["hand_features"] = [name for name, _ in layout.state.hand_features]
    path = out_dir / CONVERSION_META_FILE
    temporary_path = path.with_name(f".{path.name}.tmp")
    temporary_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary_path.replace(path)
    return path


def resolve_camera_map(
    info: dict[str, Any], raw_maps: list[str] | None, profile: RobotProfile
) -> dict[str, str]:
    features = info.get("features", {})
    if not raw_maps:
        candidates = (profile.camera_map, *profile.camera_map_alternatives)
        for candidate in candidates:
            if all(video_key in features for video_key in candidate):
                camera_map = dict(candidate)
                break
        else:
            expected = [list(candidate) for candidate in candidates]
            available = [key for key, feature in features.items() if feature.get("dtype") == "video"]
            raise ValueError(
                f"Missing video features in dataset metadata: no complete camera set for {profile.name}; "
                f"expected one of {expected}; available video features: {available}. "
                "Pass --camera-map lerobot_key=kvdb_camera exactly three times for custom names."
            )
    else:
        camera_map = {}
        for raw_map in raw_maps:
            if "=" not in raw_map:
                raise ValueError(f"Invalid --camera-map {raw_map!r}; expected lerobot_key=kvdb_camera")
            video_key, camera = [part.strip() for part in raw_map.split("=", 1)]
            camera_map[video_key] = camera
    missing = [video_key for video_key in camera_map if video_key not in features]
    if missing:
        raise ValueError(f"Missing video features in dataset metadata: {missing}")
    cameras = sorted(camera_map.values())
    if cameras != sorted(KVDB_CAMERAS):
        raise ValueError(f"KVDB cameras must be exactly {KVDB_CAMERAS}; got {cameras}")
    return camera_map


def build_video_jobs(
    *,
    root: Path,
    info: dict[str, Any],
    episodes: pd.DataFrame,
    camera_map: dict[str, str],
    out_dir: Path,
) -> dict[str, list[VideoJob]]:
    fps = int(round(float(info["fps"])))
    jobs_by_camera: dict[str, list[VideoJob]] = {camera: [] for camera in KVDB_CAMERAS}
    for _, episode in episodes.iterrows():
        episode_index = int(episode["episode_index"])
        length = int(episode["length"])
        for video_key, camera in camera_map.items():
            chunk_index = int(episode[f"videos/{video_key}/chunk_index"])
            file_index = int(episode[f"videos/{video_key}/file_index"])
            from_timestamp = float(episode[f"videos/{video_key}/from_timestamp"])
            source = video_file_path(root, info, video_key, chunk_index, file_index)
            jobs_by_camera[camera].append(
                VideoJob(
                    episode_index=episode_index,
                    source_video=source,
                    start_frame=int(round(from_timestamp * fps)),
                    length=length,
                    output_video=out_dir / SEGMENTS_DIR / camera / f"{episode_index:04d}.mp4",
                )
            )
    return jobs_by_camera


def write_camera_segments(
    jobs: list[VideoJob],
    *,
    fps: int,
    codec: str,
    crf: int,
    gop: int,
    preset: str,
) -> None:
    jobs_by_source: dict[Path, list[VideoJob]] = defaultdict(list)
    for job in jobs:
        jobs_by_source[job.source_video].append(job)

    for source_video, source_jobs in sorted(jobs_by_source.items(), key=lambda item: str(item[0])):
        if not source_video.is_file():
            raise FileNotFoundError(f"Missing video file: {source_video}")
        ordered_jobs = sorted(source_jobs, key=lambda job: (job.start_frame, job.episode_index))
        logging.info(
            "extract %s: %d episode(s), frames %d..%d",
            source_video,
            len(ordered_jobs),
            ordered_jobs[0].start_frame,
            max(job.end_frame for job in ordered_jobs),
        )
        job_index = 0
        active: tuple[VideoJob, VideoSegmentEncoder] | None = None
        decoded_frame_index = -1
        with av.open(str(source_video), "r") as container:
            for frame in container.decode(video=0):
                decoded_frame_index += 1
                while (
                    active is None
                    and job_index < len(ordered_jobs)
                    and decoded_frame_index >= ordered_jobs[job_index].end_frame
                ):
                    missed = ordered_jobs[job_index]
                    raise ValueError(
                        f"{source_video}: skipped episode {missed.episode_index}; "
                        f"needed frames {missed.start_frame}:{missed.end_frame}, "
                        f"decoder at {decoded_frame_index}"
                    )
                if active is None and job_index < len(ordered_jobs):
                    next_job = ordered_jobs[job_index]
                    if decoded_frame_index == next_job.start_frame:
                        active = (
                            next_job,
                            VideoSegmentEncoder(
                                next_job.output_video,
                                fps=fps,
                                codec=codec,
                                crf=crf,
                                gop=gop,
                                preset=preset,
                            ),
                        )
                if active is not None:
                    active_job, encoder = active
                    if decoded_frame_index < active_job.end_frame:
                        encoder.write(frame)
                    if encoder.count == active_job.length:
                        encoder.close()
                        job_index += 1
                        active = None
                        if job_index >= len(ordered_jobs):
                            break
        if active is not None:
            active[1].close()
        if job_index != len(ordered_jobs):
            remaining = ordered_jobs[job_index]
            raise ValueError(
                f"{source_video}: decoded {decoded_frame_index + 1} frames but did not finish "
                f"episode {remaining.episode_index} frames {remaining.start_frame}:{remaining.end_frame}"
            )


def write_segments(
    jobs_by_camera: dict[str, list[VideoJob]],
    *,
    fps: int,
    codec: str,
    crf: int,
    gop: int,
    preset: str,
) -> None:
    for camera in KVDB_CAMERAS:
        jobs = jobs_by_camera[camera]
        logging.info("[%s] writing %d episode segment(s)", camera, len(jobs))
        write_camera_segments(jobs, fps=fps, codec=codec, crf=crf, gop=gop, preset=preset)


def pack_kvdb(out_dir: Path, n_episodes: int) -> Path:
    kvdb_path = out_dir / KVDB_FILE
    with kvdb_path.open("wb") as handle:
        for camera in KVDB_CAMERAS:
            for episode_index in range(n_episodes):
                key = f"{camera}/{episode_index:04d}".encode()
                segment_path = out_dir / SEGMENTS_DIR / camera / f"{episode_index:04d}.mp4"
                value = segment_path.read_bytes()
                handle.write(struct.pack("Q", len(key)))
                handle.write(key)
                handle.write(struct.pack("Q", len(value)))
                handle.write(value)
    return kvdb_path


def iter_kvdb(path: Path):
    size = path.stat().st_size
    with path.open("rb") as handle:
        while handle.tell() < size:
            key_len = struct.unpack("Q", handle.read(8))[0]
            key = handle.read(key_len).decode("utf-8")
            value_len = struct.unpack("Q", handle.read(8))[0]
            value = handle.read(value_len)
            yield key, value


def mp4_frame_count(path_or_bytes: Path | bytes) -> int:
    source: Any = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, bytes) else str(path_or_bytes)
    with av.open(source) as container:
        frames = int(container.streams.video[0].frames)
        if frames:
            return frames
        return sum(1 for _ in container.decode(video=0))


def verify_output(
    out_dir: Path,
    n_episodes: int,
    label: list[dict[str, Any]],
    joint_state_dim: int = 16,
) -> list[str]:
    errors: list[str] = []
    metadata: dict[str, Any] | None = None
    metadata_path = out_dir / CONVERSION_META_FILE
    if not metadata_path.is_file():
        errors.append(f"missing {CONVERSION_META_FILE}")
    else:
        try:
            metadata = load_json(metadata_path)
            if metadata.get("schema_version") != CONVERSION_SCHEMA_VERSION:
                errors.append(f"{CONVERSION_META_FILE}: unsupported schema_version")
            if metadata.get("converted_episode_count") != n_episodes:
                errors.append(
                    f"{CONVERSION_META_FILE}: converted_episode_count "
                    f"{metadata.get('converted_episode_count')} != {n_episodes}"
                )
            for side in ("left", "right"):
                frame = metadata.get("kinematics", {}).get(side, {})
                if not frame.get("base_link") or not frame.get("end_link"):
                    errors.append(f"{CONVERSION_META_FILE}: missing {side} base/end link")
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"invalid {CONVERSION_META_FILE}: {exc}")

    if len(label) != n_episodes:
        errors.append(f"label episodes {len(label)} != {n_episodes}")

    for episode_index, episode in enumerate(label):
        if not isinstance(episode.get(SUCCESS_COLUMN), (bool, np.bool_)):
            errors.append(f"episode {episode_index}: missing or non-boolean {SUCCESS_COLUMN}")
        expected_length = len(episode["pose"])
        intervention = episode.get(INTERVENTION_COLUMN)
        if not isinstance(intervention, np.ndarray) or intervention.dtype != np.bool_:
            errors.append(f"episode {episode_index}: missing or non-boolean-array {INTERVENTION_COLUMN}")
        elif intervention.shape != (expected_length,):
            errors.append(
                f"episode {episode_index}: {INTERVENTION_COLUMN} shape "
                f"{intervention.shape} != {(expected_length,)}"
            )
        indices = [int(value.as_py() if hasattr(value, "as_py") else value) for value in episode["index"]]
        if indices != list(range(expected_length)):
            errors.append(f"episode {episode_index}: label index is not local range")
        for frame_index, pose in enumerate(episode["pose"]):
            if set(pose.keys()) != EXPECTED_POSE_KEYS:
                errors.append(f"episode {episode_index} frame {frame_index}: unexpected pose keys")
                break
            pose_shapes = {
                **POSE_SHAPES,
                "joint_state": joint_state_dim,
                "act_joint_state": joint_state_dim,
            }
            for key, dim in pose_shapes.items():
                value = np.asarray(pose[key], dtype=np.float64)
                if value.shape != (dim,):
                    errors.append(f"episode {episode_index} frame {frame_index}: {key} shape {value.shape}")
                    break
                if not np.all(np.isfinite(value)):
                    errors.append(f"episode {episode_index} frame {frame_index}: {key} has NaN/Inf")
                    break

    expected_true_episodes = sum(
        bool(episode.get(SUCCESS_COLUMN))
        for episode in label
        if isinstance(episode.get(SUCCESS_COLUMN), (bool, np.bool_))
    )
    if metadata is not None:
        success_metadata = metadata.get("episode_labels", {}).get(SUCCESS_COLUMN, {})
        if not isinstance(success_metadata.get("source_column_present"), bool):
            errors.append(
                f"{CONVERSION_META_FILE}: missing boolean episode_labels.{SUCCESS_COLUMN}."
                "source_column_present"
            )
        if success_metadata.get("missing_policy") not in MISSING_SUCCESS_POLICIES:
            errors.append(f"{CONVERSION_META_FILE}: invalid episode_labels.{SUCCESS_COLUMN}.missing_policy")
        if success_metadata.get("true_episode_count") != expected_true_episodes:
            errors.append(
                f"{CONVERSION_META_FILE}: {SUCCESS_COLUMN} true_episode_count "
                f"{success_metadata.get('true_episode_count')} != {expected_true_episodes}"
            )
        expected_false_episodes = n_episodes - expected_true_episodes
        if success_metadata.get("false_episode_count") != expected_false_episodes:
            errors.append(
                f"{CONVERSION_META_FILE}: {SUCCESS_COLUMN} false_episode_count "
                f"{success_metadata.get('false_episode_count')} != {expected_false_episodes}"
            )
        intervention_metadata = metadata.get("frame_labels", {}).get(INTERVENTION_COLUMN, {})
        expected_intervention_frames = sum(
            int(np.asarray(episode.get(INTERVENTION_COLUMN, []), dtype=np.bool_).sum()) for episode in label
        )
        if not isinstance(intervention_metadata.get("source_column_present"), bool):
            errors.append(
                f"{CONVERSION_META_FILE}: missing boolean frame_labels."
                f"{INTERVENTION_COLUMN}.source_column_present"
            )
        if intervention_metadata.get("missing_policy") not in MISSING_INTERVENTION_POLICIES:
            errors.append(
                f"{CONVERSION_META_FILE}: invalid frame_labels.{INTERVENTION_COLUMN}.missing_policy"
            )
        if intervention_metadata.get("true_frame_count") != expected_intervention_frames:
            errors.append(
                f"{CONVERSION_META_FILE}: {INTERVENTION_COLUMN} true_frame_count "
                f"{intervention_metadata.get('true_frame_count')} != "
                f"{expected_intervention_frames}"
            )
        expected_non_intervention_frames = sum(len(episode["pose"]) for episode in label) - (
            expected_intervention_frames
        )
        if intervention_metadata.get("false_frame_count") != expected_non_intervention_frames:
            errors.append(
                f"{CONVERSION_META_FILE}: {INTERVENTION_COLUMN} false_frame_count "
                f"{intervention_metadata.get('false_frame_count')} != "
                f"{expected_non_intervention_frames}"
            )

    kvdb_path = out_dir / KVDB_FILE
    seen_keys = set()
    counts: dict[tuple[str, int], int] = {}
    for key, value in iter_kvdb(kvdb_path):
        seen_keys.add(key)
        if len(value) < 8 or value[4:8] != b"ftyp":
            errors.append(f"{key}: value is not an mp4")
            continue
        camera, episode_text = key.split("/", 1)
        counts[(camera, int(episode_text))] = mp4_frame_count(value)

    expected_keys = {
        f"{camera}/{episode_index:04d}" for camera in KVDB_CAMERAS for episode_index in range(n_episodes)
    }
    if seen_keys != expected_keys:
        errors.append(
            f"kvdb keys mismatch: missing={sorted(expected_keys - seen_keys)[:3]} extra={sorted(seen_keys - expected_keys)[:3]}"
        )
    for episode_index in range(n_episodes):
        expected_length = len(label[episode_index]["pose"])
        for camera in KVDB_CAMERAS:
            count = counts.get((camera, episode_index))
            if count != expected_length:
                errors.append(f"{camera}/{episode_index:04d}: {count} frames != label {expected_length}")
    return errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--input-dir", required=True, type=Path, help="Local LeRobot v3 dataset root.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Destination KVDB directory.")
    parser.add_argument(
        "--robot",
        choices=("auto", *ROBOT_PROFILES),
        default="auto",
        help="Robot kinematics profile. auto uses meta/info.json robot_type.",
    )
    parser.add_argument(
        "--urdf",
        required=True,
        metavar="URDF",
        help="A .urdf filename from the converter's urdf/ directory or an absolute path to a .urdf file.",
    )
    parser.add_argument("--left-end-link", default=None, help="Override the left FK target link.")
    parser.add_argument("--right-end-link", default=None, help="Override the right FK target link.")
    parser.add_argument(
        "--camera-map",
        action="append",
        default=None,
        help=(
            "Override automatic camera mapping as lerobot_key=kvdb_camera. "
            "Repeat exactly three times; explicit mappings take precedence over profile defaults."
        ),
    )
    parser.add_argument("--codec", default="libx264", help="Segment mp4 encoder codec.")
    parser.add_argument("--crf", type=int, default=14)
    parser.add_argument("--gop", type=int, default=15)
    parser.add_argument("--preset", default="medium")
    parser.add_argument(
        "--max-episodes", type=int, default=None, help="Convert only the first N episodes for smoke testing."
    )
    parser.add_argument(
        "--missing-is-success",
        choices=MISSING_SUCCESS_POLICIES,
        default=HUMAN_DEMO_SUCCESS_POLICY,
        help=(
            "Policy when source parquet has no is_success column. "
            "Use human_demo_success only for complete human demonstrations: an episode is successful "
            "unless it was explicitly recorded as failed. Metadata always records the semantic basis."
        ),
    )
    parser.add_argument(
        "--missing-is-intervention",
        choices=MISSING_INTERVENTION_POLICIES,
        default=HUMAN_DEMO_INTERVENTION_POLICY,
        help=(
            "Policy when source parquet has no intervention label. "
            "Use error for rollout/correction data and human_demo_no_policy_takeover only for "
            "complete human demonstrations. Intervention means a takeover from a policy, not that "
            "a human generated the demonstration."
        ),
    )
    parser.add_argument(
        "--labels-only",
        action="store_true",
        help=(
            "Rewrite label.pkl and conversion_meta.json in an existing KVDB "
            "directory while preserving data.kvdb."
        ),
    )
    parser.add_argument("--force", action="store_true", help="Replace --output-dir if it already exists.")
    parser.add_argument(
        "--no-segments", action="store_true", help="Delete temporary segments/ after packing data.kvdb."
    )
    parser.add_argument("--skip-verify", action="store_true", help="Skip post-conversion KVDB verification.")
    parser.add_argument(
        "--skip-action-state-check",
        action="store_true",
        help=(
            "Explicitly bypass rejection of exact action/state copies and one-frame state-derived "
            "actions. Still emit warnings and record detected issues in conversion_meta.json. "
            "Constant grippers alone do not trigger the check. Separate from --skip-verify."
        ),
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    urdf_path = Path(args.urdf)
    if urdf_path.suffix != ".urdf":
        parser.error("argument --urdf: expected a .urdf filename or absolute path")
    use_bundled_file = not urdf_path.is_absolute()
    if use_bundled_file:
        if urdf_path.name != args.urdf or "\\" in args.urdf:
            parser.error("argument --urdf: expected a filename from urdf/ or an absolute path")
        urdf_path = URDF_DIR / urdf_path
    if not urdf_path.is_file():
        parser.error(f"argument --urdf: expected an existing file at {urdf_path}")
    resolved_path = urdf_path.resolve()
    if use_bundled_file and resolved_path.parent != URDF_DIR:
        parser.error(f"argument --urdf: expected a file inside {URDF_DIR}")
    args.urdf = resolved_path
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=getattr(logging, str(args.log_level).upper()), format="%(message)s")

    input_dir = args.input_dir.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    if args.labels_only and args.force:
        raise ValueError("--labels-only and --force are mutually exclusive")
    if args.labels_only and args.no_segments:
        raise ValueError("--labels-only and --no-segments are mutually exclusive")
    if not input_dir.is_dir():
        raise FileNotFoundError(f"Missing input dataset directory: {input_dir}")
    info = load_json(input_dir / "meta" / "info.json")
    urdf_path = args.urdf
    profile = resolve_robot_profile(info, args.robot, urdf_path=urdf_path)
    layout = resolve_feature_layout(info, profile)
    left_end_link = args.left_end_link or profile.left.end_link
    right_end_link = args.right_end_link or profile.right.end_link
    fk = URDFFK(urdf_path)
    # Validate both FK chains before writing output.
    for arm, end_link in ((profile.left, left_end_link), (profile.right, right_end_link)):
        if profile is PIPER_LINK6_PROFILE and end_link != arm.end_link:
            raise ValueError(f"Piper Link6 requires the wrist end link {arm.end_link}, got {end_link!r}")
        chain = fk.link_chain(arm.base_link, end_link)
        if profile is PIPER_LINK6_PROFILE:
            names = tuple(joint.name for joint in chain if joint.joint_type != "fixed")
            if names != arm.urdf_joint_names:
                raise ValueError(f"URDF joint chain {names} != Piper Link6 profile {arm.urdf_joint_names}")

    episodes = load_episode_metadata(input_dir)
    if args.max_episodes is not None:
        if args.max_episodes <= 0:
            raise ValueError("--max-episodes must be positive")
        episodes = episodes.head(args.max_episodes).reset_index(drop=True)
    fps = int(round(float(info["fps"])))
    camera_map = resolve_camera_map(info, args.camera_map, profile)
    if args.labels_only:
        if not (output_dir / KVDB_FILE).is_file():
            raise FileNotFoundError(f"--labels-only requires an existing {output_dir / KVDB_FILE}")
    elif output_dir.exists() and any(output_dir.iterdir()) and not args.force:
        raise FileExistsError(f"{output_dir} exists and is non-empty; pass --force to replace it")
    logging.info(
        "[load] dataset=%s episodes=%d frames=%d fps=%d",
        input_dir,
        len(episodes),
        int(info["total_frames"]),
        fps,
    )
    logging.info(
        "[load] robot=%s metadata_robot_type=%s joint_unit=%s urdf=%s",
        profile.name,
        info.get("robot_type"),
        profile.joint_unit,
        urdf_path,
    )
    logging.info("[load] end_links=(%s, %s)", left_end_link, right_end_link)
    logging.info("[load] camera_map=%s", camera_map)
    logging.info("[label] building FK labels")
    label, success_summary, intervention_summary, action_state_summary = build_label(
        root=input_dir,
        info=info,
        episodes=episodes,
        fk=fk,
        profile=profile,
        layout=layout,
        left_end_link=left_end_link,
        right_end_link=right_end_link,
        missing_is_success=args.missing_is_success,
        missing_is_intervention=args.missing_is_intervention,
        skip_action_state_check=args.skip_action_state_check,
    )
    # Validate source labels before deleting --force outputs or changing existing labels.
    if not args.labels_only:
        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
    write_label(label, output_dir)
    logging.info("[label] wrote %s", output_dir / LABEL_FILE)
    logging.info(
        "[label] is_success source=%s true=%d false=%d",
        success_summary["value_source"],
        success_summary["true_episode_count"],
        success_summary["false_episode_count"],
    )
    if not success_summary["source_column_present"]:
        logging.warning(
            "[label] source has no is_success column; applied explicit policy %s",
            args.missing_is_success,
        )
    logging.info(
        "[label] is_intervention source=%s true_frames=%d false_frames=%d",
        intervention_summary["value_source"],
        intervention_summary["true_frame_count"],
        intervention_summary["false_frame_count"],
    )
    if not intervention_summary["source_column_present"]:
        logging.warning(
            "[label] source has no intervention column; applied explicit policy %s",
            args.missing_is_intervention,
        )

    metadata_path = write_conversion_metadata(
        out_dir=output_dir,
        input_dir=input_dir,
        info=info,
        profile=profile,
        urdf_path=urdf_path,
        left_end_link=left_end_link,
        right_end_link=right_end_link,
        camera_map=camera_map,
        converted_episode_count=len(episodes),
        success_summary=success_summary,
        intervention_summary=intervention_summary,
        action_state_summary=action_state_summary,
    )
    logging.info("[meta] wrote %s", metadata_path)

    if args.labels_only:
        if not args.skip_verify:
            logging.info("[verify] checking existing kvdb and updated label alignment")
            errors = verify_output(
                output_dir,
                len(episodes),
                label,
                joint_state_dim=len(info["features"]["observation.state"]["names"]),
            )
            if errors:
                logging.error("=== VERIFICATION FAILED ===")
                for error in errors[:50]:
                    logging.error("  - %s", error)
                return 1
            logging.info("[verify] PASS")
        logging.info("=== labels-only update done ===")
        logging.info("output: %s", output_dir)
        return 0

    jobs_by_camera = build_video_jobs(
        root=input_dir, info=info, episodes=episodes, camera_map=camera_map, out_dir=output_dir
    )
    logging.info("[video] writing segments")
    write_segments(jobs_by_camera, fps=fps, codec=args.codec, crf=args.crf, gop=args.gop, preset=args.preset)

    logging.info("[pack] writing data.kvdb")
    pack_kvdb(output_dir, len(episodes))
    logging.info("[pack] wrote %s", output_dir / KVDB_FILE)

    if not args.skip_verify:
        logging.info("[verify] checking kvdb and label alignment")
        errors = verify_output(
            output_dir,
            len(episodes),
            label,
            joint_state_dim=len(info["features"]["observation.state"]["names"]),
        )
        if errors:
            logging.error("=== VERIFICATION FAILED ===")
            for error in errors[:50]:
                logging.error("  - %s", error)
            return 1
        logging.info("[verify] PASS")

    if args.no_segments:
        shutil.rmtree(output_dir / SEGMENTS_DIR)
        logging.info("[cleanup] removed %s", output_dir / SEGMENTS_DIR)

    logging.info("=== done ===")
    logging.info("output: %s", output_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
