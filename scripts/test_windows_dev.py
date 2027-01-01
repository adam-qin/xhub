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
        """模拟 Next 自动调整声明路径和并发人工编辑；仅自动路径改动还原，临时目录自动清理。"""
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.object(dev, 'UI', Path(tmp)):
            file = Path(tmp) / 'next-env.d.ts'
            before = b'import "./.next-e2e/types/routes.d.ts";\r\n'
            generated = b'import "./.next/dev/types/routes.d.ts";\n'
            file.write_bytes(before)
            with dev.next_types():
                file.write_bytes(generated)
            self.assertEqual(file.read_bytes(), before)
            with dev.next_types():
                file.write_bytes(generated + b'// user')
            self.assertTrue(file.read_bytes().endswith(b'// user'))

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
