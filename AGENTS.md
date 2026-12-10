# Project conversation history

These instructions apply to every assistant session in this project.

- At the start of each session, read `.chat-history/log.md` for previous context before working on the user's request.
- Create `.chat-history/` and `.chat-history/log.md` if missing. Preserve all previous entries; never delete, truncate, or overwrite them.
- Log every user prompt/assistant response pair, including questions, explanations, and responses that change no project files. Do not skip exchanges.
- Append one entry after preparing each response, immediately before delivering the final response when no post-response execution is available. Include all changes actually made during that response. Do not append a second entry for logging itself.
- Perform routine history reading, creation, and appending silently, without asking for confirmation or announcing logging.
- Use this exact entry format, with the four field names and their order unchanged:

```yaml
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

- Use the current ISO 8601 timestamp with timezone when available; otherwise clearly label an estimate based on conversation order.
- Preserve the original user prompt verbatim except for mandatory secret redaction. Escape double quotes, backslashes, and newlines within the quoted fields (for example, `\"`, `\\`, and `\n`) so each value remains one valid quoted string.
- Keep the assistant response summary concise but specific; mention relevant function names, endpoints, or key decisions.
- List only files explicitly created or modified during this response, using project-relative paths separated by commas. Include `.chat-history/log.md` when appending to it. Do not list files merely read, suggested changes, or changes from earlier exchanges. Use `none` only when no file was created or modified.
- Never write secrets to the log. Before appending, redact API keys, tokens, passwords, and `.env` values with `***` in every field, including `user_prompt`, summaries, and filenames if necessary. Secret redaction takes precedence over verbatim preservation. Do not read secret files merely to populate the log.
