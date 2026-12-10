# Python conventions

- Use Python 3.12+ and standard-library solutions by default.
- Add type hints to public functions and meaningful docstrings where they improve clarity.
- Keep functions focused; avoid clever one-liners and premature abstractions.
- Use pathlib for paths, logging for operational messages, and timezone-aware UTC timestamps for stored events.
- Separate HTTP fetching, parsing, analysis, and persistence so they can be tested independently.
- Use timeouts, bounded retries, and explicit handling for HTTP errors and malformed input.
- Keep third-party dependencies minimal and pin versions only when the project has an intentional dependency policy.
