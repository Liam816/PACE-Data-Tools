# 验证记录

日期：2026-11-04。测试在远端临时项目完成，未改写真实数据集。

- 完整测试：`python -m pytest -q`，**74 项通过**，其中原转换与批量入口 59 项保持通过。
- 新覆盖：混合目录/单数据集发现、LeRobot v3 共享视频偏移、v2.1 内嵌图像、KVDB 非连续
  index、旧 EEF 标签、截断/重复 KVDB 键、有界视频读取、元数据路径约束、源文件变化、
  长曲线抽样但统计与精确行不截断、NaN、HTTP/CSV/图像、源数据不变。
- 启动入口：从项目外用一条 shell 命令启动、临时端口正常分配、健康检查通过、Ctrl+C 正常退出。
- 真实目录 `/mnt/cpfs/heping/data/private` 发现 10 组数据，4 个 LeRobot、6 个 KVDB。
  每组读取首末 episode，共 20 条轨迹；逐相机解码末帧，共 60 张 JPEG 均成功。
  覆盖 ATOM 26 维和旧 KVDB 14 维，不代表全库所有视频帧均完整解码。
- 浏览器：通过 SSH 回环隧道检查真实 LeRobot 与 KVDB 切换、episode 18 的 row 210、
  播放帧推进、O6 thumb_flex 通道按名称对齐、状态/动作曲线、直方图、主题切换。
- 数值图表：微小关节变化的坐标精度自适应；小于 1 的数值跨度也按完整横轴绘制，
  通过浏览器核对直方图位置和宽度。
- 布局：1440px 桌面和 375px 移动端；窄屏 document.scrollWidth=innerWidth=375，
  没有页面横向溢出。三相机图像均为 640×480；顺序为左腕、顶部、右腕。
- 安装：离线 wheel 构建、临时环境安装、在源码目录外验证查看器的 `--help`（现命令为 `pace-data-tools-view`）
  通过，四份静态资产和 Phosphor 图标许可均包含且字节一致。

验证服务仅用于临时检查；正式使用由 `scripts/view_datasets.sh DATASET_DIR` 启动。

## object_id 展示

2026-11-04：逐条核对按名称排序的前四个 KVDB 数据集，共 67 条 episode 均含顶层 object_id。
查看器现将该字段传入数据集、episode 和行 API，并在 episode 信息、列表及原始字段中展示。
object_id=0、1 与缺失三种回归通过，完整测试共 77 项通过。
