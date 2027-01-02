"""验证 Windows 临时作业的报告和清理门禁；不连接数据库，不启动服务。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import windows_ci as ci


class GateTests(unittest.TestCase):
    """仅用隔离的计数样本及临时空目录验证通过与拒绝路径。"""

    def setUp(self):
        """各用例前建立全通过样本，不接收外部输入，结束自动释放临时文件。"""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.report = self.root / 'result.json'
        self.good = dict(tests=3, failures=0, errors=0, skipped=0, success=True,
                         functional_success=True, retained=[], cleanup='passed')
        self.output = b'PASS zh-CN login, auth/me, admin-shell\r\nPASS en login, auth/me, admin-shell\r\n'

    def test_complete(self):
        """新报告、零退出和两种语言齐全时接受；不依赖外部服务，报告随样本释放。"""
        self.report.write_text(json.dumps(self.good))
        self.assertEqual(ci.validate(self.report, 0, self.output), 3)
        ci.clean(self.root, True)

    def test_missing_or_invalid(self):
        """缺报告、非字典或错误编码必须拒绝；不把未受信任报告正文带入异常，自动回收。"""
        for raw in (None, b'[]', b'{bad', b'\xff'):
            if raw is not None:
                self.report.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ci.GateError):
                ci.validate(self.report, 0, self.output)

    def test_failed_or_partial(self):
        """逐项破坏报告，确保跳过、计数伪值、残留或清理未验证均失败，样本自动回收。"""
        for key, value in [('tests', 2), ('tests', 3.0), ('failures', 1), ('errors', 1), ('skipped', 1),
                           ('errors', False), ('success', False), ('functional_success', False),
                           ('retained', ['example']), ('cleanup', 'not_verified')]:
            self.report.write_text(json.dumps({**self.good, key: value}))
            with self.subTest(field=key), self.assertRaises(ci.GateError):
                ci.validate(self.report, 0, self.output)

    def test_process_and_browser(self):
        """报告通过仍要求真实零退出和两个独立浏览器标记，缺一拒绝，临时报告自动回收。"""
        self.report.write_text(json.dumps(self.good))
        for status, log in [(1, self.output), (0, b''), (0, self.output.splitlines()[0]), (0, self.output.splitlines()[1])]:
            with self.subTest(status=status, size=len(log)), self.assertRaises(ci.GateError):
                ci.validate(self.report, status, log)

    def test_cleanup(self):
        """模拟占用端口和临时目录，检查应拒绝但不主动删目录；样本清理由测试框架完成。"""
        with self.assertRaises(ci.GateError):
            ci.clean(self.root, False)
        probe = self.root / 'a1-test-probe'
        probe.mkdir()
        with self.assertRaises(ci.GateError):
            ci.clean(self.root, True)
        self.assertTrue(probe.is_dir())

    @unittest.skipUnless(sys.platform == 'win32', 'Windows')
    def test_pipeline(self):
        """对真实回归类注入端口失败，验证三项错误到 CI 输出的完整路径，不操作数据库，临时文件自动回收。"""
        import contextlib
        import io
        import subprocess
        from unittest.mock import patch
        import regression_windows_dev as reg
        import windows_dev as dev
        stream = io.StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(reg.WindowsRegression)
        # 阻断建库、并发启动和真实停止，避免单测操作任何正在运行的实例。
        with patch.object(reg, 'test_instance', side_effect=lambda: tempfile.TemporaryDirectory(dir=self.root)), \
                patch.object(dev, 'check_ports', side_effect=OSError(13, 'private-value')), \
                patch.object(dev, 'control', side_effect=OSError(13, 'private-value')), \
                patch.object(reg, 'development_snapshot', return_value=None):
            result = unittest.TextTestRunner(stream=stream, resultclass=reg.DiagnosticResult).run(suite)
        self.assertEqual(len(result.errors), 3)
        self.assertNotIn('private-value', stream.getvalue())
        self.assertEqual({n['case'] for n in result.diagnostics}, set(ci.CASES))
        data = result.diagnostics + [{'case': 'private-value'}]
        fake = subprocess.CompletedProcess([], 1, b'private-value', stream.getvalue().encode())
        output = io.StringIO()

        def child(*args, **kwargs):
            """模拟本轮子进程生成报告，忽略命令参数并返回失败状态，报告交由样本目录清理。"""
            (self.root / 'windows-dev-regression.json').write_text(json.dumps({'diagnostics': data}))
            return fake

        with patch.object(ci.subprocess, 'run', side_effect=child), contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(ci.GateError, 'nonzero'):
                ci.regression(self.root)
        self.assertNotIn('private-value', output.getvalue())
        self.assertEqual(output.getvalue().count('errno=13'), 3)

    def test_stale_report(self):
        """本地旧报告即使上次全通过也须拒绝，不启动回归或覆盖已有结果，样本自动回收。"""
        previous = self.root / 'windows-dev-regression.json'
        previous.write_text(json.dumps(self.good))
        with self.assertRaisesRegex(ci.GateError, 'stale report'):
            ci.regression(self.root)
        self.assertEqual(json.loads(previous.read_text()), self.good)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows')
    def test_diagnostic_chain(self):
        """模拟预期异常被断言包装，验证每个用例保留初始失败阶段和数字，拒绝回显凭据；仅使用内存。"""
        import regression_windows_dev as reg
        import windows_dev as dev
        from unittest.mock import patch
        from subprocess import CompletedProcess
        raw = b'postgresql://user:private-value@localhost/db\nPermission denied\n::warning::injected'
        with patch.object(dev.subprocess, 'run', return_value=CompletedProcess([], 1, stderr=raw)):
            try:
                try:
                    dev.run_tool(['git', 'private-value'], 'ignore')
                except dev.Failure:
                    raise AssertionError(raw)
            except AssertionError as exc:
                for case in ci.CASES:
                    notes = reg.diagnose(case, exc)
                    self.assertEqual(len(notes), 2)
                    line = ci.diagnostic_line(notes[-1])
                    self.assertIn(case, line)
                    self.assertIn('stage=run_tool', line)
                    self.assertIn('reason=ignore', line)
                    self.assertIn('exit=1', line)
                    self.assertNotIn('private-value', repr(notes))
                    self.assertNotIn('injected', repr(notes))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows')
    def test_initdb_diagnosis(self):
        """模拟 initdb 在读取管道前退出及写入口令后失败；验证阶段、退出码和分类，模拟对象自动还原。"""
        import windows_dev as dev
        from unittest.mock import patch
        for before, hint in [(True, 'initdb_before_password'), (False, 'initdb_after_password')]:
            with patch.object(dev.subprocess, 'Popen') as spawn, patch.object(dev.win32pipe, 'ConnectNamedPipe'), \
                    patch.object(dev.win32file, 'WriteFile'):
                proc = spawn.return_value.__enter__.return_value
                proc.poll.return_value = 1 if before else None
                proc.returncode = 1
                proc.communicate.return_value = (None, b'private-value: Permission denied')
                with self.assertRaisesRegex(dev.Failure, 'database') as failure:
                    dev.init_cluster(self.root, 'private-value')
                exc = failure.exception
                self.assertEqual((exc.step, exc.exit_code, exc.category), (hint, 1, 'permission_denied'))
                self.assertNotIn('private-value', repr(vars(exc)))

    def test_reject_untrusted_diagnostics(self):
        """模拟污染的子进程报告，禁止注入任意日志、伪造数字和控制指令；临时报告随测试清理。"""
        valid = dict(case='test_restart', stage='init_cluster', line=155, kind='Failure', reason='database',
                     step='initdb_before_password', category='permission_denied', exit=1)
        self.assertIn('stage=init_cluster', ci.diagnostic_line(valid))
        for field in (*valid, 'extra'):
            self.assertIsNone(ci.diagnostic_line({**valid, field: 'private-value\n::warning::'}))
        for bad in (None, [], {}, {**valid, 'line': True}, {**valid, 'exit': 2**40}):
            self.assertIsNone(ci.diagnostic_line(bad))

    def test_unit_counts(self):
        """单测基线至少十八项，拒绝空跑、跳过及错误，纯内存样本无需清理。"""
        result = unittest.TestResult()
        result.testsRun = 18
        self.assertEqual(ci.units(result, 18), 18)
        for count in (0, 17, 19):
            with self.assertRaises(ci.GateError):
                ci.units(result, count)
        result.skipped.append(('case', 'reason'))
        with self.assertRaises(ci.GateError):
            ci.units(result, 18)
        result.skipped.clear()
        result.errors.append(('case', 'reason'))
        with self.assertRaises(ci.GateError):
            ci.units(result, 18)


if __name__ == '__main__':
    unittest.main()
