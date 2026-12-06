"""Check shipped source syntax and the active environment's installed dependencies."""
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    python_files = sorted(
        path
        for directory in (ROOT, ROOT / "scripts", ROOT / "tests")
        for path in directory.glob("*.py")
    )
    for path in python_files:
        compile(path.read_bytes(), str(path.relative_to(ROOT)), "exec")
    print(f"Python syntax OK ({len(python_files)} files)", flush=True)

    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell:
        script = """
        $ErrorActionPreference = 'Stop'
        $count = 0
        foreach ($dir in '.', 'agentdock', 'tests') {
            foreach ($file in Get-ChildItem -LiteralPath $dir -File -Filter *.ps1) {
                $tokens = $null
                $errors = $null
                $null = [Management.Automation.Language.Parser]::ParseFile(
                    $file.FullName, [ref]$tokens, [ref]$errors)
                if ($errors) { throw ($errors.Message -join [Environment]::NewLine) }
                $count++
            }
        }
        Write-Output "PowerShell syntax OK ($count files)"
        """
        subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=ROOT, check=True, timeout=30,
        )
    else:
        print("PowerShell syntax skipped (PowerShell unavailable)", flush=True)
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True, timeout=60)


if __name__ == "__main__":
    main()
