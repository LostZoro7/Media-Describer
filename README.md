# Media Describer

A lightweight desktop tool to inspect media files and automatically generate upload-ready descriptions and BBCode/HTML layouts for trackers and media communities.

> Not affiliated with any tracker or image host. Every site format is a plain text template that you can edit.

---

## Features

- **Automated Metadata Extraction:** Inspects container tracks, video, audio, and subtitle streams via MediaInfo, FFmpeg, and FFprobe.
- **Customizable Templates:** Edit format layouts with live tag syntax highlighting, and keep up to 3 presets per site (Default, V2, V3) that you can switch with one click.
- **Integrated Image Hosting:** Automatic screenshot capture and sequential upload failover (supports ImgBB, Freeimage.host, and Imgur Client IDs). Choose 1-10 screenshots, taken at random moments but always kept in video order, as PNG or JPG.
- **Clipboard Sync:** Optional **Auto-generate on open** and **Copy to Clipboard** tick boxes for one-click generation and instant clipboard copy on file selection. You can also drag and drop a file onto the window.
- **Torrent Creator:** A built-in BitTorrent v1 creator with per-site tracker addresses, private flag, source, piece size, web seeds and comment. Tick **Torrent Creator** to make the `.torrent` file whenever a description is generated, or use the **Torrent** button to make one by hand.

---

## Requirements & External Tools

Media Describer relies on standard media binaries. Place the executables in a `lib` folder alongside the application, or configure their path directly within the application settings:

| Binary | Description |
|---|---|
| `ffmpeg.exe` | Video processing & screenshot generation |
| `ffprobe.exe` | Stream analysis & duration probing |
| `MediaInfo.exe` | CLI metadata parser (use the command-line build, not the GUI) |

> **Folder Layout:**
> ```text
> MediaDescriber/
> ├── MediaDescriber.exe
> ├── settings.json (hidden)
> └── lib/
>     ├── ffmpeg.exe
>     ├── ffprobe.exe
>     └── MediaInfo.exe
> ```
> Keep the exe in a normal folder (not `Program Files`), because it saves its settings next to itself. The `lib` folder is created on first run if it is missing.

---

## Configuration

1. Download the latest release from the **Releases** section.
2. Ensure `lib/` contains the necessary binaries or set the custom binary path inside **Settings**.
3. (Optional) Provide API keys for preferred image upload services (ImgBB, Freeimage.host, or Imgur) under **Settings**.
4. Select a site, browse for a media file (`.mkv`, `.mp4`, etc.) or drop it onto the window, and click **Generate**.

## Image Host API Keys & Setup

Media Describer uses an automatic fallback chain (`ImgBB` -> `Freeimage.host` -> `Imgur`) to host screenshots. If a service runs into a rate limit or error, it instantly attempts the next configured host.

### 1. ImgBB (Recommended Primary)
1. Go to [api.imgbb.com](https://api.imgbb.com/) and sign up or log in.
2. Click **Get API Key**.
3. Copy your 32-character API key.
4. Paste it into **Settings** ImgBB **API key**.

---

### 2. Freeimage.host (Secondary Fallback)
- **Pre-configured:** Comes with a built-in public key ready out of the box.
- **Custom Key (Optional):** If you prefer using your own account
1. go to [freeimage.host/page/api](https://freeimage.host/page/api)
2. create an account
3. copy your API key and paste it into **Settings** Freeimage.host **API key**.

---

### 3. Imgur (Tertiary Fallback)
1. Log in to [imgur.com](https://imgur.com/).
2. Open the [Imgur Application Registration Page](https://api.imgur.com/oauth2/addclient).
3. Fill in the form:
   - **Application name:** `Media Describer` (or any name you prefer)
   - **Authorization type:** Select **OAuth 2 authorization without a callback URL**
   - **Authorization callback URL:** Leave blank or enter `https://localhost`
   - **Email:** Your email address
4. Submit the form.
5. Copy the generated **Client ID** (you do not need the *Client Secret*).
6. Paste it into **Settings** Imgur **Client ID**.

---

## Build from Source

### Requirements

- Windows 10 or 11
- Python 3.13 (what the app is developed and tested with). Use the python.org installer and keep **tcl/tk and IDLE** ticked, because the window uses tkinter.
- Python packages: `requests` (uploads), `tkinterdnd2` (drag and drop; the app still runs without it), and `pyinstaller` (only to build the exe).

### Run without building

```bat
git clone https://github.com/<your-name>/<your-repo>.git
cd <your-repo>
python -m pip install -r requirements.txt
python app.py
```

Put `ffmpeg.exe`, `ffprobe.exe` and `MediaInfo.exe` in a `lib` folder next to `app.py` (or set the folder in **Settings**).

### Build the exe

Double-click **`build.bat`**. It installs the build tools, writes the version info and runs PyInstaller. When it finishes, your app is:

```text
dist\MediaDescriber.exe
```

That single file contains the code, the site scripts and the drag-and-drop library. Users only need to add the three tools to `lib`.

The same thing by hand:

```bat
python -m pip install --upgrade pyinstaller requests tkinterdnd2
python make_version_info.py
python -m PyInstaller --noconfirm --clean --onefile --windowed --icon NONE --name MediaDescriber --version-file version_info.txt --hidden-import requests --collect-all tkinterdnd2 --add-data "scripts;scripts" app.py
```

| Option | Why |
|---|---|
| `--onefile` | one exe to share |
| `--windowed` | no console window |
| `--icon NONE` | no custom icon; Windows shows its own default one |
| `--version-file version_info.txt` | the version shown in the exe's **Properties -> Details** |
| `--hidden-import requests` | uploads import `requests` only when needed |
| `--collect-all tkinterdnd2` | bundles the drag-and-drop native files |
| `--add-data "scripts;scripts"` | puts the site scripts inside the exe |

### Releasing a new version

1. Open `version.py` and change `APP_VERSION` (for example `"1.2.0.0"`).
2. Run `build.bat`.
3. Check **Properties -> Details** on `dist\MediaDescriber.exe`.
4. Tag the commit and upload the exe to GitHub **Releases**. Do not commit `dist\`.

### Project layout

```text
app.py                the window and everything that ties the parts together
imagehost.py          ImgBB / Freeimage / Imgur uploads with fallback
templating.py         the safe {placeholder} engine used by the formats
torrent.py            the built-in .torrent maker (BitTorrent v1)
version.py            app name and version (edit this to release)
make_version_info.py  turns version.py into version_info.txt
build.bat             one-click build
scripts\              one file per site (bundled into the exe)
lib\                  ffmpeg, ffprobe, MediaInfo (not in the repo)
```

### Adding a site

Every `.py` file in `scripts\` is a site, unless its name starts with `_`. See `scripts\TBD.py` for a complete example. In short, a script has:

```python
NAME = "My Site"                                       # shown in the Site list
USES_IMAGE_HOST = True                                 # False if it never needs screenshots
DEFAULT_TEMPLATE = "{mediainfo}\n{screenshots}"        # the built-in format
PLACEHOLDERS = [("mediainfo", "MediaInfo text"), ("screenshots", "Screenshots")]

def generate(media_path, settings, log=None):
    # settings holds the tool paths, upload_image, screenshot options, template and render
    # log("message", percent) updates the progress readout
    ...
```

Run `python app.py` to test it (it appears in the Site list), then rebuild. If a script uses a standard-library module that `app.py` does not already import, add that import to the marked list near the top of `app.py`, or the built exe will report "No module named ...".

---

## Settings & Privacy

`settings.json` sits next to the app and is marked hidden on Windows. It holds your **image host keys** and any **tracker addresses with your passkey** in plain text. Never share or commit it. A `settings.json.bak` only appears if the settings file was damaged and had to be replaced.

## Troubleshooting

- **"No module named tkinter":** reinstall Python and keep the **tcl/tk and IDLE** option ticked.
- **Dropping files does nothing:** run `python -m pip install tkinterdnd2` (the built exe already includes it).
- **"MediaInfo not found" (or ffmpeg/ffprobe):** put the files in `lib` next to the app, or choose the folder under **Settings -> Tools folder**. Make sure MediaInfo is the CLI build.
- **Build complains about the icon option:** upgrade PyInstaller with `python -m pip install --upgrade pyinstaller` (`build.bat` already does this).
- **Antivirus flags the exe:** this happens with many PyInstaller one-file apps. Building it yourself from this source is the surest fix.
- **Explorer still shows an old icon after a rebuild:** Windows caches icons. Rename the exe or restart Explorer.

## License & Third-Party Credits

This project is licensed under the [MIT License](LICENSE).

### Third-Party Binaries
Media Describer relies on external tools located in the `lib/` directory or on your system PATH. They are not included in this repository:
- **[FFmpeg / FFprobe](https://ffmpeg.org/):** Licensed under the LGPL 2.1 or later, or under the GPL, depending on how the build you download was compiled. Check the license of your build.
- **[MediaInfo](https://mediaarea.net/en/MediaInfo):** Licensed under the BSD 2-Clause License.

### Python Packages
Built with [requests](https://requests.readthedocs.io/), [tkinterdnd2](https://pypi.org/project/tkinterdnd2/) and [PyInstaller](https://pyinstaller.org/). See each project for its license.
