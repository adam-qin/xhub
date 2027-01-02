"""Windows 本地开发监督器。由 windows-dev.ps1 启动，所有服务仅在本进程生命周期内运行。"""
import _winapi
import contextlib
import logging.handlers
import shutil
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
    'invalid': ('操作、语言或后台参数不正确', 'Invalid action, locale or background option'),
    'foreground': ('请先以前台 start 完成管理员初始化', 'Run start in the foreground to initialize the administrator first'),
    'locked': ('其他启停操作正在执行', 'Another lifecycle operation is in progress'),
    'stale': ('发现过期进程记录，交由 PostgreSQL 核对恢复', 'Stale process record; PostgreSQL will check recovery'),
    'preflight': ('工具、数据目录和端口检查通过', 'Tool, data directory and port checks passed'),
    'detail': ('{service}：{state}，端口 {port}，PID {pid}，运行 {seconds} 秒',
               '{service}: {state}, port {port}, PID {pid}, uptime {seconds}s'),
    'gateway': ('网关', 'Gateway'),
    'ui': ('控制台', 'Console'),
    'pg': ('数据库', 'Database'),
    'badlog': ('本地日志不可用', 'Local logging unavailable'),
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
    for path in (root, data, data / 'PG_VERSION', data / 'global', data / 'global/pg_control', root / 'instance.bin',
                 data / 'postmaster.pid', root / 'admin.initialized', root / 'gateway.yaml', root / 'logs'):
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


def tool_failure(reason, tool, code, stderr, step='tool'):
    """将短期工具名、退出码与内存中的 stderr 归为固定类别，返回 Failure；不保存命令行或原始错误。"""
    failure = Failure(reason, tool)
    failure.exit_code = code
    failure.step = step
    # 按具体原因优先匹配，避免只报告 initdb 最后的清理提示。数字 NTSTATUS 用于识别加载器失败。
    patterns = (
        (b'permission denied', 'permission_denied'), (b'access is denied', 'permission_denied'),
        (b'no such file or directory', 'missing_file'), (b'cannot find the file', 'missing_file'),
        (b'cannot find the path', 'missing_file'), (b'no space left', 'no_space'),
        (b'administrator', 'admin_rejected'), (b'cannot be run as root', 'admin_rejected'),
        (b'could not open password file', 'password_open'), (b'could not read password', 'password_read'),
        (b'could not create restricted token', 'restricted_token'),
        (b'could not start process', 'spawn_failed'), (b'could not execute', 'spawn_failed'),
        (b'could not find a', 'missing_dependency'), (b'was not found', 'missing_dependency'),
        (b'not the same version', 'version_mismatch'), (b'could not load library', 'library_load'),
        (b'could not change permissions', 'permissions_change'), (b'could not create directory', 'mkdir_failed'),
        (b'could not open file', 'open_failed'), (b'child process exited', 'child_exit'),
        (b'invalid locale', 'invalid_locale'), (b'dubious ownership', 'git_ownership'),
    )
    text = (stderr or b'').lower()
    failure.category = next((label for pattern, label in patterns if pattern in text),
                            'unclassified' if text else 'empty_stderr')
    return failure


def run_tool(args, reason, timeout=60):
    """执行短期工具，传入参数和错误键；返回捕获的标准输出，失败时不回显敏感环境。"""
    result = subprocess.run(args, cwd=ROOT, env=child_env(), capture_output=True, timeout=timeout)
    if result.returncode:
        raise tool_failure(reason, Path(args[0]).name, result.returncode, result.stderr)
    return result.stdout


def init_cluster(data, password):
    """仅初始化全新目录；通过一次性本地命名管道给 initdb 传入口令，避免明文文件和命令行。"""
    name = r'\\.\pipe\xhub-' + secrets.token_hex(24)
    pipe = win32pipe.CreateNamedPipe(name, win32pipe.PIPE_ACCESS_OUTBOUND, win32pipe.PIPE_NOWAIT | 8,
                                    1, 4096, 4096, 5000, None)
    args = [PG / 'initdb.exe', '-D', data, '-U', 'xhub_init', '-A', 'scram-sha-256',
            '--locale=C', '-E', 'UTF8', '--pwfile=' + name]
    try:
        # 仅在内存中读取 initdb 错误并分类；不打印 stderr、管道名或数据目录。
        with subprocess.Popen(args, env=child_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as proc:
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
                    # 在读取口令前退出与等待管道超时分开报告。后者先结束本次子进程，再读取管道。
                    step = 'initdb_before_password'
                    if proc.poll() is None:
                        step = 'initdb_pipe_timeout'
                        proc.terminate()
                    _, stderr = proc.communicate(timeout=5)
                    raise tool_failure('database', 'initdb', proc.returncode, stderr, step)
                _, stderr = proc.communicate(timeout=80)
                if proc.returncode:
                    raise tool_failure('database', 'initdb', proc.returncode, stderr, 'initdb_after_password')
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
        password = instance_password(root)
        if stale_pid(root):
            record(root, 'pg', 'stale')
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
            yield password, pg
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


def mirror(source, target):
    """仅将源码或静态目录单向同步到本轮临时副本，跳过未变文件，拒绝跟随链接或反向写入源目录。"""
    if source.is_symlink() or source.is_junction() or target.is_symlink() or target.is_junction():
        raise Failure('foreign')
    target.mkdir(exist_ok=True)
    for item in source.iterdir():
        dest = target / item.name
        if item.is_symlink() or item.is_junction() or dest.is_symlink() or dest.is_junction():
            raise Failure('foreign')
        if item.is_dir():
            mirror(item, dest)
        elif not dest.exists() or item.stat().st_mtime_ns != dest.stat().st_mtime_ns or item.stat().st_size != dest.stat().st_size:
            shutil.copy2(item, dest)
    for dest in target.iterdir():
        if not (source / dest.name).exists():
            if dest.is_symlink() or dest.is_junction():
                raise Failure('foreign')
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()


@contextlib.contextmanager
def workspace(root):
    """为受锁保护的实例返回独占构建缓存；退出解除依赖连接，保留可复用产物，绝不清空未知目录。"""
    cache = root / 'build'
    ui = cache / 'frontend'
    marker = cache / '.xhub-build'
    for path in (cache, marker, ui, ui / '.next', ui / 'next-env.d.ts', cache / 'gateway.exe'):
        if path.is_symlink() or path.is_junction():
            raise Failure('foreign')
    identity = hashlib.sha256(str(root).lower().encode()).hexdigest()
    if not cache.exists():
        cache.mkdir()
        with marker.open('x', encoding='ascii') as output:
            output.write(identity)
    elif not marker.is_file() or marker.read_text(encoding='ascii') != identity:
        raise Failure('foreign')
    with contextlib.ExitStack() as links:
        ui.mkdir(exist_ok=True)
        # Next 会重写类型入口和 tsconfig。复制配置而非硬链接，避免测试与日常开发互相覆盖。
        for name in ('next.config.mjs', 'tsconfig.json', 'package.json', 'postcss.config.js', '.env.development'):
            shutil.copyfile(UI / name, ui / name)
        # Next 路由发现需要真实目录。只复制可编译的源与静态资源，不复制 .env.local 和缓存。
        for name in ('src', 'public'):
            mirror(UI / name, ui / name)
        for source in (UI / 'node_modules', ROOT / 'docs', ROOT / 'contracts'):
            target = (ui if source.parent == UI else ui.parent) / source.name
            # 崩溃后可能遗留上轮连接。仅复用指向同一源目录的连接，拒绝覆盖普通目录。
            if target.is_junction():
                if not target.samefile(source):
                    raise Failure('foreign')
            elif target.exists() or target.is_symlink():
                raise Failure('foreign')
            else:
                _winapi.CreateJunction(str(source), str(target))
            links.callback(os.rmdir, target)
        yield ui


def record(root, component, event, limit=262144):
    """监督器按组件写入固定事件和时间，每份最多 limit 字节，保留三份历史；拒绝任意文本或路径。"""
    if component not in ('pg', 'gateway', 'ui', 'supervisor') or event not in MESSAGES:
        raise ValueError('event')
    folder = root / 'logs'
    path = folder / (component + '.log')
    if any(p.is_symlink() or p.is_junction() for p in (folder, path, *(path.with_suffix(f'.log.{i}') for i in range(1, 4)))):
        raise Failure('foreign')
    try:
        folder.mkdir(exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=limit, backupCount=3, encoding='utf8')
        with contextlib.closing(handler):
            handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
            handler.handle(logging.LogRecord(component, logging.INFO, '', 0, event, (), None))
    except OSError:
        raise Failure('badlog') from None


def options(args):
    """解析 PowerShell 传来的操作、语言和后台开关，返回规范三元组，非法组合不进入启停流程。"""
    if len(args) not in (2, 3) or args[0] not in ('start', 'restart', 'prepare', 'status', 'stop', 'doctor'):
        raise Failure('invalid')
    if args[1].lower() not in ('zh-cn', 'en') or (len(args) == 3 and (
            args[2] != '--background' or args[0] not in ('start', 'restart'))):
        raise Failure('invalid')
    return args[0], int(args[1].lower() == 'en'), len(args) == 3


def dependencies(root, prepare=False):
    """供启动和只读诊断核验工具、版本、忽略规则和目录；返回是否新实例，失败时不创建数据。"""
    for name in ('postgres', 'initdb', 'pg_ctl'):
        require_file(PG / (name + '.exe'))
    if b' 16.' not in run_tool([PG / 'postgres.exe', '--version'], 'dependency'):
        raise Failure('dependency', 'PostgreSQL 16')
    run_tool(['git', 'check-ignore', '-q', str(root / 'instance.bin')], 'ignore')
    if not prepare:
        for path in (GO, NODE, UI / 'node_modules/next/dist/bin/next', UI / '.nvmrc', UI / 'next.config.mjs'):
            require_file(path)
        if run_tool([NODE, '-v'], 'dependency').decode().strip() != 'v' + (UI / '.nvmrc').read_text().strip():
            raise Failure('dependency', 'Node.js')
    new = fresh(root)
    if not new:
        instance_password(root)
    return new


def instance_password(root):
    """仅在已核验的 PG16 目录读取路径绑定的应用凭据；不返回或记录任何底层异常。"""
    try:
        with (root / 'pgdata/global/pg_control').open('rb') as control:
            identity = control.read(8)
        if len(identity) != 8:
            raise Failure('foreign')
        entropy = str(root).lower().encode() + identity
        return win32crypt.CryptUnprotectData((root / 'instance.bin').read_bytes(), entropy, None, None, 1)[1].decode()
    except (OSError, ValueError, pywintypes.error):
        raise Failure('foreign') from None


def stale_pid(root):
    """仅在实例锁空闲时检查 PID；存在活进程或无法判定则拒绝启动，陈旧记录留给 PostgreSQL。"""
    path = root / 'pgdata/postmaster.pid'
    if not path.exists():
        return False
    try:
        pid = abs(int(path.read_text(encoding='utf8').splitlines()[0]))
    except (OSError, IndexError, ValueError):
        raise Failure('foreign') from None
    if not pid or psutil.pid_exists(pid):
        raise Failure('foreign')
    return True


def launch(root, ports, stop, ready, prepare, lang, prompt=admin_password):
    """执行预检、建库、启停。由主入口传入实例目录、端口、事件及语言；测试可注入一次性口令提供器。"""
    pgport, api, web = ports
    check_ports([pgport] if prepare else ports)
    dependencies(root, prepare)
    with database(root, pgport, stop) as (password, pg):
        record(root, 'pg', 'ready')
        if prepare:
            return
        with workspace(root) as work:
            serve(root, ports, stop, ready, lang, prompt, password, work, pg)


def serve(root, ports, stop, ready, lang, prompt, password, work, database_process):
    """在 launch 的数据库上下文内构建并运行网关和 UI；使用本次工作目录及调用方事件，失败逆序回收。"""
    pgport, api, web = ports
    binary = work.parent / 'gateway.exe'
    next_cli = UI / 'node_modules/next/dist/bin/next'
    record(root, 'gateway', 'starting')
    run_tool([GO, 'build', '-mod=readonly', '-o', binary, './cmd/gateway'], 'build', 300)
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(record, root, 'gateway', 'stopped')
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
            record(root, 'gateway', 'ready')
            record(root, 'ui', 'starting')
            cleanup.callback(record, root, 'ui', 'stopped')
            # 用系统目录通知驱动单向同步，避免空闲时每秒遍历整棵源码树。
            watches = {}
            for name in ('src', 'public'):
                handle = win32file.FindFirstChangeNotification(str(UI / name), True, 0x01 | 0x02 | 0x08 | 0x10)
                cleanup.callback(win32file.FindCloseChangeNotification, handle)
                watches[name] = handle
                mirror(UI / name, work / name)
            with service([NODE, next_cli, 'dev', '--webpack', '-H', HOST, '-p', str(web)], ui_env, work) as ui:
                wait_until(lambda: owns_port(ui, web) and healthy(web, '/login') and
                           healthy(web, '/gw/health/readiness'), 180, stop)
                record(root, 'ui', 'ready')
                events.SetEvent(ready)
                print(MESSAGES['ready'][lang], f'http://{HOST}:{web}/login', EMAIL, flush=True)
                try:
                    while events.WaitForSingleObject(stop, 1000) != 0:
                        if not gw.is_running() or not ui.is_running() or not database_process.is_running():
                            raise Failure('failed')
                        for name, handle in watches.items():
                            if events.WaitForSingleObject(handle, 0) == 0:
                                win32file.FindNextChangeNotification(handle)
                                try:
                                    mirror(UI / name, work / name)
                                except FileNotFoundError:
                                    # 编辑器原子替换文件时下一次通知会同步最终版本。
                                    continue
                finally:
                    events.ResetEvent(ready)


DEFAULT_PORTS = (55439, 4000, 3000)


def inspect_services(root, ports, lang, verbose=False):
    """只读核对服务监听者、实例路径、进程启动时间和业务健康；可输出逐项状态，任一异常返回 False。"""
    pgport, api, web = ports
    listeners = {c.laddr.port: c.pid for c in psutil.net_connections('tcp4')
                 if c.status == psutil.CONN_LISTEN and c.laddr.ip == HOST and c.laddr.port in ports}
    results = []
    for key, port in zip(('pg', 'gateway', 'ui'), ports):
        pid = listeners.get(port)
        seconds, ok = 0, False
        try:
            if pid:
                proc = psutil.Process(pid)
                seconds = max(0, int(time.time() - proc.create_time()))
                exe = Path(proc.exe())
                if key == 'pg':
                    lines = (root / 'pgdata/postmaster.pid').read_text(encoding='utf8').splitlines()
                    ok = (exe == PG / 'postgres.exe' and int(lines[0]) == pid and
                          Path(lines[1]) == root / 'pgdata' and abs(int(lines[2]) - proc.create_time()) < 10)
                    if ok:
                        with connect(pgport, instance_password(root)) as db:
                            ok = db.execute('SELECT current_database(),current_user,pg_is_in_recovery()').fetchone() == (
                                'xhub_dev', 'xhub_app', False)
                elif key == 'gateway':
                    ok = (exe.name == 'gateway.exe' and (exe.is_relative_to(root) or exe == LOCAL / 'gateway.exe')
                          and healthy(api, '/health/liveness') and healthy(api, '/health/readiness'))
                else:
                    ok = exe == NODE and healthy(web, '/login') and healthy(web, '/gw/health/readiness')
                ok = ok and proc.is_running()
        except (OSError, ValueError, IndexError, psutil.Error, psycopg.Error, Failure):
            ok = False
        results.append(ok)
        if verbose:
            print(MESSAGES['detail'][lang].format(service=MESSAGES[key][lang], port=port, pid=pid or '-',
                  seconds=seconds, state=MESSAGES['ready' if ok else 'degraded'][lang]))
    return all(results)


def background_start(root, ports, lang, ready, stop):
    """派生不绑定发起终端的监督器，等待其就绪事件或退出；失败只通知本实例释放资源。"""
    if root.parent != LOCAL or not (root / 'admin.initialized').is_file():
        raise Failure('foreground')
    args = [sys.executable, '-B', Path(__file__).resolve(), '--worker', str(lang), root.name, *map(str, ports)]
    # 子进程独立创建自己的 Job；不继承终端管道、口令或调用方的环境覆盖项。
    child = subprocess.Popen(args, cwd=ROOT, env=child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        def started():
            """等待阶段只接受仍在运行的本轮监督器；崩溃立即返回失败而非等待超时。"""
            if child.poll() is not None:
                raise Failure('failed')
            return events.WaitForSingleObject(ready, 0) == 0
        wait_until(started, 720)
        if not inspect_services(root, ports, lang):
            raise Failure('degraded')
        return 'ready'
    except BaseException:
        events.SetEvent(stop)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=60)
        raise


def control(action, lang, root=LOCAL / 'dev', ports=DEFAULT_PORTS, prompt=admin_password,
            background=False, verbose=False, worker=False):
    """按目录串行化启停；命令锁覆盖重启交接，生命周期锁由实际监督器持有。诊断不写文件，返回状态键或 Failure。"""
    if action not in ('start', 'status', 'stop', 'doctor', 'restart', 'prepare'):
        raise Failure('invalid')
    name = 'Local\\XHub-' + hashlib.sha256(str(root).lower().encode()).hexdigest()[:24]
    readonly = action in ('status', 'doctor')
    with contextlib.ExitStack() as handles, contextlib.ExitStack() as command:
        if not readonly and not worker:
            gate = events.CreateMutex(None, False, name + '-command')
            command.callback(gate.Close)
            if events.WaitForSingleObject(gate, 0) == events.WAIT_TIMEOUT:
                raise Failure('locked')
            command.callback(events.ReleaseMutex, gate)
        mutex = events.CreateMutex(None, False, name)
        handles.callback(mutex.Close)
        active = events.WaitForSingleObject(mutex, 0) == events.WAIT_TIMEOUT
        if not active:
            events.ReleaseMutex(mutex)
        stop = events.CreateEvent(None, True, False, name + '-stop')
        ready = events.CreateEvent(None, True, False, name + '-ready')
        handles.callback(stop.Close)
        handles.callback(ready.Close)
        if action == 'doctor' or action == 'restart' or background:
            new = dependencies(root) if action == 'doctor' else fresh(root)
            if action != 'doctor' and (new or not (root / 'admin.initialized').is_file()):
                raise Failure('foreground')
            if action == 'restart' or background:
                dependencies(root)
            if not active and action == 'doctor':
                check_ports(ports)
                if stale_pid(root):
                    print(MESSAGES['stale'][lang])
                print(MESSAGES['preflight'][lang])
        if active and action in ('stop', 'restart'):
            events.SetEvent(stop)
            if events.WaitForSingleObject(mutex, 90000) == events.WAIT_TIMEOUT:
                raise Failure('timeout')
            events.ReleaseMutex(mutex)
            wait_until(lambda: ports_free(ports), 15)
            active = False
        if active:
            if events.WaitForSingleObject(ready, 0) != 0:
                return 'starting'
            if not inspect_services(root, ports, lang, verbose):
                raise Failure('degraded')
            if action == 'doctor':
                print(MESSAGES['preflight'][lang])
            return 'ready'
        if readonly or action == 'stop':
            return 'stopped'
        if not worker:
            events.ResetEvent(stop)
            events.ResetEvent(ready)
        if background:
            check_ports(ports)
            return background_start(root, ports, lang, ready, stop)
        if events.WaitForSingleObject(mutex, 0) == events.WAIT_TIMEOUT:
            raise Failure('locked')
        handles.callback(events.ReleaseMutex, mutex)
        command.close()
        print(MESSAGES['starting'][lang], flush=True)
        try:
            launch(root, ports, stop, ready, action == 'prepare', lang, prompt)
        except Failure as exc:
            if (root / 'logs').is_dir() and exc.args[0] in MESSAGES:
                with contextlib.suppress(Failure):
                    record(root, 'supervisor', exc.args[0])
            raise
        return 'prepared' if action == 'prepare' else 'stopped'


def ports_free(ports):
    """停止后检查端口是否已释放；仅重试占用，不尝试结束任何外部进程。"""
    try:
        check_ports(ports)
        return True
    except Failure:
        return False


def worker_entry(args):
    """内部后台入口仅允许项目本地、已引导的单层实例目录与三个独立回环端口，不接收凭据。"""
    if len(args) != 6 or Path(args[2]).name != args[2] or args[2] in ('', '.', '..'):
        raise Failure('invalid')
    root = LOCAL / args[2]
    ports = tuple(map(int, args[3:]))
    if len(set(ports)) != 3 or not all(1024 <= port <= 65535 for port in ports):
        raise Failure('invalid')
    if fresh(root) or not (root / 'admin.initialized').is_file():
        raise Failure('foreground')
    return control('start', int(args[1]), root, ports, worker=True)


if __name__ == '__main__':
    language = int(len(sys.argv) > 2 and sys.argv[2].lower() == 'en')
    try:
        if sys.argv[1:2] == ['--worker']:
            worker_entry(sys.argv[1:])
        else:
            action, language, background = options(sys.argv[1:])
            result = control(action, language, background=background, verbose=True)
            print(MESSAGES[result][language])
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
