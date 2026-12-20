<#
.SYNOPSIS
  Collect the small diagnostic files that explain an Ultramic Studio crash.

.DESCRIPTION
  Run this on the recording PC after a crash. It copies only small text files:
  the app's logs (including native-crash.log), Windows crash and device events,
  basic PC facts, and the crashed take's reports and timing-file tails.
  It never copies WAV, MP3, MP4 or thermal CSV data. No administrator rights needed.

.PARAMETER TakeFolder
  The recording folder of the take that crashed (it contains take01_sync.json or
  a microphone folder). If omitted, a folder picker opens; cancel it to skip take files.

.PARAMETER Days
  How many days of Windows event history to include. Default: 14.

.PARAMETER Destination
  Output folder. Default: Desktop\ultramic_crash_evidence_<date_time>.
#>
param(
    [string]$TakeFolder,
    [int]$Days = 14,
    [string]$Destination
)

$ErrorActionPreference = 'Continue'
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
if (-not $Destination) {
    $Destination = Join-Path ([Environment]::GetFolderPath('Desktop')) "ultramic_crash_evidence_$stamp"
}
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
$since = (Get-Date).AddDays(-$Days)

function Save-Text([string]$Name, $Content) {
    ($Content | Out-String -Width 400) | Out-File -FilePath (Join-Path $Destination $Name) -Encoding utf8
}

function Save-Tail([string]$Source, [string]$Target, [int]$Lines) {
    # Header plus the last lines; Get-Content -Tail reads from the end of large files.
    $header = Get-Content -LiteralPath $Source -TotalCount 1
    $tail = Get-Content -LiteralPath $Source -Tail $Lines
    New-Item -ItemType Directory -Force -Path (Split-Path $Target -Parent) | Out-Null
    @($header) + @($tail) | Out-File -FilePath $Target -Encoding utf8
}

Write-Host "Collecting Ultramic Studio crash evidence into $Destination"

# 1. Application logs. native-crash.log holds every Python thread's stack at a native crash.
foreach ($name in 'UltramicStudio', 'SeekCameraRecorder') {
    $dir = Join-Path $env:LOCALAPPDATA "$name\logs"
    if (Test-Path -LiteralPath $dir) {
        $target = Join-Path $Destination "logs_$name"
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        Get-ChildItem -LiteralPath $dir -File | Copy-Item -Destination $target
    }
}

# 2. Windows crash reports for python.exe / pythonw.exe: faulting module and exception code.
$crashes = Get-WinEvent -FilterHashtable @{LogName = 'Application'; Id = 1000, 1001, 1002; StartTime = $since} -ErrorAction SilentlyContinue |
    Where-Object { $_.Message -match 'python|UltramicStudio' }
Save-Text 'app_crash_events.txt' ($crashes | Format-List TimeCreated, Id, ProviderName, Message)

# 3. Low memory (2004), unexpected shutdown (41, 6008), and USB/device changes near the crash.
$system = Get-WinEvent -FilterHashtable @{LogName = 'System'; StartTime = $since} -ErrorAction SilentlyContinue |
    Where-Object { $_.Id -in 2004, 41, 6008 -or $_.ProviderName -match 'Resource-Exhaustion|Kernel-PnP|USB|usbhub|Ntfs|disk' } |
    Select-Object -First 2000
Save-Text 'system_events.txt' ($system | Format-List TimeCreated, Id, ProviderName, LevelDisplayName, Message)

# 4. PC facts: RAM, page file, disks, USB and audio devices, USB selective suspend.
$os = Get-CimInstance Win32_OperatingSystem
$cs = Get-CimInstance Win32_ComputerSystem
$facts = [ordered]@{
    Collected = (Get-Date).ToString('s')
    OS = "$($os.Caption) $($os.Version)"
    LastBoot = $os.LastBootUpTime
    RamGB = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1)
    FreeRamGB = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
    CPU = (Get-CimInstance Win32_Processor | Select-Object -First 1).Name
}
$disks = Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' |
    Select-Object DeviceID, @{n = 'SizeGB'; e = {[math]::Round($_.Size / 1GB, 1)}}, @{n = 'FreeGB'; e = {[math]::Round($_.FreeSpace / 1GB, 1)}}
$pagefile = Get-CimInstance Win32_PageFileUsage | Select-Object Name, AllocatedBaseSize, CurrentUsage, PeakUsage
$usb = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
    Where-Object { $_.Class -in 'USB', 'AudioEndpoint', 'MEDIA', 'Camera', 'Image' } |
    Select-Object Class, Status, FriendlyName, InstanceId
$suspend = powercfg /query SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 2>&1
Save-Text 'pc_facts.txt' @(
    ($facts.GetEnumerator() | ForEach-Object { '{0}: {1}' -f $_.Key, $_.Value }),
    '', 'DISKS', ($disks | Format-Table -AutoSize),
    'PAGE FILE (MB)', ($pagefile | Format-Table -AutoSize),
    'USB SELECTIVE SUSPEND (0x0 = disabled, 0x1 = enabled)', $suspend,
    '', 'USB / AUDIO / CAMERA DEVICES', ($usb | Format-Table -AutoSize)
)

# 5. Installed Python packages of this app copy (duplicate OpenCV builds can crash natively).
$appRoot = Split-Path $PSScriptRoot -Parent
foreach ($candidate in "$appRoot\.venv\Scripts\python.exe", "$appRoot\runtime\python.exe") {
    if (Test-Path -LiteralPath $candidate) {
        Save-Text 'python_packages.txt' @("Interpreter: $candidate", (& $candidate -m pip list 2>&1))
        break
    }
}

# 6. The crashed take: reports, manifests, file listing, and timing-file tails only.
if (-not $TakeFolder) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = 'Select the recording folder of the take that crashed (Cancel to skip)'
        if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { $TakeFolder = $dialog.SelectedPath }
    } catch {
        Write-Host 'No folder picker available; skipping take files.'
    }
}
if ($TakeFolder -and (Test-Path -LiteralPath $TakeFolder)) {
    $take = (Resolve-Path -LiteralPath $TakeFolder).Path
    $out = Join-Path $Destination 'take'
    New-Item -ItemType Directory -Force -Path $out | Out-Null
    $all = Get-ChildItem -LiteralPath $take -Recurse -Force -File -ErrorAction SilentlyContinue
    $all | Select-Object @{n = 'File'; e = {$_.FullName.Substring($take.Length).TrimStart('\')}}, Length, LastWriteTime |
        Export-Csv -Path (Join-Path $out 'file_listing.csv') -NoTypeInformation -Encoding utf8
    foreach ($file in $all) {
        $relative = $file.FullName.Substring($take.Length).TrimStart('\')
        $target = Join-Path $out $relative
        if ($file.Extension -in '.json', '.jsonl' -and $file.Length -le 20MB) {
            New-Item -ItemType Directory -Force -Path (Split-Path $target -Parent) | Out-Null
            Copy-Item -LiteralPath $file.FullName -Destination $target
        } elseif ($file.Extension -eq '.jsonl') {
            Save-Tail $file.FullName $target 5000
        } elseif ($file.Name -in 'audio_blocks.csv', 'audio_timing.csv') {
            Save-Tail $file.FullName $target 2000
        } elseif ($file.Name -like 'flir_log_*.csv' -or $file.Name -eq 'seek_log.csv') {
            Save-Tail $file.FullName $target 200
        }
    }
}

$zip = "$Destination.zip"
Compress-Archive -Path (Join-Path $Destination '*') -DestinationPath $zip -Force
Write-Host ''
Write-Host "Done. Send this file: $zip"
