<#
.SYNOPSIS
  Compress every video in this folder for long-term archiving.

.DESCRIPTION
  Drop videos into the folder that contains this script, then run it
  (double-click Run_CPU_Smallest.cmd or Run_GPU_Fast.cmd).
  Results go to the "Compressed" subfolder. Originals are never changed or deleted.
  Files that already have an output are skipped, so it is safe to run again.

  Output: MP4, 10-bit, same resolution / frame rate / color tags as the source,
  creation time kept, keyframe every ~2 s (smooth seeking in editors).
  Quality targets ~VMAF 98 (visually indistinguishable), calibrated on test clips:
      Codec  Encoder  Quality       Notes
      hevc   cpu      x265 CRF 26   smallest H.265, slow
      hevc   gpu      NVENC CQ 29   10x+ faster, ~0-15% larger
      av1    cpu      SVT CRF 38    ~15% smaller than H.265, needs newer devices
      av1    gpu      NVENC CQ 35
  4:2:2 sources (e.g. Fujifilm) get 1 step higher quality.
  Audio: AAC/MP3/AC3/EAC3/ALAC/Opus copied as-is; PCM or other -> AAC 320k.

.EXAMPLE
  .\Compress-Videos.ps1                          # H.265, CPU
.EXAMPLE
  .\Compress-Videos.ps1 -Encoder gpu             # H.265, NVIDIA GPU
.EXAMPLE
  .\Compress-Videos.ps1 -Codec av1 -TestSeconds 20
#>
param(
    [ValidateSet('hevc', 'av1')]
    [string]$Codec = 'hevc',
    [ValidateSet('cpu', 'gpu')]
    [string]$Encoder = 'cpu',
    [int]$QualityOffset = 0,    # + = smaller files / lower quality, - = bigger / higher quality
    [int]$TestSeconds = 0,      # >0: only encode the first N seconds of each file
    [string]$InputDir = $PSScriptRoot,
    [string]$OutputFolderName = 'Compressed',
    [switch]$Overwrite
)

$ErrorActionPreference = 'Stop'
foreach ($tool in 'ffmpeg', 'ffprobe') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool was not found. Install FFmpeg and add its bin folder to PATH."
    }
}

$outDir = Join-Path $InputDir $OutputFolderName
New-Item -ItemType Directory -Force -Path $outDir | Out-Null

$videoExts = '.mp4', '.mov', '.mkv', '.m4v', '.avi', '.mts', '.m2ts', '.mxf', '.wmv', '.webm'
$files = @(Get-ChildItem -LiteralPath $InputDir -File |
    Where-Object { $videoExts -contains $_.Extension.ToLower() } | Sort-Object Name)

$logFile = Join-Path $outDir ('log_{0:yyyyMMdd_HHmmss}.txt' -f (Get-Date))
function Write-Log([string]$msg, [string]$color = 'Gray') {
    Write-Host $msg -ForegroundColor $color
    Add-Content -LiteralPath $logFile -Value $msg -Encoding UTF8
}

Write-Log "Folder : $InputDir"
Write-Log "Output : $outDir"
Write-Log ("Mode   : {0} / {1}   QualityOffset {2}   TestSeconds {3}" -f $Codec.ToUpper(), $Encoder.ToUpper(), $QualityOffset, $TestSeconds)
Write-Log ("Videos : {0}`n" -f $files.Count)
if ($files.Count -eq 0) { Write-Log 'No video files found. Put videos in this folder and run again.' 'Yellow'; return }

$copyAudio = 'aac', 'mp3', 'ac3', 'eac3', 'alac', 'opus'
$totalIn = 0L; $totalOut = 0L; $done = 0; $skipped = 0; $failed = @()
$runTimer = [Diagnostics.Stopwatch]::StartNew()

for ($i = 0; $i -lt $files.Count; $i++) {
    $f = $files[$i]
    $suffix = if ($TestSeconds -gt 0) { "_test${TestSeconds}s" } else { '' }
    $outPath = Join-Path $outDir ($f.BaseName + $suffix + '.mp4')
    $tmpPath = Join-Path $outDir ($f.BaseName + $suffix + '.partial.mp4')
    Write-Log ('[{0}/{1}] {2}  ({3:N0} MB)' -f ($i + 1), $files.Count, $f.Name, ($f.Length / 1MB)) 'Cyan'

    if ((Test-Path -LiteralPath $outPath) -and -not $Overwrite) {
        Write-Log '  Already done, skipped.' 'DarkGray'; $skipped++; continue
    }

    # ---- Read the header only ----
    $probe = ffprobe -v error -show_entries 'stream=codec_type,codec_name,pix_fmt,avg_frame_rate,color_range,color_primaries,color_transfer,color_space:format=duration' -of json -- $f.FullName | ConvertFrom-Json
    $v = $probe.streams | Where-Object codec_type -eq 'video' | Select-Object -First 1
    $a = $probe.streams | Where-Object codec_type -eq 'audio' | Select-Object -First 1
    if (-not $v) { Write-Log '  No video stream, skipped.' 'Yellow'; $skipped++; continue }
    $srcDur = [double]$probe.format.duration

    $fps = 30.0
    if ($v.avg_frame_rate -match '^(\d+)/(\d+)$' -and [double]$Matches[2] -gt 0) { $fps = [double]$Matches[1] / [double]$Matches[2] }
    $gop = [math]::Max(1, [int][math]::Round($fps * 2))           # keyframe every ~2 s
    $bonus = if ($v.pix_fmt -match '422|444') { -1 } else { 0 }   # a bit more quality for 4:2:2 sources

    # ---- Video encoder ----
    $nvencCommon = @('-preset', 'p7', '-tune', 'hq', '-rc', 'vbr', '-b:v', '0', '-maxrate', '400M',
                     '-bufsize', '800M', '-multipass', 'fullres', '-rc-lookahead', '32', '-pix_fmt', 'p010le')
    switch ("$Codec-$Encoder") {
        'hevc-cpu' { $q = 26 + $bonus + $QualityOffset
            $vArgs = '-c:v', 'libx265', '-preset', 'slow', '-crf', $q, '-pix_fmt', 'yuv420p10le',
                     '-x265-params', "keyint=${gop}:log-level=error", '-tag:v', 'hvc1'; $qDesc = "x265 CRF $q" }
        'hevc-gpu' { $q = 29 + $bonus + $QualityOffset
            $vArgs = @('-c:v', 'hevc_nvenc', '-cq', $q, '-profile:v', 'main10', '-g', $gop) + $nvencCommon + @('-tag:v', 'hvc1'); $qDesc = "NVENC HEVC CQ $q" }
        'av1-cpu'  { $q = 38 + $bonus * 2 + $QualityOffset
            $vArgs = '-c:v', 'libsvtav1', '-preset', '5', '-crf', $q, '-pix_fmt', 'yuv420p10le', '-g', $gop,
                     '-svtav1-params', 'tune=0'; $qDesc = "SVT-AV1 CRF $q" }
        'av1-gpu'  { $q = 35 + $bonus + $QualityOffset
            $vArgs = @('-c:v', 'av1_nvenc', '-cq', $q, '-g', $gop) + $nvencCommon; $qDesc = "NVENC AV1 CQ $q" }
    }

    # Keep the source color description
    $colorArgs = @()
    if ($v.color_range -in 'pc', 'tv') { $colorArgs += '-color_range', $v.color_range }
    if ($v.color_primaries -and $v.color_primaries -ne 'unknown') { $colorArgs += '-color_primaries', $v.color_primaries }
    if ($v.color_transfer -and $v.color_transfer -ne 'unknown') { $colorArgs += '-color_trc', $v.color_transfer }
    if ($v.color_space -and $v.color_space -ne 'unknown') { $colorArgs += '-colorspace', $v.color_space }

    # ---- Audio ----
    $aArgs = @(); $aDesc = 'none'
    if ($a) {
        if ($copyAudio -contains $a.codec_name) { $aArgs = '-c:a', 'copy'; $aDesc = "$($a.codec_name) (copied)" }
        else { $aArgs = '-c:a', 'aac', '-b:a', '320k'; $aDesc = "$($a.codec_name) -> AAC 320k" }
    }
    Write-Log "  Source $($v.codec_name) $($v.pix_fmt) $([math]::Round($fps,2))fps  ->  $qDesc, audio $aDesc"

    $ffArgs = @('-hide_banner', '-loglevel', 'error', '-stats', '-y', '-i', $f.FullName)
    if ($TestSeconds -gt 0) { $ffArgs += '-t', $TestSeconds }
    $ffArgs += @('-map', '0:v:0', '-map', '0:a?') + $vArgs + $colorArgs + $aArgs
    $ffArgs += '-map_metadata', '0', '-movflags', '+faststart+use_metadata_tags', $tmpPath

    $timer = [Diagnostics.Stopwatch]::StartNew()
    $success = $false
    try {
        & ffmpeg @ffArgs
        $success = ($LASTEXITCODE -eq 0) -and (Test-Path -LiteralPath $tmpPath)
    } finally {
        # Also runs on Ctrl+C: never leave a half-written file behind
        if (-not $success -and (Test-Path -LiteralPath $tmpPath)) { Remove-Item -LiteralPath $tmpPath -Force }
    }
    $timer.Stop()
    if (-not $success) { Write-Log "  FAILED (ffmpeg exit code $LASTEXITCODE)" 'Red'; $failed += $f.Name; continue }

    Move-Item -LiteralPath $tmpPath -Destination $outPath -Force
    $outItem = Get-Item -LiteralPath $outPath
    $outItem.CreationTime = $f.CreationTime
    $outItem.LastWriteTime = $f.LastWriteTime

    # Sanity check: duration should match the source
    $expect = if ($TestSeconds -gt 0) { [math]::Min($TestSeconds, $srcDur) } else { $srcDur }
    $outDur = [double](ffprobe -v error -show_entries format=duration -of csv=p=0 -- $outPath)
    if ([math]::Abs($outDur - $expect) -gt 1.5) {
        Write-Log ("  WARNING: duration {0:N1}s, expected {1:N1}s. Check this file." -f $outDur, $expect) 'Yellow'
    }

    $inSize = $f.Length
    if ($TestSeconds -gt 0 -and $srcDur -gt $TestSeconds) { $inSize = [long]($f.Length * $TestSeconds / $srcDur) }
    $totalIn += $inSize; $totalOut += $outItem.Length; $done++
    Write-Log ('  Done in {0:hh\:mm\:ss}: {1:N1} MB -> {2:N1} MB ({3:P0}{4})' -f $timer.Elapsed, ($inSize / 1MB),
        ($outItem.Length / 1MB), ($outItem.Length / [double]$inSize), $(if ($TestSeconds -gt 0) { ' of the same segment' } else { '' })) 'Green'
}

$runTimer.Stop()
Write-Log ''
Write-Log ('Finished in {0:hh\:mm\:ss}: {1} done, {2} skipped, {3} failed' -f $runTimer.Elapsed, $done, $skipped, $failed.Count) 'Cyan'
if ($totalIn -gt 0) {
    Write-Log ('Size: {0:N2} GB -> {1:N2} GB ({2:P0})' -f ($totalIn / 1GB), ($totalOut / 1GB), ($totalOut / [double]$totalIn)) 'Cyan'
}
if ($failed.Count) { Write-Log ('Failed: ' + ($failed -join ', ')) 'Red' }
Write-Log 'Originals were not changed. Check the results before deleting anything.'
