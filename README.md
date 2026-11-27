# PACE-Data-Tools

独立的 LeRobot v3 → KVDB 转换工具，从 Evo-RL 迁入。不需要安装 Evo-RL、
LeRobot、PyTorch 或 ROS。内置 URDF 支持 ATOM、OpenArm、
PiperX 的机器人类型自动识别、FK、三路视频、标签与输出校验。

## 安装

需要 Python 3.10+；迁移验证环境为 Python 3.11.11。推荐隔离安装：

```bash
cd /mnt/cpfs/heping/PACE-Data-Tools
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
```

也可直接在已激活的环境中 `python -m pip install -r requirements.txt`，通过
shell 或 Python 脚本运行。视频读写使用 PyAV；环境必须提供可用的 `libx264`
编码器。

## dataset_viewer

```bash
bash scripts/view_datasets.sh DATASET_DIR [DATASET_DIR ...]
```

安装项目后，也可从任意目录运行 `pace-data-tools-view DATASET_DIR [DATASET_DIR ...]`。
每个路径都可以是 LeRobot / KVDB 数据集或包含数据集的父目录。
浏览器访问 `http://127.0.0.1:8877`，Ctrl+C 停止。
远程 SSH 登录时加 `-L 8877:127.0.0.1:8877`。
更多参数见 [使用说明](tools/dataset_viewer/README.md)。

## 转换数据集

每次转换都须显式指定 URDF。`--urdf robot.urdf` 会在
`scripts/lerobot_to_kvdb/urdf/` 中查找，`--urdf /absolute/path/to/robot.urdf`
会读取指定路径。Shell 入口也可用 `URDF` 环境变量接收这两种写法。
同一批次共用一个 URDF，需要使用不同 URDF 的数据集应分开调用。

传入多个数据集目录，按给定顺序逐个转换，自动输出到各自同级的 `_kvdb` 目录：

```bash
cd /mnt/cpfs/heping/PACE-Data-Tools
PYTHON_BIN=/usr/local/bin/python bash scripts/run_lerobot_to_kvdb.sh \
  /mnt/cpfs/heping/data/private/atom_20261104_113657 \
  /mnt/cpfs/heping/data/private/atom_20261104_115614 \
  /mnt/cpfs/heping/data/private/atom_20261104_120616 \
  -- --urdf P3-AtomW-HRChassis-URDF-0630.urdf
```

例如输入 `.../atom_20261104_115614`，输出自动为
`.../atom_20261104_115614_kvdb`。路径含空格时加引号；末尾斜杠会规范化。
相对路径以执行命令时的工作目录为基准。全部输入在开始前检查是否存在
`meta/info.json`，某个转换失败时立即停止，返回该转换的退出码。非空输出目录仍默认拒绝覆盖。

路径列表之后可加公共转换参数，作用于每个数据集；`--` 分隔符可省略：

```bash
bash scripts/run_lerobot_to_kvdb.sh /path/to/dataset_a /path/to/dataset_b \
  -- --urdf P3-AtomW-HRChassis-URDF-0630.urdf --max-episodes 2
```

输入/输出路径由 shell 入口统一管理，公共参数中不要再传 `--input-dir` 或
`--output-dir`。命令行路径模式始终自动生成同级输出，忽略旧的 `OUTPUT_DIR` 环境变量。
没有传入路径时，继续兼容原来的单目录环境变量接口：

```bash
cd /mnt/cpfs/heping/PACE-Data-Tools
INPUT_DIR=/absolute/path/to/lerobot_dataset \
OUTPUT_DIR=/absolute/path/to/output_kvdb \
URDF=P3-AtomW-HRChassis-URDF-0630.urdf \
bash scripts/run_lerobot_to_kvdb.sh
```

先转换少量 episode：

```bash
INPUT_DIR=/absolute/path/to/lerobot_dataset \
OUTPUT_DIR=/absolute/path/to/smoke_kvdb \
bash scripts/run_lerobot_to_kvdb.sh --urdf P3-AtomW-HRChassis-URDF-0630.urdf --max-episodes 2
```

也可直接调用 Python（无需安装项目），或使用安装后的命令：

```bash
python scripts/lerobot_to_kvdb/convert.py --help
python scripts/lerobot_to_kvdb/convert.py \
  --input-dir /absolute/path/to/lerobot_dataset \
  --output-dir /absolute/path/to/output_kvdb \
  --urdf P3-AtomW-HRChassis-URDF-0630.urdf
pace-data-tools-lerobot-to-kvdb --help
```

环境选择：显式设置 `REPO_ENV_DIR=/path/to/venv` 会激活该环境；否则沿用当前
虚拟环境/Conda 环境或显式 `PYTHON_BIN`；都未设置时自动使用项目 `.venv`（若存在），
最后使用 PATH 中的 `python`。不再使用 Evo-RL 的专属虚拟环境或注入其 `src` 路径。

### Piper native Link6 转换

从 dashboard 录制的 `bi_piper_native` 数据可选择与 dashboard 一致的腕部坐标。

```bash
bash scripts/run_lerobot_to_kvdb.sh /path/to/piper_native_dataset --urdf piperx_bimanual_gyh.urdf
```

该 URDF 选择 `piper` profile，使用 `world → left_Link6 / right_Link6`。录制字段
`{side}_joint_{i}.pos` 按度数读取，映射到 URDF 的 `{side}_joint{i}`。
`conversion_meta.json` 记录夹爪单位 `millimeters`、`tcp_offset_applied: false` 以及实际 URDF 哈希。
选择 `piperx_bimanual.urdf` 时仍使用 PiperX 的 `piperx_dual_root → *_ee_link`。

### 相机命名自动兼容

转换器按机器人配置在 `meta/info.json` 的 `features` 中匹配完整的三路相机。
PiperX profile 支持以下两套命名，Link6 profile 默认使用 Piper native 一列。
下表中的源字段统一以 `observation.images.` 为前缀。

| KVDB 输出相机 | 原 PiperX 命名 | Piper native 命名 |
| --- | --- | --- |
| `top` | `head_cam` | `head` |
| `left_wrist` | `left_cam` | `left_wrist` |
| `right_wrist` | `right_cam` | `right_wrist` |

PiperX profile 在两套命名都完整时优先使用原 PiperX 的 `*_cam` 字段。
ATOM 继续使用 `top/left_wrist/right_wrist`，OpenArm 继续使用 `head/left/right`。
例如将 Piper native 数据集交给 PiperX 配置自动选择相机：

```bash
bash scripts/run_lerobot_to_kvdb.sh /path/to/piper_native_dataset --urdf piperx_bimanual.urdf
```

自定义命名仍可显式传入三条 `--camera-map lerobot_key=kvdb_camera`，优先于自动匹配；
源字段必须存在，输出必须恰好为 `top/left_wrist/right_wrist` 三路。无法匹配完整命名时，
报错会列出支持的字段集合和数据集现有的视频字段。实际映射写入 `conversion_meta.json`。
这项兼容只选择相机字段，不改变机器人关节单位、URDF 或标签策略。

### Shell 环境变量

| 环境变量 | 默认值 / 作用 |
| --- | --- |
| `PYTHON_BIN` | `python` |
| `INPUT_DIR` | 没有命令行路径时，作为单个输入；不再使用旧硬编码目录 |
| `OUTPUT_DIR` | 仅用于旧的 `INPUT_DIR` 单目录模式；默认仍为同级 `_kvdb`；命令行路径模式自动生成输出 |
| `ROBOT` | `auto` |
| `URDF` | URDF 文件名或绝对路径，也可通过 `--urdf` 指定 |
| `CODEC` / `CRF` / `GOP` / `PRESET` | `libx264` / `18` / `15` / `veryfast` |
| `FORCE` | `false`；设为 `true` 允许覆盖非空输出目录 |
| `NO_SEGMENTS` | `true`；打包后删除中间视频分段 |
| `SKIP_VERIFY` | `false`；设为 `true` 跳过输出校验 |
| `SKIP_ACTION_STATE_CHECK` | `false`；显式绕过 action/state 完全复制检查，仍记录异常 |

布尔环境变量使用小写 `true` / `false`。路径列表后的 CLI 参数会原样转发给每次转换。
直接使用 Python/安装后的 CLI 时，编码默认值沿用转换器自身的 `CRF=14`、
`PRESET=medium`，且默认保留 segments；这与原项目行为一致。

只更新已有 KVDB 的标签与转换元数据：

```bash
INPUT_DIR=/absolute/path/to/lerobot_dataset \
OUTPUT_DIR=/absolute/path/to/existing_kvdb \
NO_SEGMENTS=false \
bash scripts/run_lerobot_to_kvdb.sh --urdf P3-AtomW-HRChassis-URDF-0630.urdf --labels-only
```

`--labels-only` 不能和 `--force`、`--no-segments` 同用，因此 shell 入口需要
显式 `NO_SEGMENTS=false`。入口用法见 `bash scripts/run_lerobot_to_kvdb.sh --help`；
转换器完整参数见 `python scripts/lerobot_to_kvdb/convert.py --help`，包括相机映射、左右末端 link、
缺失成功/干预标记的处理策略和日志级别。

## 输出与数据语义

```text
output_kvdb/
  data.kvdb
  label.pkl
  conversion_meta.json
  segments/{top,left_wrist,right_wrist}/{episode:04d}.mp4  # 可选中间产物
```

保留按元数据特征名解析关节、action 夹爪标签、ATOM 26 维 O6 手部数据、
episode 成功标签、逐帧干预标记、URDF SHA-256 与来源记录。默认执行源 action
检查及输出帧数/标签对齐验证。缺失成功或干预列时，默认假定完整人工示范；
rollout/接管数据应使用 `--missing-is-success error --missing-is-intervention error`，
或在数据中提供真实标签。

转换细节保留在 [原转换说明](scripts/lerobot_to_kvdb/README.md)。

## 删除 KVDB episode 或帧区间

episode 和帧均从 0 开始，区间包含两端。可以重复传入 `--frames`，也可以用单个编号删除一帧。

```bash
# 删除 episode 5 的第 10 到 20 帧，以及第 48 帧
bash scripts/delete_kvdb_frames.sh "/path/to/dataset_kvdb" --episode 5 --frames 10:20 --frames 48

# 在每个 episode 都删除第 0 到 9 帧
bash scripts/delete_kvdb_frames.sh "/path/to/dataset_kvdb" --all --frames 0:9

# 删除全部 episode，生成空的 KVDB 数据集
bash scripts/delete_kvdb_frames.sh "/path/to/dataset_kvdb" --all
```

脚本在源目录旁创建新数据集，也可以用 `--output-dir NEW_DIR` 指定新目录。
它按同一批帧号裁剪各相机视频和逐帧标签，保留 episode 的成功标签，并将保留帧从 0 连续编号。
被裁剪的相机视频会重新编码。
多个区间都按输入数据集的帧号解释。任一区间越界时整次失败。
如果区间覆盖某个 episode 的全部帧，则移除该 episode，并从 0 重排剩余 episode 的编号。

删除单个完整 episode 时可省略 `--frames`，或者继续使用原脚本：

```bash
bash scripts/delete_kvdb_episode.sh "/path/to/dataset_kvdb" 5
```

编号从 0 开始，与 dataset_viewer 一致。此例生成同级的
`dataset_without_ep0005_kvdb`，并重排剩余 episode 的编号。
加 `--output-dir NEW_DIR` 可指定输出目录。

## 给 KVDB 每帧添加字段

在仓库根目录使用已安装项目依赖的 Python 环境运行。

```bash
python scripts/add_kvdb_frame_field.py "/path/to/dataset_kvdb" --extra-key object_id:0
```

`--extra-key` 在第一个 `:` 处分隔字段名和默认值。`0`、`1`、`-3` 这类十进制整数
会解析为 Python `int`，其他值保留为字符串。值包含空格时，给整个参数值加引号，
例如 `--extra-key "note:yellow bottle"`。

脚本在 `label.pkl` 的每个 episode 的所有 `pose` 行写入该字段，保留原标签的 LZ4
压缩或普通 pickle 格式。每次实际写入会在同一目录保留 `label.pkl.bak.*`，再原子替换
标签文件。已有字段的值和类型都相同就跳过该帧，出现冲突时整次编辑报错。

## 验证

```bash
python -m pytest -q
bash -n scripts/run_lerobot_to_kvdb.sh scripts/activate_repo_env.sh
```

测试迁自原转换器，覆盖三个机器人配置、两套 Piper 相机命名自动匹配及手动覆盖、FK、特征布局、O6 手部数据、
action/state 检查、成功/干预语义、覆盖前校验，以及真实视频/Parquet 到 KVDB
及 labels-only 的小型端到端转换。原测试中的两个独立可视化工具测试不在此项目范围。

迁移来源、文件校验与本次验证结果见 [迁移记录](MIGRATION.md)。
