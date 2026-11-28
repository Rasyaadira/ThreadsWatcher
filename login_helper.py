"""Interactive one-time desktop login helper to generate Threads session.json."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

from scraper import find_chromium_executable


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Login manual ke Threads sekali untuk menghasilkan session.json."
    )
    parser.add_argument(
        "--output",
        default="data/session.json",
        help="Lokasi output file session JSON (default: data/session.json)",
    )
    args = parser.parse_args()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    executable = find_chromium_executable()

    print("=== Threads Keyword Alert — Login Helper ===")
    print("1. Jendela browser Chromium akan terbuka ke halaman login Threads.")
    print("2. Disarankan login memakai AKUN CADANGAN Threads (bukan akun utama).")
    print("3. Selesaikan login (termasuk 2FA/verifikasi jika diminta) sampai feed Threads tampil.")
    print("4. Setelah berhasil masuk feed, kembali ke terminal ini dan tekan ENTER.\n")

    with sync_playwright() as p:
        launch_kwargs = {"headless": False}
        if executable:
            launch_kwargs["executable_path"] = executable
        browser = p.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                locale="en-US",
            )
            page = context.new_page()
            page.goto("https://www.threads.com/login", wait_until="domcontentloaded")
            input("Tekan ENTER setelah Anda berhasil login dan melihat feed Threads... ")
            context.storage_state(path=str(output_path))
        finally:
            browser.close()

    if os.name == "posix":
        os.chmod(output_path, 0o600)

    try:
        data = json.loads(output_path.read_text(encoding="utf-8"))
        cookies = data.get("cookies", [])
    except Exception:
        cookies = []

    has_session_cookie = any(
        isinstance(c, dict) and c.get("name") == "sessionid" for c in cookies
    )
    print(f"\nSesi disimpan ke: {output_path.resolve()} ({len(cookies)} cookies)")
    if not cookies:
        print("PERINGATAN: Tidak ada cookie tersimpan. Kemungkinan login belum selesai.")
    elif not has_session_cookie:
        print(
            "PERINGATAN: Cookie 'sessionid' tidak terdeteksi. Pastikan Anda benar-benar sudah login ke Threads."
        )
    else:
        print("Cookie 'sessionid' terdeteksi!")

    print("\nLangkah berikutnya:")
    print("- Jika server di Arch Linux sudah jalan, buka Web Dashboard -> kartu Sesi Threads -> upload file ini.")
    print("- Atau salin langsung ke server dengan scp, misalnya:")
    print(f"  scp {output_path} user@ip-server:/opt/threads-keyword-alert/data/session.json")


if __name__ == "__main__":
    main()
