# The mock estate (climb/mockestate.py) on the lab's SQLPROD instance: databases, the database project and seed
# data, the packages built with the SSIS object model, deployed to the catalog folder MOCK and run in load order.
# lab.py mock uploads the estate ($Lab.mock_key) and downloads the answer key ($Lab.answer_key) afterwards.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$mock = 'C:\lab\mock'
$python = 'C:\lab\tools\venv\Scripts\python.exe'

Remove-Item -Recurse -Force $mock -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $mock | Out-Null
$zip = "$mock\mock-estate.zip"
Read-S3Object -BucketName $Lab.bucket -Key $Lab.mock_key -File $zip -Region $Lab.region | Out-Null
Expand-Archive -Path $zip -DestinationPath $mock -Force

# The price feed the Execute Process task runs: the file is the "API", the script writes it where the package
# reads it, with Windows line ends.
Move-Item "$mock\files\prices.csv" "$mock\files\prices.source.csv"
@'
import argparse, pathlib
a = argparse.ArgumentParser(); a.add_argument("--out", required=True)
out = pathlib.Path(a.parse_args().out)
lines = (out.parent / "prices.source.csv").read_text(encoding="utf-8").splitlines()
out.write_text("\r\n".join(lines) + "\r\n", encoding="cp1252", newline="")
print(f"fetched {len(lines) - 1} prices")
'@ | Set-Content -Encoding ascii "$mock\files\fetch_prices.py"

& $python "$mock\mock_run.py" setup
if ($LASTEXITCODE -ne 0) { throw "setup failed" }

$gac = 'C:\Windows\Microsoft.NET\assembly'
$dlls = foreach ($a in 'Microsoft.SqlServer.ManagedDTS', 'Microsoft.SqlServer.DTSPipelineWrap', 'Microsoft.SqlServer.DTSRuntimeWrap',
                     'Microsoft.SqlServer.SQLTask') {
    (Get-ChildItem $gac -Recurse -Filter "$a.dll" | Where-Object FullName -like '*15.0.0.0*' | Select-Object -First 1).FullName
}
$dlls += 'System.Web.Extensions', 'System.Data'
Add-Type -ReferencedAssemblies $dlls -Path "$mock\mock_build.cs"
Write-Output ([MockBuild]::Build("$mock\spec.json", "$mock\ispac"))

& $python "$mock\mock_run.py" run
if ($LASTEXITCODE -ne 0) { throw "run failed" }
Write-S3Object -BucketName $Lab.bucket -Key $Lab.answer_key -File "$mock\answer.json" -Region $Lab.region | Out-Null
# The packages as the SSIS object model saved them: lineage ids, paths, column mappings, for migrate-dbt to read
Compress-Archive -Path "$mock\ispac\*.ispac" -DestinationPath "$mock\ispac.zip" -Force
Write-S3Object -BucketName $Lab.bucket -Key $Lab.ispac_key -File "$mock\ispac.zip" -Region $Lab.region | Out-Null

# The same estate read back from the catalog: the XML SSIS itself saved, not the files climb/ renders.
& 'C:\lab\tools\venv\Scripts\ssisbliss.exe' migrate-layers --server localhost,14331 --trust-server-certificate `
    --folder MOCK --sql "$mock\sql" | Set-Content -Encoding utf8 "$mock\layers-catalog.json"
Write-S3Object -BucketName $Lab.bucket -Key $Lab.layers_key -File "$mock\layers-catalog.json" -Region $Lab.region | Out-Null
# The answer key again, by ssisbliss migrate-answer from the deployed projects: lab.py mock checks it is the same
& 'C:\lab\tools\venv\Scripts\ssisbliss.exe' migrate-answer --server localhost,14331 --trust-server-certificate `
    --folder MOCK --sql "$mock\sql" --out "$mock\answer-ssisbliss.json" --force | Out-Null
if ($LASTEXITCODE -ne 0) { throw "migrate-answer failed" }
Write-S3Object -BucketName $Lab.bucket -Key $Lab.answer2_key -File "$mock\answer-ssisbliss.json" -Region $Lab.region | Out-Null
Write-Output "answer key uploaded"
