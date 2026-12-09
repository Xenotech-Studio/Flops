function Get-FlopsFile([string]$Path, [string]$File, [int]$Seconds) {
  $Uri = [Uri]($ApiBase + $Path)
  $OnRelay = $false
  $Clock = [Diagnostics.Stopwatch]::StartNew()
  while ($true) {
    try {
      for ($Redirect = 0; $Redirect -lt 6; $Redirect++) {
        if ($Uri.Scheme -ne 'https') { throw 'Flops requires an HTTPS download URL.' }
        $Remaining = [int]($Seconds * 1000 - $Clock.ElapsedMilliseconds)
        if ($Remaining -le 0) { throw [Net.WebException]::new('Flops download timed out', [Net.WebExceptionStatus]::Timeout) }
        $Request = [Net.WebRequest]::CreateHttp($Uri)
        $Request.AllowAutoRedirect = $false
        $Request.Timeout = [Math]::Min(5000, $Remaining)
        $Request.ReadWriteTimeout = [Math]::Min(30000, $Remaining)
        $Response = $Request.GetResponse()
        try {
          if ([int]$Response.StatusCode -in @(301, 302, 303, 307, 308)) {
            $Uri = [Uri]::new($Uri, $Response.Headers['Location'])
            continue
          }
          if ([int]$Response.StatusCode -ne 200) { throw "Unexpected HTTP status $($Response.StatusCode)" }
          $Output = [IO.File]::Create($File)
          try {
            $Stream = $Response.GetResponseStream()
            $Buffer = New-Object byte[] 65536
            while ($true) {
              try { $Read = $Stream.Read($Buffer, 0, $Buffer.Length) } catch {
                throw [Net.WebException]::new('Flops download interrupted', $_.Exception, [Net.WebExceptionStatus]::ReceiveFailure, $null)
              }
              if ($Read -eq 0) { break }
              if ($Clock.Elapsed.TotalSeconds -ge $Seconds) {
                throw [Net.WebException]::new('Flops download timed out', [Net.WebExceptionStatus]::Timeout)
              }
              $Output.Write($Buffer, 0, $Read)
            }
            if ($Response.ContentLength -ge 0 -and $Output.Length -ne $Response.ContentLength) {
              throw [Net.WebException]::new('Incomplete Flops download', [Net.WebExceptionStatus]::ReceiveFailure)
            }
          } finally { $Output.Dispose() }
          return
        } finally { $Response.Dispose() }
      }
      throw 'Too many Flops download redirects.'
    } catch {
      if ($OnRelay -or -not $RelayBase -or -not (Test-FlopsTransportFailure $_.Exception)) { throw }
      Write-Warning "Flops download interrupted, trying $RelayBase"
      $Uri = [Uri]($RelayBase + $Path)
      $OnRelay = $true
      $Clock.Restart()
    }
  }
}
