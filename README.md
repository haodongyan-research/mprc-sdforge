# mprc-sdforge

[简体中文](README.md) | [English](README.en.md)

## 项目背景

本项目服务于**北京大学计算机学院 MPRC 实验室的同学**。

在实验室的本科/研究生毕业设计中，同学们往往需要把系统部署到开发板上，实机运行并测试 **SPEC** 基准测试程序。以往制作一张能直接上板做毕设的 TF/SD 卡，需要手动完成找镜像、写盘、扩充 rootfs 分区容量、再单独拷贝 SPEC 程序与测试脚本等一系列繁琐且容易出错的步骤。

为此，本项目将开发板所需的**系统镜像**与 **SPEC 毕设测试材料**（`assets/images/` 与 `assets/bishe/`）统一打包，并配合 `mprc-sdforge`（简写命令 `sdforge`）工具，让你把一张**空白 TF/SD 卡**一键烧录、自动扩容并部署好 `/root/bishe` 下的全部测试文件，插上开发板即可直接开始毕设实验。

## 开始前需要准备什么（前提条件）

在开始制卡之前，请先确认你已具备以下软硬件条件：

1. **一台用于制卡的电脑（二选一）**
   - **Ubuntu / Linux 电脑（推荐，已完成真机全流程验证）**：需要 `sudo` 管理员权限、Python 3.10+、`rsync` / OpenSSH 以及 `util-linux / parted / fdisk / e2fsprogs`。
   - **带有 WSL 2 的 Windows 10/11 电脑（已完成真机制卡全流程验证）**：需要 64 位 Windows、管理员权限 PowerShell、Python 3.10+、系统自带 OpenSSH（`scp`），以及已启用 **WSL 2** 的 Linux 发行版（用于执行 ext4 扩容和文件写入；当读卡器不支持 `wsl --mount` 直通时，会自动回退到 WSL 2 `losetup` 环回镜像离线扩容与拷贝，再由 Windows 原生写盘并逐区间读回校验）。
   - *暂不支持 macOS。*
2. **实验室服务器 `mprc23` 的 SSH 账号**
   - 3.66 GB 的系统镜像与 SPEC2017 切片存放在实验室服务器 `mprc23` 上，不放在 GitHub 仓库中。
   - 如果你平时已经在 **VS Code Remote-SSH** 里配好 `mprc23` 连接，`sdforge fetch` 会自动读取你的 VS Code / `~/.ssh/config` 配置直接拉取，无需手填地址和用户名。
3. **一张待烧录的 TF（MicroSD）卡及读卡器**
   - 可使用电脑自带 SD 卡槽或 USB 读卡器。
   - **容量建议 >= 8 GB（推荐 16 GB / 32 GB 及以上）**：基础镜像约 1.57 GB，SPEC 测试材料约 2.08 GB，扩容后还需为系统运行及 `.runlog` 输出留出充足空间。
   - 烧录会**完全清空**卡内原有数据，请提前备份或使用空卡。
4. **足够的本机存储空间**
   - 通过 `sdforge fetch` 拉取镜像与 SPEC 材料约需 **4 GB** 以上的本地磁盘空间。

## 功能概览

`mprc-sdforge`（命令 `mprc-sdforge` / `sdforge`）将重复的 TF/SD 卡制作流程合并为一次经过校验的操作：

1. 自动识别 SD/USB 磁盘，并拒绝当前运行系统所在的磁盘。
2. 修改 SD 卡之前，先计算并核对镜像哈希。
3. 通过原始磁盘 I/O 写入镜像的全部字节。
4. 刷新缓存，再读回所有已写入的字节进行比对。
5. 将第 2 分区及其 ext4 文件系统扩展到整张卡。
6. 可选地把本地目录（如仓库自带的 SPEC 测试材料 `assets/bishe`）复制进 rootfs，并逐文件校验。
7. 重新检查分区表、rootfs、BOOT 分区以及磁盘末尾的剩余空间。

除 Python 3.10 或更高版本外，程序没有其他 Python 运行时依赖。

> **破坏性操作：** 写入镜像会擦除所选 TF/SD 卡上的原有内容。执行前请先核对目标设备信息（支持 `--device auto` 交互确认，或在非交互模式下通过 `--confirm` 重复输入完整设备 ID）。

## 支持的镜像布局

当前版本有意只支持以下一种布局：

- MBR，扇区大小为 512 字节
- 恰好两个主分区
- 第 1 分区：可启动的 FAT16 LBA 分区（`0x0e`）
- 第 2 分区：Linux ext4 分区（`0x83`）

其他布局会在写盘前被拒绝。严格限制布局范围可以降低误写风险，也让扩容步骤
保持可预测。镜像必须是普通文件，并且不能存放在目标 SD 卡上。

## 平台支持情况

| 平台 | 烧录与读回校验 | ext4 扩容 | 验证状态 |
| --- | --- | --- | --- |
| Ubuntu/Linux | 原生块设备 I/O | `sfdisk` + `e2fsprogs` | 已在本地实际执行 |
| Windows 10/11 | Windows 原生原始磁盘 I/O | WSL 2 原始磁盘桥接 / `losetup` 环回镜像回退 | 已在 Windows 11 + 内置 SD 卡槽完成全流程制卡与读回校验 |

Linux 与 Windows 均可选择在扩容后追加目录复制；Windows 的复制步骤同样由
WSL 2 执行，并需要与扩容相同的 Linux 工具。

Linux 后端是当前的主要实现和参考路径。Windows 后端使用 Windows API 完成
写盘，但只有在一台安装真实 SD 卡的 Windows 电脑上完整执行通过后，才适合将
Windows 版标记为稳定版本。详见
[平台支持说明](docs/platform-support.md)。

GitHub Actions 会在 Ubuntu 和 Windows 上运行单元测试及打包检查。这些任务
无法访问真实 SD 卡，也无法使用管理员权限进行原始磁盘写入。

## 安装

### Ubuntu

```bash
sudo apt update
sudo apt install python3 python3-venv util-linux parted fdisk e2fsprogs
sh scripts/install-linux.sh
```

原始块设备写入和文件系统恢复工具需要管理员权限，因此执行磁盘操作时应使用
`sudo`：

```bash
sudo .venv/bin/sdforge list
```

目录复制依赖 `mount`、`umount` 和 `/run`（通常由系统的 `util-linux` 提供）；
未指定 `--copy-source` 时不会执行复制步骤。

### Windows 10/11

先安装 Python 3.10 或更高版本，并确保 PowerShell 中可以调用 `py` 或
`python`。在普通 PowerShell 中运行安装脚本，脚本会自行请求管理员权限：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

ext4 扩容需要 WSL 2 和一个 Linux 发行版：

```powershell
wsl --install
wsl -u root -- apt update
wsl -u root -- apt install -y python3 util-linux parted fdisk e2fsprogs
```

然后打开**管理员权限的 Terminal 或 PowerShell**，执行：

```powershell
sdforge list
```

操作期间 WSL 发行版应保持运行。在程序输出 `EXPANSION_VERIFIED` 之前，不要
关闭 Windows 或拔出 SD 卡。

## 使用方法

列出候选磁盘：

```bash
sdforge list
```

`SYSTEM` 标记表示该磁盘包含当前正在运行的操作系统，永远不能作为目标。SD
卡的传输类型可能显示为 `usb`、`sd`、`mmc` 或 `sdbus`。

### 1. 拉取镜像与 SPEC2017 切片（只需一次）

出于安全与版权合规考虑，3.66 GB 的系统镜像（`assets/images/debian-boom-stop_1.img`）和 SPEC2017 切片（`assets/bishe/`）存放在实验室服务器 `mprc23` 的只读共享目录中，不随本公开仓库分发。

```bash
git clone https://github.com/haodongyan-research/mprc-sdforge.git
cd mprc-sdforge
sh scripts/install-linux.sh

# 交互式拉取：自动读取本机 VS Code / ~/.ssh/config 里已配置的服务器列表，
# 回车选中实验室服务器并填入群内共享目录路径即可开始拉取（支持断点续传与实时总进度，无需 sudo）
.venv/bin/sdforge fetch
```

也可以直接传入参数，或在项目根目录放一份未入库的 `sdforge.fetch.json`（已被 `.gitignore` 忽略），之后就能完全零参数运行 `.venv/bin/sdforge fetch`：

```json
{
  "server": "<实验室服务器IP>",
  "port": 22,
  "remote_path": "<群内共享的 assets 路径>"
}
```

```bash
# 命令行传参方式（自动匹配 VS Code / ~/.ssh/config 中对应的 Host，无需手填用户名）：
.venv/bin/sdforge fetch --server <实验室服务器IP> --port <SSH端口> --remote-path <共享路径>

# 仅预览自动识别到的 SSH 配置与同步命令，不开始下载：
.venv/bin/sdforge fetch --check
```

### 2. 插卡一键烧录（最简流程）

材料拉取完成后，插好空白 TF/SD 卡（确保电脑上只有这 1 张可移动 SD/USB 卡），直接运行：

```bash
sudo .venv/bin/sdforge burn
```

命令会自动完成以下动作：
- 自动定位唯一 SD/USB 卡（`--device auto`）；
- 自动使用 `assets/images/debian-boom-stop_1.img` 并校验预设 SHA-256（`71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb`）；
- 自动带上 `assets/bishe` 复制到目标卡的 `/root/bishe`；
- 打印完整计划并要求你输入短设备名（例如 `mmcblk0`）确认后，才开始写盘、回读校验、扩容和复制。

也可以先预览计划再烧录：

```bash
sudo .venv/bin/sdforge plan
```

### 3. 手动指定设备或自定义镜像

当插有多张可移动存储卡、使用自定义镜像、或在非交互脚本中执行时，请先用 `sdforge list` 获取完整设备 ID，并显式指定 `--device` 与 `--yes --confirm`：

```bash
sudo sdforge plan \
  --device 从_list_命令获取的设备_ID \
  --image assets/images/debian-boom-stop_1.img \
  --sha256 71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb \
  --copy-source assets/bishe \
  --copy-destination /root/bishe
```

在不访问磁盘的情况下检查并计算镜像哈希：

```bash
sdforge inspect --image /path/to/image.img
```

预览所选 SD 卡、扩容结果和最终分区边界：

```bash
sudo sdforge plan \
  --device 从_list_命令获取的设备_ID \
  --image /path/to/image.img \
  --copy-source /path/to/project \
  --copy-destination /root/bishe
```

确认计划无误后再执行烧录。`--sha256` 为可选项；提供后，程序会在写盘前确认
镜像就是预先批准的版本：

```bash
sudo sdforge burn \
  --device 从_list_命令获取的设备_ID \
  --image /path/to/image.img \
  --copy-source /path/to/project \
  --copy-destination /root/bishe \
  --sha256 71c35c035e26c0bd801f0c1db4693bf2b6e4e6fe68542499b6d79e62107d74bb \
  --yes \
  --confirm 从_list_命令获取的设备_ID
```

`--copy-source` 复制的是目录**内容**。例如源目录包含
`readckpt.riscv` 和 `extract_rate/`，目标 `/root/bishe` 会直接包含这两项，
不会生成 `/root/bishe/bishe/`。源文件权限、文件大小、SHA-256、目录结构及
符号链接目标都会校验。程序先在目标文件系统内建立临时副本，全部通过后才
替换 `/root/bishe`；因此失败时会保留原来已存在的 `/root/bishe`。

`--copy-destination` 默认就是 `/root/bishe`，可省略。复制阶段开始前会重新
计算源目录摘要；如果目录在 `plan` 后发生变化，烧录和扩容已经完成的运行会
停在 `copy` 阶段。恢复源目录到计划时的内容后，`resume` 可以只重试复制，
不会重新写镜像。

成功后，程序会输出 `EXPANSION_VERIFIED` 和本次运行记录目录。记录中包含所选
设备、镜像信息、目录摘要、每个执行阶段、失败原因以及最终容量报告。使用目录
复制时还会输出 `COPY_VERIFIED`。分发制作好的 SD 卡时，建议同时保留这份记录。

如果完整镜像读回校验已经通过，但后续扩容或复制失败，请重新连接同一张卡，
然后从失败阶段继续：

```bash
sudo sdforge resume --run sdforge-runs/YYYYMMDD-HHMMSS-label
```

`resume` 不会重新写镜像。尚未完成完整读回校验的运行仍会被拒绝；扩容或复制
已经到达可恢复阶段时，会复用已经校验的镜像和已扩容文件系统。

## 开发板启动后使用 bishe（SPEC2017 切片）

仓库内置的 `assets/bishe`（烧录后位于开发板的 `/root/bishe`）打包的是 **SPEC CPU 2017 的切片（checkpoint）**及其配套运行与校验脚本（`extract_rate/` 下的各 benchmark 切片与 `readckpt.riscv`）。

按仓库内材料制作并在板上启动后，进入 `/root/bishe` 并确认材料完整：

```bash
cd /root/bishe
ls -l
ls extract_rate
```

顶层三个 Shell 脚本和 `readckpt.riscv` 各有明确职责：

| 命令 | 用途 |
| --- | --- |
| `./run-readckpt-all.sh` | 依次运行所有 benchmark，读取 `.info` 和可执行程序并生成 `.runlog` |
| `./run-readckpt-all.sh remain` | 仅运行尚无 `.runlog` 的 benchmark，适合中断后续跑 |
| `./check_runlogs.sh` | 检查每个 benchmark 是否都有格式完整、包含 65 条记录的 `.runlog` |
| `./delete_runlogs.sh` | 删除所有 benchmark 的 `.runlog`，准备从头重跑 |

第一次运行时可以执行全量模式：

```bash
cd /root/bishe
./run-readckpt-all.sh
```

脚本会逐个进入 `extract_rate/<benchmark>/`。每次运行默认最多等待 660 秒，
超时后发送终止信号，并在 10 秒后强制结束。可以通过环境变量调整：

```bash
READCKPT_TIMEOUT=1200 READCKPT_KILL_AFTER=20 ./run-readckpt-all.sh
```

运行结束后，每个完成的 benchmark 目录应包含一个有效的 `.runlog`。如果
终端连接中断、开发板重启或某个任务超时，可以重新进入目录并使用续跑模式：

```bash
cd /root/bishe
./run-readckpt-all.sh remain
```

注意：`remain` 只要发现任意 `.runlog` 就会跳过该 benchmark，包括超时后留下
的空文件或未写满文件。因此续跑前先检查一次：

```bash
cd /root/bishe
./check_runlogs.sh
```

如果检查报告 `MISSING` 或 `INVALID`，而你想重新生成全部结果，请先清理旧
`.runlog`，再执行全量运行：

```bash
./delete_runlogs.sh
./run-readckpt-all.sh
```

也可以只删除检查结果中列出的无效 `.runlog`，然后再次执行
`./run-readckpt-all.sh remain`。全部运行结束后执行最终检查：

```bash
cd /root/bishe
./check_runlogs.sh
```

检查脚本要求每个 benchmark 至少有一个有效的 `.runlog`，并确认文件包含
1 条 `max_inst` 记录和 64 条 `event` 记录，共 65 行。全部通过时退出码为
`0`；可以通过下面的命令把检查和最终状态串起来：

```bash
./run-readckpt-all.sh remain && ./check_runlogs.sh && echo "ALL_BENCHMARKS_VALID"
```

如果需要清空本次结果并从第一个 benchmark 重新开始：

```bash
cd /root/bishe
./delete_runlogs.sh
./run-readckpt-all.sh
```

`.runlog` 是脚本生成的运行结果；仓库发布的 `extract_rate/` 不预置这些文件。
不要删除各 benchmark 目录中的 `.info` 或可执行程序，否则脚本会报告
`no .info file` 或 `no executable found` 并跳过对应 benchmark。

## Windows 磁盘说明

执行前先核对目标磁盘：

```powershell
Get-Disk
```

`sdforge` 会在写入期间将目标磁盘设为离线，完成原始写入后再将其恢复为在线。
ext4 扩容由 WSL 2 完成，并通过 `--bare` 挂载整块磁盘，避免 Windows 直接
访问 ext4。扩容辅助程序会检查 MBR、第 2 分区边界、ext4 UUID、特性、文件
系统状态、BOOT 分区哈希以及磁盘末尾是否存在未分配空间。

故障排查见 [Windows 说明](docs/windows.md)。目前这些高级说明文档提供英文
版本。

## 开发

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
pytest -q
python -m build
```

单元测试使用稀疏示例镜像，不要求连接真实 SD 卡。真实写卡测试会擦除目标卡，
因此必须单独执行。提交贡献时请说明测试平台以及是否使用了真实硬件，详见
[CONTRIBUTING.md](CONTRIBUTING.md)。

## 设计限制

- 镜像始终从磁盘第 0 字节开始写入，不会保留 SD 卡原有内容。
- 完整镜像都会读回校验，包括分区之间的空隙；这比不做校验的烧录更慢，但能
  发现存储介质故障。
- 目录复制会额外占用源目录大小及临时副本的空间；程序在写入前检查扣除现有
  占用后的可用空间，并为文件系统保留余量。目标已有同名目录时，旧目录会保留
  到新副本验证完成。
- 扩容假定第 2 分区可以从自身起点一直增长到磁盘最后一个扇区。带尾部元数据
  或第 3 分区的镜像会被拒绝。
- Linux 写入期间，已选设备快照必须保持不变。SD 卡消失或读卡器中换成了另一
  张卡时，本次运行会失败。
- Windows 后端需要完成真实 Windows 10/11 与真实 SD 卡的完整烧录、启动测试
  后，才能作为稳定版本发布。

## 维护与支持说明

- **本人不提供本项目的后续维护与技术支持**，仓库按现状（as-is）公开，仅供 MPRC 实验室的同学参考与复用。
- 本工具本质上是把“烧录镜像 → 扩容分区 → 拷贝 SPEC2017 切片”这一套流程自动化；**如果你自己能够手动或借助本工具独立完成烧卡，强烈建议自己动手操作并自行排查环境问题**。

本项目采用 MIT License。
