from __future__ import annotations

from pathlib import Path

from studio_downloader.backend import StudioApi
from studio_downloader.backend.server import StudioHttpServer


def main() -> None:
    try:
        import webview
    except ImportError as exc:
        raise SystemExit("Missing dependency: pip install pywebview") from exc

    api = StudioApi()
    ui_dir = Path(__file__).resolve().parent / "ui"
    server = StudioHttpServer(api, ui_dir)
    server.start()
    window = webview.create_window(
        "Studio Downloader",
        url=server.url,
        width=1180,
        height=780,
        min_size=(980, 650),
        text_select=True,
    )
    api.bind_window(window)
    webview.start(debug=False)
    server.stop()


if __name__ == "__main__":
    main()
