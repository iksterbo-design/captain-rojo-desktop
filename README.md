# Captain Rojo — Desktop

AI branding & ad-production desktop app for the Alienware 16X (Intel Core Ultra 9 275HX, 24-core, 32GB, NVIDIA RTX).

## Build & Run
```bash
# 1. Install Rust + Tauri CLI
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
cargo install tauri-cli

# 2. Install frontend deps
npm install

# 3. Dev (with auto-reload)
npm run dev

# 4. Build release
npm run build
```
Output: `src-tauri/target/release/captain-rojo.exe`

## B.A.D. Studio bridge (iPad HUD)

`rojo_bridge.py` is the render bridge for the Alienware. It keeps a single ComfyUI job in flight for the 8GB GPU, expands the storyboard through local Ollama when that server is up, and falls back to the raw prompt when it is not. The iPad HUD is served on port 8787.

Double-click `Install-BAD-Studio.bat` on the Alienware. It creates `.venv`, installs the Python packages, puts a B.A.D. Studio shortcut on the Desktop, and starts the HUD. The window prints `iPad HUD URL: http://<tailscale-ipv4>:8787`. On the iPad, open that URL in Safari and tap Install on iPad.

```powershell
python -m pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File .\scripts\Start-BADStudio.ps1
```

From an elevated PowerShell, allow the HUD only from Tailscale CGNAT:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Start-BADStudio.ps1 -ConfigureFirewall
```

The script prints `iPad HUD URL: http://<tailscale-ipv4>:8787`. ComfyUI stays on `127.0.0.1:8188` with `--lowvram`. Set `BAD_HUD_TOKEN` before launch to require that shared token on the API. If Tailscale is not running, the HUD binds to `127.0.0.1` and the script warns you.

On the HUD: enhance a rough line into an image prompt, hook, tagline, or beat sheet and send it to the storyboard; pick Widescreen, Square, Vertical, or Logo; lock a seed; browse and delete stills; cancel a queued job; and free ComfyUI VRAM. Only one render runs at a time.

## Efficiency
- Parallel builds (`-Porg.gradle.parallel=true`, `-Pmax-workers=24`)
- GPU-accelerated ffmpeg encoding (NVENC/AMF/QSV)
- CPU pooling + lazy asset loading
