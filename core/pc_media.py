"""Explicit, owner-requested media jobs. No device access at import time."""
import base64
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import uuid

import adapters

CAPTURE = frozenset(('camera_photo', 'camera_video', 'screen_photo', 'screen_video'))
_LIMIT = 10_000_000
_SIZE = 'scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1'
# The task runs only in the logged-in desktop session. It has no trigger and
# writes a completion marker only after the encoder exits and closes the file.
_DESKTOP = r"""
$ErrorActionPreference = 'Stop'
$status = 'encoder-error'
try {
    $Host.UI.RawUI.WindowTitle = 'Taemong - @OP@'
    Write-Host 'Taemong - @OP@ requested. Capture starts in 3 seconds. Close to cancel.'
    Start-Sleep -Seconds 3
    $status = 'ffmpeg-missing'
    $ff = (Get-Command ffmpeg.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (!$ff) {
        $pattern = Join-Path $env:LOCALAPPDATA 'Taemong\media-ffmpeg-0.6.0\imageio_ffmpeg\binaries\ffmpeg*.exe'
        $ff = (Get-ChildItem -Path $pattern | Select-Object -First 1).FullName
        if (!$ff) { throw 'ffmpeg-missing' }
    }
    $status = 'device-error'
    $src = @('-f','gdigrab','-framerate','20','-i','desktop')
    if ('@OP@' -like 'camera_*') {
        # DirectShow prints its device list on stderr and exits non-zero.
        $ErrorActionPreference = 'Continue'
        $devices = & $ff -hide_banner -list_devices true -f dshow -i dummy 2>&1
        $ErrorActionPreference = 'Stop'
        $name = $null
        foreach ($line in $devices) {
            if ("$line" -match '"([^"]+)"\s+\(video\)') { $name = $Matches[1]; break }
        }
        if (!$name) { throw 'no-camera' }
        $src = @('-f','dshow','-i',("video=" + $name))
    }
    $dst = @('-frames:v','1','-q:v','3')
    if ('@OP@' -like '*_video') {
        $dst = @('-t','@SECONDS@','-vf','@SIZE@','-r','20','-pix_fmt','yuv420p','-c:v','libx264',
                 '-preset','veryfast','-b:v','1000k','-maxrate','1100k','-bufsize','1500k','-movflags','+faststart')
    }
    $ErrorActionPreference = 'Continue'
    & $ff -nostdin -loglevel error @src -an @dst -n $file
    if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $file)) { $status = 'ok' }
} finally {
    [IO.File]::WriteAllText($marker,$status)
}
"""
_CONTROLLER = r"""
$ErrorActionPreference = 'Stop'
$name = 'Taemong-@ID@'
$file = Join-Path $env:TEMP ($name + '.@EXT@')
$marker = $file + '.done'
$file64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($file))
$script = ('$file = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String(''{0}'')); $marker = $file + ''.done'';' -f $file64) + [Environment]::NewLine + @'
@DESKTOP@
'@
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
$action = New-ScheduledTaskAction -Execute "$PSHOME\powershell.exe" -Argument ("-NoProfile -EncodedCommand " + $encoded)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds @TIMEOUT@)
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings | Out-Null
try {
    Start-ScheduledTask -TaskName $name
    $until = [DateTime]::UtcNow.AddSeconds(@TIMEOUT@)
    while (!(Test-Path -LiteralPath $marker)) {
        if ([DateTime]::UtcNow -gt $until) { throw 'desktop-timeout' }
        Start-Sleep -Milliseconds 250
    }
    $status = [IO.File]::ReadAllText($marker)
    if ($status -ne 'ok') { throw $status }
    if ((Get-Item -LiteralPath $file).Length -gt 10000000) { throw 'too-large' }
    $bytes = [IO.File]::ReadAllBytes($file)
    $hash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($bytes)).Replace('-','').ToLowerInvariant()
    [Console]::Write($hash + ':' + [Convert]::ToBase64String($bytes))
} finally {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $file,$marker -ErrorAction SilentlyContinue
}
"""


def _capture(op, host, seconds, suffix):
    script = (_CONTROLLER.replace('@DESKTOP@', _DESKTOP).replace('@OP@', op)
              .replace('@ID@', uuid.uuid4().hex).replace('@EXT@', suffix[1:])
              .replace('@SECONDS@', str(seconds)).replace('@TIMEOUT@', str(seconds + 35))
              .replace('@SIZE@', _SIZE))
    bootstrap = "try { & ([scriptblock]::Create([Console]::In.ReadToEnd())) } catch { [Console]::Error.Write($_.Exception.Message); exit 1 }"
    cmd = 'powershell.exe -NoProfile -NonInteractive -EncodedCommand ' + base64.b64encode(bootstrap.encode('utf-16le')).decode()
    result = subprocess.run(adapters.ssh_argv(host) + [cmd], input=script.encode('ascii'),
                            capture_output=True, timeout=seconds+65)
    if result.returncode:
        reason = next((error for error in ('ffmpeg-missing', 'device-error', 'desktop-timeout', 'too-large')
                       if error.encode() in result.stderr), 'ssh-or-desktop-error')
        raise RuntimeError(reason)
    digest, _, payload = result.stdout.strip().partition(b':')
    data = base64.b64decode(payload, validate=True)
    if not data or hashlib.sha256(data).hexdigest().encode() != digest:
        raise ValueError('incomplete capture')
    return data


def _slideshow(root, seconds, selected):
    if selected is not None:
        if not isinstance(selected, list) or any(not isinstance(n, str) or Path(n).name != n
                or n.startswith('.') or '\\' in n or Path(n).suffix.lower() not in ('.png','.jpg','.jpeg','.webp')
                for n in selected):
            raise ValueError('invalid image selection')
        images = [root / n for n in selected]
    else:
        images = sorted(p for p in root.iterdir() if not p.name.startswith('.')
                    and p.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'))
    if not 1 <= len(images) <= 30:
        raise ValueError('expected 1-30 workspace images')
    common = ['ffmpeg', '-nostdin', '-v', 'error', '-n']
    with tempfile.TemporaryDirectory(dir=root) as td:
        folder = Path(td)
        lines = []
        for index, path in enumerate(images):
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError('unsafe input')
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= _LIMIT:
                    raise ValueError('unsafe input')
                raw = source.read(_LIMIT + 1)
                if len(raw) != info.st_size:
                    raise ValueError('image changed during read')
            decoder = {'.png':'png', '.jpg':'mjpeg', '.jpeg':'mjpeg', '.webp':'webp'}[path.suffix.lower()]
            name = f'{index}.png'
            subprocess.run(common + ['-f','image2pipe','-c:v',decoder,'-i','pipe:0','-vf',_SIZE,
                                     '-frames:v','1',name], input=raw, cwd=folder,
                           capture_output=True, check=True, timeout=12)
            lines.extend([f"file '{name}'", f'duration {seconds/len(images):.8f}'])
        lines.append(f"file '{name}'")
        (folder/'frames.txt').write_text('\n'.join(lines)+'\n')
        subprocess.run(common + ['-f','concat','-safe','1','-i','frames.txt','-t',str(seconds),
                                 '-vf','fps=24','-c:v','libx264','-preset','veryfast','-pix_fmt','yuv420p',
                                 '-movflags','+faststart','clip.mp4'], cwd=folder, capture_output=True,
                       check=True, timeout=90)
        return (folder/'clip.mp4').read_bytes()


def create(op, host, workspace, seconds=5, images=None):
    """Capture on Windows or render a silent MP4 from workspace images in name order."""
    if op not in CAPTURE | {'make_video'} or type(seconds) is not int or not 1 <= seconds <= 60:
        raise ValueError('invalid media operation or duration')
    root = Path(workspace).resolve(strict=True)
    suffix = '.jpg' if op.endswith('_photo') else '.mp4'
    data = _slideshow(root, seconds, images) if op == 'make_video' else _capture(op, host, seconds, suffix)
    if len(data) > _LIMIT:
        raise ValueError('media exceeds 10 MB')
    if suffix == '.jpg' and not (data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9')):
        raise ValueError('invalid JPEG')
    if suffix == '.mp4' and data[4:8] != b'ftyp':
        raise ValueError('invalid MP4')
    path = root / f'{op}-{uuid.uuid4().hex}{suffix}'
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
        f.write(data)
    return path
