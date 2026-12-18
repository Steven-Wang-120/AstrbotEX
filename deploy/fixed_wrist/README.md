# JetMax 固定腕真机部署

## 当前版本 · 板载抓取

[现场联调单](ONBOARD_FIELD_PLAN.md)列出从只读核对到实物放回的步骤。交付为离线候选，默认仅观察，各轴仍需独立授权。配套控制端为 [98aeb87](https://github.com/sssxy-Mr2p5pi/jetmax_control/commit/98aeb879d083a588ac5e45299571be8af270a6f5)。Nano 本地运行 EX、关节驱动、Gemini 配准、三组分割模型和规划器。工作站只在回放或使用原有工作站流程时需要。配置好环境后，板载采集入口为 `./start-capture --onboard`。

通用模型和 Office 对同一掩膜的不同标签作为候选信息保留。第三个模型提供两侧夹指边缘。局部深度前景可补充未分类候选。决策模型先收到当帧编号和描述，必要时再看同帧图像。每帧编号只在本帧有效。新画面必须有唯一的空间匹配。执行端按可见宽度计算闭合角，使用预先生成的分段路线，在抬升前检查一次物体是否在夹爪下方。结果区分动作完成和实际夹持。

## 历史记录 · Step 3 空载版本

EX 工作站和 Nano 通过 Gemini 单摄和 ROS 2 Humble 关节驱动执行三个空载航点。EX 和控制仓库都使用 `real/fixed-wrist` 分支。当时的 EX 配套的控制提交为 `c100014f4620805f2f260b06c0cb4580a690954d`。[EX 真机分支](https://github.com/sssxy-Mr2p5pi/AstrbotEX/tree/real/fixed-wrist) · [控制端配套提交](https://github.com/sssxy-Mr2p5pi/jetmax_control/commit/c100014f4620805f2f260b06c0cb4580a690954d)

驱动版本为 0.3.0。肘轴可用范围为 472–668 raw，肩肘到位容差为 ±7 raw，底座为 ±5 raw，连续停稳窗口为 400 ms。夹爪使用 PWM2，有效指令范围为 10–83°，预开为 10°。板端回执确认指令已写入。驱动保留关节终态错误，逐轴 `reset_error` 服务用于清除已确认的错误。

2026-12-10 真机按转台坐标 x=200 mm、y=0 依次完成悬停、下探和抬升。前两段完成后通信超时，第三段从当时实读姿态续跑。每个航点均保存了三对新的配准 RGB-D。位移超差或螺钉匹配失败时，执行器记录视觉结果并继续。关节到位、会话、帧龄和写入回执仍由执行器核验。

| 航点高度 | 三帧中最大螺钉位移偏差 | 8 mm 视觉核验 |
| --- | --- | --- |
| 悬停 110 mm | 7.16 mm | 通过 |
| 下探 58 mm | 5.74 mm | 通过 |
| 抬升 88 mm | 8.48 mm | 超差 |

## 从源码重建交付包

在空目录内运行下列命令。将 `JETMAX_WEIGHTS` 设为已有模型目录的绝对路径。空载航点以螺钉和深度图定位，当前 Nano 和工作站包均包含抓取感知所用的三个模型。打包时按下表校验外部文件。

| 文件 | SHA-256 |
| --- | --- |
| `yolov8n-seg.pt` | `a7cd8f929e1903d78a12a48efecab430209f18dc46cb96c3599a5980c63c423c` |
| `office-5cls.pt` | `0e9a3714827d3414fb33322b8a2c23e72f65180470d4585e277d89324d1f7188` |
| `best.pt` | `5f2bf2b3ec632ef6c9a08693dd0aa6f1bbc5f6b20c4afb14db36bc40b5ae6a1c` |

```bash
git clone --single-branch --branch real/fixed-wrist https://github.com/sssxy-Mr2p5pi/jetmax_control.git control
git -C control checkout --detach 98aeb879d083a588ac5e45299571be8af270a6f5
git clone --single-branch --branch real/fixed-wrist https://github.com/sssxy-Mr2p5pi/AstrbotEX.git ex
python3 ex/scripts/fixed_wrist/package.py --control control \
  --capture-code ex/scripts/fixed_wrist/gemini --weights "${JETMAX_WEIGHTS:?set JETMAX_WEIGHTS}" --out packages
(cd packages && sha256sum -c SHA256SUMS)
(cd packages/nano && sha256sum --quiet -c SHA256SUMS)
(cd packages/station && sha256sum --quiet -c SHA256SUMS)
```

打包后，EX 的 `driver.yaml` 同时进入 Nano 的驱动包，安装名为 `fixed_wrist.yaml`。交付 profile 默认 `observe`、`auto`、`capture_timing_verified=false`。现场核实当次关节会话与曝光时序后，空载入口读取该次核验过的配置。

## 在 Nano 检查候选

1. 在新目录解开 `nano.tar.gz`，运行 `sha256sum -c --quiet SHA256SUMS`。每次试验使用独立的数据目录。
2. 读取 `data/profiles/default/jetmax_real.json`。初始模式为 `observe`。工作站使用包内同一份 `real.json`。
3. 进入 Humble 环境并加载当前在线驱动的接口。设置 `ROS_DOMAIN_ID=0`、`ROS_LOCALHOST_ONLY=1` 和 `RMW_IMPLEMENTATION=rmw_cyclonedds_cpp`。
4. 设置 `PYTHONPATH="$PWD:$PYTHONPATH"` 和 `ASTRBOTEX_DATA_DIR="$PWD/data"`。使用现场 EX 环境的 Python 运行 `scripts/fixed_wrist/probe_ex.py --seconds 10 readonly.jsonl`。此探针只启用 worldstate。
5. 核对四路状态的来源、会话、容差和写入时间。旧驱动仍可提供运维遥测。候选在 ABI 不符时将控制用位置标成 unknown。
6. 单独构建驱动时，先加载 `/opt/ros/humble/setup.bash`。在候选目录运行 `colcon build --base-paths driver-src --executor sequential --cmake-args -DBUILD_TESTING=OFF`。候选配置随包安装为 `config/fixed_wrist.yaml`。构建不会切换服务。切换时必须同时核对实际进程参数、接口覆盖路径、会话和已加载配置。

## 附录 · 旧工作站和测量流程

以下内容用于复现原来的双摄测量和固定量块实验。当前板载版本无需填写固定方块尺寸或补测腕摄，使用上方现场联调单。

### 获取双摄原图

现场 icSpring 的稳定设备路径和实际发布话题已写入 profile。请用实物核对左右指垫。Gemini 使用序列号 CV2TC510009H，专用 RGB、对齐深度和 CameraInfo 共用帧头。记录机构姿态、桌面基准和相机频率。旧腕摄发布器在取帧后打时间戳；受控运行前需实测其缓冲及时间误差。

相机空闲时，在 Nano 候选目录启动 Gemini 采集。使用具备 Orbbec SDK、OpenCV 和 Humble 的环境。设置 `PYTHONPATH="$PWD:$PWD/gemini:$GEMINI_SDK_PATH:$PYTHONPATH"`，再运行 `python scripts/fixed_wrist/publish_gemini.py --serial CV2TC510009H`。已有进程拥有设备时，先使用它的同步 RGB-D 输出，或安排独占采集窗口。

在工作站解开 `station.tar.gz`。使用有 CUDA 的 PyTorch、Ultralytics 8.3.228、NumPy 和 OpenCV 环境。示例使用现场配置本机 SSH 别名 `jetmax`。

```bash
export PYTHONPATH="$PWD:$PYTHONPATH"
python scripts/fixed_wrist/workstation.py --ssh jetmax --remote-root "$NANO_CANDIDATE" \
  --weights weights --profile deploy/fixed_wrist/real.json --output "$NEW_RUN" --frames 16
python scripts/fixed_wrist/review_video.py "$NEW_RUN" --fps 5
```

`NEW_RUN` 必须是新目录。去掉 `--frames` 可持续采集。SSH 在同一会话建立本机 Unix socket 转发，供 Nano 向工作站核对每段实际轴序。每路 MP4 并排显示原图和分割，`video-index.json` 可查原帧哈希与显示顺序。录像按指定帧率播放。曝光时间以帧记录为准。

### 填写实测值

复制 `survey.example.json`。用毫米填写测量表；运行 profile 的几何字段用米。所有照片关联机位、原始帧键、三个臂轴 raw 和拍摄方向。

| 测量 | 填写方法 |
|---|---|
| 方块、夹爪和桌面 | 量方块长宽高。分别量两指垫有效长宽厚、夹持中点到固定工具基准的偏移、两垫连线方向。记录至少三个分散的桌面点和另一个留出点。 |
| Gemini 安装 | 以转轴为水平原点，记录镜头向前、向左和向上的粗偏移。用两个以上实测转台角度观察多个已量方块角点。按相同顺序填相机点与基座点。另留独立姿态。 |
| 腕部镜头 | 记录实际输出分辨率。每个视角至少记录六个可识别角点。用至少三个训练姿态和独立留出姿态，覆盖多个深度与倾角。记录曝光时 TCP 和转台角。 |
| 三轴映射 | 在受控标定阶段记录多组已知关节角和 raw。肩、肘的角参考按固定腕 FK 的轴定义填写。保留独立姿态核对。 |
| 开度和回差 | 对开、合两个方向分别量指垫净距。每档记录指令度、毫米、像素间距和帧键。留出中间档核对两条曲线。 |
| 整臂净空 | 量连杆、相机支架和工具的保守外包半径。用 `keepout_boxes_m` 记录靠近行程的桌板、支架等实物包围盒，每项按 X/Y/Z 各填 [最小, 最大]。保留对应照片和可走 raw 区间。 |

将 `split` 填为 `fit` 或 `holdout`，两组使用不同的 `pose_id`。在工作站分别运行以下命令，生成独立求解结果。

```bash
python scripts/fixed_wrist/calibrate.py survey.json optical-fit.json --section cameras
python scripts/fixed_wrist/calibrate.py survey.json mechanical-fit.json --section mechanical
```

机械求解器输出已提供的尺寸、桌面、raw 映射与量规曲线。相机求解器输出刚体变换和留出误差。腕部横向毫米误差使用留出角点的深度。完整 TCP／基座对位仍须用量块核对。将实测结果、误差、清距、料位和经空载观察的动作参数填入两端相同 profile。用原始测量文件的 SHA-256 关联证据。

### 旧版固定量块受控动作验收

完成只读对位后，先空载验证原生 Action 实际经过的中间姿态、停稳、取消和净空。确认加载的是同一套新接口与实测 10–83° 配置。工作站和 Nano 对每个新分段一致验算；下发时再次检查最老相关帧是否仍在该 profile 的帧龄阈值内。面向 EX 的安装配置样例是 `deploy/fixed_wrist/basic.commissioned.json`。现场审批后启用这个 owner 并配置已量的 `action_defaults`、`action_limits`、`lift_profiles` 和放回区域，使用 StructuredBackend、C 组与既有可信通道。

依次用“接近基座相机的方块”、“抓取基座相机的方块”和“放回 <料位>”提交单步命令。保留同一调用方与会话。每一步用 `execution.get` 核对终态事件和实际分段 Goal。标注双垫净距、微抬前后同一目标的表面高度、保持时长及放回后的开度。掉帧、换代、证据不足或重启导致交接失效时，按账本检查占用和原 Goal。夹爪 PWM 无回读，停止发送或程序退出后仍可能维持上次指令，实物阶段需现场监督卸载。

### 20 mm 棋盘格

使用原始方向的彩色图。每个平面指定一个矩形 ROI，避免让夹爪边缘和另一靶面进入同一子阵列。在工作站运行 `python scripts/fixed_wrist/checkerboard.py INPUTS.json NEW_OUTPUT`。输入格式如下。

```json
{"square_mm":20,"max_pnp_rms_px":1,"frames":[{"id":"base01","image":"frame-001/rgb.png","rgbd":true,"rois":{"A":[320,150,419,343]}},{"id":"wrist01","image":"camera1-005.jpg","frame_key":"wrist/<exposure_ns>","rois":{"W":[115,0,460,265]}}]}
```

坐标按原图像素填写，依次为左、上、右、下。输出包含子阵列角点、叠图、光学坐标位姿、重投影误差、配准深度与相邻角点实测间距。Gemini 输入需要同目录下有带哈希的 `capture.json` 和 `depth_m.npy`。腕摄内参未知时仅输出二维角点。重复棋盘格的可见子阵列原点应由现场标记与机械基准对应后再写入测量表。
