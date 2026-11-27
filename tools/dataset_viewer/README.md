# 数据集可视化检查

在项目根目录启动查看器。每个参数都可以是单个数据集，或包含多组数据集的父目录：

```bash
bash scripts/view_datasets.sh /mnt/cpfs/heping/data/private
```

直接查看指定的多个数据集：

```bash
bash scripts/view_datasets.sh /data/lerobot_run /data/kvdb_run
```

查看器按传入顺序扫描各个目录，同一数据集只列出一次。安装项目后，也可以从任意目录运行
`pace-data-tools-view DATASET_DIR [DATASET_DIR ...]`。

终端出现 `Ready: http://127.0.0.1:8877` 后，用浏览器打开该地址。Ctrl+C 停止。
脚本自动选择项目/当前 Python 环境，沿用现有五项转换依赖；无需 npm、模型、CUDA、
前端编译、预生成报告或后台进程管理。可用 `PYTHON_BIN` 指定已安装依赖的解释器：

```bash
PYTHON_BIN=/path/to/venv/bin/python bash scripts/view_datasets.sh /mnt/cpfs/heping/data/private
```

## 从自己的电脑访问远端服务器

网页服务默认仅监听服务器回环地址。使用 SSH 登录时加端口转发，随后在服务器运行上面那一条命令：

```bash
ssh -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes \
  -i ~/.ssh/heping6580_ed_pai -p 8097 \
  -L 8877:127.0.0.1:8877 root@dsw.quicrobot.xyz
```

然后本机浏览器打开 `http://127.0.0.1:8877`。如果已经登录，可另开本机终端用同一 SSH
命令加 `-N` 仅建立隧道；不需要把原始数据下载到电脑上。

端口冲突时使用 `VIEWER_PORT=8878 bash scripts/view_datasets.sh DATASET_DIR`，
同时将隧道两侧端口改为相应值。支持 `--port`、`--host`、`--max-depth`；
`--host 0.0.0.0` 用于已有受控平台端口映射的场景，服务本身不提供登录认证。

## 检查内容

- 自动递归发现 LeRobot（`meta/info.json`）和 KVDB（`label.pkl` + `data.kvdb`），
  可在同一个父目录混放两种格式。每个传入目录的默认发现深度为 6。
  跳过隐藏目录、虚拟环境和 Git，不跟随子目录符号链接。
- 支持 LeRobot v3 的共享 Parquet/MP4 与 episode 偏移，也支持 v2.1 的 episode 文件结构，
  以及 Parquet 内嵌图像。按元数据路径模板读取，不要求每个 episode 单独有一个文件。
- KVDB 使用标签 index 引用原视频帧，结构扫描只读取长度头并跳过视频 payload。
  以有界文件切片按需解码，不把整个 data.kvdb 载入内存。支持 LZ4 压缩和未压缩的 pickle 标签；
  仅浏览自己可信的数据，pickle 不是不可信文件的沙箱格式。
- 多相机同步抽帧、播放/暂停、逐帧、数字跳转、键盘快捷键、episode 切换和筛选。
  预览最多约 4 次图像更新/秒，不承诺原视频实时帧率。
- episode 信息和列表显示 `object_id`，缺失时显示“未标注”；值 `0` 正常保留。
- 展示原始 state/action 全部维度，包含 ATOM O6 的 26 维数据；分别保留二者特征名称和顺序。
  旧 KVDB 没有 joint_state 时展示原 EEF pose 字段，不从未来状态推造动作。
- 当前 episode 的完整数值统计、直方图、状态/动作曲线、精确行字段、CSV 导出、
  NaN/Inf、元数据长度、索引、成功与干预别名一致性、精确 action/state 复制提示。
- 坏数据集或坏 episode 会显示错误，其他数据仍可继续浏览；缺失成功标签显示“未知”。
  长曲线至多抽样 1200 行，数值统计和行/图像读取保持精确。
- 元数据总数与当前轨迹的检查结果分开显示，不把浏览抽帧宣称为全库完整解码。
  KVDB 没有标签采样率时只按首个视频 FPS 估算时间，页面说明该假设。

源数据只读，不生成源目录缓存。仅保留 2 个已加载适配器、4 条 episode 和 6 个视频 reader。
大 KVDB 的 label.pkl 仍需完整解压和反序列化，但不同数据集按选择加载。源文件变化后应点击刷新目录。

## 代码结构

```text
scripts/view_datasets.sh       # 一条命令入口
tools/dataset_viewer/
  catalog.py                  # 目录发现与格式识别
  adapters.py                 # LeRobot/KVDB 适配、原始字段与检查
  media.py                    # KVDB 有界切片、PyAV 解码与 JPEG
  server.py                   # 只读 HTTP API 与前台服务
  static/                     # 离线 HTML / CSS / JS / 图标
  THIRD_PARTY_NOTICES.md       # Phosphor 图标许可
```

界面参考 QuicForge `tools/data` 的中性灰工作台、数据曲线配色、三相机联动与深浅主题。
图标复用其已捆绑的 Phosphor Regular 资源并保留 MIT 许可；没有运行时 CDN。
不依赖 QuicForge 的代码、模型或相对动作训练语义。

已完成的测试范围见 [验证记录](VALIDATION.md)。
