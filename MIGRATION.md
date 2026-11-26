# 迁移记录

- 日期：2026-11-04（Asia/Shanghai）。
- 来源：`/mnt/cpfs/heping/Evo-RL/scripts/run_lerobot_to_kvdb.sh`。
- 当前项目目录：`/mnt/cpfs/heping/PACE-Data-Tools`。
- 原项目保持不变；没有迁移数据集、视频、缓存或完整 LeRobot 仓库。
- 首次迁移时，shell 入口、转换器、4 份 URDF、转换说明、包初始化文件和 LICENSE 逐字节复制。
  SHA-256 记录在 `migration_manifest.json`。
- 将环境激活辅助脚本改为独立项目环境选择，移除 Evo-RL 专属虚拟环境与 PYTHONPATH 注入。
- 增加独立依赖文件、可安装包与命令、中文 README、忽略规则。
- 保留原转换器测试；只移除了可视化模块导入、仅被可视化使用的 struct 导入和最后两个
  可视化测试。转换器测试与断言未修改。

## 验证结果

全部在目标服务器完成，使用现有 Python 3.11.11 环境：

- `python -m pytest -q`：**49 passed in 1.09s**。
- `bash -n scripts/run_lerobot_to_kvdb.sh scripts/activate_repo_env.sh`：通过。
- `bash scripts/run_lerobot_to_kvdb.sh --help`：通过。
- `migration_manifest.json` 中各原样复制文件的源/目标 SHA-256 全部一致。
- ATOM、OpenArm、PiperX 各生成 2 个 episode × 4 帧 × 3 相机的合成 LeRobot v3
  数据（含成功/失败 episode、干预标记、特征重排，输入路径含空格），分别通过原项目与
  新项目的 shell 入口转换，均通过内置输出校验。
- 三种机器人转换后的 `data.kvdb` 和 `label.pkl` 分别逐字节一致；元数据仅内置
  URDF 的项目路径不同，规范化该路径后完全一致。
- 三种机器人均从新 shell 入口执行 `NO_SEGMENTS=false ... --labels-only` 成功，
  标签仍与原项目结果逐字节一致，`data.kvdb` 校验和保持不变。
- 无网络构建 wheel，在临时虚拟环境以 `--no-deps --no-index` 安装，脱离项目目录且
  移除 PYTHONPATH 后验证转换命令的 `--help` 成功。该命令现名为 `pace-data-tools-lerobot-to-kvdb`。
  wheel 中转换器/全部 URDF 的校验和正确；安装后三个机器人配置均可加载 URDF 并解析 FK。
  该临时环境复用服务器已安装的第三方运行依赖，没有修改全局 Python 环境。
- 原项目 git 状态与迁移前一致：只有原先存在的三个 website GIF 修改，本次未更改原项目。

本次验证使用合成小数据，没有执行用户真实数据集的完整转换。原入口的默认 INPUT_DIR
在当前服务器不存在，正式运行应显式指定实际数据集。独立项目无需原仓库或其虚拟环境。

## 2026-11-04：顺序批量转换入口

- shell 入口改为接收多个数据集路径，通过 for 循环按顺序执行；每个输入自动输出到
  实际输入目录旁的 `<目录名>_kvdb`。显示 `[当前序号/总数]` 进度，某项失败时停止并保留退出码。
- 路径列表后的公共转换参数可通过 `--` 分隔，分隔符可省略。保留所有原编码、机器人、
  校验环境变量；旧 INPUT_DIR/OUTPUT_DIR 单目录用法仍支持。命令行路径模式忽略 OUTPUT_DIR，
  统一自动生成输出；公共参数不再接受 --input-dir/--output-dir 重定向。
- 移除不存在的旧硬编码输入路径；无输入时显示用法并返回 2。开始前核对所有输入的
  meta/info.json；相对路径从调用者工作目录解析，规范化末尾斜杠与路径中的点段。
- Python 转换器与 URDF 未更改。migration_manifest.json 将 shell 入口记录转入 modified_files，
  同时保存原始和当前 SHA-256；其余原样迁移文件的哈希保持不变。
- 新增批量入口回归测试，覆盖顺序与同级输出、空格/相对路径、公共参数、失败退出、
  输入预检、旧接口、帮助与输出重定向限制；用两个不同机器人配置的合成三相机数据
  完成真实端到端批量转换，并验证重复执行不替换已有输出。

最终验证：远端临时项目 `python -m pytest -q` 共 59 项通过（包含原 49 项）；
`bash -n` 通过。本机 macOS 自带 Bash 亦通过无公共参数与无输入的行为检查，
处理了旧 Bash 在 set -u 下展开空数组的兼容问题。验证仅使用临时合成数据，未启动
用户真实数据集的转换。

## 2026-11-04：统一数据集可视化

- 新增 `scripts/view_datasets.sh DATASET_DIR`：一条命令自动发现 LeRobot / KVDB，
  启动前台只读网页服务，默认回环端口 8877，Ctrl+C 停止。
- 代码按 `tools/dataset_viewer/{catalog,adapters,media,server}.py` 和 `static/` 拆分。
  复用现有五项运行依赖，前端无构建步骤与外部 CDN，不依赖 QuicForge 的 Python 包。
- 参考 QuicForge tools/data 的中性灰工作台、相机联动与图表；本地捆绑其 Phosphor
  Regular 图标并保留 MIT 许可。完整保留原状态/动作名称与顺序，旧 KVDB 可回退到 EEF 字段。
- 更新查看器命令（现名为 `pace-data-tools-view`）和静态资源打包；原转换器、URDF 与批量转换脚本保持不变。
- 完整回归 74 项通过；真实 10 组数据集的首末 20 条轨迹、60 个相机末帧读通；
  浏览器验证跳帧、播放、26 维手部、深浅主题及移动端，离线安装包验证通过。
  详细范围见 `tools/dataset_viewer/VALIDATION.md`。tests 继续按既有规则留在本地、不纳入 Git。

## 2026-11-18：显式指定 URDF 文件

- 四份 URDF 移至 `scripts/lerobot_to_kvdb/urdf/`，迁移清单的 `relocated_files`
  记录源路径、现路径与原始 SHA-256。
- 转换命令和 `--labels-only` 均要求显式传入 `.urdf` 文件名或绝对路径。
  仅传文件名时从 `urdf/` 查找。批量转换共用一个文件，shell 入口可用 `--urdf` 或 `URDF` 传入。
