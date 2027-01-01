"""Windows 本地开发监督器。由 windows-dev.ps1 启动，所有服务仅在本进程生命周期内运行。"""
import contextlib
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

import psutil
import psycopg
from psycopg import sql
import pywintypes
import win32api
import win32crypt
import win32event as events
import win32file
import win32job
import win32pipe
import win32process

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / '.workbuddy/local'
PG = LOCAL / 'pg/node_modules/@embedded-postgres/windows-x64/native/bin'
NODE = LOCAL / 'js/node_modules/node-win-x64/bin/node.exe'
GO = LOCAL / 'go/bin/go.exe'
UI = ROOT / 'frontend'
HOST = '127.0.0.1'
EMAIL = 'admin@example.com'
MESSAGES = {
    'foreign': ('无法确认数据目录归属或版本，已保留原数据', 'Unrecognized data directory or version; data preserved'),
    'dependency': ('缺少所需工具或版本不符', 'Missing or incompatible dependency'),
    'busy': ('本机端口不可用', 'Loopback port unavailable'),
    'timeout': ('等待服务超时', 'Service timed out'),
    'stopped': ('已停止', 'Stopped'),
    'starting': ('正在初始化', 'Starting'),
    'ready': ('已就绪', 'Ready'),
    'prepared': ('开发数据库已准备，未启动应用', 'Database prepared; application offline'),
    'password': ('首次设置管理员密码（至少 12 位）: ', 'Set admin password (12 characters minimum): '),
    'confirm': ('再次输入管理员密码: ', 'Confirm admin password: '),
    'input': ('请在交互终端输入两次相同的强密码', 'Use an interactive terminal and enter matching strong passwords'),
    'database': ('数据库启动或身份检查失败', 'Database startup or identity check failed'),
    'build': ('网关构建失败', 'Gateway build failed'),
    'failed': ('服务异常退出', 'Service exited unexpectedly'),
    'ignore': ('本地目录未被 Git 排除', 'Local directory is not ignored by Git'),
    'degraded': ('服务未通过健康检查', 'Health check failed'),
}


class Failure(Exception):
    """仅允许调用方输出预定义消息键及非敏感定位信息，不向终端转发原始异常。"""


def require_file(path):
    """预检调用，参数为工具路径；缺失抛出可定位错误，不创建文件。"""
    if not path.is_file():
        raise Failure('dependency', path.name)


def fresh(root):
    """判断实例是否全新；只接受空目录或带有标记的本机 PG16 目录，拒绝重定向路径。"""
    data = root / 'pgdata'
    for path in (root, data, data / 'PG_VERSION', data / 'global', data / 'global/pg_control', root / 'instance.bin'):
        if path.is_symlink() or path.is_junction():
            raise Failure('foreign')
    if not root.exists() or not any(root.iterdir()):
        return True
    if not (root / 'instance.bin').is_file() or not (data / 'PG_VERSION').is_file() or (data / 'PG_VERSION').read_text().strip() != '16':
        raise Failure('foreign')
    return False


def check_ports(ports):
    """启动前逐个独占试绑定本机端口；冲突只报告端口，不修改已有进程。"""
    for port in ports:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((HOST, port))
            except OSError:
                raise Failure('busy', port) from None


def child_env():
    """为子进程构造最小环境，避免继承外部数据库、管理凭据、代理和前端重定向。"""
    keep = {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'USERPROFILE', 'TEMP', 'TMP', 'PATH',
            'PATHEXT', 'APPDATA', 'LOCALAPPDATA', 'USERNAME', 'HOMEDRIVE', 'HOMEPATH', 'PROGRAMDATA',
            'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS'}
    return {k: v for k, v in os.environ.items() if k.upper() in keep}


def wait_until(check, seconds, stop=None):
    """限时执行无参状态检查；成功返回，超时抛错，收到停止信号时交由上下文回收。"""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stop and events.WaitForSingleObject(stop, 0) == 0:
            raise KeyboardInterrupt
        if check():
            return
        time.sleep(.15)
    raise Failure('timeout')


def run_tool(args, reason, timeout=60):
    """执行短期工具，传入参数和错误键；返回捕获的标准输出，失败时不回显敏感环境。"""
    result = subprocess.run(args, cwd=ROOT, env=child_env(), capture_output=True, timeout=timeout)
    if result.returncode:
        raise Failure(reason, Path(args[0]).name)
    return result.stdout


def init_cluster(data, password):
    """仅初始化全新目录；通过一次性本地命名管道给 initdb 传入口令，避免明文文件和命令行。"""
    name = r'\\.\pipe\xhub-' + secrets.token_hex(24)
    pipe = win32pipe.CreateNamedPipe(name, win32pipe.PIPE_ACCESS_OUTBOUND, win32pipe.PIPE_NOWAIT | 8,
                                    1, 4096, 4096, 5000, None)
    args = [PG / 'initdb.exe', '-D', data, '-U', 'xhub_init', '-A', 'scram-sha-256',
            '--locale=C', '-E', 'UTF8', '--pwfile=' + name]
    try:
        with subprocess.Popen(args, env=child_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                deadline = time.monotonic() + 15
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        win32pipe.ConnectNamedPipe(pipe, None)
                    except pywintypes.error as exc:
                        if exc.winerror == 536:  # 非阻塞模式下等待 initdb 打开管道。
                            time.sleep(.03)
                            continue
                        if exc.winerror != 535:
                            raise
                    win32file.WriteFile(pipe, password.encode() + b'\n')
                    break
                else:
                    raise Failure('database', 'initdb')
                if proc.wait(timeout=80):
                    raise Failure('database', 'initdb')
            finally:
                if proc.poll() is None:
                    proc.terminate()
    finally:
        pipe.Close()


@contextlib.contextmanager
def service(args, env, cwd):
    """以前台监督模式运行服务；先挂起加入专属 Windows 作业再运行，只回收本次创建的进程树。"""
    job = win32job.CreateJobObject(None, 'Local\\XHubJob-' + secrets.token_hex(16))
    kind = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, kind)
    limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, kind, limits)
    process, thread, pid, _ = win32process.CreateProcess(str(args[0]), subprocess.list2cmdline(args),
        None, None, False, 4 | subprocess.CREATE_NO_WINDOW, env, str(cwd), win32process.STARTUPINFO())
    try:
        try:
            win32job.AssignProcessToJobObject(job, process)
        except Exception:
            win32api.TerminateProcess(process, 1)
            raise
        win32process.ResumeThread(thread)
        yield psutil.Process(pid)
    finally:
        job.Close()
        events.WaitForSingleObject(process, 5000)
        thread.Close()
        process.Close()


def owns_port(proc, port):
    """启动就绪检查：要求端口由本次进程或其子进程监听，拒绝退出或被替换的进程。"""
    if not proc.is_running():
        raise Failure('failed', port)
    ids = {proc.pid, *(child.pid for child in proc.children(recursive=True))}
    return any(c.pid in ids and c.status == psutil.CONN_LISTEN and c.laddr == (HOST, port)
               for c in psutil.net_connections('tcp4'))


def healthy(port, path):
    """检查本机 HTTP 地址是否直接返回 200，不跟随重定向，不使用外部代理。"""
    conn = http.client.HTTPConnection(HOST, port, timeout=15)
    try:
        conn.request('GET', path)
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def connect(port, password, bootstrap=False):
    """按初始化或应用角色连接专用回环库，返回短期连接；测试可用独立端口复用此边界。"""
    return psycopg.connect(host=HOST, hostaddr=HOST, port=port, user='xhub_init' if bootstrap else 'xhub_app',
                           dbname='postgres' if bootstrap else 'xhub_dev', password=password,
                           connect_timeout=4, sslmode='disable', autocommit=True)


@contextlib.contextmanager
def database(root, port, stop):
    """监督专属数据库，返回应用连接信息；DPAPI 绑定当前 Windows 用户、路径和实例，退出优先正常停库。"""
    data = root / 'pgdata'
    marker = root / 'instance.bin'
    entropy = str(root).lower().encode()
    new = fresh(root)
    root.mkdir(exist_ok=True)
    if new:
        owner = secrets.token_hex(32)
        password = secrets.token_hex(32)
        init_cluster(data, owner)
    # 启动前读取物理实例标识，避免将已有标记移到另一数据库后触发自动迁移。
    with (data / 'global/pg_control').open('rb') as control:
        identity = control.read(8)
    if not new:
        try:
            password = win32crypt.CryptUnprotectData(marker.read_bytes(), entropy + identity, None, None, 1)[1].decode()
        except (ValueError, pywintypes.error):
            raise Failure('foreign') from None
    args = [PG / 'postgres.exe', '-D', data, '-h', HOST, '-p', str(port)]
    with service(args, child_env(), root) as pg:
        try:
            wait_until(lambda: owns_port(pg, port), 30, stop)
            # 监听早于恢复完成，先确认本实例能接受连接，不能用端口可达代替就绪。
            def accepting():
                """重试启动中或恢复中的数据库，返回是否可用，不输出连接参数。"""
                try:
                    with connect(port, owner if new else password, new):
                        return True
                except psycopg.OperationalError:
                    return False
            wait_until(accepting, 30, stop)
            if new:
                with connect(port, owner, True) as db:
                    verifier = db.pgconn.encrypt_password(password.encode(), b'xhub_app', b'scram-sha-256')
                    db.execute(sql.SQL('CREATE ROLE xhub_app LOGIN PASSWORD {}').format(sql.Literal(verifier.decode())))
                    db.execute('CREATE DATABASE xhub_dev OWNER xhub_app')
                # 仅保存应用角色的用户级密文，不向网关提供初始化超级用户口令。
                with marker.open('xb') as out:
                    out.write(win32crypt.CryptProtectData(password.encode(), 'XHub', entropy + identity, None, None, 1))
            with connect(port, password) as db:
                if db.execute('SELECT current_database(), current_user').fetchone() != ('xhub_dev', 'xhub_app'):
                    raise Failure('foreign')
            yield password
        finally:
            pidfile = data / 'postmaster.pid'
            if pg.is_running() and pidfile.exists() and pidfile.read_text(encoding='utf8').splitlines()[0] == str(pg.pid):
                run_tool([PG / 'pg_ctl.exe', 'stop', '-D', data, '-m', 'fast', '-w', '-t', '25'], 'database', 30)


def admin_password(lang):
    """首次运行由本机终端输入并确认口令；不从重定向输入读取，不回显或保存密码。"""
    if not sys.stdin.isatty():
        raise Failure('input')
    value = getpass.getpass(MESSAGES['password'][lang])
    if len(value) < 12 or value != getpass.getpass(MESSAGES['confirm'][lang]):
        raise Failure('input')
    return value


@contextlib.contextmanager
def next_types():
    """启动前保存类型入口；仅当 Next 自动替换类型路径时还原，不覆盖其他开发者编辑。"""
    import re
    file = UI / 'next-env.d.ts'
    original = file.read_bytes()
    expected = re.sub(rb'"\./\.next[^"\r\n]*/types/(routes|root-params)\.d\.ts"',
                      rb'"./.next/dev/types/\1.d.ts"', original)
    try:
        yield
    finally:
        if file.exists():
            current = file.read_bytes()
            if current != original and current.replace(b'\r\n', b'\n') == expected.replace(b'\r\n', b'\n'):
                file.write_bytes(original)


def launch(root, ports, stop, ready, prepare, lang, prompt=admin_password):
    """执行预检、建库、启停。由主入口传入实例目录、端口、事件及语言；测试可注入一次性口令提供器。"""
    pgport, api, web = ports
    check_ports([pgport] if prepare else ports)
    for name in ('postgres', 'initdb', 'pg_ctl'):
        require_file(PG / (name + '.exe'))
    if b' 16.' not in run_tool([PG / 'postgres.exe', '--version'], 'dependency'):
        raise Failure('dependency', 'PostgreSQL 16')
    run_tool(['git', 'check-ignore', '-q', str(root / 'instance.bin')], 'ignore')
    fresh(root)
    binary = LOCAL / 'gateway.exe'
    next_cli = UI / 'node_modules/next/dist/bin/next'
    if not prepare:
        for path in [GO, NODE, next_cli]:
            require_file(path)
        if run_tool([NODE, '-v'], 'dependency').decode().strip() != 'v' + (UI / '.nvmrc').read_text().strip():
            raise Failure('dependency', 'Node.js')
        run_tool([GO, 'build', '-mod=readonly', '-o', binary, './cmd/gateway'], 'build', 300)
    with database(root, pgport, stop) as password:
        if prepare:
            return
        bootstrap = root / 'admin.initialized'
        env = child_env()
        # 登录页优先使用网关报告的公开地址；必须指向本实例同源入口而非默认 4000。
        env['XHUB_PUBLIC_ORIGIN'] = f'http://{HOST}:{web}/gw'
        env['XHUB_LOCAL_DATABASE_URL'] = f'postgres://xhub_app:{password}@{HOST}:{pgport}/xhub_dev?sslmode=disable'
        if not bootstrap.exists():
            env.update(XHUB_ADMIN_EMAIL=EMAIL, XHUB_ADMIN_PASSWORD=prompt(lang))
        config = root / 'gateway.yaml'
        # 配置文件只引用进程环境，固定关闭 Redis，禁止复用仓库或用户配置。
        settings = dict(database_url='os.environ/XHUB_LOCAL_DATABASE_URL', redis_url='', store_model_in_db=True,
                        admin_email='os.environ/XHUB_ADMIN_EMAIL', admin_password='os.environ/XHUB_ADMIN_PASSWORD')
        with config.open('x', encoding='utf8') if not config.exists() else contextlib.nullcontext() as file:
            if file:
                json.dump(dict(model_list=[], general_settings=settings), file)
        if config.is_symlink() or json.loads(config.read_text(encoding='utf8')) != dict(model_list=[], general_settings=settings):
            raise Failure('foreign')
        gateway = [binary, '-config', config, '-addr', f'{HOST}:{api}']
        with service(gateway, env, ROOT) as gw:
            env.clear()
            wait_until(lambda: owns_port(gw, api) and healthy(api, '/health/liveness') and healthy(api, '/health/readiness'), 60, stop)
            if not bootstrap.exists():
                # 网关可用不等于管理员创建成功。仅在本机库确认账号后撤销首次引导。
                with connect(pgport, password) as db:
                    if db.execute('SELECT role, status FROM users WHERE email=%s', (EMAIL,)).fetchall() != [('admin', 'active')]:
                        raise Failure('database', 'admin')
                bootstrap.touch(exist_ok=False)
            ui_env = dict(child_env(), NEXT_TELEMETRY_DISABLED='1', NEXT_PUBLIC_BASE_URL='/gw', XHUB_GATEWAY_ORIGIN=f'http://{HOST}:{api}')
            with next_types(), service([NODE, next_cli, 'dev', '-H', HOST, '-p', str(web)], ui_env, UI) as ui:
                wait_until(lambda: owns_port(ui, web) and healthy(web, '/'), 120, stop)
                events.SetEvent(ready)
                print(MESSAGES['ready'][lang], f'http://{HOST}:{web}/login', EMAIL, flush=True)
                try:
                    while events.WaitForSingleObject(stop, 1000) != 0:
                        if not gw.is_running() or not ui.is_running():
                            raise Failure('failed')
                finally:
                    events.ResetEvent(ready)


def control(action, lang, root=LOCAL / 'dev', ports=(55439, 4000, 3000), prompt=admin_password):
    """按工作区建立互斥锁和事件，返回状态键；停止仅通知当前监督器，不读取 PID 列表杀进程。"""
    name = 'Local\\XHub-' + hashlib.sha256(str(root).lower().encode()).hexdigest()[:24]
    mutex = events.CreateMutex(None, False, name)
    active = events.WaitForSingleObject(mutex, 0) == 258
    try:
        if not active and action in ('stop', 'status'):
            return 'stopped'
        stop = events.CreateEvent(None, True, False, name + '-stop')
        ready = events.CreateEvent(None, True, False, name + '-ready')
        if active:
            if action == 'stop':
                events.SetEvent(stop)
                if events.WaitForSingleObject(mutex, 60000) == 258:
                    raise Failure('timeout')
                events.ReleaseMutex(mutex)
                return 'stopped'
            if events.WaitForSingleObject(ready, 0) != 0:
                return 'starting'
            if not healthy(ports[1], '/health/readiness') or not healthy(ports[2], '/'):
                raise Failure('degraded')
            return 'ready'
        events.ResetEvent(stop)
        events.ResetEvent(ready)
        print(MESSAGES['starting'][lang], flush=True)
        launch(root, ports, stop, ready, action == 'prepare', lang, prompt)
        return 'prepared' if action == 'prepare' else 'stopped'
    finally:
        if not active:
            events.ReleaseMutex(mutex)
        mutex.Close()


if __name__ == '__main__':
    language = int(sys.argv[2].lower() == 'en')
    try:
        print(MESSAGES[control(sys.argv[1], language)][language])
    except KeyboardInterrupt:
        print(MESSAGES['stopped'][language])
    except Failure as exc:
        print(MESSAGES[exc.args[0]][language], *exc.args[1:], file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # 只给错误类别和位置，避免驱动异常携带 DSN 或密码。
        import traceback
        print(MESSAGES['failed'][language], type(exc).__name__, traceback.extract_tb(exc.__traceback__)[-1].lineno, file=sys.stderr)
        sys.exit(1)
