CREATE TABLE watch_project (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    company TEXT NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    user TEXT NOT NULL,
    status TEXT NOT NULL,
    desired INTEGER NOT NULL,
    task TEXT,
    event TEXT,
    event_time TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL)
;
