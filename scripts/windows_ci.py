"""供 Windows CI 分阶段执行 A1 原始测试，只输出计数和固定诊断，不上传本地目录。"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest


class GateError(Exception):
    """仅携带可公开的固定诊断；不拼接服务输出、凭据、文件原文或异常正文。"""


def units(result, expected):
    """核对 unittest 结果与执行前发现数，返回真实通过数；少于基线、跳过或预期失败都中止作业。"""
    if (expected < 18 or result.testsRun != expected or not result.wasSuccessful()
            or result.skipped or result.expectedFailures):
        raise GateError('unit: incomplete, skipped or failed')
    return result.testsRun


def clean(root, ports_free):
    """检查实例根目录和端口独占探测结果；有残留就抛错，不主动删文件或结束未知进程。"""
    if not root.is_dir() or any(p.name.lower().startswith('a1-test-') for p in root.iterdir()):
        raise GateError('cleanup: missing workspace or residual test directory')
    if not ports_free:
        raise GateError('cleanup: test port still occupied')


def validate(path, status, output):
    """核对默认回归 JSON 路径、子进程退出码和浏览器输出字节，返回通过数；任何证据不完整均拒绝。"""
    if status != 0:
        raise GateError('regression: nonzero exit')
    try:
        report = json.loads(path.read_text(encoding='utf8'))
    except (OSError, ValueError):
        raise GateError('regression: missing or unreadable report') from None
    expected = dict(tests=3, failures=0, errors=0, skipped=0, success=True,
                    functional_success=True, cleanup='passed', retained=[])
    # Python 中 True == 1，逐字段核对类型，避免错误报告误判为通过。
    for field, value in expected.items():
        if not isinstance(report, dict) or type(report.get(field)) is not type(value) or report[field] != value:
            raise GateError('regression: invalid ' + field)
    for locale in (b'zh-CN', b'en'):
        if b'PASS ' + locale + b' login, auth/me, admin-shell' not in output.splitlines():
            raise GateError('browser: missing ' + locale.decode('ascii'))
    return report['tests']


def regression(root):
    """在已预检的干净工作区启动真实回归；仅接受本轮报告，超时由 Actions 及原测试管理，不输出原始日志。"""
    report = root / 'windows-dev-regression.json'
    if os.path.lexists(report):
        raise GateError('regression: stale report, use a fresh checkout')
    run = subprocess.run([sys.executable, '-B', '-X', 'utf8', Path(__file__).with_name('regression_windows_dev.py')],
                         capture_output=True, stdin=subprocess.DEVNULL)
    # 仅以已知测试名定位失败，不转发可能携带连接参数的 unittest 异常正文。
    for case in (b'test_database_recovery', b'test_failed_start', b'test_restart'):
        if any(line.startswith((b'ERROR: ' + case, b'FAIL: ' + case)) for line in run.stderr.splitlines()):
            print('failed:', case.decode('ascii'))
    return validate(report, run.returncode, run.stdout)


def main():
    """命令行根据阶段调用现有 A1 套件，错误交给入口转非零状态；只追加脱敏计数和耗时到作业摘要。"""
    import windows_dev as dev
    from regression_windows_dev import PORTS
    parser = argparse.ArgumentParser()
    parser.add_argument('phase', choices=('unit', 'regression', 'cleanup'))
    phase = parser.parse_args().phase
    start = time.monotonic()
    summary = 'FAILED'
    try:
        if phase == 'unit':
            from test_windows_dev import LocalDevTests
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(LocalDevTests)
            count = suite.countTestCases()
            result = unittest.TextTestRunner(verbosity=1).run(suite)
            summary = f'{units(result, count)} passed, 0 skipped'
        else:
            clean(dev.LOCAL, dev.ports_free(PORTS))
            if phase == 'regression':
                count = regression(dev.LOCAL)
                clean(dev.LOCAL, dev.ports_free(PORTS))
                summary = f'{count} passed, 0 skipped; zh-CN + en E2E passed'
            else:
                summary = 'no test directories or occupied test ports'
    finally:
        line = f'- {phase}: {summary} ({time.monotonic() - start:.1f}s)'
        print(line)
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf8') as out:
                print(line, file=out)


if __name__ == '__main__':
    try:
        main()
    except GateError as exc:
        sys.exit(str(exc))
