"""BanglaTranscriber Pro desktop application entry point."""
from __future__ import annotations

import sys


def main() -> int:
    try:
        from ui.main_window import MainWindow
        app = MainWindow()
        app.mainloop()
        return 0
    except Exception as exc:
        message = f"BanglaTranscriber Pro could not start: {exc}"
        print(message, file=sys.stderr)
        try:
            import tkinter.messagebox as messagebox
            messagebox.showerror("BanglaTranscriber Pro", message)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
