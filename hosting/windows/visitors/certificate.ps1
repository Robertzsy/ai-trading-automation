# Dot-sourced by the trusted provisioner. Ephemeral CNG key, no certificate store.
param([string]$HostName, [string]$OutputPrefix)
$ErrorActionPreference = 'Stop'
function New-VisitCertificate([string]$DnsName, [string]$Prefix) {
    $parameters = [Security.Cryptography.CngKeyCreationParameters]::new()
    $parameters.ExportPolicy = [Security.Cryptography.CngExportPolicies]::AllowPlaintextExport
    # Windows PowerShell converts $null to an empty *named* CNG key.
    $key = [Security.Cryptography.CngKey]::Create([Security.Cryptography.CngAlgorithm]::ECDsaP256, [System.Management.Automation.Language.NullString]::Value, $parameters)
    $ecdsa = [Security.Cryptography.ECDsaCng]::new($key)
    try {
        $req = [Security.Cryptography.X509Certificates.CertificateRequest]::new("CN=$DnsName", $ecdsa, [Security.Cryptography.HashAlgorithmName]::SHA256)
        $san = [Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
        $san.AddDnsName($DnsName)
        $san.AddIpAddress([Net.IPAddress]::Loopback)
        $req.CertificateExtensions.Add($san.Build())
        $cert = $req.CreateSelfSigned([DateTimeOffset]::UtcNow.AddMinutes(-2), [DateTimeOffset]::UtcNow.AddHours(2))
        try {
            $pub = [Convert]::ToBase64String($cert.RawData, [Base64FormattingOptions]::InsertLineBreaks)
            $priv = [Convert]::ToBase64String($key.Export([Security.Cryptography.CngKeyBlobFormat]::Pkcs8PrivateBlob), [Base64FormattingOptions]::InsertLineBreaks)
            [IO.File]::WriteAllText("$Prefix.pem", "-----BEGIN CERTIFICATE-----{NL}$pub{NL}-----END CERTIFICATE-----{NL}".Replace('{NL}', [Environment]::NewLine), [Text.Encoding]::ASCII)
            [IO.File]::WriteAllText("$Prefix.key", "-----BEGIN PRIVATE KEY-----{NL}$priv{NL}-----END PRIVATE KEY-----{NL}".Replace('{NL}', [Environment]::NewLine), [Text.Encoding]::ASCII)
        } finally { $cert.Dispose() }
    } finally { $ecdsa.Dispose(); $key.Dispose() }
}
if ($MyInvocation.InvocationName -ne '.') { New-VisitCertificate $HostName $OutputPrefix }
