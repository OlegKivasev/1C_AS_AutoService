# mcp-1c-index

Лёгкий локальный MCP-сервер (чистый Python 3 + SQLite, без внешних зависимостей) для быстрой и экономичной работы ИИ-агентов с расширением 1С и основной конфигурацией.

## Подключение в Antigravity

Добавьте в `~/.gemini/config/mcp_config.json` (на Windows: `C:\Users\<USER>\.gemini\config\mcp_config.json`):

```json
{
  "mcpServers": {
    "mcp-1c-index": {
      "command": "python",
      "args": ["<ПУТЬ_К_РЕПОЗИТОРИЮ>\\.agents\\mcp-1c-index\\server.py"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

Пути к расширению и соседней папке `Конфигурация (база)` определяются автоматически относительно `server.py`. При необходимости их можно переопределить через переменные окружения `MCP_1C_EXT_ROOT` и `MCP_1C_BASE_ROOT`.
