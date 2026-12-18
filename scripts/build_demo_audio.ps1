#requires -Version 7.0
# Run with pwsh on Windows with local Russian/English speech voices and FFmpeg.
# The transcript is the script. Cue offsets come from the PCM sample counts
# before encoding the whole lecture as one gapless MP3.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$assets = Join-Path $PSScriptRoot '../app/web/assets'
$manifest = Join-Path $assets 'demo-lectures.json'
$source = Get-Content -LiteralPath $manifest -Encoding utf8 -Raw
$sampleRate = 22050
$format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new($sampleRate, 16, 1)
$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
$offsets = [System.Collections.Generic.Queue[string]]::new()

try {
    foreach ($lecture in ($source | ConvertFrom-Json)) {
        $name = if ($lecture.slug -eq 'english') { 'Microsoft Zira Desktop' }
                else { 'Microsoft Irina Desktop' }
        $voice.SelectVoice($name)
        $voice.Rate = -1
        $pcm = [System.IO.MemoryStream]::new()
        $starts = foreach ($line in $lecture.transcript) {
            ($pcm.Length / (2 * $sampleRate)).ToString('0.###', [cultureinfo]::InvariantCulture)
            $voice.SetOutputToAudioStream($pcm, $format)
            $voice.Speak($line.Replace('casa', 'ка́за'))
            $voice.SetOutputToNull()
        }
        $offsets.Enqueue('"starts": [' + ($starts -join ', ') + ']')

        $output = Join-Path $assets "demo-$($lecture.slug).mp3"
        $encoder = [System.Diagnostics.ProcessStartInfo]::new('ffmpeg')
        $encoder.UseShellExecute = $false
        $encoder.CreateNoWindow = $true
        $encoder.RedirectStandardInput = $true
        $encoder.Arguments = "-loglevel error -f s16le -ar $sampleRate -ac 1 -i pipe:0 " +
                             "-codec:a libmp3lame -b:a 64k -y `"$output`""
        $process = [System.Diagnostics.Process]::Start($encoder)
        $pcm.WriteTo($process.StandardInput.BaseStream)
        $process.StandardInput.Close()
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw "Cannot encode $output" }
        $process.Dispose()
        $pcm.Dispose()
    }
} finally {
    $voice.Dispose()
}

# Keep the hand-written layout of the other fields intact.
$result = $source -replace '"starts": \[[^\]]*\]', { $offsets.Dequeue() }
if ($offsets.Count) { throw 'Missing starts field in the manifest' }
Set-Content -LiteralPath $manifest -Value $result -Encoding utf8 -NoNewline
