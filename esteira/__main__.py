"""Sobe a API da esteira em http://localhost:8000 (uv run python -m esteira)."""

import uvicorn


def main() -> None:
    uvicorn.run("esteira.api:app", host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
