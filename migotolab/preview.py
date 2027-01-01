"""Interactive wgpu/GLFW preview window and IPC entry point.

The control panel launches this module in a child process.  Commands arrive as
newline-delimited JSON on stdin and events leave on stdout, so the Qt UI never
shares a GL context or a bpy global state with the renderer.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import traceback
from typing import Any

import numpy as np

from . import __version__
from .geometry import Scene, build_scene
from .ini_parser import IniProject, normalize_var
from .render_core import MATERIAL_MODE_LABELS, MATERIAL_MODES, CameraState, RenderSettings, SceneRenderer
from .runtime import FrameSnapshot, Runtime


def _emit(event: dict[str, Any]) -> None:
    try:
        sys.stdout.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass


def _log(message: str, level: str = "info") -> None:
    _emit({"event": "log", "level": level, "message": message})


def _scene_signature(snapshot: FrameSnapshot, runtime: Runtime) -> tuple:
    draws = tuple(
        (
            draw.section_name,
            draw.line_no,
            draw.ib.key,
            draw.position.key if draw.position else None,
            draw.texcoord.key if draw.texcoord else None,
            draw.blend.key if draw.blend else None,
            draw.start_index,
            draw.index_count,
            draw.base_vertex,
            tuple(sorted((slot, resource.key) for slot, resource in draw.textures.items())),
        )
        for draw in snapshot.draws
    )
    views = tuple(sorted((key, view.base, view.offset, view.length) for key, view in runtime.buffer_views.items()))
    hashes = tuple((item.override_section, item.resource.key) for item in snapshot.hash_textures)
    return (snapshot.draw_type, draws, views, hashes)


class PreviewSession:
    def __init__(self, ini_path: str | Path, *, max_texture_size: int = 1024):
        self.ini_path = Path(ini_path).expanduser().resolve()
        self.project: IniProject | None = None
        self.runtime: Runtime | None = None
        self.scene: Scene | None = None
        self.renderer: SceneRenderer | None = None
        self.max_texture_size = max_texture_size
        self.visible_ids: set[str] | None = None
        self.settings = RenderSettings()
        self.camera = CameraState()
        # Default to paused so frame-driven MODs do not run away when opened.
        self.animation_playing = False
        self.animation_time = 0.0
        self.animation_step_seconds = 1.0 / 60.0
        self._last_animation_wall_time = time.perf_counter()
        self.current_signature: tuple | None = None
        self.last_rebuild_at = 0.0
        self.last_overrides: dict[str, str] = {}
        self._ini_stat: tuple[int, int] | None = None
        self._pending_ini_stat: tuple[int, int] | None = None
        self._pending_ini_seen = 0
        self._last_file_poll = 0.0
        self._last_emitted_scene_at = 0.0
        self._scene_forced = False
        self._running = True
        self._pending_reload_reason: str | None = None

    def elapsed(self) -> float:
        return self.animation_time

    def animation_state(self) -> dict[str, Any]:
        return {
            "playing": bool(self.animation_playing),
            "time": float(self.animation_time),
            "step_seconds": float(self.animation_step_seconds),
        }

    def emit_animation_state(self) -> None:
        _emit({"event": "animation_state", **self.animation_state()})

    # ------------------------------------------------------------ lifecycle
    def load_project(self, reason: str = "", *, reset_camera: bool = True) -> None:
        if reason:
            _log(reason)
        self.project = IniProject.load(self.ini_path)
        self.runtime = Runtime(self.project)
        migrated = self.project.migrate_legacy_overrides()
        self.last_overrides = self.project.read_overrides()
        applied = self.runtime.apply_overrides(self.last_overrides)
        self.animation_time = 0.0
        self._last_animation_wall_time = time.perf_counter()
        self.current_signature = None
        self._scene_forced = True
        self._pending_ini_stat = None
        self._pending_ini_seen = 0
        try:
            stat = self.ini_path.stat()
            self._ini_stat = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._ini_stat = None
        if reset_camera:
            self.camera.reset()
        if self.renderer is not None:
            self.renderer.set_project(self.project)
        _log(
            f"已加载 {self.ini_path.name}: {len(self.project.constants)} 个常量, "
            f"DRAW_TYPE={self.runtime.draw_type}" + (f", 已应用 {len(applied)} 个侧车变量" if applied else "")
        )
        if migrated:
            _log("已把旧版实时变量文件移出 MOD 目录到用户数据目录。")
        self.rebuild_now("initial")

    def apply_snapshot(self, snapshot: FrameSnapshot, *, reason: str = "") -> None:
        assert self.project is not None and self.runtime is not None and self.renderer is not None
        scene = build_scene(self.project, self.runtime, snapshot, decode=True)
        self.scene = scene
        self.renderer.set_scene(scene, self.visible_ids)
        self.current_signature = _scene_signature(snapshot, self.runtime)
        self.animation_time = float(snapshot.time)
        self.last_rebuild_at = time.perf_counter()
        self._scene_forced = False
        self.emit_scene(snapshot)

    def rebuild_now(self, reason: str = "") -> None:
        assert self.runtime is not None and self.project is not None and self.renderer is not None
        snapshot = self.runtime.step(self.animation_time)
        self.apply_snapshot(snapshot, reason=reason)
        if not self.animation_playing:
            self._last_animation_wall_time = time.perf_counter()

    def emit_scene(self, snapshot: FrameSnapshot) -> None:
        assert self.renderer is not None and self.scene is not None and self.runtime is not None
        warnings = [warning.as_dict() for warning in snapshot.warnings]
        warnings.extend({"category": "geometry", "message": message} for message in self.renderer.last_scene_errors)
        warnings.extend(
            {"category": "texture", "message": f"{name}: {message}"}
            for name, message in self.renderer.texmgr.errors.items()
        )
        _emit(
            {
                "event": "scene",
                "ini": str(self.ini_path),
                "draw_type": snapshot.draw_type,
                "time": snapshot.time,
                "draw_calls": len(snapshot.draws),
                "groups": self.renderer.group_metadata(),
                "warnings": warnings,
                "variables": {key: value for key, value in snapshot.variables.items()},
                "settings": self.settings.as_dict(),
                "animation": self.animation_state(),
            }
        )
        self._last_emitted_scene_at = time.perf_counter()
        _log(
            f"解析完成: {len(snapshot.draws)} 次索引绘制 → {len(self.scene.groups)} 个网格组"
            + (f", {len(warnings)} 条提示" if warnings else ""),
            "info" if not self.renderer.last_scene_errors else "warning",
        )

    def shutdown(self) -> None:
        self._running = False

    # ------------------------------------------------------------- file watch
    def _default_variable(self, name: str) -> float | int:
        assert self.project is not None and self.runtime is not None
        from .expressions import evaluate_expression

        declaration = None
        for constant in self.project.constants:
            if constant.name == name:
                declaration = constant
        if declaration is None:
            return 0
        return evaluate_expression(declaration.value_text, self.runtime.variables, self.runtime._base_builtins())

    def _apply_override_difference(self, new_values: dict[str, str]) -> bool:
        if self.project is None or self.runtime is None:
            return False
        old = self.last_overrides
        changed = False
        for name in sorted(set(old) | set(new_values)):
            if old.get(name) == new_values.get(name):
                continue
            changed = True
            if name in new_values:
                self.runtime.set_variable(name, new_values[name])
            else:
                self.runtime.set_variable(name, self._default_variable(name))
        self.last_overrides = dict(new_values)
        return changed

    def poll_files(self, now: float) -> None:
        if self.project is None or now - self._last_file_poll < 0.12:
            return
        self._last_file_poll = now
        try:
            stat = self.ini_path.stat()
            current_stat = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            current_stat = self._ini_stat
        if current_stat is not None and current_stat != self._ini_stat:
            if self._pending_ini_stat == current_stat:
                self._pending_ini_seen += 1
            else:
                self._pending_ini_stat = current_stat
                self._pending_ini_seen = 1
            # Wait for two stable polls, which avoids reading a half-written
            # file when an external editor saves in place.
            if self._pending_ini_seen >= 2:
                self._pending_reload_reason = "检测到 INI 外部修改，重新解析 INI 与状态机"
                self._ini_stat = current_stat
                self._pending_ini_stat = None
                self._pending_ini_seen = 0
        else:
            self._pending_ini_stat = None
            self._pending_ini_seen = 0
        if self._pending_reload_reason:
            reason = self._pending_reload_reason
            self._pending_reload_reason = None
            try:
                self.load_project(reason, reset_camera=False)
            except Exception as error:
                _log(f"重载 INI 失败: {error}", "error")
            return
        new_overrides = self.project.read_overrides()
        if new_overrides != self.last_overrides:
            old_overrides = dict(self.last_overrides)
            changed = self._apply_override_difference(new_overrides)
            if changed:
                names = sorted(set(new_overrides) ^ set(old_overrides))
                _log("实时变量已更新（" + ", ".join(names[:8]) + ("…" if len(names) > 8 else "") + "）")
                self.rebuild_now("overrides")

    # ------------------------------------------------------------- IPC/timers
    def handle_message(self, message: dict[str, Any]) -> None:
        cmd = str(message.get("cmd") or message.get("type") or "").lower()
        if cmd in ("quit", "exit", "close"):
            self.shutdown()
            return
        if cmd in ("reload",):
            self.load_project("按请求重载 INI", reset_camera=False)
            return
        if cmd in ("reset_camera", "frame"):
            self.camera.reset()
            return
        if cmd in ("set_visibility", "visibility"):
            ids = message.get("groups", message.get("ids"))
            if ids is None:
                self.visible_ids = None
            elif isinstance(ids, list):
                self.visible_ids = {str(item) for item in ids}
            if self.renderer is not None:
                self.renderer.set_visibility(self.visible_ids)
            return
        if cmd in ("set_settings", "settings"):
            payload = message.get("settings") if isinstance(message.get("settings"), dict) else message
            self.settings.update(payload)
            if self.renderer is not None:
                self.renderer.settings = self.settings
            return
        if cmd in ("set_animation", "pause", "play", "set_playing"):
            if cmd == "pause":
                playing = False
            elif cmd == "play":
                playing = True
            else:
                playing = bool(message.get("playing", True))
            self.animation_playing = playing
            self._last_animation_wall_time = time.perf_counter()
            _log("自动播放动画: " + ("开启" if playing else "暂停"))
            self.emit_animation_state()
            return
        if cmd in ("step_animation", "step", "animation_step"):
            self.step_animation()
            return
        if cmd in ("set_variable", "set_var"):
            name = message.get("name")
            value = message.get("value")
            if not name or self.runtime is None:
                return
            self.runtime.set_variable(str(name), value if value is not None else 0)
            self.rebuild_now("ipc-variable")
            return
        if cmd in ("set_variables",):
            values = message.get("values")
            if isinstance(values, dict) and self.runtime is not None:
                self.runtime.set_variables(values)
                self.rebuild_now("ipc-variables")
            return
        if cmd in ("key", "press_key"):
            if self.runtime is not None:
                changed = self.runtime.press_key(str(message.get("key", "")), set(message.get("modifiers") or []))
                if changed:
                    _log("按键变量更新: " + ", ".join(changed))
                    self.rebuild_now("ipc-key")
                else:
                    _log("按键没有触发可用的 cycle/toggle 绑定", "info")
            return
        if cmd in ("request_scene",):
            if self.runtime is not None:
                self.rebuild_now("request")
            return
        _log(f"未知的渲染器命令: {cmd or message!r}", "warning")

    def tick_scene(self, now: float) -> None:
        assert self.runtime is not None and self.project is not None
        if not self.animation_playing:
            # Keep the wall-clock anchor fresh so resuming never leaps forward
            # by the time spent paused.
            self._last_animation_wall_time = now
            return
        delta = now - self._last_animation_wall_time
        self._last_animation_wall_time = now
        if delta < 0.0:
            delta = 0.0
        # A long window drag/desktop stall should not skip a large part of the
        # animation in a single logic frame.
        delta = min(delta, 0.25)
        self.animation_time += delta
        snapshot = self.runtime.step(self.animation_time)
        signature = _scene_signature(snapshot, self.runtime)
        if signature != self.current_signature and (self._scene_forced or now - self.last_rebuild_at >= 0.055):
            self.apply_snapshot(snapshot, reason="time")

    def step_animation(self) -> None:
        """Pause autoplay and execute exactly one 1/60 s logic frame."""
        if self.runtime is None or self.project is None or self.renderer is None:
            return
        self.animation_playing = False
        self.animation_time += self.animation_step_seconds
        snapshot = self.runtime.step(self.animation_time)
        self._last_animation_wall_time = time.perf_counter()
        self.apply_snapshot(snapshot, reason="step")
        self.emit_animation_state()
        _log(f"单步执行动画: 模拟时间 {self.animation_time:.6f}s（步长 1/60s，已暂停自动播放）")


def _stdin_reader(messages: "queue.Queue[dict[str, Any]]") -> None:
    # Use os.read on the raw descriptor, NOT sys.stdin.buffer: a daemon thread
    # left blocked inside Python's BufferedReader makes interpreter shutdown
    # abort with `_enter_buffered_busy` when the UI closes the render window.
    buffer = bytearray()
    try:
        descriptor = sys.stdin.fileno()
        while True:
            chunk = os.read(descriptor, 4096)
            if not chunk:
                break
            buffer.extend(chunk)
            while True:
                newline = buffer.find(b"\n")
                if newline < 0:
                    break
                line = bytes(buffer[:newline]).decode("utf-8", "replace").strip()
                del buffer[: newline + 1]
                if not line:
                    continue
                try:
                    message = json.loads(line)
                    if isinstance(message, dict):
                        messages.put(message)
                except Exception:
                    messages.put({"cmd": "__invalid__", "raw": line[:300]})
    except (OSError, ValueError):
        pass


def run_preview(ini_path: str | Path, *, max_texture_size: int = 1024, power_preference: str = "high-performance") -> int:
    import glfw
    import wgpu

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    _emit({"event": "starting", "version": __version__})
    if not glfw.init():
        _emit({"event": "error", "message": "GLFW 初始化失败"})
        return 1
    glfw.window_hint(glfw.CLIENT_API, glfw.NO_API)
    glfw.window_hint(glfw.VISIBLE, glfw.TRUE)
    glfw.window_hint(glfw.RESIZABLE, glfw.TRUE)
    window = glfw.create_window(1280, 820, "MigotoLab 预览 — 正在加载", None, None)
    if not window:
        glfw.terminate()
        _emit({"event": "error", "message": "无法创建 GLFW 渲染窗口"})
        return 1
    try:
        adapter = wgpu.gpu.request_adapter_sync(power_preference=power_preference)
        device = adapter.request_device_sync(label="migotolab-preview")
        hwnd = glfw.get_win32_window(window)
        context = wgpu.gpu.get_canvas_context({"window": int(hwnd)})
        target_format = context.get_preferred_format(adapter)
        fb_width, fb_height = glfw.get_framebuffer_size(window)
        context.set_physical_size(int(fb_width), int(fb_height))
        context.configure(device=device, format=target_format, alpha_mode="opaque")
    except Exception as error:
        glfw.destroy_window(window)
        glfw.terminate()
        _emit({"event": "error", "message": f"wgpu 初始化失败: {error}", "traceback": traceback.format_exc()})
        return 1

    renderer = SceneRenderer(device, target_format, sample_count=4)
    session = PreviewSession(ini_path, max_texture_size=max_texture_size)
    session.renderer = renderer
    renderer.settings = session.settings
    session.camera = renderer.camera  # share one camera object
    messages: "queue.Queue[dict[str, Any]]" = queue.Queue()
    thread = threading.Thread(target=_stdin_reader, args=(messages,), name="migotolab-stdin", daemon=True)
    thread.start()

    drag_state = {"last_x": None, "last_y": None, "last_click": 0.0, "last_click_pos": (0, 0)}

    def on_cursor_pos(_window, x, y):
        last_x, last_y = drag_state["last_x"], drag_state["last_y"]
        drag_state["last_x"], drag_state["last_y"] = x, y
        if last_x is None or last_y is None:
            return
        dx, dy = x - last_x, y - last_y
        if abs(dx) + abs(dy) < 1e-9:
            return
        _width, height = glfw.get_framebuffer_size(window)
        left = glfw.get_mouse_button(window, glfw.MOUSE_BUTTON_LEFT) == glfw.PRESS
        right = glfw.get_mouse_button(window, glfw.MOUSE_BUTTON_RIGHT) == glfw.PRESS
        middle = glfw.get_mouse_button(window, glfw.MOUSE_BUTTON_MIDDLE) == glfw.PRESS
        if left and not right:
            session.camera.orbit(dx, dy)
        elif right or middle:
            session.camera.pan(dx, dy, height)

    def on_mouse_button(_window, button, action, _mods):
        if action != glfw.PRESS:
            return
        now = time.perf_counter()
        x, y = glfw.get_cursor_pos(window)
        if button == glfw.MOUSE_BUTTON_LEFT:
            last = drag_state["last_click"]
            lx, ly = drag_state["last_click_pos"]
            if now - last < 0.32 and abs(x - lx) < 8 and abs(y - ly) < 8:
                session.camera.reset()
            drag_state["last_click"] = now
            drag_state["last_click_pos"] = (x, y)
        elif button == glfw.MOUSE_BUTTON_MIDDLE:
            session.camera.reset()

    def on_scroll(_window, _xoffset, yoffset):
        session.camera.zoom(float(yoffset))

    key_names: dict[int, str] = {}
    for letter in "abcdefghijklmnopqrstuvwxyz":
        key_names[getattr(glfw, f"KEY_{letter.upper()}")] = letter
    for digit in "0123456789":
        key_names[getattr(glfw, f"KEY_{digit}")] = digit
    for index in range(1, 25):
        key_names[getattr(glfw, f"KEY_F{index}")] = f"f{index}"
    key_names.update(
        {
            glfw.KEY_LEFT_BRACKET: "[", glfw.KEY_RIGHT_BRACKET: "]", glfw.KEY_SEMICOLON: ";",
            glfw.KEY_APOSTROPHE: "'", glfw.KEY_COMMA: ",", glfw.KEY_PERIOD: ".", glfw.KEY_SLASH: "/",
            glfw.KEY_BACKSLASH: "\\", glfw.KEY_MINUS: "-", glfw.KEY_EQUAL: "=", glfw.KEY_GRAVE_ACCENT: "`",
            glfw.KEY_SPACE: "space", glfw.KEY_UP: "up", glfw.KEY_DOWN: "down", glfw.KEY_LEFT: "left",
            glfw.KEY_RIGHT: "right", glfw.KEY_ENTER: "enter", glfw.KEY_TAB: "tab", glfw.KEY_BACKSPACE: "backspace",
            glfw.KEY_DELETE: "delete", glfw.KEY_HOME: "home", glfw.KEY_END: "end", glfw.KEY_PAGE_UP: "pageup",
            glfw.KEY_PAGE_DOWN: "pagedown",
        }
    )

    def on_key(_window, key, _scancode, action, mods):
        if action not in (glfw.PRESS, glfw.REPEAT):
            return
        if key == glfw.KEY_ESCAPE and action == glfw.PRESS:
            session.shutdown()
            return
        if key in (glfw.KEY_F, glfw.KEY_HOME) and action == glfw.PRESS and mods == 0:
            session.camera.reset()
            return
        key_name = key_names.get(key)
        if not key_name or session.runtime is None:
            return
        modifiers: set[str] = set()
        if mods & glfw.MOD_CONTROL:
            modifiers.add("ctrl")
        if mods & glfw.MOD_ALT:
            modifiers.add("alt")
        if mods & glfw.MOD_SHIFT:
            modifiers.add("shift")
        if mods & glfw.MOD_SUPER:
            modifiers.add("win")
        changed = session.runtime.press_key(key_name, modifiers)
        if changed:
            _log("按键切换: " + ", ".join(changed))
            session.rebuild_now("key")

    glfw.set_cursor_pos_callback(window, on_cursor_pos)
    glfw.set_mouse_button_callback(window, on_mouse_button)
    glfw.set_scroll_callback(window, on_scroll)
    glfw.set_key_callback(window, on_key)

    try:
        session.load_project("", reset_camera=True)
        _emit(
            {
                "event": "ready",
                "pid": os.getpid(),
                "ini": str(session.ini_path),
                "title": "MigotoLab 预览",
                "hint": "左键拖动旋转 · 右键/中键拖动平移 · 滚轮缩放 · 双击左键/F 复位 · Esc 关闭",
            }
        )
        title_update = 0.0
        cursor_was_outside = False
        while not glfw.window_should_close(window) and session._running:
            glfw.poll_events()
            now = time.perf_counter()
            while True:
                try:
                    message = messages.get_nowait()
                except queue.Empty:
                    break
                try:
                    session.handle_message(message)
                except Exception as error:
                    _log(f"处理命令失败: {error}", "error")
            if not session._running:
                break
            try:
                session.poll_files(now)
                session.tick_scene(now)
            except Exception as error:
                _log(f"刷新场景失败: {error}", "error")

            if glfw.get_window_attrib(window, glfw.ICONIFIED):
                time.sleep(0.05)
                continue
            fb_width, fb_height = glfw.get_framebuffer_size(window)
            if fb_width <= 0 or fb_height <= 0:
                time.sleep(0.02)
                continue
            current_size = context.physical_size
            if tuple(current_size) != (int(fb_width), int(fb_height)):
                context.set_physical_size(int(fb_width), int(fb_height))
            try:
                surface_texture = context.get_current_texture()
                surface_view = surface_texture.create_view()
                renderer.render_to_view(surface_view, int(fb_width), int(fb_height))
                context.present()
            except Exception as error:
                _log(f"渲染帧失败: {error}", "error")
                time.sleep(0.1)
            # Hide the cursor while dragging? Keep normal cursor for clarity.
            if now - title_update > 0.5:
                title_update = now
                groups = len(renderer.groups)
                visible = len(renderer.visible_groups())
                glfw.set_window_title(
                    window,
                    f"MigotoLab 预览 | {session.ini_path.name} | 网格 {visible}/{groups} | "
                    "左键旋转 · 右键平移 · 滚轮缩放 · F 复位",
                )
        _emit({"event": "closed"})
    except Exception as error:
        _emit({"event": "error", "message": str(error), "traceback": traceback.format_exc()})
        return 1
    finally:
        try:
            context.unconfigure()
        except Exception:
            pass
        try:
            glfw.destroy_window(window)
        except Exception:
            pass
        glfw.terminate()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MigotoLab interactive wgpu preview window")
    parser.add_argument("--ini", required=True, help="MOD 的主 INI 文件")
    parser.add_argument("--max-texture-size", type=int, default=1024, help="预览贴图长边上限（默认 1024）")
    parser.add_argument("--power", default="high-performance", choices=["high-performance", "low-power"])
    args = parser.parse_args(argv)
    return run_preview(args.ini, max_texture_size=max(64, args.max_texture_size), power_preference=args.power)


if __name__ == "__main__":
    raise SystemExit(main())
