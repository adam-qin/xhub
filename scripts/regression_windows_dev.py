"""对全新隔离库运行 Windows 后台回归及浏览器登录验证，输出不含凭据的结果。"""
import concurrent.futures
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest

import windows_dev as dev
from windows_ci import CASES, FIELDS, diagnostic_line


def diagnose(case, exc):
    """从指定回归用例的异常链生成最多三条白名单记录；只读项目栈帧位置和固定错误属性，不读取局部变量。"""
    notes = []
    if case not in CASES:
        return notes
    for _ in range(3):
        if exc is None:
            break
        kind = type(exc).__name__
        note = dict(case=case, stage='unknown', line=0, kind=kind if kind in FIELDS['kind'] else 'other')
        tb = exc.__traceback__
        while tb:
            code = tb.tb_frame.f_code
            if code.co_filename in (__file__, dev.__file__) and code.co_name in FIELDS['stage']:
                note.update(stage=code.co_name, line=tb.tb_lineno)
            elif code.co_name == 'cleanup' and Path(code.co_filename).name == 'tempfile.py':
                note.update(stage='cleanup', line=tb.tb_lineno)
            tb = tb.tb_next
        if isinstance(exc, dev.Failure):
            for field, value in zip(('reason', 'tool'), exc.args):
                if value in FIELDS[field]:
                    note[field] = value
            for field in ('step', 'category'):
                value = getattr(exc, field, None)
                if value in FIELDS[field]:
                    note[field] = value
        for attr, field in (('winerror', 'winerror'), ('errno', 'errno'), ('returncode', 'exit'), ('exit_code', 'exit')):
            value = getattr(exc, attr, None)
            if type(value) is int and -(2**31) <= value < 2**32:
                note[field] = value
        if diagnostic_line(note):
            notes.append(note)
        # assertRaisesRegex 可能把真正的数据库异常包装成断言失败，保留其上下文但不读取消息。
        exc = exc.__cause__ or exc.__context__
    return notes


class DiagnosticResult(unittest.TextTestResult):
    """保留 unittest 的失败和错误判定，只替换失败文本；每个结果对象独立保存脱敏记录。"""

    def __init__(self, *args, **kwargs):
        """接收标准运行器参数并初始化本次诊断列表，不写文件。"""
        super().__init__(*args, **kwargs)
        self.diagnostics = []

    def _exc_info_to_string(self, err, test):
        """将 unittest 异常三元组和测试对象转换为安全摘要；不向终端输出原始回溯。"""
        notes = diagnose(test.id().split('.')[-1], err[1])
        self.diagnostics.extend(notes)
        return '\n'.join(diagnostic_line(note) for note in notes) or 'unclassified regression failure'

PORTS = (55445, 4402, 3402)
RETAINED = []


def test_instance():
    """返回隔离目录上下文。默认清理；仅显式诊断模式保留现场，报告中标记清理未验收。"""
    retain = __name__ == '__main__' and sys.argv[1:] == ['--retain']
    directory = tempfile.TemporaryDirectory(prefix='a1-test-', dir=dev.LOCAL, delete=not retain)
    if retain:
        RETAINED.append(Path(directory.name).name)
        print('RETAINED:', RETAINED[-1], flush=True)
    return directory


def browser(locale, password):
    """传入语言和临时口令，运行 Playwright 真实登录；进程退出即回收，不保存明文。"""
    payload = dict(port=PORTS[2], locale=locale, email=dev.EMAIL, password=password)
    subprocess.run([dev.NODE, dev.ROOT / 'e2e/windows_local_dev.cjs'], input=json.dumps(payload).encode(),
                   env=dev.child_env(), timeout=210, check=True)


def database_session(root):
    """仅为测试实例解封本次生成的应用连接，返回短期数据库上下文供持久化断言。"""
    with (root / 'pgdata/global/pg_control').open('rb') as f:
        entropy = str(root).lower().encode() + f.read(8)
    password = dev.win32crypt.CryptUnprotectData((root / 'instance.bin').read_bytes(), entropy, None, None, 1)[1]
    return dev.connect(PORTS[0], password.decode())


def from_terminal(root, action, lang):
    """在独立解释器中调用临时实例的后台入口，等待发起者退出；不传口令，监督器由测试 finally 停止。"""
    command = (
        'import sys; from pathlib import Path; import windows_dev as d; '
        'result=d.control(sys.argv[2], int(sys.argv[3]), Path(sys.argv[1]), '
        'tuple(map(int,sys.argv[4:])),background=True); '
        'sys.exit(0 if result=="ready" else 1)'
    )
    subprocess.run([sys.executable, '-B', '-c', command, root, action, str(lang), *map(str, PORTS)],
                   cwd=dev.ROOT / 'scripts', env=dev.child_env(), check=True, timeout=900)


def development_snapshot():
    """记录本机开发端口监听者与仓库类型入口，供回归确认未改动对照实例；不连接开发库。"""
    listeners = {(c.laddr.port, c.pid) for c in dev.psutil.net_connections('tcp4')
                 if c.status == dev.psutil.CONN_LISTEN and c.laddr.port in dev.DEFAULT_PORTS}
    return listeners, (dev.UI / 'next-env.d.ts').read_bytes()


class WindowsRegression(unittest.TestCase):
    """回归仅操作独立目录与测试端口；真实浏览器、网关和数据库均在本机运行。"""

    def test_failed_start(self):
        """模拟首次启动时拒绝输入；验证服务回收、目录保留及损坏标记拒绝复用，最后清理独立实例。"""
        def reject(_):
            """模拟操作人拒绝初始化，代替交互输入直接报告失败。"""
            raise dev.Failure('input')

        with test_instance() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(dev.Failure, 'input'):
                dev.control('start', 0, root, PORTS, reject)
            dev.check_ports(PORTS)
            self.assertFalse((root / 'admin.initialized').exists())
            self.assertTrue((root / 'pgdata/PG_VERSION').is_file())
            (root / 'instance.bin').write_bytes(b'invalid')
            with self.assertRaisesRegex(dev.Failure, 'foreign'):
                dev.control('prepare', 0, root, PORTS)
            dev.check_ports(PORTS)

    def test_database_recovery(self):
        """仅对新建临时库执行 PostgreSQL 立即停机，验证恢复后记录和账号权限不变，最终删除临时库。"""
        with test_instance() as tmp:
            root = Path(tmp)
            dev.check_ports(PORTS)
            with dev.database(root, PORTS[0], None) as (_, pg):
                with database_session(root) as db:
                    db.execute('CREATE TABLE crash_probe AS SELECT 47 AS n')
                self.assertTrue(dev.owns_port(pg, PORTS[0]))
                dev.run_tool([dev.PG / 'pg_ctl.exe', 'stop', '-D', root / 'pgdata', '-m', 'immediate', '-w'], 'database')
            with dev.database(root, PORTS[0], None):
                with database_session(root) as db:
                    self.assertEqual(db.execute('SELECT n,pg_is_in_recovery(),current_user FROM crash_probe').fetchone(),
                                     (47, False, 'xhub_app'))
                    db.execute('DROP TABLE crash_probe')
            dev.check_ports(PORTS)

    def test_restart(self):
        """验证重复启停、管理员与记录跨重启持久化，中英文登录可用；最后关闭服务并清理测试库。"""
        secret = secrets.token_urlsafe(24)
        baseline = development_snapshot()
        with test_instance() as tmp, concurrent.futures.ThreadPoolExecutor(1) as pool:
            root = Path(tmp)
            self.assertEqual(dev.control('status', 0, root, PORTS), 'stopped')
            # 首轮由测试线程模拟前台首次引导；第二轮必须由已退出的启动器留下可独立控制的后台实例。
            for lang, locale in enumerate(('zh-CN', 'en')):
                def prompt(_):
                    """仅首轮返回随机口令；第二轮要求直接复用数据库，不得重设口令。"""
                    self.assertEqual(lang, 0, '重启时不应再次索取初始密码')
                    return secret

                future = None if lang else pool.submit(dev.control, 'start', lang, root, PORTS, prompt)

                def running():
                    """检查前台线程和状态，初始化错误立即上抛，避免误计成超时。"""
                    if future is not None and future.done():
                        self.fail(f'提前停止：{future.result()}')
                    return dev.control('status', lang, root, PORTS) == 'ready'

                try:
                    if lang:
                        from_terminal(root, 'start', lang)
                    dev.wait_until(running, 500)
                    self.assertEqual(dev.control('doctor', lang, root, PORTS, verbose=True), 'ready')
                    self.assertEqual(development_snapshot(), baseline, '不得覆盖开发实例或仓库类型入口')
                    self.assertEqual(dev.control('start', lang, root, PORTS), 'ready')
                    self.assertTrue(dev.healthy(PORTS[1], '/health/liveness'))
                    self.assertTrue(dev.healthy(PORTS[1], '/health/readiness'))
                    with database_session(root) as db:
                        self.assertEqual(db.execute('SELECT role FROM users WHERE email=%s', (dev.EMAIL,)).fetchall(), [('admin',)])
                        self.assertFalse(db.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0])
                        if not lang:
                            db.execute('CREATE TABLE restart_probe AS SELECT 42 AS n')
                        else:
                            self.assertEqual(db.execute('SELECT n FROM restart_probe').fetchone(), (42,))
                    browser(locale, secret)
                    if lang:
                        # 由独立启动器执行完整重启，原启动器已退出；不能仅返回现有实例状态。
                        with database_session(root) as db:
                            before = db.execute('SELECT pg_postmaster_start_time()').fetchone()
                        from_terminal(root, 'restart', lang)
                        with database_session(root) as db:
                            self.assertNotEqual(before, db.execute('SELECT pg_postmaster_start_time()').fetchone())
                            self.assertEqual(db.execute('SELECT n FROM restart_probe').fetchone(), (42,))
                            db.execute('DROP TABLE restart_probe')
                        self.assertTrue(dev.inspect_services(root, PORTS, lang))
                finally:
                    dev.control('stop', lang, root, PORTS)
                    if future is not None:
                        future.result(timeout=100)
                self.assertEqual(dev.control('stop', lang, root, PORTS), 'stopped')
                dev.check_ports(PORTS)


if __name__ == '__main__':
    # 记录可分享的测试计数，不保存子进程输出、异常正文或连接信息。
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(WindowsRegression)
    result = unittest.TextTestRunner(verbosity=2, resultclass=DiagnosticResult).run(suite)
    report = dict(diagnostics=result.diagnostics, tests=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                  skipped=len(result.skipped), success=result.wasSuccessful() and not RETAINED,
                  functional_success=result.wasSuccessful(), retained=RETAINED,
                  cleanup='not_verified' if RETAINED or not result.wasSuccessful() else 'passed')
    filename = 'windows-dev-retained.json' if RETAINED else 'windows-dev-regression.json'
    (dev.LOCAL / filename).write_text(json.dumps(report), encoding='utf8')
    raise SystemExit(0 if result.wasSuccessful() else 1)
