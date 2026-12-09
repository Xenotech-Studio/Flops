function Get-FlopsResponse([Uri]$Uri, [Diagnostics.Stopwatch]$Clock, [int]$Seconds,
                           [long]$Start = -1, [long]$End = -1, [string]$ETag = '') {
  for ($Redirect = 0; $Redirect -lt 6; $Redirect++) {
    if ($Uri.Scheme -ne 'https') { throw 'Flops requires an HTTPS download URL.' }
    $Remaining = [int]($Seconds * 1000 - $Clock.ElapsedMilliseconds)
    if ($Remaining -le 0) { throw [Net.WebException]::new('Flops download timed out', [Net.WebExceptionStatus]::Timeout) }
    $Request = [Net.WebRequest]::CreateHttp($Uri)
    $Request.AllowAutoRedirect = $false
    $Request.Timeout = [Math]::Min(5000, $Remaining)
    $Request.ReadWriteTimeout = [Math]::Min(30000, $Remaining)
    if ($Start -ge 0) {
      $Request.AddRange($Start, $End)
      if ($ETag) { $Request.Headers['If-Match'] = $ETag }
    }
    $Response = $Request.GetResponse()
    if ([int]$Response.StatusCode -notin @(301, 302, 303, 307, 308)) { return $Response }
    try { $Uri = [Uri]::new($Uri, $Response.Headers['Location']) }
    finally { $Response.Dispose() }
  }
  throw 'Too many Flops download redirects.'
}

function Copy-FlopsResponse($Response, [IO.Stream]$Output, [long]$Length,
                            [Diagnostics.Stopwatch]$Clock, [int]$Seconds) {
  $Stream = $Response.GetResponseStream()
  $Buffer = New-Object byte[] 65536
  $Start = $Output.Position
  while ($true) {
    try { $Read = $Stream.Read($Buffer, 0, $Buffer.Length) } catch {
      throw [Net.WebException]::new('Flops download interrupted', $_.Exception, [Net.WebExceptionStatus]::ReceiveFailure, $null)
    }
    if ($Read -eq 0) { break }
    if ($Clock.Elapsed.TotalSeconds -ge $Seconds) {
      throw [Net.WebException]::new('Flops download timed out', [Net.WebExceptionStatus]::Timeout)
    }
    if ($Length -ge 0 -and $Output.Position - $Start + $Read -gt $Length) {
      throw 'Flops download exceeded the advertised length.'
    }
    $Output.Write($Buffer, 0, $Read)
  }
  if ($Length -ge 0 -and $Output.Position - $Start -ne $Length) {
    throw [Net.WebException]::new('Incomplete Flops download', [Net.WebExceptionStatus]::ReceiveFailure)
  }
}

function Get-FlopsRelayArchive([Uri]$Uri, [string]$File, [Diagnostics.Stopwatch]$Clock, [int]$Seconds) {
  # Limit the time any single relay response must stay open. Resume partial ranges
  # only against the same strongly identified object, within the relay time budget.
  $Total = [long]::MaxValue
  $ETag = ''
  $Failures = 0
  $Output = [IO.File]::Create($File)
  try {
    while ($Output.Position -lt $Total) {
      $Start = $Output.Position
      $End = $Start + [Math]::Min([long](8MB), $Total - $Start) - 1
      try {
        $Response = Get-FlopsResponse $Uri $Clock $Seconds $Start $End $ETag
        try {
          $Tag = $Response.Headers['ETag']
          $Range = [regex]::Match([string]$Response.Headers['Content-Range'], '^bytes ([0-9]+)-([0-9]+)/([0-9]+)$')
          if ([int]$Response.StatusCode -ne 206 -or -not $Range.Success -or $Tag -cnotmatch '^"[^"]+"$') {
            throw 'Flops relay did not return a verifiable archive range.'
          }
          $First = [long]$Range.Groups[1].Value
          $Last = [long]$Range.Groups[2].Value
          $Size = [long]$Range.Groups[3].Value
          $Count = $Last - $First + 1
          if ($First -ne $Start -or $Last -lt $First -or $Last -ne [Math]::Min($End, $Size - 1) -or
              $Response.ContentLength -ne $Count -or ($ETag -and ($Tag -cne $ETag -or $Size -ne $Total))) {
            throw 'Flops relay returned an inconsistent archive range.'
          }
          $ETag = $Tag
          $Total = $Size
          Copy-FlopsResponse $Response $Output $Count $Clock $Seconds
        } finally { $Response.Dispose() }
        $Failures = 0
      } catch {
        if (-not (Test-FlopsTransportFailure $_.Exception) -or
            $Clock.Elapsed.TotalSeconds -ge $Seconds -or (++$Failures) -gt 3) { throw }
        Write-Warning 'Flops relay interrupted, retrying the archive download.'
      }
    }
  } finally { $Output.Dispose() }
}

function Get-FlopsFile([string]$Path, [string]$File, [int]$Seconds) {
  $Clock = [Diagnostics.Stopwatch]::StartNew()
  try {
    $Response = Get-FlopsResponse ([Uri]($ApiBase + $Path)) $Clock $Seconds
    try {
      if ([int]$Response.StatusCode -ne 200) { throw "Unexpected HTTP status $($Response.StatusCode)" }
      $Output = [IO.File]::Create($File)
      try { Copy-FlopsResponse $Response $Output $Response.ContentLength $Clock $Seconds }
      finally { $Output.Dispose() }
    } finally { $Response.Dispose() }
  } catch {
    if (-not $RelayBase -or -not (Test-FlopsTransportFailure $_.Exception)) { throw }
    Write-Warning "Flops download interrupted, trying $RelayBase"
    $Clock.Restart()
    $Uri = [Uri]($RelayBase + $Path)
    if ($Path.StartsWith('/api/cli/download/', [StringComparison]::Ordinal)) {
      Get-FlopsRelayArchive $Uri $File $Clock $Seconds
      return
    }
    $Response = Get-FlopsResponse $Uri $Clock $Seconds
    try {
      if ([int]$Response.StatusCode -ne 200) { throw "Unexpected HTTP status $($Response.StatusCode)" }
      $Output = [IO.File]::Create($File)
      try { Copy-FlopsResponse $Response $Output $Response.ContentLength $Clock $Seconds }
      finally { $Output.Dispose() }
    } finally { $Response.Dispose() }
  }
}
