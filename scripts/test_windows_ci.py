"""验证 Windows 临时作业的报告和清理门禁；不连接数据库，不启动服务。"""
import json
from pathlib import Path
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

    def test_stale_report(self):
        """本地旧报告即使上次全通过也须拒绝，不启动回归或覆盖已有结果，样本自动回收。"""
        previous = self.root / 'windows-dev-regression.json'
        previous.write_text(json.dumps(self.good))
        with self.assertRaisesRegex(ci.GateError, 'stale report'):
            ci.regression(self.root)
        self.assertEqual(json.loads(previous.read_text()), self.good)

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
