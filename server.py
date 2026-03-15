#!/usr/bin/env python3
"""
Serve a local web page and bridge browser requests to the local Codex CLI.

Main flow:
1. Browser loads `/` and receives the HTML UI.
2. Browser sends `POST /api/chat` with a JSON prompt.
3. Python starts `codex exec --json` as a child process.
4. Python reads Codex stdout line by line.
5. Python converts each event into a small SSE-style frame.
6. Browser reads the stream incrementally and updates the page.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import ssl
import subprocess
import sys
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class RuntimeConfig:
    """Configuration read once when the process starts."""

    host: str
    port: int
    workdir: Path
    page_path: Path
    max_prompt_chars: int
    auth_token: str
    sandbox_mode: str
    model: str
    codex_launcher: list[str] | None
    codex_display: str
    tls_certfile: str
    tls_keyfile: str


def resolve_codex_launcher() -> tuple[list[str] | None, str]:
    """
    Resolve a concrete executable path for the local Codex CLI.

    We prefer explicit paths over shell aliases because the server launches
    Codex through subprocess, not through an interactive PowerShell session.
    """

    explicit = os.getenv("CODEX_BIN", "").strip()
    candidates: list[Path] = []

    if explicit:
        candidates.append(Path(explicit))

    for program_name in ("codex.exe", "codex.cmd", "codex"):
        resolved = shutil.which(program_name)
        if resolved:
            candidates.append(Path(resolved))

    npm_cmd = Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"
    if npm_cmd.exists():
        candidates.append(npm_cmd)

    extension_root = Path.home() / ".vscode" / "extensions"
    for match in extension_root.glob("openai.chatgpt-*/bin/windows-x86_64/codex.exe"):
        candidates.append(match)

    unique_candidates: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate_str = str(candidate)
        if candidate.exists() and candidate_str not in seen:
            unique_candidates.append(candidate)
            seen.add(candidate_str)

    if not unique_candidates:
        return None, "not found"

    chosen = unique_candidates[0]
    if chosen.suffix.lower() in {".cmd", ".bat"}:
        return ["cmd.exe", "/c", str(chosen)], str(chosen)

    return [str(chosen)], str(chosen)


def load_runtime_config() -> RuntimeConfig:
    """Read environment variables and derive a startup configuration."""

    launcher, display = resolve_codex_launcher()
    project_root = Path(__file__).resolve().parent

    return RuntimeConfig(
        host=os.getenv("CODEX_WEB_HOST", "0.0.0.0"),
        port=int(os.getenv("CODEX_WEB_PORT", "8000")),
        workdir=Path(os.getenv("CODEX_WORKDIR", project_root)).resolve(),
        page_path=project_root / "index.html",
        max_prompt_chars=int(os.getenv("CODEX_MAX_PROMPT_CHARS", "12000")),
        auth_token=os.getenv("CODEX_WEB_TOKEN", "1q2w3e4r5"),
        sandbox_mode=os.getenv("CODEX_SANDBOX", "read-only"),
        model=os.getenv("CODEX_MODEL", "").strip(),
        codex_launcher=launcher,
        codex_display=display,
        tls_certfile=os.getenv("CODEX_TLS_CERTFILE", "cert.pem").strip(),
        tls_keyfile=os.getenv("CODEX_TLS_KEYFILE", "key.pem").strip(),
    )


APP_CONFIG = load_runtime_config()


def build_codex_command(config: RuntimeConfig, session_id: str | None) -> list[str]:
    """
    Build the Codex child-process command.

    The prompt itself is passed through stdin so we avoid shell quoting issues
    and do not risk truncating long prompts at the command line layer.
    """

    if not config.codex_launcher:
        raise FileNotFoundError(
            "Could not find a local Codex launcher. Set CODEX_BIN to an explicit path."
        )

    if session_id:
        command = [
            *config.codex_launcher,
            "exec",
            "resume",
            "--skip-git-repo-check",
            "--json",
        ]
    else:
        command = [
            *config.codex_launcher,
            "exec",
            "--skip-git-repo-check",
            "--color",
            "never",
            "--json",
            "-C",
            str(config.workdir),
            "-s",
            config.sandbox_mode,
        ]

    if config.model:
        command.extend(["-m", config.model])

    if session_id:
        command.extend([session_id, "-"])
    else:
        command.append("-")

    return command


def extract_text_fragments(payload: Any) -> list[str]:
    """
    Best-effort extraction of assistant text from Codex JSON events.

    Codex event schemas can evolve, so this walker searches nested objects for
    common text-bearing fields instead of relying on one exact shape.
    """

    fragments: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            node_type = str(node.get("type", ""))

            delta = node.get("delta")
            if isinstance(delta, str) and delta:
                fragments.append(delta)

            text_value = node.get("text")
            if isinstance(text_value, str) and text_value:
                # Codex may emit plain text blocks directly, but it also often
                # nests the final assistant text under objects like:
                #   {"type": "agent_message", "text": "..."}
                # or
                #   {"type": "assistant_message", "text": "..."}
                # so the extractor needs to recognize those shapes too.
                if (
                    node_type in {"output_text", "text", "agent_message", "assistant_message"}
                    or "output_text" in node_type
                    or "assistant" in node_type
                    or "agent_message" in node_type
                ):
                    fragments.append(text_value)

            content_value = node.get("content")
            if isinstance(content_value, str) and content_value and (
                "assistant" in node_type or node_type in {"message", "output"}
            ):
                fragments.append(content_value)

            for key, value in node.items():
                if key in {"delta", "text", "content"}:
                    continue
                walk(value)
            return

        if isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return fragments


class CodexBridgeHandler(BaseHTTPRequestHandler):
    """
    Request handler for the local demo server.

    A ThreadingHTTPServer creates one thread per request, which keeps one long
    streaming response from blocking unrelated requests like `/health`.
    """

    server_version = "CodexBridge/1.0"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Serve the UI page and a tiny health endpoint."""

        parsed = urlparse(self.path)

        if parsed.path == "/":
            self._serve_index()
            return

        if parsed.path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "codex_found": APP_CONFIG.codex_launcher is not None,
                    "workdir": str(APP_CONFIG.workdir),
                    "page_path": str(APP_CONFIG.page_path),
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found."})

    def do_POST(self) -> None:
        """Accept a prompt and stream the local Codex process output."""

        parsed = urlparse(self.path)
        if parsed.path != "/api/chat":
            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found."})
            return

        if not self._is_authorized():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"detail": "Unauthorized."})
            return

        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": str(exc)})
            return

        prompt = str(payload.get("prompt", "")).strip()
        raw_new_session = payload.get("new_session", False)
        if isinstance(raw_new_session, bool):
            new_session = raw_new_session
        else:
            new_session = str(raw_new_session).strip().lower() in {"1", "true", "yes", "on"}
        raw_session_id = payload.get("session_id", "")
        if raw_session_id is None:
            requested_session_id = ""
        else:
            requested_session_id = str(raw_session_id).strip()
        session_id = None if new_session or not requested_session_id else requested_session_id
        if not prompt:
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Prompt must not be empty."})
            return

        if len(prompt) > APP_CONFIG.max_prompt_chars:
            detail = f"Prompt is too long. Limit: {APP_CONFIG.max_prompt_chars} characters."
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": detail})
            return

        self._stream_codex_response(prompt, session_id)

    def _serve_index(self) -> None:
        """Read the HTML file, inject runtime values, and return it."""

        if not APP_CONFIG.page_path.exists():
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"detail": f"Missing page file: {APP_CONFIG.page_path}"},
            )
            return

        page_source = APP_CONFIG.page_path.read_text(encoding="utf-8")
        page_source = page_source.replace("__CODEX_DISPLAY__", APP_CONFIG.codex_display)
        page_source = page_source.replace("__WORKDIR__", str(APP_CONFIG.workdir))
        page_source = page_source.replace("__SANDBOX_MODE__", APP_CONFIG.sandbox_mode)
        page_source = page_source.replace(
            "__MODEL_DISPLAY__",
            APP_CONFIG.model or "default from Codex config",
        )
        page_source = page_source.replace(
            "__AUTH_REQUIRED__",
            "yes" if APP_CONFIG.auth_token else "no",
        )
        body = page_source.encode("utf-8")

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream_codex_response(self, prompt: str, session_id: str | None) -> None:
        """
        Launch Codex and forward its stdout to the browser as framed events.

        The response is intentionally simple:
        - `event: status` carries lifecycle messages.
        - `event: assistant_delta` carries extracted assistant text.
        - `event: log` carries raw JSON lines or warnings.
        - `event: error` carries explicit failures.
        - `event: done` carries the final exit code.
        """

        process: subprocess.Popen[str] | None = None

        try:
            command = build_codex_command(APP_CONFIG, session_id)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            if session_id:
                self._send_sse("session", {"session_id": session_id, "is_new": False})
                self._send_sse("status", {"message": "Resuming existing Codex session..."})
            else:
                self._send_sse("status", {"message": "Starting new Codex session..."})
            self._send_sse("status", {"message": "Command: " + " ".join(command[:-1])})

            process = subprocess.Popen(
                command,
                cwd=str(APP_CONFIG.workdir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

            assert process.stdin is not None
            assert process.stdout is not None

            process.stdin.write(prompt)
            process.stdin.close()

            self._send_sse("status", {"message": "Codex process started. Streaming output..."})

            for raw_line in process.stdout:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue

                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    self._send_sse("log", {"line": line})
                    continue

                self._relay_codex_event(event, session_id)

            exit_code = process.wait()
            self._send_sse("done", {"exit_code": exit_code})

        except (BrokenPipeError, ConnectionResetError):
            pass
        except FileNotFoundError as exc:
            self._safe_stream_error(str(exc))
        except Exception as exc:  # pragma: no cover
            self._safe_stream_error(f"Unexpected server error: {exc}")
        finally:
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()

    def _relay_codex_event(self, event: dict[str, Any], requested_session_id: str | None) -> None:
        """Map one Codex JSON event to browser-friendly stream events."""

        event_type = str(event.get("type", "unknown"))
        self._send_sse("log", {"line": json.dumps(event, ensure_ascii=False)})

        if event_type == "thread.started":
            thread_id = str(event.get("thread_id", "")).strip()
            if thread_id:
                self._send_sse(
                    "session",
                    {
                        "session_id": thread_id,
                        "is_new": requested_session_id is None or requested_session_id != thread_id,
                    },
                )

        if event_type == "thread.started":
            self._send_sse("status", {"message": "Codex created a new thread."})
        elif event_type == "turn.started":
            self._send_sse("status", {"message": "Codex started the turn."})
        elif event_type.endswith(".completed"):
            self._send_sse("status", {"message": f"Codex reported completion: {event_type}"})
        elif event_type.endswith(".failed"):
            error_message = self._extract_error_message(event)
            self._send_sse("error", {"message": error_message or f"Codex failed: {event_type}"})
            return

        if event_type == "error":
            error_message = self._extract_error_message(event)
            self._send_sse("error", {"message": error_message or "Codex returned an error event."})
            return

        for fragment in extract_text_fragments(event):
            self._send_sse("assistant_delta", {"text": fragment})

    def _extract_error_message(self, event: dict[str, Any]) -> str | None:
        """Normalize a few error layouts into one readable string."""

        message = event.get("message")
        if isinstance(message, str) and message:
            return message

        nested_error = event.get("error")
        if isinstance(nested_error, dict):
            nested_message = nested_error.get("message")
            if isinstance(nested_message, str) and nested_message:
                return nested_message

        return None

    def _send_sse(self, event_name: str, payload: dict[str, Any]) -> None:
        """Write one server event and flush immediately for true streaming."""

        body = (
            f"event: {event_name}\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        ).encode("utf-8")
        self.wfile.write(body)
        self.wfile.flush()

    def _safe_stream_error(self, message: str) -> None:
        """Try to push an error event if the browser is still connected."""

        try:
            self._send_sse("error", {"message": message})
            self._send_sse("done", {"exit_code": 1})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _is_authorized(self) -> bool:
        """Optional single-token gate for exposed deployments."""

        if not APP_CONFIG.auth_token:
            return True

        return self.headers.get("X-Auth-Token", "") == APP_CONFIG.auth_token

    def _read_json_body(self) -> dict[str, Any]:
        """Decode the request body and validate that it is a JSON object."""

        length_header = self.headers.get("Content-Length", "")
        if not length_header:
            raise ValueError("Missing Content-Length header.")

        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc

        raw_body = self.rfile.read(length)
        if not raw_body:
            raise ValueError("Request body is empty.")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Request body must be valid JSON.") from exc

        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object.")

        return payload

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        """Send a normal JSON response for non-streaming endpoints."""

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        """Keep terminal logging readable while the server runs."""

        sys.stderr.write(
            f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}\n"
        )


def parse_args() -> argparse.Namespace:
    """Expose host and port overrides for quick local testing."""

    parser = argparse.ArgumentParser(
        description="Serve a local page that streams output from the local Codex CLI."
    )
    parser.add_argument(
        "--host",
        default=APP_CONFIG.host,
        help="Bind host. Default comes from CODEX_WEB_HOST or 0.0.0.0.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=APP_CONFIG.port,
        help="Bind port. Default comes from CODEX_WEB_PORT or 8000.",
    )
    parser.add_argument(
        "--certfile",
        default=APP_CONFIG.tls_certfile,
        help="TLS certificate file for HTTPS. Default comes from CODEX_TLS_CERTFILE.",
    )
    parser.add_argument(
        "--keyfile",
        default=APP_CONFIG.tls_keyfile,
        help="TLS private key file for HTTPS. Default comes from CODEX_TLS_KEYFILE.",
    )
    return parser.parse_args()


def main() -> None:
    """Process entrypoint."""

    args = parse_args()

    if not args.certfile or not args.keyfile:
        raise SystemExit(
            "HTTPS requires both certfile and keyfile. "
            "Set CODEX_TLS_CERTFILE/CODEX_TLS_KEYFILE or pass --certfile/--keyfile."
        )

    server = ThreadingHTTPServer((args.host, args.port), CodexBridgeHandler)
    ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_context.load_cert_chain(certfile=args.certfile, keyfile=args.keyfile)
    server.socket = ssl_context.wrap_socket(server.socket, server_side=True)

    print("Codex stream bridge is listening.")
    print(f"  URL: https://{args.host}:{args.port}")
    print(f"  Workdir: {APP_CONFIG.workdir}")
    print(f"  Codex launcher: {APP_CONFIG.codex_display}")
    print(f"  Sandbox mode: {APP_CONFIG.sandbox_mode}")
    print(f"  Auth required: {'yes' if APP_CONFIG.auth_token else 'no'}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
