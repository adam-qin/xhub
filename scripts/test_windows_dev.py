"""Windows 启停工具单测；只使用临时目录和系统分配的本地端口。"""
import socket
import sys
import tempfile
import unittest
from pathlib import Path

if sys.platform == 'win32':
    import windows_dev as dev


@unittest.skipUnless(sys.platform == 'win32', 'Windows')
class LocalDevTests(unittest.TestCase):
    """验证初始化和退出边界，不访问持久开发实例。"""

    def test_directory(self):
        """模拟空目录、未知文件和错误大版本，要求拒绝接管且保留原文件；上下文清理。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(dev.fresh(root))
            (root / 'other').touch()
            with self.assertRaisesRegex(dev.Failure, 'foreign'):
                dev.fresh(root)
            self.assertTrue((root / 'other').exists())
            (root / 'pgdata').mkdir()
            (root / 'pgdata/PG_VERSION').write_text('15')
            (root / 'instance.bin').touch()
            with self.assertRaisesRegex(dev.Failure, 'foreign'):
                dev.fresh(root)

    def test_port(self):
        """占用随机端口并检查冲突时不释放外部监听；退出上下文后释放。"""
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            sock.listen()
            port = sock.getsockname()[1]
            with self.assertRaisesRegex(dev.Failure, 'busy'):
                dev.check_ports([port])
            self.assertTrue(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
        dev.check_ports([port])

    def test_timeout(self):
        """在无服务且超时为零时返回错误，不等待也不启动任何进程。"""
        with self.assertRaisesRegex(dev.Failure, 'timeout'):
            dev.wait_until(lambda: False, 0)

    def test_locales(self):
        """验证运行状态与错误消息均可中英切换，无外部资源和清理。"""
        for key, pair in dev.MESSAGES.items():
            self.assertEqual(len(pair), 2, key)
            self.assertTrue(all(pair), key)
            self.assertNotEqual(*pair)

    def test_missing_tool(self):
        """指向不存在的临时工具，必须在启动前失败；由临时目录清理。"""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(dev.Failure, 'dependency'):
                dev.require_file(Path(tmp) / 'missing.exe')

    def test_generated_types(self):
        """模拟 Next 生成类型入口和并发人工编辑；验证两者物理隔离不覆盖，临时目录自动清理。"""
        from unittest.mock import patch
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source'
            source.mkdir()
            for name in ('src', 'public', 'node_modules'):
                (source / name).mkdir()
            for name in ('next.config.mjs', 'tsconfig.json', 'package.json', 'postcss.config.js', '.env.development'):
                shutil.copyfile(dev.UI / name, source / name)
            file = source / 'next-env.d.ts'
            file.write_bytes(b'// before')
            with patch.object(dev, 'UI', source), dev.workspace(Path(tmp)) as ui:
                (ui / file.name).write_bytes(b'// generated')
                self.assertEqual(file.read_bytes(), b'// before')
                file.write_bytes(b'// user')
            self.assertEqual(file.read_bytes(), b'// user')

    def test_background_needs_admin(self):
        """未引导的临时实例不允许后台启动或重启，不能写文件或弹出输入框，目录自动清理。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for action in ('start', 'restart'):
                with self.assertRaisesRegex(dev.Failure, 'foreground'):
                    dev.control(action, 0, root, (55445, 4402, 3402), background=True)
            self.assertEqual(list(root.iterdir()), [])

    def test_log_policy(self):
        """验证事件白名单、大小限制和轮转份数；随机模拟敏感内容不得进入临时日志。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for _ in range(24):
                dev.record(root, 'gateway', 'ready', limit=100)
            files = list((root / 'logs').glob('gateway.log*'))
            self.assertEqual(len(files), 4)
            with self.assertRaises(ValueError):
                dev.record(root, 'gateway', 'not-allowed')
            with self.assertRaises(ValueError):
                dev.record(root, '../other', 'ready')
            for file in files:
                self.assertLessEqual(file.stat().st_size, 100)
                self.assertNotIn('not-allowed', file.read_text())

    def test_lifecycle_options(self):
        """验证前台兼容、后台启动、重启和非法参数拒绝；仅解析参数，无外部状态。"""
        self.assertEqual(dev.options(['start', 'zh-CN']), ('start', 0, False))
        self.assertEqual(dev.options(['restart', 'en', '--background']), ('restart', 1, True))
        for args in ([], ['doctor', 'en', '--background'], ['start', 'fr'], ['bad', 'en']):
            with self.assertRaisesRegex(dev.Failure, 'invalid'):
                dev.options(args)

    def test_workspace(self):
        """用微型源码树验证新增、编辑、删除仅同步到指定副本，不互相覆盖；测试结束删除临时树。"""
        with tempfile.TemporaryDirectory() as tmp:
            source, a, b = (Path(tmp) / name for name in ('source', 'one', 'two'))
            source.mkdir()
            (source / 'app').mkdir()
            original = source / 'app/page.tsx'
            original.write_text('first')
            dev.mirror(source, a)
            dev.mirror(source, b)
            original.write_text('second')
            dev.mirror(source, a)
            self.assertEqual((a / 'app/page.tsx').read_text(), 'second')
            self.assertEqual((b / 'app/page.tsx').read_text(), 'first')
            original.unlink()
            dev.mirror(source, a)
            self.assertFalse((a / 'app/page.tsx').exists())
            self.assertTrue((b / 'app/page.tsx').exists())

    def test_foreign_build(self):
        """未知缓存即使位于实例目录内也拒绝覆盖；原文件保留，临时目录退出清理。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'build').mkdir()
            file = root / 'build/manual'
            file.write_text('keep')
            with self.assertRaisesRegex(dev.Failure, 'foreign'), dev.workspace(root):
                self.fail('不能接管未知构建目录')
            self.assertEqual(file.read_text(), 'keep')

    def test_stale_pid(self):
        """模拟过期、复用、格式错误的 PID；验证拒绝存活进程且记录不被删除，仅清理临时目录。"""
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'pgdata').mkdir()
            file = root / 'pgdata/postmaster.pid'
            self.assertFalse(dev.stale_pid(root))
            file.write_text('77')
            with patch.object(dev.psutil, 'pid_exists', return_value=False):
                self.assertTrue(dev.stale_pid(root))
            with patch.object(dev.psutil, 'pid_exists', return_value=True), self.assertRaisesRegex(dev.Failure, 'foreign'):
                dev.stale_pid(root)
            file.write_text('unknown')
            with self.assertRaisesRegex(dev.Failure, 'foreign'):
                dev.stale_pid(root)
            self.assertEqual(file.read_text(), 'unknown')

    def test_worker_input(self):
        """拒绝后台入口越界目录、重复端口和未初始化目录，不派生服务，无清理。"""
        for name, port in [('..', '3402'), ('test', '4402'), ('a/b', '3402')]:
            with self.assertRaisesRegex(dev.Failure, 'invalid'):
                dev.worker_entry(['--worker', '0', name, '55445', '4402', port])

    def test_concurrent_start(self):
        """用真实 Windows 互斥锁模拟并发前台启动；只允许一次进入 launch，退出线程后释放锁与临时目录。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        claimed, finish = Event(), Event()

        def hold(*args):
            """用事件占住首轮启动，不启动实际服务；测试发出结束信号后返回。"""
            claimed.set()
            self.assertTrue(finish.wait(10), '未收到测试释放信号')

        with tempfile.TemporaryDirectory() as tmp, patch.object(dev, 'launch', side_effect=hold) as launch:
            root = Path(tmp)
            with ThreadPoolExecutor(1) as pool:
                first = pool.submit(dev.control, 'start', 0, root)
                try:
                    self.assertTrue(claimed.wait(5))
                    self.assertEqual(dev.control('start', 1, root), 'starting')
                    self.assertEqual(launch.call_count, 1)
                finally:
                    finish.set()
                self.assertEqual(first.result(timeout=5), 'stopped')
            self.assertEqual(dev.control('status', 1, root), 'stopped')

    def test_doctor_offline(self):
        """空目录模拟未启动实例；诊断只做预检，冲突需明确报错，不能创建数据或调用启动器。"""
        from unittest.mock import patch
        from contextlib import redirect_stdout
        from io import StringIO
        with tempfile.TemporaryDirectory() as tmp, patch.object(dev, 'dependencies', return_value=True), \
                patch.object(dev, 'check_ports') as ports, patch.object(dev, 'launch') as launch:
            root = Path(tmp)
            for lang in (0, 1):
                with redirect_stdout(StringIO()) as out:
                    self.assertEqual(dev.control('doctor', lang, root), 'stopped')
                self.assertIn(dev.MESSAGES['preflight'][lang], out.getvalue())
            ports.side_effect = dev.Failure('busy', 3402)
            with self.assertRaisesRegex(dev.Failure, 'busy'):
                dev.control('doctor', 0, root)
            launch.assert_not_called()
            self.assertFalse(list(root.iterdir()))

    def test_missing_listeners(self):
        """模拟三个监听均已消失，逐项显示中英文动态端口与失败状态，不能连接其他进程；自动撤销模拟。"""
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        with patch.object(dev.psutil, 'net_connections', return_value=[]), patch.object(dev, 'connect') as connect:
            for lang in (0, 1):
                with redirect_stdout(StringIO()) as out:
                    self.assertFalse(dev.inspect_services(Path('.'), (55445, 4402, 3402), lang, True))
                self.assertEqual(out.getvalue().count(dev.MESSAGES['degraded'][lang]), 3)
                self.assertIn('3402', out.getvalue())
            connect.assert_not_called()

    def test_prompt(self):
        """模拟安全终端的确认与输错场景，非交互输入应拒绝，不创建账号或文件。"""
        from unittest.mock import patch
        import secrets
        value = secrets.token_hex(12)
        with patch.object(sys.stdin, 'isatty', return_value=False):
            with self.assertRaisesRegex(dev.Failure, 'input'):
                dev.admin_password(0)
        with patch.object(sys.stdin, 'isatty', return_value=True), patch.object(dev.getpass, 'getpass', side_effect=[value, value, value, '']):
            self.assertEqual(dev.admin_password(1), value)
            with self.assertRaisesRegex(dev.Failure, 'input'):
                dev.admin_password(0)

    def test_env(self):
        """隔离外部连接变量，避免带入网关与前端；模拟环境只在测试内生效。"""
        from unittest.mock import patch
        with patch.dict('os.environ', {'PGSERVICE': 'outside', 'XHUB_ADMIN_EMAIL': 'outside', 'NEXT_PUBLIC_BASE_URL': 'outside'}):
            env = dev.child_env()
            for key in ['PGSERVICE', 'XHUB_ADMIN_EMAIL', 'NEXT_PUBLIC_BASE_URL']:
                self.assertNotIn(key, env)


if __name__ == '__main__':
    unittest.main()
