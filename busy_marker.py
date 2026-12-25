"""板端忙碌标记：占用摄像头/麦克风/模型会话期间向 OTA 声明忙。

依据《松果派开发手册 04-板端开发》：运行期间写 /maixapp/modelbest/run/busy，
结束时删除；只删除自己创建且 PID 匹配的标记，绝不覆盖或误删其他进程（如 Harness）
的忙碌标记。PC 预览模式下目录不存在，所有操作安全空转。
"""
import os
import time

BUSY_PATH = "/maixapp/modelbest/run/busy"
LOG_PATH = "/maixapp/tmp/manual_assistant.log"


def _log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[busy] %s\n" % msg)
    except OSError:
        pass


def _pid_alive(pid):
    return pid > 0 and os.path.isdir("/proc/%d" % pid)


def _read_pid(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            parts = f.read().strip().split()
        return int(parts[0]) if parts else 0
    except (OSError, ValueError):
        return 0


def claim(name="manual_assistant"):
    """尝试占用忙碌标记，返回 True 表示由本进程持有（退出时需 release）。

    已有活进程的标记时不覆盖，返回 False；残留死 PID 的陈旧标记可安全接管。
    """
    if not os.path.isdir(os.path.dirname(BUSY_PATH)):
        return False
    me = os.getpid()
    if os.path.isfile(BUSY_PATH):
        owner = _read_pid(BUSY_PATH)
        if owner and owner != me and _pid_alive(owner):
            _log("skip: held by pid=%d" % owner)
            return False
    try:
        tmp = BUSY_PATH + ".%d.tmp" % me
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("%d %s %.0f\n" % (me, name, time.time()))
        os.replace(tmp, BUSY_PATH)
        _log("claimed pid=%d" % me)
        return True
    except OSError as e:
        _log("claim failed: %s" % e)
        return False


def release(owned):
    """仅当 owned 为真且标记内容仍是本进程 PID 时删除。"""
    if not owned:
        return
    try:
        if _read_pid(BUSY_PATH) != os.getpid():
            _log("release skipped: owner changed")
            return
        os.remove(BUSY_PATH)
        _log("released pid=%d" % os.getpid())
    except OSError as e:
        _log("release failed: %s" % e)
