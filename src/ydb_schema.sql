CREATE TABLE messages (
    thread_id Utf8,
    created_at Timestamp,
    role Utf8,
    content Utf8,
    PRIMARY KEY (thread_id, created_at)
);
