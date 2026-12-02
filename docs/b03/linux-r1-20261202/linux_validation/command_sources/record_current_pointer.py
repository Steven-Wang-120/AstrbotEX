from pathlib import Path
import shutil
root=Path(__file__).resolve().parent
pointer=Path('D:/Code/B03_LINUX_HANDOFF.md')
backup=root/'B03_LINUX_HANDOFF.md.before-final04'
assert not backup.exists()
old=pointer.read_text(encoding='utf-8') if pointer.exists() else ''
if pointer.exists():shutil.copy2(pointer,backup)
pointer.write_text('''# B03 Linux接续：验收进行中

最新状态看 D:/Code/b03-linux-20261201/CURRENT_PROGRESS.md。

实际SSH工作区：JetMax astrex，/home/jetmax/b03-fullflow-20261201/work/repo。
Windows同版镜像：D:/Code/b03-linux-20261201/work/repo。
12项真实Humble假后端、88项定向及取消/租约40次复验已通过。
最新1654项整轮为evidence/linux-full-final-04.json/log，当前仍须等待完整退出，不能预先算通过。
本轮8份产品/11份测试修改，累计68份差异/新增；旧项目与原G05包未覆盖，现有服务未替换。
通过后导出Linux R1完整包并更新本入口。正式启动/实际owner/联合停车/B04与AEB/真机及持久性仍有待办。

---

以下保留历史入口：

'''+old,encoding='utf-8')
print('Recorded current pending acceptance without claiming package completion')
