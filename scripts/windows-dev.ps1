<#
在 Windows PowerShell 中启动、检查或停止本仓库的开发环境。默认前台运行；
prepare 仅准备持久库。Locale 选择状态语言，退出码沿用监督进程。首次启动时
在本机输入管理员密码，不在参数、历史或配置中传递；停止不会删除开发数据。
#>
param(
    [ValidateSet('start','status','stop','prepare')][string]$Action = 'start',
    [ValidateSet('zh-CN','en')][string]$Locale = 'zh-CN'
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '..\.workbuddy\local\devtools\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    $messages = @{'zh-CN'='请先创建项目虚拟环境 devtools 并安装 windows-dev-requirements.txt。'; 'en'='Create the project devtools environment and install windows-dev-requirements.txt first.'}
    throw $messages[$Locale]
}
& $python -B (Join-Path $PSScriptRoot 'windows_dev.py') ($Action.ToLowerInvariant()) $Locale
exit $LASTEXITCODE
