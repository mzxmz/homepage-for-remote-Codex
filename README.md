# Codex Stream Bridge

This repository now contains a small Python server that:

1. Serves a web page on a local port.
2. Accepts a prompt from the page.
3. Starts the local `codex exec` CLI as a child process.
4. Streams the CLI output back to the browser incrementally.

## Run

```powershell
python server.py
```

Open `http://127.0.0.1:8000` in your browser.

## Recommended environment variables

```powershell
$env:CODEX_WEB_PORT="8000"
$env:CODEX_WORKDIR="C:\Users\mouzi\Desktop\learning_material\homepage"
$env:CODEX_SANDBOX="read-only"
$env:CODEX_WEB_TOKEN="change-me-before-public-exposure"
python server.py
```

## Useful variables

- `CODEX_BIN`: explicit path to `codex.exe` or `codex.cmd`
- `CODEX_WEB_HOST`: bind host, default `0.0.0.0`
- `CODEX_WEB_PORT`: bind port, default `8000`
- `CODEX_WORKDIR`: working directory used for `codex exec`
- `CODEX_SANDBOX`: sandbox mode passed to Codex, default `read-only`
- `CODEX_MODEL`: optional model override
- `CODEX_WEB_TOKEN`: optional simple auth token checked through `X-Auth-Token`
- `CODEX_MAX_PROMPT_CHARS`: prompt length limit, default `12000`

## End-to-end flow

1. Browser loads `/`.
2. Frontend sends `POST /api/chat` with JSON `{ "prompt": "..." }`.
3. `server.py` launches `codex exec --json`.
4. Python reads Codex stdout line by line.
5. Python converts those lines into SSE-style events.
6. Browser reads the stream and updates the page incrementally.

## Notes

- The code uses only the Python standard library.
- The homepage includes a raw event log so you can study the streamed frames.
- If you expose the port through a tunnel, use `CODEX_WEB_TOKEN`.
