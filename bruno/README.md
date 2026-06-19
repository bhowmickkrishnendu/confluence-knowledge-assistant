# Confluence RAG - Bruno API Collection

A [Bruno](https://www.usebruno.com/) collection covering every endpoint of the
Confluence RAG API.

## Open it

1. Install Bruno (free, offline-first).
2. **Open Collection** → select this `bruno/` folder.
3. Pick the **Local** environment (top-right) and edit its variables:
   - `baseUrl` (default `http://localhost:8000`)
   - `email` / `password` (a user you created in the Supabase dashboard)

## Typical flow

1. **Auth → Login** — saves the `access_token` to the `token` env var
   automatically. Every other request sends `Authorization: Bearer {{token}}`.
2. **Search → 01 Search** — saves `conversation_id` and `message_id` to the
   environment.
3. **Search → 02 Search Follow-up** — reuses `conversation_id` (conversation memory).
4. **Feedback → Submit Feedback** — reuses `message_id` to rate the answer.
5. **Conversations / Analytics / Indexing** — explore the rest.

## Notes

- If you run the API with `AUTH_ENABLED=false`, you can skip Login; the `token`
  var can stay empty.
- Set `page_id` / `space_key` env vars before using the Indexing requests that
  reference them.
- Variables captured by post-response scripts (`token`, `conversation_id`,
  `message_id`) are written to the **active environment**, so keep one selected.
