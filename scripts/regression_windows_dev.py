"""对全新隔离库运行 Windows 后台回归及浏览器登录验证，输出不含凭据的结果。"""
import concurrent.futures
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

import windows_dev as dev

PORTS = (55445, 4402, 3402)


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


class WindowsRegression(unittest.TestCase):
    """回归仅操作独立目录与测试端口；真实浏览器、网关和数据库均在本机运行。"""

    def test_failed_start(self):
        """模拟首次启动时拒绝输入；验证服务回收、目录保留及损坏标记拒绝复用，最后清理独立实例。"""
        def reject(_):
            """模拟操作人拒绝初始化，代替交互输入直接报告失败。"""
            raise dev.Failure('input')

        with tempfile.TemporaryDirectory(dir=dev.LOCAL) as tmp:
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

    def test_restart(self):
        """验证重复启停、管理员与记录跨重启持久化，中英文登录可用；最后关闭服务并清理测试库。"""
        secret = secrets.token_urlsafe(24)
        with tempfile.TemporaryDirectory(dir=dev.LOCAL) as tmp, concurrent.futures.ThreadPoolExecutor(1) as pool:
            root = Path(tmp)
            self.assertEqual(dev.control('status', 0, root, PORTS), 'stopped')
            for lang, locale in enumerate(('zh-CN', 'en')):
                def prompt(_):
                    """仅首轮返回随机口令；第二轮要求直接复用数据库，不得重设口令。"""
                    self.assertEqual(lang, 0, '重启时不应再次索取初始密码')
                    return secret

                future = pool.submit(dev.control, 'start', lang, root, PORTS, prompt)

                def running():
                    """检查启动线程和状态，初始化错误立即上抛，避免误计成超时。"""
                    if future.done():
                        self.fail(f'提前停止：{future.result()}')
                    return dev.control('status', lang, root, PORTS) == 'ready'

                try:
                    dev.wait_until(running, 500)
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
                            db.execute('DROP TABLE restart_probe')
                    browser(locale, secret)
                finally:
                    dev.control('stop', lang, root, PORTS)
                    future.result(timeout=70)
                self.assertEqual(dev.control('stop', lang, root, PORTS), 'stopped')
                dev.check_ports(PORTS)


if __name__ == '__main__':
    # 记录可分享的测试计数，不保存子进程输出、异常正文或连接信息。
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(WindowsRegression)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    report = dict(tests=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                  skipped=len(result.skipped), success=result.wasSuccessful())
    (dev.LOCAL / 'windows-dev-regression.json').write_text(json.dumps(report), encoding='utf8')
    raise SystemExit(0 if result.wasSuccessful() else 1)
