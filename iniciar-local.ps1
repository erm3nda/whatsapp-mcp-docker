param([switch]$Supervised, [ValidateRange(1,65535)][int]$QrPort = 8765)
# Wapp MCP native Windows launcher. No Docker. All endpoints are localhost-only.
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py)) { throw 'Create the local Python environment first.' }
$store = Join-Path $root 'whatsapp-mcp-server\store'
New-Item -ItemType Directory -Force -Path $store | Out-Null
foreach ($port in 8001,8080,$QrPort) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { throw "Port $port is already occupied; nothing started." }
}
$env:WHATSAPP_STORE_DIR = $store
$env:MCP_TRANSPORT = 'streamable-http'
$env:FASTMCP_HOST = '127.0.0.1'
$env:FASTMCP_PORT = '8001'
$env:WHATSAPP_CONTROL_HOST = '127.0.0.1'
$env:WHATSAPP_CONTROL_PORT = '8080'
$env:WHATSAPP_CONTROL_URL = 'http://127.0.0.1:8080/api'
$env:WHATSAPP_QR_PORT = [string]$QrPort
$env:WHATSAPP_LIVE_EVENT_KEY = [guid]::NewGuid().ToString('N')
$env:WHATSAPP_LIVE_EVENT_URL = "http://127.0.0.1:$QrPort/api/internal/live-event"
$env:WHATSAPP_LOCAL_LOG = Join-Path $store 'mcp-local.log'
if ($Supervised) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.ComponentModel;
public static class WapProcessJob {
    [StructLayout(LayoutKind.Sequential)] struct Basic {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)] struct Io {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)] struct Extended {
        public Basic BasicLimitInformation;
        public Io IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }
    [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int type, ref Extended data, uint length);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    static IntPtr handle;
    public static void Bind() {
        handle=CreateJobObject(IntPtr.Zero,null);
        if(handle==IntPtr.Zero) throw new Win32Exception();
        Extended v = new Extended(); v.BasicLimitInformation.LimitFlags=0x2000;
        if(!SetInformationJobObject(handle,9,ref v,(uint)Marshal.SizeOf(typeof(Extended)))) throw new Win32Exception();
        if(!AssignProcessToJobObject(handle,GetCurrentProcess())) throw new Win32Exception();
    }
}
"@
    [WapProcessJob]::Bind()
}
$mcp = $null
$qr = $null
try {
$mcp = Start-Process -FilePath $py -ArgumentList @('-u','-B','main.py') -WorkingDirectory (Join-Path $root 'whatsapp-mcp-server') -WindowStyle Hidden -RedirectStandardOutput $env:WHATSAPP_LOCAL_LOG -RedirectStandardError (Join-Path $store 'mcp-local.err.log') -PassThru
$ready = $false
for ($i=0; $i -lt 30; $i++) {
    if ($mcp.HasExited) { throw "MCP exited; inspect $store\mcp-local.err.log" }
    $probe = $null
    try {
        $probe = [System.Net.Sockets.TcpClient]::new()
        $connect = $probe.ConnectAsync('127.0.0.1',8001)
        if ($connect.Wait(1000) -and $probe.Connected) { $ready=$true }
    } catch { } finally { if ($probe) { $probe.Dispose() } }
    if ($ready) { break }
    Start-Sleep -Seconds 1
}
if (-not $ready) { throw 'MCP Streamable HTTP did not listen on 127.0.0.1:8001' }
$bridgeReady = $false
for ($i=0; $i -lt 10; $i++) {
    try { $state = Invoke-RestMethod 'http://127.0.0.1:8080/api/status' -TimeoutSec 2; $bridgeReady=$true; break }
    catch { Start-Sleep -Seconds 1 }
}
if (-not $bridgeReady) { throw 'WhatsApp bridge control API could not be verified on 8080' }
$qr = Start-Process -FilePath $py -ArgumentList @('-u','-B','qr-server.py') -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $store 'qr-local.log') -RedirectStandardError (Join-Path $store 'qr-local.err.log') -PassThru
'Local MCP: http://127.0.0.1:8001/mcp'
"Local pairing page: http://127.0.0.1:$QrPort/"
"MCP PID $($mcp.Id); QR PID $($qr.Id)"
$state | Select-Object paired,connected,login_in_progress | ConvertTo-Json -Compress


if ($Supervised) {
    while (-not $mcp.HasExited -and -not $qr.HasExited) { Start-Sleep -Seconds 2 }
    throw 'WAP MCP component exited unexpectedly.'
}
} finally {
    if ($Supervised -or -not $ready -or -not $qr) {
        foreach ($process in @($qr,$mcp)) {
            if ($process -and -not $process.HasExited) {
                & "$env:SystemRoot\System32\taskkill.exe" /PID $process.Id /T /F | Out-Null
            }
        }
    }
}

