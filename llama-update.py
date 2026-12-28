import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


# --------------------------------------------------------------------------
# GitHub release helpers
# --------------------------------------------------------------------------

RELEASES_API_BASE = "https://api.github.com/repos/ggml-org/llama.cpp/releases"


def _github_headers(token: str | None = None) -> dict[str, str]:
    """Build GitHub API headers, including bearer auth when available."""
    auth = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {
        "User-Agent": "python-llama-updater",
        "Accept": "application/vnd.github+json",
    }
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    return headers


def _fetch_json(url: str, timeout: int = 120, token: str | None = None) -> dict:
    """Fetch and decode a GitHub API JSON response."""
    req = urllib.request.Request(url, headers=_github_headers(token))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_text(url: str, timeout: int = 120) -> str:
    """Download a small text asset such as nightly-tag.txt."""
    req = urllib.request.Request(url, headers={"User-Agent": "python-llama-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8").strip()


def _resolve_binary_release(
    api_base: str = RELEASES_API_BASE,
    timeout: int = 120,
    token: str | None = None,
) -> dict:
    """Resolve the release carrying binary zips, following nightly-tag.txt if needed."""
    release = _fetch_json(f"{api_base}/latest", timeout=timeout, token=token)
    assets = release.get("assets", [])

    nightly_asset = next((a for a in assets if a.get("name") == "nightly-tag.txt"), None)
    if nightly_asset and len(assets) == 1:
        nightly_tag = _fetch_text(nightly_asset["browser_download_url"], timeout=timeout)
        return _fetch_json(f"{api_base}/tags/{nightly_tag}", timeout=timeout, token=token)

    return release


def _select_asset(release: dict, pattern: str) -> dict:
    """Pick the first release asset matching a glob pattern."""
    assets = release.get("assets", [])
    for asset in assets:
        name = asset.get("name", "")
        if fnmatch.fnmatch(name, pattern):
            return asset
    names = ", ".join(a.get("name", "") for a in assets) or "(none)"
    raise RuntimeError(
        f"No release asset matching '{pattern}' in {release.get('tag_name')}. Available: {names}"
    )


def _exe_name(process_name: str) -> str:
    """Normalize a Windows executable name."""
    return process_name if process_name.lower().endswith(".exe") else f"{process_name}.exe"


def _is_process_running(process_name: str) -> bool:
    """Check whether a Windows executable is currently running."""
    proc_exe = _exe_name(process_name)
    result = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {proc_exe}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    return f'"{proc_exe}"' in result.stdout


def _stop_process(process_name: str) -> None:
    """Force-stop a running Windows executable before replacing binaries."""
    proc_exe = _exe_name(process_name)
    subprocess.run(["taskkill", "/F", "/IM", proc_exe], check=True)
    time.sleep(1)


# --------------------------------------------------------------------------
# Updater
# --------------------------------------------------------------------------

def update_llama_cpp(
    install_dir: Path,
    asset_pattern: str = "*win-vulkan-x64.zip",
    process_name: str = "llama-server.exe",
    restart_server: bool = False,
    force: bool = False,
    timeout: int = 120,
    dry_run: bool = False,
    token: str | None = None,
) -> str:
    """Update prebuilt ggml-org/llama.cpp Windows Vulkan release binaries."""
    release = _resolve_binary_release(timeout=timeout, token=token)
    tag = release["tag_name"]
    asset = _select_asset(release, asset_pattern)

    version_file = install_dir / ".version"
    current_tag = version_file.read_text(encoding="utf-8").strip() if version_file.exists() else ""

    if not force and current_tag == tag:
        print(f"llama.cpp is already at {tag}.")
        return tag

    if dry_run:
        print(f"[dry-run] {current_tag or 'none'} -> {tag} ({asset['name']})")
        return tag

    install_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="llama_update_") as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / asset["name"]
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()

        print(f"Downloading {asset['name']} ({tag})...")
        dl_req = urllib.request.Request(
            asset["browser_download_url"],
            headers={"User-Agent": "python-llama-updater"},
        )
        with urllib.request.urlopen(dl_req, timeout=timeout) as resp, open(zip_path, "wb") as out:
            shutil.copyfileobj(resp, out)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)

        if _is_process_running(process_name):
            if not restart_server:
                raise RuntimeError(f"{process_name} is running. Pass -rs/--restart-server or stop it first.")
            _stop_process(process_name)

        entries = list(extract_dir.iterdir())
        source_root = entries[0] if len(entries) == 1 and entries[0].is_dir() else extract_dir

        for item in source_root.iterdir():
            dest = install_dir / item.name
            if item.is_dir():
                shutil.copytree(item, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dest)

        version_file.write_text(tag, encoding="utf-8")

        target_exe = install_dir / _exe_name(process_name)
        if target_exe.exists():
            subprocess.run([str(target_exe), "--list-devices"], check=False)

    print(f"Updated llama.cpp to {tag} in {install_dir}.")
    if restart_server:
        print("Start your llama-server launcher/service with your flags.")
    return tag


# --------------------------------------------------------------------------
# CLI entry point
# --------------------------------------------------------------------------

def main() -> None:
    default_dir = Path(os.environ.get("LOCALAPPDATA", ".")) / "llama.cpp"

    parser = argparse.ArgumentParser(
        description="Update prebuilt ggml-org/llama.cpp Windows Vulkan release binaries."
    )

    parser.add_argument(
        "path",
        nargs="?",
        default=default_dir,
        type=Path,
        help="Target installation directory (default: %%LOCALAPPDATA%%\\llama.cpp)",
    )

    # Asset & process controls
    parser.add_argument(
        "-ap", "--asset-pattern",
        default="*win-vulkan-x64.zip",
        help="Glob pattern matching the release zip asset (default: '*win-vulkan-x64.zip')",
    )
    parser.add_argument(
        "-pn", "--process-name",
        default="llama-server.exe",
        help="Executable name to check/stop before replacing files (default: 'llama-server.exe')",
    )

    # Behavior flags
    parser.add_argument(
        "-rs", "--restart-server",
        action="store_true",
        help="Stop the running server process before copying updated binaries",
    )
    parser.add_argument(
        "-f", "--force",
        action="store_true",
        help="Re-download and overwrite even if .version already matches",
    )
    parser.add_argument(
        "-n", "--dry-run",
        action="store_true",
        help="Print available update without downloading or modifying files",
    )
    parser.add_argument(
        "-t", "--timeout",
        type=int,
        default=120,
        help="HTTP request timeout in seconds (default: 120)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="GitHub token (falls back to GITHUB_TOKEN or GH_TOKEN)",
    )

    args = parser.parse_args()

    try:
        update_llama_cpp(
            install_dir=args.path,
            asset_pattern=args.asset_pattern,
            process_name=args.process_name,
            restart_server=args.restart_server,
            force=args.force,
            timeout=args.timeout,
            dry_run=args.dry_run,
            token=args.token,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()