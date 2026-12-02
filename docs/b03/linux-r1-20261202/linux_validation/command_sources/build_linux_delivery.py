from __future__ import annotations
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import zipfile

AUDIT=Path(__file__).resolve().parent
EXPORT=AUDIT/'export'
BASE=Path('D:/Code/B03_FULLFLOW_20261201')
ROOT=Path('D:/Code/B03_FULLFLOW_20261202_LINUX_R1')
ARCHIVE=ROOT.with_suffix('.zip')
PYTHON=Path('D:/Code/b03-step1-20261129/venv/Scripts/python.exe')

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))
def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def md(name,text):(ROOT/name).write_text(text.strip()+'\n',encoding='utf-8')

def main():
    final=read(EXPORT/'evidence/linux-full-final-06.json')
    native=read(EXPORT/'evidence/native-ros.json')
    assert final['status']=='PASS' and final['tests_run']==1654 and final['source_hashes_unchanged']
    assert native['status']=='PASS' and native['tests_run']==12
    assert not ROOT.exists() and not ARCHIVE.exists()
    for name,digest in read(EXPORT/'EXPORT_SHA256.json')['files'].items():
        assert (EXPORT/name).resolve().is_relative_to(EXPORT.resolve())
        assert sha(EXPORT/name)==digest,name
    for name,digest in read(BASE/'PACKAGE_SHA256.json').items():assert sha(BASE/name)==digest,name
    shutil.copytree(BASE,ROOT)
    history=ROOT/'history/pre_linux_G05';history.mkdir(parents=True)
    for name in ['PRODUCT_FILES.json','HANDOFF_STATE.json','SOURCE_INDEX.json','BUILD_VERIFICATION.json',
                 'CURRENT_STATE.md','START_HERE.md','NEXT_WORK.md','PERSISTENCE_VERIFICATION.md']:
        shutil.copy2(ROOT/name,history/name)
    delivery=read(EXPORT/'evidence/LINUX_DELIVERY_FILES.json')
    for item in delivery['files']:
        src=EXPORT/'changes'/item['path']
        assert sha(src)==item['sha256']
        assert sha(AUDIT/'work/repo'/item['path'])==item['sha256'],'local mirror mismatch: '+item['path']
        shutil.copy2(src,ROOT/'repo'/item['path'])
    for name,target in [('evidence','evidence/linux_20261201'),('reference','reference/linux_20261201'),
                        ('tools','linux_validation/recorded_tools')]:
        shutil.copytree(EXPORT/name,ROOT/target)
    for name in ['PROGRESS.md','WORKSPACE.json']:
        shutil.copy2(EXPORT/name,ROOT/'linux_validation'/name)
    for name in ['PORTABILITY_FIXES.md','CONTROLLER_03_FACTS.md']:
        shutil.copy2(AUDIT/name,ROOT/'context'/name)
    shutil.copytree(AUDIT/'reviews',ROOT/'evidence/linux_code_review')
    commands=ROOT/'linux_validation/command_sources';commands.mkdir()
    for path in AUDIT.glob('*.py'):
        shutil.copy2(path,commands/path.name)
    old=read(BASE/'PRODUCT_FILES.json')
    paths={x['path'] for x in old['files']}|{x['path'] for x in delivery['files']}
    files=[{'path':n,'sha256':sha(ROOT/'repo'/n),'bytes':(ROOT/'repo'/n).stat().st_size} for n in sorted(paths)]
    assert len(files)==71
    write(ROOT/'PRODUCT_FILES.json',{
        'base_head':old['base_head'],'acceptance':'LINUX_SOFTWARE_AND_ISOLATED_NATIVE_ROS_ONLY',
        'source':'/home/jetmax/b03-fullflow-20261201/work/repo','previous_manifest':'history/pre_linux_G05/PRODUCT_FILES.json',
        'full_tests':1654,'full_exit':0,'skipped':0,'native_ros_tests':12,'native_ros_exit':0,
        'changed_since_G05':22,'files':files,'production_deployed':False})
    write(ROOT/'HANDOFF_STATE.json',{
        'scope':'B03_FULL_WORKFLOW_LINUX_CONTINUATION','edition':'LINUX_R1','base_head':old['base_head'],
        'software_tests':1654,'software_exit':0,'skipped':0,'native_ros_tests':12,'native_ros_exit':0,
        'native_ros_scope':'HUMBLE_GENERATED_0.3.0_TYPES_EX_FRAMEWORK_SQLITE_FAKE_BACKENDS_DOMAIN_89',
        'changed_files_since_G05':22,'cumulative_manifest_files':71,
        'controller_archive_sha256':'fad64dc85f93f637c76bfb2ae1b8af2474ae9675987873a9568b56f0ed0f3c71',
        'controller_packages_version':'0.3.0','full_upstream_controller_commit_verified':False,
        'existing_live_interface_prefix_version':'0.1.0','new_source_deployed_to_production':False,
        'real_hardware_goals_sent':0,'physical_stop_verified':False,
        'formal_segment_store_wiring':'TO_IMPLEMENT_DEFAULT_NONE',
        'owner_plugin_migration':'TO_IMPLEMENT','joint_stop_proof':'TO_IMPLEMENT',
        'real_B04_and_AEB':'NOT_JOINTLY_VERIFIED','pending_native_crash_and_real_60s_retention':'NOT_RUN',
        'remote_workspace':'/home/jetmax/b03-fullflow-20261201','current_entry':'START_HERE.md'})

    md('START_HERE.md',r'''
# B03全流程交付：Linux R1接续入口

这是G05之后在JetMax/Ubuntu 22.04 ARM64、Python 3.10/Humble上修补和验收的累计版本，包含原①到⑤、22份规范、完整方案、Gemini历史报告及最新Linux证据。整个B03仍有产品接线和现场工作，不能把本包写成全流程/真机已完成。

1. 先运行python3 CHECK_PACKAGE.py核验本包，阅读CURRENT_STATE.md、FULL_WORKFLOW.md和NEXT_WORK.md。
2. 当前实际工作区是/home/jetmax/b03-fullflow-20261201/work/repo；本包repo/为相同产品修改的完整源码快照。旧G05和原始项目未覆盖，Git历史不随包提供。
3. 最新验收：Linux完整1654项一次退出0、未跳过；真实Humble隔离ROS 12项退出0。早期失败、600秒中止、分批补验和1650项竞态失败均保留。

| 入口 | 内容 |
|---|---|
| CURRENT_STATE.md / NEXT_WORK.md | 已完成、待实现、未验证与后续顺序 |
| context/LINUX_ACCEPTANCE.md | 本轮准确范围、修补和证据 |
| PERSISTENCE_VERIFICATION.md | 用户要求保留的持久化未验证项 |
| PRODUCT_FILES.json | 累计71份差异/新增文件；本轮比G05改22份 |
| repo/ | 完整EX累计源码，基线6fc2ebce7471e46016843ee10ee4f6ebd1993d6d |
| reference/linux_20261201/controller_0.3.0/ | 取得并固定的0.3.0节点与接口源代码 |
| evidence/linux_20261201/ | 全部Linux/ROS日志、命令、失败与哈希 |
| linux_validation/ | 实际设备工作区记录、测试脚本与命令源 |
| specs/ | 原22份规范、完整技术方案和历史报告 |

0.3.0两个包已在独立目录构建，12项测试使用真实rclpy/生成接口、EX客户端/授权/SQLite及内存后端，域89且仅本机。既有驱动仍加载0.1.0安装前缀；不能因为current目录指向0.3.0就当成运行版本已替换。未向真实机械臂发Goal或停止服务，未替换/重启原服务。

当前B03正式组合仍默认segment_store=None；真实owner插件迁移、多目标联合停车证明、B04/AEB现场联调和分级真机未完成。旧资料里的部署、多模型和早期“未实现”表述均为历史，不是当前指令。delivery/CODEX_FILES.json仍是④旧清单；根PRODUCT_FILES.json为当前产品清单。
''')
    md('CURRENT_STATE.md',r'''
# B03当前状态：Linux R1

①到⑤的真实父授权、SQLite意图、固定参数/原UUID、资源、恢复、进程故障、终态/快照同事务已经实现并通过本地框架验收。本轮在JetMax进一步修补8份产品文件及14份测试文件，累计71份差异/新增文件，未合并上游或原Windows运行项目。

本轮完成：Python 3.10锁冲突计数、超时后的内部重复终态、HTTP/1.1响应关闭兼容、迟到ACK在原lane继续接原句柄结果、停止时已选后台步骤的有界收束、配置CAS检查与写入互斥、unknown提交前关闭准入。完整1654项Linux回归退出0、无跳过；12项真实Humble隔离验收通过。版本/命令/原始失败日志见context/LINUX_ACCEPTANCE.md和evidence/linux_20261201/。

| 范围 | 当前结论 |
|---|---|
| 0.3.0接口和节点 | 22份源文件与设备固定归档一致；独立构建及实际生成类型通过；目录0d2cb7b不是完整Git提交证明 |
| 原生ROS SDK | 拒绝、固定UUID、反馈/结果、重复/冲突、写失败、关门取消、关闭端口恢复、取消拒绝有界重试、迟到接纳、短缓存遗忘通过 |
| 实际0.3.0控制端 | 四个真实节点配合字面FakeBackend，raw与PWM结果、单共享总线、busy和单关节取消隔离通过 |
| 正式应用启动 | 待接线；LocalPluginManager仍默认segment_store=None，显式测试接缝不等于正式启用 |
| 实际owner插件 | 待迁移父授权、必需段、固定参数、期限和受控引用；不能只改配置 |
| 多目标停车证明 | 待扩展合同/实现；单UUID证明不能释放其他未决资源；0.3.0物理停止字段仍为false |
| ROS进程崩溃与缓存 | os._exit段库窗口已验证；真实ROS发送窗口崩溃/驱动重启和真实60秒保留期尚未完成 |
| B04与AEB | 可信任务上下文和本地上层链路已测；实际传感/视觉来源、外部宿主与去重补查未联合验收 |
| 真实运行驱动 | 只读加载路径仍为0.1.0；独立0.3.0测试不能代替现场版本对齐 |
| 真机与持久性 | 物理停稳/负载/实际断电/磁盘故障未验证，旧0.1实机记录不覆盖新代码 |

已登记段结果成功不等于任务完成；owner仍须形成完整必需段计划。EX主干是父终态、资源及终态快照唯一提交入口，B04只供观测。超时和故障不等待未来数据；晚到事实追加保存，原终态/快照不回写。
''')
    md('NEXT_WORK.md',r'''
# 下一阶段顺序

从当前Linux R1继续，不重开五组、不重新审整份PR7。保护实际Git/源码和原服务；工作区/home/jetmax/b03-fullflow-20261201的PROGRESS.md及evidence/为设备侧接续依据。

1. 正式应用接线：按实际应用生命周期创建/关闭段库与coordinator，恢复原父账本/资源和全状态子段后才判断准入。默认None尚未接通，不能只强改开关。
2. 实际owner迁移：取得对应完整插件源和可信版本；形成稳定必需段、固定参数/原UUID与期限，调用受控入口。0.3.0归档只有驱动/接口，不包含EX owner。新版EX合并仍需逐个核对授权、账本、环境生命周期和主干提交接缝。
3. 多目标停车：先确定可审核合同及实际正向证据，扩展逐段处置。错task/owner/UUID/revision、缺目标、只有ACK都不放行；未知仍及时记账并保留资源。不得手工void/清库/换号重发。
4. 补完整应用无硬件链路：复用已通过的真实Humble SDK和0.3.0构建；补真实启动到owner报告、B04引用及主干快照、上层补查。J15–J24仍按逐项范围验收；不能把12项SDK用例替代所有S1项目。
5. 补真实ROS崩溃/断线、控制端重启/遗忘、实际60秒缓存保留和高频反馈/满队列。独立domain、数据目录与测试端点先核空闲，保持原UUID、非零目标取消和零时间戳，不重发运动。
6. B04/AEB实接：只读核raw/state、视觉、epoch/session、采样/回包时间、NaN/null与过期；故障仍即时提交缺失快照，迟到数据另存。核实际宿主/客户端源码和控制通道、提交回执、query/cancel/去重补查，不能只凭独立客户端源码判兼容。
7. 真实版本/现场：当前运行前缀0.1.0与独立0.3.0并存，先核实际加载源、overlay和只读数据。正式替换、启用和真实运动须有明确范围及审核profile；本轮没有做这些操作。物理停稳、负载、断电/急停保持未验证。

更新FULL_FLOW_TEST_MATRIX和持久化清单，记录PASS/FAIL/NOT_RUN/BLOCKED、精确版本、命令及退出码。已有通过用例只在代码变更、失败或未解疑点需要时重跑。真实运动不能被“一键验收”隐式触发。
''')
    md('PERSISTENCE_VERIFICATION.md',r'''
# 持久化验证与剩余事项

已在JetMax/Python 3.10实际SQLite与文件系统上跑过父/段、原UUID/参数/期限、失败封闭、重复/冲突、CAS/分页、进程os._exit及两次冷恢复；1654项整体退出0。真实Humble额外在服务端核对发送前原记录已提交、取消前审计已保存、重复不多发送、取消/查询仍为原UUID。

以下仍不能写成通过：

| 范围 | 未完成验证 |
|---|---|
| 存储持久性 | 实际断电、物理磁盘故障/满盘、设备权限实际变更；os._exit不是断电 |
| ROS恢复 | 真实发送/接纳/结果窗口进程崩溃、驱动重启、真实60秒保留/遗忘和网络中断 |
| 规模 | 长期实际部署数据与设备负载；逻辑时钟状态序列不是实时性能结论 |
| 正式接线 | 应用启动、owner必需段和实际控制插件适配尚未完成 |
| 物理与来源 | 多目标联合停车证明待实现，真实B04/物理停止/负载证据链未验证 |
| 上层 | 实际AEB宿主持久受理、通知丢失后的查询和外部去重补查未联合验收 |

## P01–P13逐项范围

| 编号 | 本轮已有证据 | 继续保留的边界 |
|---|---|---|
| P01 | Linux记录回读与0.3.0实际生成Goal进入模拟服务端 | 真实owner的完整参数/必需段计划待适配 |
| P02 | 实际SQLite提交后发送，写失败不发送 | 实际断电与物理存储故障未验证 |
| P03 | 重复/冲突在原生服务端保持一次SendGoal | 多客户端/长期设备负载下的并发压力未验证 |
| P04 | 失败封闭、守卫与取消审计；原生写失败零发送 | 物理满盘、损坏与OS权限实际变更未验证 |
| P05 | 四个实际进程os._exit窗口及二次冷恢复 | 不是实际ROS进程发送窗口/驱动崩溃或断电 |
| P06 | Linux全状态分页和固定水位用例通过 | 长期部署规模与真实负载未验证 |
| P07 | 关闭端口后仍从共享根节点跟踪原目标 | 真实驱动重启、域切换与网络中断未验证 |
| P08 | EX真实账本/段库快照引用和同事务提交 | 实际B04来源及外部接收端往返未联合验收 |
| P09 | 框架锁序与实际rclpy选定用例通过 | 高频反馈、满队列及故障压力仍未验证 |
| P10 | 部分目标证明不得解除其他资源；0.3.0停止字段/ACK语义已核 | 联合证明待实现；物理停稳与负载证据未验证 |
| P11 | coordinator/ledger恢复审核通过且门仍关闭 | 正式启动store接线和独立开门条件待实现 |
| P12 | 0.3.0归档22文件、两包独立构建、12项真实Humble假后端通过 | 现驱动仍加载0.1.0；实际启用与真机未验收 |
| P13 | 取消审计先存，实际CancelGoal原UUID/零时间戳和有界拒绝重试 | 内存服务端短缓存测试不覆盖真实60秒保留/遗忘和物理停止 |

上述用例均可在evidence/linux_20261201/linux-full-final-06.log和native-ros-05.log追查。context/FINAL_DELIVERY_VERIFICATION.md保留原P01–P13历史表，以本页、CURRENT_STATE.md及最新Linux验收为准。原始失败及有界超时记录完整保留，没有清除未知账本或用取消ACK代替停止证明。
''')
    md('context/LINUX_ACCEPTANCE.md',f'''
# Linux R1验收

执行地点：JetMax astrex，/home/jetmax/b03-fullflow-20261201/work/repo。Windows保留同版修补镜像。范围为B03通用客户端及必要框架修补，没有部署到原服务。

- 完整Linux软件：{final['tests_run']}项，退出{final['stages'][0]['exit']}，未跳过，{final['seconds']:.3f}秒，测试前后源码哈希相同。证据evidence/linux_20261201/linux-full-final-06.json/log。
- 原生ROS：12项，退出0；Humble/Python 3.10、实际0.3.0生成接口和EX/SQLite，域89且仅本机。包含实际0.3.0四节点的FakeBackend。证据native-ros-05.log及native-ros.json。
- 定向：原目标恢复48项；生命周期71项含原启动/停止竞态20次；88项定向、取消/租约40次复验、上层66项定向及5项最终协调复查。两份接口/节点包独立构建成功，未把构建称作上游colcon测试通过。
- 全部修补和测试夹具修正见PORTABILITY_FIXES.md；8份产品文件和14份测试文件比G05变化，累计71份清单。

首轮1646项有5失败5错误；后续600秒整轮中止、按1432+216补验、1650项整轮一个停止竞态失败、1652项整轮三个失败均原样归档；后者已补两个产品反例，修正期限夹具同步，88项定向通过。其后1654项第03轮的两个失败也保留，均为测试协调/收尾问题，修正后两个用例各20次共40次通过；产品文件与第03轮完全相同。第04轮2失败2错误（3个用例，含一次收尾失败）也保留；其后仅修改3个测试文件，66项定向通过，包括3例各20次重跑，并补5项最终协调复查。产品仍未变；第05轮648.294秒1653通过、1错误：200个命令建场越过5秒上下文TTL。该功能用例固定逻辑时钟后，600个命令及两项独立真实期限反例通过；第06轮只改该测试文件，产品仍相同。最终整轮只扩展结果打印以便异常时立即保留堆栈，发现顺序及所有1654项不变。原生首轮3失败，修正两处测试设置后定位真实迟到ACK缺口；同脚本修补后12项通过，生命周期修补后又完整通过12项。

没有真实机械臂Goal、停止服务或外部模型调用。真实运行驱动加载0.1.0路径；测试0.3.0目录不等于生产升级。正式启动/插件迁移/联合停车/B04与AEB实接及现场项仍见CURRENT_STATE.md。
''')
    md('README_开始这里.md','本包为B03全流程Linux R1累计交付。先读START_HERE.md，再运行python3 CHECK_PACKAGE.py。最新1654项软件及12项隔离ROS通过，正式启用和真机仍有待办。')
    md('context/LINUX_REPRODUCE.md',r'''
# 已验证JetMax目录的复验入口

这些命令对应现有独立工作区 /home/jetmax/b03-fullflow-20261201，不指向运行中的EX。先核CURRENT_STATE和源码哈希，仅在改动、失败或疑点需要时重跑。

软件整轮：

```bash
cd /home/jetmax/b03-fullflow-20261201/work/repo
/home/jetmax/b03-fullflow-20261201/venv/bin/python -E -B -X utf8 -m unittest discover -s tests -v
```

原生模拟验收：

```bash
source /opt/ros/humble/setup.bash
source /home/jetmax/b03-fullflow-20261201/work/controller_ws/install/local_setup.bash
export ROS_DOMAIN_ID=89 ROS_LOCALHOST_ONLY=1 RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
/home/jetmax/b03-fullflow-20261201/venv/bin/python -B -X utf8 /home/jetmax/b03-fullflow-20261201/tools/test_native_ros.py
```

原生脚本含原工作区固定路径；迁移到新Linux目录前需要适配并复核路径。它先检查测试域外来节点，再使用内存ActionServer和实际0.3.0节点的FakeBackend。两个接口/节点包必须来自同一份0.3.0源归档。不要省略ROS环境或给原生运行添加-E，否则无法载入rclpy；软件整轮使用-E隔离环境。

设备已存在的venv为Python 3.10，使用system-site-packages接入Humble；本轮仅在独立venv安装pyzmq 27.3.0和websockets 16.1。构建命令和包版本在evidence/linux_20261201/controller-build.json与源码事实报告；BUILD_TESTING=OFF并非上游测试通过。

本包linux_validation/recorded_tools及local_command_sources是实际执行记录，包含历史失败轮次和一次性防覆盖守卫，不能把全部脚本顺序执行当成安装流程。真实硬件Goal、服务替换与正式启用不包含在以上命令内。
''')
    md('NEXT_SESSION_PROMPT.txt','继续B03全流程Linux R1。先读START_HERE.md、CURRENT_STATE.md、NEXT_WORK.md及context/LINUX_ACCEPTANCE.md。已有1654项Linux整体及12项真实Humble假后端验收，8份产品与14份测试文件修补已保存；不要重做已完工作。设备工作区/home/jetmax/b03-fullflow-20261201，先核SSH/AGENTS/状态。按正式启动接线、实际owner迁移、联合停车、剩余ROS与B04/AEB顺序推进。现驱动仍加载0.1安装前缀；不隐式替换服务或发真实运动，最终保留持久化未验证清单。')
    workflow=(ROOT/'FULL_WORKFLOW.md').read_text(encoding='utf-8')
    md('FULL_WORKFLOW.md','# Linux R1更新\n\n1654项软件和12项真实Humble假后端通过。以下流程图文仍适用，正式启动/实际插件/联合停车与现场项按CURRENT_STATE.md。\n\n'+workflow)
    verification=(ROOT/'context/FINAL_DELIVERY_VERIFICATION.md').read_text(encoding='utf-8')
    md('context/FINAL_DELIVERY_VERIFICATION.md','# Linux R1最新范围\n\n当前逐项P01–P13范围见根目录PERSISTENCE_VERIFICATION.md；本轮0.3.0源码、Linux及选定Humble假后端用例已验证，正式接线与现场仍未完成。以下内容为G05及更早的历史记录，不能将其中“0.3.0未取得、本机无rclpy”等旧状态当作当前事实。\n\n'+verification)
    matrix=read(ROOT/'FULL_FLOW_TEST_MATRIX.json')
    for row in matrix:
        section=row['环节']
        if section=='真实ROS通信':row.update({'本地状态':'HUMBLE_0.3_FAKE_12_PASS','剩余状态':'FORMAL_APP_AND_FIELD_NOT_RUN','已有证据入口':'evidence/linux_20261201/native-ros-05.log','下一步':'正式应用和实际owner接线后补ROS进程崩溃窗口'})
        elif section=='控制端版本':row.update({'本地状态':'SOURCE_0.3_PINNED_AND_BUILT','剩余状态':'LIVE_0.1_ALIGNMENT_PENDING','已有证据入口':'context/CONTROLLER_03_FACTS.md','下一步':'核0.1实际加载与0.3生成接口对齐，真实版本启用尚未进行'})
        elif section=='取消与超时':row.update({'本地状态':'LOCAL_AND_NATIVE_SELECTED_PASS','剩余状态':'REAL_DRIVER_RETENTION_NOT_RUN','下一步':'补实际60秒保留和ROS进程崩溃、控制端重启，不换原UUID'})
        elif section=='版本与迁移':row.update({'验收内容':'固定Linux R1累计71份文件哈希','本地状态':'71_FILES_1654_PASS','剩余状态':'NOT_MERGED_NOT_DEPLOYED','下一步':'按新版EX实际差异适配，保留PR7冻结基线和原项目'})
        elif section=='发送前持久化':row.update({'本地状态':'LINUX_SQLITE_AND_NATIVE_COMMIT_PASS','剩余状态':'POWER_AND_PHYSICAL_DISK_NOT_RUN','下一步':'正式接线及真实断电/磁盘故障仍须分项验证'})
        elif section=='实际控制插件':row.update({'本地状态':'OWNER_REFERENCE_0.2_NO_0.3_OWNER','下一步':'取得目标EX owner源码，迁移父授权及完整必需段计划'})
        elif section=='崩溃与恢复':row.update({'本地状态':'LINUX_PROCESS_FAULT_PASS','下一步':'补真实ROS进程窗口和控制端重启，不以os._exit代替断电'})
        elif section=='只读真实驱动':row.update({'本地状态':'PROCESS_PATH_VERSION_ONLY','剩余状态':'REAL_STATE_DATA_NOT_RUN','已有证据入口':'evidence/linux_20261201/live-driver-loading-paths.json','下一步':'实际加载路径已核0.1.0；继续只读数据来源和时间语义验证'})
    write(ROOT/'FULL_FLOW_TEST_MATRIX.json',matrix)
    with (ROOT/'FULL_FLOW_TEST_MATRIX.csv').open('w',encoding='utf-8-sig',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(matrix[0]));writer.writeheader();writer.writerows(matrix)
    write(ROOT/'SOURCE_INDEX.json',{'base_package':'B03_FULLFLOW_20261201.zip','base_archive_sha256':'a0a7481b4316d7a9aeb038eb55562dbb3b1efab1017c67efcc1b1b92f570adfb',
        'linux_export_manifest':'evidence/linux_20261201/LINUX_DELIVERY_FILES.json',
        'latest_product_manifest':'PRODUCT_FILES.json','historical_index':'history/pre_linux_G05/SOURCE_INDEX.json'})
    tool_log=AUDIT/'package-tools-final.log'
    p=subprocess.run([str(PYTHON),'-E','-B','-X','utf8','-m','unittest','discover','-s','tests','-v'],
        cwd=ROOT/'delivery/tools',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120)
    tool_log.write_bytes(p.stdout)
    assert p.returncode==0 and b'Ran 41 tests' in p.stdout,p.stdout[-3000:]
    for item in files:assert sha(ROOT/'repo'/item['path'])==item['sha256']
    write(ROOT/'BUILD_VERIFICATION.json',{'software':{'tests':1654,'exit':0},'native':{'tests':12,'exit':0},
        'relocated_tools':{'tests':41,'exit':0},'product_files_verified':71,'source_only_package':True,
        'real_motion':False,'original_services_replaced':False})
    shutil.copy2(tool_log,ROOT/'evidence/linux-package-tools-final.log')
    hashes={p.relative_to(ROOT).as_posix():sha(p) for p in sorted(ROOT.rglob('*')) if p.is_file() and p!=ROOT/'PACKAGE_SHA256.json'}
    write(ROOT/'PACKAGE_SHA256.json',hashes)
    check=subprocess.run([str(PYTHON),'-E','-B',str(ROOT/'CHECK_PACKAGE.py')],capture_output=True,timeout=60)
    (AUDIT/'linux-package-check.log').write_bytes(check.stdout+check.stderr)
    assert check.returncode==0
    with zipfile.ZipFile(ARCHIVE,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
        for path in sorted(ROOT.rglob('*')):
            if path.is_file():archive.write(path,ROOT.name+'/'+path.relative_to(ROOT).as_posix())
    with zipfile.ZipFile(ARCHIVE) as archive:
        assert archive.testzip() is None
        for relative in [*hashes,'PACKAGE_SHA256.json']:
            assert hashlib.sha256(archive.read(ROOT.name+'/'+relative)).hexdigest()==sha(ROOT/relative),relative
    digest=sha(ARCHIVE)
    Path(str(ARCHIVE)+'.sha256').write_text(digest+'  '+ARCHIVE.name+'\n',encoding='ascii')
    receipt={'archive':str(ARCHIVE),'sha256':digest,'bytes':ARCHIVE.stat().st_size,'hashed_files':len(hashes),
        'cumulative_product_files':71,'new_delta_files':22,'software_tests':1654,'native_ros_tests':12,'tools_tests':41,
        'real_hardware_goals_sent':0,'production_deployed':False}
    write(AUDIT/'LINUX_PACKAGE_RECEIPT.json',receipt)
    entry=(f'# B03全流程最新交付：Linux R1\n\n完整包：{ARCHIVE.as_posix()}\n\n目录：{ROOT.as_posix()}\n\n'
        '先读START_HERE.md。1654项Linux完整回归、12项真实Humble假后端及41项迁移工具通过。'
        '现有服务未替换，正式启动接线、owner迁移、联合停车与B04/AEB现场仍待完成。\n\n'
        f'设备工作区：/home/jetmax/b03-fullflow-20261201/work/repo。\n\nZIP SHA256：{digest}\n')
    for pointer in [Path('D:/Code/B03_FULLFLOW_HANDOFF.md'),Path('D:/Code/B03_LINUX_HANDOFF.md'),
                    Path('C:/Users/33235/Desktop/B03_全流程切Linux交接_20261201.md'),Path('C:/Users/33235/Desktop/B03_全流程Linux交接_20261202.md')]:
        old_text=pointer.read_text(encoding='utf-8') if pointer.exists() else ''
        if pointer.exists():shutil.copy2(pointer,AUDIT/(pointer.name+'.before-linux-r1'))
        pointer.write_text(entry+'\n---\n\n以下保留历史入口：\n\n'+old_text,encoding='utf-8')
    print(json.dumps(receipt,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
