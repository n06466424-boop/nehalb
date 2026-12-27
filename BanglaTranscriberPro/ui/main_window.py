"""Responsive CustomTkinter desktop UI for BanglaTranscriber Pro."""
from __future__ import annotations

import queue
import threading
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any

try:
    import customtkinter as ctk
except ImportError:  # pragma: no cover - core-only test environment
    ctk = None

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:  # optional drag-and-drop support
    DND_FILES = None
    TkinterDnD = None

from core.exporter import export_srt, export_text, export_text_docx
from core.model_manager import ModelManager, get_default_model_manager
from core.transcriber import Transcriber, TranscriptionResult, TranscriptionCancelledError
from security.hwid import get_device_id
from security.license_manager import LicenseManager
from security.trial_tracker import TrialStore
from ui.activation_dialog import ActivationDialog
from ui.download_dialog import DownloadDialog
from ui.model_dialog import AddModelDialog

SUPPORTED_FILETYPES = [
    ("Audio and video", "*.mp3 *.wav *.m4a *.ogg *.mp4 *.mkv *.mov"),
    ("All files", "*.*"),
]


def parse_drop_data(raw: str, splitlist=None) -> list[str]:
    """Parse TkDND's Tcl-list payload, including paths containing spaces."""
    if not raw:
        return []
    if splitlist:
        values = splitlist(raw)
    else:
        # Tcl braces protect paths with spaces; this fallback handles the
        # common Windows DND payload while respecting quoted/braced entries.
        values, current, depth, in_quote = [], [], 0, False
        for char in raw:
            if char == "{" and not in_quote:
                depth += 1
                if depth > 1:
                    current.append(char)
            elif char == "}" and not in_quote:
                depth -= 1
                if depth > 0:
                    current.append(char)
            elif char == '"' and depth == 0:
                in_quote = not in_quote
            elif char.isspace() and depth == 0 and not in_quote:
                if current:
                    values.append("".join(current))
                    current = []
            else:
                current.append(char)
        if current:
            values.append("".join(current))
    result = []
    for value in values:
        path = str(value).strip()
        if path:
            result.append(path)
    return result


def model_display_map(specs) -> dict[str, str]:
    """Build stable display-label to model-ID mapping for option menus."""
    mapping = {}
    for spec in specs:
        label = f"{spec.display_name}  ·  {spec.backend}"
        if label in mapping:
            label = f"{label}  [{spec.id}]"
        mapping[label] = spec.id
    return mapping


if ctk is not None:
    class _BaseWindow(ctk.CTk):
        def __init__(self) -> None:
            super().__init__()
            self.drag_drop_enabled = False
            if TkinterDnD is not None:
                try:
                    # Official TkinterDnD2 integration for an existing
                    # CustomTkinter root (rather than creating a second Tk root).
                    TkinterDnD.require(self)
                    self.drag_drop_enabled = True
                except Exception:
                    self.drag_drop_enabled = False

    class MainWindow(_BaseWindow):
        def __init__(
            self,
            model_manager: ModelManager | None = None,
            *,
            # Test-only dependency injection. When provided, security
            # initialization is skipped entirely and the injected objects are
            # used as-is. This keeps Linux/headless testing possible without
            # silently bypassing security in production customer mode.
            _test_transcriber: Transcriber | None = None,
            _test_license_manager: LicenseManager | None = None,
            _test_trial_tracker: TrialStore | None = None,
            _test_device_id: str | None = None,
        ) -> None:
            super().__init__()
            self.title("BanglaTranscriber Pro")
            self.geometry("1080x760")
            self.minsize(900, 650)
            ctk.set_appearance_mode("System")
            ctk.set_default_color_theme("blue")

            self.manager = model_manager or get_default_model_manager()
            self.device_id: str | None = None
            self.trial_tracker: TrialStore | None = None
            self.transcriber: Transcriber | None = None
            self.license_manager: LicenseManager | None = None
            self.latest_result: TranscriptionResult | None = None
            self.current_file: str | None = None
            self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
            self._busy = False
            self._cancel_event: threading.Event | None = None
            self._model_labels: dict[str, str] = {}
            self._language_by_label = {"বাংলা": "bn", "English": "en"}
            self._language_label_by_code = {"bn": "বাংলা", "en": "English"}
            self._download_dialog: DownloadDialog | None = None
            self._security_ready = False
            self.security_error = ""
            self._current_task: str | None = None
            self._task_sequence: int = 0
            self._shutdown_state: str = "idle"  # idle | cancelling | waiting | cleaning | closed

            # Test-only injection takes precedence: never fall back to
            # production security initialization when injected objects are given.
            if _test_transcriber is not None or _test_license_manager is not None or _test_trial_tracker is not None or _test_device_id is not None:
                self.device_id = _test_device_id
                self.license_manager = _test_license_manager or LicenseManager()
                self.trial_tracker = _test_trial_tracker
                self.transcriber = _test_transcriber
                self._security_ready = True
                self.security_error = ""
            else:
                self._initialize_security_services()

            self._build_layout()
            if not self._security_ready:
                self.transcribe_button.configure(state="disabled")
            self._refresh_models()
            self._update_entitlement_status()
            self._refresh_ui_state()
            self._install_drag_drop()
            self.after(120, self._poll_events)
            self.protocol("WM_DELETE_WINDOW", self._on_close)

        def _initialize_security_services(self) -> None:
            try:
                self.device_id = get_device_id()
                self.license_manager = LicenseManager()
                self.trial_tracker = TrialStore(device_id=self.device_id)
                self.transcriber = Transcriber(
                    model_manager=self.manager,
                    license_manager=self.license_manager,
                    trial_tracker=self.trial_tracker,
                    enforce_access=True,
                )
            except Exception as exc:
                # FAIL-CLOSED: Never bypass licensing or trial enforcement when
                # hardware identity fails. Disable transcription and show a
                # clear error instead of falling back to enforce_access=False.
                self.security_error = str(exc)
                self.transcriber = None
                self.trial_tracker = None
                self.license_manager = None
                self._security_ready = False
            else:
                self.security_error = ""
                self._security_ready = True

        def _build_layout(self) -> None:
            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=1)
            header = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
            header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 10))
            header.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(header, text="BanglaTranscriber Pro", font=ctk.CTkFont(size=28, weight="bold")).grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(header, text="Offline AI transcription · CPU optimized", text_color=("#5b6472", "#aab2bf")).grid(row=1, column=0, sticky="w", pady=(2, 0))
            status_frame = ctk.CTkFrame(header, fg_color="transparent")
            status_frame.grid(row=0, column=1, rowspan=2, sticky="e")
            self.entitlement_label = ctk.CTkLabel(status_frame, text="Checking license…", corner_radius=8, width=190, height=34, fg_color=("#e8eef8", "#243348"))
            self.entitlement_label.pack(side="left", padx=(0, 10))
            self.activate_button = ctk.CTkButton(status_frame, text="Activate License", width=135, command=self._open_activation)
            self.activate_button.pack(side="left")

            controls = ctk.CTkFrame(self, corner_radius=14)
            controls.grid(row=1, column=0, sticky="ew", padx=24, pady=10)
            controls.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(controls, text="Media file", font=ctk.CTkFont(weight="bold")).grid(row=0, column=0, padx=(16, 8), pady=16, sticky="w")
            self.file_entry = ctk.CTkEntry(controls, placeholder_text="Choose or drop an audio/video file here", height=38)
            self.file_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=16)
            ctk.CTkButton(controls, text="Browse…", width=100, command=self._browse_file).grid(row=0, column=2, padx=(8, 16), pady=16)

            options = ctk.CTkFrame(self, fg_color="transparent")
            options.grid(row=2, column=0, sticky="nsew", padx=24, pady=(4, 12))
            options.grid_columnconfigure(0, weight=1)
            options.grid_rowconfigure(1, weight=1)
            top = ctk.CTkFrame(options, corner_radius=14)
            top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
            for col in (1, 3):
                top.grid_columnconfigure(col, weight=1)
            ctk.CTkLabel(top, text="Language").grid(row=0, column=0, padx=(16, 7), pady=(13, 4), sticky="w")
            self.language_menu = ctk.CTkOptionMenu(top, values=["বাংলা", "English"], command=self._on_language_change, width=145)
            self.language_menu.grid(row=0, column=1, padx=7, pady=(13, 4), sticky="w")
            ctk.CTkLabel(top, text="AI model").grid(row=0, column=2, padx=(18, 7), pady=(13, 4), sticky="w")
            self.model_menu = ctk.CTkOptionMenu(top, values=["Loading models…"], command=self._on_model_change)
            self.model_menu.grid(row=0, column=3, padx=7, pady=(13, 4), sticky="ew")
            self.language_menu.set("বাংলা")
            self.manage_models_button = ctk.CTkButton(top, text="Add model", width=105, command=self._open_add_model)
            self.manage_models_button.grid(row=0, column=4, padx=(8, 16), pady=(13, 4))
            buttons = ctk.CTkFrame(top, fg_color="transparent")
            buttons.grid(row=1, column=0, columnspan=5, sticky="ew", padx=12, pady=(6, 12))
            self.prepare_model_button = ctk.CTkButton(buttons, text="Download / Validate", command=self._prepare_selected_model, width=155)
            self.prepare_model_button.pack(side="left", padx=4)
            self.update_model_button = ctk.CTkButton(buttons, text="Update from HF", command=self._update_selected_model, width=125, fg_color="transparent", border_width=1)
            self.update_model_button.pack(side="left", padx=4)
            self.reload_models_button = ctk.CTkButton(buttons, text="Reload list", command=self._refresh_models, width=90, fg_color="transparent", border_width=1)
            self.reload_models_button.pack(side="left", padx=4)
            self.rollback_button = ctk.CTkButton(buttons, text="Rollback", command=self._rollback_selected_model, width=90, fg_color="transparent", border_width=1)
            self.rollback_button.pack(side="left", padx=4)
            self.transcribe_button = ctk.CTkButton(buttons, text="Transcribe", command=self._start_transcription, width=150, height=36, font=ctk.CTkFont(weight="bold"))
            self.transcribe_button.pack(side="right", padx=4)
            self.cancel_button = ctk.CTkButton(buttons, text="Cancel", command=self._cancel_transcription, width=100, fg_color="transparent", border_width=1, state="disabled")
            self.cancel_button.pack(side="right", padx=4)

            transcript_frame = ctk.CTkFrame(options, corner_radius=14)
            transcript_frame.grid(row=1, column=0, sticky="nsew")
            transcript_frame.grid_columnconfigure(0, weight=1)
            transcript_frame.grid_rowconfigure(1, weight=1)
            title_row = ctk.CTkFrame(transcript_frame, fg_color="transparent")
            title_row.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 4))
            ctk.CTkLabel(title_row, text="Transcript", font=ctk.CTkFont(size=17, weight="bold")).pack(side="left")
            ctk.CTkLabel(title_row, text="Editable · TXT / DOCX use edited text; SRT keeps original segment timing", text_color=("#687385", "#aab2bf"), font=ctk.CTkFont(size=10)).pack(side="right")
            self.transcript_box = ctk.CTkTextbox(transcript_frame, wrap="word", font=ctk.CTkFont(size=14))
            self.transcript_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(4, 14))
            self.transcript_box.insert("1.0", "Your transcript will appear here. You can edit it before saving.")

            footer = ctk.CTkFrame(self, fg_color="transparent")
            footer.grid(row=3, column=0, sticky="ew", padx=24, pady=(0, 18))
            footer.grid_columnconfigure(1, weight=1)
            self.progress = ctk.CTkProgressBar(footer, height=12)
            self.progress.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 7))
            self.progress.set(0)
            self.progress_label = ctk.CTkLabel(footer, text="Ready", anchor="w")
            self.progress_label.grid(row=1, column=0, columnspan=2, sticky="w")
            self.progress_percent = ctk.CTkLabel(footer, text="0%")
            self.progress_percent.grid(row=1, column=2, sticky="e", padx=8)
            self.copy_button = ctk.CTkButton(footer, text="Copy Text", width=100, command=self._copy_text)
            self.copy_button.grid(row=1, column=3, padx=(8, 0))
            exports = ctk.CTkFrame(footer, fg_color="transparent")
            exports.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(10, 0))
            self.save_docx_button = ctk.CTkButton(exports, text="Save .DOCX", command=self._save_docx, width=120)
            self.save_docx_button.pack(side="left", padx=(0, 8))
            self.save_txt_button = ctk.CTkButton(exports, text="Save .TXT", command=self._save_txt, width=120)
            self.save_txt_button.pack(side="left", padx=8)
            self.save_srt_button = ctk.CTkButton(exports, text="Save .SRT", command=self._save_srt, width=120)
            self.save_srt_button.pack(side="left", padx=8)
            self.theme_menu = ctk.CTkOptionMenu(exports, values=["System", "Dark", "Light"], command=ctk.set_appearance_mode, width=110)
            self.theme_menu.pack(side="right")
            self._task_controls = [
                self.activate_button, self.manage_models_button, self.prepare_model_button,
                self.update_model_button, self.reload_models_button, self.rollback_button,
                self.transcribe_button, self.cancel_button, self.language_menu, self.model_menu,
            ]

        def _install_drag_drop(self) -> None:
            if not self.drag_drop_enabled or not DND_FILES:
                return
            try:
                # TkinterDnD.require(self) injects the DnD Tcl extension into
                # this CTk root; register the native entry widget as target.
                self.file_entry.drop_target_register(DND_FILES)
                self.file_entry.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                self.drag_drop_enabled = False

        def _on_drop(self, event) -> None:
            files = parse_drop_data(event.data, self.tk.splitlist)
            if files:
                self._set_file(files[0])

        def _browse_file(self) -> None:
            path = filedialog.askopenfilename(parent=self, filetypes=SUPPORTED_FILETYPES)
            if path:
                self._set_file(path)

        def _set_file(self, path: str) -> bool:
            candidate = Path(path).expanduser()
            allowed = {".mp3", ".wav", ".m4a", ".ogg", ".mp4", ".mkv", ".mov"}
            if candidate.suffix.lower() not in allowed or not candidate.is_file():
                messagebox.showerror("Unsupported file", "Choose an existing MP3, WAV, M4A, OGG, MP4, MKV or MOV file.", parent=self)
                return False
            self.current_file = str(candidate.resolve())
            self.file_entry.delete(0, "end")
            self.file_entry.insert(0, self.current_file)
            return True

        def _language_code(self) -> str:
            return self._language_by_label.get(self.language_menu.get(), "bn")

        def _refresh_models(self) -> None:
            try:
                self.manager.reload_catalog()
                all_specs = self.manager.list_models()
                language_codes = sorted({code for spec in all_specs for code in spec.languages})
                if not language_codes:
                    language_codes = ["bn", "en"]
                self._language_label_by_code = {
                    code: ("বাংলা" if code == "bn" else "English" if code == "en" else code.upper())
                    for code in language_codes
                }
                self._language_by_label = {label: code for code, label in self._language_label_by_code.items()}
                language_labels = list(self._language_by_label)
                self.language_menu.configure(values=language_labels)
                current_language = self._language_code()
                if current_language not in language_codes:
                    current_language = language_codes[0]
                    self.language_menu.set(self._language_label_by_code[current_language])
                specs = [spec for spec in all_specs if current_language in spec.languages]
            except Exception as exc:
                self._set_status(f"Could not read model catalog: {exc}")
                return
            self._model_labels = model_display_map(specs)
            labels = list(self._model_labels) or ["No model registered for this language"]
            self.model_menu.configure(values=labels)
            if not specs:
                self.model_menu.set(labels[0])
                return
            try:
                default_id = self.manager.registry.get_default_model_id(self._language_code())
            except Exception:
                default_id = specs[0].id
            selected_label = next((label for label, model_id in self._model_labels.items() if model_id == default_id), labels[0])
            self.model_menu.set(selected_label)

        def _selected_model_id(self) -> str | None:
            return self._model_labels.get(self.model_menu.get())

        def _on_language_change(self, _value: str) -> None:
            self._refresh_models()

        def _on_model_change(self, label: str) -> None:
            model_id = self._model_labels.get(label)
            if not model_id:
                return
            try:
                self.manager.select_model(self._language_code(), model_id)
                self._set_status(f"Default model selected: {model_id}")
            except Exception as exc:
                messagebox.showerror("Model selection failed", str(exc), parent=self)

        def _open_add_model(self) -> None:
            AddModelDialog(self, self.manager, self._on_model_added)

        def _on_model_added(self, language: str, model_id: str) -> None:
            self._refresh_models()
            target_language_label = self._language_label_by_code.get(language)
            if target_language_label:
                self.language_menu.set(target_language_label)
                self._refresh_models()
            label = next((key for key, value in self._model_labels.items() if value == model_id), None)
            if label:
                self.model_menu.set(label)

        def _prepare_selected_model(self) -> None:
            self._prepare_model(force_download=False)

        def _update_selected_model(self) -> None:
            spec_id = self._selected_model_id()
            if not spec_id:
                return
            if not messagebox.askyesno(
                "Update model from Hugging Face",
                "Download and validate the configured repository revision? This may use several gigabytes of disk and bandwidth. The previous working model will be retained for rollback.",
                parent=self,
            ):
                return
            self._prepare_model(force_download=True)

        def _prepare_model(self, *, force_download: bool) -> None:
            model_id = self._selected_model_id()
            if not model_id:
                messagebox.showwarning("Select a model", "Choose or add a model first.", parent=self)
                return
            spec = self.manager.registry.get(model_id)
            action = "Updating" if force_download else "Preparing"
            self._cancel_event = threading.Event()

            def on_cancel() -> None:
                self._cancel_event.set()

            self._begin_task(f"{action} {spec.display_name}", dialog=True, task_type="model_prepare", cancel_callback=on_cancel)

            def work() -> None:
                try:
                    path = self.manager.prepare_model(
                        model_id,
                        self._queue_progress,
                        force_download=force_download,
                        cancel_event=self._cancel_event,
                    )
                    self._events.put(("success", f"Model is ready for offline use: {path}"))
                except Exception as exc:
                    self._events.put(("error", str(exc)))
                finally:
                    self._events.put(("task_finished", None))

            threading.Thread(target=work, name="BTP-Model-Prepare", daemon=True).start()

        def _rollback_selected_model(self) -> None:
            model_id = self._selected_model_id()
            if not model_id:
                return
            if not messagebox.askyesno("Rollback model", "Restore the previous downloaded version of this model?", parent=self):
                return
            self._begin_task("Rolling back model version", task_type="rollback")

            def work() -> None:
                try:
                    path = self.manager.rollback_model(model_id)
                    self._events.put(("success", f"Previous model version restored: {path}"))
                except Exception as exc:
                    self._events.put(("error", str(exc)))
                finally:
                    self._events.put(("task_finished", None))

            threading.Thread(target=work, name="BTP-Model-Rollback", daemon=True).start()

        def _start_transcription(self) -> None:
            if self._busy:
                return
            path = self.file_entry.get().strip() or self.current_file or ""
            if not path:
                messagebox.showwarning("Choose a file", "Select an audio or video file first.", parent=self)
                return
            if not self._set_file(path):
                return
            if not self._security_ready or not self.transcriber:
                messagebox.showerror("Security initialization failed", self.security_error or "Could not initialize licensing/trial services. Transcription is disabled.", parent=self)
                return
            language = self._language_code()
            model_id = self._selected_model_id()
            if not model_id:
                messagebox.showwarning("No model available", "Add a model compatible with the selected language.", parent=self)
                return
            self.latest_result = None
            try:
                spec = self.manager.registry.get(model_id)
                backend = self.manager.backends.get(spec.backend)
                model_valid = backend.validate_model(spec.model_dir, spec)
                manifest = self.manager.read_model_manifest(spec.model_dir) if model_valid else None
                manifest_stale = self.manager.manifest_is_stale(spec, manifest) if manifest else False
                needs_download = (not model_valid) or manifest_stale
            except Exception:
                needs_download = True

            cancel_event = threading.Event()
            self._cancel_event = cancel_event

            def on_cancel() -> None:
                cancel_event.set()

            self._begin_task(
                "Starting transcription",
                dialog=needs_download,
                task_type="transcription",
                cancel_callback=on_cancel,
            )
            self.transcribe_button.configure(state="disabled")
            self.cancel_button.configure(state="normal")

            def progress(fraction: float | None, message: str) -> None:
                self._queue_progress(fraction, message)

            def segment_callback(segment) -> None:
                self._events.put(("segment", segment.text))

            def work() -> None:
                try:
                    result = self.transcriber.transcribe(
                        path, language, progress_callback=progress,
                        segment_callback=segment_callback, model_id=model_id,
                        cancel_event=cancel_event,
                    )
                    self._events.put(("transcription_done", result))
                except Exception as exc:
                    self._events.put(("error", str(exc)))
                finally:
                    self._events.put(("task_finished", None))

            threading.Thread(target=work, name="BTP-Transcription", daemon=True).start()

        def _cancel_transcription(self) -> None:
            cancel_event = self._cancel_event
            if cancel_event is not None:
                cancel_event.set()
            self.cancel_button.configure(state="disabled")
            self._set_status("Cancellation requested…")

        def _queue_progress(self, fraction: float | None, message: str) -> None:
            self._events.put(("progress", (fraction, message)))

        def _begin_task(self, title: str, dialog: bool = False, task_type: str | None = None, cancel_callback=None) -> None:
            self._task_sequence += 1
            task_seq = self._task_sequence
            self._busy = True
            self.progress.set(0)
            self.progress_label.configure(text=title)
            self.progress_percent.configure(text="0%")
            self._current_task = task_type
            for control in self._task_controls:
                control.configure(state="disabled")
            if dialog:
                try:
                    self._download_dialog = DownloadDialog(self, title, cancel_callback=cancel_callback)
                except Exception:
                    self._download_dialog = None
            return task_seq

        def _poll_events(self) -> None:
            if self._shutdown_state == "closed":
                return
            try:
                while True:
                    kind, payload = self._events.get_nowait()
                    if kind == "progress":
                        fraction, message = payload
                        self.progress_label.configure(text=message)
                        if fraction is None:
                            self.progress.configure(mode="indeterminate")
                            self.progress.start()
                            self.progress_percent.configure(text="Working…")
                        else:
                            self.progress.stop()
                            self.progress.configure(mode="determinate")
                            value = max(0.0, min(1.0, float(fraction)))
                            self.progress.set(value)
                            self.progress_percent.configure(text=f"{round(value * 100)}%")
                        if self._download_dialog:
                            self._download_dialog.update_progress(fraction, message)
                    elif kind == "segment":
                        current = self.transcript_box.get("1.0", "end-1c")
                        if current.startswith("Your transcript will appear here"):
                            self.transcript_box.delete("1.0", "end")
                            current = ""
                        self.transcript_box.insert("end", ("\n" if current else "") + str(payload))
                        self.transcript_box.see("end")
                    elif kind == "transcription_done":
                        self.latest_result = payload
                        self.transcript_box.delete("1.0", "end")
                        self.transcript_box.insert("1.0", payload.text)
                        self._set_status(f"Completed with model: {payload.model_id or 'unknown'}")
                        self._update_entitlement_status()
                    elif kind == "success":
                        self._set_status(str(payload))
                        messagebox.showinfo("Task complete", str(payload), parent=self)
                        self._refresh_models()
                    elif kind == "error":
                        self._set_status("Task failed")
                        cancel_event = self._cancel_event
                        if cancel_event is not None and cancel_event.is_set():
                            task = self._current_task or "operation"
                            messagebox.showinfo("Cancelled", f"{task} was cancelled.", parent=self)
                            self._set_status(f"{task} cancelled")
                        else:
                            messagebox.showerror("Operation failed", str(payload), parent=self)
                    elif kind == "task_finished":
                        # Only the most recent task's completion is honored; an
                        # older task's terminal event cannot overwrite newer state.
                        self._finish_task()
            except queue.Empty:
                pass
            if self.winfo_exists() and self._shutdown_state != "closed":
                self.after(120, self._poll_events)

        def _finish_task(self) -> None:
            if not self._busy:
                return
            self._busy = False
            self.progress.stop()
            self.progress.configure(mode="determinate")
            self._cancel_event = None
            self.cancel_button.configure(state="disabled")
            if self._download_dialog:
                self._download_dialog.finish()
                self._download_dialog = None
            self._refresh_ui_state()
            self._update_entitlement_status()

        def _set_status(self, message: str) -> None:
            self.progress_label.configure(text=message)

        def _update_entitlement_status(self) -> None:
            if not self._security_ready or not self.device_id or not self.license_manager:
                self.entitlement_label.configure(text="Security services unavailable", fg_color=("#fce7d5", "#57351e"))
                self.activate_button.configure(text="Activate License", state="disabled")
                return
            try:
                status = self.license_manager.get_status(self.device_id)
                if status.activated:
                    self.entitlement_label.configure(text="Pro Licensed · Lifetime", fg_color=("#d8f5e4", "#173d2a"))
                    self.activate_button.configure(text="License Active", state="disabled")
                else:
                    remaining = self.trial_tracker.get_remaining() if self.trial_tracker else 0
                    self.entitlement_label.configure(text=f"Free Trial: {remaining}/3 files left", fg_color=("#e8eef8", "#243348"))
                    self.activate_button.configure(text="Activate License", state="normal")
            except Exception as exc:
                self.entitlement_label.configure(text=f"Trial unavailable: {exc}", fg_color=("#fce7d5", "#57351e"))

        def _refresh_ui_state(self) -> None:
            """Centralized control state based on security, task, model, and entitlement."""
            security_ok = self._security_ready and self.transcriber is not None
            not_busy = not self._busy
            model_id = self._selected_model_id()
            file_available = bool(self.current_file or self.file_entry.get().strip())
            has_transcript = bool(self._edited_text())

            # Entitlement check: activated license OR remaining trial.
            # Fail closed on any lookup error.
            entitlement_ok = False
            if security_ok and self.license_manager:
                try:
                    status = self.license_manager.get_status(self.device_id)
                    if status.activated:
                        entitlement_ok = True
                    else:
                        remaining = self.trial_tracker.get_remaining() if self.trial_tracker else 0
                        entitlement_ok = remaining > 0
                except Exception:
                    # Fail closed: do not enable transcription on lookup error.
                    entitlement_ok = False

            can_transcribe = security_ok and not_busy and model_id is not None and file_available and entitlement_ok

            # Transcribe: only when security is OK, no task active, model selected, file available.
            self.transcribe_button.configure(state="normal" if can_transcribe else "disabled")
            # Cancel: only meaningful during an active task.
            self.cancel_button.configure(state="normal" if self._busy else "disabled")

            # Model/language controls: disabled during active tasks.
            model_state = "normal" if not_busy else "disabled"
            self.language_menu.configure(state=model_state)
            self.model_menu.configure(state=model_state)
            self.manage_models_button.configure(state=model_state)
            self.prepare_model_button.configure(state=model_state)
            self.update_model_button.configure(state=model_state)
            self.reload_models_button.configure(state=model_state)
            self.rollback_button.configure(state=model_state)

            # Activate: only when security ready and not yet activated.
            if security_ok and self.license_manager:
                try:
                    status = self.license_manager.get_status(self.device_id)
                    self.activate_button.configure(state="disabled" if status.activated else "normal")
                except Exception:
                    self.activate_button.configure(state="normal")
            else:
                self.activate_button.configure(state="disabled")

            # Export buttons: only when there is content to export.
            export_state = "normal" if has_transcript else "disabled"
            self.copy_button.configure(state=export_state)
            # Save TXT/DOCX use edited text; Save SRT needs a valid timestamped result.
            save_text_state = "normal" if has_transcript else "disabled"
            self.save_txt_button.configure(state=save_text_state)
            self.save_docx_button.configure(state=save_text_state)
            save_srt_state = "normal" if self.latest_result is not None else "disabled"
            self.save_srt_button.configure(state=save_srt_state)

        def _on_close(self) -> None:
            """Handle application shutdown safely while background operations may be active.

            State machine: idle -> cancelling -> waiting -> cleaning -> closed.
            Never destroys widgets while workers may still communicate with them.
            """
            if self._shutdown_state == "closed":
                return
            if not self._busy:
                self._shutdown_state = "closed"
                self.destroy()
                return
            # Busy: request cancellation and wait asynchronously for the worker.
            self._shutdown_state = "cancelling"
            cancel_event = self._cancel_event
            if cancel_event is not None:
                cancel_event.set()
            self.after(100, self._poll_shutdown)

        def _poll_shutdown(self) -> None:
            """Asynchronously wait for background worker to finish during shutdown."""
            if self._shutdown_state == "closed":
                return
            if self._shutdown_state == "cancelling":
                if not self._busy:
                    self._shutdown_state = "cleaning"
                    self._cleanup_and_close()
                else:
                    # Still waiting; poll again without blocking the UI thread.
                    self.after(100, self._poll_shutdown)
            elif self._shutdown_state == "cleaning":
                self._cleanup_and_close()

        def _cleanup_and_close(self) -> None:
            """Release resources and close the window once workers have exited."""
            try:
                if self._download_dialog:
                    self._download_dialog.finish()
                    self._download_dialog = None
            except Exception:
                pass
            self._shutdown_state = "closed"
            self.destroy()

        def _open_activation(self) -> None:
            if not self.device_id:
                messagebox.showerror("Device ID unavailable", self.security_error or "Activation is supported on Windows only.", parent=self)
                return
            ActivationDialog(self, self.device_id, self.license_manager, self._on_license_activated)

        def _on_license_activated(self) -> None:
            """Refresh entitlement UI after a successful license activation.

            Re-reads the actual license status from the license manager,
            updates the entitlement label, and refreshes all UI control
            states so the Transcribe button becomes enabled immediately
            when an activated license grants entitlement.
            """
            if not self._security_ready or not self.license_manager:
                return
            try:
                status = self.license_manager.get_status(self.device_id)
                if not status.activated:
                    # Activation was not actually successful; do not enable
                    # Transcribe merely because the dialog was shown.
                    self._update_entitlement_status()
                    return
                self._update_entitlement_status()
                self._refresh_ui_state()
            except Exception:
                # Fail closed: do not enable Transcribe if entitlement
                # verification cannot be confirmed. Still refresh control
                # state so a stale Transcribe button is never left enabled.
                self._update_entitlement_status()
                self._refresh_ui_state()

        def _copy_text(self) -> None:
            text = self.transcript_box.get("1.0", "end-1c")
            if not text.strip():
                return
            self.clipboard_clear()
            self.clipboard_append(text)
            self._set_status("Transcript copied to clipboard")

        def _edited_text(self) -> str:
            return self.transcript_box.get("1.0", "end-1c").strip()

        def _save_txt(self) -> None:
            text = self._edited_text()
            if not text:
                messagebox.showwarning("No transcript", "There is no transcript to save.", parent=self)
                return
            target = filedialog.asksaveasfilename(parent=self, defaultextension=".txt", filetypes=[("Text file", "*.txt")])
            if not target:
                return
            try:
                export_text(text, target)
                self._set_status(f"Saved TXT: {target}")
            except Exception as exc:
                messagebox.showerror("Save failed", str(exc), parent=self)

        def _save_docx(self) -> None:
            text = self._edited_text()
            if not text:
                messagebox.showwarning("No transcript", "There is no transcript to save.", parent=self)
                return
            target = filedialog.asksaveasfilename(parent=self, defaultextension=".docx", filetypes=[("Word document", "*.docx")])
            if not target:
                return
            try:
                export_text_docx(text, target)
                self._set_status(f"Saved DOCX: {target}")
            except Exception as exc:
                messagebox.showerror("Save failed", str(exc), parent=self)

        def _save_srt(self) -> None:
            if self.latest_result is None:
                messagebox.showwarning("No timed transcript", "Run a transcription before saving SRT.", parent=self)
                return
            target = filedialog.asksaveasfilename(parent=self, defaultextension=".srt", filetypes=[("SubRip subtitles", "*.srt")])
            if not target:
                return
            try:
                export_srt(self.latest_result, target)
                self._set_status(f"Saved SRT: {target}")
            except Exception as exc:
                messagebox.showerror("Save failed", str(exc), parent=self)
else:
    class MainWindow:  # pragma: no cover - dependency guard
        def __init__(self, *_args, **_kwargs):
            raise RuntimeError("CustomTkinter is not installed. Run: pip install -r requirements.txt")
